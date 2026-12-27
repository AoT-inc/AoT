# coding=utf-8
"""collection of Page endpoints."""
import json
import logging
import os
import re
import subprocess

import flask_login
from flask import (current_app, jsonify, redirect, render_template, request,
                   url_for)
from flask.blueprints import Blueprint
from sqlalchemy import and_, or_

from aot.config import INSTALL_DIRECTORY, PATH_1WIRE
from aot.databases.models import (PID, Actions, Camera, Conditional,
                                     Conversion, CustomController,
                                     DeviceMeasurements, DisplayOrder, Input,
                                     InputChannel, Measurement, Method, Misc,
                                     Output, OutputChannel, Trigger, Unit,
                                     User, GeoMap, GeoShape)
from aot.services.tab_service import TabService
from aot.aot_flask.extensions import db
from aot.aot_flask.utils.utils_trace import trace_modal
from aot.aot_flask.utils.utils_lazy import Lazy, val
from aot.aot_flask.forms import forms_action, forms_input
from aot.aot_flask.utils import utils_action, utils_device_catalog, utils_general, utils_input
from aot.space.device_membership import map_for_device
from aot.aot_flask.utils.utils_general import generate_form_action_list
from aot.utils.actions import parse_action_information
from aot.utils.device_blueprint import member_device_map, parent_device_names
from aot.utils.inputs import parse_input_information
from aot.utils.outputs import output_types, parse_output_information
from aot.utils.system_pi import (
    add_custom_measurements, add_custom_units, csv_to_list_of_str,
    dpkg_package_exists, parse_custom_option_values,
    parse_custom_option_values_input_channels_json, return_measurement_info)

logger = logging.getLogger('aot.aot_flask.routes_input')

blueprint = Blueprint('routes_input',
                      __name__,
                      static_folder='../static',
                      template_folder='../templates')

def _load_map_overlays(map_uuid):
    collection = {'type': 'FeatureCollection', 'features': []}
    if not map_uuid:
        return collection
    try:
        overlays = GeoShape.query.filter_by(geo_id=map_uuid).all()
        features = []
        for ov in overlays:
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
            features.append(feat)
            
        if features:
            collection['features'] = features
    except Exception:
        pass
    return collection


@blueprint.context_processor
@flask_login.login_required
def inject_dictionary():
    # inject_variables 는 routes_static 의 app_context_processor 로 모든 렌더에
    # 이미 실린다. 여기서 다시 부르면 같은 값을 한 번 더 계산한다(설정 모달
    # 조각 하나에 SQL 약 25문). 로그인 확인만 남긴다.
    return {}


@blueprint.route('/i2c_scan')
@flask_login.login_required
def page_i2c_scan():
    """I2C 버스를 스캔해 응답한 주소를 돌려준다(네이티브 설치 전용)."""
    from aot.utils.system_environment import detect as detect_env
    env = detect_env()
    if (env.get('platform_type') == 'docker' or
            not env.get('capabilities', {}).get('i2c')):
        return jsonify({'ok': False, 'error': 'unsupported'})
    try:
        bus = int(request.args.get('bus', 1))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'bad_bus'}), 400
    from aot.aot_flask.utils import utils_i2c_scan
    return jsonify(utils_i2c_scan.scan_bus(bus))


