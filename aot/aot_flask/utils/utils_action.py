# -*- coding: utf-8 -*-
import logging
import json

import sqlalchemy
from flask import current_app
from flask_babel import gettext as _

from aot.config_translations import TRANSLATIONS
from aot.databases.models import Actions
from aot.aot_flask.extensions import db
from aot.aot_flask.utils.utils_general import custom_options_return_json
from aot.aot_flask.utils.utils_general import delete_entry_with_id
from aot.aot_flask.utils.utils_general import return_dependencies
from aot.utils.actions import parse_action_information
from aot.utils.actions import which_controller

logger = logging.getLogger(__name__)


def action_add(form, request_form=None):
    """Add an action.

    Returns (messages, dep_name, dep_list, action_id, page_refresh, dep_message).
    """
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }
    action_id = None
    list_unmet_deps = []
    dep_name = ""
    page_refresh = False

    if not current_app.config['TESTING']:
        dep_unmet, _unused, dep_message = return_dependencies(form.action_type.data)
        if dep_unmet:
            for each_dep in dep_unmet:
                list_unmet_deps.append(each_dep[3])
            messages["error"].append(
                f"{form.action_type.data} " + _("has unmet dependencies. They must be installed before the action can be added."))
            dep_name = form.action_type.data

            return messages, dep_name, list_unmet_deps, None, False, dep_message

    dict_actions = parse_action_information()
    # ⚠ 버리는 값을 `_` 로 받지 말 것 — 이 함수가 위에서 쓰는 `_(...)`(gettext)와
    #   같은 이름이라, 의존성 미충족 분기가 UnboundLocalError 로 죽는다.
    controller_type, controller_table, _unused_ctrl = which_controller(form.device_id.data)

    if controller_type not in ['Conditional', 'Trigger', 'Function', 'Input']:
        messages["error"].append(_("Invalid controller type: {}").format(controller_type))

    if controller_type:
        controller = controller_table.query.filter(
            controller_table.unique_id == form.device_id.data).first()
        try:
            if controller and controller.is_activated:
                messages["error"].append(_("Deactivate controller before adding actions."))
        except Exception:
            pass  # is_activated doesn't exist

    if form.action_type.data == '':
        messages["error"].append(_("An action must be selected."))

    try:
        new_action = Actions()
        new_action.function_id = form.device_id.data
        new_action.function_type = form.function_type.data
        new_action.action_type = form.action_type.data

        #
        # Custom Options
        #

        # Generate string to save from custom options
        messages["error"], custom_options = custom_options_return_json(
            messages["error"], dict_actions, device=form.action_type.data, use_defaults=True)
        
        # Parse time fields if present (for Sequence Actions) from request_form
        try:
            options_dict = json.loads(custom_options) if custom_options else {}

            # Handle Sequence Action Fields from request_form
            if request_form:
                for key in ['sequence_mode', 'action_duration', 'action_duration_id', 'group_name',
                            'total_lead', 'total_lag']:
                    if key in request_form:
                        value = request_form[key]

                        if key == 'group_name':
                            options_dict[key] = value.strip()
                        elif key in ('action_duration', 'total_lead', 'total_lag') and value:
                            from aot.utils.time_utils import parse_flexible_time
                            parsed = parse_flexible_time(value)
                            if parsed:
                                options_dict[key] = parsed['total_seconds']
                            else:
                                options_dict[key] = value
                        else:
                            options_dict[key] = value

            # Set initial position to end of current action list so GridStack
            # places the new item at the bottom instead of y=0.
            try:
                existing = Actions.query.filter_by(function_id=form.device_id.data).all()
                max_pos = -1
                for ea in existing:
                    try:
                        ea_opts = json.loads(ea.custom_options) if ea.custom_options else {}
                        pos = ea_opts.get('gridstack_y')
                        if pos is not None:
                            max_pos = max(max_pos, int(pos))
                    except Exception:
                        pass
                options_dict['gridstack_y'] = max_pos + 1
            except Exception:
                pass

            custom_options = json.dumps(options_dict)
        except Exception as e:
            logger.warning(f"action_add option parsing failed: {e}")
        
        new_action.custom_options = custom_options

        if not messages["error"]:
            new_action.save()
            action_id = new_action.unique_id
            page_refresh = True
            messages["success"].append(_("Action added"))
            
            # Refresh if it's a Trigger Sequence
            from aot.aot_client import DaemonControl
            DaemonControl().refresh_daemon_trigger_settings(form.device_id.data)

    except sqlalchemy.exc.OperationalError as except_msg:
        messages["error"].append(str(except_msg))
    except sqlalchemy.exc.IntegrityError as except_msg:
        messages["error"].append(str(except_msg))
    except Exception as except_msg:
        messages["error"].append(str(except_msg))

    return messages, dep_name, list_unmet_deps, action_id, page_refresh, ''


