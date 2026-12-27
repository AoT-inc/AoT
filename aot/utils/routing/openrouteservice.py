# coding=utf-8
"""openrouteservice (HeiGIT) Directions v2. User-supplied key. No live traffic, no departure time."""
from .base import CAR, WALK, Leg, RouteError, RouteResult, RoutingProvider

_URL = 'https://api.heigit.org/openrouteservice/v2/directions/%s/geojson'
_PROFILES = {CAR: 'driving-car', WALK: 'foot-walking'}
_NO_ROUTE = {2009, 2010}


class OpenRouteService(RoutingProvider):
    id = 'openrouteservice'
    name = 'openrouteservice'
    signup_url = 'https://account.heigit.org/signup'
    max_points = 50
    max_cache_s = 6 * 3600
    daily_limit = 2000

    def route(self, points, mode, depart_at, api_key):
        resp = self.http('POST', _URL % _PROFILES[mode],
                         headers={'Authorization': api_key},
                         json={'coordinates': [[lng, lat] for lat, lng in points], 'instructions': False})
        data = self.json_of(resp)
        if resp.status_code != 200:
            err = data.get('error')
            code = err.get('code') if isinstance(err, dict) else None
            text = str(err.get('message') if isinstance(err, dict) else err or '').lower()
            if code in _NO_ROUTE:
                raise RouteError('no_route', 'No route was found between these points.')
            if resp.status_code == 429 or 'quota' in text or 'rate limit' in text:
                raise RouteError('quota', 'The routing service quota is used up.')
            if resp.status_code in (401, 403):
                raise RouteError('bad_key', 'The routing service did not accept the API key.')
            if code == 2004:
                raise RouteError('bad_input', 'The route is beyond the limits of the routing service.')
            raise RouteError('upstream', 'The routing service returned an error (%d).' % resp.status_code)
        try:
            feat = data['features'][0]
            props, geom = feat['properties'], feat['geometry']
            summary = props.get('summary') or {}
            # A zero-length route comes back with an empty summary.
            legs = [Leg(float(s.get('distance', 0)), float(s.get('duration', 0))) for s in props.get('segments') or []]
            distance, duration = float(summary.get('distance', 0)), float(summary.get('duration', 0))
            coords = geom['coordinates']
        except (KeyError, IndexError, TypeError, ValueError):
            raise RouteError('upstream', 'The routing service sent an unexpected response.') from None
        return RouteResult(distance, duration, {'type': 'LineString', 'coordinates': [c[:2] for c in coords]},
                           legs, mode, self.id, attribution='© openrouteservice.org by HeiGIT | © OpenStreetMap contributors')
