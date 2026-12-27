# coding=utf-8
"""Saved work paths: save/overwrite/list/delete, stale detection, map listing,
and removal together with a mis-entered plot."""
import os
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

GEOM = {'type': 'Polygon', 'coordinates': [[
    [127.0, 35.8], [127.0011, 35.8], [127.0011, 35.80055], [127.0, 35.80055],
    [127.0, 35.8]]]}
MOVED = {'type': 'Polygon', 'coordinates': [[
    [127.0, 35.8], [127.0012, 35.8], [127.0012, 35.80055], [127.0, 35.80055],
    [127.0, 35.8]]]}
PARAMS = {'work_width_m': '6', 'margin_m': '3', 'altitude_m': '15'}


class FieldPathStoreTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from flask import Flask
        from flask_babel import Babel
        from aot.aot_flask.extensions import db
        import aot.databases.models  # noqa: F401

        cls._tmp = tempfile.TemporaryDirectory()
        app = Flask(__name__)
        app.config['SQLALCHEMY_DATABASE_URI'] = \
            'sqlite:///' + os.path.join(cls._tmp.name, 'field_path.db')
        app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
        db.init_app(app)
        Babel(app)
        cls.app = app
        cls._ctx = app.app_context()
        cls._ctx.push()
        db.create_all()
        # Same import order as the app (routes_geo pulls in the plot routes).
        import aot.aot_flask.routes_geo  # noqa: F401

    @classmethod
    def tearDownClass(cls):
        from aot.aot_flask.extensions import db
        db.session.remove()
        cls._ctx.pop()
        cls._tmp.cleanup()

    def setUp(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import GeoFieldPath, GeoPlot
        GeoFieldPath.query.delete()
        GeoPlot.query.delete()
        db.session.commit()

    # -- helpers -----------------------------------------------------------

    def _plot(self, geom=GEOM, map_uuid='map-a', ended=False):
        from aot.aot_flask.extensions import db
        from aot.databases.models import GeoPlot
        from aot.utils.timekit import FARM, today_at
        today = today_at(FARM)
        row = GeoPlot(geo_id=map_uuid, subject='crop',
                      started_on=today - timedelta(days=10),
                      ended_on=(today - timedelta(days=1)) if ended else None,
                      feature={'type': 'Feature', 'properties': {},
                               'geometry': geom})
        db.session.add(row)
        db.session.commit()
        return row

    def _save(self, row, name='A', uuid=None):
        from aot.aot_flask.geo import field_path_store
        from aot.space import plot_context
        from aot.utils.field_path import planner
        geometry = plot_context.geometry_of(row)
        path = planner.plan_coverage(geometry, planner.parse_params(PARAMS))
        return field_path_store.save(row, geometry, name, PARAMS, [], path,
                                     path_uuid=uuid, user='tester')

    def _call(self, view, *args, method='POST', body=None, query=''):
        from aot.aot_flask import routes_geo_field_path as routes
        with self.app.test_request_context('/x' + query, method=method,
                                           json=body), \
                mock.patch.object(routes, '_require_edit', lambda: None):
            resp = self.app.make_response(view.__wrapped__(*args))
            return resp.status_code, resp.get_json()

    # -- store -------------------------------------------------------------

    def test_save_list_overwrite_delete(self):
        from aot.aot_flask.geo import field_path_store
        row = self._plot()
        item, err = self._save(row, 'Spring')
        self.assertIsNone(err)
        self.assertFalse(item['stale'])

        items = field_path_store.list_for_plot(row)
        self.assertEqual([i['name'] for i in items], ['Spring'])
        self.assertEqual(items[0]['params'], PARAMS)
        self.assertTrue(items[0]['updated_at'].endswith('+00:00'))

        again, err = self._save(row, 'Renamed', uuid=item['uuid'])
        self.assertIsNone(err)
        self.assertEqual(again['uuid'], item['uuid'])
        self.assertEqual([i['name'] for i in field_path_store.list_for_plot(row)],
                         ['Renamed'])

        self.assertTrue(field_path_store.delete(item['uuid']))
        self.assertFalse(field_path_store.delete(item['uuid']))
        self.assertEqual(field_path_store.list_for_plot(row), [])

    def test_name_is_required_and_bounded(self):
        row = self._plot()
        self.assertEqual(self._save(row, '   ')[1], 'bad_name')
        self.assertEqual(self._save(row, 'x' * 129)[1], 'bad_name')

    def test_overwrite_of_another_plots_path_is_not_found(self):
        mine, other = self._plot(), self._plot()
        item, _ = self._save(other, 'Theirs')
        self.assertEqual(self._save(mine, 'Mine', uuid=item['uuid'])[1],
                         'not_found')

    def test_blocked_path_is_not_saved(self):
        from aot.aot_flask.geo import field_path_store
        row = self._plot()
        blocked = {'segments': [], 'checks': [{'code': 'no_area',
                                               'severity': 'block'}]}
        _, err = field_path_store.save(row, GEOM, 'A', PARAMS, [], blocked)
        self.assertEqual(err, 'blocked')

    def test_redrawn_outline_makes_saved_path_stale(self):
        from aot.aot_flask.extensions import db
        from aot.aot_flask.geo import field_path_store
        row = self._plot()
        self._save(row)
        row.feature = {'type': 'Feature', 'properties': {}, 'geometry': MOVED}
        db.session.commit()
        self.assertTrue(field_path_store.list_for_plot(row)[0]['stale'])

    def test_snapshot_keeps_lines_and_drops_playback(self):
        from aot.databases.models import GeoFieldPath
        row = self._plot()
        self._save(row)
        stored = GeoFieldPath.query.first().path
        self.assertEqual(set(stored), {'segments', 'stats'})
        self.assertTrue(stored['segments'])
        self.assertEqual(set(stored['segments'][0]), {'kind', 'line'})

    def test_map_listing_only_active_plots_of_that_map(self):
        from aot.aot_flask.geo import field_path_store
        live = self._plot()
        ended = self._plot(ended=True)
        elsewhere = self._plot(map_uuid='map-b')
        for r in (live, ended, elsewhere):
            self._save(r)
        items = field_path_store.list_for_map('map-a')
        self.assertEqual([i['plot_uuid'] for i in items], [live.unique_id])
        self.assertIn('path', items[0])
        self.assertNotIn('params', items[0])
        self.assertEqual(items[0]['altitude_m'], 15.0)

    def test_map_listing_altitude_is_a_number_or_none(self):
        from aot.aot_flask.geo.field_path_store import _altitude
        self.assertEqual(_altitude({'altitude_m': '12.5'}), 12.5)
        for params in (None, {}, {'altitude_m': ''}, {'altitude_m': 'x'},
                       {'altitude_m': '0'}):
            self.assertIsNone(_altitude(params))

    def test_plot_delete_removes_its_paths(self):
        from aot.aot_flask.geo import field_path_store, plot_io
        row, keep = self._plot(), self._plot()
        self._save(row)
        self._save(keep)
        result, err = plot_io.delete_plot(row.unique_id)
        self.assertIsNone(err)
        self.assertEqual(result['deleted_work_paths'], 1)
        self.assertEqual(len(field_path_store.list_for_plot(keep)), 1)

    # -- routes ------------------------------------------------------------

    def test_save_route_replans_and_lists(self):
        from aot.aot_flask import routes_geo_field_path as routes
        row = self._plot()
        status, data = self._call(routes.api_plot_work_path_save, row.unique_id,
                                  body={'name': 'A', 'params': PARAMS,
                                        'exclusions': []})
        self.assertEqual(status, 200, data)
        status, data = self._call(routes.api_plot_work_paths, row.unique_id,
                                  method='GET')
        self.assertEqual([i['name'] for i in data['items']], ['A'])

    def test_save_route_refuses_bad_params(self):
        from aot.aot_flask import routes_geo_field_path as routes
        row = self._plot()
        status, data = self._call(routes.api_plot_work_path_save, row.unique_id,
                                  body={'name': 'A',
                                        'params': {'work_width_m': '0'}})
        self.assertEqual(status, 400)
        self.assertEqual(data['code'], 'bad_param')

    def test_map_route_needs_map(self):
        from aot.aot_flask import routes_geo_field_path as routes
        status, _ = self._call(routes.api_map_work_paths, method='GET')
        self.assertEqual(status, 400)


if __name__ == '__main__':
    unittest.main()