@blueprint.route('/input_submit', methods=['POST'])
@flask_login.login_required
def page_input_submit():
    """Submit form for Data page"""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }
    page_refresh = False
    action_id = None
    input_id = None
    duplicated_input_id = ''
    dep_unmet = ''
    dep_name = ''
    dep_list = []
    dep_message = ''

    try:
        clean_request_form = utils_general.sanitize_form(request.form)
        logger.debug("Received formdata keys: %s", list(clean_request_form.keys()))

        form_actions = forms_action.Actions(formdata=clean_request_form)
        form_add_input = forms_input.InputAdd(formdata=clean_request_form)
        form_mod_input = forms_input.InputMod(formdata=clean_request_form)

        if not utils_general.user_has_permission('edit_controllers'):
            messages["error"].append("Your permissions do not allow this action")

        if not messages["error"]:
            if form_add_input.input_add.data:
                # Get current tab_id from request
                tab_id = request.args.get('tab_id', None)
                if not tab_id:
                    # 화면(`page_input`)은 스코프로 걸러진 탭을 보여준다. 제출의
                    # 기본값도 같은 기준이어야 한다 — 전역 position 0 을 쓰면
                    # 사용자가 보고 있던 탭이 아닌 남의 탭이 대상이 되어,
                    # 조작할 수 없다며 거부된다.
                    current_tab = (TabService.default_visible_tab('input') or
                                   TabService.get_default_tab('input'))
                    tab_id = current_tab.unique_id if current_tab else None

                (messages,
                 dep_name,
                 dep_list,
                 dep_message,
                 input_id) = utils_input.input_add(form_add_input, tab_id)
                if dep_list:
                    dep_unmet = form_add_input.input_type.data.split(',')[0]
            elif form_mod_input.input_duplicate.data:
                messages, input_id = utils_input.input_duplicate(
                    form_mod_input)
                duplicated_input_id = form_mod_input.input_id.data
            else:
                input_id = form_mod_input.input_id.data
                if form_mod_input.input_mod.data:
                    messages, page_refresh = utils_input.input_mod(
                        form_mod_input, clean_request_form)
                elif form_mod_input.input_delete.data:
                    messages = utils_input.input_del(
                        form_mod_input.input_id.data)
                elif form_mod_input.input_activate.data:
                    messages = utils_input.input_activate(form_mod_input)
                elif form_mod_input.input_deactivate.data:
                    messages = utils_input.input_deactivate(form_mod_input)
                elif form_mod_input.input_acquire_measurements.data:
                    messages = utils_input.force_acquire_measurements(
                        form_mod_input.input_id.data)

                # Actions
                elif form_actions.add_action.data:
                    (messages,
                     dep_name,
                     dep_list,
                     action_id,
                     page_refresh,
                     dep_message) = utils_action.action_add(form_actions)
                    if dep_list:
                        dep_unmet = form_actions.action_type.data
                    input_id = form_actions.device_id.data
                elif form_actions.save_action.data:
                    messages = utils_action.action_mod(
                        form_actions, clean_request_form)
                    input_id = form_actions.device_id.data
                elif form_actions.delete_action.data:
                    messages = utils_action.action_del(form_actions)
                    page_refresh = True
                    input_id = form_actions.device_id.data
                    action_id = form_actions.action_id.data

                # Custom action
                else:
                    custom_button = False
                    for key in clean_request_form.keys():
                        if key.startswith('custom_button_'):
                            custom_button = True
                            break
                    if custom_button:
                        messages = utils_general.custom_command(
                            "Input",
                            parse_input_information(),
                            form_mod_input.input_id.data,
                            clean_request_form)
                    else:
                        messages["error"].append("Unknown function directive")
    except Exception as e:
        logger.exception("page_input_submit unexpected error")
        messages["error"].append(str(e))

    return jsonify(data={
        'action_id': action_id,
        'input_id': input_id,
        'duplicated_input_id': duplicated_input_id,
        'dep_name': dep_name,
        'dep_list': dep_list,
        'dep_unmet': dep_unmet,
        'dep_message': dep_message,
        'messages': messages,
        "page_refresh": page_refresh
    })


@blueprint.route('/save_input_layout', methods=['POST'])
def save_input_layout():
    """Save positions of inputs."""
    if not utils_general.user_has_permission('edit_controllers'):
        return redirect(url_for('routes_general.home'))
    data = request.get_json()
    # Sort by reported y, then re-rank to sequential ints to eliminate ties.
    # Without this, multiple cards can share the same position_y (especially
    # newly-created ones), making ORDER BY position_y nondeterministic and
    # the rendered card order unstable across reloads.
    items = [d for d in data if 'id' in d and 'y' in d]
    items.sort(key=lambda d: (d['y'], d['id']))
    for rank, each_input in enumerate(items):
        input_mod = Input.query.filter(
            Input.unique_id == each_input['id']).first()
        if input_mod:
            input_mod.position_y = rank
    db.session.commit()
    return "success"


