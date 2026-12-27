# coding=utf-8
"""Correction of the displayed "now" value (kind `n`): the one transform the map and the AI weather answer share.

The two callers keep their own pickers. Each picks its value as before and then asks `correct_item` whether that value
may be shown corrected. None means "show today's value". Display only: nothing here is written anywhere and control
paths never import this module.

Gates:
1. display only — called from `space/weather_state` (map) and `tools/data_tools/measurement` (AI) and nowhere else;
2. no fresh qualifying on-site observation of the variable (`sources`' picker, freshness by `measurement_freshness`);
3. the value comes from the site's shadow input: an `OPEN_METEO_FORECAST` input of the site within `MAX_KM` of the
   designated hourly forecast input, whose model is `best_match` (`shadow_input`);
4. the variable is T, RH or WS;
5. the site's active revision has an adopted entry of kind `n` for the variable, learned on that same input.

Cost per request: nothing unless the driver matches; then one SQLite row read. Only when gate 5 holds are the place
(cached `PLACE_TTL_S`) and the sensors' last reading (one `limit=1` query per channel, cached `FRESH_TTL_S`) looked at.
"""
import json
import logging
import math
import threading
import time
from typing import Mapping, Optional

from .common import KIND_N, Ctx, Pair, usable
from .methods import method_for

logger = logging.getLogger('aot.fc_cal')

DRIVER = 'OPEN_METEO_FORECAST'
HOURLY_DRIVER = 'OPEN_METEO_HOURLY_FORECAST'
#: How far the current-value input may sit from the designated hourly input (km). About one cell of the finer models
#: `best_match` blends; farther than that the two requests can be answered from different terrain.
MAX_KM = 5.0
#: Channel of the current-value input per variable (`inputs/open_meteo_weather.measurements_dict`).
CHANNELS = {'T': 0, 'RH': 1, 'WS': 3}
#: Names used in the `now_calibration` label of map and AI responses.
NAMES = {'T': 'temperature', 'RH': 'humidity', 'WS': 'wind speed'}

PLACE_TTL_S = 300.0
FRESH_TTL_S = 60.0

_lock = threading.Lock()
_models = {}        # (site, rev) -> {var: (coef, input_id)}; a revision never changes
_places = {}        # site -> (monotonic, {'input', 'ctx', 'specs'} | None)
_fresh = {}         # (site, var) -> (monotonic, bool)


def clear_cache():
    with _lock:
        _models.clear()
        _places.clear()
        _fresh.clear()


def _model_of(input_row) -> str:
    try:
        opts = json.loads(input_row.custom_options or '{}') or {}
    except (TypeError, ValueError):
        return ''                                           # unreadable options: not provably best_match
    if not isinstance(opts, dict):
        return ''
    return str(opts.get('model') or 'best_match')


def shadow_input(site_id, hourly_input_id) -> Optional[dict]:
    """The current-value input whose value is scored and may be corrected for this site (gate 3), or None.

    -> {'input': unique_id, 'channels': {var: channel spec}}. Bound weather devices first, then devices inside the site."""
    if not site_id or not hourly_input_id:
        return None
    try:
        from aot.databases.models import DeviceMeasurements, Input
        from aot.space import device_membership as dm
        from aot.space.weather_state import _effective_unit
        from aot.utils.device_tz import resolve_location_coords
        from aot.utils.geo_distance import distance_m
        from .sources import InfluxSources, standardize
        hourly = Input.query.filter_by(unique_id=hourly_input_id).first()
        if hourly is None or hourly.device != HOURLY_DRIVER or _model_of(hourly) != 'best_match':
            return None
        h_lat, h_lon = resolve_location_coords(hourly_input_id)     # a device's place has one resolver
        if h_lat is None or h_lon is None:
            return None
        ids = list(dm.bound_weather_device_ids(site_id) or [])
        ids += [d for d in sorted(dm.device_ids_in_area(site_id) or ()) if d not in ids]
        if not ids:
            return None
        rows = {r.unique_id: r for r in Input.query.filter(Input.unique_id.in_(ids), Input.device == DRIVER).all()}
        for uid in ids:
            row = rows.get(uid)
            if row is None or not row.is_activated:
                continue
            lat, lon = resolve_location_coords(uid)
            if lat is None or lon is None or distance_m(lat, lon, h_lat, h_lon) > MAX_KM * 1000.0:
                continue
            channels = {}
            for m in DeviceMeasurements.query.filter(DeviceMeasurements.device_id == uid).all():
                var = next((v for v, ch in CHANNELS.items() if ch == m.channel), None)
                if var is None:
                    continue
                _meas, unit = _effective_unit(m)
                if standardize(var, 1.0, unit, m.name, DRIVER) is not None:
                    channels[var] = InfluxSources._spec(m, var, DRIVER)
            return {'input': uid, 'channels': channels}
    except Exception:                                       # noqa: BLE001
        logger.debug('[fc_cal] shadow input lookup failed: %s', site_id, exc_info=True)
    return None


