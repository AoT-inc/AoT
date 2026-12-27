# -*- coding: utf-8 -*-
import json
import logging
import os

import sqlalchemy
from flask import flash
from flask_babel import gettext

from aot.config_translations import TRANSLATIONS
from aot.databases.models import CustomController
from aot.databases.models import DeviceMeasurements
from aot.databases.models import FunctionChannel
from aot.databases.models import Tab
from aot.aot_flask.extensions import db
from aot.aot_flask.utils import utils_measurement
from aot.aot_flask.utils.utils_general import controller_activate_deactivate
from aot.aot_flask.utils.utils_general import custom_channel_options_return_json
from aot.aot_flask.utils.utils_general import custom_options_return_json
from aot.aot_flask.utils.utils_general import delete_entry_with_id
from aot.aot_flask.utils.utils_general import sync_geo_device_name
from aot.utils.functions import device_module_names
from aot.utils.module_hooks import drain_flash
from aot.utils.functions import parse_function_information
from aot.utils.system_pi import parse_custom_option_values

logger = logging.getLogger(__name__)


def controller_mod(form_mod, request_form):
    """사용자 정의 컨트롤러 수정."""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": [],
        "name": None
    }

    # 그룹 스코프(A1b) — 대상이 정해진 **뒤에** 묻는다.
    #
    # 역할 게이트는 submit 핸들러 맨 위에 있어 어떤 장치인지 모른 채 통과한다
    # (설계 §1-A 표). 그래서 여기서 한 번 더 묻는다 — 옮기지 않고 여기에
    # 더하는 이유는, 옮기다 분기를 하나 빠뜨리면 **통과하는 게이트**가 되기
    # 때문이다(막혔다고 믿는 상태가 가장 나쁘다).
    from aot.aot_flask.access import scope
    if not scope.can_operate_device(form_mod.function_id.data):
        messages["error"].append(scope.deny_message())
        return messages, False
    page_refresh = False

    dict_controllers = parse_function_information()

    try:
        channels = FunctionChannel.query.filter(
            FunctionChannel.function_id == form_mod.function_id.data).all()
        mod_controller = CustomController.query.filter(
            CustomController.unique_id == form_mod.function_id.data).first()

        # [P1] 수정 시 지도 자동 생성 폐지(원칙 4).

        mod_without_deactivate = False
        if ('modify_settings_without_deactivating' in dict_controllers[mod_controller.device] and
                dict_controllers[mod_controller.device]['modify_settings_without_deactivating']):
            mod_without_deactivate = True

        if mod_controller.is_activated and not mod_without_deactivate:
            messages["error"].append("컨트롤러를 수정하기 전에 비활성화하세요.")
            return messages, page_refresh

        mod_controller.name = form_mod.name.data
        messages["name"] = form_mod.name.data
        from aot.aot_flask.utils.utils_function import duplicate_function_name_warning
        dup_warning = duplicate_function_name_warning(
            form_mod.name.data, exclude_id=mod_controller.unique_id)
        if dup_warning:
            messages["warning"].append(dup_warning)
        new_tab_id = request_form.get('tab_id')
        if new_tab_id and new_tab_id != mod_controller.tab_id:
            if Tab.query.filter(Tab.unique_id == new_tab_id).first():
                mod_controller.tab_id = new_tab_id
                messages["tab_id"] = new_tab_id
        mod_controller.log_level_debug = form_mod.log_level_debug.data
        # [L2] 위치 필드는 저장하지 않는다 — 배치(지도)가 정본.

        # 채널 활성화/비활성화 처리
        measurements = DeviceMeasurements.query.filter(
            DeviceMeasurements.device_id == form_mod.function_id.data).all()
        if form_mod.measurements_enabled.data:
            for each_measurement in measurements:
                if each_measurement.unique_id in form_mod.measurements_enabled.data:
                    each_measurement.is_enabled = True
                else:
                    each_measurement.is_enabled = False

        # 측정 설정 저장
        messages, page_refresh = utils_measurement.measurement_mod_form(
            messages, page_refresh, request_form)

        # 변수 측정 입력을 위한 채널 추가 또는 삭제
        if ('measurements_variable_amount' in dict_controllers[mod_controller.device] and
                dict_controllers[mod_controller.device]['measurements_variable_amount']):

            measurements = DeviceMeasurements.query.filter(
                DeviceMeasurements.device_id == form_mod.function_id.data)

            if measurements.count() != form_mod.num_channels.data:
                # 측정값/채널 삭제
                if form_mod.num_channels.data < measurements.count():
                    for index, each_channel in enumerate(measurements.all()):
                        if index + 1 >= measurements.count():
                            delete_entry_with_id(DeviceMeasurements,
                                                 each_channel.unique_id)

                    if ('channel_quantity_same_as_measurements' in dict_controllers[mod_controller.device] and
                            dict_controllers[mod_controller.device]["channel_quantity_same_as_measurements"]):
                        if form_mod.num_channels.data < len(channels):
                            for index, each_channel in enumerate(channels):
                                if index + 1 >= len(channels):
                                    delete_entry_with_id(FunctionChannel,
                                                         each_channel.unique_id)

                # 측정값/채널 추가
                elif form_mod.num_channels.data > measurements.count():
                    start_number = measurements.count()
                    for index in range(start_number, form_mod.num_channels.data):
                        new_measurement = DeviceMeasurements()
                        new_measurement.name = ""
                        new_measurement.device_id = mod_controller.unique_id
                        new_measurement.measurement = ""
                        new_measurement.unit = ""
                        new_measurement.channel = index
                        new_measurement.save()

                        if ('channel_quantity_same_as_measurements' in dict_controllers[mod_controller.device] and
                                dict_controllers[mod_controller.device]["channel_quantity_same_as_measurements"]):
                            new_channel = FunctionChannel()
                            new_channel.name = ""
                            new_channel.function_id = mod_controller.unique_id
                            new_channel.channel = index

                            messages["error"], custom_options = custom_channel_options_return_json(
                                messages["error"], dict_controllers, request_form,
                                mod_controller.unique_id, index,
                                device=mod_controller.device, use_defaults=True)
                            new_channel.custom_options = custom_options

                            new_channel.save()

        # 저장 전 사용자 지정 옵션 파싱
        try:
            custom_options_dict_presave = json.loads(mod_controller.custom_options)
        except Exception:
            logger.error("잘못된 JSON 형식")
            custom_options_dict_presave = {}

        custom_options_channels_dict_presave = {}
        for each_channel in channels:
            if each_channel.custom_options and each_channel.custom_options != "{}":
                custom_options_channels_dict_presave[each_channel.channel] = json.loads(
                    each_channel.custom_options)
            else:
                custom_options_channels_dict_presave[each_channel.channel] = {}

        # 저장 후 함수 및 채널에 대한 사용자 지정 옵션 파싱
        messages["error"], custom_options_json_postsave = custom_options_return_json(
            messages["error"], dict_controllers,
            request_form=request_form,
            mod_dev=mod_controller,
            device=mod_controller.device,
            use_defaults=True,
            custom_options=custom_options_dict_presave)
        custom_options_dict_postsave = json.loads(custom_options_json_postsave)
        # 지도 마커 값 저장(커스텀 컨트롤러는 별도 컬럼이 없으므로 custom_options에 보관)
        marker_icon = request_form.get('marker_icon')
        marker_color = request_form.get('marker_color')
        marker_size = request_form.get('marker_size')
        if marker_icon not in [None, '']:
            custom_options_dict_postsave['marker_icon'] = marker_icon
        if marker_color not in [None, '']:
            custom_options_dict_postsave['marker_color'] = marker_color
        if marker_size not in [None, '']:
            try:
                custom_options_dict_postsave['marker_size'] = int(marker_size)
            except Exception:
                pass

        custom_options_channels_dict_postsave = {}
        for each_channel in channels:
            messages["error"], custom_options_channels_json_postsave_tmp = custom_channel_options_return_json(
                messages["error"], dict_controllers, request_form,
                form_mod.function_id.data, each_channel.channel,
                device=mod_controller.device, use_defaults=False)
            custom_options_channels_dict_postsave[each_channel.channel] = json.loads(
                custom_options_channels_json_postsave_tmp)

        if 'execute_at_modification' in dict_controllers[mod_controller.device]:
            # 데이터베이스에 저장하기 전에 모듈에 사용자 지정 옵션 전달
            (messages,
             mod_controller,
             custom_options_dict,
             custom_options_channels_dict,
             refresh_page) = dict_controllers[mod_controller.device]['execute_at_modification'](
                messages,
                mod_controller,
                request_form,
                custom_options_dict_presave,
                custom_options_channels_dict_presave,
                custom_options_dict_postsave,
                custom_options_channels_dict_postsave)
            # 훅이 담아 둔 메시지(채널 삭제 등)는 웹 쪽인 여기서 띄운다 (module_hooks)
            for category, msg in drain_flash(messages):
                flash(gettext("%(msg)s", msg=msg), category)
            custom_options = json.dumps(custom_options_dict)  # 딕셔너리를 JSON 문자열로 변환
            custom_channel_options = custom_options_channels_dict
            if refresh_page:
                page_refresh = True
        else:
            # 모듈에 사용자 지정 옵션 전달하지 않음
            custom_options = json.dumps(custom_options_dict_postsave)
            custom_channel_options = custom_options_channels_dict_postsave

        # 최종적으로 함수 및 채널의 사용자 지정 옵션 저장
        mod_controller.custom_options = custom_options
        for each_channel in channels:
            if 'name' in custom_channel_options[each_channel.channel]:
                each_channel.name = custom_channel_options[each_channel.channel]['name']
            each_channel.custom_options = json.dumps(custom_channel_options[each_channel.channel])

        if not messages["error"]:
            db.session.commit()
            messages["success"].append(gettext("Controller modified"))
            sync_geo_device_name(mod_controller.unique_id, mod_controller.name)

    except sqlalchemy.exc.OperationalError as except_msg:
        messages["error"].append(str(except_msg))
    except sqlalchemy.exc.IntegrityError as except_msg:
        messages["error"].append(str(except_msg))
    except Exception as except_msg:
        messages["error"].append(str(except_msg))

    return messages, page_refresh


