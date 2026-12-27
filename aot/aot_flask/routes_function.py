# coding=utf-8
"""collection of Function endpoints."""
import json
import logging

import flask_login
from aot.functions.schema_sync import (
    read_ns, write_ns,
    read_ns_channels, write_ns_channels,
    get_namespace_schema, set_namespace_schema,
    ConflictError
)
from flask import (current_app, jsonify, redirect, render_template, request,
                   url_for, flash)
from flask_babel import gettext as _
from flask.blueprints import Blueprint
from sqlalchemy import and_, or_

from aot.config import INSTALL_DIRECTORY, CONDITIONAL_CONDITIONS, FUNCTION_INFO, FUNCTIONS, SUN_EVENTS

def _load_map_overlays_from_db(map_uuid):
    collection = {"type": "FeatureCollection", "features": []}
    if not map_uuid:
        return collection
    try:
        db_overlays = GeoShape.query.filter_by(geo_id=map_uuid).all()
        feats = []
        for ov in db_overlays:
            if not ov or not ov.feature:
                continue
            feat = ov.feature
            props = feat.get('properties', {}) or {}
            # Inject hierarchy metadata
            if 'level_id' not in props:
                props['level_id'] = ov.level_id
            if 'channel_id' not in props:
                props['channel_id'] = ov.channel_id
            feat['properties'] = props
            feats.append(feat)

        if feats:
            collection['features'] = feats
    except Exception:
        pass
    return collection
from aot.config_devices_units import MEASUREMENTS
from aot.databases.models import (PID, Actions, Camera, Conditional,
                                     ConditionalConditions, Conversion,
                                     CustomController, DeviceMeasurements,
                                     DisplayOrder, Function, FunctionChannel,
                                     Input, GeoMap, GeoShape, GeoFacility, Measurement, Method, Misc,
                                     NoteTags, Output, OutputChannel, Trigger,
                                     Unit, User)
from aot.services.tab_service import TabService
from aot.aot_client import DaemonControl
from aot.aot_flask.access import scope
from aot.aot_flask.extensions import db
from aot.aot_flask.forms import (forms_action, forms_conditional,
                                       forms_custom_controller, forms_function,
                                       forms_pid, forms_trigger)
from aot.aot_flask.utils import (utils_action, utils_conditional,
                                       utils_controller, utils_device_catalog,
                                       utils_function, utils_function_status,
                                       utils_general, utils_http, utils_pid,
                                       utils_trigger)
from aot.space.device_membership import map_for_device
from aot.aot_flask.utils.utils_general import generate_form_action_list
from aot.aot_flask.utils.utils_misc import determine_controller_type
from aot.utils.actions import parse_action_information
from aot.utils.functions import device_module_names
from aot.utils.functions import parse_function_information
from aot.utils import sequence_schedule
from aot.utils.sequence_warnings import sequence_schedule_day_warnings
from aot.utils.weekly_schedule import (
    apply_shared_window, from_legacy, parse_schedule, to_legacy,
    validate as validate_schedule
)
from aot.utils.inputs import parse_input_information
from aot.utils.outputs import output_types, parse_output_information
from aot.utils.timekit import tz_of
from aot.utils.solar import is_daytime, next_sun_event, sun_times
from aot.utils.system_pi import (
    add_custom_measurements, add_custom_units, csv_to_list_of_str,
    parse_custom_option_values,
    parse_custom_option_values_function_channels_json)

logger = logging.getLogger('aot.aot_flask.routes_function')

blueprint = Blueprint('routes_function',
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
def inject_sun_helpers():
    """태양 조건(sun_state·sun_event_countdown) UI 보조.

    조건 편집 화면에서 "지금 이 위치가 주간인가, 다음 이벤트는 언제인가"를 바로
    보여준다. 위치는 조건이 속한 Conditional 을 그대로 상속하므로 별도 설정이 없다.
    """
    def sun_condition_preview(condition):
        try:
            target_id = getattr(condition, 'conditional_id', None)
            times = sun_times(target_id=target_id)
            if times is None:
                return None
            location_tz = tz_of(target_id)

            def _fmt(dt):
                return dt.astimezone(location_tz).strftime("%Y-%m-%d %H:%M") if dt else '—'

            daytime = is_daytime(
                target_id=target_id,
                start_offset_minutes=getattr(condition, 'sun_offset_start_minutes', 0) or 0,
                end_offset_minutes=getattr(condition, 'sun_offset_end_minutes', 0) or 0)

            event = next_sun_event(
                getattr(condition, 'sun_event', None) or 'sunset',
                target_id=target_id,
                time_offset_minutes=getattr(condition, 'sun_offset_start_minutes', 0) or 0)

            return {
                'sunrise': _fmt(times.sunrise),
                'sunset': _fmt(times.sunset),
                'state': _('Daytime') if daytime else _('Nighttime'),
                'next_event': _fmt(event),
                'tz': str(location_tz),
            }
        except Exception:
            logger.exception("태양 조건 미리보기 계산 실패")
            return None

    return {
        'sun_events': SUN_EVENTS,
        'sun_condition_preview': sun_condition_preview,
    }


@blueprint.route('/function_save_order', methods=['POST'])
@flask_login.login_required
def function_save_order():
    # Reachable from the dashboard sequence widget (drag to reorder), not just
    # the options page — gate it like every other sequence-editing endpoint.
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({'status': 'error', 'message': 'Permission denied'}), 403
    try:
        data = request.get_json()
        function_id = data.get('function_id')
        order_map = data.get('order')  # {action_id: y_pos, ...}
        
        if not function_id or order_map is None:
            return jsonify({'status': 'error', 'message': 'Missing data'}), 400

        # Update each action
        for action_unique_id, y_pos in order_map.items():
            action = Actions.query.filter_by(unique_id=action_unique_id).first()
            if action:
                try:
                    opts = json.loads(action.custom_options) if action.custom_options else {}
                except Exception:
                    opts = {}
                
                opts['gridstack_y'] = int(y_pos)
                action.custom_options = json.dumps(opts)
        
        db.session.commit()

        # Notify the running controller so it picks up the new action order
        # immediately (updates all_actions_cache for the next status poll).
        try:
            from aot.aot_client import DaemonControl
            DaemonControl().refresh_daemon_trigger_settings(function_id)
        except Exception as e_refresh:
            logger.warning(f"Could not refresh daemon after order save: {e_refresh}")

        return jsonify({'status': 'success'})
    except Exception as e:
        logger.error(f"Error saving function order: {e}")
        return jsonify({'status': 'error', 'message': str(e)}), 500


@blueprint.route('/function_submit', methods=['POST'])
@flask_login.login_required
def page_function_submit():
    """Submit form for Data page"""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }
    page_refresh = False
    action_id = None
    condition_id = None
    function_id = None
    dep_unmet = ''
    dep_name = ''
    dep_list = []
    dep_message = ''

    if not utils_general.user_has_permission('edit_controllers'):
        messages["error"].append("Your permissions do not allow this action")

    form_actions = forms_action.Actions()
    form_add_function = forms_function.FunctionAdd()
    form_conditional = forms_conditional.Conditional()
    form_conditional_conditions = forms_conditional.ConditionalConditions()
    form_function = forms_custom_controller.CustomController()
    form_function_base = forms_function.FunctionMod()
    form_mod_pid_base = forms_pid.PIDModBase()
    form_mod_pid_output_raise = forms_pid.PIDModRelayRaise()
    form_mod_pid_output_lower = forms_pid.PIDModRelayLower()
    form_mod_pid_pwm_raise = forms_pid.PIDModPWMRaise()
    form_mod_pid_pwm_lower = forms_pid.PIDModPWMLower()
    form_mod_pid_value_raise = forms_pid.PIDModValueRaise()
    form_mod_pid_value_lower = forms_pid.PIDModValueLower()
    form_mod_pid_volume_raise = forms_pid.PIDModVolumeRaise()
    form_mod_pid_volume_lower = forms_pid.PIDModVolumeLower()
    form_trigger = forms_trigger.Trigger()

    if not messages["error"]:
        if form_add_function.function_add.data:
            # Get current tab_id from request
            tab_id = request.args.get('tab_id', None)
            if not tab_id:
                # 화면(`page_function`)은 스코프로 걸러진 탭을 보여준다. 제출의 기본값도
                # 같은 기준이어야 한다 — 전역 position 0 을 쓰면 사용자가 보고 있던
                # 탭이 아닌 남의 탭이 대상이 되어, 조작할 수 없다며 거부된다.
                current_tab = (TabService.default_visible_tab('function') or
                               TabService.get_default_tab('function'))
                tab_id = current_tab.unique_id if current_tab else None
            
            (messages,
             dep_name,
             dep_list,
             dep_message,
             function_id) = utils_function.function_add(
                form_add_function, tab_id)
            if dep_list:
                dep_unmet = form_add_function.function_type.data
                # 하위 Input/Output 의 의존성이면 설치 대상은 그 하위 모듈이다.
                from aot.utils.device_blueprint import first_unmet_member_dependency
                _bp = (parse_function_information().get(dep_unmet) or {}).get('device_blueprint')
                _member = first_unmet_member_dependency(_bp) if _bp else None
                from aot.aot_flask.utils.utils_general import return_dependencies
                if _member and not return_dependencies(dep_unmet)[0]:
                    dep_unmet = _member[0]
        else:
            function_id = form_function_base.function_id.data
            controller_type = determine_controller_type(function_id)
            if form_function_base.function_mod.data:
                if controller_type == "Conditional":
                    messages = utils_conditional.conditional_mod(
                        form_conditional)
                    if not messages["error"]:
                        utils_function.update_location_marker(function_id, request.form)
                        page_refresh = True
                elif controller_type == "PID":
                    messages, page_refresh = utils_pid.pid_mod(
                        form_mod_pid_base,
                        form_mod_pid_pwm_raise,
                        form_mod_pid_pwm_lower,
                        form_mod_pid_output_raise,
                        form_mod_pid_output_lower,
                        form_mod_pid_value_raise,
                        form_mod_pid_value_lower,
                        form_mod_pid_volume_raise,
                        form_mod_pid_volume_lower)
                elif controller_type == "Trigger":
                    messages, page_refresh = utils_trigger.trigger_mod(form_trigger)
                    if not messages["error"]:
                        utils_function.update_location_marker(function_id, request.form)
                        page_refresh = True
                elif controller_type == "Function":
                    messages, page_refresh = utils_function.function_mod(form_function_base)
                elif controller_type == "Function_Custom":
                    messages, page_refresh = utils_controller.controller_mod(
                        form_function, request.form)
                    if not messages["error"]:
                        utils_function.update_location_marker(function_id, request.form)
                        page_refresh = True
            elif form_function_base.function_duplicate.data:
                messages, function_id = utils_function.function_duplicate(form_function_base)
            elif form_function_base.function_delete.data:
                if controller_type == "Conditional":
                    messages = utils_conditional.conditional_del(function_id)
                elif controller_type == "PID":
                    messages = utils_pid.pid_del(function_id)
                elif controller_type == "Trigger":
                    messages = utils_trigger.trigger_del(function_id)
                elif controller_type == "Function":
                    messages = utils_function.function_del(function_id)
                elif controller_type == "Function_Custom":
                    messages = utils_controller.controller_del(function_id)
            elif form_function_base.function_activate.data:
                if controller_type == "Conditional":
                    messages = utils_conditional.conditional_activate(
                        function_id)
                elif controller_type == "PID":
                    messages = utils_pid.pid_activate(function_id)
                elif controller_type == "Trigger":
                    messages = utils_trigger.trigger_activate(function_id)
                elif controller_type == "Function_Custom":
                    messages = utils_controller.controller_activate(
                        function_id)
            elif form_function_base.function_deactivate.data:
                if controller_type == "Conditional":
                    messages = utils_conditional.conditional_deactivate(
                        function_id)
                elif controller_type == "PID":
                    messages = utils_pid.pid_deactivate(function_id)
                elif controller_type == "Trigger":
                    messages = utils_trigger.trigger_deactivate(function_id)
                elif controller_type == "Function_Custom":
                    messages = utils_controller.controller_deactivate(
                        function_id)
            elif form_function_base.execute_all_actions.data:
                if controller_type == "Conditional":
                    messages = utils_function.action_execute_all(
                        form_conditional)
                elif controller_type == "Trigger":
                    messages = utils_function.action_execute_all(
                        form_conditional)
                elif controller_type == "Function":
                    messages = utils_function.action_execute_all(
                        form_conditional)

            # PID
            elif form_mod_pid_base.pid_hold.data:
                messages = utils_pid.pid_manipulate(
                    form_mod_pid_base.function_id.data, 'Hold')
            elif form_mod_pid_base.pid_pause.data:
                messages = utils_pid.pid_manipulate(
                    form_mod_pid_base.function_id.data, 'Pause')
            elif form_mod_pid_base.pid_resume.data:
                messages = utils_pid.pid_manipulate(
                    form_mod_pid_base.function_id.data, 'Resume')

            # Actions
            elif form_actions.add_action.data:
                (messages,
                 dep_name,
                 dep_list,
                 action_id,
                 page_refresh,
                 dep_message) = utils_action.action_add(form_actions, request.form)
                if dep_list:
                    dep_unmet = form_actions.action_type.data
                function_id = form_actions.device_id.data
            elif form_actions.save_action.data:
                messages = utils_action.action_mod(
                    form_actions, request.form)
                function_id = form_actions.device_id.data
            elif form_actions.delete_action.data:
                messages = utils_action.action_del(form_actions)
                page_refresh = True
                function_id = form_actions.device_id.data
                action_id = form_actions.action_id.data

            # Conditions
            elif form_conditional.add_condition.data:
                (messages,
                 condition_id) = utils_conditional.conditional_condition_add(
                    form_conditional)
                page_refresh = True
                function_id = form_conditional.function_id.data
            elif form_conditional_conditions.save_condition.data:
                messages = utils_conditional.conditional_condition_mod(
                    form_conditional_conditions)
            elif form_conditional_conditions.delete_condition.data:
                messages = utils_conditional.conditional_condition_del(
                    form_conditional_conditions)
                page_refresh = True
                condition_id = form_conditional_conditions.conditional_condition_id.data
                function_id = form_conditional_conditions.conditional_id.data

            # Custom action
            else:
                custom_button = False
                for key in request.form.keys():
                    if key.startswith('custom_button_'):
                        custom_button = True
                        break
                if custom_button:
                    messages = utils_general.custom_command(
                        "Function_Custom",
                        parse_function_information(),
                        form_function.function_id.data,
                        request.form)
                else:
                    messages["error"].append("Unknown function directive")

    # Force screen refresh if location/marker fields are included
    marker_keys = ['latitude', 'longitude', 'marker_icon', 'marker_color', 'marker_size']
    if any(k in request.form for k in marker_keys):
        page_refresh = True

    return jsonify(data={
        'action_id': action_id,
        'condition_id': condition_id,
        'function_id': function_id,
        'dep_name': dep_name,
        'dep_list': dep_list,
        'dep_unmet': dep_unmet,
        'dep_message': dep_message,
        'messages': messages,
        "page_refresh": page_refresh
    })


