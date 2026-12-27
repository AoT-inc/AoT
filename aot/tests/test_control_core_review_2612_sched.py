# coding=utf-8
"""Control-core review 2026-12 — scheduling and sequence defects (proof only, no fixes).

Each `xfail(strict=True)` test states the CORRECT behavior and currently fails
because of the defect named in its reason. When the defect is fixed the test
XPASSes and strict mode turns that into a failure — then drop the marker.

Harness: `sequence_sim.py` (real loop / real output layer / real
output_on_off action, fake clock). Timelines are `(elapsed s, output, kind)`;
ON/OFF = command sent to the device, AUTO_OFF = output-layer safety timer.
"""
import os
import tempfile
import threading
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine

import aot.controllers.controller_trigger_sequence as seq_mod
import aot.tests.sequence_sim as sim_mod
from aot.databases.models import FunctionRuntimeState
from aot.tests.sequence_sim import EPOCH0, SequenceSim

H6 = 6 * 3600
NY = 'America/New_York'


@pytest.fixture
def sim(monkeypatch):
    paths = []

    def make(tz=None, **kw):
        fd, path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        eng = create_engine(f'sqlite:///{path}')
        FunctionRuntimeState.__table__.create(bind=eng)
        eng.dispose()
        paths.append(path)
        base = dict(start=H6, window=('06:00', '07:00'), period=600)
        base.update(kw)
        s = SequenceSim(monkeypatch, f'sqlite:///{path}', **base)
        if tz:
            # sequence_sim pins the controller clock to UTC; re-point it.
            monkeypatch.setattr(seq_mod, 'tz_of', lambda *a, **k: tz)
        return s
    yield make
    for p in paths:
        try:
            os.remove(p)
        except OSError:
            pass


def _offset(utc_dt):
    """sim start offset (seconds after EPOCH0) for an aware UTC datetime."""
    return utc_dt.timestamp() - EPOCH0


# ---------------------------------------------------------------------------
# S-1  Lengthening the running step mid-step: the output-layer timer still
#      carries the OLD length, so the valve closes early while the sequence
#      believes it is open.
# ---------------------------------------------------------------------------

@pytest.mark.xfail(strict=True, reason=(
    "S-1: refresh_settings() rebuilds current_schedule but never re-arms the "
    "output timer of the step already ON (turn_on_action sent old length+10s); "
    "V1 AUTO_OFFs at 310s although the step now ends at 500s"))
def test_s1_lengthening_running_step_keeps_valve_open_to_new_end(sim):
    s = sim(period=1200)
    s.step('a', 'V1', 300)
    s.step('b', 'V2', 300)
    s.at(100, lambda x: (x.set_step('a', action_duration=500.0), x.refresh()))
    s.run(1000)
    tl = s.timeline()
    assert (310, 'V1', 'AUTO_OFF') not in tl
    # V1 must stay open until the new step end, where b takes over.
    assert [e for e in tl if e[1] == 'V1'] == [(0, 'V1', 'ON'), (500, 'V1', 'OFF')]


# ---------------------------------------------------------------------------
# S-2  Changing the OUTPUT of a running step: OFF goes to the new output
#      (which was never switched on) and the old valve is left to its timer;
#      after a daemon restart the resync opens the new valve as well.
# ---------------------------------------------------------------------------

def test_s2_retargeting_running_step_switches_off_the_output_it_opened(sim):
    s = sim()
    s.step('a', 'V1', 300)
    s.step('b', 'V2', 300)
    s.output('V3')
    s.at(100, lambda x: (x.set_step('a', output='V3,0'), x.refresh()))
    s.run(599)
    tl = s.timeline()
    assert (300, 'V3', 'OFF') not in tl            # V3 was never opened
    assert (300, 'V1', 'OFF') in tl                # the valve it opened is closed by the sequence


def test_s2b_retarget_then_restart_does_not_open_a_second_valve(sim):
    s = sim()
    s.step('a', 'V1', 300)
    s.step('b', 'V2', 300)
    s.output('V3')
    s.at(100, lambda x: (x.set_step('a', output='V3,0'), x.restart_daemon()))
    s.run(599)
    assert (100, 'V3', 'ON') not in s.timeline()


