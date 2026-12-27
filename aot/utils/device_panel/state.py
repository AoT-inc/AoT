# coding=utf-8
"""What a panel shows right now: only the values its spec binds, plus action availability.

`build_state` is called by the state endpoint every ~2 s per open panel. It reads each bound
series once (one bulk Influx query) and never contacts the device. The body must not change
while the device sits still, or the ETag is useless: so it carries timestamps (`ts`) and a
server-judged `fresh` flag, not ages. The page ages `ts` itself.

Freshness:
- MAVLink: the vehicle's own link rule (`routes_geo_vehicle.stale_limit_s`, from the device's
  store-interval options), not the generic measurement floor -- a position dot that is minutes
  old must not look current.
- Remote AoT: `measurement_freshness` (collector period, device max age).

@phase active
@stability experimental
@dependency capabilities, query_last_values_bulk
"""
import json
import logging
from datetime import datetime, timezone

from flask_babel import gettext as _

from aot.utils.device_panel import capabilities as caps_mod
from aot.utils.timekit import iso_utc, utc_now

logger = logging.getLogger(__name__)

PAST_SEC = 3600


def _iso(epoch):
    return iso_utc(datetime.fromtimestamp(epoch, tz=timezone.utc))


def bound_ids(spec):
    """-> (value ids, action ids, ref names) a spec uses."""
    values, actions, refs = set(), set(), set()
    for section in (spec or {}).get('sections') or []:
        for comp in section.get('components') or []:
            for key in ('value', 'of'):
                if isinstance(comp.get(key), str):
                    values.add(comp[key])
            if comp.get('type') == 'action' and isinstance(comp.get('action'), str):
                actions.add(comp['action'])
            if comp.get('type') == 'ref_select' and isinstance(comp.get('ref'), str):
                refs.add(comp['ref'])
    return values, actions, refs


def spec_action_hashes(spec, caps):
    """{action id: definition hash} for the actions a spec binds (stored on save)."""
    _values, actions, _refs = bound_ids(spec)
    return {a: caps.action_hash(a) for a in sorted(actions) if caps.action(a) is not None}


def role_ok(action):
    """Every role the action needs, for the current user (silent: no flash message)."""
    from aot.aot_flask.utils import utils_general
    return all(utils_general.user_has_permission(r, silent=True) for r in action.get('roles') or [])


def _reason(code, text=None):
    return {'available': False, 'reason': code, 'reason_text': text or _reason_text(code)}


def _reason_text(code):
    from aot.utils.field_path import mission_upload
    failure = mission_upload._FAILURES.get(code)          # same wording as the work path page
    if failure is not None:
        return str(failure[0])
    return {
        'role': _('You do not have permission to use this.'),
        'group_scope': _('This device is outside your group.'),
        'source_unreadable': _('The device could not be read. Try again later.'),
        'draft': _('This screen is a draft. Approve it to use the action.'),
    }.get(code, _('Not available now.'))


# --------------------------------------------------------------------- #
# MAVLink
# --------------------------------------------------------------------- #