@blueprint.route('/save_function_layout', methods=['POST'])
def save_function_layout():
    """Save positions of functions."""
    if not utils_general.user_has_permission('edit_controllers'):
        return redirect(url_for('routes_general.home'))
    data = request.get_json()
    # Sort by reported y, then re-rank to sequential ints to eliminate ties
    # across the 5 controller tables (Conditional/PID/Trigger/Function/CustomController).
    items = [d for d in data if 'id' in d and 'y' in d]
    items.sort(key=lambda d: (d['y'], d['id']))
    for rank, each_function in enumerate(items):
        controller_type = determine_controller_type(each_function['id'])

        if controller_type == "Conditional":
            mod_device = Conditional.query.filter(
                Conditional.unique_id == each_function['id']).first()
        elif controller_type == "PID":
            mod_device = PID.query.filter(
                PID.unique_id == each_function['id']).first()
        elif controller_type == "Trigger":
            mod_device = Trigger.query.filter(
                Trigger.unique_id == each_function['id']).first()
        elif controller_type == "Function":
            mod_device = Function.query.filter(
                Function.unique_id == each_function['id']).first()
        elif controller_type == "Function_Custom":
            mod_device = CustomController.query.filter(
                CustomController.unique_id == each_function['id']).first()
        else:
            logger.info("Could not find controller with ID {}".format(
                each_function['id']))
            continue
        if mod_device:
            mod_device.position_y = rank
    db.session.commit()
    return "success"


# ---------------------------
# Generic namespaced config API (controller + channels)
# ---------------------------

@blueprint.route('/aot/config/<controller_id>/<ns>', methods=['GET'])
@flask_login.login_required
def api_get_namespace_schema(controller_id, ns):
    """Return combined schema for a namespace: {'cfg_rev', 'global', 'channels'}."""
    try:
        schema = get_namespace_schema(controller_id, ns)
        return jsonify(schema), 200
    except Exception as e:
        logger.exception(f"[config:get] controller_id={controller_id}, ns={ns}, err={e}")
        return jsonify({"error": "internal_error"}), 500


@blueprint.route('/aot/config/<controller_id>/<ns>', methods=['POST'])
@flask_login.login_required
def api_set_namespace_schema(controller_id, ns):
    """Save global(+channels) atomically with optimistic lock on cfg_rev."""
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({"error": "permission_denied"}), 403
    # 그룹 스코프 — 함수는 자기 탭으로 판정한다(함수 수정 경로와 같은 판정).
    if not scope.can_operate_device(controller_id):
        return jsonify({"error": "group_scope_denied",
                        "message": scope.deny_message()}), 403
    data = request.get_json(force=True, silent=True) or {}
    try:
        expect_rev = data.get("cfg_rev", None)
        global_payload = data.get("global", {}) or {}
        channels_payload = data.get("channels", None)  # may be None

        new_rev = set_namespace_schema(
            controller_id=controller_id,
            ns=ns,
            global_payload=global_payload,
            channels_payload=channels_payload,
            expect_rev=expect_rev
        )
        schema = get_namespace_schema(controller_id, ns)
        return jsonify(schema), 200
    except ConflictError:
        return jsonify({"error": "cfg_rev_conflict"}), 409
    except Exception as e:
        logger.exception(f"[config:set] controller_id={controller_id}, ns={ns}, err={e}")
        return jsonify({"error": "internal_error"}), 500


@blueprint.route('/aot/config/<controller_id>/<ns>', methods=['PATCH'])
@flask_login.login_required
def api_patch_namespace_global(controller_id, ns):
    """Patch only the global(controller-level) payload for a namespace."""
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({"error": "permission_denied"}), 403
    # 그룹 스코프 — 함수는 자기 탭으로 판정한다(함수 수정 경로와 같은 판정).
    if not scope.can_operate_device(controller_id):
        return jsonify({"error": "group_scope_denied",
                        "message": scope.deny_message()}), 403
    payload = request.get_json(force=True, silent=True) or {}
    try:
        expect_rev = payload.pop("cfg_rev", None)
        current = read_ns(controller_id, ns)
        # merge incoming keys into current, excluding None that are not intended deletions
        for k, v in list(payload.items()):
            if k == "cfg_rev":
                continue
            current[k] = v
        new_rev = write_ns(controller_id, ns, current, expect_rev=expect_rev)
        schema = get_namespace_schema(controller_id, ns)
        return jsonify(schema), 200
    except ConflictError:
        return jsonify({"error": "cfg_rev_conflict"}), 409
    except Exception as e:
        logger.exception(f"[config:patch-global] controller_id={controller_id}, ns={ns}, err={e}")
        return jsonify({"error": "internal_error"}), 500


@blueprint.route('/aot/config/<controller_id>/<ns>/channels', methods=['POST'])
@flask_login.login_required
def api_set_namespace_channels(controller_id, ns):
    """Save only channel-level payloads for a namespace."""
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({"error": "permission_denied"}), 403
    # 그룹 스코프 — 함수는 자기 탭으로 판정한다(함수 수정 경로와 같은 판정).
    if not scope.can_operate_device(controller_id):
        return jsonify({"error": "group_scope_denied",
                        "message": scope.deny_message()}), 403
    data = request.get_json(force=True, silent=True) or {}
    try:
        items = data.get("channels", [])
        write_ns_channels(controller_id, ns, items)
        chans = read_ns_channels(controller_id, ns)
        return jsonify({"channels": chans}), 200
    except Exception as e:
        logger.exception(f"[config:set-channels] controller_id={controller_id}, ns={ns}, err={e}")
        return jsonify({"error": "internal_error"}), 500


@blueprint.route('/aot/config/<controller_id>/<ns>/rev', methods=['GET'])
@flask_login.login_required
def api_get_namespace_rev(controller_id, ns):
    """Lightweight rev endpoint for widgets to poll."""
    try:
        glob = read_ns(controller_id, ns)
        return jsonify({"cfg_rev": int(glob.get("cfg_rev", 0) or 0)}), 200
    except Exception as e:
        logger.exception(f"[config:get-rev] controller_id={controller_id}, ns={ns}, err={e}")
        return jsonify({"error": "internal_error"}), 500


