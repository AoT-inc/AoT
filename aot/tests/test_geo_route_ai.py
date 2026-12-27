# coding=utf-8
"""AI route (MCP find.route → find_route → geo_routes.plan_between → plan): place names, departure
time in the farm clock (other zone, DST), compact answer, no key leak, errors. No live calls."""
import json
import os
import tempfile
import unittest
from unittest import mock

from aot.utils import routing as R


def _ors(segments):
    resp = mock.Mock(status_code=200)
    resp.json.return_value = {'features': [{
        'properties': {'summary': {'distance': sum(d for d, _ in segments), 'duration': sum(t for _, t in segments)},
                       'segments': [{'distance': d, 'duration': t} for d, t in segments]},
        'geometry': {'coordinates': [[127.1, 35.8], [127.2, 35.9]] * 50}}]}
    return resp


class _RouteBase(unittest.TestCase):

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
        from aot.databases.models import GeoFavorite, GeoLayer, GeoSetting
        from aot.aot_flask.geo import geo_favorites, geo_routes
        from aot.tools.aot_data_tool_service import AoTDataToolService
        self.C, self.F, self.tool = geo_routes, geo_favorites, AoTDataToolService.find_route
        GeoLayer.query.delete()
        GeoSetting.query.delete()
        GeoFavorite.query.delete()
        db.session.add(GeoSetting(providers='{}', keys=json.dumps({'route_openrouteservice': 'SECRET-ORS'})))
        db.session.commit()
        R.clear_cache()
        usage = os.path.join(self._tmp.name, 'usage.json')
        if os.path.exists(usage):
            os.remove(usage)
        patches = [mock.patch.object(geo_routes, '_usage_path', return_value=usage),
                   mock.patch('aot.utils.timekit._system_tz_name', return_value='Asia/Seoul'),
                   mock.patch('aot.aot_flask.geo.geo_lookup.find_location',
                              return_value={'status': 'no_match', 'results': []})]
        started = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.lookup = started[2]
        self.F.add('Barn', 35.8, 127.1, created_by='kim', shared=True)
        self.F.add('Co-op', 35.9, 127.2, created_by='kim', shared=True)
        self.F.add('My secret spot', 36.0, 127.3, created_by='kim', shared=False)

    def run_tool(self, segments, **kw):
        with mock.patch('requests.request', return_value=_ors(segments)) as http:
            out = self.tool(**kw)
        return out, http


