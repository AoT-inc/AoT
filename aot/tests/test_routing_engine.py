# coding=utf-8
"""Routing engine: adapter request/response mapping, error mapping, cache. No network."""
import unittest
from datetime import datetime, timezone
from unittest import mock
from zoneinfo import ZoneInfo

import requests

from aot.utils import routing as R

A, B, C = (35.80, 127.10), (35.85, 127.15), (35.90, 127.20)
LINE = [[127.10, 35.80], [127.20, 35.90]]


def resp(status, body):
    r = mock.Mock(status_code=status)
    r.json.return_value = body
    return r


def ors_ok():
    return resp(200, {'features': [{'geometry': {'type': 'LineString', 'coordinates': LINE},
                                    'properties': {'summary': {'distance': 15000.4, 'duration': 1200.6},
                                                   'segments': [{'distance': 7000, 'duration': 500},
                                                                {'distance': 8000.4, 'duration': 700.6}]}}]})


def mapbox_ok():
    return resp(200, {'code': 'Ok', 'routes': [{'distance': 15000, 'duration': 1500,
                                                'geometry': {'coordinates': LINE},
                                                'legs': [{'distance': 15000, 'duration': 1500}]}]})


class Base(unittest.TestCase):
    def setUp(self):
        R.clear_cache()
        p = mock.patch('requests.request')
        self.http = p.start()
        self.addCleanup(p.stop)

    def code(self, *args, **kw):
        with self.assertRaises(R.RouteError) as e:
            R.route(*args, **kw)
        return e.exception


class OpenRouteServiceTest(Base):
    p = R.BUILTIN['openrouteservice']

    def test_waypoints_keep_their_order_and_legs(self):
        self.http.return_value = ors_ok()
        out = R.route(self.p, [A, B, C], api_key='k').to_dict()
        kw = self.http.call_args.kwargs
        self.assertEqual([[127.10, 35.80], [127.15, 35.85], [127.20, 35.90]], kw['json']['coordinates'])
        self.assertEqual('k', kw['headers']['Authorization'])
        self.assertTrue(self.http.call_args.args[1].startswith('https://api.heigit.org/'))
        self.assertEqual([7000, 8000], [x['distance_m'] for x in out['legs']])
        self.assertEqual((15000, 1201, False, None),
                         (out['distance_m'], out['duration_s'], out['traffic'], out['depart_at_used']))

    def test_walk_uses_foot_profile(self):
        self.http.return_value = ors_ok()
        R.route(self.p, [A, C], mode='walk', api_key='k')
        self.assertIn('/foot-walking/', self.http.call_args.args[1])

    def test_departure_time_is_reported_as_not_applied(self):
        self.http.return_value = ors_ok()
        out = R.route(self.p, [A, C], depart_at=datetime(2026, 12, 20, 8, tzinfo=timezone.utc), api_key='k')
        self.assertIsNone(out.depart_at_used)

    def test_error_mapping(self):
        cases = [(404, {'error': {'code': 2009}}, 'no_route'), (404, {'error': {'code': 2010}}, 'no_route'),
                 (403, {'error': 'Access to this API has been disallowed'}, 'bad_key'),
                 (403, {'error': 'Quota exceeded'}, 'quota'), (429, {}, 'quota'),
                 (400, {'error': {'code': 2004}}, 'bad_input'), (503, {}, 'upstream'), (200, {}, 'upstream')]
        for status, body, want in cases:
            self.http.return_value = resp(status, body)
            self.assertEqual(want, self.code(self.p, [A, C], api_key='k').code, (status, body))