@blueprint.route('/function', methods=('GET', 'POST'))
@flask_login.login_required
def page_function():
    """Display Function page options."""
    # 카메라 설정의 "트리거로 쓰기" 링크 — 카메라 이벤트 트리거 설정 줄이 이 카메라를 미리 고른다
    _pre = request.args.get('prefill_camera')
    if _pre:
        from aot.databases.models import Camera as _Cam
        from flask import session as _sess
        if _Cam.query.filter(_Cam.unique_id == _pre, _Cam.library == 'vigi').first():
            _sess['camera_event_prefill'] = _pre
    function_type = request.args.get('function_type', None)
    function_id = request.args.get('function_id', None)
    action_id = request.args.get('action_id', None)
    condition_id = request.args.get('condition_id', None)

    # ===== TAB SYSTEM INTEGRATION =====
    tab_id = request.args.get('tab_id', None)
    # 조작할 수 없는 탭은 목록에서 뺀다(그룹 스코프).
    # ⚠ 정보 격리가 아니다 — 그 장치들의 값은 대시보드·지도로 여전히 보인다.
    tabs = TabService.visible_tabs_for_page('function')

    if tab_id:
        current_tab = TabService.get_tab_by_id(tab_id)
        # URL 로 스코프 밖 탭을 직접 지정하면 보이는 탭으로 되돌린다 — 여기서
        # 그대로 열면 목록에 없는 탭이 열려 있는 모순된 화면이 된다.
        if not current_tab or current_tab not in tabs:
            current_tab = TabService.default_visible_tab('function')
    else:
        current_tab = TabService.default_visible_tab('function')

    if not current_tab:
        # Fallback: Tab 테이블이 비어있는 경우
        logger.warning("No default tab found for function page")
        function_dev = Function.query.order_by(Function.position_y, Function.id).all()
    else:
        # Migrate legacy NULL tab_id entries to the default tab (runs only while nulls exist)
        null_models = [Function, Conditional, CustomController, PID, Trigger]
        for model in null_models:
            null_count = model.query.filter(model.tab_id.is_(None)).count()
            if null_count:
                default_tab = TabService.get_default_tab('function')
                model.query.filter(model.tab_id.is_(None)).update({'tab_id': default_tab.unique_id})
        db.session.commit()

        function_dev = Function.query.filter(
            Function.tab_id == current_tab.unique_id
        ).order_by(Function.position_y, Function.id).all()

    each_function = None
    each_action = None
    each_condition = None
    function_page_entry = None
    function_page_options = None
    controller_type = None
    trigger_sequence_options = {}

    if function_type in ['entry', 'options', 'conditions', 'actions'] and function_id != '0':
        controller_type = determine_controller_type(function_id)
        if not controller_type:
            flash(_("Function not found or deleted."), "error")
            return redirect(url_for('.page_function'))

        # 장치 모듈은 접속정보까지 보여 주므로, 조작할 수 없는 장치는 없는 항목과 같은 답을
        # 준다. 일반 Function·Conditional 등은 이 판정 밖이다(그대로).
        if controller_type == "Function_Custom":
            from aot.aot_flask.access import scope as _scope
            from aot.utils.functions import device_module_names as _dev_names
            _row = CustomController.query.filter(
                CustomController.unique_id == function_id).first()
            if (_row is not None and _row.device in _dev_names()
                    and not _scope.can_operate_device(function_id)):
                flash(_("Function not found or deleted."), "error")
                return redirect(url_for('.page_function'))

        if controller_type == "Conditional":
            each_function = Conditional.query.filter(
                Conditional.unique_id == function_id).first()
            function_page_entry = 'pages/function_options/conditional_entry.html'
            function_page_options = 'pages/function_options/conditional_options.html'
        elif controller_type == "PID":
            each_function = PID.query.filter(
                PID.unique_id == function_id).first()
            function_page_entry = 'pages/function_options/pid_entry.html'
            function_page_options = 'pages/function_options/pid_options.html'
        elif controller_type == "Trigger":
            each_function = Trigger.query.filter(
                Trigger.unique_id == function_id).first()
            if each_function and each_function.trigger_type == 'trigger_sequence':
                function_page_entry = 'pages/function_options/trigger_sequence_entry.html'
                function_page_options = 'pages/function_options/trigger_sequence_options.html'
            else:
                function_page_entry = 'pages/function_options/trigger_entry.html'
                function_page_options = 'pages/function_options/trigger_options.html'
        elif controller_type == "Function":
            each_function = Function.query.filter(
                Function.unique_id == function_id).first()
            function_page_entry = 'pages/function_options/function_entry.html'
            function_page_options = 'pages/function_options/function_options.html'
        elif controller_type == "Function_Custom":
            each_function = CustomController.query.filter(
                CustomController.unique_id == function_id).first()
            function_page_entry = 'pages/function_options/custom_function_entry.html'
            function_page_options = 'pages/function_options/custom_function_options.html'

        if function_type == 'actions' and action_id:
            each_action = Actions.query.filter(
                Actions.unique_id == action_id).first()
            if each_action:
                controller_type = determine_controller_type(each_action.function_id)

        if function_type == 'conditions'and  condition_id:
            each_condition = ConditionalConditions.query.filter(
                ConditionalConditions.unique_id == condition_id).first()

    action = Actions.query.all()
    camera = Camera.query.all()

    # 복합장치(Device)는 custom_controller 행이지만 Device 티어에서만 보여야 한다.
    # 같은 행이 Function 목록에도 뜨면 한 장치가 두 곳에서 편집·삭제 가능해진다.
    # 판정 기준은 행이 아니라 그 행의 device 모듈이 is_device 를 선언했는지다.
    _device_modules = device_module_names()

    if not current_tab:
        # Fallback: Tab 테이블이 비어있는 경우
        logger.warning("No default tab found for function page")
        conditional = Conditional.query.all()
        function = CustomController.query.all()
        pid = PID.query.all()
        trigger = Trigger.query.all()
    else:
        conditional = Conditional.query.filter(
            Conditional.tab_id == current_tab.unique_id
        ).all()
        function = CustomController.query.filter(
            CustomController.tab_id == current_tab.unique_id
        ).all()
        pid = PID.query.filter(
            PID.tab_id == current_tab.unique_id
        ).all()
        trigger = Trigger.query.filter(
            Trigger.tab_id == current_tab.unique_id
        ).all()

    if _device_modules:
        function = [f for f in function
                    if getattr(f, 'device', '') not in _device_modules]

    conditional_conditions = ConditionalConditions.query.all()
    # [P1] 과거 이 자리에서 map_config_id 가 없는 Function 마다 지도를 만들고
    # 커밋했다 — /function 페이지를 한 번 여는 것만으로 Function 개수만큼
    # 빈 지도가 생겼다. GET 요청이 DB 를 바꾸는 것 자체가 결함이고, 그렇게
    # 만들어진 지도는 도형이 하나도 없었다(실측 91%). 원칙 4 에 따라 제거.
    # 지도는 사용자가 명시적으로 만들고, 장치는 배치될 때 지도에 속한다.
    function_channel = FunctionChannel.query.all()
    input_dev = Input.query.all()
    measurement = Measurement.query.all()
    method = Method.query.all()
    misc = Misc.query.first()
    tags = NoteTags.query.all()
    output = Output.query.all()
    output_channel = OutputChannel.query.all()

    unit = Unit.query.all()
    user = User.query.all()

    display_order_function = csv_to_list_of_str(
        DisplayOrder.query.first().function)

    form_add_function = forms_function.FunctionAdd()
    form_mod_pid_base = forms_pid.PIDModBase()
    form_mod_pid_output_raise = forms_pid.PIDModRelayRaise()
    form_mod_pid_output_lower = forms_pid.PIDModRelayLower()
    form_mod_pid_pwm_raise = forms_pid.PIDModPWMRaise()
    form_mod_pid_pwm_lower = forms_pid.PIDModPWMLower()
    form_mod_pid_value_raise = forms_pid.PIDModValueRaise()
    form_mod_pid_value_lower = forms_pid.PIDModValueLower()
    form_mod_pid_volume_raise = forms_pid.PIDModVolumeRaise()
    form_mod_pid_volume_lower = forms_pid.PIDModVolumeLower()
    form_function_base = forms_function.FunctionMod()
    form_trigger = forms_trigger.Trigger()
    form_conditional = forms_conditional.Conditional()
    form_conditional_conditions = forms_conditional.ConditionalConditions()
    form_function = forms_custom_controller.CustomController()
    form_actions = forms_action.Actions()

    dict_controllers = parse_function_information()
    dict_actions = parse_action_information()

    # Generate all measurement and units used
    dict_measurements = add_custom_measurements(Measurement.query.all())
    dict_units = add_custom_units(Unit.query.all())

    dict_inputs = parse_input_information()
    dict_outputs = parse_output_information()

    # Generate custom options for ALL functions (not just filtered by tab)
    # Also get all Function entries for completeness
    all_function_dev = Function.query.all()
    custom_options_values_controllers = parse_custom_option_values(
        function, dict_controller=dict_controllers)
    # Safety net: when rendering options for a specific CustomController that
    # is not on the current tab (e.g. refreshModalOptions called without tab_id),
    # ensure its values are always populated so template sections don't disappear.
    if (function_type == 'options' and
            each_function is not None and
            isinstance(each_function, CustomController) and
            each_function.unique_id not in custom_options_values_controllers):
        single_vals = parse_custom_option_values(each_function, dict_controller=dict_controllers)
        custom_options_values_controllers.update(single_vals)
    custom_options_values_function_channels = parse_custom_option_values_function_channels_json(
        function_channel, dict_controller=function, key_name='custom_channel_options')
    
    # Initialize empty dicts for all functions to prevent template KeyError
    for each_func in function:
        if each_func.unique_id not in custom_options_values_function_channels:
            custom_options_values_function_channels[each_func.unique_id] = {}

    custom_options_values_actions = {}
    for each_action_dev in action:
        try:
            custom_options_values_actions[each_action_dev.unique_id] = json.loads(each_action_dev.custom_options)
        except Exception:
            custom_options_values_actions[each_action_dev.unique_id] = {}

    # Sequence Options
    trigger_sequence_options = {}
    if each_function and getattr(each_function, 'trigger_type', '') == 'trigger_sequence':
        try:
            trigger_sequence_options = json.loads(each_function.custom_options)
        except Exception:
            pass

    # Create lists of built-in and custom functions
    choices_functions = []
    for choice_function in FUNCTIONS:
        choices_functions.append({'value': choice_function[0], 'item': choice_function[1]})
    choices_custom_functions = utils_general.choices_custom_functions()
    # Combine function lists
    choices_functions_add = choices_functions + choices_custom_functions
    # Add Sequence
    choices_functions_add.append({'value': 'trigger_sequence', 'item': _('Sequence')})
    # Sort combined list
    choices_functions_add = sorted(choices_functions_add, key=lambda i: i['item'])
    # 목록이 40개를 넘어가 평면 나열로는 훑기 어렵다. 제어·자동화 / 트리거 /
    # 사용자 함수로 묶고 검색 토큰을 붙여 템플릿에 넘긴다.
    choices_functions_grouped = utils_device_catalog.function_add_groups(
        choices_functions_add,
        builtin_values={choice_function[0] for choice_function in FUNCTIONS})

    custom_commands = {}
    _custom_commands_source = list(function)
    # Safety net: include the target function even if it's on a different tab
    if (function_type == 'options' and
            each_function is not None and
            isinstance(each_function, CustomController) and
            not any(f.unique_id == each_function.unique_id for f in _custom_commands_source)):
        _custom_commands_source.append(each_function)
    for choice_function in _custom_commands_source:
        if 'custom_commands' in dict_controllers.get(choice_function.device, {}):
            custom_commands[choice_function.device] = True

    # Generate Action dropdown for use with Inputs
    choices_actions = []
    list_actions_sorted = generate_form_action_list(dict_actions, application=["functions"])
    for name in list_actions_sorted:
        choices_actions.append((name, dict_actions[name]['name']))

    # Generate choices for dropdowns (Cross-tab enabled)
    all_inputs = Input.query.all()
    all_outputs = Output.query.all()
    all_functions = CustomController.query.all()
    all_pids = PID.query.all()
    # select_device 커스텀 옵션이 있는 액션마다 gridstack_action_base.html /
    # Custom_Options.html 이 반복 실행하던 6테이블 전체스캔(N+1)을 없애기 위해
    # 여기서 한 번만 조회해 컨텍스트로 넘긴다. `trigger`는 이 라우트에서 이미
    # 현재 탭으로 필터링된 다른 의미로 쓰이므로 재사용하지 않는다.
    all_triggers = Trigger.query.all()
    all_cameras = Camera.query.all()

    choices_function = utils_general.choices_functions(
        all_functions, dict_units, dict_measurements)
    choices_input = utils_general.choices_inputs(
        all_inputs, dict_units, dict_measurements)
    choices_input_devices = utils_general.choices_input_devices(all_inputs)
    choices_method = utils_general.choices_methods(method)
    choices_output = utils_general.choices_outputs(
        all_outputs, OutputChannel, dict_outputs, dict_units, dict_measurements)
    choices_output_channels = utils_general.choices_outputs_channels(
        all_outputs, output_channel, dict_outputs)
    choices_output_channels_measurements = utils_general.choices_outputs_channels_measurements(
        all_outputs, OutputChannel, dict_outputs, dict_units, dict_measurements)
    choices_pid = utils_general.choices_pids(
        all_pids, dict_units, dict_measurements)
    choices_tag = utils_general.choices_tags(tags)
    choices_measurements_units = utils_general.choices_measurements_units(
        measurement, unit)

    choices_controller_ids = utils_general.choices_controller_ids()

    actions_dict = {
        'conditional': {},
        'trigger': {}
    }
    for each_action_dev in action:
        if (each_action_dev.function_type == 'conditional' and
                each_action_dev.unique_id not in actions_dict['conditional']):
            actions_dict['conditional'][each_action_dev.function_id] = True
        if (each_action_dev.function_type == 'trigger' and
                each_action_dev.unique_id not in actions_dict['trigger']):
            actions_dict['trigger'][each_action_dev.function_id] = True

    conditions_dict = {}
    for each_cond in conditional_conditions:
        if each_cond.unique_id not in conditions_dict:
            conditions_dict[each_cond.conditional_id] = True

    controllers = []
    controllers_all = [('Input', input_dev),
                       ('Conditional', conditional),
                       ('Function', function),
                       ('PID', pid),
                       ('Trigger', trigger)]
    for each_controller in controllers_all:
        for each_cont in each_controller[1]:
            controllers.append((each_controller[0],
                                each_cont.unique_id,
                                each_cont.id,
                                each_cont.name))

    # Create dict of Function names for ALL functions (not just filtered by tab)
    # This is needed because templates may reference functions from other tabs
    names_function = {}
    all_elements = [conditional, pid, trigger, all_function_dev, function]
    for each_element in all_elements:
        for each_func_name in each_element:
            names_function[each_func_name.unique_id] = '[{id}] {name}'.format(
                id=each_func_name.unique_id.split('-')[0], name=each_func_name.name)

    # Calculate sunrise/sunset times if set up properly
    sunrise_set_calc = {}
    for each_trigger in trigger:
        if each_trigger.trigger_type == 'trigger_sunrise_sunset':
            sunrise_set_calc[each_trigger.unique_id] = {}
            if not current_app.config['TESTING']:
                try:
                    # 태양시 커널이 UTC 로 돌려주므로, 표시는 그 위치의 현지 tz 로 변환한다.
                    location_tz = tz_of(each_trigger.unique_id)

                    def _next(kind, date_offset=0, time_offset=0):
                        event = next_sun_event(
                            kind,
                            target_id=each_trigger.unique_id,
                            latitude=None,   # [L2] 위치는 커널이 target_id 의 배치에서 파생
                            longitude=None,
                            date_offset_days=date_offset,
                            time_offset_minutes=time_offset)
                        if event is None:
                            return None
                        return event.astimezone(location_tz).strftime("%Y-%m-%d %H:%M")

                    sunrise_set_calc[each_trigger.unique_id]['sunrise'] = _next("sunrise")
                    sunrise_set_calc[each_trigger.unique_id]['sunset'] = _next("sunset")
                    # 실제로 언제 발화하는지 — 선택한 이벤트에 오프셋까지 적용한 시각.
                    # 예전에는 일출·일몰 양쪽의 오프셋 시각을 나란히 보여줘, 둘 중
                    # 어느 쪽이 이 트리거의 실행 시각인지 사용자가 직접 골라야 했다.
                    sunrise_set_calc[each_trigger.unique_id]['next_fire'] = _next(
                        each_trigger.rise_or_set or 'sunrise',
                        each_trigger.date_offset_days, each_trigger.time_offset_minutes)
                except Exception:
                    logger.exception("일출/일몰 시각 계산 실패")
                    sunrise_set_calc[each_trigger.unique_id]['sunrise'] = "ERROR"
                    sunrise_set_calc[each_trigger.unique_id]['sunset'] = "ERROR"
                    sunrise_set_calc[each_trigger.unique_id]['next_fire'] = "ERROR"

    # Map list (common for function/options)
    map_configs = []
    try:
        # [P3] 모든 지도가 동등하다 — is_device_owned 분기 폐기.
        map_configs = GeoMap.query.all()
    except Exception:
        map_configs = []

    map_config_uuid = ''
    map_overlays = {"type": "FeatureCollection", "features": []}

    if not function_type:
        # Create integrated list to guarantee GridStack order
        # 1. Type tagging for each object
        for item in conditional:
            item._controller_type = 'Conditional'
        for item in pid:
            item._controller_type = 'PID'
        for item in trigger:
            item._controller_type = 'Trigger'
        for item in function_dev:
            item._controller_type = 'Function'
        for item in function:
            item._controller_type = 'Function_Custom'

        # 2. List integration and sorting (position_y priority, unique_id secondary)
        all_functions_sorted = conditional + pid + trigger + function_dev + function
        all_functions_sorted.sort(key=lambda x: (getattr(x, 'position_y', 0) or 0, getattr(x, 'id', 0) or 0))

        return render_template('pages/function.html',
                               function_picker=utils_device_catalog.function_picker_data(
                                   choices_functions_grouped),
                               # ===== TAB PARAMETERS =====
                               tabs=tabs,
                               current_tab=current_tab,
                               # ==========================
                               and_=and_,
                               action=action,
                               actions_dict=actions_dict,
                               camera=camera,
                               choices_actions=choices_actions,
                               choices_controller_ids=choices_controller_ids,
                               choices_custom_functions=choices_custom_functions,
                               choices_function=choices_function,
                               choices_functions=choices_functions,
                               choices_functions_add=choices_functions_add,
                               choices_functions_grouped=choices_functions_grouped,
                               choices_input=choices_input,
                               choices_input_devices=choices_input_devices,
                               choices_measurements_units=choices_measurements_units,
                               choices_method=choices_method,
                               choices_output=choices_output,
                               choices_output_channels=choices_output_channels,
                               choices_output_channels_measurements=choices_output_channels_measurements,
                               choices_pid=choices_pid,
                               choices_tag=choices_tag,
                               conditional_conditions_list=CONDITIONAL_CONDITIONS,
                               conditional=conditional,
                               conditional_conditions=conditional_conditions,
                               conditions_dict=conditions_dict,
                               controllers=controllers,
                               controller_type=controller_type,
                               function=function,
                               function_channel=function_channel,
                               custom_commands=custom_commands,
                               custom_options_values_actions=custom_options_values_actions,
                               custom_options_values_controllers=custom_options_values_controllers,
                               custom_options_values_function_channels=custom_options_values_function_channels,
                               dict_actions=dict_actions,
                               dict_controllers=dict_controllers,
                               dict_inputs=dict_inputs,
                               dict_measurements=dict_measurements,
                               dict_outputs=dict_outputs,
                               dict_units=dict_units,
                               display_order_function=display_order_function,
                               form_conditional=form_conditional,
                               form_conditional_conditions=form_conditional_conditions,
                               form_function=form_function,
                               form_actions=form_actions,
                               form_add_function=form_add_function,
                               form_function_base=form_function_base,
                               form_mod_pid_base=form_mod_pid_base,
                               form_mod_pid_pwm_raise=form_mod_pid_pwm_raise,
                               form_mod_pid_pwm_lower=form_mod_pid_pwm_lower,
                               form_mod_pid_output_raise=form_mod_pid_output_raise,
                               form_mod_pid_output_lower=form_mod_pid_output_lower,
                               form_mod_pid_value_raise=form_mod_pid_value_raise,
                               form_mod_pid_value_lower=form_mod_pid_value_lower,
                               form_mod_pid_volume_raise=form_mod_pid_volume_raise,
                               form_mod_pid_volume_lower=form_mod_pid_volume_lower,
                               form_trigger=form_trigger,
                               function_dev=function_dev,
                               function_info=FUNCTION_INFO,
                               function_types=FUNCTIONS,
                               input=input_dev,
                               method=method,
                               misc=misc,
                               names_function=names_function,
                               output=output,
                               output_types=output_types(),
                               pid=pid,
                               map_configs=map_configs,
                               map_config_uuid=map_config_uuid,
                               map_config_id=map_config_uuid, # Legacy
                               sunrise_set_calc=sunrise_set_calc,
                               table_geomap=GeoMap,
                               table_geofacility=GeoFacility,
                               table_conversion=Conversion,
                               table_device_measurements=DeviceMeasurements,
                               table_camera=Camera,
                               table_conditional=Conditional,
                               table_function=CustomController,
                               table_input=Input,
                               table_output=Output,
                               table_pid=PID,
                               table_trigger=Trigger,
                               all_inputs=all_inputs,
                               all_outputs=all_outputs,
                               all_functions=all_functions,
                               all_pids=all_pids,
                               all_triggers=all_triggers,
                               all_cameras=all_cameras,
                               tags=tags,
                               trigger=trigger,
                               units=MEASUREMENTS,
                               user=user,
                               map_overlays=map_overlays,
                               all_functions_sorted=all_functions_sorted)
    elif function_type == 'entry':
        # [P3] 모든 지도가 동등하다 — is_device_owned 분기 폐기.
        map_configs = GeoMap.query.all()
        map_config_uuid = ''
        map_overlays = {"type": "FeatureCollection", "features": []}
        if each_function and isinstance(each_function, (CustomController, Trigger, Conditional, PID, Function)):
            # [P1] GET 은 지도를 만들지도 저장하지도 않는다. 읽기 요청이
            # DB 를 바꾸던 경로가 빈 지도 91% 의 원인이었다(원칙 4).
            # 배치된 지도가 있으면 그 지도를 읽고, 없으면 빈 상태로 둔다.
            # [P2] 배치된 지도는 마커에서 파생한다 — 장치 행의
            # map_config_id 컬럼은 읽지 않는다(device_membership 이 정본).
            map_config_uuid = map_for_device(each_function.unique_id) or ''
            if map_config_uuid:
                map_overlays = _load_map_overlays_from_db(map_config_uuid)
        return render_template(function_page_entry,
                               and_=and_,
                               action=action,
                               actions_dict=actions_dict,
                               camera=camera,
                               choices_actions=choices_actions,
                               choices_controller_ids=choices_controller_ids,
                               choices_custom_functions=choices_custom_functions,
                               choices_function=choices_function,
                               choices_functions=choices_functions,
                               choices_functions_add=choices_functions_add,
                               choices_functions_grouped=choices_functions_grouped,
                               choices_input=choices_input,
                               choices_input_devices=choices_input_devices,
                               choices_measurements_units=choices_measurements_units,
                               choices_method=choices_method,
                               choices_output=choices_output,
                               choices_output_channels=choices_output_channels,
                               choices_output_channels_measurements=choices_output_channels_measurements,
                               choices_pid=choices_pid,
                               choices_tag=choices_tag,
                               conditional_conditions_list=CONDITIONAL_CONDITIONS,
                               conditional=conditional,
                               conditional_conditions=conditional_conditions,
                               conditions_dict=conditions_dict,
                               controllers=controllers,
                               controller_type=controller_type,
                               function=function,
                               function_channel=function_channel,
                               custom_commands=custom_commands,
                               custom_options_values_actions=custom_options_values_actions,
                               custom_options_values_controllers=custom_options_values_controllers,
                               custom_options_values_function_channels=custom_options_values_function_channels,
                               dict_actions=dict_actions,
                               dict_controllers=dict_controllers,
                               dict_measurements=dict_measurements,
                               dict_outputs=dict_outputs,
                               dict_units=dict_units,
                               display_order_function=display_order_function,
                               each_function=each_function,
                               form_conditional=form_conditional,
                               form_conditional_conditions=form_conditional_conditions,
                               form_function=form_function,
                               form_actions=form_actions,
                               form_add_function=form_add_function,
                               form_function_base=form_function_base,
                               form_mod_pid_base=form_mod_pid_base,
                               form_mod_pid_pwm_raise=form_mod_pid_pwm_raise,
                               form_mod_pid_pwm_lower=form_mod_pid_pwm_lower,
                               form_mod_pid_output_raise=form_mod_pid_output_raise,
                               form_mod_pid_output_lower=form_mod_pid_output_lower,
                               form_mod_pid_value_raise=form_mod_pid_value_raise,
                               form_mod_pid_value_lower=form_mod_pid_value_lower,
                               form_mod_pid_volume_raise=form_mod_pid_volume_raise,
                               form_mod_pid_volume_lower=form_mod_pid_volume_lower,
                               form_trigger=form_trigger,
                               function_dev=function_dev,
                               function_info=FUNCTION_INFO,
                               function_types=FUNCTIONS,
                               input=input_dev,
                               method=method,
                               misc=misc,
                               names_function=names_function,
                               output=output,
                               output_types=output_types(),
                               pid=pid,
                               sunrise_set_calc=sunrise_set_calc,
                               table_conversion=Conversion,
                               table_device_measurements=DeviceMeasurements,
                               table_camera=Camera,
                               table_conditional=Conditional,
                               table_function=CustomController,
                               table_geomap=GeoMap,
                               table_geofacility=GeoFacility,
                               table_input=Input,
                               table_output=Output,
                               table_pid=PID,
                               table_trigger=Trigger,
                               all_inputs=all_inputs,
                               all_outputs=all_outputs,
                               all_functions=all_functions,
                               all_pids=all_pids,
                               all_triggers=all_triggers,
                               all_cameras=all_cameras,
                               tags=tags,
                               trigger=trigger,
                               units=MEASUREMENTS,
                               user=user,
                               tabs=tabs,
                               current_tab=current_tab,
                               map_configs=map_configs,
                               map_config_uuid=map_config_uuid,
                               map_config_id=map_config_uuid,
                               map_overlays=map_overlays)
    elif function_type == 'options':
        # [P3] 모든 지도가 동등하다 — is_device_owned 분기 폐기.
        map_configs = GeoMap.query.all()
        map_config_uuid = ''
        map_overlays = {"type": "FeatureCollection", "features": []}
        if each_function and isinstance(each_function, (CustomController, Trigger, Conditional, PID, Function)):
            # [P1] GET 은 지도를 만들지도 저장하지도 않는다. 읽기 요청이
            # DB 를 바꾸던 경로가 빈 지도 91% 의 원인이었다(원칙 4).
            # 배치된 지도가 있으면 그 지도를 읽고, 없으면 빈 상태로 둔다.
            # [P2] 배치된 지도는 마커에서 파생한다 — 장치 행의
            # map_config_id 컬럼은 읽지 않는다(device_membership 이 정본).
            map_config_uuid = map_for_device(each_function.unique_id) or ''
            if map_config_uuid:
                map_overlays = _load_map_overlays_from_db(map_config_uuid)
        return render_template(function_page_options,
                               and_=and_,
                               action=action,
                               actions_dict=actions_dict,
                               camera=camera,
                               choices_actions=choices_actions,
                               choices_controller_ids=choices_controller_ids,
                               choices_custom_functions=choices_custom_functions,
                               choices_function=choices_function,
                               choices_functions=choices_functions,
                               choices_functions_add=choices_functions_add,
                               choices_functions_grouped=choices_functions_grouped,
                               choices_input=choices_input,
                               choices_input_devices=choices_input_devices,
                               choices_measurements_units=choices_measurements_units,
                               choices_method=choices_method,
                               choices_output=choices_output,
                               choices_output_channels=choices_output_channels,
                               choices_output_channels_measurements=choices_output_channels_measurements,
                               choices_pid=choices_pid,
                               choices_tag=choices_tag,
                               conditional_conditions_list=CONDITIONAL_CONDITIONS,
                               conditional=conditional,
                               conditional_conditions=conditional_conditions,
                               conditions_dict=conditions_dict,
                               controllers=controllers,
                               controller_type=controller_type,
                               each_function=each_function,
                               function=function,
                               function_channel=function_channel,
                               custom_commands=custom_commands,
                               custom_options_values_actions=custom_options_values_actions,
                               custom_options_values_controllers=custom_options_values_controllers,
                               custom_options_values_function_channels=custom_options_values_function_channels,
                               dict_actions=dict_actions,
                               dict_controllers=dict_controllers,
                               dict_measurements=dict_measurements,
                               dict_outputs=dict_outputs,
                               dict_units=dict_units,
                               display_order_function=display_order_function,
                               map_config_id=map_config_uuid,
                               map_configs=map_configs,
                               form_conditional=form_conditional,
                               form_conditional_conditions=form_conditional_conditions,
                               form_function=form_function,
                               form_actions=form_actions,
                               form_add_function=form_add_function,
                               form_function_base=form_function_base,
                               form_mod_pid_base=form_mod_pid_base,
                               form_mod_pid_pwm_raise=form_mod_pid_pwm_raise,
                               form_mod_pid_pwm_lower=form_mod_pid_pwm_lower,
                               form_mod_pid_output_raise=form_mod_pid_output_raise,
                               form_mod_pid_output_lower=form_mod_pid_output_lower,
                               form_mod_pid_value_raise=form_mod_pid_value_raise,
                               form_mod_pid_value_lower=form_mod_pid_value_lower,
                               form_mod_pid_volume_raise=form_mod_pid_volume_raise,
                               form_mod_pid_volume_lower=form_mod_pid_volume_lower,
                               form_trigger=form_trigger,
                               function_dev=function_dev,
                               function_info=FUNCTION_INFO,
                               function_types=FUNCTIONS,
                               input=input_dev,
                               method=method,
                               misc=misc,
                               names_function=names_function,
                               output=output,
                               output_types=output_types(),
                               pid=pid,
                               sunrise_set_calc=sunrise_set_calc,
                               table_conversion=Conversion,
                               table_device_measurements=DeviceMeasurements,
                               table_camera=Camera,
                               table_conditional=Conditional,
                               table_function=CustomController,
                               table_geomap=GeoMap,
                               table_geofacility=GeoFacility,
                               table_input=Input,
                               table_output=Output,
                               table_pid=PID,
                               table_trigger=Trigger,
                               all_inputs=all_inputs,
                               all_outputs=all_outputs,
                               all_functions=all_functions,
                               all_pids=all_pids,
                               all_triggers=all_triggers,
                               all_cameras=all_cameras,
                               tags=tags,
                               trigger=trigger,
                               units=MEASUREMENTS,
                               user=user,
                               map_overlays=map_overlays,
                               trigger_sequence_options=trigger_sequence_options,
                               tabs=tabs,
                               current_tab=current_tab)
    elif function_type == 'actions':
        if isinstance(each_function, Trigger) and each_function.trigger_type == 'trigger_sequence':
            template = 'pages/function_options/trigger_sequence_actions.html'
        elif isinstance(each_function, CustomController):
            template = 'pages/function_options/custom_function_actions.html'
        elif isinstance(each_function, Trigger) or \
                getattr(each_function, 'function_type', '') == 'function_actions':
            template = 'pages/function_options/trigger_actions.html'
        elif isinstance(each_function, Conditional):
            template = 'pages/function_options/conditional_actions.html'
        else:
            template = 'pages/actions.html'
            
        return render_template(template,
                               and_=and_,
                               action=action,
                               actions_dict=actions_dict,
                               camera=camera,
                               choices_actions=choices_actions,
                               choices_controller_ids=choices_controller_ids,
                               choices_custom_functions=choices_custom_functions,
                               choices_function=choices_function,
                               choices_functions=choices_functions,
                               choices_functions_add=choices_functions_add,
                               choices_functions_grouped=choices_functions_grouped,
                               choices_input=choices_input,
                               choices_input_devices=choices_input_devices,
                               choices_measurements_units=choices_measurements_units,
                               choices_method=choices_method,
                               choices_output=choices_output,
                               choices_output_channels=choices_output_channels,
                               choices_output_channels_measurements=choices_output_channels_measurements,
                               choices_pid=choices_pid,
                               choices_tag=choices_tag,
                               conditional_conditions_list=CONDITIONAL_CONDITIONS,
                               conditional=conditional,
                               conditional_conditions=conditional_conditions,
                               conditions_dict=conditions_dict,
                               controllers=controllers,
                               controller_type=controller_type,
                               each_action=each_action,
                               each_function=each_function,
                               function=function,
                               function_channel=function_channel,
                               custom_commands=custom_commands,
                               custom_options_values_actions=custom_options_values_actions,
                               custom_options_values_controllers=custom_options_values_controllers,
                               custom_options_values_function_channels=custom_options_values_function_channels,
                               dict_actions=dict_actions,
                               dict_controllers=dict_controllers,
                               dict_measurements=dict_measurements,
                               dict_outputs=dict_outputs,
                               dict_units=dict_units,
                               display_order_function=display_order_function,
                               form_conditional=form_conditional,
                               form_conditional_conditions=form_conditional_conditions,
                               form_function=form_function,
                               form_actions=form_actions,
                               form_add_function=form_add_function,
                               form_function_base=form_function_base,
                               form_mod_pid_base=form_mod_pid_base,
                               form_mod_pid_pwm_raise=form_mod_pid_pwm_raise,
                               form_mod_pid_pwm_lower=form_mod_pid_pwm_lower,
                               form_mod_pid_output_raise=form_mod_pid_output_raise,
                               form_mod_pid_output_lower=form_mod_pid_output_lower,
                               form_mod_pid_value_raise=form_mod_pid_value_raise,
                               form_mod_pid_value_lower=form_mod_pid_value_lower,
                               form_mod_pid_volume_raise=form_mod_pid_volume_raise,
                               form_mod_pid_volume_lower=form_mod_pid_volume_lower,
                               form_trigger=form_trigger,
                               function_dev=function_dev,
                               function_info=FUNCTION_INFO,
                               function_types=FUNCTIONS,
                               input=input_dev,
                               method=method,
                               misc=misc,
                               names_function=names_function,
                               output=output,
                               output_types=output_types(),
                               pid=pid,
                               sunrise_set_calc=sunrise_set_calc,
                               table_conversion=Conversion,
                               table_device_measurements=DeviceMeasurements,
                               table_camera=Camera,
                               table_conditional=Conditional,
                               table_function=CustomController,
                               table_geomap=GeoMap,
                               table_geofacility=GeoFacility,
                               table_input=Input,
                               table_output=Output,
                               table_pid=PID,
                               table_trigger=Trigger,
                               all_inputs=all_inputs,
                               all_outputs=all_outputs,
                               all_functions=all_functions,
                               all_pids=all_pids,
                               all_triggers=all_triggers,
                               all_cameras=all_cameras,
                               tags=tags,
                               trigger=trigger,
                               units=MEASUREMENTS,
                               user=user,
                               map_overlays=map_overlays)
    elif function_type == 'conditions':
        return render_template('pages/function_options/conditional_condition.html',
                               and_=and_,
                               action=action,
                               actions_dict=actions_dict,
                               camera=camera,
                               choices_controller_ids=choices_controller_ids,
                               choices_custom_functions=choices_custom_functions,
                               choices_function=choices_function,
                               choices_functions=choices_functions,
                               choices_functions_add=choices_functions_add,
                               choices_functions_grouped=choices_functions_grouped,
                               choices_input=choices_input,
                               choices_input_devices=choices_input_devices,
                               choices_measurements_units=choices_measurements_units,
                               choices_method=choices_method,
                               choices_output=choices_output,
                               choices_output_channels=choices_output_channels,
                               choices_output_channels_measurements=choices_output_channels_measurements,
                               choices_pid=choices_pid,
                               choices_tag=choices_tag,
                               conditional_conditions_list=CONDITIONAL_CONDITIONS,
                               conditional=conditional,
                               conditional_conditions=conditional_conditions,
                               conditions_dict=conditions_dict,
                               controllers=controllers,
                               controller_type=controller_type,
                               each_condition=each_condition,
                               each_function=each_function,
                               function=function,
                               function_channel=function_channel,
                               custom_commands=custom_commands,
                               custom_options_values_actions=custom_options_values_actions,
                               custom_options_values_controllers=custom_options_values_controllers,
                               custom_options_values_function_channels=custom_options_values_function_channels,
                               dict_actions=dict_actions,
                               dict_controllers=dict_controllers,
                               dict_measurements=dict_measurements,
                               dict_outputs=dict_outputs,
                               dict_units=dict_units,
                               display_order_function=display_order_function,
                               form_conditional=form_conditional,
                               form_conditional_conditions=form_conditional_conditions,
                               form_function=form_function,
                               form_actions=form_actions,
                               form_add_function=form_add_function,
                               form_function_base=form_function_base,
                               form_mod_pid_base=form_mod_pid_base,
                               form_mod_pid_pwm_raise=form_mod_pid_pwm_raise,
                               form_mod_pid_pwm_lower=form_mod_pid_pwm_lower,
                               form_mod_pid_output_raise=form_mod_pid_output_raise,
                               form_mod_pid_output_lower=form_mod_pid_output_lower,
                               form_mod_pid_value_raise=form_mod_pid_value_raise,
                               form_mod_pid_value_lower=form_mod_pid_value_lower,
                               form_mod_pid_volume_raise=form_mod_pid_volume_raise,
                               form_mod_pid_volume_lower=form_mod_pid_volume_lower,
                               form_trigger=form_trigger,
                               function_dev=function_dev,
                               function_types=FUNCTIONS,
                               input=input_dev,
                               method=method,
                               misc=misc,
                               names_function=names_function,
                               output=output,
                               output_types=output_types(),
                               pid=pid,
                               sunrise_set_calc=sunrise_set_calc,
                               table_conversion=Conversion,
                               table_device_measurements=DeviceMeasurements,
                               table_camera=Camera,
                               table_conditional=Conditional,
                               table_function=CustomController,
                               table_geomap=GeoMap,
                               table_geofacility=GeoFacility,
                               table_input=Input,
                               table_output=Output,
                               table_pid=PID,
                               table_trigger=Trigger,
                               all_inputs=all_inputs,
                               all_outputs=all_outputs,
                               all_functions=all_functions,
                               all_pids=all_pids,
                               all_triggers=all_triggers,
                               all_cameras=all_cameras,
                               tags=tags,
                               trigger=trigger,
                               units=MEASUREMENTS,
                               user=user)
    else:
        return "Could not determine template"