def test_s2_control_no_edit_timeline_unchanged(sim):
    """Control for S-2: without an edit the step switches off the output it
    opened at its end, exactly as before."""
    s = sim()
    s.step('a', 'V1', 300)
    s.step('b', 'V2', 300)
    s.run(599)
    tl = s.timeline()
    assert (0, 'V1', 'ON') in tl and (300, 'V1', 'OFF') in tl
    assert (300, 'V2', 'ON') in tl
    assert not any(k == 'AUTO_OFF' for _, _, k in tl), tl


def test_s2_retarget_to_next_steps_output_still_closes_the_opened_valve(sim):
    """S-2, handover variant: step a (opened V1) is edited to V2, the output the
    next step uses. Handover must not read that as "same output, keep it on":
    V1 is closed by the sequence at 300, V2 is opened for step b."""
    s = sim()
    s.step('a', 'V1', 300)
    s.step('b', 'V2', 300)
    s.at(100, lambda x: (x.set_step('a', output='V2,0'), x.refresh()))
    s.run(599)
    tl = s.timeline()
    assert (300, 'V1', 'OFF') in tl, tl
    assert (300, 'V2', 'ON') in tl, tl


def test_s2b_control_restart_without_edit_reopens_nothing_new(sim):
    """Control for S-2b: a bare restart mid-step leaves the running valve as it
    was and opens no other output."""
    s = sim()
    s.step('a', 'V1', 300)
    s.step('b', 'V2', 300)
    s.output('V3')
    s.at(100, lambda x: x.restart_daemon())
    s.run(599)
    tl = s.timeline()
    assert not any(o == 'V3' for _, o, _ in tl), tl
    assert (300, 'V1', 'OFF') in tl or (300, 'V1', 'AUTO_OFF') in tl or \
        any(o == 'V1' and k in ('OFF', 'AUTO_OFF') and t <= 311 for t, o, k in tl), tl


# ---------------------------------------------------------------------------
# S-3  Deactivation whose OFF fails once is never retried — the thread exits.
# ---------------------------------------------------------------------------

def test_s3_deactivate_retries_a_failed_off(sim, monkeypatch):
    s = sim()
    s.step('a', 'V1', 300)
    s.step('b', 'V2', 300)
    fail_next = {'on': False}
    orig_off = sim_mod._FakeControl.output_off

    def flaky_off(self, output_id, output_channel=None, trigger_conditionals=True):
        if fail_next['on']:
            fail_next['on'] = False
            return (1, 'Pyro5 timeout')
        return orig_off(self, output_id, output_channel, trigger_conditionals)

    monkeypatch.setattr(sim_mod._FakeControl, 'output_off', flaky_off)
    s.at(350, lambda x: (fail_next.__setitem__('on', True), x.deactivate()))
    s.run(1300)
    v2 = [e for e in s.timeline() if e[1] == 'V2']
    off_t = next(t for t, _, k in v2 if k in ('OFF', 'AUTO_OFF'))
    assert off_t <= 350 + seq_mod.SequenceTriggerController.OFF_RETRY_INTERVAL_SEC + 1, v2


def test_s3_control_deactivate_without_failure_unchanged(sim):
    """Control for S-3: a clean deactivate switches the running step off at once,
    exactly as before."""
    s = sim()
    s.step('a', 'V1', 300)
    s.step('b', 'V2', 300)
    s.at(350, lambda x: x.deactivate())
    s.run(1300)
    tl = s.timeline()
    assert (350, 'V2', 'OFF') in tl, tl
    assert not any(o == 'V2' and k == 'AUTO_OFF' for _, o, k in tl), tl