@blueprint.route('/input', methods=('GET', 'POST'))
@flask_login.login_required
@trace_modal('input')
def page_input():
    """Display Data page options."""
    input_type = request.args.get('input_type', None)
    input_id = request.args.get('input_id', None)
    action_id = request.args.get('action_id', None)

    # ===== TAB SYSTEM INTEGRATION =====
    tab_id = request.args.get('tab_id', None)
    # 조작할 수 없는 탭은 목록에서 뺀다(그룹 스코프).
    # ⚠ 정보 격리가 아니다 — 그 장치들의 값은 대시보드·지도로 여전히 보인다.
    tabs = TabService.visible_tabs_for_page('input')

    if tab_id:
        current_tab = TabService.get_tab_by_id(tab_id)
        # URL 로 스코프 밖 탭을 직접 지정하면 보이는 탭으로 되돌린다 — 여기서
        # 그대로 열면 목록에 없는 탭이 열려 있는 모순된 화면이 된다.
        if not current_tab or current_tab not in tabs:
            current_tab = TabService.default_visible_tab('input')
    else:
        current_tab = TabService.default_visible_tab('input')

    if not current_tab:
        # Fallback: Tab 테이블이 비어있는 경우
        logger.warning("No default tab found for input page")
        input_dev = Input.query.order_by(Input.position_y, Input.id).all()
    else:
        # Migrate legacy NULL tab_id entries to the default tab (runs only while nulls exist)
        null_count = Input.query.filter(Input.tab_id.is_(None)).count()
        if null_count:
            default_tab = TabService.get_default_tab('input')
            Input.query.filter(Input.tab_id.is_(None)).update({'tab_id': default_tab.unique_id})
            db.session.commit()

        input_dev = Input.query.filter(
            Input.tab_id == current_tab.unique_id
        ).order_by(Input.position_y, Input.id).all()

    from aot.utils.device_blueprint import exclude_transport_inputs
    input_dev = exclude_transport_inputs(input_dev)

    each_input = None
    each_action = None

    if input_type in ['entry', 'options', 'actions']:
        each_input = Input.query.filter(Input.unique_id == input_id).first()

        # Fragment templates dereference each_input (e.g. render_device_map uses
        # custom_options_values_inputs[each_input.unique_id]); a missing/invalid
        # input_id must return a clean 404 rather than a Jinja 500.
        if not each_input:
            return "Input not found", 404

        if input_type == 'actions' and action_id:
            each_action = Actions.query.filter(
                Actions.unique_id == action_id).first()

    # 설정 모달 조각(options)은 이 장치 하나와 템플릿이 실제로 쓰는 값만 만든다.
    # 나머지 전체 목록·선택지는 템플릿이 처음 쓸 때 계산한다(Lazy).
    is_opt = input_type == 'options'

    def defer(fn):
        return Lazy(fn) if is_opt else fn()

    if is_opt:
        # 템플릿은 `each_action.function_id == each_input.unique_id` 만 쓴다.
        action = Actions.query.filter(
            Actions.function_id == each_input.unique_id).all()
        input_channel = InputChannel.query.filter(
            InputChannel.input_id == each_input.unique_id).all()
    else:
        action = Actions.query.all()
        input_channel = InputChannel.query.all()
    function = defer(lambda: CustomController.query.all())
    method = defer(lambda: Method.query.all())
    measurement = defer(lambda: Measurement.query.all())
    misc = Misc.query.first()
    output = defer(lambda: Output.query.all())
    output_channel = defer(lambda: OutputChannel.query.all())
    pid = defer(lambda: PID.query.all())
    user = defer(lambda: User.query.all())
    unit = Unit.query.all()

    display_order_input = csv_to_list_of_str(DisplayOrder.query.first().inputs)

    form_add_input = forms_input.InputAdd()
    form_mod_input = forms_input.InputMod()
    form_actions = forms_action.Actions()

    dict_inputs = parse_input_information()
    dict_actions = parse_action_information()

    # A device whose driver is not installed on this system (a driver kept out of
    # this tree, or removed) has no option list to draw: the form templates index
    # dict_inputs by the driver name and fail mid-render with a 500. Answer like a
    # missing input instead — the page shows its usual "could not load settings"
    # in the card and the user can retry; the row itself is left untouched.
    if input_type == 'options' and each_input.device not in dict_inputs:
        logger.warning("input %s: driver '%s' is not installed here — no settings form",
                       each_input.unique_id, each_input.device)
        return "Input driver not installed", 404

    # 소속 장치 배지(설계 6.3/8/9) — primary(parent_device_id) + secondary
    # (DeviceMember) 를 합쳐 카드마다 배지가 0개 이상 나올 수 있다. 장치
    # 개수가 적어 전체를 한 번에 읽어 두는 편이 N+1보다 싸다.
    dict_device_names = parent_device_names()
    dict_member_devices = member_device_map('input')

    # Generate custom options for ALL inputs (not just filtered by tab)
    # This is needed because templates may reference inputs from other tabs
    # options 는 템플릿이 이 장치의 값만 인덱싱하므로 이 장치만 파싱한다.
    all_inputs = [each_input] if is_opt else Input.query.all()
    custom_options_values_inputs = parse_custom_option_values(
        all_inputs, dict_controller=dict_inputs)
    custom_options_values_input_channels = parse_custom_option_values_input_channels_json(
        input_channel, dict_controller=dict_inputs, key_name='custom_channel_options')
    
    # Initialize empty dicts for all inputs to prevent template KeyError
    # NOTE: use a distinct loop variable — reusing `each_input` here would
    # clobber the device selected at line ~252 (for entry/options/actions
    # fragment requests), causing the wrong device's settings to render.
    for each_input_init in all_inputs:
        if each_input_init.unique_id not in custom_options_values_input_channels:
            custom_options_values_input_channels[each_input_init.unique_id] = {}

    custom_options_values_actions = {}
    for each_action_dev in action:
        try:
            custom_options_values_actions[each_action_dev.unique_id] = json.loads(each_action_dev.custom_options)
        except Exception:
            custom_options_values_actions[each_action_dev.unique_id] = {}

    custom_commands = {}
    for each_input_dev in input_dev:
        if each_input_dev.device in dict_inputs and 'custom_commands' in dict_inputs[each_input_dev.device]:
            custom_commands[each_input_dev.device] = True

    # Generate dict that incorporate user-added measurements/units
    dict_outputs = parse_output_information()
    dict_units = add_custom_units(unit)
    dict_measurements = add_custom_measurements(measurement)

    # Map each device measurement -> its effective unit key (accounting for
    # conversion/rescale). Lets the entry card render the live measurement's
    # unit symbol, mirroring the live-measurements page. Also group enabled
    # measurements by device here (one query for every card) instead of each
    # card in input_entry.html running its own DeviceMeasurements query
    # (N+1 — was adding a per-card DB round trip to the page's TTFB).
    def _measure_units_and_enabled():
        units, enabled = {}, {}
        # One read of the conversion table, not one per measurement (503 rows).
        conversion_by_id = {c.unique_id: c for c in Conversion.query.all()}
        for each_measurement in DeviceMeasurements.query.all():
            conversion = conversion_by_id.get(each_measurement.conversion_id)
            _, m_unit, _ = return_measurement_info(each_measurement, conversion)
            units[each_measurement.unique_id] = m_unit
            if each_measurement.is_enabled:
                enabled.setdefault(
                    each_measurement.device_id, []).append(each_measurement)
        return units, enabled

    if is_opt:
        # options 템플릿은 두 값을 쓰지 않는다(측정 503개 × 변환 조회). 쓰일 때만 한 번 계산.
        _mu = Lazy(_measure_units_and_enabled)
        dict_measure_units = Lazy(lambda: _mu.value[0])
        dict_input_measurements_enabled = Lazy(lambda: _mu.value[1])
    else:
        dict_measure_units, dict_input_measurements_enabled = _measure_units_and_enabled()

    # Generate Action dropdown for use with Inputs
    choices_actions = []
    list_actions_sorted = generate_form_action_list(dict_actions, application=["inputs"])
    for name in list_actions_sorted:
        choices_actions.append((name, dict_actions[name]['name']))

    # Generate choices for dropdowns (Cross-tab enabled)
    all_inputs = defer(lambda: Input.query.all())
    all_outputs = defer(lambda: Output.query.all())
    all_functions = defer(lambda: CustomController.query.all())
    # select_device 커스텀 옵션이 있는 액션마다 gridstack_action_base.html /
    # Custom_Options.html 이 반복 실행하던 6테이블 전체스캔(N+1)을 없애기 위해
    # 여기서 한 번만 조회해 컨텍스트로 넘긴다.
    all_pids = defer(lambda: PID.query.all())
    all_triggers = defer(lambda: Trigger.query.all())
    all_cameras = defer(lambda: Camera.query.all())

    choices_function = defer(lambda: utils_general.choices_functions(
        val(all_functions), dict_units, dict_measurements))
    choices_input = defer(lambda: utils_general.choices_inputs(
        val(all_inputs), dict_units, dict_measurements))
    choices_method = defer(lambda: utils_general.choices_methods(val(method)))
    choices_output = defer(lambda: utils_general.choices_outputs(
        val(all_outputs), OutputChannel, dict_outputs, dict_units, dict_measurements))
    choices_output_channels = defer(lambda: utils_general.choices_outputs_channels(
        val(output), val(output_channel), dict_outputs))
    choices_output_channels_measurements = defer(
        lambda: utils_general.choices_outputs_channels_measurements(
            val(output), OutputChannel, dict_outputs, dict_units, dict_measurements))
    choices_pid = defer(lambda: utils_general.choices_pids(
        val(pid), dict_units, dict_measurements))
    choices_pid_devices = defer(lambda: utils_general.choices_pids_devices(val(pid)))
    choices_unit = utils_general.choices_units(unit)
    choices_measurement = defer(
        lambda: utils_general.choices_measurements(val(measurement)))
    choices_measurements_units = defer(
        lambda: utils_general.choices_measurements_units(val(measurement), unit))

    # Create dict of Input names for ALL inputs (not just filtered by tab)
    # This is needed because templates may reference inputs from other tabs
    def _names_input():
        names = {}
        for each_element in val(all_inputs):
            names[each_element.unique_id] = '[{id:02d}] ({uid}) {name}'.format(
                id=each_element.id,
                uid=each_element.unique_id.split('-')[0],
                name=each_element.name)
        return names

    names_input = defer(_names_input)

    # Create list of file names from the input_options directory
    # Used in generating the correct options for each input controller
    input_templates = []
    input_path = os.path.join(
        INSTALL_DIRECTORY,
        'aot/aot_flask/templates/pages/data_options/input_options')
    for (_, _, file_names) in os.walk(input_path):
        input_templates.extend(file_names)
        break

    # Compile a list of 1-wire devices
    devices_1wire = []
    if os.path.isdir(PATH_1WIRE):
        for each_name in os.listdir(PATH_1WIRE):
            if 'bus' not in each_name and '-' in each_name:
                devices_1wire.append(
                    {'name': each_name, 'value': each_name.split('-')[1]}
                )

    # Compile a list of 1-wire devices (using ow-shell)
    # Cached to improve performance
    from aot.aot_flask.utils.utils_cache_hardware import get_cached_1wire_devices
    devices_1wire_ow_shell = []
    if Input.query.filter(Input.device == "DS18B20_OWS").count():
        devices_1wire_ow_shell = get_cached_1wire_devices()

    # Find FTDI devices
    # Cached to improve performance
    from aot.aot_flask.utils.utils_cache_hardware import get_cached_ftdi_devices
    ftdi_devices = get_cached_ftdi_devices()

    # 지도 목록 (입력/옵션 공통)
    map_configs = []
    map_config_id = ''
    try:
        # [P3] 모든 지도가 동등하다 — is_device_owned 분기 폐기.
        map_configs = GeoMap.query.all()
    except Exception:
        map_configs = []

    map_overlays = {"type": "FeatureCollection", "features": []}

    if not input_type:
        return render_template('pages/input.html',
                               input_picker=utils_device_catalog.input_picker_data(),
                               # ===== TAB PARAMETERS =====
                               tabs=tabs,
                               current_tab=current_tab,
                               # ==========================
                               and_=and_,
                               action=action,
                               choices_actions=choices_actions,
                               choices_function=choices_function,
                               choices_input=choices_input,
                               choices_output=choices_output,
                               choices_measurement=choices_measurement,
                               choices_measurements_units=choices_measurements_units,
                               choices_method=choices_method,
                               choices_output_channels=choices_output_channels,
                               choices_output_channels_measurements=choices_output_channels_measurements,
                               choices_pid=choices_pid,
                               choices_pid_devices=choices_pid_devices,
                               choices_unit=choices_unit,
                               custom_commands=custom_commands,
                               custom_options_values_actions=custom_options_values_actions,
                               custom_options_values_inputs=custom_options_values_inputs,
                               custom_options_values_input_channels=custom_options_values_input_channels,
                               dict_actions=dict_actions,
                               dict_device_names=dict_device_names,
                               dict_member_devices=dict_member_devices,
                               dict_inputs=dict_inputs,
                               dict_measurements=dict_measurements,
                               dict_measure_units=dict_measure_units,
                               dict_input_measurements_enabled=dict_input_measurements_enabled,
                               dict_units=dict_units,
                               display_order_input=display_order_input,
                               map_configs=map_configs,
                               map_config_id=map_config_id,
                               form_actions=form_actions,
                               form_add_input=form_add_input,
                               form_mod_input=form_mod_input,
                               ftdi_devices=ftdi_devices,
                               input_channel=input_channel,
                               input_templates=input_templates,
                               misc=misc,
                               names_input=names_input,
                               output=output,
                               output_types=output_types(),
                               pid=pid,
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
                               user=user,
                               devices_1wire_ow_shell=devices_1wire_ow_shell,
                               devices_1wire=devices_1wire,
                               input_dev=input_dev,
                               map_overlays=map_overlays)
    elif input_type == 'entry':
        if not each_input:
            return "Input not found", 404

        map_configs = []
        map_config_id = ''
        try:
            # [P3] 모든 지도가 동등하다 — is_device_owned 분기 폐기.
            map_configs = GeoMap.query.all()
        except Exception:
            map_configs = []
        return render_template('pages/data_options/input_entry.html',
                               # ===== TAB PARAMETERS =====
                               tabs=tabs,
                               current_tab=current_tab,
                               # ==========================
                               and_=and_,
                               action=action,
                               choices_actions=choices_actions,
                               choices_function=choices_function,
                               choices_input=choices_input,
                               choices_output=choices_output,
                               choices_measurement=choices_measurement,
                               choices_measurements_units=choices_measurements_units,
                               choices_method=choices_method,
                               choices_output_channels=choices_output_channels,
                               choices_output_channels_measurements=choices_output_channels_measurements,
                               choices_pid=choices_pid,
                               choices_pid_devices=choices_pid_devices,
                               choices_unit=choices_unit,
                               custom_commands=custom_commands,
                               custom_options_values_actions=custom_options_values_actions,
                               custom_options_values_inputs=custom_options_values_inputs,
                               custom_options_values_input_channels=custom_options_values_input_channels,
                               dict_actions=dict_actions,
                               dict_device_names=dict_device_names,
                               dict_member_devices=dict_member_devices,
                               dict_inputs=dict_inputs,
                               dict_measurements=dict_measurements,
                               dict_measure_units=dict_measure_units,
                               dict_input_measurements_enabled=dict_input_measurements_enabled,
                               dict_units=dict_units,
                               display_order_input=display_order_input,
                               each_input=each_input,
                               form_actions=form_actions,
                               form_add_input=form_add_input,
                               form_mod_input=form_mod_input,
                               map_configs=map_configs,
                               map_config_id=map_config_id,
                               ftdi_devices=ftdi_devices,
                               input_channel=input_channel,
                               input_templates=input_templates,
                               misc=misc,
                               names_input=names_input,
                               output=output,
                               output_types=output_types(),
                               pid=pid,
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
                               user=user,
                               devices_1wire_ow_shell=devices_1wire_ow_shell,
                               devices_1wire=devices_1wire,
                               map_overlays=map_overlays)
    elif input_type == 'options':
        map_configs = []
        try:
            # [P3] 모든 지도가 동등하다 — is_device_owned 분기 폐기.
            map_configs = GeoMap.query.all()
        except Exception:
            map_configs = []
        map_config_id = ''
        map_overlays = {"type": "FeatureCollection", "features": []}
        if each_input:
            # [P1] GET 은 지도를 만들지도 저장하지도 않는다. 읽기 요청이
            # DB 를 바꾸던 경로가 빈 지도 91% 의 원인이었다(원칙 4).
            # 배치된 지도가 있으면 그 지도를 읽고, 없으면 빈 상태로 둔다.
            # [P2] 배치된 지도는 마커에서 파생한다 — 장치 행의
            # map_config_id 컬럼은 읽지 않는다(device_membership 이 정본).
            map_config_id = map_for_device(each_input.unique_id) or ''
            if map_config_id:
                map_overlays = _load_map_overlays(map_config_id)

        return render_template('pages/data_options/input_options.html',
                               map_configs=map_configs,
                               map_config_id=map_config_id,
                               and_=and_,
                               action=action,
                               choices_actions=choices_actions,
                               choices_function=choices_function,
                               choices_input=choices_input,
                               choices_output=choices_output,
                               choices_measurement=choices_measurement,
                               choices_measurements_units=choices_measurements_units,
                               choices_method=choices_method,
                               choices_output_channels=choices_output_channels,
                               choices_output_channels_measurements=choices_output_channels_measurements,
                               choices_pid=choices_pid,
                               choices_pid_devices=choices_pid_devices,
                               choices_unit=choices_unit,
                               custom_commands=custom_commands,
                               custom_options_values_actions=custom_options_values_actions,
                               custom_options_values_inputs=custom_options_values_inputs,
                               custom_options_values_input_channels=custom_options_values_input_channels,
                               dict_actions=dict_actions,
                               dict_inputs=dict_inputs,
                               dict_measurements=dict_measurements,
                               dict_measure_units=dict_measure_units,
                               dict_units=dict_units,
                               display_order_input=display_order_input,
                               each_input=each_input,
                               form_actions=form_actions,
                               form_add_input=form_add_input,
                               form_mod_input=form_mod_input,
                               ftdi_devices=ftdi_devices,
                               input_channel=input_channel,
                               input_templates=input_templates,
                               misc=misc,
                               names_input=names_input,
                               output=output,
                               output_types=output_types(),
                               pid=pid,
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
                               user=user,
                               devices_1wire_ow_shell=devices_1wire_ow_shell,
                               devices_1wire=devices_1wire,
                               map_overlays=map_overlays,
                               tabs=tabs,
                               current_tab=current_tab)
    elif input_type == 'actions':
        if not each_action:
            return "Action not found", 404
        return render_template('pages/data_options/input_actions.html',
                               and_=and_,
                               action=action,
                               choices_actions=choices_actions,
                               choices_function=choices_function,
                               choices_input=choices_input,
                               choices_output=choices_output,
                               choices_measurement=choices_measurement,
                               choices_measurements_units=choices_measurements_units,
                               choices_method=choices_method,
                               choices_output_channels=choices_output_channels,
                               choices_output_channels_measurements=choices_output_channels_measurements,
                               choices_pid=choices_pid,
                               choices_pid_devices=choices_pid_devices,
                               choices_unit=choices_unit,
                               custom_commands=custom_commands,
                               custom_options_values_actions=custom_options_values_actions,
                               custom_options_values_inputs=custom_options_values_inputs,
                               custom_options_values_input_channels=custom_options_values_input_channels,
                               dict_actions=dict_actions,
                               dict_inputs=dict_inputs,
                               dict_measurements=dict_measurements,
                               dict_measure_units=dict_measure_units,
                               dict_units=dict_units,
                               display_order_input=display_order_input,
                               each_action=each_action,
                               each_input=each_input,
                               form_actions=form_actions,
                               form_add_input=form_add_input,
                               form_mod_input=form_mod_input,
                               ftdi_devices=ftdi_devices,
                               input_channel=input_channel,
                               input_templates=input_templates,
                               misc=misc,
                               names_input=names_input,
                               output=output,
                               output_types=output_types(),
                               pid=pid,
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
                               user=user,
                               devices_1wire_ow_shell=devices_1wire_ow_shell,
                               devices_1wire=devices_1wire)
