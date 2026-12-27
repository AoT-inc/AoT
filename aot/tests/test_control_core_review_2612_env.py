# coding=utf-8
"""Control-core review 2026-12 — environment coordinator defects.

Each verified defect gets one ``xfail(strict=True)`` test. When the defect is
fixed the test starts passing and strict xfail turns it red, so whoever fixes
it removes the marker. Control tests (plain pass) pin the neighbouring
behaviour that already works, so a fix cannot silently break it.

Findings (see the review report for details):
  E-1  paired auto-discovery scope filters fail OPEN on error -> another
       facility's actuator is enrolled and commanded.
  E-2  `_dispatch_commands` last-resort path ignores the daemon's `(1, msg)`
       return -> failed send counted as success.
  E-3  `cmd_emergency_stop` ignores the daemon's `(1, msg)` return -> reports
       "0 failed" when nothing moved.
  E-4  in-window cycle with no internal values returns BEFORE the pre-gate ->
       rain/wind gates are never evaluated (the outside-window path already
       guards exactly this).
"""
import time
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock

import pytest

from aot.functions.custom_functions.env_coordinator import CustomModule


# ─────────────────────────────────────────────────────────────────────────────
# E-1  cross-facility: scope filters fail open
# ─────────────────────────────────────────────────────────────────────────────
# Reuses the DB fixture of test_env_coordinator_paired_discovery_scope (sqlite
# in memory, own app context) — imported, not copied.
from aot.tests import test_env_coordinator_paired_discovery_scope as _scope  # noqa: E402


class TestE1ScopeFilterFailsOpen(_scope._DB):

    def _loaded(self, facility_uuid, shapes_side_effect=None):
        s = _scope._stub(facility_uuid)
        patches = [
            mock.patch.object(_scope._loader, 'db_retrieve_table_daemon',
                              _scope._no_rows),
            mock.patch('aot.space.facility_integration.get_facility_integration',
                       return_value=(None, 'x')),
        ]
        if shapes_side_effect is not None:
            patches.append(mock.patch(
                'aot.space.device_binding.shapes_for_devices',
                side_effect=shapes_side_effect))
        with patches[0], patches[1]:
            if len(patches) > 2:
                with patches[2]:
                    s._reload_profiles()
            else:
                s._reload_profiles()
        return {p.actuator_id for p in s._profiles}

    def test_control_normal_path_excludes_other_facility(self):
        got = self._loaded(_scope.FAC)
        self.assertNotIn(_scope.OTHER_FAC, got)
        self.assertNotIn(_scope.OTHER_MAP, got)

    def test_control_lookup_succeeds_same_outputs_as_before(self):
        """Control for E-1: when scope can be established the enrolled set is
        exactly what it was before the fix."""
        self.assertEqual(self._loaded(_scope.FAC), {_scope.OWN, _scope.MARK_MINE})

    def test_lookup_failure_must_not_enroll_other_facility_outputs(self):
        """E-1: the map-marker lookup raising used to make the scope filter fall
        back to "no filter", enrolling outputs bound to ANOTHER facility. Now a
        facility coordinator enrolls no discovered output that round."""
        got = self._loaded(_scope.FAC,
                           shapes_side_effect=RuntimeError('database is locked'))
        self.assertNotIn(_scope.OTHER_FAC, got,
                         'other-facility output enrolled after a lookup error')
        self.assertNotIn(_scope.OTHER_MAP, got)
        self.assertNotIn(_scope.BOTH, got)
        self.assertEqual(got, set())

    def test_control_lookup_failure_without_facility_unchanged(self):
        """Control for E-1: a coordinator with no facility (manual install) never
        ran the scope filter, so a lookup error still leaves it scanning all."""
        got = self._loaded('', shapes_side_effect=RuntimeError('database is locked'))
        self.assertTrue({_scope.UNOWNED, _scope.ENDED, _scope.OWN,
                         _scope.MARK_MINE} <= got, got)


