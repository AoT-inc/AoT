# coding=utf-8
"""상세 통계 동의: 마이그레이션 · 저장 규칙 · /admin/statistics 표시."""
import importlib.util
import pathlib
import sqlite3
from unittest import mock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from aot.aot_flask.utils.utils_settings import stats_detail_value

MIG = pathlib.Path(__file__).resolve().parents[2] / 'alembic_db/alembic/versions/p7_14_misc_stats_detail_20261122.py'


def _load():
    spec = importlib.util.spec_from_file_location('mig_p7_14', MIG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(engine, fn):
    mig = _load()
    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            getattr(mig, fn)()


def _cols(engine):
    return {c['name'] for c in sa.inspect(engine).get_columns('misc')}


def test_migration_up_down_keeps_rows():
    engine = sa.create_engine('sqlite://')
    with engine.begin() as c:
        c.execute(sa.text('CREATE TABLE misc (id INTEGER PRIMARY KEY, stats_opt_out BOOLEAN)'))
        c.execute(sa.text('INSERT INTO misc (id, stats_opt_out) VALUES (1, 1)'))
    _run(engine, 'upgrade')
    assert 'stats_detail_opt_in' in _cols(engine)
    with engine.begin() as c:
        row = c.execute(sa.text('SELECT stats_opt_out, stats_detail_opt_in FROM misc')).one()
    assert row[0] == 1 and not row[1]
    _run(engine, 'upgrade')  # 재실행 안전
    _run(engine, 'downgrade')
    assert 'stats_detail_opt_in' not in _cols(engine)
    _run(engine, 'downgrade')


@pytest.mark.parametrize('opt_out,detail,expected', [
    (False, True, True), (False, False, False),
    (True, True, False), (True, False, False), (False, None, False)])
def test_detail_value_rules(opt_out, detail, expected):
    assert stats_detail_value(opt_out, detail) is expected


def test_form_has_both_fields():
    from aot.aot_flask.forms.forms_settings import SettingsGeneral
    assert hasattr(SettingsGeneral, 'stats_opt_out')
    assert hasattr(SettingsGeneral, 'stats_detail_opt_in')


class TestAdminStatisticsRoute:

    def _call(self, misc, build_payload):
        from aot.aot_flask import routes_admin as ra
        captured = {}

        def fake_render(name, **ctx):
            captured.update(ctx)
            return 'ok'

        fake_stats = mock.Mock(build_payload=build_payload)
        fake_misc = mock.Mock()
        fake_misc.query.first.return_value = misc
        with mock.patch.object(ra.utils_general, 'user_has_permission', return_value=True), \
                mock.patch.object(ra, 'render_template', fake_render), \
                mock.patch.object(ra, 'Misc', fake_misc), \
                mock.patch.dict('sys.modules', {'aot.utils.stats': fake_stats}):
            ra.admin_statistics.__wrapped__()
        return captured

    def test_detailed_only_when_opted_in(self):
        bp = mock.Mock(return_value={'v': 1, 'basic': {'a': 1}, 'detailed': {'b': 2}})
        ctx = self._call(mock.Mock(stats_opt_out=False, stats_detail_opt_in=True), bp)
        bp.assert_called_once_with(include_detailed=True)
        assert ctx['detailed'] and not ctx['opted_out']

    def test_opt_out_overrides_detailed(self):
        bp = mock.Mock(return_value={'v': 1, 'basic': {}})
        ctx = self._call(mock.Mock(stats_opt_out=True, stats_detail_opt_in=True), bp)
        bp.assert_called_once_with(include_detailed=False)
        assert ctx['opted_out'] and not ctx['detailed']

    def test_basic_by_default(self):
        bp = mock.Mock(return_value={'v': 1, 'basic': {}})
        self._call(mock.Mock(stats_opt_out=False, stats_detail_opt_in=False), bp)
        bp.assert_called_once_with(include_detailed=False)