def _mavlink_state(device, caps, value_ids):
    from aot.databases.models import Input
    from aot.inputs.mavlink_vehicle import measurements_dict
    from aot.aot_flask.routes_geo_vehicle import (
        CH_ARMED, CH_HEADING, CH_LAT, CH_LON, CH_MODE, CH_TYPE, stale_limit_s, valid_position)
    from aot.utils.influx import bulk_key, query_last_values_bulk
    from aot.utils.system_pi import parse_custom_option_values

    uid = caps.binds.get('input_uuid')
    row = Input.query.filter_by(unique_id=uid).first() if uid else None
    if row is None:
        return {}, {'linked': False, 'known': False}
    wanted = {CH_ARMED, CH_MODE, CH_TYPE}
    for vid in value_ids:
        if vid in caps.binds['channels']:
            wanted.add(caps.binds['channels'][vid])
        elif vid == 'position':
            wanted.update((CH_LAT, CH_LON, CH_HEADING))
    specs = [(measurements_dict[ch]['unit'], uid, ch, measurements_dict[ch]['measurement'])
             for ch in sorted(wanted)]
    bulk = query_last_values_bulk(specs, past_sec=PAST_SEC) or {}

    def hit(ch):
        meas = measurements_dict[ch]
        return bulk.get(bulk_key(meas['unit'], uid, ch, meas['measurement']))

    def val(ch):
        got = hit(ch)
        return None if got is None else got[1]

    options = (parse_custom_option_values([row]).get(uid)) or {}
    armed_raw = val(CH_ARMED)
    armed = None if armed_raw is None else bool(armed_raw)
    limit = stale_limit_s(options, bool(armed))
    now = utc_now().timestamp()
    stamps = [h[0] for h in (hit(c) for c in wanted) if h is not None]
    linked = bool(stamps) and (now - max(stamps)) <= limit

    out = {}
    for vid in value_ids:
        value = caps.value(vid)
        if value is None:
            continue
        entry = {'v': None, 'ts': None, 'fresh': False}
        if vid == 'position':
            lat, lon = val(CH_LAT), val(CH_LON)
            if valid_position(lat, lon):
                ts = min(hit(CH_LAT)[0], hit(CH_LON)[0])
                entry = {'v': {'lat': float(lat), 'lon': float(lon), 'heading': val(CH_HEADING)},
                         'ts': _iso(ts), 'fresh': (now - ts) <= limit}
        elif vid == 'mode_name':
            mode, vtype = val(CH_MODE), val(CH_TYPE)
            if mode is not None and vtype is not None:
                from aot.inputs.mavlink_vehicle import InputModule
                entry = {'v': InputModule.mode_name(int(vtype), int(mode)),
                         'ts': _iso(hit(CH_MODE)[0]), 'fresh': (now - hit(CH_MODE)[0]) <= limit}
        else:
            ch = caps.binds['channels'].get(vid)
            got = hit(ch) if ch is not None else None
            if got is not None:
                v = got[1]
                if value['kind'] == 'bool':
                    v = bool(v)
                entry = {'v': v, 'ts': _iso(got[0]), 'fresh': (now - got[0]) <= limit}
                if value['kind'] == 'enum':
                    entry['v'] = int(v)
                    name = caps_mod.GPS_FIX_NAMES.get(int(v))
                    entry['text'] = str(name) if name is not None else str(int(v))
        out[vid] = entry
    return out, {'linked': linked, 'known': True, 'armed': armed}


def _mavlink_actions(device, caps, action_ids, link):
    out = {}
    for aid in action_ids:
        action = caps.action(aid)
        if action is None:
            continue
        if not role_ok(action):
            out[aid] = _reason('role')
        elif not link.get('known'):
            out[aid] = _reason('no_vehicle')
        elif not link.get('linked'):
            out[aid] = _reason('link_lost')
        elif link.get('armed') is None:
            out[aid] = _reason('state_unknown')
        elif link.get('armed'):
            out[aid] = _reason('armed')
        else:
            out[aid] = {'available': True}
    return out


# --------------------------------------------------------------------- #
# Remote AoT
# --------------------------------------------------------------------- #

def _remote_state(device, caps, value_ids):
    from aot.databases.models import Input
    from aot.utils import measurement_freshness as mf
    from aot.utils.influx import bulk_key, query_last_values_bulk

    binds = caps.binds.get('values') or {}
    uid = caps.binds.get('input_uuid')
    chosen = {vid: binds[vid] for vid in value_ids if vid in binds}
    bulk = query_last_values_bulk(list(chosen.values()), past_sec=PAST_SEC) if chosen else {}
    from aot.utils.remote_aot_values import MODE_OWNED, period_of, values_mode
    try:
        opts = json.loads(device.custom_options) if device.custom_options else {}
    except Exception:
        opts = {}
    if values_mode(opts) == MODE_OWNED:
        # The device owns the series: it is its own source, polled every values_period.
        row, period, max_age = device, period_of(opts), None
    else:
        row = Input.query.filter_by(unique_id=uid).first() if uid else None
        period, max_age = (mf.lookup(mf.freshness_by_device([uid]), uid) if uid else mf.UNKNOWN)
    # Display path: three missed samples (see measurement_freshness, "배수").
    limit = mf.effective_max_age(None, period=period, device_max_age=max_age, factor=3.0)
    now = utc_now().timestamp()
    out = {}
    for vid in value_ids:
        if caps.value(vid) is None:
            continue
        entry = {'v': None, 'ts': None, 'fresh': False}
        spec = chosen.get(vid)
        got = bulk.get(bulk_key(*spec)) if spec else None
        if got is not None:
            entry = {'v': got[1], 'ts': _iso(got[0]), 'fresh': (now - got[0]) <= limit}
        out[vid] = entry
    linked = any(e['fresh'] for e in out.values()) if out else True
    return out, {'linked': linked, 'known': row is not None}


