# coding=utf-8
"""collection of Page endpoints."""
import logging
import os
import flask_login
import threading
from io import BytesIO
from flask import flash, jsonify, send_file, redirect, render_template, request, url_for
from flask.blueprints import Blueprint

from aot.config import (PATH_ACTIONS_CUSTOM, PATH_FUNCTIONS_CUSTOM,
                           PATH_INPUTS_CUSTOM, PATH_OUTPUTS_CUSTOM,
                           PATH_WIDGETS_CUSTOM, THEMES, USAGE_REPORTS_PATH)
from aot.databases.models import (APIKey, SMTP, Conversion, Input, Measurement, Misc,
                                     Output, Role, Unit, User)
from aot.aot_flask.forms import forms_settings
from aot.aot_flask.utils import utils_general, utils_settings
from aot.utils.modules import load_module_from_file
from aot.utils.functions import parse_function_information
from aot.utils.inputs import parse_input_information
from aot.utils.outputs import parse_output_information
from aot.utils.widgets import parse_widget_information
from aot.utils.actions import parse_action_information
from aot.utils.system_pi import (add_custom_measurements, add_custom_units,
                                    base64_encode_bytes, cmd_output)

logger = logging.getLogger('aot.aot_flask.settings')

blueprint = Blueprint('routes_settings',
                      __name__,
                      static_folder='../static',
                      template_folder='../templates')


@blueprint.context_processor
@flask_login.login_required
def inject_dictionary():
    # inject_variables 는 routes_static 의 app_context_processor 로 모든 렌더에
    # 이미 실린다. 다시 부르면 같은 값을 렌더마다 한 번 더 계산한다. 로그인 확인만 남긴다.
    return {}


@blueprint.context_processor
@flask_login.login_required
def api_key_tools():
    return dict(base64_encode_bytes=base64_encode_bytes)


@blueprint.route('/settings/alerts', methods=('GET', 'POST'))
@flask_login.login_required
def settings_alerts():
    """Display alert settings."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    smtp = SMTP.query.first()
    form_email_alert = forms_settings.SettingsEmail()

    if request.method == 'POST':
        if not utils_general.user_has_permission('edit_settings'):
            return redirect(url_for('routes_general.home'))

        form_name = request.form['form-name']
        if form_name == 'EmailAlert':
            utils_settings.settings_alert_mod(form_email_alert)
        return redirect(url_for('routes_settings.settings_alerts'))

    return render_template('settings/alerts.html',
                           smtp=smtp,
                           form_email_alert=form_email_alert)


@blueprint.route('/brand-image', methods=['GET'])
@flask_login.login_required
def brand_image():
    """Return brand image from database (JPEG/PNG/GIF/SVG/WebP auto-detected)"""
    misc = Misc.query.first()
    if misc.brand_image:
        # Detect image type from magic bytes (file signature)
        data = misc.brand_image
        if data[:3] == b'\xFF\xD8\xFF':  # JPEG
            mimetype = 'image/jpeg'
        elif data[:4] == b'\x89PNG':  # PNG
            mimetype = 'image/png'
        elif data[:4] == b'GIF8':  # GIF (GIF87a or GIF89a)
            mimetype = 'image/gif'
        elif data[:4] == b'<?xm' or data[:4] == b'<svg':  # SVG (XML or HTML tag)
            mimetype = 'image/svg+xml'
        elif data[:4] == b'RIFF' and len(data) > 12 and data[8:12] == b'WEBP':  # WebP
            mimetype = 'image/webp'
        else:
            # Default to JPEG for backward compatibility
            mimetype = 'image/jpeg'

        return send_file(
            BytesIO(data),
            mimetype=mimetype
        )

    # 브랜드 이미지를 설정하지 않은 설치(기본값)에서는 여기까지 온다. 예전에는
    # return 이 없어 뷰가 None 을 돌려주고 Flask 가 500 을 냈다 — 레이아웃은
    # 이미지가 있을 때만 <img> 를 그리므로 화면에서는 안 보였지만, 캐시된
    # URL·직접 호출·이미지 삭제 직후에는 그대로 500 이었다.
    return '', 404


@blueprint.route('/settings/general', methods=('GET', 'POST'))
@flask_login.login_required
def settings_general():
    """Display general settings."""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    form_settings_general = forms_settings.SettingsGeneral()

    if request.method == 'POST':
        if not utils_general.user_has_permission('edit_settings'):
            messages["error"].append("Your permissions do not allow this action")

        if not messages["error"]:
            messages = utils_settings.settings_general_mod(form_settings_general)

        for each_error in messages["error"]:
            flash(each_error, "error")
        for each_warn in messages["warning"]:
            flash(each_warn, "warning")
        for each_info in messages["info"]:
            flash(each_info, "info")
        for each_success in messages["success"]:
            flash(each_success, "success")

        return redirect(messages.get("redirect") or url_for('routes_settings.settings_general'))

    from aot.aot_flask.routes_mcp_auth import modal_context
    from aot.utils import ai_screen_cards
    return render_template('settings/general.html',
                           form_settings_general=form_settings_general,
                           report_path=os.path.normpath(USAGE_REPORTS_PATH),
                           mcp_auth=modal_context(flask_login.current_user),
                           ai_card_rule=ai_screen_cards.AUTO_CARD_RULE,
                           twin=utils_settings.twin_panel_context(),
                           retention=utils_settings.retention_panel_context())


@blueprint.before_request
def _twin_feature_gate():
    """설정 > 디지털트윈은 설정 > 일반에서 디지털트윈을 켠 뒤에만 열린다(없으면 일반으로)."""
    if (request.endpoint or '') != 'routes_settings.settings_twin':
        return None
    from aot.utils import twin_gate
    if twin_gate.twin_flag():
        return None
    from flask_babel import gettext
    flash(gettext('The Digital Twin is off. Turn it on in Settings > General.'), 'info')
    return redirect(url_for('routes_settings.settings_general'))


@blueprint.route('/settings/twin/state')
@flask_login.login_required
def settings_twin_state():
    """토글 아래 상태 표시(잠김·꺼짐·시작 중·실행 중·응답 없음)가 새로 고침 없이 바뀌도록 화면이 묻는다."""
    if not utils_general.user_has_permission('view_settings'):
        return jsonify({'error': 'forbidden'}), 403
    return jsonify(utils_settings.twin_panel_context()['state'])


@blueprint.route('/settings/twin', methods=('GET', 'POST'))
@flask_login.login_required
def settings_twin():
    """Digital Twin (experimental) settings: run times, forecast auto-create, sites."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    form_twin = forms_settings.SettingsTwin()
    if request.method == 'POST':
        if not utils_general.user_has_permission('edit_settings'):
            messages = {"success": [], "info": [], "warning": [],
                        "error": ["Your permissions do not allow this action"]}
        else:
            messages = utils_settings.settings_twin_mod(form_twin)
        for level in ("error", "warning", "info", "success"):
            for each in messages[level]:
                flash(each, level)
        return redirect(url_for('routes_settings.settings_twin'))

    return render_template('settings/twin.html', form_twin=form_twin,
                           twin=utils_settings.twin_panel_context(),
                           can_edit=utils_general.user_has_permission('edit_settings', silent=True))


