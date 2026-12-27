# -*- coding: utf-8 -*-
"""Control-core defect review, 2026-12-19 — output execution layer, operate_device,
Function/Conditional and daemon ordering.

Every `xfail(strict=True)` test here demonstrates a defect that exists on the
commit it was written against: the test asserts the CORRECT behaviour, so it
fails today. When the defect is fixed the test starts passing, strict xfail
turns that into a failure, and whoever fixed it removes the marker.

Report: `.local/reports/control-core-review-20261219.md` (ids O-n / F-n).
No DB, no daemon, no network: drivers are built with `testing=True` and the
daemon client is replaced.
"""
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest

from aot.outputs.base_output import AbstractOutput
from aot.utils.timekit import utc_now

CH = 0


class _FakeOutput(AbstractOutput):
    """Smallest driver the real `AbstractOutput.output_on_off` accepts.

    `switch_result` is what `output_switch()` returns; `switch_calls` records
    every command that would have reached the hardware.
    """

    def __init__(self, module_types=('on_off',), channels=(CH,)):
        super().__init__(None, testing=True, name='review')
        self.unique_id = 'out-review-0000'
        self.output_name = 'review'
        self.output_type = 'fake_module'
        self.output_types = {'on_off': [], 'volume': [], 'pwm': [], 'value': []}
        for t in module_types:
            self.output_types[{'vol': 'volume'}.get(t, t)].append(self.output_type)
        self.OUTPUT_INFORMATION = {'output_types': list(module_types)}
        self.options_channels = {}
        self._on = {}
        for ch in channels:
            self.output_states[ch] = None
            self.output_time_turned_on[ch] = None
            self.output_on_duration[ch] = False
            self.output_last_duration[ch] = 0
            self.output_on_until[ch] = utc_now()
            self.output_off_until[ch] = None
            self.output_off_triggered[ch] = False
            self.output_session_start[ch] = None
            self.output_session_max[ch] = 0
            self._started_at_written[ch] = False
            self._on[ch] = False
        self.switch_result = None
        self.switch_calls = []

    def output_switch(self, state, output_type=None, amount=None,
                      duty_cycle=None, output_channel=None, additional_options=None):
        self.switch_calls.append((state, output_type, amount, output_channel))
        failed, _ = self._switch_failed(self.switch_result)
        if not failed:
            self._on[output_channel] = (state == 'on')
        return self.switch_result

    def is_on(self, output_channel=None):
        return self._on.get(output_channel, False)

    def is_setup(self):
        return True

    # side effects that would touch InfluxDB / threads
    def _ensure_started_marked(self, output_channel):
        pass

    def _record_on_duration(self, output_channel, current_time):
        return True

    def check_triggers(self, *a, **k):
        pass


# ─────────────────────────────────────────────────────────────────────────────
# O-1  operate_device always drives the FIRST channel of a multi-channel output
# ─────────────────────────────────────────────────────────────────────────────

class _ChannelRow(SimpleNamespace):
    pass


class _ChannelQuery:
    """`OutputChannel.query.filter_by(...).order_by(...).first()` over fixed rows."""

    def __init__(self, rows):
        self._rows = rows

    def filter_by(self, **kw):
        return _ChannelQuery([r for r in self._rows
                              if all(getattr(r, k) == v for k, v in kw.items())])

    def order_by(self, *_a):
        return _ChannelQuery(sorted(self._rows, key=lambda r: r.channel))

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)


def _operate_stub(monkeypatch, out, channels):
    """resolve_output → `out`, OutputChannel rows for `channels`, recording daemon."""
    rows = [_ChannelRow(output_id=out.unique_id, channel=c, name=f'Valve {c}')
            for c in channels]
    monkeypatch.setattr('aot.services.resolvers.device_resolver.resolve_output',
                        lambda *a, **k: SimpleNamespace(row=out, error=None, reason=None))
    from aot.databases.models import output as output_models
    monkeypatch.setattr(output_models, 'OutputChannel',
                        SimpleNamespace(query=_ChannelQuery(rows), channel='channel'))
    sent = []

    class _Daemon:
        def output_on_off(self, uid, state, output_type=None, amount=0,
                          output_channel=None, **_k):
            sent.append((uid, state, output_channel))
            return 0, 'ok'

    monkeypatch.setattr('aot.aot_client.DaemonControl', _Daemon)
    return SimpleNamespace(output=out, sent=sent)


