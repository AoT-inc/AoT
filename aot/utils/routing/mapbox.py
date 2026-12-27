# coding=utf-8
"""Mapbox Directions v5. User-supplied token. Car uses the driving-traffic profile; a future
`depart_at` gives a typical-traffic estimate. Walking takes neither traffic nor a departure time."""
from .base import CAR, WALK, Leg, RouteError, RouteResult, RoutingProvider

_URL = 'https://api.mapbox.com/directions/v5/mapbox/%s/%s'
_PROFILES = {CAR: 'driving-traffic', WALK: 'walking'}


class Mapbox(RoutingProvider):
    id = 'mapbox'
    name = 'Mapbox'
    signup_url = 'https://account.mapbox.com/auth/signup/'
    max_points = 25
    supports_traffic = True
    supports_depart_at = True
    max_cache_s = 300
    daily_limit = 3000

    def route(self, points, mode, depart_at, api_key):
        path = ';'.join('%.6f,%.6f' % (lng, lat) for lat, lng in points)
        params = {'access_token': api_key, 'geometries': 'geojson', 'overview': 'full', 'steps': 'false'}
        applied = depart_at if mode == CAR else None
        if applied:
            params['depart_at'] = applied.strftime('%Y-%m-%dT%H:%M:%SZ')
        resp = self.http('GET', _URL % (_PROFILES[mode], path), params=params)
        data = self.json_of(resp)
        code = data.get('code')
        if code in ('NoRoute', 'NoSegment'):
            raise RouteError('no_route', 'No route was found between these points.')
        if resp.status_code in (401, 403):
            raise RouteError('bad_key', 'The routing service did not accept the API key.')
        if resp.status_code == 429:
            raise RouteError('quota', 'The routing service quota is used up.')
        if resp.status_code == 422 or code == 'InvalidInput':
            raise RouteError('bad_input', 'The routing service rejected these points or this departure time.')
        if resp.status_code != 200 or code != 'Ok':
            raise RouteError('upstream', 'The routing service returned an error (%d).' % resp.status_code)
        try:
            r = data['routes'][0]
            legs = [Leg(float(x['distance']), float(x['duration'])) for x in r.get('legs') or []]
            geom = {'type': 'LineString', 'coordinates': r['geometry']['coordinates']}
            distance, duration = float(r['distance']), float(r['duration'])
        except (KeyError, IndexError, TypeError, ValueError):
            raise RouteError('upstream', 'The routing service sent an unexpected response.') from None
        return RouteResult(distance, duration, geom, legs, mode, self.id, traffic=mode == CAR,
                           depart_at_used=applied, attribution='© Mapbox © OpenStreetMap')