@blueprint.route('/settings/chirpstack', methods=('GET', 'POST'))
@flask_login.login_required
def settings_chirpstack():
    """Browse ChirpStack devices and register them as AoT Inputs/Outputs."""
    import json as _json
    from flask_babel import gettext
    from aot.aot_flask.utils import utils_chirpstack

    messages = {"success": [], "info": [], "warning": [], "error": []}

    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    form_chirpstack = forms_settings.SettingsChirpStack()

    api_keys = APIKey.query.order_by(APIKey.name).all()
    form_chirpstack.chirpstack_api_token.choices = (
        [('', gettext('— None —'))] +
        [(k.unique_id, '{}{}'.format(
            k.name or k.unique_id,
            ' ({})'.format(k.provider) if k.provider else ''))
         for k in api_keys])

    if request.method == 'POST':
        if not utils_general.user_has_permission('edit_settings'):
            messages["error"].append("Your permissions do not allow this action")
        elif request.form.get('action') == 'onboard':
            euis = request.form.getlist('dev_euis')
            do_input = bool(request.form.get('reg_input'))
            do_output = bool(request.form.get('reg_output'))
            on_payload = request.form.get('on_payload') or None
            off_payload = request.form.get('off_payload') or None
            f_port = request.form.get('f_port') or None
            input_channels = request.form.get('input_channels') or None
            if not euis:
                messages["warning"].append(gettext("Select one or more devices to register."))
            elif not do_input and not do_output:
                messages["warning"].append(gettext("Select a registration target (Input or Output)."))
            else:
                n_in, n_out = 0, 0
                jmes = [ln.strip() for ln in (input_channels or '').splitlines() if ln.strip()]
                cs_server, cs_token, _mqtt_host, _mqtt_port = utils_chirpstack.get_chirpstack_conn()
                name_by_eui = {}
                if cs_server and cs_token:
                    cs_devices, _list_error = utils_chirpstack.list_chirpstack_devices(cs_server, cs_token)
                    name_by_eui = {d.get('dev_eui'): d.get('name') for d in cs_devices}
                for eui in euis:
                    dev_name = name_by_eui.get(eui)
                    if do_input:
                        msg, _ = utils_chirpstack.register_device_as_input(
                            eui, channel_jmespaths=jmes, name=dev_name)
                        messages['error'].extend(msg.get('error', []))
                        if not msg.get('error'):
                            n_in += 1
                    if do_output:
                        msg, _ = utils_chirpstack.register_device_as_output(
                            eui, on_payload=on_payload, off_payload=off_payload, f_port=f_port, name=dev_name)
                        messages['error'].extend(msg.get('error', []))
                        if not msg.get('error'):
                            n_out += 1
                messages["success"].append(gettext(
                    "Registration complete — Input %(i)s, Output %(o)s (%(n)s devices)",
                    i=n_in, o=n_out, n=len(euis)))
        elif form_chirpstack.refresh.data:
            pass
        else:
            messages = utils_settings.settings_chirpstack_mod(form_chirpstack)

        for each_error in messages["error"]:
            flash(each_error, "error")
        for each_warn in messages["warning"]:
            flash(each_warn, "warning")
        for each_info in messages["info"]:
            flash(each_info, "info")
        for each_success in messages["success"]:
            flash(each_success, "success")

        return redirect(url_for('routes_settings.settings_chirpstack'))

    # GET: populate connection form + load device list
    server, token, mqtt_host, mqtt_port = utils_chirpstack.get_chirpstack_conn()
    form_chirpstack.chirpstack_grpc_server.data = server
    form_chirpstack.chirpstack_mqtt_host.data = mqtt_host
    form_chirpstack.chirpstack_mqtt_port.data = mqtt_port
    form_chirpstack.chirpstack_api_token.data = next(
        (k.unique_id for k in api_keys if (k.key or '').strip() == (token or '').strip()), '')

    devices = []
    list_error = None
    if server and token:
        devices, list_error = utils_chirpstack.list_chirpstack_devices(server, token)
        devices.sort(key=lambda d: (
            (d.get('tenant_name') or '').lower(),
            (d.get('application_name') or '').lower(),
            (d.get('name') or '').lower(),
        ))

    tenant_names = sorted({d.get('tenant_name') for d in devices if d.get('tenant_name')})
    application_names = sorted({d.get('application_name') for d in devices if d.get('application_name')})

    reg_input, reg_output = set(), set()
    try:
        for inp in Input.query.filter_by(device=utils_chirpstack.INPUT_MODULE).all():
            try:
                eui = (_json.loads(inp.custom_options or '{}').get('device_euis') or '').strip().lower()
                if eui:
                    reg_input.add(eui)
            except Exception:
                pass
        for out in Output.query.filter_by(device=utils_chirpstack.OUTPUT_MODULE).all():
            try:
                eui = (_json.loads(out.custom_options or '{}').get('dev_eui') or '').strip().lower()
                if eui:
                    reg_output.add(eui)
            except Exception:
                pass
    except Exception:
        pass

    return render_template('settings/chirpstack.html',
                           form_chirpstack=form_chirpstack,
                           devices=devices,
                           tenant_names=tenant_names,
                           application_names=application_names,
                           list_error=list_error,
                           grpc_ok=utils_chirpstack.grpc_available(),
                           reg_input=reg_input,
                           reg_output=reg_output,
                           api_keys=api_keys)


@blueprint.before_request
def _matter_feature_gate():
    """Settings > Matter and its API answer only when Matter is turned on in
    Settings > General (Misc.matter_enabled). The page goes back to General,
    where the switch is; the JSON endpoints answer 404 like a missing feature.
    Deleting a Matter device elsewhere is not gated (on_device_delete)."""
    endpoint = request.endpoint or ''
    if not endpoint.startswith('routes_settings.settings_matter'):
        return None
    misc = Misc.query.first()
    if misc is not None and misc.matter_enabled:
        return None
    if endpoint == 'routes_settings.settings_matter':
        from flask_babel import gettext
        flash(gettext('Matter is off. Turn it on in Settings > General.'), 'info')
        return redirect(url_for('routes_settings.settings_general'))
    return jsonify({'error': 'Matter is turned off'}), 404


def _matter_snapshot():
    """Server status and node list for Settings > Matter.

    Never raises: the page and the refresh endpoint must work with no Matter
    server (the sidecar is optional), so a failure becomes a disconnected
    status plus a short note for the page.
    """
    from flask_babel import gettext
    from aot.aot_flask.utils import utils_matter

    status = {'connected': False, 'endpoint': None, 'last_error': None,
              'schema_version': None, 'sdk_version': None, 'fabric_id': None,
              'node_count': 0, 'nodes_available': 0}
    nodes = []
    list_error = None
    try:
        got = utils_matter.server_status(wait_s=2.0)
        if isinstance(got, dict):
            status.update(got)
    except Exception:
        logger.exception("Matter server status failed")
        list_error = gettext('Could not read the Matter server status.')
    if status.get('connected'):
        try:
            nodes = utils_matter.list_nodes()
        except Exception:
            logger.exception("Matter node list failed")
            list_error = gettext('Could not read the list of Matter devices.')
    return status, nodes, list_error


def _matter_bluetooth_enabled(status):
    """Whether the Matter server can use Bluetooth (new devices out of the box).

    Never raises. Only asked when the server is connected, so a page with no
    server does not wait for a second connection attempt.
    """
    # server_status() already carries it (from the server's own info), so
    # no second connection per page load.
    return bool(status.get('connected') and status.get('bluetooth_enabled'))