class MapboxTest(Base):
    p = R.BUILTIN['mapbox']

    def test_car_uses_traffic_profile_and_sends_departure_in_utc(self):
        self.http.return_value = mapbox_ok()
        when = datetime(2026, 12, 20, 8, 30, tzinfo=ZoneInfo('Asia/Seoul'))
        out = R.route(self.p, [A, C], depart_at=when, api_key='t').to_dict()
        self.assertIn('/driving-traffic/127.100000,35.800000;127.200000,35.900000', self.http.call_args.args[1])
        self.assertEqual('2026-12-19T23:30:00Z', self.http.call_args.kwargs['params']['depart_at'])
        self.assertTrue(out['traffic'])
        self.assertTrue(out['depart_at_used'].startswith('2026-12-19T23:30'))

    def test_dst_gap_neighbours_map_to_the_right_utc_hour(self):
        tz = ZoneInfo('America/New_York')
        for wall, want in [(datetime(2027, 3, 14, 1, 30, tzinfo=tz), '2027-03-14T06:30:00Z'),
                           (datetime(2027, 3, 14, 3, 30, tzinfo=tz), '2027-03-14T07:30:00Z')]:
            self.http.return_value = mapbox_ok()
            R.route(self.p, [A, C], depart_at=wall, api_key='t')
            self.assertEqual(want, self.http.call_args.kwargs['params']['depart_at'])

    def test_walk_has_no_traffic_and_no_departure_time(self):
        self.http.return_value = mapbox_ok()
        out = R.route(self.p, [A, C], mode='walk', depart_at=datetime(2026, 12, 20, tzinfo=timezone.utc), api_key='t')
        self.assertNotIn('depart_at', self.http.call_args.kwargs['params'])
        self.assertFalse(out.traffic)
        self.assertIsNone(out.depart_at_used)

    def test_error_mapping(self):
        cases = [(200, {'code': 'NoRoute'}, 'no_route'), (200, {'code': 'NoSegment'}, 'no_route'),
                 (401, {}, 'bad_key'), (429, {}, 'quota'), (422, {'code': 'InvalidInput'}, 'bad_input'),
                 (500, {}, 'upstream'), (200, {'code': 'Ok', 'routes': []}, 'upstream')]
        for status, body, want in cases:
            self.http.return_value = resp(status, body)
            self.assertEqual(want, self.code(self.p, [A, C], api_key='t').code, (status, body))

    def test_network_errors_do_not_leak_the_token(self):
        for exc, want in [(requests.ConnectionError('https://x?access_token=SECRET'), 'upstream'),
                          (requests.Timeout('https://x?access_token=SECRET'), 'timeout')]:
            self.http.side_effect = exc
            e = self.code(self.p, [A, C], api_key='SECRET')
            self.assertEqual(want, e.code)
            self.assertNotIn('SECRET', e.message)
            self.assertIsNone(e.__cause__)


class EngineTest(Base):
    p = R.BUILTIN['mapbox']

    def test_bad_points(self):
        for pts in (None, [], [A], [A, (91, 0)], [A, ('x', 1)], [A, (float('nan'), 1)]):
            self.assertEqual('bad_input', self.code(self.p, pts).code, pts)
        self.http.assert_not_called()

    def test_too_many_points_is_refused_not_truncated(self):
        self.assertEqual('too_many_points', self.code(self.p, [A] * 26).code)
        self.http.assert_not_called()

    def test_unknown_mode_and_naive_time(self):
        self.assertEqual('not_supported', self.code(self.p, [A, C], mode='fly').code)
        self.assertEqual('bad_input', self.code(self.p, [A, C], depart_at=datetime(2026, 12, 20)).code)

    def test_same_request_is_cached_and_only_real_calls_are_counted(self):
        self.http.return_value = mapbox_ok()
        calls = []
        for _ in range(3):
            R.route(self.p, [A, C], api_key='t', before_fetch=lambda: calls.append(1))
        self.assertEqual((1, 1), (self.http.call_count, len(calls)))
        R.route(self.p, [A, B, C], api_key='t')
        self.assertEqual(2, self.http.call_count)

    def test_failures_are_not_cached(self):
        self.http.return_value = resp(500, {})
        self.code(self.p, [A, C], api_key='t')
        self.http.return_value = mapbox_ok()
        self.assertEqual(15000, R.route(self.p, [A, C], api_key='t').distance_m)


if __name__ == '__main__':
    unittest.main()
