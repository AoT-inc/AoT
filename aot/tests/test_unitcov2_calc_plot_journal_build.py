# coding=utf-8
"""일지 빌드 수명주기(plot_journal.build) — 비용 게이트, 죽은 빌드 회수, 백그라운드 채움.

임시 SQLite 앱. Influx·장치 해석(계산 모듈)은 경계로 보고 가짜로 바꾼다.
"""
import threading
from datetime import date, datetime, timedelta

import pytest
import pytz

from aot.config import ProdConfig
from aot.aot_flask.geo.plot_journal import build as B
from aot.utils.timekit import parse_utc

NOW = parse_utc(datetime(2026, 12, 1, 12, 0, tzinfo=pytz.utc))


@pytest.fixture
def app(tmp_path):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = 'sqlite:///%s' % (tmp_path / 'journal.db')
        TESTING = True
        WTF_CSRF_ENABLED = False

    application = create_app(config=_Config)
    with application.app_context():
        db.create_all()
    yield application
    with application.app_context():
        db.session.remove()


def _journal(status='pending', started_at=None, uid=None, **kw):
    from aot.aot_flask.extensions import db
    from aot.databases.models import GeoJournal
    row = GeoJournal(target_type='plot', target_id='plot-1', period_start=date(2026, 5, 1),
                     period_end=date(2026, 5, 10), status=status, started_at=started_at, **kw)
    if uid:
        row.unique_id = uid
    db.session.add(row)
    db.session.commit()
    return row.unique_id


def _get(uid):
    from aot.databases.models import GeoJournal
    from aot.aot_flask.extensions import db
    db.session.expire_all()
    return GeoJournal.query.filter_by(unique_id=uid).first()


# ------------------------------------------------------------ 비용 게이트
@pytest.fixture
def cost(monkeypatch):
    """채널 수만 정해 주면 estimate_journal_cost 가 같은 식으로 센다."""
    state = {'sensors': ['s1'], 'actuators': [], 'counts': (0, 0)}
    monkeypatch.setattr(B, 'resolve_target_row', lambda t, i: object())
    monkeypatch.setattr(B, 'resolve_devices',
                        lambda t, row: (state['sensors'], state['actuators'], [], None))
    monkeypatch.setattr(B, 'count_channels_detail', lambda ids, m=None: state['counts'])
    return state


def test_cost_counts_three_queries_per_environment_channel_and_one_per_control(cost):
    cost['counts'] = (4, 0)
    cost['actuators'] = [{'output_id': 'o1'}, {'output_id': 'o2'}, {'output_id': None}, {}]
    r = B.estimate_journal_cost('plot', 'p', date(2026, 5, 1), date(2026, 5, 10))
    assert r['ok'] is True and r['reason'] is None
    assert r['days'] == 10
    assert r['control_channels'] == 2          # output_id 없는 항목은 세지 않는다
    assert r['queries'] == 4 * 3 + 2
    assert r['rows'] == (4 * 3 + 2) * 10 * 24  # 시간 버킷 24개/일


def test_cost_circular_channels_cost_one_raw_query_not_three(cost):
    cost['counts'] = (5, 2)
    r = B.estimate_journal_cost('plot', 'p', date(2026, 5, 1), date(2026, 5, 1))
    assert r['queries'] == 3 * 3 + 2 and r['days'] == 1
    assert r['rows'] > r['queries'] * 24  # 원자료 채널은 행이 더 많이 잡힌다


def test_cost_period_limit_is_inclusive_at_1100_days(cost):
    cost['counts'] = (0, 0)
    start = date(2023, 1, 1)
    ok = B.estimate_journal_cost('plot', 'p', start, start + timedelta(days=1099))
    assert ok['days'] == 1100 and ok['ok'] is True
    bad = B.estimate_journal_cost('plot', 'p', start, start + timedelta(days=1100))
    assert bad['days'] == 1101 and bad['reason'] == 'period-too-long' and bad['ok'] is False


def test_cost_query_limit_is_inclusive_at_240(cost):
    cost['counts'] = (80, 0)    # 80 * 3 = 240
    assert B.estimate_journal_cost('plot', 'p', date(2026, 5, 1), date(2026, 5, 1))['ok'] is True
    cost['counts'] = (81, 0)
    r = B.estimate_journal_cost('plot', 'p', date(2026, 5, 1), date(2026, 5, 1))
    assert r['reason'] == 'too-many-channels'