@blueprint.route('/settings/matter', methods=('GET',))
@flask_login.login_required
def settings_matter():
    """Matter (experimental): add devices, share them, list and remove nodes."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    status, nodes, list_error = _matter_snapshot()
    return render_template('settings/matter.html',
                           status=status,
                           nodes=nodes,
                           list_error=list_error,
                           bluetooth_enabled=_matter_bluetooth_enabled(status))


@blueprint.route('/settings/matter/nodes', methods=('GET',))
@flask_login.login_required
def settings_matter_nodes():
    """JSON status + node list, so the page can refresh after an action."""
    from flask_babel import gettext

    if not utils_general.user_has_permission('view_settings'):
        return jsonify(ok=False,
                       error=gettext('Your permissions do not allow this action')), 403

    status, nodes, list_error = _matter_snapshot()
    return jsonify(ok=True, status=status, nodes=nodes, error=list_error)


def _matter_may_change():
    """Adding or removing a Matter device creates or deletes AoT devices."""
    return (utils_general.user_has_permission('edit_settings') and
            utils_general.user_has_permission('edit_controllers'))


@blueprint.route('/settings/matter/commission', methods=('POST',))
@flask_login.login_required
def settings_matter_commission():
    """Add a device shared from another ecosystem, using its pairing code.

    The code is a credential for up to ~15 minutes: it is passed straight to
    the service and is never logged or stored here.
    """
    from flask_babel import gettext
    from aot.aot_flask.utils import utils_matter

    if not _matter_may_change():
        return jsonify(ok=False,
                       error=gettext('Your permissions do not allow this action'),
                       warnings=[]), 403

    payload = request.get_json(silent=True) or {}
    code = payload.get('code')
    try:
        result = utils_matter.commission(code if isinstance(code, str) else '')
    except Exception:
        logger.exception("Matter commissioning raised")
        result = {'ok': False, 'warnings': [],
                  'error': gettext('Adding the device failed. See the AoT log for details.')}
    return jsonify(result)


def _matter_device_for_node(node_id):
    """AoT device id that wraps this Matter node, or None for an orphan."""
    import json as _json
    from aot.aot_flask.utils import utils_matter
    from aot.databases.models import CustomController

    try:
        for row in utils_matter.list_nodes():
            if row.get('node_id') == node_id:
                return row.get('device_id')
        return None
    except Exception:
        # Server unreachable: the device row is in our own database anyway.
        logger.info("Matter node list unavailable, looking the device up in the database")
    for row in CustomController.query.filter_by(device='device_matter_node').all():
        try:
            opts = _json.loads(row.custom_options or '{}')
            if int(opts.get('node_id') or 0) == node_id:
                return row.unique_id
        except (TypeError, ValueError):
            continue
    return None


@blueprint.route('/settings/matter/remove', methods=('POST',))
@flask_login.login_required
def settings_matter_remove():
    """Remove a Matter node: delete its AoT device, or just the orphan node."""
    from flask_babel import gettext
    from aot.aot_flask.utils import utils_matter
    from aot.aot_flask.utils.utils_controller import controller_del

    if not _matter_may_change():
        return jsonify(ok=False,
                       error=gettext('Your permissions do not allow this action'),
                       warnings=[]), 403

    payload = request.get_json(silent=True) or {}
    try:
        node_id = int(payload.get('node_id'))
    except (TypeError, ValueError):
        return jsonify(ok=False, error=gettext('Unknown Matter device.'), warnings=[]), 400

    try:
        device_id = _matter_device_for_node(node_id)
        if device_id:
            # Deleting the AoT device also takes AoT off the Matter device
            # and deletes its sensor/switch entries (controller_del hook).
            messages = controller_del(device_id)
            errors = [str(m) for m in messages.get('error') or []]
            return jsonify(ok=not errors,
                           error='; '.join(errors) or None,
                           warnings=[str(m) for m in messages.get('warning') or []])
        ok, warning = utils_matter.remove_node(node_id)
    except Exception:
        logger.exception("Matter node removal raised")
        return jsonify(ok=False, warnings=[],
                       error=gettext('Removing the device failed. See the AoT log for details.'))
    if ok:
        return jsonify(ok=True, error=None, warnings=[warning] if warning else [])
    return jsonify(ok=False, error=warning, warnings=[])


@blueprint.route('/settings/matter/refresh', methods=('POST',))
@flask_login.login_required
def settings_matter_refresh():
    """Re-read a Matter node and add channels AoT now supports."""
    from flask_babel import gettext
    from aot.aot_flask.utils import utils_matter

    if not _matter_may_change():
        return jsonify(ok=False,
                       error=gettext('Your permissions do not allow this action'),
                       warnings=[]), 403

    payload = request.get_json(silent=True) or {}
    try:
        node_id = int(payload.get('node_id'))
    except (TypeError, ValueError):
        return jsonify(ok=False, error=gettext('Unknown Matter device.'), warnings=[]), 400

    try:
        device_id = _matter_device_for_node(node_id)
        if not device_id:
            return jsonify(ok=False, error=gettext('Unknown Matter device.'), warnings=[]), 400
        result = utils_matter.refresh_device(device_id)
    except Exception:
        logger.exception("Matter device refresh raised")
        return jsonify(ok=False, warnings=[], added_inputs=0, added_outputs=0,
                       error=gettext('Reading the device again failed. See the AoT log for details.'))
    return jsonify(result)


@blueprint.route('/settings/matter/adopt', methods=('POST',))
@flask_login.login_required
def settings_matter_adopt():
    """Create the AoT device for a node on the fabric that has none."""
    from flask_babel import gettext
    from aot.aot_flask.utils import utils_matter

    if not _matter_may_change():
        return jsonify(ok=False,
                       error=gettext('Your permissions do not allow this action'),
                       warnings=[]), 403
    payload = request.get_json(silent=True) or {}
    try:
        node_id = int(payload.get('node_id'))
    except (TypeError, ValueError):
        return jsonify(ok=False, error=gettext('Unknown Matter device.'), warnings=[]), 400
    try:
        result = utils_matter.adopt_node(node_id)
    except Exception:
        logger.exception("Matter adopt raised")
        return jsonify(ok=False, warnings=[], error=gettext(
            'Creating the AoT device failed. See the AoT log for details.'))
    return jsonify(result)


# ---------------------------------------------------------------- phase 3
# New devices over Bluetooth, sharing to another ecosystem, firmware updates.
# Design: docs/design/matter-controller.md §13. None of these routes logs its
# request body: it carries pairing codes and network secrets.

def _matter_denied(read_only=False):
    """403 JSON when the user may not use these Matter actions, else None."""
    from flask_babel import gettext

    allowed = (utils_general.user_has_permission('view_settings') if read_only
               else _matter_may_change())
    if allowed:
        return None
    return jsonify(ok=False, error=gettext('Your permissions do not allow this action')), 403


def _matter_node_gate(node_id, read_only=False):
    """Permission + group scope for an action on one Matter node.

    Returns (node_id, None) or (None, error_response). Order: permission (403),
    node id (400), group scope of the node's AoT device (403).
    """
    from flask_babel import gettext
    from aot.aot_flask.access import scope

    denied = _matter_denied(read_only=read_only)
    if denied:
        return None, denied
    try:
        node_id = int(node_id)
    except (TypeError, ValueError):
        return None, (jsonify(ok=False, error=gettext('Unknown Matter device.')), 400)
    try:
        device_id = _matter_device_for_node(node_id)
    except Exception:
        # Fail closed: without the device we cannot check its group scope.
        logger.exception("Matter device lookup raised")
        return None, (jsonify(ok=False, error=gettext(
            'Could not check access to this device. Try again.')), 503)
    if device_id:
        if not scope.can_operate_device(device_id):
            return None, (jsonify(ok=False, error=scope.deny_message()), 403)
    elif scope.scoping_active() and not scope.is_exempt():
        # A node with no AoT device belongs to no group; only users whose
        # access is not limited to groups may act on it.
        return None, (jsonify(ok=False, error=scope.deny_message()), 403)
    return node_id, None


@blueprint.route('/settings/matter/new_device', methods=('POST',))
@flask_login.login_required
def settings_matter_new_device():
    """Start adding a brand-new device (pairing code + network) as a job.

    The body holds the pairing code and the Wi-Fi password / Thread dataset:
    nothing of it is logged here, and a failure logs only the exception type.
    """
    from flask_babel import gettext
    from aot.aot_flask.utils import utils_matter_admin

    denied = _matter_denied()
    if denied:
        return denied

    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    code = payload.get('code')
    network = payload.get('network')
    try:
        result = utils_matter_admin.start_new_device(
            code if isinstance(code, str) else '',
            network if isinstance(network, dict) else {},
            user_id=flask_login.current_user.id)
    except Exception as err:
        logger.error("Matter new-device start raised %s", type(err).__name__)
        result = {'ok': False, 'job_id': None,
                  'error': gettext('Adding the device failed. See the AoT log for details.')}
    return jsonify(result)


@blueprint.route('/settings/matter/new_device/<job_id>', methods=('GET',))
@flask_login.login_required
def settings_matter_new_device_status(job_id):
    """Progress of an add-new-device job. Once the node is on the fabric this
    request creates the AoT device, hence the same permission as adding."""
    from flask_babel import gettext
    from aot.aot_flask.utils import utils_matter_admin

    denied = _matter_denied()
    if denied:
        return denied

    try:
        result = utils_matter_admin.new_device_status(job_id)
    except Exception:
        logger.exception("Matter new-device status raised")
        return jsonify(ok=False, state=None, node_id=None, result=None,
                       error=gettext('Could not read the progress. See the AoT log for details.'))
    return jsonify(ok=True, **result)


@blueprint.route('/settings/matter/share', methods=('POST',))
@flask_login.login_required
def settings_matter_share():
    """Open a pairing window on an AoT device so another app can add it."""
    from flask_babel import gettext
    from aot.aot_flask.utils import utils_matter_admin

    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    node_id, error = _matter_node_gate(payload.get('node_id'))
    if error:
        return error

    timeout_s = payload.get('timeout_s')
    if timeout_s is None:
        timeout_s = utils_matter_admin.SHARE_TIMEOUT_DEFAULT_S
    try:
        result = utils_matter_admin.open_share_window(node_id, timeout_s)
    except Exception:
        logger.exception("Matter share window raised")
        result = {'ok': False, 'manual_code': None, 'qr_code': None, 'expires_in': None,
                  'error': gettext('Opening the sharing window failed. See the AoT log for details.')}
    response = jsonify(result)
    response.headers['Cache-Control'] = 'no-store'     # it carries a pairing code
    return response


@blueprint.route('/settings/matter/share/close', methods=('POST',))
@flask_login.login_required
def settings_matter_share_close():
    """Close an open pairing window early."""
    from flask_babel import gettext
    from aot.aot_flask.utils import utils_matter_admin

    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    node_id, error = _matter_node_gate(payload.get('node_id'))
    if error:
        return error

    try:
        result = utils_matter_admin.close_share_window(node_id)
    except Exception:
        logger.exception("Matter share close raised")
        result = {'ok': False,
                  'error': gettext('Closing the sharing window failed. See the AoT log for details.')}
    return jsonify(result)


@blueprint.route('/settings/matter/fabrics/<int:node_id>', methods=('GET',))
@flask_login.login_required
def settings_matter_fabrics(node_id):
    """Ecosystems (fabrics) a device belongs to."""
    from flask_babel import gettext
    from aot.aot_flask.utils import utils_matter_admin

    node_id, error = _matter_node_gate(node_id, read_only=True)
    if error:
        return error

    try:
        result = utils_matter_admin.list_fabrics(node_id)
    except Exception:
        logger.exception("Matter fabric list raised")
        result = {'ok': False, 'fabrics': [], 'supported': None, 'used': None,
                  'error': gettext('Reading the device\'s connections failed. See the AoT log for details.')}
    return jsonify(result)


@blueprint.route('/settings/matter/fabrics/remove', methods=('POST',))
@flask_login.login_required
def settings_matter_fabric_remove():
    """Disconnect another ecosystem from a device (never AoT's own)."""
    from flask_babel import gettext
    from aot.aot_flask.utils import utils_matter_admin

    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    node_id, error = _matter_node_gate(payload.get('node_id'))
    if error:
        return error
    try:
        fabric_index = int(payload.get('fabric_index'))
    except (TypeError, ValueError):
        return jsonify(ok=False, error=gettext('Unknown connection.')), 400

    try:
        result = utils_matter_admin.remove_other_fabric(node_id, fabric_index)
    except Exception:
        logger.exception("Matter fabric removal raised")
        result = {'ok': False,
                  'error': gettext('Removing the connection failed. See the AoT log for details.')}
    return jsonify(result)


@blueprint.route('/settings/matter/update/check', methods=('POST',))
@flask_login.login_required
def settings_matter_update_check():
    """Ask whether a newer certified firmware exists for a device."""
    from flask_babel import gettext
    from aot.aot_flask.utils import utils_matter_admin

    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    node_id, error = _matter_node_gate(payload.get('node_id'))
    if error:
        return error

    try:
        result = utils_matter_admin.check_update(node_id)
    except Exception:
        logger.exception("Matter update check raised")
        result = {'ok': False, 'update': None,
                  'error': gettext('Checking for an update failed. See the AoT log for details.')}
    return jsonify(result)


@blueprint.route('/settings/matter/update/start', methods=('POST',))
@flask_login.login_required
def settings_matter_update_start():
    """Start a firmware update a person asked for."""
    from flask_babel import gettext
    from aot.aot_flask.utils import utils_matter_admin

    payload = request.get_json(silent=True)
    payload = payload if isinstance(payload, dict) else {}
    node_id, error = _matter_node_gate(payload.get('node_id'))
    if error:
        return error
    try:
        version = int(payload.get('version'))
    except (TypeError, ValueError):
        return jsonify(ok=False, error=gettext('Unknown firmware version.')), 400

    try:
        result = utils_matter_admin.start_update(node_id, version)
    except Exception:
        logger.exception("Matter update start raised")
        result = {'ok': False,
                  'error': gettext('Starting the update failed. See the AoT log for details.')}
    return jsonify(result)


@blueprint.route('/settings/custom_ui', methods=('GET', 'POST'))
@flask_login.login_required
def settings_custom_ui():
    """Display custom UI settings."""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    misc = Misc.query.first()
    if request.method == 'GET':
        import json
        try:
            theme_dict = json.loads(misc.custom_theme_json or '{}')
        except Exception:
            theme_dict = {}
        # 2026-07 필드 통합 이전 저장값(bd_tertiary 등 구 필드명) 호환 — DB에
        # 쓰지 않는 조회 시점 변환이라, 다음 저장 전까지는 매 요청마다 계산된다.
        theme_dict = forms_settings.migrate_theme_dict(theme_dict)
        form_settings_custom_ui = forms_settings.SettingsCustomUI(formdata=None, **theme_dict)
    else:
        form_settings_custom_ui = forms_settings.SettingsCustomUI()

    if request.method == 'POST':
        if not utils_general.user_has_permission('edit_settings'):
            messages["error"].append("Your permissions do not allow this action")

        if not messages["error"]:
            messages = utils_settings.settings_custom_ui_mod(form_settings_custom_ui)

        for each_error in messages["error"]:
            flash(each_error, "error")
        for each_warn in messages["warning"]:
            flash(each_warn, "warning")
        for each_info in messages["info"]:
            flash(each_info, "info")
        for each_success in messages["success"]:
            flash(each_success, "success")

    import json as _json
    try:
        user_presets = _json.loads(misc.custom_theme_presets or '{}')
    except Exception:
        user_presets = {}
    # 프리셋도 구 필드명으로 저장돼 있을 수 있어 표시 전 동일하게 변환한다
    # (실제 DB 갱신은 사용자가 "프리셋 저장"을 다시 누를 때 자연히 이뤄진다).
    user_presets = {
        name: forms_settings.migrate_theme_dict(dict(colors))
        for name, colors in user_presets.items()
    }

    return render_template('settings/custom_ui.html',
                           form_settings_custom_ui=form_settings_custom_ui,
                           theme_defaults=forms_settings.THEME_DEFAULTS,
                           user_presets=user_presets)


@blueprint.route('/settings/custom_ui/presets', methods=['GET', 'POST', 'DELETE'])
@flask_login.login_required
def settings_custom_ui_presets():
    """사용자 테마 색상 프리셋 저장/조회/삭제 (misc.custom_theme_presets JSON)."""
    import json
    import re
    from aot.aot_flask.extensions import db

    if not utils_general.user_has_permission('view_settings'):
        return jsonify(error="Your permissions do not allow this action"), 403

    misc = Misc.query.first()
    try:
        presets = json.loads(misc.custom_theme_presets or '{}')
        if not isinstance(presets, dict):
            presets = {}
    except Exception:
        presets = {}

    if request.method == 'GET':
        presets = {
            name: forms_settings.migrate_theme_dict(dict(colors))
            for name, colors in presets.items()
        }
        return jsonify(presets=presets)

    if not utils_general.user_has_permission('edit_settings'):
        return jsonify(error="Your permissions do not allow this action"), 403

    payload = request.get_json(silent=True) or {}
    name = str(payload.get('name', '')).strip()
    if not name or len(name) > 40:
        return jsonify(error="Preset name must be 1-40 characters"), 400

    if request.method == 'POST':
        colors = payload.get('colors') or {}
        color_re = re.compile(r'^#[0-9a-fA-F]{6}$')
        cleaned = {}
        for field in forms_settings.THEME_COLOR_FIELDS:
            val = str(colors.get(field, '')).strip()
            if val:
                if not color_re.match(val):
                    return jsonify(error=f"Invalid color for {field}: {val}"), 400
                cleaned[field] = val.upper()
        if not cleaned:
            return jsonify(error="No colors to save"), 400
        if len(presets) >= 30 and name not in presets:
            return jsonify(error="Preset limit reached (30)"), 400
        presets[name] = cleaned
    else:  # DELETE
        if name not in presets:
            return jsonify(error="Preset not found"), 404
        del presets[name]

    misc.custom_theme_presets = json.dumps(presets, ensure_ascii=False)
    db.session.commit()
    return jsonify(presets=presets)


@blueprint.route('/settings/custom_ui/global_colors', methods=['POST'])
@flask_login.login_required
def settings_custom_ui_global_colors():
    """위젯 설정 화면에서 지정한 색을 전역 커스텀 색상으로 저장 (역방향).

    body: {"kind": "band"|"chart", "colors": ["#RRGGBB", ...]}
    band 은 band_1..5, chart 는 chart_1..6 필드에 순서대로 기록되어
    custom_theme_json 에 병합된다 (/custom.css·서버 팔레트 즉시 반영).
    """
    import json
    import re
    from aot.aot_flask.extensions import db

    if not utils_general.user_has_permission('edit_settings'):
        return jsonify(error="Your permissions do not allow this action"), 403

    payload = request.get_json(silent=True) or {}
    kind = payload.get('kind')
    limits = {'band': 5, 'chart': 6}
    if kind not in limits:
        return jsonify(error="kind must be 'band' or 'chart'"), 400

    colors = payload.get('colors') or []
    color_re = re.compile(r'^#[0-9a-fA-F]{6}$')
    cleaned = []
    for c in colors[:limits[kind]]:
        c = str(c).strip()
        if not color_re.match(c):
            return jsonify(error=f"Invalid color: {c}"), 400
        cleaned.append(c.upper())
    if not cleaned:
        return jsonify(error="No colors to save"), 400

    misc = Misc.query.first()
    try:
        theme_dict = json.loads(misc.custom_theme_json or '{}')
        if not isinstance(theme_dict, dict):
            theme_dict = {}
    except Exception:
        theme_dict = {}

    saved = {}
    for i, c in enumerate(cleaned):
        key = f'{kind}_{i + 1}'
        theme_dict[key] = c
        saved[key] = c

    misc.custom_theme_json = json.dumps(theme_dict)
    db.session.commit()
    return jsonify(saved=saved)



@blueprint.route('/settings/function', methods=('GET', 'POST'))
@flask_login.login_required
def settings_function():
    """Display function settings."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    form_import = forms_settings.Controller()
    form_delete = forms_settings.ControllerDel()
    dict_controllers = parse_function_information(custom_only=True)

    if request.method == 'POST':
        if not utils_general.user_has_permission('edit_settings'):
            return redirect(url_for('routes_general.home'))

        if form_import.import_function_upload.data:
            utils_settings.function_import(form_import)
        if form_delete.delete_function.data:
            utils_settings.function_del(form_delete)
        return redirect(url_for('routes_settings.settings_function'))

    return render_template('settings/function.html',
                           form_controller=form_import,
                           form_controller_delete=form_delete,
                           dict_controllers=dict_controllers)


@blueprint.route('/settings/widget', methods=('GET', 'POST'))
@flask_login.login_required
def settings_widget():
    """Display widget settings."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    form_import = forms_settings.Widget()
    form_delete = forms_settings.WidgetDel()
    dict_widgets = parse_widget_information(custom_only=True)

    if request.method == 'POST':
        if not utils_general.user_has_permission('edit_settings'):
            return redirect(url_for('routes_general.home'))

        if form_import.import_widget_upload.data:
            utils_settings.settings_widget_import(form_import)
        if form_delete.delete_widget.data:
            utils_settings.settings_widget_delete(form_delete)
        return redirect(url_for('routes_settings.settings_widget'))

    return render_template('settings/widget.html',
                           form_widget=form_import,
                           form_widget_delete=form_delete,
                           dict_widgets=dict_widgets)


@blueprint.route('/settings/input', methods=('GET', 'POST'))
@flask_login.login_required
def settings_input():
    """Display input settings."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    form_import = forms_settings.Input()
    form_delete = forms_settings.InputDel()
    dict_inputs = parse_input_information(custom_only=True)

    if request.method == 'POST':
        if not utils_general.user_has_permission('edit_settings'):
            return redirect(url_for('routes_general.home'))

        if form_import.import_input_upload.data:
            utils_settings.input_import(form_import)
        if form_delete.delete_input.data:
            utils_settings.input_del(form_delete)
        return redirect(url_for('routes_settings.settings_input'))

    return render_template('settings/input.html',
                           form_input=form_import,
                           form_input_delete=form_delete,
                           dict_inputs=dict_inputs)


@blueprint.route('/settings/output', methods=('GET', 'POST'))
@flask_login.login_required
def settings_output():
    """Display output settings."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    form_import = forms_settings.Output()
    form_delete = forms_settings.OutputDel()
    dict_outputs = parse_output_information(custom_only=True)

    if request.method == 'POST':
        if not utils_general.user_has_permission('edit_settings'):
            return redirect(url_for('routes_general.home'))

        if form_import.import_output_upload.data:
            utils_settings.output_import(form_import)
        if form_delete.delete_output.data:
            utils_settings.output_del(form_delete)
        return redirect(url_for('routes_settings.settings_output'))

    return render_template('settings/output.html',
                           form_output=form_import,
                           form_output_delete=form_delete,
                           dict_outputs=dict_outputs)


@blueprint.route('/settings/action', methods=('GET', 'POST'))
@flask_login.login_required
def settings_action():
    """Display action settings."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    form_import = forms_settings.Action()
    form_delete = forms_settings.ActionDel()
    dict_actions = parse_action_information(custom_only=True)

    if request.method == 'POST':
        if not utils_general.user_has_permission('edit_settings'):
            return redirect(url_for('routes_general.home'))

        if form_import.import_action_upload.data:
            utils_settings.action_import(form_import)
        if form_delete.delete_action.data:
            utils_settings.action_del(form_delete)
        return redirect(url_for('routes_settings.settings_action'))

    return render_template('settings/action.html',
                           form_action=form_import,
                           form_action_delete=form_delete,
                           dict_actions=dict_actions)


@blueprint.route('/settings/measurement', methods=('GET', 'POST'))
@flask_login.login_required
def settings_measurement():
    """Display measurement settings."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    measurement = Measurement.query.all()
    unit = Unit.query.all()
    conversion = Conversion.query.all()
    form_add = forms_settings.MeasurementAdd()
    form_mod = forms_settings.MeasurementMod()
    form_add_unit = forms_settings.UnitAdd()
    form_mod_unit = forms_settings.UnitMod()
    form_add_conversion = forms_settings.ConversionAdd()
    form_mod_conversion = forms_settings.ConversionMod()

    if request.method == 'POST':
        if not utils_general.user_has_permission('edit_settings'):
            return redirect(url_for('routes_general.home'))

        if form_add.validate_on_submit():
            utils_settings.settings_measurement_add(form_add)
        if form_add_unit.add_unit.data:
            utils_settings.settings_unit_add(form_add_unit)
        if form_mod_unit.delete_unit.data or form_mod_unit.save_unit.data:
            utils_settings.settings_unit_mod(form_mod_unit, request.form)
        if form_add_conversion.add_conversion.data:
            utils_settings.settings_conversion_add(form_add_conversion)
        if form_mod_conversion.delete_conversion.data or form_mod_conversion.save_conversion.data:
            utils_settings.settings_conversion_mod(form_mod_conversion, request.form)
        return redirect(url_for('routes_settings.settings_measurement'))

    choices_units = utils_settings.choices_units(unit)
    choices_measurements = utils_settings.choices_measurements(measurement)
    choices_conversions = utils_settings.choices_conversions(conversion, unit)
    dict_measurements = add_custom_measurements(measurement)
    dict_units = add_custom_units(unit)

    return render_template('settings/measurement.html',
                           dict_measurements=dict_measurements,
                           dict_units=dict_units,
                           measurement=measurement,
                           unit=unit,
                           conversion=conversion,
                           form_add_measurement=form_add,
                           form_mod_measurement=form_mod,
                           form_add_unit=form_add_unit,
                           form_mod_unit=form_mod_unit,
                           form_add_conversion=form_add_conversion,
                           form_mod_conversion=form_mod_conversion,
                           choices_units=choices_units,
                           choices_measurements=choices_measurements,
                           choices_conversions=choices_conversions,
                           form_mod_measurement_data=[],
                           form_del_measurement=form_mod)


@blueprint.route('/settings/users_submit', methods=['POST'])
@flask_login.login_required
def settings_users_submit():
    """Submit form for User Settings page"""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }
    page_refresh = False
    logout = False
    user_id = None
    role_id = None
    group_id = None
    generated_api_key = None

    if not utils_general.user_has_permission('edit_users'):
        messages["error"].append("Your permissions do not allow this action")

    form_user = forms_settings.User()
    form_mod_user = forms_settings.UserMod()
    form_user_roles = forms_settings.UserRoles()
    form_user_groups = forms_settings.UserGroups()

    if not messages["error"]:
        if form_user.settings_user_save.data:
            messages = utils_settings.user(form_user)
        elif form_mod_user.user_generate_api_key.data:
            # API 키 발급도 비신선 세션에서는 막는다. API 키는 비밀번호 변경으로
            # 무효화되지 않으므로(세션·remember 토큰과 달리 `session_auth_hash`
            # 와 무관하다), 여기를 열어 두면 90일 토큰만 쥔 사람이 **영구
            # 자격증명을 하나 만들어 두고** 빠져나갈 수 있다 — 비밀번호를 바꿔도
            # 안 끊긴다.
            #
            # 이 라우트는 AJAX 전용(jsonify 만 반환)이라 여기서 redirect 하면
            # 안 된다 — jQuery 가 그 302 를 따라가 /settings/users 의 HTML을
            # 200으로 받고 `data.data.messages` 를 읽다 조용히 TypeError 로
            # 죽는다. 화면은 아무 반응도 없고(에러 토스트조차 없음), 발급도
            # 되지 않는다. 실측(2026-08-16, 로컬): 비신선 세션에서 발급 버튼을
            # 눌러도 키가 만들어지지 않고 콘솔에만
            # "Cannot read properties of undefined (reading 'messages')".
            user_id = form_mod_user.user_id.data
            if not utils_general.require_fresh_login(
                    'api_key:generate', flash_error=False):
                messages["error"].append(
                    utils_general.fresh_login_required_message())
            else:
                (messages,
                 generated_api_key) = utils_settings.generate_api_key(
                    form_mod_user)
        elif form_mod_user.user_revoke_api_key.data:
            messages = utils_settings.revoke_api_key(form_mod_user)
            user_id = form_mod_user.user_id.data
        elif form_mod_user.user_api_key_profile_save.data:
            # 키 폐기와 같은 문턱이다(사용자 편집 권한 — 위에서 이미 봤다, CSRF,
            # 감사 기록). 발급과 달리 신선한 로그인을 요구하지 않는다: 묶음은
            # 권한을 넓히지 않고(역할·스코프가 그대로 경계다) 새 자격증명을
            # 만들지도 않는다 — 발급이 막으려는 "영구 자격증명을 남기고 빠져
            # 나가기" 가 여기서는 생기지 않는다(2026-09-24 결정).
            user_id = form_mod_user.user_id.data
            messages = utils_settings.change_api_key_profile(form_mod_user)
        elif form_mod_user.user_delete.data:
            user_id = form_mod_user.user_id.data
            messages = utils_settings.user_del(form_mod_user)
        elif form_mod_user.user_approve.data:
            user_id = form_mod_user.user_id.data
            messages = utils_settings.user_approve(form_mod_user)
        elif form_mod_user.user_save.data:
            messages, logout = utils_settings.user_mod(form_mod_user)
            if logout:
                page_refresh = True
        elif (form_user_roles.user_role_save.data or
              form_user_roles.user_role_delete.data):
            role_id = form_user_roles.role_id.data
            messages, page_refresh = utils_settings.user_roles(form_user_roles)
        elif (form_user_groups.user_group_save.data or
              form_user_groups.user_group_delete.data):
            group_id = form_user_groups.group_id.data
            # 멤버·부여는 다중 값이라 폼이 아니라 request.form 에서 읽는다
            # (`utils_settings.user_groups` 주석 참조).
            messages, page_refresh = utils_settings.user_groups(
                form_user_groups, request.form)

    if page_refresh:
        for each_error in messages["error"]:
            flash(each_error, "error")
        for each_warn in messages["warning"]:
            flash(each_warn, "warning")
        for each_info in messages["info"]:
            flash(each_info, "info")
        for each_success in messages["success"]:
            flash(each_success, "success")

    return jsonify(data={
        'generated_api_key': generated_api_key,
        'user_id': user_id,
        'role_id': role_id,
        'group_id': group_id,
        'messages': messages,
        'logout': logout
    })


