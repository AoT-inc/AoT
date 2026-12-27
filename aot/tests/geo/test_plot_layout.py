# coding=utf-8
"""Planting layout on a drawn plot (p7_21): validation, round-trip, counts, lifecycle.

Uses a temp sqlite DB only.
"""
import math
import os
import tempfile
import unittest
from unittest import mock

from aot.aot_flask import routes_geo  # noqa: F401  (import order: registers routes_geo_plot)
from aot.space import plot_context
from aot.space import plot_layout as pl
from aot.space import plot_visual as pv
from aot.utils.timekit import FARM, today_at

LAT = 35.8
_M_LAT = 111320.0
_M_LNG = _M_LAT * math.cos(math.radians(LAT))


def _feat(length_m=40.0, width_m=10.0, angle_deg=30.0):
    a = math.radians(angle_deg)
    ring = []
    for x, y in ((0, 0), (length_m, 0), (length_m, width_m), (0, width_m), (0, 0)):
        rx, ry = x * math.cos(a) - y * math.sin(a), x * math.sin(a) + y * math.cos(a)
        ring.append([127.0 + rx / _M_LNG, LAT + ry / _M_LAT])
    return {'type': 'Feature', 'properties': {},
            'geometry': {'type': 'Polygon', 'coordinates': [ring]}}


FULL = {'bed_pitch_cm': 160, 'rows_per_bed': 2, 'plant_spacing_cm': 30,
        'angle_deg': 30, 'margin_cm': 50}


class Clean(unittest.TestCase):
    def test_empty_forms_mean_automatic(self):
        for raw in (None, {}, {'plant_spacing_cm': ''}, {'margin_cm': None}):
            self.assertEqual(pl.clean(raw), (None, None), raw)

    def test_numbers_and_numeric_strings(self):
        self.assertEqual(
            pl.clean({'plant_spacing_cm': '30', 'row_spacing_cm': 45.5}),
            ({'plant_spacing_cm': 30, 'row_spacing_cm': 45.5}, None))

    def test_rejections(self):
        for raw in ([], 'x', {'mulch': 1}, {'plant_spacing_cm': 0},
                    {'plant_spacing_cm': 'wide'}, {'plant_spacing_cm': float('nan')},
                    {'plant_spacing_cm': float('inf')}, {'plant_spacing_cm': True},
                    {'margin_cm': -1}, {'angle_deg': 200}, {'angle_deg': -5},
                    {'bed_pitch_cm': 160}, {'rows_per_bed': 2},
                    {'bed_pitch_cm': 160, 'rows_per_bed': 2.5},
                    {'bed_pitch_cm': 160, 'rows_per_bed': 0}):
            layout, err = pl.clean(raw)
            self.assertIsNone(layout, raw)
            self.assertTrue(err, raw)

    def test_angle_180_is_0(self):
        self.assertEqual(pl.clean({'angle_deg': 180}), ({'angle_deg': 0}, None))
        self.assertEqual(pl.clean({'angle_deg': 179.99}), ({'angle_deg': 0}, None))

    def test_beds_replace_the_row_spacing(self):
        out, err = pl.clean(dict(FULL, row_spacing_cm=40))
        self.assertIsNone(err)
        self.assertNotIn('row_spacing_cm', out)

    def test_successor_of_the_same_crop_inherits_all(self):
        self.assertEqual(pl.for_successor(FULL, True), FULL)

    def test_successor_of_another_crop_keeps_the_place(self):
        self.assertEqual(pl.for_successor(FULL, False),
                         {'bed_pitch_cm': 160, 'rows_per_bed': 2,
                          'angle_deg': 30, 'margin_cm': 50})
        self.assertIsNone(pl.for_successor({'plant_spacing_cm': 30}, False))


