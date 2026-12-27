# coding=utf-8
# @manual Device#panel-actions
"""Run a panel action through a fixed table (design §2.3, §6).

The only way a panel can command a device. Safety rules, each with a test:

1. The table `ACTIONS` is keyed by (device module, action key). The request supplies an action
   *id*; it is only ever used as a dict key and as a comparison against the capability list.
   No method name is built from request data: nothing here uses `getattr`, `eval`, or
   `call_module_function`. The one daemon call with a method name (mission upload) lives in
   `field_path/mission_upload.py` with a constant name.
2. An action must be bound in the panel spec **and** exist in the device's current capabilities,
   and its definition hash must equal the one stored when the panel was saved.
3. Role, then scope, then argument checks, all server-side; the panel cannot lower them.
4. A draft panel only dry-runs.
5. Danger `high` takes two calls (dry run returns a short-lived token, second call sends it);
   the token logic is the service's own.
6. Everything is audited with source `panel:<panel_uid>@v<version>`.

@phase active
@stability experimental
@dependency capabilities, mission_upload, DaemonControl
"""
import logging

from flask_babel import gettext as _

from aot.utils.audit import audit_log
from aot.utils.device_panel import capabilities as caps_mod
from aot.utils.device_panel.state import bound_ids, role_ok

logger = logging.getLogger(__name__)

AUDIT_ACTION = 'device_panel.action'


def _refuse(code, message, status=409, **extra):
    body = {'ok': False, 'code': code, 'message': str(message)}
    body.update(extra)
    return body, status


def source_of(panel_row):
    return 'panel:%s@v%s' % (panel_row.panel_uid, panel_row.version)


# --------------------------------------------------------------------- #
# Argument checks
# --------------------------------------------------------------------- #

def check_args(definition, args):
    """-> (clean args dict, None) or (None, message). Unknown argument names are refused."""
    if not isinstance(args, dict):
        return None, _('Arguments must be an object.')
    clean = {}
    for name in args:
        if name not in definition:
            return None, _('Unknown argument.')
    for name, spec in definition.items():
        if name not in args or args[name] in (None, ''):
            if spec.get('required'):
                return None, _('A required argument is missing.')
            continue
        value = args[name]
        kind = spec.get('type')
        if kind == 'number':
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None, _('An argument must be a number.')
            if value != value or value in (float('inf'), float('-inf')):
                return None, _('An argument must be a number.')
            if ('min' in spec and value < spec['min']) or ('max' in spec and value > spec['max']):
                return None, _('An argument is out of range.')
        elif kind == 'ref':
            if not isinstance(value, str) or len(value) > 64:
                return None, _('An argument must be a reference.')
        else:
            return None, _('Unknown argument type.')
        clean[name] = value
    return clean, None


# --------------------------------------------------------------------- #
# Handlers. Signature: handler(ctx) -> (body, status).
# ctx: dict with device, caps, action, args, dry_run, token, source
# --------------------------------------------------------------------- #

def _upload_mission(ctx):
    from aot.aot_flask.access import scope
    from aot.aot_flask.utils import utils_general
    from aot.databases.models import GeoFieldPath
    from aot.utils.field_path import mission_upload

    item = GeoFieldPath.query.filter_by(unique_id=ctx['args']['path_uuid']).first()
    if item is None:
        return mission_upload.failure('not_found')
    # Same two gates as the work path route: edit_plots (checked with the action roles) and the
    # group scope of the path's plot.
    if not utils_general.user_has_permission('edit_plots', silent=True):
        return _refuse('role', _('You do not have permission to use this.'), 403)
    if not scope.can_operate_uuid(item.plot_uuid):
        return {'ok': False, 'reason_code': 'group_scope',
                'message': scope.deny_message()}, 403
    if not scope.can_operate_device(ctx['device'].unique_id):
        return {'ok': False, 'reason_code': 'group_scope',
                'message': scope.deny_message()}, 403
    # The vehicle is the device's own child Input, never a client-supplied id.
    input_uuid = ctx['caps'].binds.get('input_uuid')
    return mission_upload.upload(item, input_uuid, dry_run=ctx['dry_run'], token=ctx['token'],
                                 source=ctx['source'])


