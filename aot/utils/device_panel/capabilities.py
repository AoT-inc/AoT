# coding=utf-8
"""Capability list of a device: the only things a panel may reference (design §2).

`capabilities_for(device_row)` returns a `Capabilities`. It has two views:

- `public()` -- what the API and the validator see: value ids, kinds, units, labels, action
  definitions, and `hash`.
- `binds` -- runtime only (never sent to a client, never hashed): which Influx series feeds a
  value, which local Output an action drives.

The hash covers ids, kinds, units, sources and action definitions. It does **not** cover labels:
labels are translated and the same device must hash the same in every language.

Two sources, one shape:
- MAVLink vehicle: static, in this file (what is safe to command is a human decision; a firmware
  update must not widen it).
- Remote AoT (sub-AoT): built from the child's `GET /api/device/manifest` (cached), narrowed to
  what this parent can actually read (collector Input channels) and drive (parent-side remote
  Output rows). Anything else in the manifest is skipped in v1.

@phase active
@stability experimental
@dependency CustomController, Input, Output, RemoteAoTClient
"""
import hashlib
import json
import logging
import re
import threading
import time

from flask_babel import lazy_gettext

logger = logging.getLogger(__name__)

CONTRACT = 1

MODULE_MAVLINK = 'device_mavlink_vehicle'
MODULE_REMOTE_AOT = 'device_remote_aot'

#: Value / action ids a spec may use. Fixed charset so an id can never carry markup.
ID_RE = re.compile(r'^[a-z0-9_]{1,40}$')

VALUE_KINDS = ('number', 'text', 'bool', 'enum', 'geo_point')
DANGERS = ('read', 'normal', 'high')
CONFIRMS = ('none', 'two_step')

#: How long a fetched manifest is reused. The parent is polled every 2 s by an open panel; the
#: child must not be.
MANIFEST_TTL_S = 60.0
#: A failed fetch is remembered this long, so a down child costs one slow call, not one per poll.
FAILURE_TTL_S = 15.0
_manifest_cache = {}            # device unique_id -> (monotonic time, manifest dict)
_manifest_lock = threading.Lock()

# GPS fix names (MAVLink GPS_FIX_TYPE). Translated at display time.
GPS_FIX_NAMES = {
    0: lazy_gettext('No GPS'),
    1: lazy_gettext('No fix'),
    2: lazy_gettext('2D fix'),
    3: lazy_gettext('3D fix'),
    4: lazy_gettext('DGPS'),
    5: lazy_gettext('RTK float'),
    6: lazy_gettext('RTK fixed'),
}


class Capabilities:
    """Capability list + runtime binds. Build with `capabilities_for`."""

    def __init__(self, device_module, values, actions, binds=None, source_ok=True):
        self.device_module = device_module
        self.values = values            # list of dicts (see _value)
        self.actions = actions          # list of dicts (see _action)
        self.binds = binds or {}        # {'values': {id: ...}, 'actions': {id: ...}, ...}
        self.source_ok = source_ok      # False: remote manifest could not be read

    def value(self, value_id):
        return next((v for v in self.values if v['id'] == value_id), None)

    def action(self, action_id):
        return next((a for a in self.actions if a['id'] == action_id), None)

    def _hash_view(self):
        return {
            'contract': CONTRACT,
            'device_module': self.device_module,
            'values': sorted(({k: v[k] for k in ('id', 'kind', 'unit', 'source', 'enum') if k in v}
                              for v in self.values), key=lambda x: x['id']),
            'actions': sorted(({k: a[k] for k in ('id', 'args', 'danger', 'confirm',
                                                   'preconditions', 'roles', 'scope')
                                if k in a} for a in self.actions), key=lambda x: x['id']),
        }

    @property
    def hash(self):
        return capability_hash(self._hash_view())

    def action_hash(self, action_id):
        """Hash of one action definition (a changed action is disabled until re-approved)."""
        action = self.action(action_id)
        if action is None:
            return None
        view = {k: action[k] for k in ('id', 'args', 'danger', 'confirm', 'preconditions',
                                       'roles', 'scope') if k in action}
        # The local Output/channel the action drives is part of what was approved.
        bind = (self.binds.get('actions') or {}).get(action_id)
        if bind is not None:
            view['bind'] = list(bind)
        return capability_hash(view)

    def public(self):
        return {
            'contract': CONTRACT,
            'device_module': self.device_module,
            'source_ok': self.source_ok,
            'hash': self.hash,
            'values': [_public_value(v) for v in self.values],
            'actions': [_public_action(a) for a in self.actions],
        }