# ─────────────────────────────────────────────────────────────────────────────
# E-2  dispatch: last-resort path swallows daemon failure
# ─────────────────────────────────────────────────────────────────────────────

def _dispatch_stub(ret):
    c = CustomModule.__new__(CustomModule)
    c.logger = MagicMock()
    c.unique_id = 'fn-review'
    c._channel_map = {}
    c._by_id = {}
    c._adapter_by_id = {}
    c._resolve_adapter = MagicMock(return_value=None)   # adapter lookup failed
    c.control = MagicMock()
    c.control.output_on.return_value = ret
    c.control.output_off.return_value = ret
    return c


def test_e2_control_success_return_is_success():
    c = _dispatch_stub((0, 'ok'))
    with mock.patch('aot.functions.custom_functions.env_coordinator_impl.'
                    '_helpers_mixin.write_decision_log'):
        failed = c._dispatch_commands({'a1': {'value': 50.0, 'reason': 0}}, 60.0)
    assert failed == set()
    c.control.output_on.assert_called_once()


def test_e2_fallback_daemon_rejection_is_reported_as_failure():
    c = _dispatch_stub((1, 'relay not configured'))
    with mock.patch('aot.functions.custom_functions.env_coordinator_impl.'
                    '_helpers_mixin.write_decision_log'):
        failed = c._dispatch_commands({'a1': {'value': 50.0, 'reason': 0}}, 60.0)
    assert failed == {'a1'}


def test_e2_control_legacy_none_return_is_success():
    """Control for E-2: a daemon that returns None (no tuple) is still a send."""
    c = _dispatch_stub(None)
    with mock.patch('aot.functions.custom_functions.env_coordinator_impl.'
                    '_helpers_mixin.write_decision_log'):
        failed = c._dispatch_commands({'a1': {'value': 50.0, 'reason': 0}}, 60.0)
    assert failed == set()


# ─────────────────────────────────────────────────────────────────────────────
# E-3  emergency stop: reports success when the daemon rejected every command
# ─────────────────────────────────────────────────────────────────────────────

def _estop_stub(ret):
    c = CustomModule.__new__(CustomModule)
    c.logger = MagicMock()
    c.unique_id = 'fn-review'
    c.update_period = 60.0
    c._channel_map = {}
    c._adapter_by_id = {}
    c._profiles = [SimpleNamespace(actuator_id='v1', safe_default=0.0),
                   SimpleNamespace(actuator_id='h1', safe_default=0.0)]
    c.control = MagicMock()
    c.control.output_off.return_value = ret
    c.timer_loop = 0.0
    c._emergency_hold_until = 0.0
    return c


def test_e3_control_exception_is_counted():
    c = _estop_stub(None)
    c.control.output_off.side_effect = RuntimeError('rpc down')
    msg = c.cmd_emergency_stop({})
    assert '(2 failed)' in msg


def test_e3_daemon_rejection_counts_as_failed():
    c = _estop_stub((1, 'relay not configured'))
    msg = c.cmd_emergency_stop({})
    assert '(2 failed)' in msg, msg


def test_e3_control_accepted_commands_report_zero_failed():
    """Control for E-3: when the daemon accepts every OFF, the count stays 0 and
    every actuator still gets its OFF (same commands as before)."""
    c = _estop_stub((0, 'ok'))
    msg = c.cmd_emergency_stop({})
    assert '(0 failed)' in msg, msg
    assert c.control.output_off.call_count == 2


def test_e3_one_rejection_does_not_stop_the_rest():
    """E-3: a rejection on the first actuator is counted and the second still
    gets its OFF."""
    c = _estop_stub(None)
    c.control.output_off.side_effect = [(1, 'busy'), (0, 'ok')]
    msg = c.cmd_emergency_stop({})
    assert '(1 failed)' in msg, msg
    assert c.control.output_off.call_count == 2


