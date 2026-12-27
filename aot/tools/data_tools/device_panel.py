# coding=utf-8
# @manual Device#panel-ai
"""AI tools for the device panel (장치 화면): draft, activate (behind approval), operate.

- `save_device_panel_draft` — mutating (approval, like every configure.edit branch). Same
  validator as the web save; always a DRAFT; never replaces a draft a person made.
- `activate_device_panel`   — mutating: runs only after a human approves it, for one named
  panel. The AI never activates directly.
- `operate_device_action`   — physical. Two calls: without `confirm_token` it is a read-only
  preview (no approval, nothing sent) that returns the preview and a signed token; with the
  token it is the approved execution, whose approval text carries that preview. It goes through
  the panel's fixed dispatch table (`actions.run_action`), never `call_module_function`.

The person who approved is the bound principal (`write_scope`); a run with no such person, or
whose role lacks edit_controllers, is refused. Audit source is `ai:<agent>`, kept apart from
`approved_by` (the human).

@phase active
@stability experimental
@dependency device_panel
"""
import hashlib
import json
import logging

from aot.aot_flask.access import write_scope

logger = logging.getLogger(__name__)

#: Roles the physical gate already proved. An action needing more (mission upload: edit_plots
#: plus a path scope) is not offered to AI.
_AI_ROLES = frozenset({'edit_controllers'})
TOKEN_MAX_AGE_S = 600


def _ai_role_ok(action):
    return set(action.get('roles') or []) <= _AI_ROLES


def _device(device_id):
    from aot.databases.models import CustomController

    device = CustomController.query.filter_by(unique_id=device_id).first() if device_id else None
    if device is None:
        return None, {"status": "error", "code": "not_found",
                      "message": "device not found (target a device with a screen)"}
    # Group scope first, before anything else about the device is said.
    write_scope.enforce(('CustomController', device.unique_id))
    return device, None


def _device_and_caps(device_id):
    from aot.utils.device_panel import capabilities as caps_mod

    device, error = _device(device_id)
    if error:
        return None, None, error
    caps = caps_mod.capabilities_for(device)
    if caps is None:
        return None, None, {"status": "error", "code": "no_panel",
                            "message": "this device has no screen"}
    return device, caps, None


def human_approver():
    """-> (name, None) of the bound person who may control devices, else (None, error dict).

    Fail closed: no bound person, or a role without edit_controllers, is refused. The scope
    code reads the same principal when there is no web login (MCP, approved runs)."""
    principal = write_scope.current()
    user = principal.user() if principal is not None and not principal.anonymous else None
    if user is None:
        return None, {"status": "error", "code": "no_approver", "dispatched": False,
                      "message": "no approving person is bound to this call"}
    try:
        from aot.databases.models import Role
        role = Role.query.filter(Role.id == user.role_id).first()
    except Exception:
        logger.exception("device panel: approver role lookup failed")
        role = None
    if role is None or not role.edit_controllers:
        return None, {"status": "error", "code": "role", "dispatched": False,
                      "message": "the approving person may not control devices"}
    return str(user.name or '')[:64], None


def _serializer():
    from flask import current_app
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(current_app.secret_key, salt='device-panel-ai-action')


def _args_hash(args):
    return hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:16]


def make_token(device_id, panel_row, action_id, args, label, lines, svc_token):
    return _serializer().dumps({'d': device_id, 'p': panel_row.panel_uid, 'v': panel_row.version,
                                'a': action_id, 'h': _args_hash(args), 'l': label,
                                'x': list(lines)[:6], 's': svc_token})


def read_token(token, max_age=TOKEN_MAX_AGE_S):
    from itsdangerous import BadSignature
    try:
        return _serializer().loads(token or '', max_age=max_age)
    except (BadSignature, Exception):
        return None


def action_readback(args):
    """Approval text for `operate_device_action` built from the signed preview in the token."""
    data = read_token((args or {}).get('confirm_token'), max_age=None)
    if not data:
        return None
    return '장치 화면 동작 실행: %s — %s' % (data.get('l') or data.get('a'),
                                            '; '.join(data.get('x') or []))


def panel_readback(args):
    """Approval text for `activate_device_panel`: the panel's name and version."""
    try:
        from aot.utils.device_panel import store
        row = store.newest_draft(args.get('device_id'), args.get('panel_uid'))
    except Exception:
        row = None
    if row is None:
        return None
    return "장치 화면 켜기: '%s' v%d" % ((row.spec_json or {}).get('title') or row.panel_uid,
                                        row.version)


