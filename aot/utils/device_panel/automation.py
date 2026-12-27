# coding=utf-8
# @manual Device#expose
"""Run a device action for automation (schedules, PID, Functions, widgets) -- P5 of the Device
design.

The ``device_action`` Output driver is the only caller. Rules, each with a test:

1. The driver stores an action *id*; here it is only a dict key and a comparison against the
   device's **current** capabilities, re-checked on every call. A removed or changed action
   refuses (fail closed, including when the child's manifest cannot be read).
2. Only the kinds in ``KIND_TABLE`` run, through fixed ``DaemonControl`` methods. No method name
   is built from input (no getattr / eval).
3. The action must bind a local remote-output row that is not itself a ``device_action`` row, so
   an exposed action can never call itself.
4. Role and group scope are decided when the action is exposed (route) and again by whoever
   starts the automation; automation has no user at run time. Every run is audited with the
   actor ``automation:<caller>``.

Runs inside the daemon (it needs the daemon's app context for the capability lookup); the
driver reaches it through ``DaemonControl.device_action_run``.

@phase active
@stability experimental
@dependency capabilities, DaemonControl
"""
import logging

logger = logging.getLogger(__name__)

AUDIT_ACTION = 'device_action.run'

#: capability bind kind -> Output driver kind of the exposed Output. `turn_off` is not exposed on
#: its own: an on_off Output exposes the `turn_on` action and finds its `turn_off` partner.
KIND_TABLE = {'turn_on': 'on_off', 'set_duty': 'pwm'}
STATES = ('on', 'off')
MAX_ACTOR_LEN = 80


def exposable_actions(caps):
    """-> [{'action_id', 'label', 'kind', 'output_uuid', 'channel'}] the device can expose."""
    out = []
    binds = (caps.binds.get('actions') or {}) if caps is not None else {}
    for action in caps.actions if caps is not None else []:
        bind = binds.get(action['id'])
        if not bind or bind[0] not in KIND_TABLE:
            continue
        out.append({'action_id': action['id'], 'label': str(action['label']),
                    'kind': KIND_TABLE[bind[0]], 'output_uuid': bind[1], 'channel': bind[2]})
    return out


def _partner_off(caps, bind):
    """The `turn_off` action bound to the same local Output channel as an on action."""
    for aid, other in (caps.binds.get('actions') or {}).items():
        if other[0] == 'turn_off' and other[1:] == bind[1:]:
            return aid, other
    return None, None


def _fail(code, message):
    return {'ok': False, 'code': code, 'message': message}


def resolve(device_id, action_id, kind):
    """Re-check against current capabilities. -> (caps, bind, error dict or None)."""
    from aot.databases.models import CustomController
    from aot.utils.device_panel import capabilities as caps_mod

    if not isinstance(action_id, str) or not caps_mod.ID_RE.match(action_id):
        return None, None, _fail('bad_action', 'invalid action id')
    if kind not in KIND_TABLE.values():
        return None, None, _fail('bad_kind', 'unsupported kind')
    device = CustomController.query.filter_by(unique_id=device_id).first()
    if device is None:
        return None, None, _fail('no_device', 'device not found')
    caps = caps_mod.capabilities_for(device)
    if caps is None or not caps.source_ok:
        return None, None, _fail('no_capabilities', 'device capabilities unavailable')
    action = caps.action(action_id)
    bind = (caps.binds.get('actions') or {}).get(action_id)
    if action is None or bind is None or KIND_TABLE.get(bind[0]) != kind:
        return None, None, _fail('action_gone', 'the action no longer exists')
    from aot.databases.models import Output
    target = Output.query.filter_by(unique_id=bind[1]).first()
    if target is None or target.output_type == 'device_action':
        # An exposed action must never drive another device_action row (loop through the daemon).
        return None, None, _fail('bad_bind', 'the bound output is not usable')
    return caps, bind, None


def execute(device_id, action_id, kind, state, amount=None, actor='automation'):
    """-> {'ok': bool, ...}. `state` is 'on' / 'off'; `amount` is seconds (on_off) or duty %."""
    from aot.aot_client import DaemonControl, daemon_call_failed
    from aot.utils.audit import audit_log

    actor = str(actor or 'automation')[:MAX_ACTOR_LEN]
    if state not in STATES:
        return _fail('bad_state', 'state must be on or off')
    caps, bind, error = resolve(device_id, action_id, kind)
    if error:
        _audit(audit_log, device_id, action_id, actor, 'refused:%s' % error['code'], 'failure')
        return error

    control = DaemonControl()
    try:
        if kind == 'on_off' and state == 'on':
            seconds = float(amount) if amount else 0.0
            if seconds > 0:
                ret = control.output_on_off(bind[1], True, output_channel=bind[2],
                                            output_type='sec', amount=seconds)
            else:
                ret = control.output_on_off(bind[1], True, output_channel=bind[2])
        elif kind == 'on_off':
            off_id, off_bind = _partner_off(caps, bind)
            if off_bind is None:
                _audit(audit_log, device_id, action_id, actor, 'refused:no_off', 'failure')
                return _fail('action_gone', 'the off action no longer exists')
            ret = control.output_on_off(off_bind[1], False, output_channel=off_bind[2])
        else:
            duty = float(amount) if state == 'on' and amount is not None else 0.0
            if not 0.0 <= duty <= 100.0 or duty != duty:
                return _fail('bad_args', 'duty out of range')
            ret = control.output_on(bind[1], output_channel=bind[2], output_type='pwm',
                                    amount=duty)
    except (TypeError, ValueError):
        return _fail('bad_args', 'invalid amount')
    failed, message = (True, 'daemon unreachable') if ret is None else daemon_call_failed(ret)
    _audit(audit_log, device_id, action_id, actor,
           '%s %s' % (kind, state), 'failure' if failed else 'success')
    if failed:
        logger.error("device_action %s/%s failed: %s", device_id, action_id, message)
        return _fail('error', 'the command did not reach the device')
    return {'ok': True}


def _audit(audit_log, device_id, action_id, actor, what, result):
    try:
        audit_log(AUDIT_ACTION, target_type='CustomController', target_id=device_id,
                  result=result, detail='%s: %s %s' % (actor, action_id, what))
    except Exception:                                       # noqa: BLE001
        logger.debug("device_action audit failed", exc_info=True)
