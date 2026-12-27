# coding=utf-8
"""`stages[].size` survives every writer of a program's stages."""
import os
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ["ALEMBIC_RUNNING"] = "1"

from flask import Flask
from flask_babel import Babel

from aot.aot_flask.extensions import db
import aot.databases.models  # noqa: F401
from aot.databases.models import GeoProgram
from aot.space import program_io, plot_visual


SIZE = {'height_cm': 60, 'width_cm': 40}


def _stages():
    return [{'key': 'veg', 'name': 'veg', 'days': 30, 'size': dict(SIZE)},
            {'key': 'flower', 'name': 'flower', 'days': None}]


def _bare():
    """What a writer that does not know `size` sends."""
    return [{'key': 'veg', 'name': 'veg', 'days': 30},
            {'key': 'flower', 'name': 'flower', 'days': None}]


class TestCleanSize(unittest.TestCase):

    def _clean(self, size):
        out, err = program_io._clean_stages([{'key': 'a', 'size': size}])
        return (out[0].get('size') if out else None), err

    def test_both_and_single_dimension(self):
        self.assertEqual(self._clean(SIZE), (SIZE, None))
        self.assertEqual(self._clean({'height_cm': '12.5'}),
                         ({'height_cm': 12.5}, None))
        self.assertEqual(self._clean({'height_cm': '', 'width_cm': 30}),
                         ({'width_cm': 30}, None))

    def test_empty_is_unset(self):
        for raw in (None, '', {}, {'height_cm': None, 'width_cm': ''}):
            self.assertEqual(self._clean(raw), (None, None), raw)

    def test_rejected(self):
        for raw in ({'height_cm': 0}, {'height_cm': -5}, {'width_cm': 10001},
                    {'width_cm': 'tall'}, {'height_cm': float('nan')},
                    {'height_cm': float('inf')}, {'height_cm': True},
                    {'depth_cm': 10}, [60, 40]):
            out, err = self._clean(raw)
            self.assertIsNone(out, raw)
            self.assertTrue(err, raw)