def _save_card_order(table, payload):
    """Re-rank dragged cards to sequential ints and persist.

    Same shape as save_input_layout(routes_input.py): the browser reports the
    y each card landed on, which can tie (two cards nudged into one slot, or
    freshly created rows all sitting at 0). Sorting then re-ranking to 0..N-1
    is what makes ORDER BY position_y stable across reloads.
    """
    from aot.aot_flask.extensions import db

    items = [d for d in payload if 'id' in d and 'y' in d]
    items.sort(key=lambda d: (d['y'], d['id']))
    for rank, each_item in enumerate(items):
        row = table.query.filter(table.unique_id == each_item['id']).first()
        if row:
            row.position_y = rank
    db.session.commit()


@blueprint.route('/settings/users/save_order', methods=['POST'])
@flask_login.login_required
def settings_users_save_order():
    """Save the drag order of the user cards."""
    if not utils_general.user_has_permission('edit_users'):
        return '', 403
    _save_card_order(User, request.get_json())
    return "success"


@blueprint.route('/settings/users/save_role_order', methods=['POST'])
@flask_login.login_required
def settings_roles_save_order():
    """Save the drag order of the role cards."""
    if not utils_general.user_has_permission('edit_users'):
        return '', 403
    _save_card_order(Role, request.get_json())
    return "success"


