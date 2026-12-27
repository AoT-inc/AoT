# coding=utf-8
"""`aot/space/containment_cache.py` — 포함 관계 캐시의 읽기·채우기·무효화를 실제 임시 SQLite 로 시험한다.

지켜야 할 성질: 부모 None 은 '계산했고 부모 없음'(키가 있다), 24시간이 지난 행은 보이지 않는다, 같은 값을 다시 적어도
computed_at 은 갱신된다, 저장 실패는 조회를 깨지 않는다, 무효화는 지우기만 한다.
"""
from datetime import timedelta

import pytest

from aot.config import ProdConfig
from aot.space import containment_cache as C
from aot.utils import call_scope
from aot.utils.timekit import naive_utc, utc_now


@pytest.fixture
def app(tmp_path):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = 'sqlite:///%s' % (tmp_path / 'cc.db')
        TESTING = True
        WTF_CSRF_ENABLED = False

    application = create_app(config=_Config)
    with application.app_context():
        db.create_all()
    yield application
    with application.app_context():
        db.session.remove()


def _rows():
    from aot.databases.models import GeoContainmentCache
    return {(r.child_kind, r.child_uuid): r for r in GeoContainmentCache.query.all()}


def _age(child, hours):
    """행의 computed_at 을 과거로 돌린다(시계를 건드리지 않고 저장값을 직접 바꾼다)."""
    from aot.aot_flask.extensions import db
    row = _rows()[('shape', child)]
    row.computed_at = naive_utc(utc_now()) - timedelta(hours=hours)
    db.session.commit()


class TestStoreAndLoad:
    def test_roundtrip_keeps_null_parent_as_known_answer(self, app):
        with app.app_context():
            assert C.store([('shape', 'a', 'P1', 'g1'), ('shape', 'root', None, 'g1')]) == 2
            got = C.load('g1')
            assert got == {('shape', 'a'): 'P1', ('shape', 'root'): None}

    def test_empty_batch_writes_nothing(self, app):
        with app.app_context():
            assert C.store([]) == 0 and _rows() == {}

    def test_duplicate_keys_in_batch_last_one_wins(self, app):
        with app.app_context():
            assert C.store([('shape', 'a', 'old', 'g1'), ('shape', 'a', 'new', 'g1')]) == 1
            assert C.load('g1') == {('shape', 'a'): 'new'}

    def test_restore_updates_changed_parent(self, app):
        with app.app_context():
            C.store([('shape', 'a', 'P1', 'g1')])
            C.store([('shape', 'a', 'P2', 'g2')])
            row = _rows()[('shape', 'a')]
            assert (row.parent_uuid, row.geo_id) == ('P2', 'g2')

    def test_confirming_unchanged_value_refreshes_timestamp_so_cache_revives(self, app):
        with app.app_context():
            C.store([('shape', 'a', 'P1', 'g1')])
            _age('a', 30)                               # TTL(24h) 지남 → 안 보인다
            assert C.load('g1') == {}
            C.store([('shape', 'a', 'P1', 'g1')])       # 값은 같다
            assert C.load('g1') == {('shape', 'a'): 'P1'}

    def test_rows_exactly_inside_ttl_are_visible_and_outside_hidden(self, app):
        with app.app_context():
            C.store([('shape', 'fresh', 'P', 'g1'), ('shape', 'stale', 'P', 'g1')])
            _age('fresh', 23)
            _age('stale', 25)
            assert set(C.load('g1')) == {('shape', 'fresh')}

    def test_row_without_timestamp_is_ignored(self, app):
        from aot.aot_flask.extensions import db
        with app.app_context():
            C.store([('shape', 'a', 'P', 'g1')])
            _rows()[('shape', 'a')].computed_at = None
            db.session.commit()
            assert C.load('g1') == {}

    def test_filters_by_geo_and_kind(self, app):
        with app.app_context():
            C.store([('shape', 's1', 'P', 'g1'), ('plot', 'p1', 'S', 'g1'), ('shape', 's2', 'P', 'g2')])
            assert set(C.load('g1')) == {('shape', 's1'), ('plot', 'p1')}
            assert set(C.load('g1', 'plot')) == {('plot', 'p1')}
            assert set(C.load(None, 'shape')) == {('shape', 's1'), ('shape', 's2')}
            assert len(C.load()) == 3

    def test_loading_twice_inside_one_call_scope_reads_once(self, app, monkeypatch):
        from aot.databases import models
        with app.app_context():
            C.store([('shape', 'a', 'P', 'g1')])
            with call_scope.call_scope():
                first = C.load('g1')
                monkeypatch.setattr(models.GeoContainmentCache, 'query',
                                    property(lambda self: pytest.fail('second read must come from memo')),
                                    raising=False)
                assert C.load('g1') is first

    def test_write_inside_scope_drops_the_memo(self, app):
        with app.app_context():
            with call_scope.call_scope():
                assert C.load('g1') == {}
                C.store([('shape', 'a', 'P', 'g1')])
                assert C.load('g1') == {('shape', 'a'): 'P'}

    def test_unreadable_table_returns_empty_and_logs(self, app, monkeypatch):
        from aot.aot_flask.extensions import db
        with app.app_context():
            monkeypatch.setattr(C, 'naive_utc', lambda v: (_ for _ in ()).throw(RuntimeError('tz')))
            from aot.databases.models import GeoContainmentCache
            db.session.add(GeoContainmentCache(
                child_kind='shape', child_uuid='a', parent_uuid='P', geo_id='g1', computed_at=utc_now()))
            db.session.commit()
            assert C.load('g1') == {}


