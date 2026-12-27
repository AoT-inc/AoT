# coding=utf-8
"""Controller for route finding: which service, whose key, how many calls a day.

The HTTP work is in `aot/utils/routing/` (no Flask, no DB). Services offered are the built-in ones
plus any registered GIS input whose `InputModule` declares `route_provider_class` (a
`routing.RoutingProvider` subclass) — so a regional service added as a map layer shows up in the
map settings next to the built-in ones.

Keys of built-in services live in `GeoSetting.keys` under `ROUTE_KEY_PREFIX`; `GeoSetting.state_dict()`
leaves them out, so they never travel with the map config. Only "is a key set" is told to the browser.
"""
import fcntl
import json
import logging
import os
import re
from datetime import timedelta

from aot.utils import routing
from aot.utils.routing import RouteError
from aot.utils.timekit import parse_utc, utc_now

logger = logging.getLogger(__name__)

PAST_TOLERANCE = timedelta(minutes=10)


def _check_key(key):
    # API keys travel in an HTTP header or a query string: printable ASCII without spaces. Anything
    # else is text that landed in the field by mistake, and `requests` cannot even send it.
    if not all(32 < ord(c) < 127 for c in key):
        raise RouteError('bad_key', 'This does not look like an API key. Paste the key exactly as the routing service shows it.')


def _json_dict(raw):
    try:
        val = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return val if isinstance(val, dict) else {}


def _setting():
    from aot.databases.models import GeoSetting
    return GeoSetting.query.first()


def _layer_providers():
    """{layer unique_id: (provider instance, api key)} from GIS inputs that can route."""
    from aot.databases.models import GeoLayer
    from aot.utils.inputs import parse_input_information
    from aot.utils.modules import load_module_from_file

    setting = _setting()
    global_keys = _json_dict(setting.keys) if setting else {}
    dict_inputs, classes, out = None, {}, {}
    for layer in GeoLayer.query.order_by(GeoLayer.id).all():
        if dict_inputs is None:
            dict_inputs = parse_input_information()
        info = dict_inputs.get(layer.type, {})
        if layer.type not in classes:
            cls = None
            if info.get('file_path'):
                try:
                    mod, _status = load_module_from_file(info['file_path'], 'inputs')
                    cls = getattr(getattr(mod, 'InputModule', None), 'route_provider_class', None)
                except Exception:
                    logger.warning('[geo_routes] could not inspect GIS input %s', layer.type)
            classes[layer.type] = cls
        cls = classes[layer.type]
        if cls is None:
            continue
        provider = cls()
        provider.id, provider.name = layer.unique_id, layer.name
        field = info.get('key_field')
        key = ''
        if field:
            key = _json_dict(layer.options).get(field) or global_keys.get(info.get('global_key_field', field)) or ''
        out[layer.unique_id] = (provider, key)
    return out


def _builtin_key(provider_id, setting):
    from aot.databases.models.geo import ROUTE_KEY_PREFIX
    keys = _json_dict(setting.keys) if setting else {}
    return keys.get(ROUTE_KEY_PREFIX + provider_id) or ''


def chosen_id():
    setting = _setting()
    picked = _json_dict(setting.providers).get('route_provider') if setting else None
    return picked or routing.DEFAULT_PROVIDER_ID


def resolve(provider_id=None):
    """(provider, api_key) of the given or the chosen service."""
    provider_id = provider_id or chosen_id()
    if provider_id in routing.BUILTIN:
        return routing.BUILTIN[provider_id], _builtin_key(provider_id, _setting())
    found = _layer_providers().get(provider_id)
    if not found:
        raise RouteError('no_key', 'The selected routing service is no longer available. Choose one in the map settings.')
    return found


def describe(provider_id, provider, key, builtin):
    return {'id': provider_id, 'name': provider.name, 'builtin': builtin, 'key_set': bool(key),
            'signup_url': provider.signup_url, 'modes': list(provider.modes), 'max_points': provider.max_points,
            'traffic': provider.supports_traffic, 'depart_at': provider.supports_depart_at}


def settings_view():
    """For the map settings modal. Never contains a key."""
    setting = _setting()
    items = [describe(i, p, _builtin_key(i, setting), True) for i, p in routing.BUILTIN.items()]
    items += [describe(i, p, k, False) for i, (p, k) in _layer_providers().items()]
    return {'route_provider': chosen_id(), 'route_providers': items}


def status():
    """What the route panel needs to know about the chosen service."""
    try:
        provider, key = resolve()
    except RouteError:
        return {'ok': True, 'provider': None}
    pid = chosen_id()
    return {'ok': True, 'provider': describe(pid, provider, key, pid in routing.BUILTIN)}