def test_cost_row_limit_rejects_long_periods_even_when_query_count_is_small(cost):
    # 41 쿼리 x 24 버킷 x 일수 > 500,000 은 약 508 일부터
    cost['counts'] = (13, 0)
    cost['actuators'] = [{'output_id': 'o1'}, {'output_id': 'o2'}]
    start = date(2025, 1, 1)
    r_ok = B.estimate_journal_cost('plot', 'p', start, start + timedelta(days=200))
    assert r_ok['queries'] == 41 and r_ok['reason'] is None
    r_bad = B.estimate_journal_cost('plot', 'p', start, start + timedelta(days=600))
    assert r_bad['reason'] == 'too-much-data'
    assert r_bad['rows'] > B.MAX_JOURNAL_ROWS


def test_cost_reason_priority_is_period_then_queries_then_rows(cost):
    cost['counts'] = (200, 0)
    start = date(2020, 1, 1)
    r = B.estimate_journal_cost('plot', 'p', start, start + timedelta(days=2000))
    assert r['reason'] == 'period-too-long'


def test_cost_passes_measurement_selection_through_to_the_channel_counter(cost, monkeypatch):
    seen = {}

    def counter(ids, m=None):
        seen['m'] = m
        return (1, 0)
    monkeypatch.setattr(B, 'count_channels_detail', counter)
    B.estimate_journal_cost('plot', 'p', date(2026, 5, 1), date(2026, 5, 2), measurements=['temperature'])
    assert seen['m'] == ['temperature']


def test_cost_unknown_target_raises_value_error_from_resolver(monkeypatch, app):
    with app.app_context():
        with pytest.raises(ValueError):
            B.estimate_journal_cost('plot', 'missing', date(2026, 5, 1), date(2026, 5, 2))
        with pytest.raises(ValueError):
            B.estimate_journal_cost('nonsense', 'x', date(2026, 5, 1), date(2026, 5, 2))


# ------------------------------------------------------------ first_data_at
class _Rec:
    def __init__(self, t):
        self._t = t

    def get_time(self):
        return self._t


class _Table:
    def __init__(self, *times):
        self.records = [_Rec(t) for t in times]


@pytest.fixture
def first_env(app, monkeypatch):
    from aot.aot_flask.extensions import db
    from aot.databases.models import DeviceMeasurements
    import aot.utils.influx as influx
    import aot.utils.timekit as tk

    ctx = app.app_context()
    ctx.push()
    for i in range(1, 4):
        db.session.add(DeviceMeasurements(device_id='sens%d' % i, channel=i))
    db.session.commit()
    state = {'sensors': ['sens1', 'sens2'], 'actuators': [], 'queries': []}
    monkeypatch.setattr(B, 'resolve_target_row', lambda t, i: object())
    monkeypatch.setattr(B, 'resolve_devices',
                        lambda t, row: (state['sensors'], state['actuators'], [], None))
    monkeypatch.setattr(B, '_channel_info', lambda dm: (dm.channel, 'C', 'temp', 'temperature'))
    monkeypatch.setattr(tk, 'tz_of', lambda target: pytz.timezone('Asia/Seoul'))
    state['tables'] = {}

    def fake_query(unit, device_id, channel=None, measure=None, value=None):
        state['queries'].append((unit, device_id, channel, measure, value))
        res = state['tables'].get(device_id)
        if isinstance(res, Exception):
            raise res
        return res
    monkeypatch.setattr(influx, 'query_string', fake_query)
    yield state
    ctx.pop()


def test_first_data_at_returns_earliest_record_as_local_date(first_env):
    # 2026-05-01 15:30 UTC = 2026-05-02 00:30 KST -> 현지 날짜는 5/2
    early = datetime(2026, 5, 1, 15, 30, tzinfo=pytz.utc)
    late = datetime(2026, 6, 1, 0, 0, tzinfo=pytz.utc)
    first_env['tables'] = {'sens1': [_Table(late)], 'sens2': [_Table(early, late)]}
    assert B.first_data_at('plot', 'p1') == date(2026, 5, 2)
    assert all(q[4] == 'FIRST' for q in first_env['queries'])


