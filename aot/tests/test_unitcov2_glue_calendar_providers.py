# coding=utf-8
"""calendar_event_providers — 일정·공지·노트·구획 단계 provider 의 실제 행동.

기존 test_calendar_sources.py 는 소스 문자열만 확인한다. 여기서는 임시 SQLite 앱에서 행을 만들어
창 필터(포함 시작·배타 끝, 서머타임), 버킷 필터, 정렬·한도, 읽기 전용 표시를 확인한다.
시각 판정은 순간(instant) 비교만 쓴다 — 표시 시간대(FARM)에 의존하지 않는다.
"""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytz

from aot.config import ProdConfig
from aot.utils import calendar_event_providers as P
from aot.utils.timekit import parse_utc, wall_to_utc


@pytest.fixture
def app(tmp_path):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = 'sqlite:///%s' % (tmp_path / 'cal.db')
        TESTING = True
        WTF_CSRF_ENABLED = False

    application = create_app(config=_Config)
    with application.app_context():
        db.create_all()
        yield application
        db.session.remove()


def U(y, m, d, h=0, mi=0):
    """naive UTC (DB 저장 형식)."""
    return datetime(y, m, d, h, mi)


def _instant(iso):
    return parse_utc(iso)


# ------------------------------------------------------------ 범위 경계 해석
def test_range_bound_converts_offset_iso_to_naive_utc():
    assert P._parse_range_bound('2026-03-08T00:00:00-05:00') == datetime(2026, 3, 8, 5, 0)
    assert P._parse_range_bound('2026-03-08T09:00:00+09:00') == datetime(2026, 3, 8, 0, 0)
    assert P._parse_range_bound('2026-03-08T00:00:00Z') == datetime(2026, 3, 8, 0, 0)


def test_range_bound_ny_day_before_and_after_dst_start_differ_by_23_hours():
    a = P._parse_range_bound('2026-03-08T00:00:00-05:00')
    b = P._parse_range_bound('2026-03-09T00:00:00-04:00')
    assert (b - a) == timedelta(hours=23)


@pytest.mark.parametrize('bad', [None, '', 'not a date', '2026-13-45T00:00:00Z'])
def test_range_bound_returns_none_for_missing_or_bad_input(bad):
    assert P._parse_range_bound(bad) is None


def test_registry_maps_every_source_key_to_its_provider():
    assert P.CALENDAR_EVENT_PROVIDERS == {
        'schedule': P.provide_schedule_events, 'notice': P.provide_notice_events,
        'note': P.provide_note_events, 'plot_stage': P.provide_plot_stage_events}


@pytest.mark.parametrize('action,bucket', [
    ('automated_fire', 'ai'), ('control_output', 'device'), ('pid', 'device'), ('function', 'device'),
    ('activate', 'device'), ('deactivate', 'device'), ('human', 'user'), ('note', 'user'), (None, 'user')])
def test_action_category_buckets(action, bucket):
    assert P.action_category(action) == bucket


# ------------------------------------------------------------ 일정
def _job(app, **kw):
    from aot.aot_flask.extensions import db
    from aot.databases.models.scheduler import SchedulerJobMeta
    import json
    params = kw.pop('params', {})
    row = SchedulerJobMeta(action_type=kw.pop('action_type', 'human'), target_id=kw.pop('target_id', 'none'),
                           params_json=json.dumps(params), state=kw.pop('state', 'PENDING'),
                           anchor_tz=kw.pop('anchor_tz', 'Asia/Seoul'), **kw)
    db.session.add(row)
    db.session.commit()
    return row


def test_schedule_events_cover_visible_states_and_skip_archived_and_untimed(app):
    t = U(2026, 6, 1, 3)
    for st in ('DRAFT', 'PENDING', 'RUNNING', 'COMPLETED', 'FAILED', 'ARCHIVED'):
        _job(app, state=st, schedule_time=t, params={'content': st})
    _job(app, state='PENDING', schedule_time=None, params={'content': 'no time'})
    got = P.provide_schedule_events()
    assert sorted(e['state'] for e in got) == ['COMPLETED', 'DRAFT', 'FAILED', 'PENDING', 'RUNNING']


