# coding=utf-8
"""Upload a saved work path to a MAVLink vehicle as a mission (stage 3 service).

One service, two callers: the work path route (`routes_geo_vehicle_mission.py`) and the device
panel action table (`utils/device_panel/actions.py`). Both check the caller's role and plot
scope first; this module checks the vehicle's own scope, re-plans the path, and runs the two
calls: `dry_run` returns what would be sent plus a short-lived token, the second call carries the
token and sends. Nothing here arms, starts, or changes the mode of the vehicle. The vehicle I/O
lives in `aot/inputs/mavlink_vehicle.py` (`upload_mission`, called by its fixed name only).

@phase active
@stability experimental
@dependency GeoFieldPath, Input, DaemonControl
"""
import hashlib
import json
import logging

from flask import current_app
from flask_babel import gettext as _
from flask_babel import lazy_gettext
from flask_login import current_user
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from aot.aot_flask.geo import field_path_store
from aot.databases.models import Input
from aot.space import plot_context
from aot.utils.audit import audit_log
from aot.utils.field_path import adapters, mission, planner

logger = logging.getLogger(__name__)

INPUT_DEVICE = 'MAVLINK_VEHICLE'
UPLOAD_METHOD = 'upload_mission'      # fixed: never taken from the request
TOKEN_MAX_AGE_S = 120
UPLOAD_TIMEOUT_S = 75
AUDIT_ACTION = 'vehicle.mission_upload'

# code -> (message, http status)
_FAILURES = {
    'not_found': (lazy_gettext('Saved path not found.'), 404),
    'no_vehicle': (lazy_gettext('Vehicle not found.'), 404),
    'vehicle_inactive': (lazy_gettext('The vehicle input is not active.'), 409),
    'stale': (lazy_gettext('The plot outline changed after this path was saved. '
                           'Open the path, check it and save it again.'), 409),
    'blocked': (lazy_gettext('This path cannot be used. Check its warnings.'), 400),
    'no_altitude': (lazy_gettext('Set a flight height before sending the path.'), 400),
    'too_many': (lazy_gettext('The path has too many points for a vehicle mission.'), 400),
    'bad_token': (lazy_gettext('The confirmation expired. Start again.'), 409),
    'changed': (lazy_gettext('The path changed since it was shown. Start again.'), 409),
    'link_lost': (lazy_gettext('No recent telemetry from the vehicle.'), 409),
    'state_unknown': (lazy_gettext('The vehicle state is not known yet.'), 409),
    'armed': (lazy_gettext('The vehicle is armed. A mission is not replaced while armed.'), 409),
    'busy': (lazy_gettext('Another upload is running.'), 409),
    'timeout': (lazy_gettext('The vehicle did not answer in time. Nothing was confirmed.'), 502),
    'rejected': (lazy_gettext('The vehicle rejected the mission.'), 502),
    'readback_timeout': (lazy_gettext(
        'The mission was sent but could not be read back. Check it in the ground station.'), 502),
    'readback_mismatch': (lazy_gettext(
        'The vehicle holds a different mission than the one sent. Check it in the '
        'ground station.'), 502),
    'bad_items': (lazy_gettext('The path contains values the vehicle input does not accept.'),
                  400),
    'daemon_error': (lazy_gettext('The AoT daemon could not reach the vehicle input.'), 502),
    'error': (lazy_gettext('Upload failed.'), 502),
}


def failure(code, partial=False, **extra):
    """-> (body dict, http status)."""
    message, status = _FAILURES.get(code, _FAILURES['error'])
    text = str(message)
    body = {'ok': False, 'code': code}
    if partial:
        # The transfer started: the vehicle may hold an incomplete mission.
        text += ' ' + str(_('The mission on the vehicle may be incomplete. Send it again or '
                            'check it in the ground station before flying.'))
        body['mission_may_be_incomplete'] = True
    body['message'] = text
    body.update(extra)
    return body, status


def _items_hash(items):
    blob = json.dumps(items, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()[:16]


def _serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt='vehicle-mission-upload')


def _user_id():
    try:
        return getattr(current_user, 'id', None)
    except Exception:
        return None


def _make_token(path_uuid, input_uuid, items):
    return _serializer().dumps({'u': _user_id(), 'p': path_uuid, 'i': input_uuid,
                                'h': _items_hash(items)})


def _token_ok(token, path_uuid, input_uuid, items):
    """-> None when valid, else a failure code."""
    try:
        data = _serializer().loads(token or '', max_age=TOKEN_MAX_AGE_S)
    except (BadSignature, SignatureExpired):
        return 'bad_token'
    if (data.get('u'), data.get('p'), data.get('i')) != (_user_id(), path_uuid, input_uuid):
        return 'bad_token'
    return None if data.get('h') == _items_hash(items) else 'changed'