def test_first_data_at_none_without_any_device(first_env):
    first_env['sensors'] = []
    first_env['actuators'] = [{'output_id': None}, {}]
    assert B.first_data_at('plot', 'p1') is None
    assert first_env['queries'] == []


def test_first_data_at_none_when_no_record_has_a_time(first_env):
    first_env['tables'] = {'sens1': [_Table(None)], 'sens2': None}
    assert B.first_data_at('plot', 'p1') is None


def test_first_data_at_skips_channels_whose_query_fails(first_env):
    t = datetime(2026, 3, 3, 3, 0, tzinfo=pytz.utc)
    first_env['tables'] = {'sens1': RuntimeError('influx down'), 'sens2': [_Table(t)]}
    assert B.first_data_at('plot', 'p1') == date(2026, 3, 3)


def test_first_data_at_only_samples_the_first_max_channels(first_env):
    first_env['sensors'] = ['sens1', 'sens2', 'sens3']
    t = datetime(2026, 3, 3, 3, 0, tzinfo=pytz.utc)
    first_env['tables'] = {d: [_Table(t)] for d in ('sens1', 'sens2', 'sens3')}
    B.first_data_at('plot', 'p1', max_channels=2)
    assert len(first_env['queries']) == 2


def test_first_data_at_skips_channels_without_a_unit_and_does_not_count_them(first_env, monkeypatch):
    first_env['sensors'] = ['sens1', 'sens2', 'sens3']
    t = datetime(2026, 3, 3, 3, 0, tzinfo=pytz.utc)
    first_env['tables'] = {'sens2': [_Table(t)], 'sens3': [_Table(t)]}
    monkeypatch.setattr(B, '_channel_info',
                        lambda dm: (dm.channel, None if dm.device_id == 'sens1' else 'C', 'x', None))
    B.first_data_at('plot', 'p1', max_channels=1)
    assert [q[1] for q in first_env['queries']] == ['sens2']


def test_first_data_at_includes_actuator_channels(first_env):
    first_env['sensors'] = []
    first_env['actuators'] = [{'output_id': 'sens3'}]
    t = datetime(2026, 3, 3, 3, 0, tzinfo=pytz.utc)
    first_env['tables'] = {'sens3': [_Table(t)]}
    assert B.first_data_at('plot', 'p1') == date(2026, 3, 3)


# ------------------------------------------------------------ 죽은 빌드 회수
@pytest.fixture
def clock(monkeypatch):
    import aot.utils.timekit as tk
    monkeypatch.setattr(tk, 'utc_now', lambda: NOW)


def test_reclaim_marks_only_old_running_rows_as_interrupted(app, clock):
    naive_now = NOW.replace(tzinfo=None)
    with app.app_context():
        old = _journal('running', naive_now - timedelta(minutes=31))
        edge = _journal('running', naive_now - timedelta(minutes=30))   # 경계: 아직 살아 있다
        fresh = _journal('running', naive_now - timedelta(minutes=5))
        no_start = _journal('running', None)
        pending = _journal('pending', naive_now - timedelta(days=3))
        done = _journal('done', naive_now - timedelta(days=3))
        assert B.reclaim_stale_builds() == 1
        assert _get(old).status == 'error' and _get(old).error_message == 'build-interrupted'
        for uid, st in ((edge, 'running'), (fresh, 'running'), (no_start, 'running'),
                        (pending, 'pending'), (done, 'done')):
            assert _get(uid).status == st
        assert B.reclaim_stale_builds() == 0   # 멱등


def test_reclaim_honours_custom_minutes(app, clock):
    naive_now = NOW.replace(tzinfo=None)
    with app.app_context():
        uid = _journal('running', naive_now - timedelta(minutes=10))
        assert B.reclaim_stale_builds(minutes=5) == 1
        assert _get(uid).status == 'error'


# ------------------------------------------------------------ 백그라운드 채움
DATA = {'granularity': 'day', 'target': {'name': 'T' * 200, 'tz_name': 'Asia/Seoul'},
        'buckets': [{'notes': [1, 2], 'empty': False, 'start': date(2026, 5, 1)},
                    {'notes': [], 'empty': True}]}