def test_schedule_window_is_start_inclusive_end_exclusive_across_new_york_dst_start(app):
    ny = pytz.timezone('America/New_York')
    start = wall_to_utc(datetime(2026, 3, 8), ny)            # 3/8 00:00 EST = 05:00 UTC
    end = wall_to_utc(datetime(2026, 3, 9), ny)              # 3/9 00:00 EDT = 04:00 UTC (23 시간 뒤)
    for label, when in (('before', start - timedelta(minutes=1)), ('at_start', start),
                        ('last', end - timedelta(minutes=1)), ('at_end', end)):
        _job(app, schedule_time=when.replace(tzinfo=None), params={'content': label})
    got = P.provide_schedule_events(start=start.isoformat(), end=end.isoformat())
    assert [e['content'] for e in got] == ['at_start', 'last']


def test_schedule_events_are_sorted_by_time_and_capped_by_limit(app):
    for h in (5, 1, 3, 2, 4):
        _job(app, schedule_time=U(2026, 6, 1, h), params={'content': 'h%d' % h})
    assert [e['content'] for e in P.provide_schedule_events()] == ['h1', 'h2', 'h3', 'h4', 'h5']
    assert [e['content'] for e in P.provide_schedule_events(limit=2)] == ['h1', 'h2']


def test_schedule_category_filters_to_one_bucket(app):
    t = U(2026, 6, 1, 3)
    _job(app, action_type='human', schedule_time=t, params={'content': 'u'})
    _job(app, action_type='control_output', schedule_time=t, params={'state': 'on'})
    _job(app, action_type='automated_fire', schedule_time=t, params={'content': 'a'})
    assert [e['bucket'] for e in P.provide_schedule_events(category='ai')] == ['ai']
    assert [e['bucket'] for e in P.provide_schedule_events(category='device')] == ['device']
    assert [e['bucket'] for e in P.provide_schedule_events(category='user')] == ['user']
    assert len(P.provide_schedule_events()) == 3


def test_schedule_event_shape_title_location_flags_and_color(app):
    row = _job(app, action_type='human', schedule_time=U(2026, 6, 1, 3), end_time=U(2026, 6, 1, 4),
               params={'content': '방제', 'target_name': '1번 하우스', 'worker': '김씨'},
               is_editable=True, is_deletable=False)
    (ev,) = P.provide_schedule_events()
    assert ev['id'] == 'schedule-%s' % row.unique_id and ev['jobId'] == row.id
    assert ev['title'] == '방제 · 1번 하우스' and ev['content'] == '방제' and ev['location'] == '1번 하우스'
    assert ev['worker'] == '김씨' and ev['allDay'] is False and ev['sourceType'] == 'schedule'
    assert _instant(ev['start']) == datetime(2026, 6, 1, 3, tzinfo=timezone.utc)
    assert _instant(ev['end']) == datetime(2026, 6, 1, 4, tzinfo=timezone.utc)
    assert ev['rowEditable'] is True and ev['rowDeletable'] is False
    assert ev['colorHint'] == 'chart-1' and ev['deepLink'] == '/scheduler'
    assert 'editable' not in ev and 'deletable' not in ev            # FullCalendar 예약어와 충돌 금지


@pytest.mark.parametrize('action,color', [('human', 'chart-1'), ('control_output', 'chart-6'),
                                          ('automated_fire', 'chart-3'), ('pid', 'chart-2')])
def test_schedule_color_hint_by_action_type(app, action, color):
    _job(app, action_type=action, schedule_time=U(2026, 6, 1, 3), params={'content': 'x', 'state': 'on'})
    assert P.provide_schedule_events()[0]['colorHint'] == color


def test_schedule_event_without_end_time_has_null_end(app):
    _job(app, schedule_time=U(2026, 6, 1, 3), params={'content': 'x'})
    assert P.provide_schedule_events()[0]['end'] is None


def test_schedule_one_broken_row_does_not_hide_the_others(app, monkeypatch):
    from aot.tools.aot_data_tool_service import AoTDataToolService as S
    good = _job(app, schedule_time=U(2026, 6, 1, 1), params={'content': 'good'})
    bad = _job(app, schedule_time=U(2026, 6, 1, 2), params={'content': 'bad'})
    real = S._schedule_summary.__func__

    def flaky(cls, meta):
        if meta.id == bad.id:
            raise RuntimeError('cannot summarise')
        return real(cls, meta)
    monkeypatch.setattr(S, '_schedule_summary', classmethod(flaky))
    assert [e['content'] for e in P.provide_schedule_events()] == ['good']
    assert good.id