def capability_hash(obj):
    """sha256 of canonical JSON, as `sha256:<hex>`."""
    blob = json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    return 'sha256:' + hashlib.sha256(blob.encode('utf-8')).hexdigest()


def _text(value):
    return str(value) if value is not None else ''


def _public_value(value):
    out = {k: value[k] for k in ('id', 'kind', 'unit', 'source') if k in value}
    out['label'] = _text(value.get('label'))
    if 'enum' in value:
        out['enum'] = value['enum']
    if value.get('range'):
        out['range'] = value['range']
    return out


def _public_action(action):
    out = {k: action[k] for k in ('id', 'args', 'danger', 'confirm', 'preconditions',
                                  'roles', 'scope') if k in action}
    out['label'] = _text(action.get('label'))
    return out


def _value(value_id, label, kind, source, unit=None, **extra):
    out = {'id': value_id, 'label': label, 'kind': kind, 'source': source}
    if unit:
        out['unit'] = unit
    out.update(extra)
    return out


def _action(action_id, label, args, danger, confirm, preconditions, roles, scope='device'):
    return {'id': action_id, 'label': label, 'args': args, 'danger': danger,
            'confirm': confirm, 'preconditions': preconditions, 'roles': roles, 'scope': scope}


# --------------------------------------------------------------------- #
# MAVLink vehicle (static)
# --------------------------------------------------------------------- #

_MAV = 'MAVLINK_VEHICLE'

#: (value id, channel, kind, unit, label)  -- channels: aot/inputs/mavlink_vehicle.py
_MAV_VALUES = (
    ('lat', 0, 'number', 'degree', lazy_gettext('Latitude')),
    ('lon', 1, 'number', 'degree', lazy_gettext('Longitude')),
    ('rel_alt', 2, 'number', 'm', lazy_gettext('Relative altitude')),
    ('speed', 4, 'number', 'm_s', lazy_gettext('Ground speed')),
    ('heading', 5, 'number', 'bearing', lazy_gettext('Heading')),
    ('battery', 6, 'number', 'percent', lazy_gettext('Battery')),
    ('voltage', 7, 'number', 'V', lazy_gettext('Battery voltage')),
    ('armed', 8, 'bool', None, lazy_gettext('Armed')),
    ('gps_fix', 10, 'enum', None, lazy_gettext('GPS fix')),
    ('satellites', 11, 'number', None, lazy_gettext('Satellites')),
)

MAV_UPLOAD_ACTION = 'upload_mission'


def mavlink_child(device_row):
    from aot.databases.models import Input
    return Input.query.filter_by(parent_device_id=device_row.unique_id, device=_MAV).first()


def _mavlink_capabilities(device_row):
    values = []
    for value_id, channel, kind, unit, label in _MAV_VALUES:
        extra = {}
        if value_id == 'battery':
            extra['range'] = [0, 100]
        if kind == 'enum':
            extra['enum'] = 'gps_fix_type'
        values.append(_value(value_id, label, kind,
                             {'input_child': _MAV, 'channel': channel}, unit, **extra))
    values.append(_value('mode_name', lazy_gettext('Flight mode'), 'text',
                         {'derived': 'mavlink_mode_name'}))
    values.append(_value('position', lazy_gettext('Position'), 'geo_point',
                         {'derived': 'lat_lon_heading'}))
    actions = [_action(
        MAV_UPLOAD_ACTION, lazy_gettext('Send work path as mission'),
        {'path_uuid': {'type': 'ref', 'ref': 'work_path', 'required': True}},
        'high', 'two_step', ['link_fresh', 'disarmed', 'path_ready'],
        ['edit_plots', 'edit_controllers'])]
    child = mavlink_child(device_row)
    binds = {'input_uuid': child.unique_id if child is not None else None,
             'channels': {v[0]: v[1] for v in _MAV_VALUES}}
    return Capabilities(MODULE_MAVLINK, values, actions, binds)