def _patch_build(monkeypatch, fn):
    monkeypatch.setattr(B, 'build_journal_for_target', fn)


def test_build_with_wait_fills_row_and_marks_done(app, monkeypatch):
    seen = {}

    def fake(tt, tid, ps, pe, measurements=None, granularity=None):
        seen.update(args=(tt, tid, ps, pe), m=measurements, g=granularity)
        return DATA
    _patch_build(monkeypatch, fake)
    with app.app_context():
        uid = _journal('pending')
        B._run_journal_build(app, uid, measurements=['t'], granularity='week', wait=True)
        row = _get(uid)
        assert row.status == 'done' and row.is_ready()
        assert row.tz_name == 'Asia/Seoul'
        assert len(row.title) == 160                      # 제목은 160자로 자른다
        assert row.error_message is None
        assert row.data['buckets'][0]['start'] == '2026-05-01'   # date 는 isoformat
        assert row.started_at is not None
        assert seen['args'] == ('plot', 'plot-1', date(2026, 5, 1), date(2026, 5, 10))
        assert seen['m'] == ['t'] and seen['g'] == 'week'


def test_build_failure_marks_error_with_truncated_message(app, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('x' * 500)
    _patch_build(monkeypatch, boom)
    with app.app_context():
        uid = _journal('pending')
        B._run_journal_build(app, uid, wait=True)
        row = _get(uid)
        assert row.status == 'error'
        assert len(row.error_message) == 200 and row.data is None


@pytest.mark.parametrize('status', ['done', 'error'])
def test_build_does_not_rebuild_finished_rows(app, monkeypatch, status):
    called = []
    _patch_build(monkeypatch, lambda *a, **k: called.append(1) or DATA)
    with app.app_context():
        uid = _journal(status)
        B._run_journal_build(app, uid, wait=True)
        assert called == [] and _get(uid).status == status


def test_build_resumes_a_running_row(app, monkeypatch):
    _patch_build(monkeypatch, lambda *a, **k: DATA)
    with app.app_context():
        uid = _journal('running')
        B._run_journal_build(app, uid, wait=True)
        assert _get(uid).status == 'done'


def test_build_of_a_deleted_row_is_a_silent_noop(app, monkeypatch):
    called = []
    _patch_build(monkeypatch, lambda *a, **k: called.append(1) or DATA)
    with app.app_context():
        B._run_journal_build(app, 'no-such-journal', wait=True)
    assert called == []


def test_build_survives_row_deleted_while_it_runs(app, monkeypatch):
    from aot.aot_flask.extensions import db
    from aot.databases.models import GeoJournal
    holder = {}

    def deleting(*a, **k):
        GeoJournal.query.filter_by(unique_id=holder['uid']).delete()
        db.session.commit()
        return DATA
    _patch_build(monkeypatch, deleting)
    with app.app_context():
        holder['uid'] = _journal('pending')
        B._run_journal_build(app, holder['uid'], wait=True)
        assert _get(holder['uid']) is None


def test_build_without_wait_runs_in_a_named_daemon_thread(app, monkeypatch):
    _patch_build(monkeypatch, lambda *a, **k: DATA)
    with app.app_context():
        uid = _journal('pending', uid='abcdef12-0000-0000-0000-000000000000')
    B._run_journal_build(app, uid)
    threads = [t for t in threading.enumerate() if t.name == 'journal_abcdef12']
    for t in threads:
        assert t.daemon is True
        t.join(10)
    with app.app_context():
        assert _get(uid).status == 'done'


def test_start_journal_build_hands_the_real_app_object_to_the_worker(app, monkeypatch):
    got = {}

    def fake_run(a, uid, measurements=None, granularity=None, wait=False):
        got.update(app=a, uid=uid, m=measurements, g=granularity, wait=wait)
    monkeypatch.setattr(B, '_run_journal_build', fake_run)
    with app.test_request_context('/'):
        B.start_journal_build('u-1', measurements=['x'], granularity='day', wait=True)
    assert got['app'] is app and got['uid'] == 'u-1' and got['wait'] is True
    assert got['m'] == ['x'] and got['g'] == 'day'