def controller_del(cond_id):
    """사용자 정의 컨트롤러 삭제."""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    # 그룹 스코프(A1b) — **부수 효과보다 먼저 막는다.**
    #
    # `delete_entry_with_id()` 의 초크포인트만으로는 부족하다는 것을 실측으로
    # 확인했다(2026-08-22): `output_del` 은 그 함수를 부르기 전에 측정값을
    # 지우고 바인딩을 끊으며, 반환값 0(거부)을 보지 않고 "삭제 성공" 을
    # 보고했다. 결과는 **출력은 남았는데 그 측정값·채널은 사라진** 부분 변경
    # 이고, 사용자는 성공 메시지를 봤다.
    #
    # 그래서 초크포인트는 **뒤를 받치는 것**이고 실제 경계는 여기다.
    from aot.aot_flask.access import scope
    if not scope.can_operate_device(cond_id):
        messages["error"].append(scope.deny_message())
        return messages

    cond = CustomController.query.filter(
        CustomController.unique_id == cond_id).first()

    # Matter 장치: 비활성화·행 삭제보다 먼저 본다. 하위가 아직 쓰이고 있으면
    # 아무것도 바꾸지 않고 멈춘다. 아니면 장치에서 AoT Fabric 을 빼고(안 그러면
    # 장치의 Fabric 자리가 남아 다른 생태계 추가를 막는다) 노드 없이는 동작할
    # 수 없는 하위 Input/Output 을 지운다. 서버에 닿지 않아도 삭제는 막지 않는다
    # — 경고로 알리고, 남은 노드는 설정 > Matter 에 고아로 보여 나중에 지울 수
    # 있다. docs/design/matter-controller.md §5-4.
    if cond.device == 'device_matter_node':
        from aot.aot_flask.utils.utils_matter import on_device_delete
        on_device_delete(cond, messages)
        if messages["error"]:
            # 하위가 아직 쓰이고 있다 — Fabric 을 떠나기 전에 멈춘다.
            return messages

    # 활성화된 경우 컨트롤러 비활성화
    if cond.is_activated:
        controller_deactivate(cond_id)


    try:
        if not messages["error"]:
            device_measurements = DeviceMeasurements.query.filter(
                DeviceMeasurements.device_id == cond_id).all()
            for each_measurement in device_measurements:
                delete_entry_with_id(
                    DeviceMeasurements,
                    each_measurement.unique_id,
                    flash_message=False)

            # [Phase C] 장치가 사라지면 바인딩을 끝낸다 — 도형은 미배정 슬롯으로
            # 남는다(위치 마커만 예외). 예전에는 이 경로가 도형을 아무것도
            # 정리하지 않아 고아 도형을 만들었다.
            from aot.space.device_binding import end_all_for_device
            end_all_for_device(cond_id)
            # 장치 화면(device panel)은 장치와 함께 지운다 — 장치 없이는 의미가 없다.
            from aot.databases.models import DevicePanel
            DevicePanel.query.filter_by(device_id=cond_id).delete(synchronize_session=False)
            delete_entry_with_id(
                CustomController, cond_id, flash_message=False)
            # [P3] 원칙 1 — 지도는 장치의 소유물이 아니다. 장치를 지워도 지도는
            # 남는다. 과거 이 호출이 장치 삭제로 공유 디자인 지도를 통째로
            # 지웠다(임실군 62도형). 지도 삭제는 geo/design 에서 명시적으로만.

            channels = FunctionChannel.query.filter(
                FunctionChannel.function_id == cond_id).all()
            for each_channel in channels:
                delete_entry_with_id(
                    FunctionChannel,
                    each_channel.unique_id,
                    flash_message=False)

            messages["success"].append(gettext("Controller deleted"))

            from aot.utils.code_verification import delete_python_file
            delete_python_file('conditional', cond.unique_id)

            db.session.commit()
    except sqlalchemy.exc.OperationalError as except_msg:
        messages["error"].append(str(except_msg))
    except sqlalchemy.exc.IntegrityError as except_msg:
        messages["error"].append(str(except_msg))
    except Exception as except_msg:
        messages["error"].append(str(except_msg))

    return messages