def _remote_output_call(ctx, kind):
    from aot.aot_client import DaemonControl, daemon_call_failed
    from aot.aot_flask.access import scope

    _kind, output_uuid, channel = ctx['caps'].binds['actions'][ctx['action']['id']]
    if not scope.can_operate_device(output_uuid):
        return {'ok': False, 'reason_code': 'group_scope',
                'message': scope.deny_message()}, 403
    args = ctx['args']
    if kind == 'turn_on':
        summary = _('Turn on for %(s)d seconds', s=int(args['duration_s'])) \
            if args.get('duration_s') else _('Turn on until you turn it off')
    elif kind == 'turn_off':
        summary = _('Turn off')
    else:
        summary = _('Set duty to %(d).0f %%', d=float(args['duty']))
    if ctx['dry_run']:
        return {'ok': True, 'dry_run': True,
                'confirm': {'title': str(ctx['action']['label']), 'lines': [str(summary)],
                            'button': str(_('Run'))}}, 200
    control = DaemonControl()
    if kind == 'turn_on' and args.get('duration_s'):
        ret = control.output_on_off(output_uuid, True, output_channel=channel,
                                    output_type='sec', amount=float(args['duration_s']))
    elif kind == 'turn_on':
        # No duration: the remote Output driver adds a lease (D4b), so the child turns it off
        # if this server stops renewing.
        ret = control.output_on_off(output_uuid, True, output_channel=channel)
    elif kind == 'turn_off':
        ret = control.output_on_off(output_uuid, False, output_channel=channel)
    else:
        ret = control.output_on(output_uuid, output_channel=channel, output_type='pwm',
                                amount=float(args['duty']))
    failed, message = (True, 'daemon unreachable') if ret is None else daemon_call_failed(ret)
    if failed:
        logger.error("device panel action %s failed: %s", ctx['source'], message)
        audit_log(AUDIT_ACTION, target_type='Output', target_id=output_uuid,
                  result='failure', detail='%s: %s' % (ctx['source'], kind))
        return _refuse('error', _('The command did not reach the device.'), 502)
    audit_log(AUDIT_ACTION, target_type='Output', target_id=output_uuid,
              result='success', detail='%s: %s' % (ctx['source'], kind))
    return {'ok': True}, 200


def _remote_turn_on(ctx):
    return _remote_output_call(ctx, 'turn_on')


def _remote_turn_off(ctx):
    return _remote_output_call(ctx, 'turn_off')


def _remote_set_duty(ctx):
    return _remote_output_call(ctx, 'set_duty')


#: (device module, action key) -> handler. MAVLink keys are the action id itself; remote AoT
#: keys are the action *kind* its capability bind names (ids there are built from channel ids).
ACTIONS = {
    (caps_mod.MODULE_MAVLINK, caps_mod.MAV_UPLOAD_ACTION): _upload_mission,
    (caps_mod.MODULE_REMOTE_AOT, 'turn_on'): _remote_turn_on,
    (caps_mod.MODULE_REMOTE_AOT, 'turn_off'): _remote_turn_off,
    (caps_mod.MODULE_REMOTE_AOT, 'set_duty'): _remote_set_duty,
}


def _action_key(caps, action_id):
    if caps.device_module == caps_mod.MODULE_REMOTE_AOT:
        bind = (caps.binds.get('actions') or {}).get(action_id)
        return (caps.device_module, bind[0] if bind else None)
    return (caps.device_module, action_id)


def run_action(device, caps, panel_row, action_id, args, dry_run, token, source=None,
               role_check=None):
    """-> (body dict, http status). Role is checked here; scope inside the handler.

    `source` overrides the audit source (the AI path passes `ai:<agent>`); `role_check(action)`
    replaces the web-session role test where there is no web session."""
    spec = panel_row.spec_json or {}
    _values, bound_actions, _refs = bound_ids(spec)
    action = caps.action(action_id) if isinstance(action_id, str) else None
    if action is None or action_id not in bound_actions:
        return _refuse('unknown_action', _('This screen has no such action.'), 404)
    if spec.get('action_hashes', {}).get(action_id) != caps.action_hash(action_id):
        return _refuse('changed', _('The action changed. Check this screen again.'))
    if panel_row.status != 'active' and not dry_run:
        return _refuse('draft', _('This screen is a draft. Approve it to run actions.'))
    if not (role_check or role_ok)(action):
        return _refuse('role', _('You do not have permission to use this.'), 403)
    handler = ACTIONS.get(_action_key(caps, action_id))
    if handler is None:
        return _refuse('unknown_action', _('This screen has no such action.'), 404)
    clean, problem = check_args(action.get('args') or {}, args if args is not None else {})
    if problem:
        return _refuse('bad_args', problem, 400)
    ctx = {'device': device, 'caps': caps, 'action': action, 'args': clean,
           'dry_run': bool(dry_run), 'token': token,
           'source': source or source_of(panel_row)}
    return handler(ctx)
