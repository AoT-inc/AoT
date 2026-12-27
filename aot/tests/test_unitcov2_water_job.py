# coding=utf-8
"""`aot/utils/water_job.py` — 물 결과를 저장하는 예약 작업.

규칙(ops-archive 「물 결과는 저장하지만 계산은 plot_water 하나」): 닫힌 것만 쓰고, 멱등이며, 닫힌 날은 다시 풀지 않는다.
I/O 경계(water_store 의 Influx 읽기·쓰기, plot_water 의 회로 계산, 시간대 조회)만 대체한다.
"""
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
import pytz

from aot.functions.utils.water_net import result as R
from aot.utils import water_job as J
from aot.utils import water_net_link, water_store

TZ = pytz.timezone('Asia/Seoul')   # tz_of 가 내는 것과 같은 pytz 개체
DAY = date(2026, 3, 10)
A = datetime(2026, 3, 9, 15, 0, tzinfo=timezone.utc).timestamp()   # 서울 3/10 0시
B = A + 86400.0
HOUR = 3600.0


def _plot(started=None, ended=None, uid='plot-1'):
    return SimpleNamespace(unique_id=uid, started_on=started, ended_on=ended)


def _run(t0, t1, out='o1', litres=100.0, design=120.0, rev='rev1', fed=True):
    return {'output_id': out, 't0': t0, 't1': t1, 'seconds': t1 - t0, 'litres': litres,
            'design_litres': design, 'network_rev': rev, 'fed': fed}


class Store:
    """water_store 의 읽기·쓰기를 기억하는 대역."""

    def __init__(self, kept=None, closed_days=()):
        self.kept = kept or []
        self.closed_days = list(closed_days)
        self.run_writes = []
        self.day_writes = []

    def install(self, mp):
        mp.setattr(water_store, 'read_runs', lambda pid, a, b: list(self.kept))
        mp.setattr(water_store, 'write_runs', lambda pid, rows, now=None: self.run_writes.append(list(rows)))
        mp.setattr(water_store, 'write_day', lambda pid, a, v, rev: self.day_writes.append((a, v, rev)))
        mp.setattr(water_store, 'read_days', lambda pid, a, b: {d: {} for d in self.closed_days})


def _solved(rows, area=1000.0):
    return SimpleNamespace(result={'runs': rows}, flows=['f'], tally=R.Tally(), area_m2=area)


@pytest.fixture
def store(monkeypatch):
    s = Store()
    s.install(monkeypatch)
    monkeypatch.setattr('aot.utils.timekit.tz_of', lambda where, *a, **k: TZ)
    return s


def _plot_water(monkeypatch, water):
    seen = []

    def fake(plot, t0, t1, tz, **kw):
        seen.append((t0, t1, kw))
        return water
    monkeypatch.setattr(water_net_link, 'plot_water', fake)
    return seen


class TestSmallHelpers:
    def test_closed_horizon_rounds_down_to_the_hour(self):
        assert J.closed_horizon(3 * HOUR + 3599.9) == 3 * HOUR
        assert J.closed_horizon(3 * HOUR) == 3 * HOUR

    def test_enabled_unless_switched_off(self, monkeypatch):
        monkeypatch.delenv('AOT_WATER_JOB', raising=False)
        assert J.enabled() is True
        monkeypatch.setenv('AOT_WATER_JOB', '0')
        assert J.enabled() is False

    def test_close_grace_is_the_shared_twelve_hours(self):
        assert J.CLOSE_GRACE_S == 12 * HOUR


