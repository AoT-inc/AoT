# coding=utf-8
# @manual Device#panel, Device#panel-edit
"""Device panel (장치 화면) routes: capabilities, panels, live state, actions.

A panel is a declarative spec stored in `device_panel` and drawn by
`static/js/device-panel/`. These routes only store, validate, read and run what the capability
list allows (`aot/utils/device_panel/`). They never take a method name from the request: the
action route looks the action up in a fixed table (`actions.ACTIONS`).

Who may:
- Read (list, capabilities, state): login plus the device's group scope. A device outside the
  user's group is a 404, not a refusal that names it.
- Write (save a draft, approve, roll back): `edit_controllers` plus group scope of the device.
- Run an action: the action's own roles (MAVLink upload: `edit_plots` and `edit_controllers`)
  and scope, checked in `utils/device_panel/actions.py`.
"""
import json
import logging

from flask import Blueprint, jsonify, request
from flask_babel import gettext as _
from flask_login import current_user, login_required

from aot.aot_flask.access import scope
from aot.aot_flask.extensions import db
from aot.aot_flask.utils import utils_general, utils_http
from aot.databases.models import CustomController, DevicePanel
from aot.utils.audit import audit_log
from aot.utils.device_panel import actions as panel_actions
from aot.utils.device_panel import capabilities as caps_mod
from aot.utils.device_panel import state as panel_state
from aot.utils.device_panel.validate import validate_spec
from aot.utils.timekit import iso_utc, utc_now

logger = logging.getLogger(__name__)

blueprint = Blueprint('routes_device_panel', __name__, static_folder='../static',
                      template_folder='../templates')

AUDIT_SAVE = 'device_panel.save'
AUDIT_APPROVE = 'device_panel.approve'
#: Versions kept per panel (older archived ones are dropped on save).
MAX_VERSIONS = 30


def _user_name():
    try:
        return current_user.name
    except Exception:
        return None


def _device_and_caps(device_id):
    """-> (device row, Capabilities, None) or (None, None, (body, status))."""
    device = CustomController.query.filter_by(unique_id=device_id).first()
    if device is None or not scope.can_operate_device(device.unique_id):
        return None, None, (jsonify({'ok': False, 'message': _('Device not found.')}), 404)
    caps = caps_mod.capabilities_for(device)
    if caps is None:
        return None, None, (jsonify({'ok': False, 'message': _('This device has no screen.')}),
                            404)
    return device, caps, None


def _need_write():
    if not utils_general.user_has_permission('edit_controllers', silent=True):
        return jsonify({'ok': False, 'message': _('Permission denied')}), 403
    return None


def _row_dict(row, with_spec=False):
    out = {
        'uid': row.panel_uid, 'version': row.version, 'status': row.status,
        'is_default': bool(row.is_default), 'created_via': row.created_via,
        'created_by': row.created_by,
        'created_at': iso_utc(row.created_at) if row.created_at else None,
        'approved_by': row.approved_by,
        'approved_at': iso_utc(row.approved_at) if row.approved_at else None,
        'title': (row.spec_json or {}).get('title') or '',
    }
    if with_spec:
        out['spec'] = row.spec_json
    return out


def _versions(device_id, panel_uid=None):
    query = DevicePanel.query.filter_by(device_id=device_id)
    if panel_uid:
        query = query.filter_by(panel_uid=panel_uid)
    return query.order_by(DevicePanel.panel_uid, DevicePanel.version.desc()).all()


def _shown_row(device_id, panel_uid, version=None):
    """The row to show: an explicit version, else the active one, else the newest draft."""
    if not panel_uid:
        return None
    rows = _versions(device_id, panel_uid)
    if version is not None:
        return next((r for r in rows if r.version == version), None)
    return (next((r for r in rows if r.status == 'active'), None)
            or next((r for r in rows if r.status == 'draft'), None))


@blueprint.route('/api/device/<string:device_id>/capabilities')
@login_required
def api_capabilities(device_id):
    device, caps, error = _device_and_caps(device_id)
    if error:
        return error
    return utils_http.json_conditional(jsonify({'ok': True, 'capabilities': caps.public()}),
                                       request)


@blueprint.route('/api/device/<string:device_id>/panels')
@login_required
def api_panels(device_id):
    """Panels of one device: per panel the shown version and the version list."""
    device, caps, error = _device_and_caps(device_id)
    if error:
        return error
    rows = _versions(device_id)
    by_uid = {}
    for row in rows:
        by_uid.setdefault(row.panel_uid, []).append(row)
    panels = []
    for uid, versions in by_uid.items():
        shown = next((r for r in versions if r.status == 'active'), versions[0])
        item = _row_dict(shown)
        item['versions'] = [_row_dict(r) for r in versions]
        panels.append(item)
    panels.sort(key=lambda p: (not p['is_default'], p['uid']))
    can_edit = utils_general.user_has_permission('edit_controllers', silent=True)
    return jsonify({'ok': True, 'device': {'uid': device.unique_id, 'name': device.name},
                    'panels': panels, 'can_edit': can_edit,
                    'capabilities_hash': caps.hash})


