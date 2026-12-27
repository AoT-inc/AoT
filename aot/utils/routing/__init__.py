# coding=utf-8
"""Route and travel time from external map services.

    result = route(provider, points, mode='car', depart_at=None, api_key=key)

Knows nothing about settings, users or the database — see `aot_flask/geo/geo_routes.py` for those.
Adding a built-in service = one module with a `RoutingProvider` subclass + one entry in `BUILTIN`.
"""
import threading
import time
from collections import OrderedDict
from datetime import timezone

from aot.utils.timekit import utc_now

from .base import CAR, MODES, WALK, Leg, RouteError, RouteResult, RoutingProvider, validate_points
from .mapbox import Mapbox
from .openrouteservice import OpenRouteService

BUILTIN = {p.id: p for p in (OpenRouteService(), Mapbox())}
DEFAULT_PROVIDER_ID = OpenRouteService.id

_CACHE_MAX = 128
_cache = OrderedDict()
_lock = threading.Lock()


def clear_cache():
    with _lock:
        _cache.clear()


def route(provider, points, mode=CAR, depart_at=None, api_key='', before_fetch=None):
    """Validate, serve from the short in-process cache or ask `provider`.

    `depart_at` must be timezone-aware (or None). `before_fetch()` runs only when an external call
    is really going to be made (quota accounting) and may raise RouteError.
    """
    pts = validate_points(points)
    if mode not in MODES or mode not in provider.modes:
        raise RouteError('not_supported', 'This travel mode is not supported by the routing service.')
    if len(pts) > provider.max_points:
        raise RouteError('too_many_points', 'This routing service takes at most %d points.' % provider.max_points)
    if depart_at is not None:
        if depart_at.tzinfo is None:
            raise RouteError('bad_input', 'depart_at must include a time zone.')
        depart_at = depart_at.astimezone(timezone.utc).replace(second=0, microsecond=0)
        if not provider.supports_depart_at:
            depart_at = None

    key = (provider.id, mode, tuple(pts), depart_at, api_key)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    if before_fetch:
        before_fetch()
    result = provider.route(pts, mode, depart_at, api_key)
    result.fetched_at = utc_now()
    with _lock:
        _cache[key] = (now + provider.max_cache_s, result)
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)
    return result