class TestStoreDay:
    def test_day_in_the_future_is_skipped(self, store, monkeypatch):
        seen = _plot_water(monkeypatch, _solved([]))
        out = J.store_day(_plot(), DAY, TZ, A - 1)         # 지금이 그 날 시작 전
        assert out['skipped'] == 'future' and out['closed'] is False
        assert seen == []

    def test_no_flow_when_plot_has_no_water_parts(self, store, monkeypatch):
        _plot_water(monkeypatch, SimpleNamespace(result=None, flows=[], tally=None, area_m2=None))
        assert J.store_day(_plot(), DAY, TZ, B + 20 * HOUR)['skipped'] == 'no-flow'

    def test_unsolved_when_flows_exist_but_no_result(self, store, monkeypatch):
        _plot_water(monkeypatch, SimpleNamespace(result=None, flows=['x'], tally=None, area_m2=None))
        assert J.store_day(_plot(), DAY, TZ, B + 20 * HOUR)['skipped'] == 'unsolved'
        assert store.run_writes == [] and store.day_writes == []

    def test_open_day_writes_only_runs_finished_before_the_hour(self, store, monkeypatch):
        now = A + 10 * HOUR + 1200                       # 10시 20분
        done = _run(A + HOUR, A + 2 * HOUR)
        running = _run(A + 9 * HOUR, A + 10 * HOUR + 600)  # 정시(10시)를 넘겨 끝남 → 진행 중
        seen = _plot_water(monkeypatch, _solved([done, running]))
        out = J.store_day(_plot(), DAY, TZ, now)
        assert out['closed'] is False and out['runs'] == 1 and out['runs_written'] == 1
        assert store.run_writes == [[done]] and store.day_writes == []
        # 계산 구간은 정시까지로 잘라 푼다, 저장값 경로는 끈다(계산은 plot_water 하나)
        assert seen[0][1] == J._text(A + 10 * HOUR)
        assert seen[0][2] == {'full': True, 'stored': False}

    def test_already_stored_run_is_not_written_again(self, store, monkeypatch):
        old = _run(A + HOUR, A + 2 * HOUR)
        store.kept = [dict(old, litres=1.0)]
        _plot_water(monkeypatch, _solved([old]))
        out = J.store_day(_plot(), DAY, TZ, A + 10 * HOUR)
        assert out['runs_written'] == 0 and store.run_writes == []

    def test_day_closes_only_after_grace_and_all_runs_done(self, store, monkeypatch):
        r = _run(A + HOUR, A + 2 * HOUR)
        _plot_water(monkeypatch, _solved([r]))
        # 다음 날 11:59 → 아직(12시간 미만)
        assert J.store_day(_plot(), DAY, TZ, B + 11 * HOUR + 3599)['closed'] is False
        # 다음 날 12:00 정각 → 닫힘, 일 합계 기록
        out = J.store_day(_plot(), DAY, TZ, B + 12 * HOUR)
        assert out['closed'] is True and out['litres'] == 100.0 and out['design_litres'] == 120.0
        a, values, rev = store.day_writes[-1]
        assert a == A and rev == 'rev1' and values[0] == 100.0

    def test_day_with_unfinished_run_stays_open_even_after_grace(self, store, monkeypatch):
        # 닫힌 실행 수 != 전체 실행 수 → 닫지 않는다(밤새 도는 실행이 나중에 도착하는 경우)
        late = _run(B - HOUR, B + 13 * HOUR)
        _plot_water(monkeypatch, _solved([late]))
        out = J.store_day(_plot(), DAY, TZ, B + 12 * HOUR)
        assert out['closed'] is False and store.day_writes == []

    def test_closed_day_with_no_runs_writes_known_zero(self, store, monkeypatch):
        _plot_water(monkeypatch, _solved([]))
        out = J.store_day(_plot(), DAY, TZ, B + 12 * HOUR)
        assert out['closed'] is True and out['litres'] == 0.0
        assert store.day_writes[-1][1][0] == 0.0 and store.day_writes[-1][2] == ''

    def test_mixed_network_revisions_are_labelled_mixed(self, store, monkeypatch):
        rows = [_run(A, A + HOUR, rev='r1'), _run(A + 2 * HOUR, A + 3 * HOUR, rev='r2')]
        _plot_water(monkeypatch, _solved(rows))
        J.store_day(_plot(), DAY, TZ, B + 12 * HOUR)
        assert store.day_writes[-1][2] == R.MIXED_REV

    def test_unfed_runs_do_not_decide_the_revision(self, store, monkeypatch):
        rows = [_run(A, A + HOUR, rev='r1', fed=True), _run(A + 2 * HOUR, A + 3 * HOUR, rev='zz', fed=False)]
        _plot_water(monkeypatch, _solved(rows))
        J.store_day(_plot(), DAY, TZ, B + 12 * HOUR)
        assert store.day_writes[-1][2] == 'r1'

    def test_closing_uses_stored_run_values_over_recomputed(self, store, monkeypatch):
        # 과거를 다시 쓰지 않는다: 저장된 실행이 있으면 그 값으로 합친다
        r = _run(A + HOUR, A + 2 * HOUR, litres=100.0)
        store.kept = [dict(r, litres=40.0, design_litres=50.0)]
        _plot_water(monkeypatch, _solved([r]))
        out = J.store_day(_plot(), DAY, TZ, B + 12 * HOUR)
        assert out['litres'] == 40.0 and out['design_litres'] == 50.0

    def test_write_false_computes_without_writing(self, store, monkeypatch):
        _plot_water(monkeypatch, _solved([_run(A, A + HOUR)]))
        out = J.store_day(_plot(), DAY, TZ, B + 12 * HOUR, write=False)
        assert out['closed'] is True and out['runs_written'] == 1
        assert store.run_writes == [] and store.day_writes == []