def _function_is_activated(unique_id):
    """네 테이블 중 어디에 있든 활성 여부. 어디에도 없으면 None(삭제됨).

    데몬은 **활성화된 컨트롤러만** 들고 있으므로 꺼진 함수를 물으면 "Function
    ID not found. Is the Function activated?" 라고 답한다. 그 문장을 그대로
    화면에 흘리면 사용자는 고장으로 읽는데, 실제로는 그냥 꺼져 있는 것이다.
    """
    for model in (CustomController, Conditional, PID, Trigger):
        row = model.query.filter(model.unique_id == unique_id).first()
        if row:
            return bool(row.is_activated)
    return None


@blueprint.route('/function_status_activated/<unique_id>', methods=('GET', 'POST'))
@flask_login.login_required
def function_status_activated(unique_id):
    try:
        control = DaemonControl()
        data = control.function_status(unique_id)

        # Fallback for Sequence Trigger if daemon is off, unreachable, OR returns no steps
        #
        # ⚠ **시퀀스일 때만** 정적 상태를 조회한다. 예전 조건은 `'error' in data` 였는데
        #   모든 컨트롤러의 정상 응답이 `'error': []` 키를 달고 있어(Conditional·PID·
        #   env_coordinator) 항상 참이었다 — 시퀀스가 아닌 함수 위젯도 폴링(5~30초)마다
        #   Trigger 조회를 한 번씩 더 했다. 비어 있는 `error` 는 오류가 아니다.
        daemon_failed = (not data) or (isinstance(data, dict) and bool(data.get('error')))
        sequence_without_steps = (
            isinstance(data, dict)
            and (data.get('status_facts') or {}).get('kind') == 'sequence'
            and not data.get('steps'))
        if daemon_failed or sequence_without_steps:
            from aot.utils.sequence_status import static_status
            fallback_data = static_status(unique_id)
            if fallback_data and 'error' not in fallback_data:
                # If we have data (e.g. from daemon but empty steps), merge to keep status info
                if data and 'error' not in data:
                     # Copy static steps to data
                     data['steps'] = fallback_data.get('steps', [])
                else:
                     data = fallback_data

        # 예전에는 이 경우 `jsonify(None)` 이 나가 소비처가 `'error' in null`
        # 에서 죽었다 — 200 이라 화면에는 아무 일도 안 일어난 것처럼 보인다.
        if not data:
            data = {'error': ["No response from the daemon."]}

        # ⚠ **에러일 때만 조회한다.** 이 라우트는 위젯이 5~30초마다 부르므로,
        #   정상 경로에까지 조회를 얹으면 폴링 하나마다 DB 왕복이 늘어난다.
        if isinstance(data, dict) and data.get('error') and 'is_activated' not in data:
            data['is_activated'] = _function_is_activated(unique_id)

        # Polyfill/Augment device details
        #
        # ⚠ 스텝마다 조회하지 않는다. 이 엔드포인트는 시퀀스 위젯이 **5초마다**
        # 부르는데, 예전에는 스텝 하나에 Actions·Output·Input·CustomController 를
        # 각각 한 번씩 쳐서 8스텝짜리 시퀀스가 32쿼리였다(라즈베리파이 실측
        # 421ms, 그중 314ms 가 이 조회). 워커가 하나인 서버에서 5초마다 그만큼이면
        # 위젯 하나가 CPU 를 상시 물고 있는 셈이다. 표마다 한 번씩만 읽는다.
        if data and 'steps' in data:
            try:
                steps = data['steps'] or []
                act_ids = [st.get('unique_id') for st in steps if st.get('unique_id')]
                acts = {}
                if act_ids:
                    acts = {a.unique_id: a for a in Actions.query.filter(
                        Actions.unique_id.in_(act_ids)).all()}

                def _target_of(act):
                    opts = {}
                    if act.custom_options:
                        try:
                            opts = json.loads(act.custom_options)
                        except Exception:
                            opts = {}
                    return (act.do_unique_id or opts.get('output')
                            or opts.get('input'))

                targets = {}
                for st in steps:
                    act = acts.get(st.get('unique_id'))
                    if act is not None:
                        targets[st.get('unique_id')] = _target_of(act)

                mains, chans = set(), set()
                for t in targets.values():
                    if not t:
                        continue
                    parts = str(t).split(',')
                    mains.add(parts[0])
                    raw = parts[1] if len(parts) > 1 else "0"
                    if len(str(raw)) > 5:
                        chans.add(raw)

                def _map(model, ids):
                    if not ids:
                        return {}
                    return {r.unique_id: r for r in model.query.filter(
                        model.unique_id.in_(list(ids))).all()}

                outs = _map(Output, mains)
                rest = mains - set(outs)
                inps = _map(Input, rest)
                rest = rest - set(inps)
                funcs = _map(CustomController, rest)
                ochans = _map(OutputChannel, chans)

                for step in steps:
                    target_id = targets.get(step.get('unique_id'))
                    d_name = ""
                    d_ch_name = ""
                    detail = step.get('device_detail', '-')

                    if target_id:
                        parts = str(target_id).split(',')
                        main_id = parts[0]
                        raw_chan = parts[1] if len(parts) > 1 else "0"

                        out = outs.get(main_id)
                        if out:
                            d_name = out.name
                            chan_idx = raw_chan
                            # Resolve Channel UUID if needed
                            if len(str(raw_chan)) > 5:
                                chan_obj = ochans.get(raw_chan)
                                if chan_obj:
                                    chan_idx = chan_obj.channel
                                    d_ch_name = chan_obj.name
                                else:
                                    chan_idx = None  # Unresolvable UUID: never display it
                            detail = f"{out.name} [CH{chan_idx}]" if chan_idx is not None else out.name
                        else:
                            inp = inps.get(main_id)
                            if inp:
                                d_name = inp.name
                                detail = f"{inp.name} [Input]"
                            else:
                                func = funcs.get(main_id)
                                if func:
                                    d_name = func.name
                                    detail = f"{func.name} [Func]"

                    # Inject into step
                    step['device_name'] = d_name
                    step['device_channel_name'] = d_ch_name

                    # Only overwrite detail if it was missing/placeholder
                    if not step.get('device_detail') or step.get('device_detail') in ['-', '']:
                        step['device_detail'] = detail
            except Exception as e:
                logger.error(f"Error polyfilling device details: {e}")

        # 문장은 **여기서** 만든다 — 데몬에는 요청 컨텍스트가 없어 뷰어의 언어를
        # 알 수 없다. 스텝 병합보다 **뒤**여야 한다: 렌더러가 `steps` 를 직접
        # 세므로, 앞에 두면 병합 전 개수로 "0개" 라고 적는다.
        data = utils_function_status.localize(data)

        # 시퀀스/함수 상태 위젯이 5초마다 다시 받는데 실측 5,734 B 가 폴링 사이에
        # 그대로다(3회 연속 해시 동일). GET 에만 조건부 응답을 얹는다 — POST 는
        # 캐시 검증 대상이 아니고, 조건부 응답을 붙이면 의미가 어긋난다.
        if request.method == 'GET':
            return utils_http.json_conditional(jsonify(data), request)
        return jsonify(data)
    except Exception as err:
        logger.error("Function Status Error: {}".format(err))
        return jsonify({'error': [str(err)]})