# ------------------------------------------------------------ 공지
def _notice(**kw):
    from aot.aot_flask.extensions import db
    from aot.databases.models.notice import NoticePost
    row = NoticePost(**kw)
    db.session.add(row)
    db.session.commit()
    return row


def test_notice_time_is_publish_at_when_scheduled_else_created_time(app):
    _notice(title='예약', date_time=U(2026, 6, 1), publish_at=U(2026, 6, 10, 1))
    _notice(title='즉시', date_time=U(2026, 6, 5))
    got = P.provide_notice_events()
    assert [e['title'] for e in got] == ['즉시', '예약']                 # 6/5 < 6/10 (publish_at 기준 정렬)
    assert _instant(got[1]['start']) == datetime(2026, 6, 10, 1, tzinfo=timezone.utc)


def test_notice_window_uses_the_same_coalesced_time_for_filtering(app):
    # 만든 날은 창 안이지만 게시 예정일이 창 밖인 공지는 빠져야 한다 ("예정 공지만 사라지는" 창 방지의 반대 경우)
    _notice(title='창 안 게시', date_time=U(2026, 5, 1), publish_at=U(2026, 6, 3))
    _notice(title='창 밖 게시', date_time=U(2026, 6, 3), publish_at=U(2026, 7, 3))
    _notice(title='게시일 없음', date_time=U(2026, 6, 4))
    got = P.provide_notice_events(start='2026-06-01T00:00:00Z', end='2026-06-30T00:00:00Z')
    assert sorted(e['title'] for e in got) == ['게시일 없음', '창 안 게시']


def test_notice_event_is_all_day_read_only_and_marks_pinned(app):
    row = _notice(title='공지', date_time=U(2026, 6, 1), pinned=True, category='안전',
                  expire_at=U(2026, 6, 20))
    (ev,) = P.provide_notice_events()
    assert ev['id'] == 'notice-%s' % row.unique_id and ev['allDay'] is True
    assert ev['state'] == 'PINNED' and ev['category'] == '안전' and ev['bucket'] == 'notice'
    assert _instant(ev['end']) == datetime(2026, 6, 20, tzinfo=timezone.utc)
    assert ev['rowEditable'] is False and ev['rowDeletable'] is False and ev['deepLink'] == '/notice'
    assert ev['colorHint'] == 'chart-5' and ev['jobId'] is None


def test_notice_defaults_for_missing_fields(app):
    _notice(title=None, date_time=U(2026, 6, 1))
    (ev,) = P.provide_notice_events()
    assert ev['title'] == '' and ev['category'] == 'notice' and ev['state'] == 'ACTIVE' and ev['end'] is None


def test_notice_provider_ignores_other_bucket_requests_and_honours_limit(app):
    for i in range(3):
        _notice(title='n%d' % i, date_time=U(2026, 6, 1 + i))
    assert P.provide_notice_events(category='user') == []
    assert P.provide_notice_events(category='note') == []
    assert len(P.provide_notice_events(category='notice')) == 3
    assert [e['title'] for e in P.provide_notice_events(limit=2)] == ['n0', 'n1']


# ------------------------------------------------------------ 노트
def _note(**kw):
    from aot.aot_flask.extensions import db
    from aot.databases.models import Notes
    kw.setdefault('context_state', 'user')
    row = Notes(**kw)
    db.session.add(row)
    db.session.commit()
    return row


def test_note_events_skip_archived_but_keep_legacy_null_archived_rows(app):
    _note(name='일반', date_time=U(2026, 6, 1), is_archived=False)
    _note(name='옛 행', date_time=U(2026, 6, 2), is_archived=None)
    _note(name='보관', date_time=U(2026, 6, 3), is_archived=True)
    assert [e['title'] for e in P.provide_note_events()] == ['일반', '옛 행']


def test_note_events_hide_system_generated_logs_other_than_general_category(app):
    _note(name='AI 요약', date_time=U(2026, 6, 1), context_state='system_generated', category='ai_summary')
    _note(name='사람 글', date_time=U(2026, 6, 2), context_state='user', category='ai_summary')
    _note(name='일반 시스템', date_time=U(2026, 6, 3), context_state='system_generated', category='general')
    assert [e['title'] for e in P.provide_note_events()] == ['사람 글', '일반 시스템']