def _remote_actions(device, caps, action_ids, link):
    from aot.aot_flask.access import scope
    out = {}
    binds = caps.binds.get('actions') or {}
    for aid in action_ids:
        action = caps.action(aid)
        bind = binds.get(aid)
        if action is None or bind is None:
            continue
        if not role_ok(action):
            out[aid] = _reason('role')
        elif not caps.source_ok:
            out[aid] = _reason('source_unreadable')
        elif not scope.can_operate_device(bind[1]):
            out[aid] = _reason('group_scope')
        else:
            out[aid] = {'available': True}
    return out


# Fixed table: device module -> (value reader, action availability). Never looked up by name.
_READERS = {
    caps_mod.MODULE_MAVLINK: (_mavlink_state, _mavlink_actions),
    caps_mod.MODULE_REMOTE_AOT: (_remote_state, _remote_actions),
}


def work_path_options():
    """Saved work paths the current user may use: [{'uuid', 'name', 'stale'}]."""
    from aot.aot_flask.access import scope
    from aot.aot_flask.geo import field_path_store
    from aot.databases.models import GeoFieldPath, GeoPlot
    rows = GeoFieldPath.query.order_by(GeoFieldPath.name, GeoFieldPath.id).all()
    plots = {p.unique_id: p for p in GeoPlot.query.filter(
        GeoPlot.unique_id.in_({r.plot_uuid for r in rows})).all()} if rows else {}
    out = []
    for item in rows:
        plot = plots.get(item.plot_uuid)
        if plot is None or not scope.can_operate_uuid(item.plot_uuid):
            continue
        current = field_path_store._current_hash(plot)
        out.append({'uuid': item.unique_id, 'name': item.name,
                    'stale': current is None or item.geometry_hash != current})
    return out


def build_state(device, caps, panel_row, editable=False):
    """-> state dict for the panel (see module docstring). `panel_row` is a DevicePanel."""
    spec = panel_row.spec_json or {}
    value_ids, action_ids, ref_names = bound_ids(spec)
    reader = _READERS.get(caps.device_module)
    values, link, actions = {}, {'linked': False, 'known': False}, {}
    if reader is not None:
        read_values, read_actions = reader
        values, link = read_values(device, caps, sorted(value_ids))
        actions = read_actions(device, caps, sorted(action_ids), link)
    draft = panel_row.status != 'active'
    for aid, info in actions.items():
        if info.get('available') and draft:
            info['dry_run_only'] = True
        wrong = spec.get('action_hashes', {}).get(aid) != caps.action_hash(aid)
        if wrong:
            actions[aid] = _reason('changed', _('The action changed. Check this screen again.'))
    for aid in action_ids:
        actions.setdefault(aid, _reason('removed', _('Not available.')))
    state = {
        'ok': True,
        'panel': {'uid': panel_row.panel_uid, 'version': panel_row.version,
                  'status': panel_row.status},
        'capability_changed': panel_row.capability_hash != caps.hash and caps.source_ok,
        'source_ok': caps.source_ok,
        'link': {'linked': bool(link.get('linked'))},
        'values': values,
        'missing': sorted(v for v in value_ids if caps.value(v) is None),
        'actions': actions,
    }
    if 'work_path' in ref_names:
        state['refs'] = {'work_path': work_path_options()}
    return state