@blueprint.route('/api/device/<string:device_id>/panel/<string:panel_uid>')
@login_required
def api_panel(device_id, panel_uid):
    """One panel's spec (for the renderer and the editor). `?version=` picks a version."""
    device, caps, error = _device_and_caps(device_id)
    if error:
        return error
    version = request.args.get('version', type=int)
    row = _shown_row(device_id, panel_uid, version)
    if row is None:
        return jsonify({'ok': False, 'message': _('Screen not found.')}), 404
    return jsonify({'ok': True, 'panel': _row_dict(row, with_spec=True),
                    'capabilities': caps.public()})


@blueprint.route('/api/device/<string:device_id>/panel/<string:panel_uid>/state')
@login_required
def api_panel_state(device_id, panel_uid):
    device, caps, error = _device_and_caps(device_id)
    if error:
        return error
    version = request.args.get('version', type=int)
    row = _shown_row(device_id, panel_uid, version)
    if row is None:
        return jsonify({'ok': False, 'message': _('Screen not found.')}), 404
    try:
        body = panel_state.build_state(device, caps, row)
    except Exception:
        logger.exception("device panel state failed for %s", device_id)
        return jsonify({'ok': False, 'message': _('The screen could not be read.')}), 500
    # No ages in the body (they change every second and defeat the ETag): the page ages `ts`.
    return utils_http.json_conditional(jsonify(body), request)


@blueprint.route('/api/device/<string:device_id>/panel', methods=['POST'])
@login_required
def api_panel_save(device_id):
    """Save a spec as a new draft version (new panel when `uid` is not given)."""
    denied = _need_write()
    if denied:
        return denied
    device, caps, error = _device_and_caps(device_id)
    if error:
        return error
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    errors, spec = validate_spec(data.get('spec'), caps)
    if errors:
        return jsonify({'ok': False, 'errors': errors,
                        'message': _('The screen has errors.')}), 422
    uid = data.get('uid')
    version = 1
    if uid:
        existing = _versions(device_id, str(uid))
        if not existing:
            return jsonify({'ok': False, 'message': _('Screen not found.')}), 404
        version = max(r.version for r in existing) + 1
        # Only one draft per panel: a new save replaces the open draft.
        for row in existing:
            if row.status == 'draft':
                db.session.delete(row)
    row = DevicePanel(device_id=device_id, version=version, status='draft', is_default=False,
                      spec_json=spec, capability_hash=caps.hash, created_via='user',
                      created_by=_user_name(), created_at=utc_now())
    if uid:
        row.panel_uid = str(uid)
    db.session.add(row)
    db.session.commit()
    _trim_versions(device_id, row.panel_uid)
    audit_log(AUDIT_SAVE, target_type='Device', target_id=device_id, target_name=device.name,
              detail='panel %s v%d draft' % (row.panel_uid, row.version))
    return jsonify({'ok': True, 'panel': _row_dict(row, with_spec=True)})


def _trim_versions(device_id, panel_uid):
    rows = _versions(device_id, panel_uid)
    old = [r for r in rows if r.status == 'archived'][MAX_VERSIONS:]
    for row in old:
        db.session.delete(row)
    if old:
        db.session.commit()


@blueprint.route('/api/device/<string:device_id>/panel/<string:panel_uid>/approve',
                 methods=['POST'])
@login_required
def api_panel_approve(device_id, panel_uid):
    """Make a draft (or an archived version, for a roll back) the active one."""
    denied = _need_write()
    if denied:
        return denied
    device, caps, error = _device_and_caps(device_id)
    if error:
        return error
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    rows = _versions(device_id, panel_uid)
    row = next((r for r in rows if r.version == data.get('version')), None)
    if row is None:
        return jsonify({'ok': False, 'message': _('Screen not found.')}), 404
    if row.status == 'active':
        return jsonify({'ok': True, 'panel': _row_dict(row)})
    # A version saved against other capabilities is re-checked, not trusted.
    errors, spec = validate_spec(row.spec_json, caps)
    if errors:
        return jsonify({'ok': False, 'errors': errors,
                        'message': _('The screen no longer fits this device. Edit and save it '
                                     'again.')}), 422
    for other in rows:
        if other.status == 'active':
            other.status = 'archived'
    row.spec_json = spec
    row.capability_hash = caps.hash
    row.status = 'active'
    row.approved_by = _user_name()
    row.approved_at = utc_now()
    if not any(r.is_default for r in _versions(device_id)):
        row.is_default = True
    db.session.commit()
    audit_log(AUDIT_APPROVE, target_type='Device', target_id=device_id,
              target_name=device.name, detail='panel %s v%d active' % (panel_uid, row.version))
    return jsonify({'ok': True, 'panel': _row_dict(row)})


@blueprint.route('/api/device/<string:device_id>/panel/action', methods=['POST'])
@login_required
def api_panel_action(device_id):
    """Run (or dry-run) one action of a panel. Body: panel_uid, action_id, args, dry_run, token.

    `action_id` is a key into the capability list and the fixed action table, nothing more.
    """
    device, caps, error = _device_and_caps(device_id)
    if error:
        return error
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    panel_uid = data.get('panel_uid')
    version = data.get('version')
    row = _shown_row(device_id, str(panel_uid or ''), version if isinstance(version, int) else None)
    if row is None:
        return jsonify({'ok': False, 'message': _('Screen not found.')}), 404
    body, status = panel_actions.run_action(
        device, caps, row, data.get('action_id'), data.get('args'),
        dry_run=bool(data.get('dry_run')), token=data.get('token'))
    return jsonify(body), status