@blueprint.route('/function_status_always/<unique_id>', methods=('GET', 'POST'))
@flask_login.login_required
def function_status_always(unique_id):
    """활성화 여부와 무관한 상태 — Function 모듈이 **모듈 수준** `function_status`
    를 선언했을 때만 있다(`FUNCTION_INFORMATION['function_status']`).

    ⚠ **"이 유형은 그런 상태가 없다" 를 오류로 답하지 말 것.** 예전에는 둘 다
      `{'error': ["Could not get status from Function."]}` 였는데, 그것을
      가진 종류는 `camera_libcamera` 하나뿐이라 **나머지 전부**(PID·
      Conditional·Trigger·거의 모든 Function)가 함수 상태 위젯에서 빨간 오류
      한 줄을 상시 달고 있었다. 그 줄은 고칠 것이 없는 오류라서, 진짜 오류가
      떴을 때 구별할 수단까지 함께 없앤다.

      함수 설정 페이지(`function.html`)는 선언한 종류만 이 라우트를 부르므로
      이 문제가 안 보였다 — 위젯만 모든 종류에 대해 무조건 부른다.
    """
    try:
        function = CustomController.query.filter(
            CustomController.unique_id == unique_id).first()
        if function:
            dict_controllers = parse_function_information()
            if function.device in dict_controllers and 'function_status' in dict_controllers[function.device]:
                return jsonify(dict_controllers[function.device]['function_status'](unique_id))
    except Exception as err:
        logger.error("Function Status Error: {}".format(err))
        return jsonify({'error': [str(err)]})
    # 지원하지 않음 = 보여 줄 것이 없음. `error` 도 `string_status` 도 싣지
    # 않으므로 두 소비처(위젯·함수 페이지)가 모두 빈 칸으로 렌더한다.
    return jsonify({'supported': False})