def apply_settings(data, providers_state, keys_state):
    """Fold the modal's routing fields into the two JSON blobs of GeoSetting (mutates both)."""
    from aot.databases.models.geo import ROUTE_KEY_PREFIX
    picked = data.get('route_provider')
    if picked is not None:
        providers_state['route_provider'] = str(picked)
    target = providers_state.get('route_provider') or routing.DEFAULT_PROVIDER_ID
    if target not in routing.BUILTIN:
        return
    name = ROUTE_KEY_PREFIX + target
    if str(data.get('route_api_key_clear', '')).lower() == 'true':
        keys_state.pop(name, None)
    elif str(data.get('route_api_key') or '').strip():          # empty field = keep the stored key
        key = str(data.get('route_api_key')).strip()
        _check_key(key)
        keys_state[name] = key


def _usage_path():
    from aot.config import DATABASE_PATH
    return os.path.join(DATABASE_PATH, 'route_usage.json')


def count_call(provider):
    """One external call against today's (UTC) allowance. Shared by all workers through a file lock."""
    today = utc_now().date().isoformat()
    try:
        fh = open(_usage_path(), 'a+')
    except OSError:
        logger.warning('[geo_routes] usage file is not writable; daily limit is not enforced')
        return
    with fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        usage = _json_dict(fh.read())
        if usage.get('day') != today:
            usage = {'day': today, 'calls': {}}
        calls = usage.setdefault('calls', {})
        used = int(calls.get(provider.id, 0))
        if used >= provider.daily_limit:
            raise RouteError('quota', "Today's limit for the routing service has been reached.")
        calls[provider.id] = used + 1
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps(usage))


def plan(data):
    """Request body -> result dict for the API. Raises RouteError."""
    data = data if isinstance(data, dict) else {}
    depart_at = None
    raw = data.get('depart_at')
    if raw:
        try:
            depart_at = parse_utc(str(raw))
        except (TypeError, ValueError):
            depart_at = None
        if depart_at is None:
            raise RouteError('bad_input', 'depart_at is not a valid time.')
        if depart_at < utc_now() - PAST_TOLERANCE:
            raise RouteError('bad_input', 'The departure time is in the past.')
    provider, key = resolve()
    if not key:
        raise RouteError('no_key', 'No API key is set for the routing service. Add one in the map settings.')
    _check_key(key)
    result = routing.route(provider, data.get('points'), mode=data.get('mode') or routing.CAR,
                           depart_at=depart_at, api_key=key, before_fetch=lambda: count_call(provider))
    return result.to_dict()


# ── Places by name, for the AI (MCP find.route) ─────────────────────────────────────────────────
# A person picks points on the map; an AI says names. A name is read, in this order, as
# "lat,lng" → a shared favorite → the map's address search (`geo_lookup.find_location`, the one
# geocoding gate). Private favorites are never read here: the AI has no user (same as find.favorites).

class PlaceError(RouteError):
    """A place name that could not be read as one point. `candidates` = what it might mean."""

    def __init__(self, code, message, candidates=None):
        super().__init__(code, message)
        self.candidates = candidates or []


MAX_PLACES = 10
_CANDIDATES = 5
_NUM = re.compile(r'^-?\d+(?:\.\d+)?$')
_LATLNG = re.compile(r'^\s*(-?\d+(?:\.\d+)?)\s*[,\s]\s*(-?\d+(?:\.\d+)?)\s*$')
_MODE_WORDS = {'car': routing.CAR, 'drive': routing.CAR, 'driving': routing.CAR,
               'walk': routing.WALK, 'walking': routing.WALK, 'foot': routing.WALK}


def _pair_numbers(items):
    """['35.1', '127.2', 'barn'] → ['35.1,127.2', 'barn'] — a host may split "lat,lng" at the comma."""
    out, i = [], 0
    while i < len(items):
        a = items[i]
        if (isinstance(a, str) and _NUM.match(a.strip()) and i + 1 < len(items)
                and isinstance(items[i + 1], str) and _NUM.match(items[i + 1].strip())):
            out.append('%s,%s' % (a.strip(), items[i + 1].strip()))
            i += 2
            continue
        out.append(a)
        i += 1
    return out


def _point(name, lat, lng, source):
    return {'name': name, 'lat': lat, 'lng': lng, 'source': source}