@blueprint.route('/settings/users/save_group_order', methods=['POST'])
@flask_login.login_required
def settings_groups_save_order():
    """Save the drag order of the group cards."""
    if not utils_general.user_has_permission('edit_users'):
        return '', 403
    from aot.databases.models import UserGroup
    _save_card_order(UserGroup, request.get_json())
    return "success"


@blueprint.route('/settings/users/detail/<string:unique_id>', methods=['GET'])
@flask_login.login_required
def settings_user_detail(unique_id):
    """Render one user's edit form for the Users-page drawer.

    Served on demand so the list page never carries every user's email,
    role and keys in its HTML.
    """
    if not utils_general.user_has_permission('view_settings'):
        return '', 403

    user = User.query.filter(User.unique_id == unique_id).first()
    if not user:
        return '', 404

    from aot.tools.mcp_auth import is_service_account
    return render_template('settings/user_detail.html',
                           user=user,
                           # 내부 AI 서비스 계정의 키는 묶음과 무관하게 제한이
                           # 없다(mcp_auth.key_tool_profile) — 고르는 칸을 숨긴다.
                           service_account=is_service_account(user),
                           themes=THEMES,
                           user_roles=Role.query.all(),
                           # 폐기된 키는 보내지 않는다 — 화면에 남으면 "아직
                           # 쓸 수 있는 키" 로 읽힌다. 이력은 감사 로그가 갖는다.
                           user_api_keys=user.active_api_keys(),
                           form_mod_user=forms_settings.UserMod())


