# coding=utf-8
"""Live position of connected vehicles (MAVLink Input), read-only.

Nothing is sent to a vehicle. Latest values come from InfluxDB, where the
vehicle's Input writes them (`aot/inputs/mavlink_vehicle.py`), through one bulk
query. "Stale" is a link judgement made from the device's own timeout options,
not the generic measurement freshness floor: a position dot that is minutes old
must not look current.
"""
import logging
import math

from flask import jsonify, request
from flask_login import login_required

from aot.aot_flask.access import scope
from aot.aot_flask.routes_geo import blueprint
from aot.aot_flask.routes_geo_plot import _require_edit
from aot.aot_flask.utils import utils_http
from aot.databases.models import Input
from aot.inputs.mavlink_vehicle import MAV_AUTOPILOT_INVALID as _unused  # noqa: F401
from aot.inputs.mavlink_vehicle import measurements_dict
from aot.utils.influx import bulk_key, query_last_values_bulk
from aot.utils.system_pi import parse_custom_option_values
from aot.utils.timekit import iso_utc, utc_now

logger = logging.getLogger(__name__)

MODULE = 'MAVLINK_VEHICLE'
# Channels the position UI needs (see the channel table in the input module).
CH_LAT, CH_LON, CH_REL_ALT, CH_HEADING, CH_BATTERY = 0, 1, 2, 5, 6
CH_ARMED, CH_MODE, CH_TYPE = 8, 9, 12
CHANNELS = (CH_LAT, CH_LON, CH_REL_ALT, CH_HEADING, CH_BATTERY,
            CH_ARMED, CH_MODE, CH_TYPE)
# How far back a last point may be. Beyond this the vehicle shows "no position".
PAST_SEC = 3600
# Floors when options are missing or nonsense (same defaults as the Input).
DEFAULT_STALE_S, DEFAULT_STORE_S, DEFAULT_IDLE_S = 5.0, 1.0, 30.0


def _num(value, default):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out > 0 else default


def stale_limit_s(options, armed):
    """Seconds after which the newest point means the link is gone.

    Armed: the Input writes every `mav_store_s`, so a gap of three intervals
    (and at least the link timeout) is a loss. Disarmed it writes every
    `mav_idle_store_s`, so allow two.
    """
    if armed:
        return max(3 * _num(options.get('mav_store_s'), DEFAULT_STORE_S),
                   _num(options.get('mav_stale_s'), DEFAULT_STALE_S))
    return 2 * _num(options.get('mav_idle_store_s'), DEFAULT_IDLE_S)


def _specs(uid):
    return [(measurements_dict[ch]['unit'], uid, ch, measurements_dict[ch]['measurement'])
            for ch in CHANNELS]


def _mode_name(vehicle_type, mode):
    from aot.inputs.mavlink_vehicle import InputModule
    return InputModule.mode_name(vehicle_type, mode)


def valid_position(lat, lon):
    """Finite, in range and not the (0, 0) a vehicle reports before its GPS fix."""
    try:
        la, lo = float(lat), float(lon)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(la) and math.isfinite(lo)):
        return False
    if abs(la) > 90 or abs(lo) > 180:
        return False
    return not (la == 0 and lo == 0)


def _item(row, bulk, options, now_epoch):
    """One vehicle's entry. Missing values stay null; the page says so.

    Two separate judgements: `linked` (any channel written recently: the Input
    is alive and the vehicle talks) and `stale` (the *position* is old or
    missing). Armed/mode keep being written after a GPS loss, so the newest
    point of any channel says nothing about the position.
    """
    def hit(ch):
        meas = measurements_dict[ch]
        return bulk.get(bulk_key(meas['unit'], row.unique_id, ch, meas['measurement']))

    def val(ch):
        got = hit(ch)
        return None if got is None else got[1]

    armed = None if val(CH_ARMED) is None else bool(val(CH_ARMED))
    limit = stale_limit_s(options, bool(armed))
    all_stamps = [h[0] for h in map(hit, CHANNELS) if h is not None]
    linked = bool(all_stamps) and (now_epoch - max(all_stamps)) <= limit

    lat, lon = val(CH_LAT), val(CH_LON)
    pos_ts = None
    if valid_position(lat, lon):
        pos_ts = min(hit(CH_LAT)[0], hit(CH_LON)[0])
        lat, lon = float(lat), float(lon)
    else:
        lat = lon = None
    stale = pos_ts is None or (now_epoch - pos_ts) > limit
    vtype = val(CH_TYPE)
    mode = val(CH_MODE)
    return {
        'input_uuid': row.unique_id,
        'device_uuid': row.parent_device_id,
        'name': row.name,
        'lat': lat, 'lon': lon,
        'rel_alt_m': val(CH_REL_ALT),
        'heading_deg': val(CH_HEADING),
        'battery_pct': val(CH_BATTERY),
        'armed': armed,
        'mode': None if mode is None else int(mode),
        'mode_name': (None if mode is None or vtype is None
                      else _mode_name(int(vtype), int(mode))),
        'ts': None if pos_ts is None else _iso_epoch(pos_ts),
        'linked': linked,
        'stale': stale,
    }


def _iso_epoch(epoch):
    from datetime import datetime, timezone
    return iso_utc(datetime.fromtimestamp(epoch, tz=timezone.utc))


def vehicles_payload():
    """Active vehicle Inputs this user may see, with their latest state.

    A vehicle the user's group cannot operate is left out, not refused: the
    list simply does not name it.
    """
    # The group tab may sit on the child Input or on its parent device; both
    # must pass (stage 3's route checks both too).
    rows = [r for r in Input.query.filter_by(device=MODULE, is_activated=True).all()
            if scope.can_operate_device(r.unique_id)
            and (not r.parent_device_id or scope.can_operate_device(r.parent_device_id))]
    if not rows:
        return {'ok': True, 'items': []}
    specs = [s for r in rows for s in _specs(r.unique_id)]
    bulk = query_last_values_bulk(specs, past_sec=PAST_SEC) or {}
    now_epoch = utc_now().timestamp()
    options = parse_custom_option_values(rows)
    items = [_item(r, bulk, options.get(r.unique_id) or {}, now_epoch) for r in rows]
    return {'ok': True, 'items': items}


def _respond(payload):
    # No age_s: it would change the body every second and defeat the ETag when
    # the vehicle sits on the ground. The page ages `ts` itself.
    return utils_http.json_conditional(jsonify(payload), request)


@blueprint.route('/api/geo/plot/<string:plot_uuid>/vehicles')
@login_required
def api_plot_vehicles(plot_uuid):
    denied = _require_edit(plot_uuid)
    if denied:
        return denied
    return _respond(vehicles_payload())


@blueprint.route('/api/geo/vehicles')
@login_required
def api_vehicles():
    """Same list for the dashboard map widget (option `show_vehicles`, default off).

    Read rule: login only plus the per-vehicle group scope. That is what the
    neighbouring geo read endpoints (`/api/geo/devices`, `/api/geo/plots`,
    `/api/geo/work-paths`) do: none of them checks a role, so Guest/Kiosk see
    the same here as on those. No new rule is invented.
    Vehicles are not bound to a map, so `map_uuid` is accepted and not used.
    """
    return _respond(vehicles_payload())