class DevicePanelToolsMixin:

    @classmethod
    def save_device_panel_draft(cls, device_id=None, params=None, panel_uid=None, **extra):
        """[쓰기] Save a device panel spec (params) as a DRAFT. Human approval required."""
        try:
            from aot.utils.device_panel import store
            device, caps, error = _device_and_caps(device_id)   # write_scope.enforce inside
            if error:
                return error
            if not isinstance(params, dict):
                return {"status": "error", "code": "invalid_spec",
                        "message": "params must be the screen spec object"}
            row, problem = store.save_draft(device, caps, params, panel_uid=panel_uid,
                                            who='ai:%s' % (extra.get('agent_id') or 'ai'))
            if problem:
                return dict(problem, status="error")
            return {"status": "success", "panel_uid": row.panel_uid, "version": row.version,
                    "panel_status": "draft",
                    "next": "configure.activate with this panel_uid asks a person to make it live."}
        except Exception as e:
            if isinstance(e, write_scope.WriteScopeDenied):
                raise
            logger.exception("Error in save_device_panel_draft")
            return {"status": "error", "message": str(e)}

    @classmethod
    def activate_device_panel(cls, device_id=None, panel_uid=None, **extra):
        """[쓰기] Make the newest draft of ONE panel live. Human approval required."""
        try:
            from aot.utils.device_panel import store
            device, caps, error = _device_and_caps(device_id)   # write_scope.enforce inside
            if error:
                return error
            if not panel_uid:
                return {"status": "error", "code": "panel_required",
                        "message": "panel_uid is required (from the draft save)"}
            human, problem = human_approver()
            if problem:
                return problem
            row, problem = store.activate_draft(device, caps, str(panel_uid), who=human)
            if problem:
                return dict(problem, status="error")
            return {"status": "success", "panel_uid": row.panel_uid, "version": row.version,
                    "panel_status": "active"}
        except Exception as e:
            if isinstance(e, write_scope.WriteScopeDenied):
                raise
            logger.exception("Error in activate_device_panel")
            return {"status": "error", "message": str(e)}

    @classmethod
    def operate_device_action(cls, device_id=None, action=None, params=None,
                              confirm_token=None, **extra):
        """[물리 제어] Preview (no token) or run (with token) one action of an active screen."""
        try:
            from aot.databases.models import DevicePanel
            from aot.utils.device_panel import actions as panel_actions
            from aot.utils.device_panel.state import bound_ids

            device, caps, error = _device_and_caps(device_id)   # write_scope.enforce inside
            if error:
                return dict(error, dispatched=False)
            if not isinstance(action, str) or not action:
                return {"status": "error", "code": "bad_args", "dispatched": False,
                        "message": "action is required (an id from the device capabilities)"}
            rows = DevicePanel.query.filter_by(device_id=device.unique_id,
                                               status='active').all()
            row = next((r for r in rows if action in bound_ids(r.spec_json or {})[1]), None)
            if row is None:
                return {"status": "error", "code": "unknown_action", "dispatched": False,
                        "message": "no active screen of this device has this action"}
            args = params if isinstance(params, dict) else {}
            kw = dict(source='ai:%s' % (extra.get('agent_id') or 'ai'), role_check=_ai_role_ok)
            if not confirm_token:
                body, status = panel_actions.run_action(device, caps, row, action, args,
                                                        dry_run=True, token=None, **kw)
                if status >= 300 or not body.get('ok'):
                    return {"status": "error", "dispatched": False, "code": body.get('code'),
                            "message": body.get('message') or 'refused'}
                confirm = body.get('confirm') or {}
                label = str(confirm.get('title') or action)
                lines = [str(x) for x in (confirm.get('lines') or [])]
                token = make_token(device.unique_id, row, action, args, label, lines,
                                   body.get('token'))
                return {"status": "preview", "dispatched": False, "action": action,
                        "label": label, "lines": lines, "danger": (caps.action(action) or {})
                        .get('danger'), "confirm_token": token,
                        "next": "Show this to the user. Run it by calling again with "
                                "confirm_token; that call needs a person's approval."}
            human, problem = human_approver()
            if problem:
                return problem
            data = read_token(confirm_token)
            if (not data or (data.get('d'), data.get('p'), data.get('v'), data.get('a'),
                             data.get('h')) != (device.unique_id, row.panel_uid, row.version,
                                                action, _args_hash(args))):
                return {"status": "error", "code": "bad_token", "dispatched": False,
                        "message": "the preview is stale or does not match; preview again"}
            body, status = panel_actions.run_action(device, caps, row, action, args,
                                                    dry_run=False, token=data.get('s'), **kw)
            if status < 300 and body.get('ok'):
                return {"status": "success", "dispatched": True, "action": action,
                        "approved_by": human,
                        "result": {k: v for k, v in body.items() if k != 'ok'}}
            return {"status": "error", "dispatched": False, "code": body.get('code'),
                    "message": body.get('message') or 'refused'}
        except Exception as e:
            if isinstance(e, write_scope.WriteScopeDenied):
                raise
            logger.exception("Error in operate_device_action")
            return {"status": "error", "message": str(e), "dispatched": False}