@blueprint.route('/settings/users/role_detail/<string:unique_id>', methods=['GET'])
@flask_login.login_required
def settings_role_detail(unique_id):
    """Render one role's edit form for the Users-page drawer."""
    if not utils_general.user_has_permission('view_settings'):
        return '', 403

    each_role = Role.query.filter(Role.unique_id == unique_id).first()
    if not each_role:
        return '', 404

    return render_template('settings/role_detail.html',
                           each_role=each_role,
                           form_user_roles=forms_settings.UserRoles())


def _granted_resource_rows(group_uuid):
    """이 그룹이 부여받은 자원 — 사람이 읽는 이름과 종류.

    죽은 자원을 가리키는 grant(고아)는 이름을 찾을 수 없다. **조용히 빼지
    않는다** — 빼면 화면과 데이터가 갈리고, 고아가 있다는 사실이 사라진다.
    (`check_scope_grants.py` 의 `orphan-grant` 가 보는 것과 같은 행이다.)
    """
    from flask_babel import gettext

    from aot.databases.models import (CustomController, Dashboard, GeoFacility,
                                      GeoMap, GroupGrant, Tab)
    kinds = {
        'tab': (Tab, gettext('Device Tab')),
        'dashboard': (Dashboard, gettext('Dashboard')),
        'geo_map': (GeoMap, gettext('Map')),
        'geo_facility': (GeoFacility, gettext('Facility')),
        'device': (CustomController, gettext('Device')),
    }
    rows = []
    for grant in GroupGrant.query.filter(
            GroupGrant.group_uuid == group_uuid).order_by(
            GroupGrant.resource_type).all():
        model, label = kinds.get(grant.resource_type, (None, grant.resource_type))
        name = None
        if model is not None:
            found = model.query.filter(
                model.unique_id == grant.resource_uuid).first()
            name = getattr(found, 'name', None) if found else None
        rows.append({'label': label,
                     'name': name or gettext('(missing resource)')})
    return rows


@blueprint.route('/settings/users/group_detail/<string:unique_id>', methods=['GET'])
@flask_login.login_required
def settings_group_detail(unique_id):
    """Render one group's edit form for the Users-page drawer."""
    if not utils_general.user_has_permission('view_settings'):
        return '', 403

    from aot.databases.models import GroupGrant, UserGroup, UserGroupMember

    group = UserGroup.query.filter(UserGroup.unique_id == unique_id).first()
    if not group:
        return '', 404

    members = {m.user_uuid for m in UserGroupMember.query.filter(
        UserGroupMember.group_uuid == unique_id).all()}

    # 부여는 **읽기 전용**이다 — 편집은 각 자원의 설정 모달에서 한다.
    # 그룹은 적고 자원은 많아서, 여기서 자원을 고르게 하면 목록이 자원 수만큼
    # 길어져 자원이 늘수록 못 쓰게 된다.
    granted = _granted_resource_rows(unique_id)

    return render_template('settings/group_detail.html',
                           each_group=group,
                           users=User.query.order_by(User.position_y,
                                                     User.id).all(),
                           member_uuids=members,
                           granted_resources=granted,
                           form_user_groups=forms_settings.UserGroups())