def test_s3_off_that_never_succeeds_gives_up_at_the_limit(sim, monkeypatch):
    """S-3: a permanently failing OFF is retried at most OFF_MAX_ATTEMPTS times
    and then given up (the thread ends; the output-layer timer remains)."""
    s = sim()
    s.step('a', 'V1', 300)
    s.step('b', 'V2', 300)
    calls = []
    orig_off = sim_mod._FakeControl.output_off
    broken = {'on': False}

    def always_fail(self, output_id, output_channel=None, trigger_conditionals=True):
        if broken['on'] and output_id == 'V2':
            calls.append(output_id)
            return (1, 'relay gone')
        return orig_off(self, output_id, output_channel, trigger_conditionals)

    monkeypatch.setattr(sim_mod._FakeControl, 'output_off', always_fail)
    s.at(350, lambda x: (broken.__setitem__('on', True), x.deactivate()))
    s.run(1300)
    assert len(calls) == seq_mod.SequenceTriggerController.OFF_MAX_ATTEMPTS, calls


# ---------------------------------------------------------------------------
# S-4 / S-5  DST: the open/close decision (active_entry_now, wall minutes) and
#            the window bounds (_epoch_of_wall_minutes via wall_to_utc) disagree.
# ---------------------------------------------------------------------------

def test_dst_harness_sanity_normal_day_runs(sim):
    """Not a defect: same 02:00-03:00 NY window on a normal day runs twice."""
    t0 = datetime(2026, 3, 9, 6, 30, tzinfo=timezone.utc)   # start = 05:30 UTC = 01:30 EDT
    s = sim(tz=NY, start=_offset(t0 - timedelta(hours=1)), window=('02:00', '03:00'), period=1800)
    s.step('a', 'V1', 600)
    s.run(3 * 3600)
    assert sum(1 for e in s.timeline() if e[2] == 'ON') == 2


def test_s4_spring_forward_window_is_not_silently_skipped(sim):
    """S-4 (fixed): a window inside the spring-forward gap used to never open
    (wall minutes 02:00-02:59 do not exist). Now it opens at the resolved start
    (03:00 EDT, wall_to_utc convention) and lasts its configured hour."""
    t0 = datetime(2026, 3, 8, 6, 30, tzinfo=timezone.utc)   # 01:30 EST
    s = sim(tz=NY, start=_offset(t0), window=('02:00', '03:00'), period=1800)
    s.step('a', 'V1', 600)
    s.run(3 * 3600)
    assert any(k == 'ON' for _, _, k in s.timeline())


def test_s5_fall_back_window_runs_its_configured_length_once(sim):
    """S-5 (fixed): the 01:00-02:00 window on fall-back day used to stay open
    for both 01:00 hours (4 cycles). Now it is one real hour (06:00-07:00 UTC,
    the second, standard-time 01:00 — wall_to_utc convention)."""
    t0 = datetime(2026, 11, 1, 4, 30, tzinfo=timezone.utc)  # 00:30 EDT
    s = sim(tz=NY, start=_offset(t0), window=('01:00', '02:00'), period=1800)
    s.step('a', 'V1', 600)
    s.run(4 * 3600)
    assert sum(1 for e in s.timeline() if e[2] == 'ON') == 2, s.timeline()


def _ons(s):
    return [t for t, _, k in s.timeline() if k == 'ON']


def test_s4_gap_window_opens_at_resolved_start_for_its_configured_length(sim):
    t0 = datetime(2026, 3, 8, 6, 30, tzinfo=timezone.utc)   # 01:30 EST
    s = sim(tz=NY, start=_offset(t0), window=('02:00', '03:00'), period=1800)
    s.step('a', 'V1', 600)
    s.run(3 * 3600)
    # 07:00 UTC (= 03:00 EDT) is 1800 s after start; two cycles, 30 min apart.
    assert _ons(s) == [1800, 3600]


def test_spring_window_touching_gap_from_below_is_unchanged(sim):
    """01:00-02:00 on spring-forward day ends where the gap starts — one real hour."""
    t0 = datetime(2026, 3, 8, 5, 30, tzinfo=timezone.utc)   # 00:30 EST
    s = sim(tz=NY, start=_offset(t0), window=('01:00', '02:00'), period=1800)
    s.step('a', 'V1', 600)
    s.run(3 * 3600)
    assert _ons(s) == [1800, 3600]


def test_spring_window_touching_gap_from_above_is_unchanged(sim):
    """03:00-04:00 EDT starts where the gap ends — one real hour (07:00-08:00 UTC)."""
    t0 = datetime(2026, 3, 8, 6, 30, tzinfo=timezone.utc)   # 01:30 EST
    s = sim(tz=NY, start=_offset(t0), window=('03:00', '04:00'), period=1800)
    s.step('a', 'V1', 600)
    s.run(3 * 3600)
    assert _ons(s) == [1800, 3600]