@blueprint.route('/function_sequence_update_settings', methods=['POST'])
@flask_login.login_required
def function_sequence_update_settings():
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403
    
    try:
        data = request.get_json()
        function_id = data.get('function_id')
        start_time = data.get('start_time')
        end_time = data.get('end_time')
        period = data.get('period')

        trigger = Trigger.query.filter_by(unique_id=function_id).first()
        if not trigger:
            return jsonify({'error': 'Function not found'}), 404

        # 정본(JSON)을 고쳐서 저장한다 — 레거시 컬럼은 save() 가 맞춘다.
        # 예전에는 레거시 컬럼을 먼저 쓰고 JSON 을 따로 맞춰, per_day 에서는
        # 레거시만 바뀌고 실제 동작은 그대로였다.
        sched = sequence_schedule.load(trigger)
        applied = sequence_schedule.set_window(
            sched, start=start_time, end=end_time, period=period)
        if not applied:
            # per_day 에서는 전역 값 하나를 7일에 퍼뜨릴 수 없다(요일별 구성이
            # 사라진다). 아무것도 쓰지 않고 **조용히 성공이라고 답하지 않는다.**
            return jsonify({
                'status': 'success',
                'warnings': [_(
                    "This sequence uses per-weekday times, so the start/end time "
                    "here was not applied. Change it on the weekday schedule of "
                    "the sequence widget.")],
            })

        # 저장 시점에 막지 않으면 데몬이 읽을 때 JSON 을 거부하고 레거시로
        # 폴백한다 — 창이 조용히 잘리고 요일별 설정이 통째로 사라진다.
        if sequence_schedule.save(trigger, sched):
            db.session.rollback()
            return jsonify({'error': _(
                "End time must be later than start time on the same day "
                "(a window crossing midnight is not supported).")}), 400

        db.session.commit()
        DaemonControl().refresh_daemon_trigger_settings(function_id)
        return jsonify({'status': 'success'})
    except Exception as e:
        logger.error(f"Sequence Update Error: {e}")
        return jsonify({'error': str(e)}), 500