@blueprint.route('/settings/users', methods=('GET', 'POST'))
@flask_login.login_required
def settings_users():
    """Display user settings."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    misc = Misc.query.first()
    form_user = forms_settings.User()
    form_add_user = forms_settings.UserAdd()
    form_mod_user = forms_settings.UserMod()
    form_user_roles = forms_settings.UserRoles()
    form_user_groups = forms_settings.UserGroups()

    if request.method == 'POST':
        if not utils_general.user_has_permission('edit_users'):
            return redirect(url_for('routes_general.home'))

        if form_add_user.user_add.data:
            utils_settings.user_add(form_add_user)
        elif form_user_roles.user_role_add.data:
            messages, page_refresh = utils_settings.user_roles(form_user_roles)
        elif form_user_groups.user_group_add.data:
            messages, page_refresh = utils_settings.user_groups(
                form_user_groups, request.form)

    for each_error in messages["error"]:
        flash(each_error, "error")
    for each_warn in messages["warning"]:
        flash(each_warn, "warning")
    for each_info in messages["info"]:
        flash(each_info, "info")
    for each_success in messages["success"]:
        flash(each_success, "success")

    # id 를 2차 키로 두는 이유: p6_18 직후에는 모든 행의 position_y 가 0 이라
    # 그것만으로는 순서가 매 조회마다 달라질 수 있다.
    users = User.query.order_by(User.position_y, User.id).all()
    user_roles = Role.query.order_by(Role.position_y, Role.id).all()

    from aot.databases.models import GroupGrant, UserGroup, UserGroupMember
    user_groups = UserGroup.query.order_by(UserGroup.position_y,
                                           UserGroup.id).all()
    # 카드에 "멤버 N · 부여 M" 을 찍기 위한 집계. 그룹마다 조회하면 N+1 이라
    # 두 번에 모은다.
    member_counts = {}
    for row in UserGroupMember.query.all():
        member_counts[row.group_uuid] = member_counts.get(row.group_uuid, 0) + 1
    grant_counts = {}
    for row in GroupGrant.query.all():
        grant_counts[row.group_uuid] = grant_counts.get(row.group_uuid, 0) + 1

    return render_template('settings/users.html',
                           misc=misc,
                           themes=THEMES,
                           users=users,
                           user_roles=user_roles,
                           form_add_user=form_add_user,
                           form_mod_user=form_mod_user,
                           form_user=form_user,
                           form_user_roles=form_user_roles,
                           user_groups=user_groups,
                           group_member_counts=member_counts,
                           group_grant_counts=grant_counts,
                           form_user_groups=form_user_groups)


@blueprint.route('/settings/pi', methods=('GET', 'POST'))
@flask_login.login_required
def settings_pi():
    """Display Raspberry Pi settings."""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    # Form class name in forms_settings is SettingsPi (not SettingsRaspPi)
    form_settings_misc = forms_settings.SettingsPi()

    cmd = "pigs"
    _, _, status = cmd_output(cmd)
    pi_gpio_daemon_running = (status == 0)

    # Collect current Pi config/settings for the template
    try:
        from aot.utils.system_pi import get_raspi_config_settings
        pi_settings = get_raspi_config_settings()
    except Exception:
        pi_settings = {}

    from aot.utils.system_pi import get_pigpiod_state
    pigpiod_state = get_pigpiod_state()

    if request.method == 'POST':
        if not utils_general.user_has_permission('edit_settings'):
            return redirect(url_for('routes_general.home'))

        form_name = request.form['form-name']
        if form_name in ("Pi", "PiSettings"):
            # settings_pi_mod 가 직접 flash 한다(반환값 없음).
            utils_settings.settings_pi_mod(form_settings_misc)
        if form_name == "InitPigpiod":
            cmd = "echo \" $(</proc/sys/kernel/hostname): " \
                  "$(sudo systemctl start pigpiod && echo OK)\""
            cmd_output(cmd)
        if form_name == "FinalPigpiod":
            cmd = "echo \" $(</proc/sys/kernel/hostname): " \
                  "$(sudo systemctl stop pigpiod && echo OK)\""
            cmd_output(cmd)
        if form_name == "RestartPigpiod":
            cmd = "echo \" $(</proc/sys/kernel/hostname): " \
                  "$(sudo systemctl restart pigpiod && echo OK)\""
            cmd_output(cmd)

        for each_error in messages["error"]:
            flash(each_error, "error")
        for each_warn in messages["warning"]:
            flash(each_warn, "warning")
        for each_info in messages["info"]:
            flash(each_info, "info")
        for each_success in messages["success"]:
            flash(each_success, "success")

        return redirect(url_for('routes_settings.settings_pi'))

    return render_template('settings/pi.html',
                           form_settings_pi=form_settings_misc,
                           sudo=utils_general.sudo_present(),
                           pi_settings=pi_settings,
                           pigpiod_state=pigpiod_state,
                           pigpiod_sample_rate=pigpiod_state,
                           pi_gpio_daemon_running=pi_gpio_daemon_running)


@blueprint.route('/settings/diagnostic', methods=('GET', 'POST'))
@flask_login.login_required
def settings_diagnostic():
    """Display diagnostic settings."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    form_settings_general = forms_settings.SettingsDiagnostic()

    if request.method == 'POST':
        if not utils_general.user_has_permission('edit_settings'):
            return redirect(url_for('routes_general.home'))

        if form_settings_general.validate_on_submit():
            utils_settings.settings_diagnostic_mod(form_settings_general)
        else:
            utils_general.flash_form_errors(form_settings_general)
        return redirect(url_for('routes_settings.settings_diagnostic'))

    return render_template('settings/diagnostic.html',
                           form_settings_diagnostic=form_settings_general)


@blueprint.route('/settings/api_key', methods=('GET', 'POST'))
@flask_login.login_required
def settings_api_key():
    """Display API Key management settings."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    # id 를 2차 키로: p6_20 직후에는 모든 행의 position_y 가 0 이라 그것만으로는
    # 순서가 매 조회마다 달라질 수 있다.
    api_keys = APIKey.query.order_by(APIKey.position_y, APIKey.id).all()
    form_add = forms_settings.APIKeyAdd()

    # 목록에는 "쓰이는 곳이 있는가"만 필요하다. 어디에 쓰이는지는 드로어를 열 때
    # 상세 라우트가 계산한다 — 키 하나당 Input/Output/Function/AI 를 전부 훑는
    # 조회라, 목록에서 전 키를 돌면 그만큼 비싸진다.
    usage_map = {
        key.unique_id: bool(utils_settings.get_api_key_usage(key.key))
        for key in api_keys}

    misc = Misc.query.first()

    return render_template('settings/api_key.html',
                           api_keys=api_keys,
                           usage_map=usage_map,
                           form_add=form_add,
                           misc=misc)


@blueprint.route('/settings/api_key/detail/<string:unique_id>', methods=['GET'])
@flask_login.login_required
def settings_api_key_detail(unique_id):
    """Render one key's edit form for the API-key page drawer.

    Served on demand so the list page never carries every stored credential in
    its HTML — the previous layout rendered `value="{{ key.key }}"` for every
    key, handing all of them to anyone who could open the page or view source.
    """
    if not utils_general.user_has_permission('view_settings'):
        return '', 403

    api_key = APIKey.query.filter(APIKey.unique_id == unique_id).first()
    if not api_key:
        return '', 404

    return render_template('settings/api_key_detail.html',
                           key=api_key,
                           usage=utils_settings.get_api_key_usage(api_key.key),
                           form_mod=forms_settings.APIKeyMod())


@blueprint.route('/settings/api_key/save_order', methods=['POST'])
@flask_login.login_required
def settings_api_key_save_order():
    """Save the drag order of the API-key cards."""
    if not utils_general.user_has_permission('edit_settings'):
        return '', 403
    _save_card_order(APIKey, request.get_json())
    return "success"


@blueprint.route('/settings/api_key_submit', methods=['POST'])
@flask_login.login_required
def settings_api_key_submit():
    """Submit form for API Key management page"""
    messages = {
        "success": [], "info": [], "warning": [], "error": []
    }
    key_id = None

    if not utils_general.user_has_permission('edit_settings'):
        messages["error"].append("Your permissions do not allow this action")

    form_add = forms_settings.APIKeyAdd()
    form_mod = forms_settings.APIKeyMod()

    if not messages["error"]:
        if form_add.api_key_add_submit.data:
            messages = utils_settings.api_key_add(form_add)
        elif form_mod.api_key_mod_submit.data:
            messages = utils_settings.api_key_mod(form_mod)
            key_id = form_mod.api_key_id.data
        elif form_mod.api_key_delete.data:
            key_id = form_mod.api_key_id.data
            messages = utils_settings.api_key_del(form_mod)

    return jsonify(data={
        'key_id': key_id,
        'messages': messages
    })


@blueprint.route('/api/api_keys', methods=['GET'])
@flask_login.login_required
def api_keys_list():
    """Return all API keys as JSON for intelligent matching."""
    if not utils_general.user_has_permission('view_settings', silent=True):
        return jsonify([]), 403

    api_keys = APIKey.query.all()
    keys_list = []
    for key in api_keys:
        keys_list.append({
            'unique_id': key.unique_id,
            'name': key.name,
            'provider': key.provider,
            'key': key.key,
            'tag': key.tag,
            'description': key.description
        })
    return jsonify(keys_list)


@blueprint.route('/api/api_key/<unique_id>', methods=['GET'])
@flask_login.login_required
def api_key_resolve(unique_id):
    """Resolve a single stored API key's value on demand for picker UIs.

    Fetched one key at a time (only the key the user actually selects),
    instead of the page embedding every stored key's plaintext up front.

    Gated on edit permission to match the picker's own gate in
    routes_static.inject_variables — a read-only role never needs a
    credential's plaintext.
    """
    if not (utils_general.user_has_permission('edit_settings', silent=True)
            or utils_general.user_has_permission('edit_controllers', silent=True)):
        return jsonify({"status": "error", "message": "Permission denied"}), 403

    key_obj = APIKey.query.filter_by(unique_id=unique_id).first()
    if not key_obj:
        return jsonify({"status": "error", "message": "Not found"}), 404

    return jsonify({"status": "success", "key": key_obj.key})


@blueprint.route('/change_preferences', methods=('POST',))
@flask_login.login_required
def change_preferences():
    """Handle user preference changes (theme/language)."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    form_prefs = forms_settings.UserPreferences()
    if form_prefs.validate_on_submit() and form_prefs.user_preferences_save.data:
        utils_settings.change_preferences(form_prefs)

    # Redirect back to the page that opened the modal, or home
    return redirect(request.referrer or url_for('routes_general.home'))