@pytest.fixture
def eight_relay_board(monkeypatch):
    """An 8-channel relay board output ('Relay board'). Records what reaches the daemon."""
    out = SimpleNamespace(unique_id='rrrrrrrr-0000-0000-0000-000000000008',
                          name='Relay board', output_type='on_off_grove_multichannel_relay')
    return _operate_stub(monkeypatch, out, range(8))


def test_operate_device_refuses_a_multi_channel_output(eight_relay_board):
    """O-1: without `channel`, a multi-channel output used to switch the lowest channel
    and report success; now it refuses, names the channels, and sends nothing."""
    from aot.tools.aot_data_tool_service import AoTDataToolService as S
    res = S.operate_device_tool('Relay board', 'on')

    assert eight_relay_board.sent == []
    assert res.get('status') != 'success'
    assert res['dispatched'] is False and res['reason_code'] == 'ambiguous'
    assert 'CH0' in res['error'] and "CH3 'Valve 3'" in res['error']
    assert 'channel=' in res['error'] and 'rrrrrrrr' not in res['error']
    from aot.tools.mcp_safety_gate import call_state
    assert call_state(None, res, tool_name='operate_device') == 'failed'


@pytest.mark.parametrize('ch', [3, '3'])
def test_operate_device_channel_switches_only_that_channel(eight_relay_board, ch):
    from aot.tools.aot_data_tool_service import AoTDataToolService as S
    res = S.operate_device_tool('Relay board', 'on', channel=ch)

    assert res.get('status') == 'success', res
    assert res['channel'] == 3
    assert eight_relay_board.sent == [(eight_relay_board.output.unique_id, 'on', 3)]


@pytest.mark.parametrize('ch', [8, -1, 'x'])
def test_operate_device_unknown_channel_sends_nothing(eight_relay_board, ch):
    from aot.tools.aot_data_tool_service import AoTDataToolService as S
    res = S.operate_device_tool('Relay board', 'on', channel=ch)

    assert eight_relay_board.sent == []
    assert res['dispatched'] is False and res['reason_code'] == 'unknown_channel'
    assert "CH0 'Valve 0'" in res['error'] and "CH7 'Valve 7'" in res['error']


def test_operate_device_channel_on_single_channel_output(monkeypatch):
    out = SimpleNamespace(unique_id='vvvvvvvv-0000-0000-0000-000000000002',
                          name='Valve', output_type='on_off_chirpstack')
    stub = _operate_stub(monkeypatch, out, [2])
    from aot.tools.aot_data_tool_service import AoTDataToolService as S
    assert S.operate_device_tool('Valve', 'on', channel=2).get('status') == 'success'
    assert stub.sent == [(out.unique_id, 'on', 2)]
    stub.sent.clear()
    res = S.operate_device_tool('Valve', 'on', channel=5)
    assert stub.sent == [] and res['reason_code'] == 'unknown_channel'


def test_approval_text_names_the_channel(monkeypatch):
    """The approval readback says which channel moves, in server-resolved names."""
    from aot.tools import mcp_safety_gate as G
    monkeypatch.setattr(G, '_resolve_device_display_name', lambda d: 'Relay board')
    monkeypatch.setattr(G, '_is_position_output', lambda d: False)
    rows = [_ChannelRow(output_id='o1', channel=2, name='Valve 2')]
    from aot.databases.models import output as output_models
    monkeypatch.setattr(output_models, 'OutputChannel', SimpleNamespace(query=_ChannelQuery(rows)))
    text = G.read_back_text('operate_device', {'device_id': 'o1', 'state': 'on', 'channel': 2})
    assert "Relay board CH2 'Valve 2'" in text and 'channel=' not in text
    timed = G.read_back_text('operate_device', {'device_id': 'o1', 'state': 'on', 'channel': 2,
                                                'duration_seconds': 30})
    assert "CH2 'Valve 2'" in timed and 'channel=' not in timed
    plain = G.read_back_text('operate_device', {'device_id': 'o1', 'state': 'on'})
    assert 'CH' not in plain


@pytest.mark.parametrize('state, expected', [('on', 'on'), ('off', 'off')])
def test_operate_device_single_channel_output_unchanged(monkeypatch, state, expected):
    """Control for O-1: a one-channel output (e.g. channel 2 of its own row) is
    switched on that channel exactly as before."""
    out = SimpleNamespace(unique_id='vvvvvvvv-0000-0000-0000-000000000001',
                          name='Valve', output_type='on_off_chirpstack')
    stub = _operate_stub(monkeypatch, out, [2])
    from aot.tools.aot_data_tool_service import AoTDataToolService as S
    res = S.operate_device_tool('Valve', state)

    assert res.get('status') == 'success', res
    assert stub.sent == [(out.unique_id, expected, 2)]