def test_note_title_prefers_name_then_body_truncates_to_120_and_skips_blank(app):
    _note(name='  ', note='본문만 있는 노트', date_time=U(2026, 6, 1))
    _note(name='x' * 300, date_time=U(2026, 6, 2))
    _note(name='', note='   ', date_time=U(2026, 6, 3))
    got = P.provide_note_events()
    assert [e['title'] for e in got] == ['본문만 있는 노트', 'x' * 120]


def test_note_window_filters_by_written_time_and_untimed_rows_are_excluded(app):
    _note(name='안', date_time=U(2026, 6, 10))
    _note(name='밖', date_time=U(2026, 7, 10))
    _note(name='끝 경계', date_time=U(2026, 7, 1))
    got = P.provide_note_events(start='2026-06-01T00:00:00Z', end='2026-07-01T00:00:00Z')
    assert [e['title'] for e in got] == ['안']


def test_note_event_shape_is_read_only_all_day(app):
    row = _note(name='메모', date_time=U(2026, 6, 1), category='observation')
    (ev,) = P.provide_note_events()
    assert ev['id'] == 'note-%s' % row.unique_id and ev['allDay'] is True and ev['end'] is None
    assert ev['state'] == 'LOGGED' and ev['category'] == 'observation' and ev['bucket'] == 'note'
    assert ev['rowEditable'] is False and ev['rowDeletable'] is False and ev['deepLink'] == '/notes'


def test_note_provider_ignores_other_bucket_requests(app):
    _note(name='메모', date_time=U(2026, 6, 1))
    assert P.provide_note_events(category='notice') == []
    assert len(P.provide_note_events(category='note')) == 1


# ------------------------------------------------------------ 구획 단계
@pytest.fixture
def stages(app, monkeypatch):
    """GeoPlot 행은 실제로 만들고, 부지·단계 파생(plot_context·device_membership)만 대신한다."""
    from aot.aot_flask.extensions import db
    from aot.databases.models import GeoPlot
    from aot.space import device_membership, plot_context
    state = {'sites': {}, 'views': {}, 'program': {'name': 'prog'}, 'calls': 0}

    def make(name, geo, started, ended=None, program='prog-1', site=None, view=None):
        p = GeoPlot(geo_id=geo, subject='토마토', name=name, started_on=started, ended_on=ended,
                    program_uuid=program)
        db.session.add(p)
        db.session.commit()
        state['sites'][geo] = site
        state['views'][p.unique_id] = view or []
        return p
    state['make'] = make
    monkeypatch.setattr(device_membership, 'load_containers', lambda geo: [])
    monkeypatch.setattr(device_membership, 'site_for_geometry',
                        lambda geo, geom, containers=None: state['sites'][geo])
    monkeypatch.setattr(plot_context, 'geometry_of', lambda plot, facilities=None: None)
    monkeypatch.setattr(plot_context, 'program_brief', lambda plot, programs=None: state['program'])
    monkeypatch.setattr(plot_context, 'stage_schedule', lambda plot, program=None, programs=None: {})
    monkeypatch.setattr(plot_context, 'stage_schedule_view',
                        lambda plot, sched=None: state['views'][plot.unique_id])
    monkeypatch.setattr(plot_context, '_shape_name', lambda site: getattr(site, 'label', None))
    return state


def _st(key, name, starts, ends, state='planned', editable=True):
    return {'key': key, 'name': name, 'starts_on': starts, 'ends_on': ends, 'state': state, 'editable': editable}


SITE_A = SimpleNamespace(unique_id='aaaaaaaa-1111', label='A 농장')
SITE_B = SimpleNamespace(unique_id='bbbbbbbb-2222', label='B 농장')


def test_plot_stage_end_is_made_exclusive_for_all_day_bars(stages):
    stages['make']('1번 이랑', 'g1', date(2026, 5, 1), site=SITE_A, view=[
        _st('veg', '영양생장', '2026-05-01', '2026-05-10'), _st('fruit', '착과', '2026-05-11', None)])
    veg, fruit = P.provide_plot_stage_events()
    assert veg['start'] == '2026-05-01' and veg['end'] == '2026-05-11'      # 마지막 날(포함) + 1 일
    assert veg['openEnd'] is False and fruit['end'] is None and fruit['openEnd'] is True
    assert veg['title'] == '1번 이랑 · 영양생장' and veg['location'] == '1번 이랑'
    assert veg['bucket'] == 'site:aaaaaaaa-1111' and veg['allDay'] is True
    assert veg['sourceType'] == 'plot_stage' and veg['rowDeletable'] is False
    assert veg['stageKey'] == 'veg' and veg['colorHint'] == 'chart-2' and veg['deepLink'] == '/geo'