@blueprint.route('/function_sequence_toggle_action', methods=['POST'])
@flask_login.login_required
def function_sequence_toggle_action():
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403
        
    try:
        data = request.get_json()
        action_unique_id = data.get('action_id')
        enabled = data.get('enabled') # boolean
        
        action = Actions.query.filter_by(unique_id=action_unique_id).first()
        if not action:
            return jsonify({'error': 'Action not found'}), 404
            
        try:
            opts = json.loads(action.custom_options) if action.custom_options else {}
        except Exception:
            opts = {}
            
        opts['enabled'] = bool(enabled)
        action.custom_options = json.dumps(opts)
        
        db.session.commit()
        
        # Refresh Controller
        control = DaemonControl()
        control.refresh_daemon_trigger_settings(action.function_id)
        
        return jsonify({'status': 'success'})
    except Exception as e:
        logger.error(f"Sequence Action Toggle Error: {e}")
        return jsonify({'error': str(e)}), 500


@blueprint.route('/sequence_update_weekday', methods=['POST'])
@flask_login.login_required
def sequence_update_weekday():
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403
    try:
        data = request.get_json()
        function_id = data.get('function_id')
        weekdays = data.get('weekdays', '')  # '0,1,2,3,4,5,6' or ''

        trigger = Trigger.query.filter_by(unique_id=function_id).first()
        if not trigger:
            return jsonify({'error': 'Trigger not found'}), 404

        # 켜짐 플래그는 정본(JSON)의 요일 항목에 있다. 레거시 timer_weekday 는
        # save() 가 거기서 맞춘다 — 예전에는 둘을 따로 써서 시작·종료·주기
        # 거울은 맞추지 않았다.
        sched = sequence_schedule.load(trigger)
        enabled_days = set()
        if weekdays:
            for tok in str(weekdays).split(','):
                tok = tok.strip()
                if tok.isdigit():
                    enabled_days.add(int(tok))
        else:
            enabled_days = {0, 1, 2, 3, 4, 5, 6}
        for i in range(7):
            sched.setdefault('days', {}).setdefault(str(i), {})['enabled'] = (i in enabled_days)
        errors = sequence_schedule.save(trigger, sched)
        if errors:
            db.session.rollback()
            return jsonify({'error': errors}), 400

        db.session.commit()

        control = DaemonControl()
        control.refresh_daemon_trigger_settings(function_id)

        # 요일을 껐다 켰다 하면 그날의 경고(잘림·재시작·하루 여러 번 반복)도
        # 나타나거나 사라진다 — 배지가 저장 직후 바로 맞도록 같이 돌려준다.
        day_warnings, flat_warnings = sequence_schedule_day_warnings(trigger)
        return jsonify({'status': 'success', 'warnings': flat_warnings,
                        'day_warnings': day_warnings})
    except Exception as e:
        logger.error(f"Sequence Weekday Update Error: {e}")
        return jsonify({'error': str(e)}), 500


@blueprint.route('/function_sequence_update_schedule', methods=['POST'])
@flask_login.login_required
def function_sequence_update_schedule():
    """Update the weekly schedule for a Sequence Trigger.

    Accepts the full schedule JSON (weekly_schedule v1). Validates it,
    saves to timer_schedule, and back-syncs legacy columns for compat.
    """
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403
    try:
        data = request.get_json()
        function_id = data.get('function_id')
        schedule = data.get('schedule')

        if not function_id or schedule is None:
            return jsonify({'error': 'function_id and schedule are required'}), 400

        if not isinstance(schedule, dict):
            return jsonify({'error': 'schedule must be an object'}), 400
        # 자정 종료 정규화와 검증은 sequence_schedule.save() 가 한다 — 여기서
        # 따로 하면 저장 경로마다 규칙이 갈라진다. 다만 요일별 그룹을 옮기는 아래
        # 부수 효과보다 **먼저** 거부해야 하므로 검증만 앞에서 한 번 본다.
        sequence_schedule._normalize_ends(schedule)
        errors = validate_schedule(schedule)
        if errors:
            return jsonify({'error': errors}), 400

        trigger = Trigger.query.filter_by(unique_id=function_id).first()
        if not trigger:
            return jsonify({'error': 'Trigger not found'}), 404

        # per_day → shared 로 돌아갈 때, 요일별로 잡아 둔 그룹·작동시간을 전역
        # custom_options 로 끌어올린다.
        #
        # 예전에는 창 시간(start/end/period)만 대표 요일에서 shared 로 옮기고
        # groups/durations 는 그대로 버렸다. shared 모드는 요일별 맵을 아예 읽지
        # 않으므로, 요일별로 공들여 짠 그룹 구성과 관수 시간이 버튼 한 번에
        # 조용히 사라졌다 — 되돌릴 방법도 없었다(전역값은 이미 다른 값이다).
        # 대표 요일은 창 시간과 **같은 규칙**(첫 활성 요일)을 쓴다. 그래야
        # "이 요일 설정이 공통이 된다" 는 한 가지 이야기로 읽힌다.
        try:
            _old = parse_schedule(trigger.timer_schedule) if trigger.timer_schedule else None
            if (_old and _old.get('mode') == 'per_day'
                    and isinstance(schedule, dict) and schedule.get('mode') == 'shared'):
                _rep = None
                for _d in range(7):
                    _e = (_old.get('days') or {}).get(str(_d))
                    if _e and _e.get('enabled') is not False:
                        _rep = _e
                        break
                if _rep:
                    _groups = _rep.get('groups') or {}
                    _durations = _rep.get('durations') or {}
                    if _groups or _durations:
                        for _act in Actions.query.filter(
                                Actions.function_id == function_id).all():
                            try:
                                _o = json.loads(_act.custom_options) if _act.custom_options else {}
                            except Exception:
                                continue
                            _changed = False
                            if _act.unique_id in _groups:
                                _o['group_name'] = (_groups[_act.unique_id] or '').strip()
                                _changed = True
                            if _act.unique_id in _durations:
                                try:
                                    _o['action_duration'] = float(_durations[_act.unique_id])
                                    _changed = True
                                except (TypeError, ValueError):
                                    pass
                            if _changed:
                                _act.custom_options = json.dumps(_o)
        except Exception as _e:
            logger.warning(
                f"per_day→shared 전환에서 요일별 그룹·작동시간을 옮기지 못했다: {_e}")

        # 정본을 저장한다 — 레거시 컬럼은 save() 가 한 가지 규칙으로 맞춘다.
        # 예전에는 여기서만 per_day 의 레거시 주기를 "오늘 요일" 로 덮어써서, 같은
        # 컬럼이 저장 경로마다 다른 뜻이 됐다. 오늘의 주기는 이제 읽을 때 JSON 에서
        # 계산한다(sequence_schedule.today_period).
        errors = sequence_schedule.save(trigger, schedule)
        if errors:
            db.session.rollback()
            return jsonify({'error': errors}), 400

        db.session.commit()

        control = DaemonControl()
        control.refresh_daemon_trigger_settings(function_id)

        # build_warnings() only ever checked "period > window". Read back the
        # richer, per-weekday picture the AI tools already show (one pass
        # longer than its window/period, or a cycle that repeats several
        # times a day) so the widget's toast and day badges match it exactly.
        day_warnings, flat_warnings = sequence_schedule_day_warnings(trigger)
        return jsonify({'status': 'success', 'warnings': flat_warnings,
                        'day_warnings': day_warnings})
    except Exception as e:
        logger.error(f"Sequence Schedule Update Error: {e}")
        return jsonify({'error': str(e)}), 500


@blueprint.route('/function_sequence_update_action_duration', methods=['POST'])
@flask_login.login_required
def function_sequence_update_action_duration():
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403
    try:
        data = request.get_json()
        action_unique_id = data.get('action_id')
        duration = data.get('duration')

        action = Actions.query.filter_by(unique_id=action_unique_id).first()
        if not action:
            return jsonify({'error': 'Action not found'}), 404

        try:
            opts = json.loads(action.custom_options) if action.custom_options else {}
        except Exception:
            opts = {}

        new_duration = float(duration)
        opts['action_duration'] = new_duration
        action.custom_options = json.dumps(opts)

        # A device group has one common duration: propagate to every member so
        # the invariant holds no matter which member was edited.
        group_name = (opts.get('group_name') or '').strip()
        if group_name:
            members = Actions.query.filter(
                Actions.function_id == action.function_id,
                Actions.unique_id != action.unique_id
            ).all()
            for member in members:
                try:
                    mopts = json.loads(member.custom_options) if member.custom_options else {}
                except Exception:
                    mopts = {}
                if (mopts.get('group_name') or '').strip() == group_name:
                    mopts['action_duration'] = new_duration
                    member.custom_options = json.dumps(mopts)

        db.session.commit()

        control = DaemonControl()
        control.refresh_daemon_trigger_settings(action.function_id)

        return jsonify({'status': 'success', 'function_id': action.function_id})
    except Exception as e:
        logger.error(f"Sequence Action Duration Update Error: {e}")
        return jsonify({'error': str(e)}), 500


@blueprint.route('/function_sequence_update_action_type', methods=['POST'])
@flask_login.login_required
def function_sequence_update_action_type():
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403
    try:
        data = request.get_json()
        action_unique_id = data.get('action_id')
        seq_type = data.get('seq_type')  # 'single' or 'total'

        if seq_type not in ('single', 'total'):
            return jsonify({'error': 'Invalid type'}), 400

        action = Actions.query.filter_by(unique_id=action_unique_id).first()
        if not action:
            return jsonify({'error': 'Action not found'}), 404

        try:
            opts = json.loads(action.custom_options) if action.custom_options else {}
        except Exception:
            opts = {}

        opts['sequence_mode'] = seq_type
        action.custom_options = json.dumps(opts)
        db.session.commit()

        control = DaemonControl()
        control.refresh_daemon_trigger_settings(action.function_id)

        return jsonify({'status': 'success', 'function_id': action.function_id})
    except Exception as e:
        logger.error(f"Sequence Action Type Update Error: {e}")
        return jsonify({'error': str(e)}), 500