class RouteForAI(_RouteBase):

    def test_favorites_coordinates_and_order_give_a_compact_answer(self):
        out, http = self.run_tool([(1000, 120), (2500, 300)], points=['barn', 'Co-op', '36.1, 127.4'], mode='walk')
        self.assertEqual('ok', out['status'])
        sent = http.call_args.kwargs['json']['coordinates']
        self.assertEqual([[127.1, 35.8], [127.2, 35.9], [127.4, 36.1]], sent)
        self.assertIn('foot-walking', http.call_args.args[1])
        self.assertEqual((3500, 420, 'walk'), (out['distance_m'], out['duration_s'], out['mode']))
        self.assertEqual([('Barn', 'Co-op', 1000, 120), ('Co-op', '36.1, 127.4', 2500, 300)],
                         [(x['from'], x['to'], x['distance_m'], x['duration_s']) for x in out['legs']])
        text = json.dumps(out)
        self.assertNotIn('SECRET', text)
        self.assertNotIn('geometry', text)
        self.assertNotIn('coordinates', text)
        self.assertLess(len(text), 700)

    def test_lat_lng_split_by_a_comma_list_host_is_paired_back(self):
        out, http = self.run_tool([(10, 1)], points=['35.8', '127.1', 'Co-op'])
        self.assertEqual('ok', out['status'], out)
        self.assertEqual([[127.1, 35.8], [127.2, 35.9]], http.call_args.kwargs['json']['coordinates'])

    def test_private_favorites_are_not_visible_to_the_ai(self):
        out, http = self.run_tool([(10, 1)], points=['Barn', 'My secret spot'])
        self.assertEqual(('error', 'no_place'), (out['status'], out['code']))
        self.assertIn('Place 2', out['message'])
        http.assert_not_called()

    def test_several_matches_ask_with_candidates(self):
        self.F.add('Barn north', 35.81, 127.11, created_by='kim', shared=True)
        out, http = self.run_tool([(10, 1)], points=['barn n', 'Co-op'])
        self.assertEqual('ok', out['status'])                    # one substring match is fine
        out, http = self.run_tool([(10, 1)], points=['ba', 'Co-op'])
        self.assertEqual('ambiguous', out['code'])
        self.assertEqual({'Barn', 'Barn north'}, {c['name'] for c in out['candidates']})
        http.assert_not_called()
        out, _ = self.run_tool([(10, 1)], points=['Barn', 'Co-op'])   # an exact name wins over "Barn north"
        self.assertEqual('ok', out['status'])

    def test_address_search_is_used_and_flagged_and_its_errors_do_not_leak(self):
        self.lookup.return_value = {'status': 'ok', 'results': [
            {'name': 'Gurye station', 'lat': 35.2, 'lng': 127.5, 'address': 'Gurye'}]}
        out, _ = self.run_tool([(10, 1)], points=['Barn', 'Gurye station'])
        self.assertEqual(['Gurye station'], out['found_by_search'])
        self.lookup.return_value = {'status': 'ok', 'results': [
            {'name': 'A', 'lat': 1, 'lng': 1, 'address': 'x'}, {'name': 'B', 'lat': 2, 'lng': 2, 'address': 'y'}]}
        out, _ = self.run_tool([(10, 1)], points=['Barn', 'station'])
        self.assertEqual(('ambiguous', ['A', 'B']), (out['code'], [c['name'] for c in out['candidates']]))
        self.lookup.return_value = {'status': 'error', 'code': 'failed',
                                    'error': 'HTTPError https://x/?key=LEAKED-KEY'}
        out, _ = self.run_tool([(10, 1)], points=['Barn', 'somewhere'])
        self.assertEqual('no_place', out['code'])
        self.assertNotIn('LEAKED', json.dumps(out))

    def test_departure_is_farm_local_time(self):
        out, http = self.run_tool([(10, 3600)], points=['Barn', 'Co-op'], time='2027-01-05 07:00')
        self.assertEqual('2027-01-05T07:00:00+09:00', out['depart_at'])
        self.assertEqual('2027-01-05T08:00:00+09:00', out['arrive_at'])
        self.assertFalse(out['departure_time_used'])            # openrouteservice ignores it; said, not faked
        self.assertFalse(out['traffic'])

    def test_departure_in_another_zone_across_dst(self):
        from aot.utils.timekit import FARM, wall_to_utc
        with mock.patch('aot.utils.timekit._system_tz_name', return_value='America/New_York'):
            self.assertEqual('2027-03-14T07:30:00+00:00', self.C._departure('2027-03-14 03:30').isoformat())  # EDT
            self.assertEqual('2027-03-13T08:30:00+00:00', self.C._departure('2027-03-13 03:30').isoformat())  # EST
            self.assertEqual(wall_to_utc('2027-03-14T03:30:00+02:00', FARM), self.C._departure('2027-03-14T03:30:00+02:00'))
            out, _ = self.run_tool([(10, 60)], points=['Barn', 'Co-op'], time='2027-03-14 03:30')
        self.assertEqual('2027-03-14T03:30:00-04:00', out['depart_at'])

    def test_mapbox_uses_the_departure_time(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import GeoSetting
        s = GeoSetting.query.first()
        s.providers = json.dumps({'route_provider': 'mapbox'})
        s.keys = json.dumps({'route_mapbox': 'SECRET-MB'})
        db.session.commit()
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {'code': 'Ok', 'routes': [{'distance': 10, 'duration': 5, 'legs': [{'distance': 10, 'duration': 5}],
                                                            'geometry': {'coordinates': []}}]}
        with mock.patch('requests.request', return_value=resp) as http:
            out = self.tool(points=['Barn', 'Co-op'], time='2027-01-05 07:00')
        self.assertEqual('2027-01-04T22:00:00Z', http.call_args.kwargs['params']['depart_at'])
        self.assertNotIn('departure_time_used', out)
        self.assertNotIn('SECRET', json.dumps(out))

    def test_errors_are_answers(self):
        cases = [(dict(points=['Barn']), 'bad_input'),
                 (dict(points='Barn to Co-op'), 'bad_input'),
                 (dict(points=['Barn'] * 11), 'too_many_points'),
                 (dict(points=['Barn', 'Co-op'], time='tomorrow-ish'), 'bad_input'),
                 (dict(points=['Barn', 'Co-op'], time='2020-01-01 07:00'), 'bad_input'),
                 (dict(points=['Barn', 'Co-op'], mode='bike'), 'not_supported')]
        for kw, code in cases:
            out, http = self.run_tool([(10, 1)], **kw)
            self.assertEqual(('error', code), (out['status'], out['code']), kw)
            http.assert_not_called()
        out, _ = self.run_tool([(10, 1)], points='["Barn", "Co-op"]')
        self.assertEqual('ok', out['status'])

    def test_no_key_and_quota(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import GeoSetting
        GeoSetting.query.first().keys = '{}'
        db.session.commit()
        out, http = self.run_tool([(10, 1)], points=['Barn', 'Co-op'])
        self.assertEqual('no_key', out['code'])
        self.assertIn('map settings', out['message'])
        http.assert_not_called()
        GeoSetting.query.first().keys = json.dumps({'route_openrouteservice': 'SECRET-ORS'})
        db.session.commit()
        with mock.patch.object(R.OpenRouteService, 'daily_limit', 0):
            out, http = self.run_tool([(10, 1)], points=['Barn', 'Co-op'])
        self.assertEqual('quota', out['code'])
        http.assert_not_called()

    def test_find_route_is_a_read_only_domain_op_on_the_same_key_as_find_favorites(self):
        from aot.tools import tool_registry as TR
        from aot.tools.domain.registry_data import OPS
        op = next(o for o in OPS if (o.tool, o.op) == ('find', 'route'))
        self.assertEqual(('read', {'none': 'find_route'}), (op.effect, op.inner))
        self.assertEqual({'at': 'time'}, op.args)
        self.assertIn('find_route', TR.DOMAIN_ONLY_TOOLS)
        self.assertNotIn('find_route', TR.approval_required_tools())


if __name__ == '__main__':
    unittest.main()


class AoTPlaceNames(_RouteBase):
    """26-12-17 Mac voice: '3포장 → 김제시청' failed three times (AoT place names were not read), then the AI opened
    the site on screen to draw the route and its control card popped up. Place names now resolve to the map position."""

    def place(self, result, ignored=(), coords=(35.86, 126.88), cands=None):
        from aot.tools.aot_data_tool_service import AoTDataToolService as S
        core = mock.patch.object(S, '_resolve_core', return_value={'result': result, 'ignored_terms': list(ignored)})
        amb = mock.patch.object(S, '_ambiguous_places', return_value=cands)
        loc = mock.patch('aot.utils.device_tz.resolve_location_coords', return_value=coords)
        for p in (core, amb, loc):
            p.start()
            self.addCleanup(p.stop)
        return S._resolve_core

    def test_site_name_is_a_route_point(self):
        self.place(('site-1', 'site', '3포장', None, None))
        out, http = self.run_tool([(9000, 600)], points=['3포장', 'Co-op'])
        self.assertEqual('ok', out['status'], out)
        self.assertEqual([[126.88, 35.86], [127.2, 35.9]], http.call_args.kwargs['json']['coordinates'])
        self.assertEqual('3포장', out['legs'][0]['from'])
        self.assertNotIn('site-1', json.dumps(out))

    def test_partial_name_match_is_not_used(self):
        self.place(('site-2', 'site', '김제', None, None), ignored=['시청'])
        out, http = self.run_tool([(10, 1)], points=['Barn', '김제시청'])
        self.assertEqual('no_place', out['code'])                # went on to address search (mocked: no match)
        self.lookup.assert_called()
        http.assert_not_called()

    def test_several_places_ask_with_candidates(self):
        self.place((None, 'ambiguous', None, None, None),
                   cands=[{'use_name': '3포장 3-1', 'where': '김제'}, {'use_name': '4포장 3-1', 'where': '김제'}])
        out, http = self.run_tool([(10, 1)], points=['3-1', 'Barn'])
        self.assertEqual(('ambiguous', 'Place 1'), (out['code'], out['message'][:7]))
        self.assertEqual(['3포장 3-1', '4포장 3-1'], [c['name'] for c in out['candidates']])
        http.assert_not_called()

    def test_shared_favorite_with_the_same_name_wins(self):
        core = self.place(('site-1', 'site', 'Barn', None, None), coords=(1.0, 2.0))
        out, http = self.run_tool([(10, 1)], points=['Barn', 'Co-op'])
        self.assertEqual([127.1, 35.8], http.call_args.kwargs['json']['coordinates'][0])
        self.assertFalse(any(c.args == ('Barn',) for c in core.call_args_list))

    def test_screen_route_reads_place_names_too(self):
        from aot.tools.data_tools.route import resolve_points
        self.place(('site-1', 'site', '3포장', None, None))
        pts = resolve_points(['3포장', 'Co-op'])
        self.assertEqual([('3포장', 35.86, 126.88), ('Co-op', 35.9, 127.2)],
                         [(p['name'], p['lat'], p['lng']) for p in pts])


class ScreenRouteTarget(unittest.TestCase):
    """screen.act action=route with a place as target: it is the start, value the end — not a refusal."""

    def conv(self, **args):
        from aot.tools.domain.dispatch import _route_target_to_points
        _route_target_to_points(args)
        return args

    def test_target_and_value_become_start_and_end(self):
        self.assertEqual({'points': ['3포장', '김제시청']}, self.conv(target='3포장', value='김제시청'))

    def test_target_is_put_before_given_points(self):
        self.assertEqual(['3포장', 'A', 'B'], self.conv(target='3포장', points=['A', 'B'])['points'])
        self.assertEqual(['3포장', 'B'], self.conv(target='3포장', points='["3포장", "B"]')['points'])
        out = self.conv(target='3포장', points=['A'], value='x')
        self.assertEqual((['3포장', 'A'], 'x'), (out['points'], out['value']))   # value not taken when points given


class HereAsAPoint(_RouteBase):
    """'여기에서 김제시청까지' — 'here' is the current location the user's screen shared (device GPS first)."""

    @staticmethod
    def row(lat, lng, src='gps', age=5, seen_ago=3, allowed=True):
        import time as _t
        return {'ai_allowed': allowed, 'client_at': _t.time() - seen_ago,
                'client_state': json.dumps({'here': {'lat': lat, 'lng': lng, 'acc': 20, 'age_s': age, 'src': src}})}

    def screens(self, *rows):
        p = mock.patch('aot.utils.web_presence.recent', return_value=list(rows))
        recent = p.start()
        self.addCleanup(p.stop)
        return recent

    def test_here_is_the_shared_location_of_the_callers_screen(self):
        recent = self.screens(self.row(35.5, 127.5, src='center', age=1), self.row(35.6, 127.6, src='gps', age=60))
        out, http = self.run_tool([(500, 60)], points=['여기에서', 'Co-op'], user_id='u-1')
        self.assertEqual('ok', out['status'], out)
        self.assertEqual([127.6, 35.6], http.call_args.kwargs['json']['coordinates'][0])   # device GPS before map centre
        self.assertEqual('Current location', out['legs'][0]['from'])
        recent.assert_called_with('u-1')
        self.assertNotIn('35.6', json.dumps(out))                                         # coordinates not echoed

    def test_no_fresh_location_says_so(self):
        self.screens(self.row(35.6, 127.6, age=900), self.row(35.7, 127.7, allowed=False))
        out, http = self.run_tool([(10, 1)], points=['Barn', 'here'], user_id='u-1')
        self.assertEqual(('no_place', 'Place 2'), (out['code'], out['message'][:7]))
        http.assert_not_called()

    def test_screen_route_uses_that_screens_location_first(self):
        from aot.tools.data_tools.route import resolve_points
        self.screens(self.row(1.0, 2.0))
        pts = resolve_points(['현재 위치', 'Co-op'], None, lambda: [self.row(35.6, 127.6, age=30)])
        self.assertEqual((35.6, 127.6), (pts[0]['lat'], pts[0]['lng']))

    def test_caller_user_is_injected_for_find_route(self):
        src = open(os.path.join(os.path.dirname(__file__), '..', 'tools', 'tool_execution.py'), encoding='utf-8').read()
        self.assertIn('"find_route", "find_routes"', src)