class TestProcessPlot:
    def _spy(self, monkeypatch):
        days = []
        monkeypatch.setattr(J, 'store_day', lambda plot, day, tz, now, write=True: days.append(day) or {'day': day})
        return days

    def test_default_catches_up_three_days_plus_today(self, store, monkeypatch):
        days = self._spy(monkeypatch)
        J.process_plot(_plot(), now=B + 3 * HOUR)            # 서울 3/11 정오 무렵
        assert days == [date(2026, 3, 8), date(2026, 3, 9), date(2026, 3, 10), date(2026, 3, 11)]

    def test_days_already_closed_are_skipped(self, store, monkeypatch):
        days = self._spy(monkeypatch)
        store.closed_days = [A]                               # 3/10 닫힘 표식
        J.process_plot(_plot(), now=B + 3 * HOUR, since_day=DAY, until_day=date(2026, 3, 11))
        assert days == [date(2026, 3, 11)]

    def test_since_is_clamped_to_plot_start_and_until_to_plot_end(self, store, monkeypatch):
        days = self._spy(monkeypatch)
        J.process_plot(_plot(started=date(2026, 3, 10), ended=date(2026, 3, 10)), now=B + 3 * HOUR,
                       since_day=date(2026, 3, 1))
        assert days == [DAY]

    def test_empty_when_range_is_inverted(self, store, monkeypatch):
        days = self._spy(monkeypatch)
        out = J.process_plot(_plot(started=date(2026, 3, 20)), now=B, until_day=DAY)
        assert out == [] and days == []

    def test_until_never_passes_today(self, store, monkeypatch):
        days = self._spy(monkeypatch)
        J.process_plot(_plot(), now=A + HOUR, since_day=DAY, until_day=date(2026, 3, 20))
        assert days == [DAY]

    def test_local_today_follows_plot_timezone_not_utc(self, store, monkeypatch):
        # UTC 로는 3/9 16:00 이지만 서울은 3/10 01:00 → 오늘은 3/10
        days = self._spy(monkeypatch)
        J.process_plot(_plot(), now=A + HOUR, since_day=date(2026, 3, 9))
        assert days == [date(2026, 3, 9), DAY]

    def test_new_york_dst_day_uses_23_hour_bounds(self, monkeypatch):
        # 2026-03-08 미국 서머타임 시작일: 하루 길이가 23시간
        a, b = water_store.day_bounds(date(2026, 3, 8), pytz.timezone('America/New_York'))
        assert b - a == 23 * HOUR


class TestPlotsToStore:
    def test_filters_ended_plots_older_than_catchup(self, monkeypatch):
        plots = [SimpleNamespace(unique_id='a', ended_on=None),
                 SimpleNamespace(unique_id='b', ended_on=date(2026, 3, 1)),
                 SimpleNamespace(unique_id='c', ended_on=date(2026, 3, 10))]

        class Q:
            filtered = None

            def filter(self, cond):
                Q.filtered = cond
                return self

            def all(self):
                return plots

        from aot.databases import models
        monkeypatch.setattr(models, 'GeoPlot', SimpleNamespace(query=Q(), unique_id=SimpleNamespace(
            in_=lambda ids: ('in', list(ids)))))
        got = J.plots_to_store(date(2026, 3, 5))
        assert [p.unique_id for p in got] == ['a', 'c']
        assert Q.filtered is None
        J.plots_to_store(date(2026, 3, 5), plot_ids=['a'])
        assert Q.filtered is not None