# ─────────────────────────────────────────────────────────────────────────────
# O-2  a FAILED timed ON with min_off still arms the minimum-off lockout
# ─────────────────────────────────────────────────────────────────────────────

def test_failed_timed_on_does_not_arm_min_off_lockout():
    out = _FakeOutput()
    out.switch_result = (1, 'remote host unreachable')
    first = out.output_on_off('on', output_channel=CH, output_type='sec',
                              amount=30, min_off=300)
    assert first[0] == 1                      # the ON really failed
    assert out.switch_calls and not out.is_on(CH)

    out.switch_result = None                  # link is back
    retry = out.output_on_off('on', output_channel=CH, output_type='sec',
                              amount=30, min_off=300)
    # Correct: the device never ran, so the retry must be dispatched.
    assert retry[0] == 0, retry
    assert len(out.switch_calls) == 2


def test_failed_on_keeps_an_earlier_lockout():
    """O-2 neighbour: an ON that fails leaves the previous (already expired)
    lockout value as it was — it is restored, not cleared or extended."""
    out = _FakeOutput()
    expired = utc_now() - timedelta(seconds=1)
    out.output_off_until[CH] = expired
    out.switch_result = (1, 'remote host unreachable')
    ret = out.output_on_off('on', output_channel=CH, output_type='sec',
                            amount=30, min_off=300)
    assert ret[0] == 1
    assert out.output_off_until[CH] == expired


def test_control_min_off_lockout_after_successful_on_is_kept():
    """Control: after a SUCCESSFUL timed ON the lockout is intended and works."""
    out = _FakeOutput()
    out.output_on_off('on', output_channel=CH, output_type='sec', amount=30, min_off=300)
    out.output_on_off('off', output_channel=CH)
    again = out.output_on_off('on', output_channel=CH, output_type='sec',
                              amount=30, min_off=300)
    assert again[0] == 1 and 'stay off' in again[1]


# ─────────────────────────────────────────────────────────────────────────────
# O-3  extending a timed ON is silently capped, but the reply says "updated"
# ─────────────────────────────────────────────────────────────────────────────

def test_longer_on_reports_the_end_time_it_really_set():
    """O-3: the cap on extending a timed ON is intended (stops PID re-extension)
    and stays; the reply must say it was capped, not that it was updated."""
    out = _FakeOutput()
    out.output_on_off('on', output_channel=CH, output_type='sec', amount=600)
    first_until = out.output_on_until[CH]

    ret = out.output_on_off('on', output_channel=CH, output_type='sec', amount=3600)
    assert ret[0] == 0
    assert out.output_on_until[CH] == first_until          # cap unchanged
    really_left = (out.output_on_until[CH] - utc_now()).total_seconds()
    assert '3600.00 seconds' not in ret[1], ret[1]
    assert 'capped' in ret[1], ret[1]
    import re
    said = float(re.search(r'turns off in ([0-9.]+) s', ret[1]).group(1))
    assert abs(said - really_left) < 2.0, (ret[1], really_left)


def test_shorter_on_within_session_keeps_the_old_reply():
    """Control for O-3: a re-ON that is not capped keeps the old 'updating the
    amount' reply and moves the end time as before."""
    out = _FakeOutput()
    out.output_on_off('on', output_channel=CH, output_type='sec', amount=600)
    ret = out.output_on_off('on', output_channel=CH, output_type='sec', amount=300)
    assert ret[0] == 0
    assert 'updating the amount to 300.00 seconds' in ret[1], ret[1]
    left = (out.output_on_until[CH] - utc_now()).total_seconds()
    assert 290 < left <= 300


# ─────────────────────────────────────────────────────────────────────────────
# O-4  the single output gate returns success for a command no branch handles
# ─────────────────────────────────────────────────────────────────────────────

def test_unsupported_on_form_is_not_reported_as_success():
    out = _FakeOutput(module_types=('pwm',))
    ret = out.output_on_off('on', output_channel=CH)          # no type, amount 0
    assert not out.switch_calls                                # nothing was sent
    assert ret[0] != 0, ret                                    # so it must not be success
    assert 'nothing was sent' in ret[1]


