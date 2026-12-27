# coding=utf-8
"""Valid-time series of the delayed / gridded model inputs, and their correction against on-site sensors.

NASA POWER (kind `p`) and the satellite-analysis soil values (kind `s`) do not describe the moment they are fetched, and
their input channels are stamped with the fetch time. They are therefore also stored as `fc_valid` points keyed by the
time the data is valid for (tags `var`, `src`; `device_id` = the input). The input channels are untouched.

- `p`: daily T, RH, WS, SOL. One point per valid date at 00:00 UTC of that date. POWER days are local solar time days.
  Ground truth: the site's weather sensor of the variable (`sources`' picker), averaged over the same solar day.
- `s`: SM, ST of the 0-10 cm layer, one point per valid instant. Ground truth: a soil probe in the same plot as the input
  whose channel name states a depth inside 0-10 cm. The fit is a rescaling to that probe and belongs to it alone.

A source that does not say what time its values are valid for stores nothing and is not corrected.

Corrections are computed on read, for display (graph widget) and AI answers only. Nothing here is written to an input
channel or to device measurements, and control, water balance and irrigation never read it.
"""
import json
import logging
import math
import re
import threading
from datetime import date, datetime, timezone
from typing import Dict, List, Mapping, Optional, Tuple

from .common import DAY_S, KIND_P, KIND_S, Ctx, Pair, usable
from .methods import method_for

logger = logging.getLogger('aot.fc_cal')

MEASUREMENT = 'fc_valid'
BAND = 'day'

NASA_DRIVER = 'NASA_POWER_DAILY'
SAT_DRIVER = 'SATELLITE_ANALYSIS'
#: POWER parameter -> (variable, scale to the unit of the input's channel). ALLSKY is MJ/m2/day -> W/m2.
NASA_PARAMS = {'T2M': ('T', 1.0), 'RH2M': ('RH', 1.0), 'WS2M': ('WS', 1.0), 'ALLSKY_SFC_SW_DWN': ('SOL', 1.0 / 0.0864)}
#: Satellite GIS modules whose provider states the valid time and the depth interval of a soil value:
#: module -> {source field: (variable, top cm, bottom cm)}.
SAT_MODULES = {
    'gis_nasa_gibs': {'soil_moisture_0_to_10cm': ('SM', 0.0, 10.0), 'soil_temperature_0_to_10cm': ('ST', 0.0, 10.0)},
}
LAYER_CM = {'SM': (0.0, 10.0), 'ST': (0.0, 10.0)}

#: input channel -> (variable, unit a reading must have for a correction to apply)
NASA_CHANNELS = {1: ('SOL', 'W_m2'), 2: ('T', 'C'), 3: ('RH', 'percent'), 4: ('WS', 'm_s')}
SAT_CHANNELS = {'gis_nasa_gibs': {0: ('SM', 'm3_m3'), 1: ('ST', 'C')}}
NAMES = {'T': 'temperature', 'RH': 'humidity', 'WS': 'wind speed', 'SOL': 'solar radiation',
         'SM': 'soil moisture', 'ST': 'soil temperature'}

#: Hours of valid sensor data a day needs for its mean to stand for the day. Solar needs nearly the whole day: missing
#: night hours would raise the mean.
MIN_HOURS = {'T': 20, 'RH': 20, 'WS': 20, 'SOL': 22, 'SM': 18, 'ST': 20}
#: Daily series are sparse and POWER arrives 1-2 weeks late, so these kinds read further back than the forecast kinds.
WINDOW_DAYS = 120
#: Valid days with both a source value and a sensor day mean, before anything may be adopted.
MIN_OVERLAP_DAYS = 30

_EPOCH_ORDINAL = date(1970, 1, 1).toordinal()


# ── writing (called by the two inputs) ─────────────────────────────────────

def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def nasa_points(input_id, parameter_block: Mapping) -> list:
    """Every valid day of a POWER response -> points. Missing values (-999) are left out, per variable."""
    from aot.inputs.nasa_power import _valid
    from aot.utils.fc_store import Pt
    out = []
    if not input_id:
        return out
    for param, (var, scale) in NASA_PARAMS.items():
        for key, raw in (parameter_block.get(param) or {}).items():
            value = _valid(raw)
            if value is None:
                continue
            try:
                d = datetime.strptime(str(key), '%Y%m%d').date()
            except ValueError:
                continue
            out.append(Pt(MEASUREMENT, input_id, None, (d.toordinal() - _EPOCH_ORDINAL) * DAY_S, value * scale,
                          {'var': var, 'src': NASA_DRIVER}))
    return out


