# coding=utf-8
"""Routing engine contract. No Flask, no DB: settings, keys and users belong to the controller
(`aot_flask/geo/geo_routes.py`); adapters only do HTTP and response mapping.
"""
import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional, Tuple

import requests

CAR, WALK = 'car', 'walk'
MODES = (CAR, WALK)
TIMEOUT_S = 10


class RouteError(Exception):
    """`code` is what callers branch on. `message` is safe to show: it never contains a URL or a key."""

    CODES = ('no_key', 'bad_key', 'no_route', 'bad_input', 'too_many_points', 'quota', 'upstream',
             'timeout', 'not_supported')

    def __init__(self, code, message=''):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


@dataclass
class Leg:
    distance_m: float
    duration_s: float


@dataclass
class RouteResult:
    distance_m: float
    duration_s: float
    geometry: dict                      # GeoJSON LineString, [lng, lat]
    legs: List[Leg]
    mode: str
    provider: str
    traffic: bool = False               # True only if the provider took traffic into account
    depart_at_used: Optional[datetime] = None   # None: departure time was not applied
    attribution: str = ''
    fetched_at: Optional[datetime] = None

    def to_dict(self):
        from aot.utils.timekit import iso_utc
        return {
            'distance_m': round(self.distance_m), 'duration_s': round(self.duration_s),
            'geometry': self.geometry,
            'legs': [{'distance_m': round(x.distance_m), 'duration_s': round(x.duration_s)} for x in self.legs],
            'mode': self.mode, 'provider': self.provider, 'traffic': self.traffic,
            'depart_at_used': iso_utc(self.depart_at_used) if self.depart_at_used else None,
            'attribution': self.attribution,
            'fetched_at': iso_utc(self.fetched_at) if self.fetched_at else None,
        }


class RoutingProvider:
    id = ''
    name = ''
    signup_url = ''
    modes: Tuple[str, ...] = MODES
    max_points = 25
    supports_traffic = False
    supports_depart_at = False
    max_cache_s = 600
    daily_limit = 2000

    def route(self, points, mode, depart_at, api_key):
        """points: [(lat, lng), ...] in visiting order. depart_at: aware UTC datetime or None.
        Returns a RouteResult or raises RouteError."""
        raise NotImplementedError

    @staticmethod
    def http(method, url, **kwargs):
        # Exceptions from requests carry the URL, and some providers take the key in the query
        # string — never let their text out.
        try:
            return requests.request(method, url, timeout=TIMEOUT_S, **kwargs)
        except requests.Timeout:
            raise RouteError('timeout', 'The routing service did not answer in time.') from None
        except requests.RequestException:
            raise RouteError('upstream', 'Could not reach the routing service.') from None

    @staticmethod
    def json_of(resp):
        try:
            data = resp.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}


def validate_points(raw):
    out = []
    if not isinstance(raw, (list, tuple)) or len(raw) < 2:
        raise RouteError('bad_input', 'An origin and a destination are required.')
    for p in raw:
        try:
            lat, lng = (p['lat'], p['lng']) if isinstance(p, dict) else (p[0], p[1])
            lat, lng = float(lat), float(lng)
        except (TypeError, ValueError, KeyError, IndexError):
            raise RouteError('bad_input', 'Each point needs numeric lat and lng.') from None
        if not (math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180):
            raise RouteError('bad_input', 'lat/lng out of range.')
        out.append((round(lat, 6), round(lng, 6)))
    return out