@pytest.mark.parametrize('tz,t0', [
    # ordinary days: window 02:00-03:00 local, sim starts 30 min before it
    (NY, datetime(2026, 6, 10, 5, 30, tzinfo=timezone.utc)),        # 01:30 EDT
    (NY, datetime(2026, 1, 14, 6, 30, tzinfo=timezone.utc)),        # 01:30 EST
    ('Asia/Seoul', datetime(2026, 6, 9, 16, 30, tzinfo=timezone.utc)),  # 01:30 KST
    ('Asia/Seoul', datetime(2026, 3, 7, 16, 30, tzinfo=timezone.utc)),  # NY DST eve, KST
])
def test_ordinary_day_window_opens_and_closes_as_before(sim, tz, t0):
    s = sim(tz=tz, start=_offset(t0), window=('02:00', '03:00'), period=1800)
    s.step('a', 'V1', 600)
    s.run(3 * 3600)
    assert _ons(s) == [1800, 3600]


def test_berlin_spring_gap_window_still_runs(sim):
    """Berlin 2026-03-29: 02:00 CET -> 03:00 CEST (01:00 UTC). Window 02:00-03:00
    opens at 03:00 CEST (01:00 UTC) and lasts one hour."""
    t0 = datetime(2026, 3, 29, 0, 30, tzinfo=timezone.utc)   # 01:30 CET
    s = sim(tz='Europe/Berlin', start=_offset(t0), window=('02:00', '03:00'), period=1800)
    s.step('a', 'V1', 600)
    s.run(3 * 3600)
    assert _ons(s) == [1800, 3600]


def test_berlin_fall_back_window_runs_once(sim):
    """Berlin 2026-10-25: 03:00 CEST -> 02:00 CET (01:00 UTC). Window 02:00-03:00
    is the second (CET) 02:00 hour, 01:00-02:00 UTC — two cycles, not four."""
    t0 = datetime(2026, 10, 24, 23, 30, tzinfo=timezone.utc)  # 01:30 CEST
    s = sim(tz='Europe/Berlin', start=_offset(t0), window=('02:00', '03:00'), period=1800)
    s.step('a', 'V1', 600)
    s.run(4 * 3600)
    assert _ons(s) == [5400, 7200]


# ---------------------------------------------------------------------------
# S-6  APScheduler: coalesce=True silently drops all but the latest missed run;
#      only the latest is checked against misfire_grace_time, so the earlier
#      skipped runs never produce EVENT_JOB_MISSED and are recorded nowhere.
# ---------------------------------------------------------------------------

def _noop_job():
    return {'status': 'success', 'call_state': 'executed'}


def test_s6_control_coalesce_still_runs_once_and_emits_no_extra_events(monkeypatch, tmp_path):
    """Control for S-6: the production scheduler config is unchanged — after ~2 h
    down an hourly job runs ONCE (coalesce) and APScheduler emits no MISSED event
    for the dropped runs. The fix records them; it does not change execution."""
    from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_MISSED
    import aot.ai.services.ai_scheduler_service as svc

    monkeypatch.setattr(svc, 'SCHEDULER_DB_PATH', f"sqlite:///{tmp_path / 'sched.db'}")
    monkeypatch.setattr(svc, '_scheduler', None)
    monkeypatch.setattr(svc, '_flask_app', None)   # real listeners return early
    sched = svc.get_scheduler()                     # the production configuration

    events, done = [], threading.Event()

    def capture(ev):
        events.append(ev.code)
        if ev.code == EVENT_JOB_EXECUTED:
            done.set()
    sched.add_listener(capture, EVENT_JOB_EXECUTED | EVENT_JOB_MISSED)

    now = datetime.now(timezone.utc)
    sched.start(paused=True)
    try:
        sched.add_job(_noop_job, trigger='interval', hours=1, id='scheduler_meta_999',
                      next_run_time=now - timedelta(hours=2, seconds=10))
        sched.resume()
        assert done.wait(10), 'job never ran'
    finally:
        sched.shutdown(wait=True)
        monkeypatch.setattr(svc, '_scheduler', None)

    assert events == [EVENT_JOB_EXECUTED], events