def satellite_points(input_id, module, data: Mapping, valid_epoch) -> list:
    from aot.utils.fc_store import Pt
    fields = SAT_MODULES.get(module)
    if not input_id or not fields or not _finite(valid_epoch) or valid_epoch <= 0:
        return []
    out = []
    for field, (var, _top, _bottom) in fields.items():
        v = (data or {}).get(field)
        if _finite(v):
            out.append(Pt(MEASUREMENT, input_id, None, float(valid_epoch), float(v), {'var': var, 'src': str(module)}))
    return out


def store(points: list) -> int:
    """Write points; never raises (a failure must not stop the input from writing its channels)."""
    if not points:
        return 0
    try:
        from aot.utils import influx
        return int(influx.write_influxdb_points(points))
    except Exception:                                       # noqa: BLE001
        logger.warning('[fc_cal] valid-time series not stored', exc_info=True)
        return 0


def read(input_id, var, src, t0, t1) -> List[Tuple[float, float]]:
    from aot.utils import influx
    rows = influx.read_layer_points(MEASUREMENT, input_id, {'var': var, 'src': src}, t0, t1)
    return [(ts, float(v)) for ts, v, _tags in rows]


# ── joining by valid day ───────────────────────────────────────────────────

def solar_day(t, lon) -> int:
    """Day number (days since 1970-01-01) of the local mean solar day containing `t`."""
    return int((t + float(lon or 0.0) * 240.0) // DAY_S)


def raw_days(kind, points, ctx) -> Dict[int, float]:
    """Source points -> {day number: mean}. `p` points already carry their date, `s` points fall on the site's date."""
    acc: Dict[int, List[float]] = {}
    for t, v in points:
        d = int(t // DAY_S) if kind == KIND_P else ctx.local(t)[0] - _EPOCH_ORDINAL
        acc.setdefault(d, []).append(v)
    return {d: sum(vs) / len(vs) for d, vs in acc.items()}


def obs_days(kind, var, hourly: Mapping[float, float], ctx, lon, now) -> Dict[int, float]:
    """Hour-end sensor values -> {day number: mean} for finished days with enough valid hours."""
    acc: Dict[int, List[float]] = {}
    for t, v in hourly.items():
        d = solar_day(t - 1800.0, lon) if kind == KIND_P else ctx.local_end(t)[0] - _EPOCH_ORDINAL
        acc.setdefault(d, []).append(v)
    today = solar_day(now, lon) if kind == KIND_P else ctx.local(now)[0] - _EPOCH_ORDINAL
    return {d: sum(vs) / len(vs) for d, vs in acc.items() if d < today and len(vs) >= MIN_HOURS[var]}


def pairs_of(raw: Mapping[int, float], obs: Mapping[int, float]) -> List[Pair]:
    """Same valid day on both sides. `Pair.t` is 00:00 UTC of the day, like the daily forecast kind."""
    return [Pair(d * DAY_S, 0, raw[d], obs[d], None) for d in sorted(set(raw) & set(obs))]


# ── which input and which sensor ───────────────────────────────────────────

_DEPTH_RE = re.compile(r'(?<![\d.])(\d+(?:\.\d+)?)\s*(?:(?:-|~|–|〜)\s*(\d+(?:\.\d+)?)\s*)?(?:cm|㎝)', re.IGNORECASE)


def depth_cm(name) -> Optional[Tuple[float, float]]:
    """Depth (top, bottom in cm) stated in a channel name: '10cm' -> (10, 10), '5-10 cm' -> (5, 10). None if not stated
    or stated more than once."""
    found = _DEPTH_RE.findall(str(name or ''))
    if len(found) != 1:
        return None
    a, b = found[0]
    a = float(a)
    b = float(b) if b else a
    return (min(a, b), max(a, b))


def probe_var(measurement, unit, name) -> Optional[str]:
    """Soil channel -> 'SM' | 'ST' | None, with its depth inside the layer. No depth -> None."""
    depth = depth_cm(name)
    if depth is None:
        return None
    m = (measurement or '').lower()
    u = (unit or '').strip().lower()
    n = (name or '').lower()
    var = None
    if u in ('%', 'percent', 'pct', 'm3_m3') and (m == 'volumetric_water_content' or any(
            k in n for k in ('수분', 'moisture', 'water content', 'vwc'))):
        var = 'SM'
    elif m == 'temperature' and u in ('c', 'f', 'k'):
        var = 'ST'
    if var is None:
        return None
    top, bottom = LAYER_CM[var]
    return var if top <= depth[0] and depth[1] <= bottom else None


def _site_inputs(site_id, driver) -> list:
    """Activated inputs of `driver` that belong to the site: bound weather devices first, then devices inside the site."""
    from aot.databases.models import Input
    from aot.space import device_membership as dm
    ids = list(dm.bound_weather_device_ids(site_id) or [])
    ids += [d for d in sorted(dm.device_ids_in_area(site_id) or ()) if d not in ids]
    if not ids:
        return []
    rows = {r.unique_id: r for r in Input.query.filter(Input.unique_id.in_(ids), Input.device == driver).all()}
    return [rows[u] for u in ids if u in rows and rows[u].is_activated]


def _module_of(row) -> Optional[str]:
    try:
        opts = json.loads(row.custom_options or '{}') or {}
    except (TypeError, ValueError):
        return None
    return opts.get('gis_module') if isinstance(opts, dict) else None


def _probes_beside(input_id, site_id) -> Dict[str, dict]:
    """Qualifying soil probes in the plot that contains the input -> {var: channel spec}."""
    from aot.databases.models import DeviceMeasurements
    from aot.space import device_membership as dm
    from aot.space import plot_context
    from aot.space.weather_state import _effective_unit
    from aot.utils.inputs import (forecast_time_input_drivers, input_driver_of, model_input_drivers,
                                  service_input_drivers)
    from .sources import NOT_INSTALLED_DRIVERS, InfluxSources
    skip = (set(forecast_time_input_drivers()) | set(model_input_drivers()) | set(service_input_drivers())
            | NOT_INSTALLED_DRIVERS)
    for plot in plot_context.active_plots():
        inside = plot_context.sensors_for_plot(plot).get('in_plot') or []
        if input_id not in inside:
            continue
        out: Dict[str, dict] = {}
        for dev in inside:
            driver = input_driver_of(dev)
            if dev == input_id or driver is None or driver in skip or InfluxSources._is_indoor(dev):
                continue
            rows = DeviceMeasurements.query.filter(DeviceMeasurements.device_id == dev).order_by(
                DeviceMeasurements.id).all()
            for r in rows:
                if dm.channel_medium(r) != 'soil':
                    continue
                meas, unit = _effective_unit(r)
                var = probe_var(meas, unit, r.name)
                if var and var not in out:
                    out[var] = InfluxSources._spec(r, var, driver)
        if out:
            return out
    return {}


def site_sources(site_id) -> Dict[str, dict]:
    """The inputs of the site that get a valid-time correction: {kind: {'input', 'src', 'lon', 'probes'}}.

    One input per kind (the first that qualifies). For `s`, an input with a probe beside it wins; `probes` may be empty,
    which the run reports as `no_obs`."""
    out: Dict[str, dict] = {}
    try:
        for row in _site_inputs(site_id, NASA_DRIVER)[:1]:
            from aot.utils.device_tz import resolve_location_coords
            _lat, lon = resolve_location_coords(row.unique_id)
            if lon is None:
                from aot.space import forecast_series as fs
                _lat, lon = fs._site_point(site_id)
            out[KIND_P] = {'input': row.unique_id, 'src': NASA_DRIVER, 'lon': lon}
    except Exception:                                       # noqa: BLE001
        logger.warning('[fc_cal] NASA POWER source lookup failed: %s', site_id, exc_info=True)
    try:
        for row in _site_inputs(site_id, SAT_DRIVER):
            module = _module_of(row)
            if module not in SAT_MODULES:
                continue
            probes = _probes_beside(row.unique_id, site_id)
            if probes or KIND_S not in out:
                out[KIND_S] = {'input': row.unique_id, 'src': module, 'probes': probes}
            if probes:
                break
    except Exception:                                       # noqa: BLE001
        logger.warning('[fc_cal] satellite source lookup failed: %s', site_id, exc_info=True)
    return out


def has_source(site_id) -> bool:
    """Cheap: whether the site has any input this module could score."""
    try:
        return bool(_site_inputs(site_id, NASA_DRIVER)
                    or any(_module_of(r) in SAT_MODULES for r in _site_inputs(site_id, SAT_DRIVER)))
    except Exception:                                       # noqa: BLE001
        logger.debug('[fc_cal] valid-time source check failed: %s', site_id, exc_info=True)
        return False


def obs_spec(src: Mapping, kind, var, site_obs: Mapping) -> Optional[dict]:
    return (src.get('probes') or {}).get(var) if kind == KIND_S else site_obs.get(var)


def probe_id(spec) -> str:
    return '%s CH%s' % (spec['device_id'], spec['channel'])


# ── correction on read ─────────────────────────────────────────────────────

_lock = threading.Lock()
_models: Dict[Tuple[str, int], Dict[Tuple[str, str], dict]] = {}     # (site, rev) -> {(input, var): entry}; a rev never changes


def clear_cache():
    with _lock:
        _models.clear()


def _models_of(site_id, rev):
    key = (site_id, rev)
    with _lock:
        hit = _models.get(key)
    if hit is not None:
        return hit
    from . import store as cal_store
    out = {}
    for (kind, var, _band), e in cal_store.entries_of_rev(site_id, rev).items():
        meta = e.get('meta') or {}
        if kind in (KIND_P, KIND_S) and usable(e) and e.get('coef') and meta.get('input'):
            out[(meta['input'], var)] = {'kind': kind, 'coef': e['coef'], 'probe': meta.get('obs'), 'rev': rev}
    with _lock:
        if len(_models) > 256:
            _models.clear()
        _models[key] = out
    return out


def adopted_for(device_id, var) -> Optional[dict]:
    """The adopted correction of one variable of one input -> {'kind', 'coef', 'probe', 'rev'}, or None."""
    from aot.databases.models import FcCalibrationSite
    for row in FcCalibrationSite.query.filter(FcCalibrationSite.active_rev > 0).all():
        if row.mode == 'off':
            continue
        hit = _models_of(row.site_id, int(row.active_rev)).get((device_id, var))
        if hit:
            return hit
    return None


def apply_value(entry, var, value) -> Optional[float]:
    out = method_for(entry['kind'], var).apply(entry['coef'], Pair(0.0, 0, float(value), None, None), Ctx())
    return out if out is not None and math.isfinite(out) else None


def channel_var(input_row, channel) -> Optional[Tuple[str, str]]:
    """(variable, unit) of an input channel that can carry a valid-time correction, else None."""
    driver = getattr(input_row, 'device', None)
    if driver == NASA_DRIVER:
        return NASA_CHANNELS.get(channel)
    if driver == SAT_DRIVER:
        return (SAT_CHANNELS.get(_module_of(input_row)) or {}).get(channel)
    return None


def correct_reading(input_row, channel, unit, value) -> Optional[dict]:
    """The corrected value of one reading of an input channel, or None (the caller then changes nothing).

    -> {'value', 'raw', 'var', 'revision', 'probe'}; `probe` is set only for soil values scaled to a probe."""
    spec = channel_var(input_row, channel)
    if spec is None or spec[1] != unit or not _finite(value):
        return None
    try:
        var = spec[0]
        entry = adopted_for(input_row.unique_id, var)
        if entry is None:
            return None
        out = apply_value(entry, var, value)
        if out is None:
            return None
        out = round(out, 3 if var == 'SM' else 2)
        if out == round(value, 3 if var == 'SM' else 2):
            return None
        return {'value': out, 'raw': value, 'var': var, 'revision': entry['rev'],
                'probe': entry['probe'] if entry['kind'] == KIND_S else None}
    except Exception:                                       # noqa: BLE001 — a correction must never break the read
        logger.warning('[fc_cal] valid-time correction failed: %s', getattr(input_row, 'unique_id', None),
                       exc_info=True)
        return None


def display_points(input_row, channel, t0, t1, adjusted) -> List[Tuple[float, float]]:
    """The valid-time series of a channel for a graph -> [(epoch, value)], raw or corrected.

    Empty unless a correction of that variable is adopted. POWER days are placed at local solar noon."""
    spec = channel_var(input_row, channel)
    if spec is None:
        return []
    var = spec[0]
    entry = adopted_for(input_row.unique_id, var)
    if entry is None:
        return []
    shift = 0.0
    if entry['kind'] == KIND_P:
        src = NASA_DRIVER
        from aot.utils.device_tz import resolve_location_coords
        _lat, lon = resolve_location_coords(input_row.unique_id)
        shift = DAY_S / 2 - float(lon or 0.0) * 240.0
    else:
        src = _module_of(input_row)
    out = []
    for t, v in read(input_row.unique_id, var, src, t0 - shift, t1 - shift):
        if adjusted:
            v = apply_value(entry, var, v)
            if v is None:
                continue
        out.append((t + shift, v))
    return out
