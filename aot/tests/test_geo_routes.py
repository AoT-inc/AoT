# coding=utf-8
"""Route controller: key storage and redaction, settings merge, daily limit, request parsing."""
import json
import os
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

from aot.utils import routing as R
from aot.utils.timekit import iso_utc, utc_now

PTS = [{'lat': 35.8, 'lng': 127.1}, {'lat': 35.9, 'lng': 127.2}]


class RouteController(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from flask import Flask
        from aot.aot_flask.extensions import db
        import aot.databases.models  # noqa: F401
        cls._tmp = tempfile.TemporaryDirectory()
        app = Flask(__name__)
        app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + os.path.join(cls._tmp.name, 'geo.db')
        app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
        db.init_app(app)
        cls._ctx = app.app_context()
        cls._ctx.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        from aot.aot_flask.extensions import db
        db.session.remove()
        cls._ctx.pop()
        cls._tmp.cleanup()

    def setUp(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import GeoLayer, GeoSetting
        from aot.aot_flask.geo import geo_routes
        self.db, self.C = db, geo_routes
        GeoLayer.query.delete()
        GeoSetting.query.delete()
        self.s = GeoSetting(providers='{}', keys=json.dumps({'vworld_key': 'tile-key'}))
        db.session.add(self.s)
        db.session.commit()
        R.clear_cache()
        usage = os.path.join(self._tmp.name, 'usage.json')
        if os.path.exists(usage):
            os.remove(usage)
        p = mock.patch.object(geo_routes, '_usage_path', return_value=usage)
        p.start()
        self.addCleanup(p.stop)

    def save(self, **form):
        providers, keys = json.loads(self.s.providers), json.loads(self.s.keys)
        self.C.apply_settings(form, providers, keys)
        self.s.providers, self.s.keys = json.dumps(providers), json.dumps(keys)
        self.db.session.commit()

    def test_default_service(self):
        self.assertEqual('openrouteservice', self.C.chosen_id())

    def test_routing_keys_never_leave_through_state_or_views(self):
        self.save(route_provider='openrouteservice', route_api_key='SECRET-ORS')
        self.save(route_provider='mapbox', route_api_key='SECRET-MB')
        self.assertEqual({'vworld_key': 'tile-key'}, self.s.state_dict()['keys'])
        for payload in (self.s.state_dict(), self.C.settings_view(), self.C.status()):
            self.assertNotIn('SECRET', json.dumps(payload))
        by_id = {p['id']: p for p in self.C.settings_view()['route_providers']}
        self.assertTrue(by_id['mapbox']['key_set'] and by_id['openrouteservice']['key_set'])

    def test_empty_field_keeps_the_key_and_clear_removes_it(self):
        self.save(route_provider='mapbox', route_api_key='SECRET')
        self.save(route_provider='mapbox', route_api_key='')
        self.assertEqual('SECRET', self.C.resolve()[1])
        self.save(route_provider='mapbox', route_api_key_clear='true')
        self.assertEqual('', self.C.resolve()[1])
        self.assertEqual('tile-key', json.loads(self.s.keys)['vworld_key'])

    def test_saving_other_settings_does_not_touch_routing(self):
        self.save(route_provider='mapbox', route_api_key='SECRET')
        self.save(max_zoom='20')
        self.assertEqual(('mapbox', 'SECRET'), (self.C.chosen_id(), self.C.resolve()[1]))

    def test_plan_without_key(self):
        with self.assertRaises(R.RouteError) as e:
            self.C.plan({'points': PTS})
        self.assertEqual('no_key', e.exception.code)

    def test_plan_uses_the_chosen_service_and_its_key(self):
        self.save(route_provider='mapbox', route_api_key='SECRET')
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {'code': 'Ok', 'routes': [{'distance': 10, 'duration': 5, 'legs': [],
                                                            'geometry': {'coordinates': []}}]}
        when = utc_now() + timedelta(days=1)
        with mock.patch('requests.request', return_value=resp) as http:
            out = self.C.plan({'points': PTS, 'mode': 'car', 'depart_at': iso_utc(when)})
        self.assertEqual('SECRET', http.call_args.kwargs['params']['access_token'])
        self.assertIn('depart_at', http.call_args.kwargs['params'])
        self.assertEqual(('mapbox', True), (out['provider'], out['traffic']))
        self.assertNotIn('SECRET', json.dumps(out))

    def test_past_or_garbage_departure_is_refused(self):
        for value in (iso_utc(utc_now() - timedelta(hours=2)), 'tomorrow-ish'):
            with self.assertRaises(R.RouteError) as e:
                self.C.plan({'points': PTS, 'depart_at': value})
            self.assertEqual('bad_input', e.exception.code)

    def test_a_key_that_cannot_be_an_api_key_is_refused_on_save(self):
        self.save(route_provider='openrouteservice', route_api_key='good-key')
        for bad in ('내 키 입니다', 'two words'):
            with self.assertRaises(R.RouteError) as e:
                self.save(route_provider='openrouteservice', route_api_key=bad)
            self.assertEqual('bad_key', e.exception.code)
        self.assertEqual('good-key', self.C.resolve()[1])

    def test_an_already_stored_bad_key_is_an_answer_not_a_crash(self):
        self.s.keys = json.dumps({'route_openrouteservice': '내 키 입니다'})
        self.db.session.commit()
        with mock.patch('requests.request') as http:
            with self.assertRaises(R.RouteError) as e:
                self.C.plan({'points': PTS})
        self.assertEqual('bad_key', e.exception.code)
        http.assert_not_called()
        self.assertFalse(os.path.exists(self.C._usage_path()))

    def test_daily_limit(self):
        p = mock.Mock(id='x', daily_limit=2)
        self.C.count_call(p)
        self.C.count_call(p)
        with self.assertRaises(R.RouteError) as e:
            self.C.count_call(p)
        self.assertEqual('quota', e.exception.code)
        self.C.count_call(mock.Mock(id='other', daily_limit=2))

    def test_a_gis_layer_that_can_route_is_offered(self):
        from aot.databases.models import GeoLayer
        layer = GeoLayer(name='Regional', type='gis_regional', options=json.dumps({'api_key': 'LAYER-SECRET'}))
        self.db.session.add(layer)
        self.db.session.commit()

        class Regional(R.RoutingProvider):
            signup_url = 'https://example.test'
        mod = mock.Mock()
        mod.InputModule.route_provider_class = Regional
        with mock.patch('aot.utils.inputs.parse_input_information',
                        return_value={'gis_regional': {'file_path': '/x.py', 'key_field': 'api_key'}}), \
             mock.patch('aot.utils.modules.load_module_from_file', return_value=(mod, None)):
            view = self.C.settings_view()
            provider, key = self.C.resolve(layer.unique_id)
        item = [p for p in view['route_providers'] if not p['builtin']]
        self.assertEqual([('Regional', True)], [(p['name'], p['key_set']) for p in item])
        self.assertEqual('LAYER-SECRET', key)
        self.assertNotIn('LAYER-SECRET', json.dumps(view))


if __name__ == '__main__':
    unittest.main()