def test_s6_skipped_fire_times_interval_and_cron():
    """S-6: the runs between the previous run and this one are found."""
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger
    import aot.ai.services.ai_scheduler_service as svc

    t0 = datetime(2026, 12, 19, 0, 0, tzinfo=timezone.utc)
    hourly = IntervalTrigger(hours=1, start_date=t0, timezone='UTC')
    prev = t0 + timedelta(seconds=1)                    # last real run (just after 00:00)
    this = t0 + timedelta(hours=3)                      # the coalesced run (03:00)
    got = svc._skipped_fire_times(hourly, prev, this)
    assert got == [t0 + timedelta(hours=1), t0 + timedelta(hours=2)], got

    daily_6 = CronTrigger(hour=6, minute=0, timezone='Asia/Seoul')
    prev = datetime(2026, 12, 16, 21, 0, 2, tzinfo=timezone.utc)   # 12-17 06:00 KST run
    this = datetime(2026, 12, 19, 21, 0, tzinfo=timezone.utc)      # 12-20 06:00 KST
    assert len(svc._skipped_fire_times(daily_6, prev, this)) == 2

    # DB naive UTC for the previous run is read as UTC
    naive_prev = (t0 + timedelta(seconds=1)).replace(tzinfo=None)
    assert len(svc._skipped_fire_times(hourly, naive_prev, t0 + timedelta(hours=3))) == 2


def test_s6_no_gap_records_nothing():
    """Control for S-6: consecutive runs (no downtime) → nothing skipped; unknown
    previous run (first ever run) → nothing skipped."""
    from apscheduler.triggers.interval import IntervalTrigger
    import aot.ai.services.ai_scheduler_service as svc

    t0 = datetime(2026, 12, 19, 0, 0, tzinfo=timezone.utc)
    hourly = IntervalTrigger(hours=1, start_date=t0, timezone='UTC')
    assert svc._skipped_fire_times(hourly, t0 + timedelta(seconds=1),
                                   t0 + timedelta(hours=1)) == []
    assert svc._skipped_fire_times(hourly, None, t0 + timedelta(hours=1)) == []
    assert svc._skipped_fire_times(None, t0, t0 + timedelta(hours=5)) == []


def test_s6_listener_records_skipped_runs_first(monkeypatch):
    """S-6: the executed listener puts the skipped runs at the FRONT of the
    result (it is cut at 2000 chars) and keeps the state COMPLETED (it ran)."""
    from contextlib import nullcontext
    from apscheduler.triggers.interval import IntervalTrigger
    import aot.ai.services.ai_scheduler_service as svc
    from aot.databases.models import scheduler as sched_models

    t0 = datetime(2026, 12, 19, 0, 0, tzinfo=timezone.utc)
    meta = SimpleNamespace(executed_at=(t0 + timedelta(seconds=1)).replace(tzinfo=None))
    monkeypatch.setattr(sched_models, 'SchedulerJobMeta',
                        SimpleNamespace(query=SimpleNamespace(get=lambda _id: meta)))
    job = SimpleNamespace(trigger=IntervalTrigger(hours=1, start_date=t0, timezone='UTC'))
    monkeypatch.setattr(svc, '_scheduler', SimpleNamespace(get_job=lambda _id: job))
    monkeypatch.setattr(svc, '_flask_app', SimpleNamespace(app_context=nullcontext))
    recorded = []
    monkeypatch.setattr(svc.AISchedulerService, 'update_job_state',
                        staticmethod(lambda jid, state, execution_result=None:
                                     recorded.append((jid, state, execution_result))))

    ev = SimpleNamespace(job_id='scheduler_meta_7', exception=None,
                         retval={'status': 'success', 'call_state': 'executed'},
                         scheduled_run_time=t0 + timedelta(hours=3))
    svc._job_event_listener(ev)

    (jid, state, result), = recorded
    assert state == svc.JOB_STATE_COMPLETED
    assert result.startswith('MISSED 2 earlier run(s)'), result