def _models_of(site_id, rev):
    key = (site_id, rev)
    with _lock:
        hit = _models.get(key)
    if hit is not None:
        return hit
    from . import store
    out = {}
    for (kind, var, _band), e in store.entries_of_rev(site_id, rev).items():
        inp = (e.get('meta') or {}).get('input')
        if kind == KIND_N and usable(e) and e.get('coef') and inp:
            out[var] = (e['coef'], inp)
    with _lock:
        if len(_models) > 256:
            _models.clear()
        _models[key] = out
    return out


def _place_of(site_id):
    mono = time.monotonic()
    with _lock:
        hit = _places.get(site_id)
    if hit is not None and mono - hit[0] < PLACE_TTL_S:
        return hit[1]
    from aot.space import forecast_series as fs
    from .sources import InfluxSources
    out = None
    hourly, _daily = fs.split_kinds(fs.designated_ids(site_id))
    shadow = shadow_input(site_id, hourly[0] if hourly else None)
    if shadow:
        every: dict = {}
        InfluxSources()._observation_specs(site_id, qualifying=every)
        lat, lon = fs._site_point(site_id)
        out = {'input': shadow['input'], 'ctx': Ctx(fs._site_tz_name(site_id), lat, lon), 'specs': every}
    with _lock:
        _places[site_id] = (mono, out)
    return out


def _sensor_speaks(site_id, var, specs, now) -> bool:
    """Gate 2: whether any qualifying sensor of the variable has a fresh reading. A query that fails counts as fresh."""
    mono = time.monotonic()
    key = (site_id, var)
    with _lock:
        hit = _fresh.get(key)
    if hit is not None and mono - hit[0] < FRESH_TTL_S:
        return hit[1]
    from .sources import InfluxSources
    io = InfluxSources()
    out = any(io.obs_responding(s, now) for s in specs.get(var) or ())
    with _lock:
        _fresh[key] = (mono, out)
    return out


def correct_item(site_id, var, value, source_meta: Mapping, now=None) -> Optional[dict]:
    """The corrected "now" value of one variable, or None when any gate fails (the caller then changes nothing).

    value: the value the caller would show, in standard units (°C, %, m/s).
    source_meta: {'device_id', 'driver', 'at': epoch of the reading, 't_raw': the same input's temperature (RH only)}.
    -> {'value', 'raw', 'revision'}."""
    meta = source_meta or {}
    if not site_id or var not in CHANNELS or meta.get('driver') != DRIVER:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    try:
        from . import store
        row = store.site_row(site_id)
        if row is None or not row.active_rev or row.mode == 'off':
            return None
        rev = int(row.active_rev)
        models = _models_of(site_id, rev)
        coef, inp = models.get(var) or (None, None)
        dev = str(meta.get('device_id') or '').split('::')[0]
        if coef is None or inp != dev:
            return None
        place = _place_of(site_id)
        if place is None or place['input'] != dev:
            return None
        now = time.time() if now is None else float(now)
        if _sensor_speaks(site_id, var, place['specs'], now):
            return None
        ctx = place['ctx']
        t = float(meta.get('at') or now)
        aux = t_cal = None
        if var == 'RH':
            t_raw = meta.get('t_raw')
            if isinstance(t_raw, bool) or not isinstance(t_raw, (int, float)) or not math.isfinite(t_raw):
                return None
            aux = (t_raw, t_raw)
            t_coef, t_inp = models.get('T') or (None, None)
            if t_coef is not None and t_inp == dev:
                t_cal = method_for(KIND_N, 'T').apply(t_coef, Pair(t, 0, t_raw, None, None), ctx)
        out = method_for(KIND_N, var).apply(coef, Pair(t, 0, float(value), None, aux), ctx, t_cal)
        if out is None or not math.isfinite(out):
            return None
        out = round(max(0.0, out) if var in ('RH', 'WS') else out, 2)
        if abs(out - value) < 0.005:
            return None
        return {'value': out, 'raw': value, 'revision': rev}
    except Exception:                                       # noqa: BLE001 — a correction must never break the answer
        logger.warning('[fc_cal] now correction failed: %s %s', site_id, var, exc_info=True)
        return None


def label(applied: Mapping[str, dict]) -> dict:
    """{var: `correct_item` result} -> the `now_calibration` field of a response (shaped like `forecast_calibration`)."""
    order = [v for v in CHANNELS if v in applied]
    return {'applied': True, 'adjusted': [NAMES[v] for v in order], 'revision': applied[order[0]]['revision'],
            'raw': {NAMES[v]: applied[v]['raw'] for v in order}}