def test_plot_stage_month_end_exclusive_crosses_the_month_boundary(stages):
    stages['make']('p', 'g1', date(2026, 1, 1), site=SITE_A, view=[_st('s', 'x', '2026-02-20', '2026-02-28')])
    assert P.provide_plot_stage_events()[0]['end'] == '2026-03-01'
    stages['make']('q', 'g2', date(2024, 1, 1), site=SITE_A, view=[_st('s', 'x', '2024-02-20', '2024-02-29')])
    ends = {e['title']: e['end'] for e in P.provide_plot_stage_events()}
    assert ends['q · x'] == '2024-03-01'                                   # 윤년


def test_plot_stage_events_skip_stages_without_a_start_and_malformed_dates(stages):
    stages['make']('p', 'g1', date(2026, 5, 1), site=SITE_A, view=[
        _st('a', 'A', None, None), _st('b', 'B', 'garbage', None), _st('c', 'C', '2026-05-02', 'garbage'),
        _st('d', 'D', '2026-05-03', '2026-05-04')])
    assert [e['stageKey'] for e in P.provide_plot_stage_events()] == ['d']


def test_plot_stage_window_clips_stages_outside_the_requested_range(stages):
    stages['make']('p', 'g1', date(2026, 1, 1), site=SITE_A, view=[
        _st('before', 'B', '2026-05-01', '2026-05-09'), _st('in', 'I', '2026-05-10', '2026-05-20'),
        _st('after', 'A', '2026-06-01', '2026-06-10'), _st('open', 'O', '2026-05-25', None)])
    got = P.provide_plot_stage_events(start='2026-05-10T00:00:00Z', end='2026-05-31T00:00:00Z')
    assert [e['stageKey'] for e in got] == ['in', 'open']


def test_plot_stage_window_boundary_days_are_inclusive_for_stage_dates(stages):
    stages['make']('p', 'g1', date(2026, 1, 1), site=SITE_A, view=[
        _st('ends_on_start', 'E', '2026-05-01', '2026-05-10'), _st('starts_on_end', 'S', '2026-05-31', '2026-06-05')])
    got = P.provide_plot_stage_events(start='2026-05-10T00:00:00Z', end='2026-05-31T00:00:00Z')
    assert [e['stageKey'] for e in got] == ['ends_on_start', 'starts_on_end']


def test_plot_stage_query_excludes_plots_outside_the_window_or_without_program(stages):
    stages['make']('ended long ago', 'g1', date(2025, 1, 1), ended=date(2025, 3, 1), site=SITE_A,
                   view=[_st('x', 'X', '2026-05-12', '2026-05-13')])
    stages['make']('starts later', 'g2', date(2026, 9, 1), site=SITE_A,
                   view=[_st('y', 'Y', '2026-05-12', '2026-05-13')])
    stages['make']('no program', 'g3', date(2026, 5, 1), program=None, site=SITE_A,
                   view=[_st('z', 'Z', '2026-05-12', '2026-05-13')])
    stages['make']('current', 'g4', date(2026, 5, 1), site=SITE_A, view=[_st('w', 'W', '2026-05-12', '2026-05-13')])
    got = P.provide_plot_stage_events(start='2026-05-10T00:00:00Z', end='2026-05-31T00:00:00Z')
    assert [e['stageKey'] for e in got] == ['w']


def test_plot_stage_category_selects_one_site_or_unassigned(stages):
    stages['make']('a', 'g1', date(2026, 5, 1), site=SITE_A, view=[_st('s', 'x', '2026-05-02', '2026-05-03')])
    stages['make']('b', 'g2', date(2026, 5, 2), site=SITE_B, view=[_st('s', 'x', '2026-05-02', '2026-05-03')])
    stages['make']('n', 'g3', date(2026, 5, 3), site=None, view=[_st('s', 'x', '2026-05-02', '2026-05-03')])
    assert {e['bucket'] for e in P.provide_plot_stage_events()} == {
        'site:aaaaaaaa-1111', 'site:bbbbbbbb-2222', 'site:unassigned'}
    assert [e['location'] for e in P.provide_plot_stage_events(category='site:bbbbbbbb-2222')] == ['b']
    assert [e['location'] for e in P.provide_plot_stage_events(category='site:unassigned')] == ['n']
    assert P.provide_plot_stage_events(category='ai') == []