class _DB(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from flask import Flask
        from aot.aot_flask.extensions import db
        import aot.databases.models  # noqa: F401

        cls._tmp = tempfile.TemporaryDirectory()
        app = Flask(__name__)
        app.config['SQLALCHEMY_DATABASE_URI'] = \
            'sqlite:///' + os.path.join(cls._tmp.name, 'layout.db')
        app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
        db.init_app(app)
        cls._app = app
        cls._ctx = app.app_context()
        cls._ctx.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        from aot.aot_flask.extensions import db
        db.session.remove()
        cls._ctx.pop()
        cls._tmp.cleanup()

    def _save(self, **over):
        from aot.aot_flask.geo import plot_io
        payload = {'map_uuid': 'm1', 'feature': _feat(), 'subject': '상추',
                   'started_on': today_at(FARM).isoformat()}
        payload.update(over)
        return plot_io.save_plot(payload)

    def _update(self, uid, **data):
        from aot.aot_flask.geo import plot_io
        return plot_io.save_plot(dict(data, unique_id=uid))

    def _row(self, uid):
        from aot.databases.models import GeoPlot
        return GeoPlot.query.filter_by(unique_id=uid).first()

    def _new(self, layout=FULL):
        out, err = self._save(layout=layout)
        self.assertIsNone(err)
        return out['unique_id']


class RoundTrip(_DB):
    def test_create_read_clear(self):
        uid = self._new()
        self.assertEqual(self._row(uid).layout, FULL)
        self.assertEqual(plot_context.to_dict(self._row(uid))['layout'], FULL)
        out, err = self._update(uid, layout=None)
        self.assertIsNone(err)
        self.assertNotIn('layout', out)
        from aot.aot_flask.extensions import db
        raw = db.session.execute(
            db.text('SELECT layout IS NULL FROM geo_plot WHERE unique_id = :u'),
            {'u': uid}).scalar()
        self.assertEqual(raw, 1)

    def test_plot_without_a_layout_has_no_key(self):
        out, err = self._save()
        self.assertIsNone(err)
        self.assertNotIn('layout', out)

    def test_partial_save_keeps_it(self):
        uid = self._new()
        _out, err = self._update(uid, name='renamed')
        self.assertIsNone(err)
        self.assertEqual(self._row(uid).layout, FULL)

    def test_shape_edit_keeps_it(self):
        uid = self._new()
        _out, err = self._update(uid, feature=_feat(length_m=55.0))
        self.assertIsNone(err)
        self.assertEqual(self._row(uid).layout, FULL)

    def test_invalid_is_rejected_and_nothing_changes(self):
        uid = self._new()
        out, err = self._update(uid, layout={'bed_pitch_cm': 160}, name='nope')
        self.assertIsNone(out)
        self.assertIn('rows_per_bed', err)
        self.assertEqual(self._row(uid).layout, FULL)

    def test_facility_plot_cannot_have_one(self):
        with mock.patch('aot.aot_flask.geo.plot_io._resolve_parent',
                        return_value=('f1', None, None)):
            out, err = self._save(feature=None, facility_uuid='f1', layout=FULL)
        self.assertIsNone(out)
        self.assertIn('own drawn area', err)

    def test_ended_plot_cannot_be_rearranged(self):
        from aot.aot_flask.geo import plot_io
        uid = self._new()
        _out, err = plot_io.end_plot(uid)
        self.assertIsNone(err)
        self.assertEqual(self._row(uid).layout, FULL)
        out, err = self._update(uid, layout={'plant_spacing_cm': 20})
        self.assertIsNone(out)
        self.assertIn('VP-6', err)
        self.assertEqual(self._row(uid).layout, FULL)


class Lifecycle(_DB):
    def test_copy_same_crop(self):
        from aot.aot_flask.geo import plot_io
        out, err = plot_io.copy_plot(self._new())
        self.assertIsNone(err)
        self.assertEqual(self._row(out['unique_id']).layout, FULL)

    def test_copy_other_crop(self):
        from aot.aot_flask.geo import plot_io
        out, err = plot_io.copy_plot(self._new(), subject='고추')
        self.assertIsNone(err)
        self.assertEqual(self._row(out['unique_id']).layout,
                         pl.for_successor(FULL, False))

    def test_succeed_same_crop_and_history_keeps_the_old_one(self):
        from aot.aot_flask.geo import plot_io
        uid = self._new()
        out, err = plot_io.succeed_plot(uid)
        self.assertIsNone(err)
        self.assertEqual(self._row(out['next']['unique_id']).layout, FULL)
        self.assertEqual(out['ended']['layout'], FULL)
        past = {r.unique_id: plot_context.to_dict(r)
                for r, _m2 in plot_context.plots_overlapping(
                    'm1', _feat()['geometry'])}
        self.assertEqual(past[uid]['layout'], FULL)

    def test_succeed_other_crop(self):
        from aot.aot_flask.geo import plot_io
        out, err = plot_io.succeed_plot(self._new(), subject='고추')
        self.assertIsNone(err)
        self.assertEqual(self._row(out['next']['unique_id']).layout,
                         pl.for_successor(FULL, False))

    def test_split_pieces_start_automatic(self):
        from aot.aot_flask import routes_geo_plot as routes
        shape = mock.Mock(geo_id='m1', unique_id='z1')
        strips = [{'index': 1, 'geometry': _feat()['geometry']}]
        app = self._app
        with mock.patch.object(routes, '_require_edit', return_value=None), \
                mock.patch.object(routes, 'split_args_from', return_value=({}, None)), \
                mock.patch.object(routes, 'compute_split',
                                  return_value=((strips, {}, shape), None)), \
                app.test_request_context(method='POST', json={
                    'subject': '상추', 'started_on': today_at(FARM).isoformat(),
                    'layout': FULL}):
            body = routes.api_plot_split_apply.__wrapped__().get_json()
        self.assertTrue(body['ok'], body)
        self.assertIsNone(self._row(body['created'][0]['unique_id']).layout)


class MapAndAi(_DB):
    """The map and the AI tool count the same rows and plants."""

    def _visual(self, uid, form_stage=True):
        import types
        row = self._row(uid)
        item = {'unique_id': uid, 'active': True, 'planned': False}
        program = None
        if form_stage:
            item['stage'] = {'state': 'past_end'}
            program = types.SimpleNamespace(name='상추', subject='lettuce')
        with mock.patch.object(plot_context, 'effective_stages',
                               return_value=[{}]):
            return pv.visual_for(row, item, program)

    def _ai(self, uid, **kw):
        from aot.tools.aot_data_tool_service import AoTDataToolService as SpaceTools
        with mock.patch.object(SpaceTools, '_plot_terrain_of', return_value=None,
                               create=True):
            return SpaceTools._plot_brief(self._row(uid), **kw).get(
                'capacity_estimate')

    def test_bedded(self):
        uid = self._new()
        arr = self._visual(uid)['arrangement']
        dims = pl.frame(self._row(uid), FULL)
        want = plot_context.capacity_estimate(
            dims, plant_spacing_cm=30, edge_margin_cm=50,
            bed_pitch_cm=160, rows_per_bed=2)
        self.assertEqual((arr['rows'], arr['plants_per_row'], arr['total_plants']),
                         (want['rows_possible'], want['plants_per_row'],
                          want['total_plants']))
        self.assertEqual(arr['rows'], 10)           # 5 beds in 9 m, 2 rows each
        self.assertEqual(arr['bed_pitch_m'], 1.6)
        self.assertEqual(arr['margin_m'], 0.5)
        cap = self._ai(uid)
        self.assertEqual(cap['total_plants'], arr['total_plants'])
        self.assertTrue(cap['basis'].startswith('Counted with the planting layout'))

    def test_flat_with_plant_spacing_only(self):
        uid = self._new({'plant_spacing_cm': 50})
        arr = self._visual(uid)['arrangement']
        self.assertEqual(arr['row_spacing_m'], 0.5)
        self.assertEqual(self._ai(uid)['total_plants'], arr['total_plants'])
        self.assertNotIn('ask_user', self._ai(uid))

    def test_callers_numbers_win(self):
        uid = self._new()
        cap = self._ai(uid, row_spacing_cm=100, plant_spacing_cm=100)
        self.assertEqual(cap['layout'], 'flat')
        self.assertNotIn('saved on this plot', cap['basis'])

    def test_no_stored_plant_spacing_no_default_count(self):
        uid = self._new({'angle_deg': 10})
        self.assertIsNone(self._ai(uid))

    def test_automatic_is_unchanged(self):
        out, _err = self._save()
        vis = self._visual(out['unique_id'])
        self.assertEqual(vis['arrangement'], {
            'mode': 'rows', 'row_spacing_m': 0.3, 'plant_spacing_m': 0.3,
            'rows': 33, 'plants_per_row': 133, 'total_plants': 4389})
        self.assertAlmostEqual(vis['rect']['angle_deg'], 30, delta=0.2)

    def test_row_direction_turns_the_counting_frame(self):
        uid = self._new({'angle_deg': 120, 'plant_spacing_cm': 100})
        vis = self._visual(uid)
        self.assertEqual(vis['rect']['angle_deg'], 120)
        self.assertAlmostEqual(vis['rect']['length_m'], 10, delta=0.2)
        self.assertAlmostEqual(vis['rect']['width_m'], 40, delta=0.2)
        along_long = self._visual(self._new({'plant_spacing_cm': 100}))['rect']
        self.assertAlmostEqual(vis['rect']['center'][0], along_long['center'][0], 6)
        self.assertAlmostEqual(vis['rect']['center'][1], along_long['center'][1], 6)

    def test_oblique_rows_do_not_multiply_the_count(self):
        uid = self._new({'angle_deg': 75, 'plant_spacing_cm': 50})
        arr = self._visual(uid)['arrangement']
        along = self._visual(self._new({'plant_spacing_cm': 50}))['arrangement']
        self.assertAlmostEqual(arr['total_plants'] / along['total_plants'], 1.0,
                               delta=0.1)
        self.assertGreater(arr['cells_per_row'], arr['plants_per_row'])
        self.assertEqual(self._ai(uid)['total_plants'], arr['total_plants'])

    def test_no_size_with_spacing_gives_positions_but_no_size(self):
        uid = self._new({'plant_spacing_cm': 100})
        vis = self._visual(uid, form_stage=False)
        self.assertEqual(vis['basis'], 'none')
        self.assertIsNone(vis['height_m'])
        self.assertEqual(vis['arrangement']['mode'], 'rows')
        self.assertGreater(vis['arrangement']['total_plants'], 0)

    def test_no_size_without_spacing_stays_a_cover(self):
        uid = self._new({'angle_deg': 10})
        self.assertEqual(self._visual(uid, form_stage=False)['arrangement'],
                         {'mode': 'cover'})


class Preview(_DB):
    def _post(self, uid, body):
        from aot.aot_flask import routes_geo_plot as routes
        with mock.patch.object(routes, '_require_edit', return_value=None), \
                self._app.test_request_context(method='POST', json=body):
            res = routes.api_plot_layout_preview.__wrapped__(uid)
        if isinstance(res, tuple):
            return res[1], res[0].get_json()
        return 200, res.get_json()

    def test_preview_does_not_save(self):
        uid = self._new({'plant_spacing_cm': 100})
        code, body = self._post(uid, {'layout': {'plant_spacing_cm': 25}})
        self.assertEqual(code, 200)
        self.assertEqual(body['visual']['arrangement']['plant_spacing_m'], 0.25)
        self.assertEqual(self._row(uid).layout, {'plant_spacing_cm': 100})

    def test_preview_of_automatic(self):
        uid = self._new({'plant_spacing_cm': 100})
        code, body = self._post(uid, {'layout': None})
        self.assertEqual(code, 200)
        self.assertEqual(body['visual']['arrangement'], {'mode': 'cover'})

    def test_invalid(self):
        code, _body = self._post(self._new(), {'layout': {'margin_cm': -3}})
        self.assertEqual(code, 400)

    def test_missing_plot(self):
        self.assertEqual(self._post('nope', {})[0], 404)


class Migration(unittest.TestCase):
    def test_upgrade_is_rerunnable_and_downgrades(self):
        import importlib.util
        import sqlalchemy as sa
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        path = os.path.join(os.path.dirname(__file__), '..', '..', '..', 'alembic_db',
                            'alembic', 'versions', 'p7_21_plot_layout_20261216.py')
        spec = importlib.util.spec_from_file_location('p7_21', path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        engine = sa.create_engine('sqlite://')
        with engine.connect() as conn:
            conn.execute(sa.text('CREATE TABLE geo_plot (id INTEGER PRIMARY KEY)'))
            with Operations.context(MigrationContext.configure(conn)):
                cols = lambda: {c['name'] for c in sa.inspect(conn).get_columns('geo_plot')}
                mod.upgrade()
                mod.upgrade()
                self.assertIn('layout', cols())
                mod.downgrade()
                self.assertNotIn('layout', cols())


if __name__ == '__main__':
    unittest.main()