@pytest.mark.parametrize('module_types, kwargs, sent', [
    (('pwm',), dict(output_type='pwm', amount=40.0), ('on', 'pwm', 40.0, CH)),
    (('value',), dict(output_type='value', amount=12.0), ('on', 'value', 12.0, CH)),
    (('on_off',), dict(), ('on', 'sec', None, CH)),
    (('on_off',), dict(output_type='sec', amount=30), ('on', 'sec', 30, CH)),
])
def test_supported_on_forms_unchanged(module_types, kwargs, sent):
    """Control for O-4: every supported form still dispatches and succeeds."""
    out = _FakeOutput(module_types=module_types)
    ret = out.output_on_off('on', output_channel=CH, **kwargs)
    assert ret[0] == 0, ret
    assert out.switch_calls == [sent]


def test_already_on_plain_on_is_unchanged():
    """Control for O-4: 'already on' was a refusal (1) before and stays one,
    with its own message."""
    out = _FakeOutput()
    out.output_on_off('on', output_channel=CH)
    ret = out.output_on_off('on', output_channel=CH)
    assert ret == (1, ret[1]) and 'already on' in ret[1]
    assert len(out.switch_calls) == 1


# ─────────────────────────────────────────────────────────────────────────────
# D-1  one controller that raises during startup stops every controller after it
# ─────────────────────────────────────────────────────────────────────────────

class _FakeThreadController:
    def __init__(self, ready, *_a, **_k):
        self._ready = ready
        self.daemon = True

    def start(self):
        self._ready.set()

    def is_running(self):
        return True


def _startup_daemon(monkeypatch, rows, fail_ids=()):
    """DaemonController with fake Output/Widget controllers and fake rows.

    Returns (daemon, started_ids, result_of_start_all_controllers)."""
    import aot.aot_daemon as d

    table_name = {d.Conditional: 'Conditional', d.Input: 'Input', d.PID: 'PID',
                  d.Trigger: 'Trigger', d.CustomController: 'Function'}
    monkeypatch.setattr(d, 'db_retrieve_table_daemon',
                        lambda table, **_k: rows[table_name[table]])
    monkeypatch.setattr(d, 'OutputController', _FakeThreadController)
    monkeypatch.setattr(d, 'WidgetController', _FakeThreadController)
    monkeypatch.setattr(d.time, 'sleep', lambda *_a: None)
    # `debug` is a module global set under `if __name__ == '__main__'`.
    monkeypatch.setattr(d, 'debug', False, raising=False)

    daemon = d.DaemonController.__new__(d.DaemonController)
    daemon.logger = mock.MagicMock()
    daemon.daemon_run = True
    daemon.cont_types = ['Conditional', 'Trigger', 'Input', 'PID', 'Function']
    daemon.controller = {'Output': None, 'Widget': None}
    started = []

    def _activate(cont_id):
        if cont_id in fail_ids:
            raise RuntimeError('database is locked')
        started.append(cont_id)
        return 0, 'ok'

    daemon.controller_activate = _activate
    result = daemon.start_all_controllers()
    return daemon, started, result


def _startup_rows():
    return {
        'Conditional': [SimpleNamespace(unique_id='cond-broken', is_activated=True),
                        SimpleNamespace(unique_id='cond-ok', is_activated=True)],
        'Trigger': [SimpleNamespace(unique_id='seq-1', is_activated=True)],
        'Input': [SimpleNamespace(unique_id='inp-1', is_activated=True),
                  SimpleNamespace(unique_id='inp-off', is_activated=False)],
        'PID': [],
        'Function': [SimpleNamespace(unique_id='env-coord-1', is_activated=True)],
    }


def test_one_failing_controller_does_not_stop_the_rest_from_starting(monkeypatch):
    """D-1: one Conditional raising during startup used to return early and leave
    every later controller (env coordinator, sequences) and the Widget controller
    unstarted. Now the failure is logged and the rest start."""
    daemon, started, result = _startup_daemon(
        monkeypatch, _startup_rows(), fail_ids={'cond-broken'})

    assert started == ['cond-ok', 'seq-1', 'inp-1', 'env-coord-1'], started
    assert daemon.controller['Widget'] is not None
    assert result[0] == 1 and 'cond-broken' in result[1], result
    # visible in the daemon log, where startup failures were already reported
    assert daemon.logger.exception.called
    assert any('cond-broken' in str(c) for c in daemon.logger.error.call_args_list)


def test_startup_order_unchanged_without_failures(monkeypatch):
    """Control for D-1: nothing fails → same start order as before, inactive rows
    skipped, no error logged."""
    daemon, started, result = _startup_daemon(monkeypatch, _startup_rows())

    assert started == ['cond-broken', 'cond-ok', 'seq-1', 'inp-1', 'env-coord-1']
    assert result[0] == 0, result
    assert not daemon.logger.exception.called
    assert not daemon.logger.error.called