class TestStoreFailure:
    def test_failed_first_write_is_retried_as_update_of_rows_that_appeared_meanwhile(self, app, monkeypatch):
        """동시 요청이 먼저 넣어 UNIQUE 로 깨졌다고 가정: 첫 commit 이 실패하고, 재시도는 이미 있는 행을 갱신한다."""
        from aot.aot_flask.extensions import db
        with app.app_context():
            C.store([('shape', 'a', 'old', 'g1')])
            real_commit = db.session.commit
            calls = {'n': 0}

            def flaky():
                calls['n'] += 1
                if calls['n'] == 1:
                    raise RuntimeError('UNIQUE constraint failed')
                return real_commit()
            monkeypatch.setattr(db.session, 'commit', flaky)
            wrote = C.store([('shape', 'a', 'new', 'g1'), ('shape', 'gone', 'x', 'g1')])
            assert wrote == 1                            # 아직도 없는 행은 다음 계산에 맡긴다
            monkeypatch.undo()
            assert _rows()[('shape', 'a')].parent_uuid == 'new'
            assert ('shape', 'gone') not in _rows()

    def test_total_failure_returns_zero_without_raising(self, app, monkeypatch):
        from aot.aot_flask.extensions import db
        with app.app_context():
            monkeypatch.setattr(db.session, 'commit', lambda: (_ for _ in ()).throw(RuntimeError('disk full')))
            assert C.store([('shape', 'a', 'P', 'g1')]) == 0


class TestInvalidate:
    def _fill(self):
        C.store([('shape', 's1', 'P', 'g1'), ('shape', 's2', 'P', 'g1'), ('shape', 's3', 'P', 'g2')])

    def test_by_map_deletes_only_that_map(self, app):
        with app.app_context():
            self._fill()
            assert C.invalidate(geo_id='g1') == 2
            assert set(_rows()) == {('shape', 's3')}

    def test_by_children_deletes_only_those(self, app):
        with app.app_context():
            self._fill()
            assert C.invalidate(child_uuids=['s1', 's3']) == 2
            assert set(_rows()) == {('shape', 's2')}

    def test_both_filters_intersect(self, app):
        with app.app_context():
            self._fill()
            assert C.invalidate(geo_id='g1', child_uuids=['s1', 's3']) == 1
            assert set(_rows()) == {('shape', 's2'), ('shape', 's3')}

    def test_no_filter_clears_everything(self, app):
        with app.app_context():
            self._fill()
            assert C.invalidate() == 3 and _rows() == {}

    def test_failure_returns_zero_and_name_index_failure_is_ignored(self, app, monkeypatch):
        from aot.aot_flask.extensions import db
        from aot.space import shape_index
        with app.app_context():
            self._fill()
            monkeypatch.setattr(shape_index, 'invalidate', lambda: (_ for _ in ()).throw(RuntimeError('x')))
            monkeypatch.setattr(db.session, 'commit', lambda: (_ for _ in ()).throw(RuntimeError('locked')))
            assert C.invalidate(geo_id='g1') == 0

    def test_invalidate_also_drops_name_index(self, app, monkeypatch):
        from aot.space import shape_index
        called = []
        monkeypatch.setattr(shape_index, 'invalidate', lambda: called.append(1))
        with app.app_context():
            C.invalidate()
        assert called == [1]