# ─────────────────────────────────────────────────────────────────────────────
# E-4  in-window cycle without internal values skips the safety pre-gate
# ─────────────────────────────────────────────────────────────────────────────

def _gate(triggered, forced=None, mask=0, partial=False):
    return SimpleNamespace(triggered=triggered, forced_commands=forced or {},
                           gate_mask=mask, partial=partial)


def _cycle_stub(in_window):
    c = CustomModule.__new__(CustomModule)
    c.logger = MagicMock()
    c.unique_id = 'fn-review'
    c._profiles = [MagicMock()]
    c.time_enable = True
    c._in_time_window = MagicMock(return_value=in_window)
    c._sensor_max_age = MagicMock(return_value=None)
    # Raining, outdoor data fresh. Indoor sensors all dead -> internal is empty.
    c._collect_external_context = MagicMock(
        return_value=({'rain': 1.0, 'last_ext_ts': time.time()}, {}))
    c._collect_internal = MagicMock(return_value={})
    c._ext_cache = MagicMock()
    c._compute_light_est = MagicMock()
    c._build_gate_env = MagicMock(return_value={'internal': {}, 'external': {}})
    c._pre_gate = MagicMock()
    c._pre_gate.config.ext_context_max_age = 300.0
    c._pre_gate.evaluate.return_value = _gate(True, {'vent': 0.0}, mask=1)
    c._note_frost = MagicMock()
    c._act_on_triggered_gate = MagicMock()
    c._apply_end_behaviors = MagicMock()
    c._check_hard_constraints = MagicMock()
    c._dispatch = MagicMock()
    return c


def test_e4_control_outside_window_gate_runs_without_indoor_values():
    c = _cycle_stub(in_window=False)
    c._run_cycle(600.0)
    c._act_on_triggered_gate.assert_called_once()


def test_e4_in_window_gate_runs_without_indoor_values():
    """E-4: during the operating window with every indoor sensor dead, the
    rain/wind pre-gate used to be skipped. It now runs and acts, as outside
    the window."""
    c = _cycle_stub(in_window=True)
    c._run_cycle(600.0)
    c._pre_gate.evaluate.assert_called_once()
    c._act_on_triggered_gate.assert_called_once()


def test_e4_control_no_rain_no_indoor_values_sends_nothing():
    """Control for E-4: indoor sensors dead and no gate triggered → the cycle is
    still skipped as before: nothing dispatched, no end behaviours, no PI."""
    c = _cycle_stub(in_window=True)
    c._pre_gate.evaluate.return_value = _gate(False)
    c._run_cycle(600.0)
    c._pre_gate.evaluate.assert_called_once()
    c._act_on_triggered_gate.assert_not_called()
    c._dispatch.assert_not_called()
    c._apply_end_behaviors.assert_not_called()


def test_e4_partial_gate_without_indoor_values_sends_only_forced_commands():
    """E-4, partial gate (wind-direction close): only the gate's own commands go
    out, as in _run_outside_window."""
    c = _cycle_stub(in_window=True)
    c._pre_gate.evaluate.return_value = SimpleNamespace(
        triggered=False, partial=True, forced_commands={'vent-windward': {'value': 0.0}},
        gate_mask=0, vent_caps={}, vent_cap_reasons={})
    c._run_cycle(600.0)
    c._act_on_triggered_gate.assert_not_called()
    c._dispatch.assert_called_once()
    sent = c._dispatch.call_args.args[0]
    assert set(sent) == {'vent-windward'}
    assert c._dispatch.call_args.kwargs.get('emergency') is True


def test_e4_gate_evaluation_error_sends_nothing():
    """E-4: if the gate itself fails, behave as before (skip, send nothing)."""
    c = _cycle_stub(in_window=True)
    c._pre_gate.evaluate.side_effect = RuntimeError('boom')
    c._run_cycle(600.0)
    c._dispatch.assert_not_called()
    c._act_on_triggered_gate.assert_not_called()