def action_mod(form, request_form):
    """Modify an action."""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    mod_action = Actions.query.filter(
        Actions.unique_id == form.action_id.data).first()

    if not mod_action:
        messages["error"].append(_("Action not found."))
    else:
        # Parse custom options for action
        dict_actions = parse_action_information()
        if mod_action.action_type in dict_actions:
            # Preserve the drag-reorder position (gridstack_y) from the action's
            # existing custom_options before it is rebuilt from the form. It is
            # not a form field, so custom_options_return_json would otherwise
            # drop it and the sequence order would revert on the next re-render.
            try:
                _existing_opts = json.loads(mod_action.custom_options) if mod_action.custom_options else {}
            except Exception:
                _existing_opts = {}
            _preserved_gridstack_y = _existing_opts.get('gridstack_y')

            messages["error"], custom_options = custom_options_return_json(
                messages["error"], dict_actions, request_form, mod_dev=mod_action, device=mod_action.action_type)

            # Handle Sequence Action Fields
            try:
                options_dict = json.loads(custom_options) if custom_options else {}
            except Exception:
                options_dict = {}

            # Restore the preserved drag-reorder position.
            updated = False
            if _preserved_gridstack_y is not None and 'gridstack_y' not in options_dict:
                options_dict['gridstack_y'] = _preserved_gridstack_y
                updated = True

            for key in ['sequence_mode', 'action_duration', 'action_duration_id', 'group_name',
                        'total_lead', 'total_lag']:
                if key in request_form:
                    value = request_form[key]

                    # Parse durations/margins with flexible time parsing
                    if key == 'group_name':
                        options_dict[key] = value.strip()
                    elif key in ('action_duration', 'total_lead', 'total_lag') and value:
                        from aot.utils.time_utils import parse_flexible_time
                        parsed = parse_flexible_time(value)
                        if parsed:
                            options_dict[key] = parsed['total_seconds']
                        else:
                            options_dict[key] = value
                    else:
                        options_dict[key] = value

                    updated = True
            
            if updated:
                custom_options = json.dumps(options_dict)

            mod_action.custom_options = custom_options

            # 장치 그룹은 작동시간 하나를 공유한다 — 어느 멤버를 고쳤든 전원에게
            # 퍼뜨려야 불변식이 선다. AJAX 경로(function_sequence_update_action_duration)
            # 는 이미 그렇게 하는데 이 폼 저장 경로만 빠져 있었다: 그 결과 위젯에는
            # 그룹원끼리 다른 시간이 표시되지만 실제 실행은 대표 하나의 값만 쓰므로
            # (controller_trigger_sequence._build_slots), 화면의 시간 중 하나는
            # 거짓말이 됐다. 물리 제어 시간이라 현장에서 오판을 부른다.
            _group = (options_dict.get('group_name') or '').strip()
            _duration = options_dict.get('action_duration')
            if _group and 'action_duration' in request_form and _duration is not None:
                _members = Actions.query.filter(
                    Actions.function_id == mod_action.function_id,
                    Actions.unique_id != mod_action.unique_id
                ).all()
                for _member in _members:
                    try:
                        _mopts = json.loads(_member.custom_options) if _member.custom_options else {}
                    except Exception:
                        continue
                    if (_mopts.get('group_name') or '').strip() == _group:
                        _mopts['action_duration'] = _duration
                        _member.custom_options = json.dumps(_mopts)

    if not messages["error"]:
        try:
            db.session.commit()
            messages["success"].append(_("Action modified"))
            
            # Refresh if it's a Trigger Sequence
            from aot.aot_client import DaemonControl
            DaemonControl().refresh_daemon_trigger_settings(mod_action.function_id)
            
        except sqlalchemy.exc.OperationalError as except_msg:
            messages["error"].append(str(except_msg))
        except sqlalchemy.exc.IntegrityError as except_msg:
            messages["error"].append(str(except_msg))
        except Exception as except_msg:
            messages["error"].append(str(except_msg))

    return messages


def action_del(form):
    """Delete an action."""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    # `_` 로 받으면 함수 전체에서 gettext `_` 가 지역변수로 가려져, 아래
    # `_("Action deleted")` 가 모델 인스턴스 호출이 된다(행은 이미 지워진 뒤라
    # 화면에는 오류만 뜬다). `action_add` 가 같은 이유로 `_unused_ctrl` 을 쓴다.
    controller_type, _unused_table, controller_entry = which_controller(form.device_id.data)

    if (controller_type in ['conditional', 'function', 'input'] and  # Note: trigger controller types are not activated
            controller_entry and controller_entry.is_activated):
        messages["error"].append(
            _("Deactivate conditional controller before deleting actions."))

    if not messages["error"]:
        try:
            action_id = Actions.query.filter(
                Actions.unique_id == form.action_id.data).first().unique_id
            # 액션의 사용자 코드 파일(`action_input_python_code_<uuid>.py`)도
            # 함께 지운다 — 행을 지우기 전에(위 위젯 주석과 같은 이유).
            from aot.utils.code_verification import delete_python_file
            delete_python_file('action', action_id)
            delete_entry_with_id(
                Actions, action_id, flash_message=False)
            messages["success"].append(_("Action deleted"))
            
            # Refresh if it's a Trigger Sequence
            from aot.aot_client import DaemonControl
            DaemonControl().refresh_daemon_trigger_settings(form.device_id.data)
        except sqlalchemy.exc.OperationalError as except_msg:
            messages["error"].append(str(except_msg))
        except sqlalchemy.exc.IntegrityError as except_msg:
            messages["error"].append(str(except_msg))
        except Exception as except_msg:
            messages["error"].append(str(except_msg))

    return messages