def test_plot_stage_skips_plots_whose_site_or_stage_computation_fails(stages, monkeypatch):
    from aot.space import device_membership, plot_context
    stages['make']('site fails', 'g1', date(2026, 5, 1), site=SITE_A, view=[_st('s', 'x', '2026-05-02', '2026-05-03')])
    stages['make']('stage fails', 'g2', date(2026, 5, 2), site=SITE_A, view=[_st('s', 'x', '2026-05-02', '2026-05-03')])
    stages['make']('fine', 'g3', date(2026, 5, 3), site=SITE_A, view=[_st('s', 'x', '2026-05-02', '2026-05-03')])
    real_site = device_membership.site_for_geometry

    def site(geo, geom, containers=None):
        if geo == 'g1':
            raise RuntimeError('geo')
        return real_site(geo, geom, containers=containers)

    def view(plot, sched=None):
        if plot.geo_id == 'g2':
            raise RuntimeError('stages')
        return stages['views'][plot.unique_id]
    monkeypatch.setattr(device_membership, 'site_for_geometry', site)
    monkeypatch.setattr(plot_context, 'stage_schedule_view', view)
    assert [e['location'] for e in P.provide_plot_stage_events()] == ['fine']


def test_plot_stage_skips_plots_whose_program_is_missing(stages):
    stages['program'] = {'missing': True}
    stages['make']('p', 'g1', date(2026, 5, 1), site=SITE_A, view=[_st('s', 'x', '2026-05-02', '2026-05-03')])
    assert P.provide_plot_stage_events() == []
    stages['program'] = None
    assert P.provide_plot_stage_events() == []


def test_plot_stage_event_count_is_capped_at_limit(stages):
    stages['make']('p', 'g1', date(2026, 5, 1), site=SITE_A,
                   view=[_st('s%d' % i, 'x', '2026-05-%02d' % (i + 1), '2026-05-%02d' % (i + 1)) for i in range(9)])
    assert len(P.provide_plot_stage_events(limit=4)) == 4


def test_plot_stage_editability_comes_from_the_stage_view_not_recomputed(stages):
    stages['make']('p', 'g1', date(2026, 5, 1), site=SITE_A, view=[
        _st('past', 'P', '2026-05-01', '2026-05-02', editable=False), _st('future', 'F', '2026-05-03', None, editable=True)])
    got = {e['stageKey']: e['rowEditable'] for e in P.provide_plot_stage_events()}
    assert got == {'past': False, 'future': True}


def test_plot_stage_buckets_lists_sites_sorted_with_unassigned_last(stages):
    stages['make']('p1', 'g1', date(2026, 5, 1), site=SITE_B)
    stages['make']('p2', 'g2', date(2026, 5, 1), site=SITE_A)
    stages['make']('p3', 'g3', date(2026, 5, 1), site=SITE_A)                # 같은 부지는 한 번만
    stages['make']('p4', 'g4', date(2026, 5, 1), site=None)
    got = P.plot_stage_buckets()
    assert [b['key'] for b in got] == ['site:aaaaaaaa-1111', 'site:bbbbbbbb-2222', 'site:unassigned']
    assert [b['name'] for b in got[:2]] == ['A 농장', 'B 농장']
    assert {b['color'] for b in got} == {'#8BC1C1'}


def test_plot_stage_buckets_empty_without_programmed_plots_and_name_falls_back_to_id(stages, monkeypatch):
    from aot.space import plot_context
    assert P.plot_stage_buckets() == []
    stages['make']('nameless', 'g1', date(2026, 5, 1), site=SimpleNamespace(unique_id='cccccccc-3333', label=None))
    stages['make']('no program', 'g2', date(2026, 5, 1), program=None, site=SITE_A)
    assert P.plot_stage_buckets() == [{'key': 'site:cccccccc-3333', 'name': 'cccccccc',
                                       'color': '#8BC1C1'}]


def test_plot_stage_buckets_ignore_plots_whose_site_lookup_fails(stages, monkeypatch):
    from aot.space import device_membership

    def boom(geo, geom, containers=None):
        raise RuntimeError('x')
    stages['make']('p', 'g1', date(2026, 5, 1), site=SITE_A)
    monkeypatch.setattr(device_membership, 'site_for_geometry', boom)
    assert P.plot_stage_buckets() == []