@blueprint.route('/settings/account_self', methods=('POST',))
@flask_login.login_required
def settings_account_self():
    """Self-service account editing (nav-bar 'User Settings' modal) — the
    logged-in user changing their own name/email/password/language. No
    edit_users permission required: scope is inherently limited to the
    caller's own row (see utils_settings.account_self_update)."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    form_account = forms_settings.AccountSelf()
    logout = False
    if form_account.validate_on_submit() and form_account.user_account_save.data:
        # 비밀번호·이메일 변경은 계정 자체를 넘겨줄 수 있는 작업이라, "90일간
        # 유지" 쿠키로 복구된 세션(_fresh=False)에서는 막는다. 언어·시간대 같은
        # 나머지 항목은 그대로 저장된다 — 통째로 막으면 토큰으로 들어온 정상
        # 사용자가 아무것도 못 바꾼다. (utils_general.require_fresh_login 참조)
        new_email = (form_account.email.data or '').strip()
        sensitive = bool(form_account.password_new.data) or (
            new_email and new_email != (flask_login.current_user.email or ''))
        if sensitive and not utils_general.require_fresh_login(
                'account_self:password/email'):
            return redirect(request.referrer or url_for('routes_general.home'))
        logout = utils_settings.account_self_update(form_account)
    else:
        utils_general.flash_form_errors(form_account)

    if logout:
        return redirect(url_for('routes_authentication.logout'))
    return redirect(request.referrer or url_for('routes_general.home'))


# ---------------------------------------------------------------------------
# 사용자 지정 이름 번역 사전 — docs/design/user-string-live-translation.md
#
# 오역을 사용자가 직접 고칠 수 있어야 한다. 번역은 캐시라, 고쳐 두면 그 값이
# 계속 쓰인다(is_locked=True 인 행은 재번역이 덮지 않는다).
# ---------------------------------------------------------------------------

@blueprint.route('/settings/translations', methods=('GET',))
@flask_login.login_required
def settings_translations():
    """번역 사전 목록."""
    if not utils_general.user_has_permission('view_settings'):
        return redirect(url_for('routes_general.home'))

    from aot.aot_flask.extensions import db
    from aot.ai.services import user_string_translator as ust
    from aot.databases.models.user_string_translation import (
        STATUS_DONE, STATUS_PENDING, UserStringTranslation)
    from flask_babel import get_locale

    lang = request.args.get('lang') or str(get_locale())
    status = request.args.get('status') or 'all'

    query = UserStringTranslation.query.filter_by(target_lang=lang)
    if status != 'all':
        query = query.filter_by(status=status)

    rows = query.order_by(UserStringTranslation.status,
                          UserStringTranslation.source_text).limit(1000).all()

    # 어떤 언어에 번역이 쌓여 있는지 — 언어 선택 탭용.
    langs = [r[0] for r in db.session.query(
        UserStringTranslation.target_lang).distinct().all()]
    if lang not in langs:
        langs.append(lang)

    counts = {
        'total': UserStringTranslation.query.filter_by(target_lang=lang).count(),
        'done': UserStringTranslation.query.filter_by(
            target_lang=lang, status=STATUS_DONE).count(),
        'pending': UserStringTranslation.query.filter_by(
            target_lang=lang, status=STATUS_PENDING).count(),
    }

    return render_template('settings/translations.html',
                           rows=rows,
                           lang=lang,
                           langs=sorted(langs),
                           status=status,
                           counts=counts,
                           enabled=ust.is_enabled(),
                           can_auto=ust.can_auto_translate())


@blueprint.route('/settings/translations/save', methods=['POST'])
@flask_login.login_required
def settings_translations_save():
    """번역 한 건을 사람이 고쳐 넣는다 — 이후 재번역이 덮지 않는다."""
    if not utils_general.user_has_permission('edit_settings'):
        return jsonify({'error': 'permission denied'}), 403

    from aot.aot_flask.extensions import db
    from aot.databases.models.user_string_translation import (
        STATUS_DONE, UserStringTranslation)

    data = request.get_json(silent=True) or {}
    row_id = data.get('id')
    text = (data.get('translated_text') or '').strip()

    row = UserStringTranslation.query.filter_by(id=row_id).first()
    if not row:
        return jsonify({'error': 'not found'}), 404

    row.translated_text = text or None
    row.status = STATUS_DONE if text else 'pending'
    row.is_locked = bool(text)
    row.fail_count = 0
    db.session.commit()

    return jsonify({'ok': True, 'id': row.id, 'status': row.status,
                    'is_locked': row.is_locked})


@blueprint.route('/settings/translations/retranslate', methods=['POST'])
@flask_login.login_required
def settings_translations_retranslate():
    """번역을 지우고 다시 번역하게 한다. 잠긴 행은 건드리지 않는다."""
    if not utils_general.user_has_permission('edit_settings'):
        return jsonify({'error': 'permission denied'}), 403

    from aot.aot_flask.extensions import db
    from aot.databases.models.user_string_translation import (
        STATUS_PENDING, UserStringTranslation)

    data = request.get_json(silent=True) or {}
    row_id = data.get('id')

    query = UserStringTranslation.query.filter_by(is_locked=False)
    if row_id:
        query = query.filter_by(id=row_id)
    else:
        lang = data.get('lang')
        if not lang:
            return jsonify({'error': 'lang or id required'}), 400
        query = query.filter_by(target_lang=lang)

    count = 0
    for row in query.all():
        row.translated_text = None
        row.status = STATUS_PENDING
        row.fail_count = 0
        count += 1
    db.session.commit()

    return jsonify({'ok': True, 'reset': count})


@blueprint.route('/settings/translations/sync', methods=['POST'])
@flask_login.login_required
def settings_translations_sync():
    """DB 의 사용자 문자열을 훑어 미등록분을 큐에 넣고, 한 배치를 바로 번역한다.

    주기 잡을 기다리지 않고 지금 채워 보고 싶을 때 쓴다.
    """
    if not utils_general.user_has_permission('edit_settings'):
        return jsonify({'error': 'permission denied'}), 403

    from aot.ai.services import user_string_translator as ust

    data = request.get_json(silent=True) or {}
    lang = data.get('lang')
    if not lang:
        return jsonify({'error': 'lang required'}), 400

    added = ust.sync_sources(lang)
    result = ust.run_batch(target_lang=lang)
    return jsonify({'ok': True, 'queued': added,
                    'translated': result.get('translated', 0),
                    'remaining': result.get('remaining', 0),
                    'reason': result.get('reason')})