def resolve_place(value):
    """One place → {name, lat, lng, source}. Raises PlaceError (ambiguous | no_place | bad_input)."""
    if isinstance(value, dict):
        try:
            lat, lng = float(value['lat']), float(value['lng'])
        except (KeyError, TypeError, ValueError):
            raise PlaceError('bad_input', 'A place given as an object needs numeric lat and lng.') from None
        return _point(str(value.get('name') or '%.5f, %.5f' % (lat, lng)), lat, lng, 'coordinates')
    text = str(value or '').strip()
    if not text:
        raise PlaceError('bad_input', 'A place is empty.')
    m = _LATLNG.match(text)
    if m:
        lat, lng = float(m.group(1)), float(m.group(2))
        return _point(text, lat, lng, 'coordinates')

    from aot.aot_flask.geo import geo_favorites
    shared = geo_favorites.search(text, limit=geo_favorites.MAX_FAVORITES, user=None)
    exact = [f for f in shared if (f['name'] or '').strip().casefold() == text.casefold()]
    hits = exact or shared
    if len(hits) == 1:
        f = hits[0]
        return _point(f['name'], f['lat'], f['lng'], 'favorite')
    if len(hits) > 1:
        raise PlaceError('ambiguous', "Several saved places match '%s'." % text,
                         [{'name': f['name'], 'address': f['address']} for f in hits[:_CANDIDATES]])

    from aot.aot_flask.geo import geo_lookup
    found = geo_lookup.find_location(text, limit=_CANDIDATES)
    status = found.get('status')
    if status == 'ok':
        res = found.get('results') or []
        if len(res) == 1:
            return _point(res[0]['name'], res[0]['lat'], res[0]['lng'], 'search')
        raise PlaceError('ambiguous', "Several places match '%s'." % text,
                         [{'name': r['name'], 'address': r.get('address', '')} for r in res[:_CANDIDATES]])
    if status == 'no_match':
        raise PlaceError('no_place', "No saved place or search result for '%s'." % text)
    # The search gate's own message can carry exception text; pass on only its code.
    raise PlaceError('no_place', "'%s' is not a saved place, and address search is unavailable (%s). "
                     "Use a saved place name or lat,lng." % (text, found.get('code') or 'failed'))


def _places(raw):
    if isinstance(raw, str):
        text = raw.strip()
        try:
            raw = json.loads(text) if text[:1] == '[' else None
        except ValueError:
            raw = None
        if raw is None:
            raise RouteError('bad_input', 'points must be a list of places in visiting order.')
    if not isinstance(raw, (list, tuple)):
        raise RouteError('bad_input', 'points must be a list of places in visiting order.')
    items = _pair_numbers(list(raw))
    if len(items) < 2:
        raise RouteError('bad_input', 'At least two places are needed: where from and where to.')
    if len(items) > MAX_PLACES:
        raise RouteError('too_many_points', 'At most %d places in one route.' % MAX_PLACES)
    return items


def _departure(at):
    """`at` as the user said it → aware UTC, or None for now. No offset = farm wall clock."""
    from aot.utils.timekit import FARM, wall_to_utc
    if at in (None, '') or str(at).strip().lower() == 'now':
        return None
    try:
        return wall_to_utc(at, FARM)
    except (TypeError, ValueError):
        raise RouteError('bad_input', "The departure time is not a date/time (use YYYY-MM-DD HH:MM).") from None


def plan_between(points, mode=None, at=None):
    """Places by name in visiting order → compact route for the AI (no line geometry). Raises RouteError."""
    from aot.utils.timekit import FARM, iso_at, iso_utc
    items = _places(points)
    word = str(mode or routing.CAR).strip().lower()
    mode = _MODE_WORDS.get(word, word)
    depart = _departure(at)
    places = []
    for i, item in enumerate(items):
        try:
            places.append(resolve_place(item))
        except PlaceError as e:
            e.message = 'Place %d: %s' % (i + 1, e.message)
            raise
    route = plan({'points': [{'lat': p['lat'], 'lng': p['lng']} for p in places], 'mode': mode,
                  'depart_at': iso_utc(depart) if depart else None})
    start = depart or utc_now()
    legs = [{'from': places[i]['name'], 'to': places[i + 1]['name'],
             'distance_m': leg['distance_m'], 'duration_s': leg['duration_s']}
            for i, leg in enumerate(route['legs'][:len(places) - 1])]
    out = {'status': 'ok', 'mode': route['mode'],
           'distance_m': route['distance_m'], 'duration_s': route['duration_s'],
           'depart_at': iso_at(start, FARM),
           'arrive_at': iso_at(start + timedelta(seconds=route['duration_s']), FARM),
           'legs': legs, 'traffic': route['traffic'],
           'provider': route['provider'], 'attribution': route['attribution']}
    if depart is not None and not route['depart_at_used']:
        out['departure_time_used'] = False      # the service ignored it: times are for "any time"
    searched = [p['name'] for p in places if p['source'] == 'search']
    if searched:
        out['found_by_search'] = searched       # not a saved place — the user may want to confirm
    return out