class TestRunDue:
    def test_returns_empty_when_already_running(self):
        assert J._run_lock.acquire(blocking=False)
        try:
            assert J.run_due(now=B) == []
        finally:
            J._run_lock.release()

    def test_busy_machine_defers_after_one_check(self, monkeypatch):
        from aot.utils.fc_cal import job as load
        calls = []
        monkeypatch.setattr(load, 'busy', lambda name: calls.append(name) or True)
        monkeypatch.setattr(J, 'plots_to_store', lambda since, ids=None: [_plot(uid='a'), _plot(uid='b')])
        monkeypatch.setattr(J, 'process_plot', lambda *a, **k: pytest.fail('must not run when busy'))
        assert J.run_due(now=B, sleep_between=0) == []
        assert calls == ['water_job']
        assert not J._run_lock.locked()

    def test_one_plot_failure_does_not_block_the_next(self, monkeypatch):
        from aot.aot_flask import extensions
        from aot.utils.fc_cal import job as load
        monkeypatch.setattr(load, 'busy', lambda name: False)
        monkeypatch.setattr(J, 'plots_to_store', lambda since, ids=None: [_plot(uid='bad'), _plot(uid='ok')])
        rolled = []
        monkeypatch.setattr(extensions.db.session, 'rollback', lambda: rolled.append(1), raising=False)

        def fake(plot, now, since, write=True):
            if plot.unique_id == 'bad':
                raise RuntimeError('boom')
            return [{'plot': plot.unique_id}]
        monkeypatch.setattr(J, 'process_plot', fake)
        out = J.run_due(now=B, sleep_between=0)
        assert out == [{'plot': 'ok'}] and rolled == [1]
        assert not J._run_lock.locked()

    def test_skip_busy_false_ignores_load_and_default_window_is_four_days(self, monkeypatch):
        from aot.utils.fc_cal import job as load
        monkeypatch.setattr(load, 'busy', lambda name: pytest.fail('should not be asked'))
        asked = []
        monkeypatch.setattr(J, 'plots_to_store', lambda since, ids=None: asked.append(since) or [])
        J.run_due(now=B, skip_busy=False, sleep_between=0)
        assert asked == [datetime.fromtimestamp(B, timezone.utc).date() - __import__('datetime').timedelta(days=4)]


class TestRunInThread:
    def test_not_started_when_disabled(self, monkeypatch):
        monkeypatch.setenv('AOT_WATER_JOB', '0')
        assert J.run_in_thread(object()) is None

    def test_not_started_when_lock_held(self, monkeypatch):
        monkeypatch.delenv('AOT_WATER_JOB', raising=False)
        assert J._run_lock.acquire(blocking=False)
        try:
            assert J.run_in_thread(object()) is None
        finally:
            J._run_lock.release()

    def test_thread_runs_job_inside_app_context(self, monkeypatch):
        from aot.utils.fc_cal import job as load
        monkeypatch.delenv('AOT_WATER_JOB', raising=False)
        monkeypatch.setattr(load, 'lower_priority', lambda: None)
        events = []

        class App:
            def app_context(self):
                class C:
                    def __enter__(s):
                        events.append('enter')

                    def __exit__(s, *a):
                        events.append('exit')
                return C()
        monkeypatch.setattr(J, 'run_due', lambda: events.append('run') or [
            {'runs_written': 2, 'closed': True}, {'runs_written': 1}])
        t = J.run_in_thread(App())
        t.join(5)
        assert events == ['enter', 'run', 'exit']

    def test_thread_swallows_job_failure(self, monkeypatch):
        from aot.utils.fc_cal import job as load
        monkeypatch.delenv('AOT_WATER_JOB', raising=False)
        monkeypatch.setattr(load, 'lower_priority', lambda: None)

        class App:
            def app_context(self):
                raise RuntimeError('no ctx')
        t = J.run_in_thread(App())
        t.join(5)
        assert not t.is_alive()