@blueprint.route('/function_sequence_update_step', methods=['POST'])
@flask_login.login_required
def function_sequence_update_step():
    """Update a sequence step's display name, group, and type together.

    Powers the name/group/type modal (opened by clicking the step name).
    - display_name: custom label shown in the widget; blank clears it (falls
      back to the resolved device name).
    - sequence_mode: 'single' or 'total'. A 'total' step can't be grouped.
    - group_name: joins/creates a device group (single steps only); joining an
      existing group inherits its common duration.
    - total_lead/total_lag: seconds a 'total' step starts after / stops before
      the rest of the sequence, so a pump stays inside its valves' window.
    """
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403
    try:
        data = request.get_json()
        action_unique_id = data.get('action_id')
        display_name = (data.get('display_name') or '').strip()
        seq_type = data.get('sequence_mode') or 'single'
        if seq_type not in ('single', 'total'):
            seq_type = 'single'
        # group_name is OPTIONAL: absent key = don't touch the global group
        # (per_day mode edits the group in the weekday schedule instead).
        has_group = 'group_name' in data
        group_name = (data.get('group_name') or '').strip()

        action = Actions.query.filter_by(unique_id=action_unique_id).first()
        if not action:
            return jsonify({'error': 'Action not found'}), 404

        try:
            opts = json.loads(action.custom_options) if action.custom_options else {}
        except Exception:
            opts = {}

        # Display name — blank clears it so the widget falls back to the device name.
        if display_name:
            opts['display_name'] = display_name
        else:
            opts.pop('display_name', None)

        opts['sequence_mode'] = seq_type

        # Lead/lag margins apply to total steps only; a step switched back to
        # 'single' drops them so a later switch to total starts from 0.
        for margin_key in ('total_lead', 'total_lag'):
            if seq_type != 'total':
                opts.pop(margin_key, None)
            elif margin_key in data:
                try:
                    margin = max(0.0, float(data.get(margin_key) or 0))
                except (TypeError, ValueError):
                    margin = 0.0
                if margin:
                    opts[margin_key] = margin
                else:
                    opts.pop(margin_key, None)

        # Global group — total steps can't be grouped. Only touched when the
        # request includes group_name (shared mode).
        if seq_type == 'total':
            opts.pop('group_name', None)
        elif has_group:
            if not group_name:
                opts.pop('group_name', None)
            else:
                opts['group_name'] = group_name
                members = Actions.query.filter(
                    Actions.function_id == action.function_id,
                    Actions.unique_id != action.unique_id
                ).all()
                for member in members:
                    try:
                        mopts = json.loads(member.custom_options) if member.custom_options else {}
                    except Exception:
                        mopts = {}
                    if (mopts.get('group_name') or '').strip() == group_name and 'action_duration' in mopts:
                        opts['action_duration'] = mopts['action_duration']
                        break

        action.custom_options = json.dumps(opts)
        db.session.commit()

        control = DaemonControl()
        control.refresh_daemon_trigger_settings(action.function_id)

        return jsonify({'status': 'success', 'function_id': action.function_id})
    except Exception as e:
        logger.error(f"Sequence Update Step Error: {e}")
        return jsonify({'error': str(e)}), 500


@blueprint.route('/function_sequence_set_group', methods=['POST'])
@flask_login.login_required
def function_sequence_set_group():
    """Assign, change, or clear the device group of a single sequence step.

    Powers the per-step group editor in the sequence widget. An empty
    group_name releases the step to standalone operation. When joining an
    existing group, the step inherits that group's common duration.
    """
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403
    try:
        data = request.get_json()
        action_unique_id = data.get('action_id')
        group_name = (data.get('group_name') or '').strip()

        action = Actions.query.filter_by(unique_id=action_unique_id).first()
        if not action:
            return jsonify({'error': 'Action not found'}), 404

        try:
            opts = json.loads(action.custom_options) if action.custom_options else {}
        except Exception:
            opts = {}

        if group_name:
            opts['group_name'] = group_name
            # A group is inherently simultaneous-single; never total.
            opts['sequence_mode'] = 'single'
            # Inherit the group's common duration from an existing member.
            members = Actions.query.filter(
                Actions.function_id == action.function_id,
                Actions.unique_id != action.unique_id
            ).all()
            for member in members:
                try:
                    mopts = json.loads(member.custom_options) if member.custom_options else {}
                except Exception:
                    mopts = {}
                if (mopts.get('group_name') or '').strip() == group_name and 'action_duration' in mopts:
                    opts['action_duration'] = mopts['action_duration']
                    break
        else:
            opts.pop('group_name', None)

        action.custom_options = json.dumps(opts)
        db.session.commit()

        control = DaemonControl()
        control.refresh_daemon_trigger_settings(action.function_id)

        return jsonify({
            'status': 'success',
            'function_id': action.function_id,
            'group_name': group_name
        })
    except Exception as e:
        logger.error(f"Sequence Set Group Error: {e}")
        return jsonify({'error': str(e)}), 500


@blueprint.route('/function_sequence_group_actions', methods=['POST'])
@flask_login.login_required
def function_sequence_group_actions():
    """Bundle several sequence steps into one device group.

    Members sharing a group_name occupy the same time slot and fire
    simultaneously with a single common duration. Passing the name of an
    existing group adds the selected actions to it. On grouping, all members
    are synced to a common duration (the first member's action_duration).
    """
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403
    try:
        data = request.get_json()
        action_ids = data.get('action_ids') or []
        group_name = (data.get('group_name') or '').strip()

        if len(action_ids) < 2:
            return jsonify({'error': 'Select at least two steps to group'}), 400

        actions = Actions.query.filter(Actions.unique_id.in_(action_ids)).all()
        if not actions:
            return jsonify({'error': 'No actions found'}), 404

        # All members must belong to the same sequence (function).
        function_ids = {a.function_id for a in actions}
        if len(function_ids) != 1:
            return jsonify({'error': 'Steps belong to different sequences'}), 400
        function_id = function_ids.pop()

        if not group_name:
            group_name = _('Group')

        # Order members by position so the common duration comes from the
        # first (lowest-position) member, matching the scheduler.
        ordered = sorted(actions, key=lambda a: a.position)
        first_opts = json.loads(ordered[0].custom_options) if ordered[0].custom_options else {}
        common_duration = first_opts.get('action_duration')

        for action in ordered:
            try:
                opts = json.loads(action.custom_options) if action.custom_options else {}
            except Exception:
                opts = {}
            opts['group_name'] = group_name
            # A group is inherently simultaneous-single; never total.
            opts['sequence_mode'] = 'single'
            # Sync to the group's common duration.
            if common_duration is not None:
                opts['action_duration'] = common_duration
            action.custom_options = json.dumps(opts)
        db.session.commit()

        control = DaemonControl()
        control.refresh_daemon_trigger_settings(function_id)

        return jsonify({
            'status': 'success',
            'function_id': function_id,
            'group_name': group_name
        })
    except Exception as e:
        logger.error(f"Sequence Group Actions Error: {e}")
        return jsonify({'error': str(e)}), 500


@blueprint.route('/function_sequence_ungroup', methods=['POST'])
@flask_login.login_required
def function_sequence_ungroup():
    """Dissolve a device group, returning its steps to standalone operation.

    Pass a function_id + group_name to dissolve the whole group, or
    action_ids to release specific members (others stay grouped).
    """
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403
    try:
        data = request.get_json()
        function_id = data.get('function_id')
        group_name = (data.get('group_name') or '').strip()
        action_ids = data.get('action_ids') or []

        if function_id and group_name:
            candidates = Actions.query.filter(Actions.function_id == function_id).all()
            actions = []
            for a in candidates:
                try:
                    opts = json.loads(a.custom_options) if a.custom_options else {}
                except Exception:
                    opts = {}
                if (opts.get('group_name') or '').strip() == group_name:
                    actions.append(a)
        elif action_ids:
            actions = Actions.query.filter(Actions.unique_id.in_(action_ids)).all()
        else:
            return jsonify({'error': 'function_id+group_name or action_ids required'}), 400

        if not actions:
            return jsonify({'error': 'No grouped actions found'}), 404

        function_ids = set()
        for action in actions:
            try:
                opts = json.loads(action.custom_options) if action.custom_options else {}
            except Exception:
                opts = {}
            opts.pop('group_name', None)
            opts.pop('group_id', None)  # clear any legacy key too
            action.custom_options = json.dumps(opts)
            function_ids.add(action.function_id)
        db.session.commit()

        control = DaemonControl()
        for fid in function_ids:
            control.refresh_daemon_trigger_settings(fid)

        return jsonify({'status': 'success', 'function_ids': list(function_ids)})
    except Exception as e:
        logger.error(f"Sequence Ungroup Error: {e}")
        return jsonify({'error': str(e)}), 500


@blueprint.route('/sequence_activate_toggle/<function_id>/<state>', methods=['GET'])
@flask_login.login_required
def sequence_activate_toggle(function_id, state):
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({'error': 'Permission denied'}), 403

    # 그룹 스코프(A1a) — 이 라우트는 이제 컨트롤러를 실제로 켜고 끈다(물리 제어).
    # 위젯의 같은 토글(widget_trigger_sequence.sequence_func_activate_toggle)과
    # 같은 게이트를 받아야 한다.
    if not scope.can_operate_device(function_id):
        return jsonify({'error': scope.deny_message()}), 403

    try:
        trigger = Trigger.query.filter_by(unique_id=function_id).first()
        if not trigger:
            return jsonify({'error': 'Trigger not found'}), 404
        
        activate = (state == 'activate')
        trigger.is_activated = activate
        db.session.commit()

        # 데몬의 컨트롤러를 **실제로** 켜고 끈다.
        #
        # 예전에는 여기서 refresh_daemon_trigger_settings() 만 불렀다. 그건
        # 데몬 쪽에서 예외를 통째로 삼키고(aot_daemon.refresh_daemon_trigger_settings),
        # 이 라우트는 반환값을 보지도 않은 채 무조건 success 를 돌려줬다.
        # 그래서 RPC 가 실패하면 DB 는 '비활성'인데 돌고 있는 컨트롤러는 여전히
        # is_activated=True 라, 화면에는 꺼진 것으로 보이면서 실제 밸브는 계속
        # 동작했다 — 운영 농장에서 실제로 발생한 사고다.
        control = DaemonControl()
        if activate:
            control.controller_activate(function_id)
        else:
            control.controller_deactivate(function_id)

        # 반환 코드만으로는 판정하지 않는다 — "안 돌고 있다" 도 1 로 오는데,
        # 비활성화에서 그건 정상이다. 실제 상태를 되물어 의도대로 됐는지 본다.
        try:
            still_running = bool(control.controller_is_active(function_id))
        except Exception as err:
            logger.error(f"Sequence Toggle: 데몬 상태 확인 실패 {function_id}: {err}")
            return jsonify({
                'error': _("Saved, but the daemon could not be reached — the sequence "
                           "may still be running. Check the daemon."),
                'daemon_unreachable': True,
            }), 502

        if still_running != activate:
            logger.error(
                f"Sequence Toggle: {function_id} 요청={state} 이나 데몬 실제 상태는 "
                f"{'실행 중' if still_running else '정지'} — 반영되지 않았다.")
            return jsonify({
                'error': (_("The sequence is still running — the daemon did not apply the change.")
                          if still_running else
                          _("The sequence did not start — the daemon did not apply the change.")),
                'daemon_mismatch': True,
            }), 502

        return jsonify({'status': 'success'})
    except Exception as e:
        logger.error(f"Sequence Toggle Error: {e}")
        return jsonify({'error': str(e)}), 500