def _vehicle(input_uuid):
    """-> (Input row, None) or (None, failure code or 'group_scope')."""
    row = Input.query.filter_by(unique_id=input_uuid or '', device=INPUT_DEVICE).first()
    if row is None:
        return None, 'no_vehicle'
    from aot.aot_flask.access import scope
    for uuid in (row.unique_id, row.parent_device_id):
        if uuid and not scope.can_operate_device(uuid):
            return None, 'group_scope'
    if not row.is_activated:
        return None, 'vehicle_inactive'
    return row, None


def _plan_saved(item):
    """Re-plan a saved path over the plot's current outline -> (items, None) or (None, code)."""
    plot = field_path_store.plot_row(item.plot_uuid)
    if plot is None or not plot.has_own_geometry():
        return None, 'not_found'
    geometry = plot_context.geometry_of(plot)
    if item.geometry_hash != planner.geometry_hash(geometry):
        return None, 'stale'
    try:
        params = planner.parse_params(item.params)
        path = planner.plan_coverage(geometry, params, item.exclusions or [])
        return mission.mission_items(path), None
    except planner.ParamError:
        return None, 'blocked'
    except adapters.ExportError as exc:
        return None, exc.code


def _call_vehicle(input_uuid, args):
    from aot.aot_client import DaemonControl
    rc, val = DaemonControl().module_function(
        'Input', input_uuid, UPLOAD_METHOD, args,
        thread=False, return_from_function=True, timeout=UPLOAD_TIMEOUT_S)
    if rc != 0 or not isinstance(val, dict):
        # Exception text stays in the server log; the client gets a code and a message.
        logger.error("vehicle mission upload: daemon call failed for %s: %s", input_uuid,
                     str(val)[:500])
        return {'ok': False, 'code': 'daemon_error'}
    return val


def _confirm_texts(summary, vehicle_name, status):
    from aot.inputs.mavlink_vehicle import InputModule
    mode = None
    if status.get('mode') is not None:
        mode = InputModule.mode_name(status.get('vehicle_type'), status['mode'])
    lines = [
        _('Vehicle: %(name)s', name=vehicle_name),
        _('Commands: %(waypoints)d waypoints and %(speed)d speed setting. No takeoff, landing, '
          'return to launch or start command.',
          waypoints=summary['commands']['waypoint'], speed=summary['commands']['speed']),
        _('%(n)d waypoints, flight height %(alt).0f m, speed %(speed).1f m/s',
          n=summary['waypoints'], alt=summary['altitude_m'], speed=summary['speed_mps'] or 0),
        _('First point: %(lat).6f, %(lon).6f', lat=summary['first']['lat'],
          lon=summary['first']['lon']),
        _('Last point: %(lat).6f, %(lon).6f', lat=summary['last']['lat'],
          lon=summary['last']['lon']),
    ]
    if mode is not None:
        lines.append(_('Vehicle mode: %(mode)s, not armed', mode=mode))
    lines.append(_('This replaces the mission stored on the vehicle. The vehicle is not '
                   'started; start it from your ground station.'))
    return {'title': _('Send path to vehicle'), 'lines': lines, 'button': _('Send')}


def upload(item, input_uuid, dry_run=False, token=None, source=None):
    """Dry-run or send one saved path. Caller has already checked role and plot scope.

    -> (body dict, http status). `item` is a GeoFieldPath row. `source` (for example
    `panel:<uid>@v3`) is written into the audit detail when the call came from a device panel.
    """
    row, code = _vehicle(input_uuid)
    if code == 'group_scope':
        from aot.aot_flask.access import scope
        return {'ok': False, 'reason_code': 'group_scope', 'message': scope.deny_message()}, 403
    if code:
        return failure(code)

    items, code = _plan_saved(item)
    if code:
        return failure(code)
    summary = mission.summary(items)
    path_uuid = item.unique_id
    target = {'type': 'Input', 'id': row.unique_id, 'name': row.name}

    if dry_run:
        state = _call_vehicle(row.unique_id, {'dry_run': True})
        if not state.get('ok'):
            return failure(state.get('code') or 'error', summary=summary)
        status = state.get('status') or {}
        return {
            'ok': True, 'dry_run': True, 'summary': summary,
            'token': _make_token(path_uuid, row.unique_id, items),
            'confirm': _confirm_texts(summary, row.name, status)}, 200

    code = _token_ok(token, path_uuid, row.unique_id, items)
    if code:
        return failure(code)
    result = _call_vehicle(row.unique_id, {'items': items})
    what = 'path "%s" (%s), %d items' % (item.name, path_uuid, len(items))
    if source:
        what += ' via ' + str(source)[:80]
    if not result.get('ok'):
        code = result.get('code') or 'error'
        audit_log(AUDIT_ACTION, target_type=target['type'], target_id=target['id'],
                  target_name=target['name'], result='failure',
                  detail='%s: %s %s' % (what, code, result.get('detail') or ''))
        return failure(code, partial=bool(result.get('partial')))
    audit_log(AUDIT_ACTION, target_type=target['type'], target_id=target['id'],
              target_name=target['name'], result='success', detail=what)
    return {'ok': True, 'summary': summary, 'seconds': result.get('seconds')}, 200