def controller_activate(controller_id):
    """사용자 정의 컨트롤러 활성화."""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": [],
        "period_status": None
    }

    function = CustomController.query.filter(
        CustomController.unique_id == controller_id).first()

    if not function:
        messages["error"].append("사용자 정의 컨트롤러를 찾을 수 없습니다.")
    else:
        dict_controllers = parse_function_information()
        custom_options_values_controllers = parse_custom_option_values(
            CustomController.query.all(), dict_controller=dict_controllers)

        if (controller_id in custom_options_values_controllers and
                'period_status' in custom_options_values_controllers[controller_id]):
            messages["period_status"] = custom_options_values_controllers[controller_id]['period_status']

        if ('enable_channel_unit_select' in dict_controllers[function.device] and
                dict_controllers[function.device]['enable_channel_unit_select']):
            device_measurements = DeviceMeasurements.query.filter(
                DeviceMeasurements.device_id == controller_id).all()
            for each_measure in device_measurements:
                if (None in [each_measure.measurement, each_measure.unit] or
                        "" in [each_measure.measurement, each_measure.unit]):
                    messages["error"].append(
                        "측정값 CH{} ({})의 측정값/단위가 설정되지 않았습니다. 모든 측정값에 대해 측정값과 단위를 설정해야 합니다.".format(
                            each_measure.channel, each_measure.name))

    messages = controller_activate_deactivate(
        messages, 'activate', 'Function', controller_id, flash_message=False)

    # 복합장치(Device) 활성화 연동(design plan Phase 4) — 장치 자신이 활성화된
    # 뒤에만 하위 Input 을 cascade 활성화한다. Output 은 대상이 아니다(위
    # cascade_activate_inputs docstring 참조). 일반 Custom Function 은
    # device_module_names() 에 없으므로 이 분기가 전혀 영향을 주지 않는다.
    if not messages["error"] and function and function.device in device_module_names():
        from aot.utils.device_blueprint import cascade_activate_inputs
        messages = cascade_activate_inputs(function, messages)

    if not messages["error"]:
        messages["success"].append(gettext("Controller activated"))

    return messages


def controller_deactivate(controller_id):
    """사용자 정의 컨트롤러 비활성화."""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    messages = controller_activate_deactivate(
        messages, 'deactivate', 'Function', controller_id, flash_message=False)

    if not messages["error"]:
        function = CustomController.query.filter(
            CustomController.unique_id == controller_id).first()
        if function and function.device in device_module_names():
            from aot.utils.device_blueprint import cascade_deactivate_inputs
            messages = cascade_deactivate_inputs(function, messages)

    if not messages["error"]:
        messages["success"].append(gettext("Controller deactivated"))

    return messages