class TestSizePersistence(unittest.TestCase):

    def setUp(self):
        app = Flask(__name__)
        app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
        app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
        db.init_app(app)
        Babel(app)
        self.ctx = app.app_context()
        self.ctx.push()
        db.create_all()
        out, err = program_io.create_program(
            {'name': 'p', 'subject': 'x', 'stages': _stages()})
        self.assertIsNone(err)
        self.uid = out['unique_id']

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def _sizes(self, uid=None):
        db.session.expire_all()
        row = GeoProgram.query.filter_by(unique_id=uid or self.uid).first()
        return [st.get('size') for st in row.stage_list()]

    def _update(self, data, **kw):
        out, err = program_io.update_program(self.uid, data, **kw)
        self.assertIsNone(err)
        return out

    def test_create(self):
        self.assertEqual(self._sizes(), [SIZE, None])

    def test_resave_of_unrelated_field(self):
        self._update({'notes': 'changed'})
        self.assertEqual(self._sizes(), [SIZE, None])

    def test_writer_without_the_key_keeps_it(self):
        stages = _bare()
        stages[0]['guidance'] = 'water'
        self._update({'stages': stages})
        self.assertEqual(self._sizes(), [SIZE, None])

    def test_size_follows_its_key_on_reorder(self):
        a, b = _bare()
        a['days'], b['days'] = None, 10
        self._update({'stages': [b, a]})
        self.assertEqual(self._sizes(), [None, SIZE])

    def test_explicit_null_clears(self):
        stages = _bare()
        stages[0]['size'] = None
        self._update({'stages': stages})
        self.assertEqual(self._sizes(), [None, None])

    def test_edit_replaces(self):
        stages = _stages()
        stages[0]['size'] = {'height_cm': 80}
        self._update({'stages': stages})
        self.assertEqual(self._sizes(), [{'height_cm': 80}, None])

    def test_invalid_edit_leaves_row_alone(self):
        stages = _stages()
        stages[0]['size'] = {'height_cm': -1}
        out, err = program_io.update_program(self.uid, {'stages': stages})
        self.assertIsNone(out)
        self.assertTrue(err)
        self.assertEqual(self._sizes(), [SIZE, None])

    def test_version_bump_is_the_ordinary_rule(self):
        self.assertEqual(self._update({'stages': _stages()})['version'], 1)
        self.assertEqual(self._update({'stages': _bare()})['version'], 1)
        stages = _stages()
        stages[0]['size']['height_cm'] = 61
        self.assertEqual(self._update({'stages': stages})['version'], 2)

    def test_ai_write_keeps_size_and_still_hits_the_review_gate(self):
        out = self._update({'stages': _bare()}, by='ai')
        self.assertFalse(out['usable_for_control'])
        self.assertEqual(self._sizes(), [SIZE, None])

    def test_mcp_modify_program(self):
        from aot.tools.aot_data_tool_service import AoTDataToolService
        res = AoTDataToolService.modify_program(program_id=self.uid,
                                                stages=_bare())
        self.assertEqual(res.get('status'), 'success', res)
        self.assertEqual(self._sizes(), [SIZE, None])

    def test_clone(self):
        out, err = program_io.clone_program(self.uid, {})
        self.assertIsNone(err)
        self.assertEqual(self._sizes(out['unique_id']), [SIZE, None])
        out, err = program_io.clone_program(self.uid, {'stages': _bare()})
        self.assertIsNone(err)
        self.assertEqual(self._sizes(out['unique_id']), [SIZE, None])

    def test_clone_of_builtin(self):
        row = GeoProgram.query.filter_by(unique_id=self.uid).first()
        row.source = 'builtin'
        db.session.commit()
        out, err = program_io.update_program(self.uid, {'stages': _bare()})
        self.assertTrue(err)
        out, err = program_io.clone_program(self.uid, {})
        self.assertIsNone(err)
        self.assertEqual(self._sizes(out['unique_id']), [SIZE, None])

    def test_save_as_program(self):
        from aot.aot_flask.geo import plot_io
        from aot.space import plot_context
        prog = GeoProgram.query.filter_by(unique_id=self.uid).first()
        plot = SimpleNamespace(program_uuid=self.uid, kind='vegetation',
                               subject='x', variety=None, name='bed')
        stages = plot_context.effective_stages(None, prog)
        with mock.patch.object(plot_io, '_plan_context',
                               return_value=(plot, prog, stages, 1, None)), \
                mock.patch.object(plot_context, 'stage_schedule_view',
                                  return_value=[{'key': 'veg', 'days': 25}]), \
                mock.patch.object(plot_io, '_target_review',
                                  return_value=([], [], [])):
            out, err = plot_io.save_as_program('any', name='from plot')
        self.assertIsNone(err)
        self.assertEqual(self._sizes(out['program']['unique_id']), [SIZE, None])

    def test_stage_overrides_keep_size(self):
        from aot.space import plot_context
        prog = GeoProgram.query.filter_by(unique_id=self.uid).first()
        plot = SimpleNamespace(stage_override_map=lambda: {
            'removed': [], 'added': [], 'guidance': {'veg': 'mine'},
            'targets': {}, 'name': {'veg': 'other name'}})
        out = plot_context.effective_stages(plot, prog)
        self.assertEqual(out[0]['size'], SIZE)

    def test_the_3d_payload_reports_basis_program(self):
        prog = GeoProgram.query.filter_by(unique_id=self.uid).first()
        stage = {'state': 'running', 'index': 1, 'day_in_stage': 30,
                 'days_left': 0}
        size = plot_visual.size_of(stage, prog.stage_list(), 'bush')
        self.assertEqual(size['basis'], 'program')
        self.assertAlmostEqual(size['height_m'], 0.6)
        self.assertAlmostEqual(size['width_m'], 0.4)


if __name__ == '__main__':
    unittest.main()