# --------------------------------------------------------------------- #
# Remote AoT (from the child's manifest)
# --------------------------------------------------------------------- #

def safe_id(prefix, raw):
    """`prefix_<hex>`, kept inside ID_RE. A raw id too long for it is hashed, never cut, so two
    ids that differ only after the cut cannot collide."""
    body = re.sub(r'[^a-z0-9]', '', str(raw).lower())
    out = prefix + '_' + body
    if len(out) > 40:
        out = prefix + '_' + hashlib.sha1(str(raw).encode('utf-8')).hexdigest()[:40 - len(prefix) - 1]
    return out


def _options(device_row):
    try:
        data = json.loads(device_row.custom_options) if device_row.custom_options else {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def manifest_for(device_row, force=False):
    """-> (manifest dict or None, ok). Cached; the last good manifest is reused on failure.

    ok is False when the child could not be read and no earlier manifest exists.
    """
    uid = device_row.unique_id
    now = time.monotonic()
    with _manifest_lock:
        hit = _manifest_cache.get(uid)
    if hit and not force:
        age = now - hit[0]
        if hit[1] is not None and age < MANIFEST_TTL_S:
            return hit[1], True
        if hit[1] is None and age < FAILURE_TTL_S:
            return None, False          # a down child must not block every poll
    try:
        from aot.utils.remote_aot_client import RemoteAoTClient
        client = RemoteAoTClient.from_options(_options(device_row), request_timeout=4)
        manifest = client.device_manifest(read_timeout=4)
    except Exception as err:
        logger.warning("device panel: manifest of %s unreadable: %s", uid, err)
        manifest = False
    if manifest:
        with _manifest_lock:
            _manifest_cache[uid] = (now, manifest)
        return manifest, True
    if hit and hit[1] is not None:
        # Keep serving the last good one, but retry soon rather than every request.
        with _manifest_lock:
            _manifest_cache[uid] = (now - MANIFEST_TTL_S + FAILURE_TTL_S, hit[1])
        return hit[1], True
    with _manifest_lock:
        _manifest_cache[uid] = (now, None)
    return None, False


def forget_manifest(device_id):
    with _manifest_lock:
        _manifest_cache.pop(device_id, None)


def _remote_collected(device_row):
    """Collector Input channels: [(channel, measurement_id, dm_name, dm_unit, dm_measure)]."""
    from aot.databases.models import DeviceMeasurements, Input, InputChannel
    from aot.utils.remote_aot_client import parse_channel_value
    from aot.utils.remote_aot_values import MODE_OWNED, values_mode
    if values_mode(_options(device_row)) == MODE_OWNED:
        return _owned_collected(device_row)
    child = Input.query.filter_by(parent_device_id=device_row.unique_id,
                                  device='REMOTE_AOT').first()
    if child is None:
        return None, []
    dms = {m.channel: m for m in DeviceMeasurements.query.filter_by(
        device_id=child.unique_id).all()}
    rows = []
    for ch in InputChannel.query.filter_by(input_id=child.unique_id).order_by(
            InputChannel.channel).all():
        try:
            opts = json.loads(ch.custom_options) if ch.custom_options else {}
        except Exception:
            opts = {}
        parsed = parse_channel_value((opts or {}).get('remote_measurement'))
        dm = dms.get(ch.channel)
        if not parsed or dm is None or not getattr(dm, 'is_enabled', True):
            continue
        rows.append((ch.channel, parsed[1], dm.name or '', dm.unit or '', dm.measurement or ''))
    return child, rows


def _owned_collected(device_row):
    """values_mode=owned: the device's own live values, same row shape as `_remote_collected`.
    The 'child' is the device itself (its unique_id is the series id)."""
    from aot.databases.models import DeviceMeasurements
    from aot.utils.remote_aot_values import parse_key
    value_map = _options(device_row).get('value_map')
    value_map = value_map if isinstance(value_map, dict) else {}
    rows = []
    for dm in DeviceMeasurements.query.filter_by(device_id=device_row.unique_id).order_by(
            DeviceMeasurements.channel).all():
        parsed = parse_key(value_map.get(dm.unique_id))
        if parsed is None or dm.removed_at is not None or not getattr(dm, 'is_enabled', True):
            continue
        rows.append((dm.channel, parsed[1], dm.name or '', dm.unit or '', dm.measurement or ''))
    return device_row, rows


def _remote_links(device_row):
    """{link 'outputId,channelId': (local output uuid, local channel)} of this device's remote
    Output rows."""
    from aot.databases.models import Output, OutputChannel
    from aot.utils.remote_aot_device import REMOTE_OUTPUT_DRIVERS
    links = {}
    for out in Output.query.filter(Output.parent_device_id == device_row.unique_id,
                                   Output.output_type.in_(REMOTE_OUTPUT_DRIVERS)).all():
        for oc in OutputChannel.query.filter_by(output_id=out.unique_id).all():
            try:
                opts = json.loads(oc.custom_options) if oc.custom_options else {}
            except Exception:
                opts = {}
            link = (opts or {}).get('remote_output')
            if link and ',' in link:
                links[link] = (out.unique_id, oc.channel, out.output_type)
    return links


def _remote_capabilities(device_row):
    manifest, ok = manifest_for(device_row)
    child, collected = _remote_collected(device_row)
    by_mid = {m.get('id'): m for m in (manifest or {}).get('measurements') or []
              if isinstance(m, dict)}
    values, vbinds = [], {}
    for channel, mid, name, unit, measure in collected:
        if ok and mid not in by_mid:
            continue            # the child no longer offers it
        meta = by_mid.get(mid) or {}
        label = meta.get('name') or name or str(mid)
        vid = safe_id('m', mid)
        if vid in vbinds:
            continue
        values.append(_value(vid, label, 'number', {'remote_measurement': str(mid)},
                             meta.get('unit') or unit or None))
        vbinds[vid] = (unit, child.unique_id, channel, measure)

    actions, abinds = [], {}
    if ok:
        from aot.utils.remote_aot_device import (
            channels_from_manifest, driver_for_kinds)
        links = _remote_links(device_row)
        for ch in channels_from_manifest(manifest):
            if not ch['operable']:
                continue
            driver = driver_for_kinds(ch['kinds'])
            local = links.get('{o},{c}'.format(o=ch['output_id'], c=ch['channel_id']))
            if driver is None or local is None:
                continue
            name = ch['channel_name'] or ch['output_name'] or str(ch['channel'])
            cid = ch['channel_id']
            if safe_id('on', cid) in abinds or safe_id('duty', cid) in abinds:
                continue
            roles = ['edit_controllers']
            if driver == 'remote_output':
                aid = safe_id('on', cid)
                actions.append(_action(
                    aid, lazy_gettext('Turn on %(name)s', name=name),
                    {'duration_s': {'type': 'number', 'min': 1, 'max': 86400, 'required': False}},
                    'normal', 'none', ['link_fresh'], roles))
                abinds[aid] = ('turn_on', local[0], local[1])
                aid = safe_id('off', cid)
                actions.append(_action(
                    aid, lazy_gettext('Turn off %(name)s', name=name), {},
                    'normal', 'none', ['link_fresh'], roles))
                abinds[aid] = ('turn_off', local[0], local[1])
            else:
                aid = safe_id('duty', cid)
                actions.append(_action(
                    aid, lazy_gettext('Set %(name)s duty', name=name),
                    {'duty': {'type': 'number', 'min': 0, 'max': 100, 'required': True}},
                    'normal', 'none', ['link_fresh'], roles))
                abinds[aid] = ('set_duty', local[0], local[1])
    return Capabilities(MODULE_REMOTE_AOT, values, actions,
                        {'values': vbinds, 'actions': abinds,
                         'input_uuid': child.unique_id if child is not None else None},
                        source_ok=ok)


def capabilities_for(device_row):
    """-> Capabilities, or None when the device module has no panel support."""
    module = getattr(device_row, 'device', None)
    if module == MODULE_MAVLINK:
        return _mavlink_capabilities(device_row)
    if module == MODULE_REMOTE_AOT:
        return _remote_capabilities(device_row)
    return None
