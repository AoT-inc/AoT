# -*- coding: utf-8 -*-
import logging
import os
import re
import stat
import subprocess
import threading
import time
import traceback
from tempfile import NamedTemporaryFile

import bcrypt
import flask_login
import sqlalchemy
from flask import flash
from flask import redirect
from flask import session
from flask import url_for
from flask_babel import gettext
from sqlalchemy import and_
from sqlalchemy import or_

from aot.utils import ai_shortcut
from aot.config import DAEMON_LOG_FILE
from aot.config import DEPENDENCY_INIT_FILE
from aot.config import DEPENDENCY_LOG_FILE
from aot.config import INSTALL_DIRECTORY
from aot.config import LANGUAGES
from aot.config import SQL_DATABASE_AOT
from aot.config import PATH_ACTIONS_CUSTOM
from aot.config import PATH_FUNCTIONS_CUSTOM
from aot.config import PATH_INPUTS_CUSTOM
from aot.config import PATH_OUTPUTS_CUSTOM
from aot.config import PATH_TEMPLATE_USER
from aot.config import PATH_WIDGETS_CUSTOM
from aot.config import UPGRADE_INIT_FILE
from aot.config_devices_units import MEASUREMENTS
from aot.config_devices_units import UNITS
from aot.config_translations import TRANSLATIONS
from aot.databases import set_api_key
from aot.utils import audit
from aot.utils.audit import audit_log
from aot.databases.models import AIGlobalSettings
from aot.databases.models import APIKey, Actions
from aot.databases.models import AIEntry
from aot.databases.models import Conditional
from aot.databases.models import Conversion
from aot.databases.models import CustomController
from aot.databases.models import Dashboard
from aot.databases.models import DeviceMeasurements
from aot.databases.models import DisplayOrder
from aot.databases.models import Input, InputChannel
from aot.databases.models import Measurement
from aot.databases.models import Misc
from aot.databases.models import NoteTags
from aot.databases.models import Notes
from aot.databases.models import Output
from aot.databases.models import OutputChannel
from aot.databases.models import PID
from aot.databases.models import Role
from aot.databases.models import SMTP
from aot.databases.models import Unit
from aot.databases.models import User
from aot.databases.models import Widget
from aot.aot_client import DaemonControl
from aot.aot_flask.extensions import db
from aot.aot_flask.routes_static import invalidate_misc_cache
from aot.aot_flask.utils import credential_rules
from aot.aot_flask.utils import utils_general
from aot.aot_flask.utils.utils_general import choices_measurements
from aot.aot_flask.utils.utils_general import choices_units
from aot.aot_flask.utils.utils_general import controller_activate_deactivate
from aot.aot_flask.utils.utils_general import delete_entry_with_id
from aot.aot_flask.utils.utils_general import flash_form_errors
from aot.aot_flask.utils.utils_general import form_error_messages
from aot.aot_flask.utils.utils_general import flash_success_errors
from aot.utils.actions import parse_action_information
from aot.utils.database import db_retrieve_table
from aot.utils.functions import parse_function_information
from aot.utils.inputs import parse_input_information
from aot.utils.layouts import update_layout
from aot.utils.modules import load_module_from_file
from aot.utils.service_control import (reload_frontend, restart_daemon,
                                       restart_frontend)
from aot.utils.outputs import parse_output_information
from aot.utils.send_data import send_email
from aot.utils.system_pi import all_conversions
from aot.utils.system_pi import assure_path_exists
from aot.utils.system_pi import base64_encode_bytes
from aot.utils.system_pi import cmd_output
from aot.utils.system_pi import raspi_config_available
from aot.utils.system_pi import set_user_grp
from aot.utils.utils import test_password
from aot.utils.utils import test_username
from aot.utils.widget_generate_html import generate_widget_html
from aot.utils.widgets import parse_widget_information

logger = logging.getLogger(__name__)

#
# User manipulation
#

def user_roles(form):
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }
    page_refresh = False

    if not messages["error"]:
        if form.user_role_add.data:
            new_role = Role()
            new_role.name = form.name.data
            new_role.view_logs = form.view_logs.data
            new_role.view_camera = form.view_camera.data
            new_role.view_stats = form.view_stats.data
            new_role.view_settings = form.view_settings.data
            new_role.edit_users = form.edit_users.data
            new_role.edit_settings = form.edit_settings.data
            new_role.edit_controllers = form.edit_controllers.data
            new_role.edit_plots = form.edit_plots.data
            new_role.use_ai_chat = form.use_ai_chat.data
            new_role.reset_password = form.reset_password.data
            new_role.bypass_group_scope = form.bypass_group_scope.data
            try:
                new_role.save()
                page_refresh = True
                messages["success"].append('{action} {controller}'.format(
                    action=TRANSLATIONS['add']['title'],
                    controller=gettext("User Role")))
            except sqlalchemy.exc.OperationalError as except_msg:
                messages["error"].append(except_msg)
            except sqlalchemy.exc.IntegrityError as except_msg:
                messages["error"].append(except_msg)
        elif form.user_role_save.data:
            mod_role = Role.query.filter(
                Role.unique_id == form.role_id.data).first()
            mod_role.view_logs = form.view_logs.data
            mod_role.view_camera = form.view_camera.data
            mod_role.view_stats = form.view_stats.data
            mod_role.view_settings = form.view_settings.data
            mod_role.edit_users = form.edit_users.data
            mod_role.edit_settings = form.edit_settings.data
            mod_role.edit_controllers = form.edit_controllers.data
            mod_role.edit_plots = form.edit_plots.data
            mod_role.use_ai_chat = form.use_ai_chat.data
            mod_role.reset_password = form.reset_password.data

            # **마지막 면제 역할을 풀지 못하게 한다.** 면제 역할이 하나도 없는
            # 상태에서 자원에 그룹을 처음 붙이면, 그 자원을 조작할 수 있는
            # 사람이 아무도 없게 된다(관리자 포함) — 그리고 그 상태를 되돌릴
            # 화면도 그 사람이 열 수 없다.
            #
            # 그룹을 쓰지 않는 설치에서는 아무것도 잠기지 않지만, 그때 풀어
            # 두면 나중에 그룹을 켜는 순간 잠긴다. 그래서 grant 유무와
            # 무관하게 막는다.
            if mod_role.bypass_group_scope and not form.bypass_group_scope.data:
                others = Role.query.filter(
                    Role.bypass_group_scope.is_(True),
                    Role.id != mod_role.id).count()
                if not others:
                    messages["error"].append(gettext(
                        "At least one role must keep access to all groups. "
                        "Grant it to another role first."))
                    db.session.rollback()
                    return messages, page_refresh
            mod_role.bypass_group_scope = form.bypass_group_scope.data
            db.session.commit()
            messages["success"].append('{action} {controller}'.format(
                action=TRANSLATIONS['modify']['title'],
                controller=gettext("User Role")))
        elif form.user_role_delete.data:
            user = User().query.filter(User.role_id == form.role_id.data)
            role = Role().query.filter(Role.unique_id == form.role_id.data).first()
            if role.id == 1:
                messages["error"].append("Cannot delete role: Admin role is protected")
            if user.count():
                messages["error"].append(
                    "Cannot delete role if it is assigned to a user. "
                    "Change the user to another role and try again.")
            else:
                delete_entry_with_id(Role, form.role_id.data)
                messages["success"].append('{action} {controller}'.format(
                    action=TRANSLATIONS['delete']['title'],
                    controller=gettext("User Role")))

    return messages, page_refresh


def user_groups(form, request_form=None):
    """사용자 그룹 추가·수정·삭제 + 멤버·부여 반영.

    정본 설계: `docs/design/access-scope-groups.md`

    멤버와 부여는 폼 필드가 아니라 `request_form` 의 다중 값으로 온다 —
    부여 대상이 네 테이블(탭·대시보드·지도·시설)에 흩어져 있어 WTForms 가
    선택지를 미리 만들 수 없다.

    **저장은 전량 교체다.** 부분 반영("보낸 것만 추가")으로 두면 체크를 푸는
    조작이 아무 일도 하지 않아, 권한을 회수했다고 믿는 상태가 만들어진다.
    """
    from aot.databases.models import GroupGrant
    from aot.databases.models import UserGroup
    from aot.databases.models import UserGroupMember

    messages = {"success": [], "info": [], "warning": [], "error": []}
    page_refresh = False
    request_form = request_form if request_form is not None else {}

    def _selected(key):
        getlist = getattr(request_form, 'getlist', None)
        return [v for v in (getlist(key) if getlist else []) if v]

    if form.user_group_add.data:
        new_group = UserGroup()
        new_group.name = form.name.data
        new_group.description = form.description.data
        try:
            new_group.save()
            page_refresh = True
            audit_log(audit.GROUP_CREATE, target_type='UserGroup',
                      target_id=new_group.unique_id, target_name=new_group.name)
            messages["success"].append('{action} {controller}'.format(
                action=TRANSLATIONS['add']['title'],
                controller=gettext("User Group")))
        except sqlalchemy.exc.IntegrityError:
            # 이름이 유일해야 하는 이유 — 같은 이름이 둘이면 부여 화면에서
            # 어느 쪽인지 구분할 수 없다.
            messages["error"].append(
                gettext("A group with that name already exists."))
        except sqlalchemy.exc.OperationalError as except_msg:
            messages["error"].append(except_msg)

    elif form.user_group_save.data:
        group = UserGroup.query.filter(
            UserGroup.unique_id == form.group_id.data).first()
        if not group:
            messages["error"].append(gettext("Group not found."))
            return messages, page_refresh

        before_members = sorted(
            m.user_uuid for m in UserGroupMember.query.filter(
                UserGroupMember.group_uuid == group.unique_id).all())
        group.name = form.name.data
        group.description = form.description.data

        # 멤버 — 전량 교체
        members = _selected('group_members')
        UserGroupMember.query.filter(
            UserGroupMember.group_uuid == group.unique_id).delete(
            synchronize_session=False)
        for user_uuid in dict.fromkeys(members):
            db.session.add(UserGroupMember(group_uuid=group.unique_id,
                                           user_uuid=user_uuid))

        # **부여는 여기서 건드리지 않는다.** 편집은 각 자원의 설정 모달에서
        # 한다(그룹은 적고 자원은 많다 — 그룹 쪽에서 고르게 하면 목록이 자원
        # 수만큼 길어져 못 쓰게 된다).
        #
        # ⚠ 예전에는 여기서 전량 교체를 했다. 폼이 더는 부여를 보내지 않으므로
        # 그 코드를 남겨 두면 **그룹 이름만 고쳐도 부여가 전부 지워진다** —
        # 아무 에러 없이, 그리고 그 사실은 누군가 조작을 잃은 뒤에야 드러난다.

        db.session.commit()
        page_refresh = True

        after_members = sorted(dict.fromkeys(members))
        if before_members != after_members:
            audit_log(audit.GROUP_MEMBER_CHANGE, target_type='UserGroup',
                      target_id=group.unique_id, target_name=group.name,
                      before={'members': before_members},
                      after={'members': after_members})
        audit_log(audit.GROUP_MODIFY, target_type='UserGroup',
                  target_id=group.unique_id, target_name=group.name)
        messages["success"].append('{action} {controller}'.format(
            action=TRANSLATIONS['modify']['title'],
            controller=gettext("User Group")))

    elif form.user_group_delete.data:
        group = UserGroup.query.filter(
            UserGroup.unique_id == form.group_id.data).first()
        if not group:
            messages["error"].append(gettext("Group not found."))
            return messages, page_refresh

        # 멤버십과 부여를 함께 지운다. 남기면 고아가 되고, 고아 grant 는
        # 아무 에러 없이 판정에서 무시되다가 uuid 가 재사용되는 순간
        # **아무도 부여한 적 없는 권한**이 된다(check_scope_grants 의
        # orphan-grant 가 그것을 본다).
        grant_count = GroupGrant.query.filter(
            GroupGrant.group_uuid == group.unique_id).delete(
            synchronize_session=False)
        member_count = UserGroupMember.query.filter(
            UserGroupMember.group_uuid == group.unique_id).delete(
            synchronize_session=False)
        name, uid = group.name, group.unique_id
        db.session.delete(group)
        db.session.commit()
        page_refresh = True
        audit_log(audit.GROUP_DELETE, target_type='UserGroup',
                  target_id=uid, target_name=name,
                  before={'members': member_count, 'grants': grant_count})
        messages["success"].append('{action} {controller}'.format(
            action=TRANSLATIONS['delete']['title'],
            controller=gettext("User Group")))

    return messages, page_refresh


def user(form):
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    misc = Misc.query.first()
    misc.default_login_page = form.default_login_page.data

    if not messages["error"]:
        try:
            db.session.commit()
            messages["success"].append('{action} {controller}'.format(
                action=TRANSLATIONS['save']['title'],
                controller=TRANSLATIONS['user']['title']))
        except sqlalchemy.exc.OperationalError as except_msg:
            messages["error"].append(except_msg)
        except sqlalchemy.exc.IntegrityError as except_msg:
            messages["error"].append(except_msg)

    return messages


def user_add(form):
    action = '{action} {controller} {user}'.format(
        action=TRANSLATIONS['add']['title'],
        controller=TRANSLATIONS['user']['title'],
        user=form.user_name.data.lower())
    error = []

    if form.validate():
        new_user = User()
        new_user.name = form.user_name.data.lower()
        if not test_username(new_user.name):
            error.append(str(credential_rules.invalid_username()))

        new_user.full_name = (form.full_name.data or '').strip() or None
        new_user.email = form.email.data
        if User.query.filter_by(email=new_user.email).count():
            error.append(gettext(
                "Another user already has that email address."))

        if not test_password(form.password_new.data):
            error.append(str(credential_rules.invalid_password()))

        if form.password_new.data != form.password_repeat.data:
            error.append(gettext("Passwords do not match. Please try again."))

        if form.code.data:
            try:
                code_int = int(form.code.data)
                if len(str(code_int)) < 4:
                    error.append("Keypad code must be a numerical value of 4 or more digits")
                new_user.code = code_int
            except Exception:
                error.append("Keypad code must be a numerical value of 4 or more digits")

        if not error:
            new_user.set_password(form.password_new.data)
            role = Role.query.filter(
                Role.name == form.addRole.data).first()
            new_user.role_id = role.id
            new_user.theme = form.theme.data
            try:
                new_user.save()
                audit_log(audit.USER_CREATE, target_type='User',
                          target_id=new_user.unique_id,
                          target_name=new_user.name,
                          after={'name': new_user.name,
                                 'email': new_user.email,
                                 'role_id': new_user.role_id})
            except sqlalchemy.exc.OperationalError as except_msg:
                error.append(except_msg)
            except sqlalchemy.exc.IntegrityError as except_msg:
                error.append(except_msg)

        flash_success_errors(
            error, action, url_for('routes_settings.settings_users'))
    else:
        flash_form_errors(form)


def generate_api_key(form):
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }
    api_key = None

    try:
        from aot.databases.models.user_api_key import tool_profile_spec
        mod_user = User.query.filter(
            User.unique_id == form.user_id.data).first()
        # 키를 **추가** 발급한다. 예전에는 users.api_key_hash 컬럼 하나에
        # 덮어썼기 때문에, 같은 사람이 두 번째 클라이언트를 붙이려고 발급하면
        # 첫 번째 연동이 아무 에러 없이 죽었다(p6_32).
        key_name = getattr(getattr(form, 'api_key_name', None), 'data', None)
        key_scope = getattr(getattr(form, 'api_key_scope', None), 'data', None)
        # 도구 묶음 = 운영 + 체크한 설정 모듈. 모르는 값·모듈은 issue_api_key 가
        # 버려 좁힌다(전부 체크 = 'configuration').
        key_profile = getattr(getattr(form, 'api_key_tool_profile', None),
                              'data', None)
        key_modules = getattr(getattr(form, 'api_key_tool_modules', None),
                              'data', None)
        api_key = mod_user.issue_api_key(key_name, key_scope,
                                         tool_profile=key_profile,
                                         tool_modules=key_modules,
                                         approval_channel=getattr(getattr(form, 'api_key_approval', None), 'data', None))
        # 감사에는 실제로 저장된 묶음 값('operations+plots' 등)을 적는다.
        key_profile = tool_profile_spec(key_profile, key_modules)
        db.session.commit()
        # The key itself is never written to the audit trail — only the fact
        # that one was issued, for whom, under what name, and with what scope.
        # 스코프는 특히 남겨야 한다 — "읽기 전용으로 줬다" 는 나중에 물어볼 일이
        # 생기는 사실이고, 키 행이 폐기돼도 이 기록은 남는다.
        audit_log(audit.API_KEY_ISSUE, target_type='User',
                  target_id=mod_user.unique_id, target_name=mod_user.name,
                  detail='{} [{}, {}]'.format(
                      (key_name or '').strip()[:64] or '-',
                      key_scope or 'full', key_profile))
        messages["success"].append(gettext(
            "API key generated. Copy it now — it is shown only once and "
            "cannot be retrieved later."))
    except Exception as except_msg:
        # 저장이 실패했으면 키를 돌려주지 않는다. 화면에 보이는 키는 반드시 DB 에
        # 남은 키여야 한다 — 그렇지 않으면 사용자는 "발급했는데 인증이 안 된다" 를
        # 겪고, 원인이 발급 실패였다는 사실은 어디에도 드러나지 않는다.
        # 사용자 조회 단계에서 실패한 경우(api_key 가 아직 None)는 더 나빴다:
        # 아래 base64_encode_bytes(None) 이 TypeError 를 내며 이 try 밖으로
        # 튀어나가, 깔끔한 오류 메시지 대신 500 이 나갔다.
        # commit 이 실패한 세션은 rollback 하기 전까지 이후 쿼리를 전부 거부하므로
        # 같은 요청의 뒷단이 연쇄로 실패하지 않도록 여기서 되돌린다.
        db.session.rollback()
        api_key = None
        messages["error"].append(except_msg)

    return messages, base64_encode_bytes(api_key) if api_key else None


# @manual ai/overview#tool-profiles
def change_api_key_profile(form):
    """발급된 키 하나의 도구 묶음(운영 + 설정 모듈)을 바꾼다 — 재발급 없이.

    값은 묶음 값 하나다: 'operations' / 'configuration' / 'operations+plots+map'
    (users.html 이 누른 줄의 체크박스로 만든다). 모르는 값·모듈이 하나라도
    있으면 거절한다 — 발급과 달리 좁혀 저장하지 않는 이유: 이미 쓰이는 키라,
    뜻과 다르게 좁히면 붙어 있는 연동이 조용히 도구를 잃는다.

    바꾼 값은 그 키로 들어오는 다음 요청(목록·호출)부터 반영된다. 호스트가
    도구 목록을 기억해 두면 다시 연결해야 새 목록을 받는다. 무엇이 언제 바뀌었는지
    감사 기록에 이전·이후 값(묶음 값과 켠 모듈)으로 남긴다(키 자체는 남기지 않는다).
    """
    from aot.databases.models.user_api_key import APPROVAL_CHANNELS, UserAPIKey
    from aot.tools.tool_registry import parse_tool_profile

    messages = {"success": [], "info": [], "warning": [], "error": []}
    try:
        new_value = parse_tool_profile(
            (form.api_key_profile_value.data or '').strip())
        if new_value is None:
            messages["error"].append(gettext("Choose a tool set for this key."))
            return messages
        new_approval = (getattr(getattr(form, 'api_key_approval_value', None), 'data', None) or '').strip()
        if new_approval and new_approval not in APPROVAL_CHANNELS:
            messages["error"].append(gettext("Choose where requests are approved for this key."))
            return messages
        row = UserAPIKey.query.filter(
            UserAPIKey.unique_id == form.api_key_id.data).first()
        if row is None or row.revoked_at is not None:
            messages["error"].append(gettext("API key not found."))
            return messages

        mod_user = User.query.filter(User.id == row.user_id).first()
        before, after = row.change_settings(new_value, new_approval)
        db.session.commit()
        audit_log(audit.API_KEY_PROFILE_CHANGE, target_type='User',
                  target_id=mod_user.unique_id if mod_user else None,
                  target_name=mod_user.name if mod_user else None,
                  detail=row.name or None,
                  before=before, after=after)
        messages["success"].append(gettext(
            "AI tools changed. A connected AI app may need to reconnect to see "
            "the new tool list."))
    except Exception as except_msg:
        db.session.rollback()
        messages["error"].append(except_msg)

    return messages


def revoke_api_key(form):
    """API 키 하나를 폐기한다(행은 남는다).

    키 단위로 끊을 수 있어야 하는 이유는, 예전처럼 사람 단위로만 끊으면 유출이
    의심되는 연동 하나 때문에 그 사람의 **모든** 연동을 끊어야 하기 때문이다.
    """
    from aot.databases.models import UserAPIKey

    messages = {"success": [], "info": [], "warning": [], "error": []}
    try:
        row = UserAPIKey.query.filter(
            UserAPIKey.unique_id == form.api_key_id.data).first()
        if row is None:
            messages["error"].append(gettext("API key not found."))
            return messages

        mod_user = User.query.filter(User.id == row.user_id).first()
        row.revoke()
        db.session.commit()
        audit_log(audit.API_KEY_REVOKE, target_type='User',
                  target_id=mod_user.unique_id if mod_user else None,
                  target_name=mod_user.name if mod_user else None,
                  detail=row.name or None)
        messages["success"].append(gettext("API key revoked."))
    except Exception as except_msg:
        db.session.rollback()
        messages["error"].append(except_msg)

    return messages


def change_preferences(form):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['modify']['title'],
        controller=TRANSLATIONS['theme']['title'])
    error = []

    try:
        mod_user = User.query.filter(
            User.id == flask_login.current_user.id).first()
        mod_user.theme = form.theme.data
        mod_user.language = form.language.data
        # Personal display timezone (IANA). Store only a valid zone; blank or
        # invalid → None (fall back to system default). (timezone-management.md §7)
        if hasattr(form, 'timezone'):
            tz_val = (form.timezone.data or '').strip()
            if tz_val:
                from aot.utils.timekit import resolve_tz, SOURCE_EXPLICIT
                if resolve_tz(tz_val)[1] == SOURCE_EXPLICIT:
                    mod_user.timezone = tz_val
                # invalid zone — leave unchanged
            else:
                mod_user.timezone = None
        db.session.commit()
        # 세션 로케일도 동기화: <html lang> 표기·JS 번역 카탈로그 캐시(Vary: Cookie)가
        # DB 변경만으로는 갱신되지 않아, 선언 lang 과 콘텐츠 언어가 어긋나면서
        # 브라우저 자동번역 팝업이 뜨는 문제를 방지한다.
        if form.language.data in LANGUAGES:
            session['language'] = form.language.data
    except Exception as except_msg:
        error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_users'))


#: 경량 모드에서 저장하는 값(빈 값·'off' = 끔 → None). templates/_lite_mode.html 과 같은 목록.
LITE_MODES = ('phone', 'always')
#: `lite_mode_value` 가 "저장값을 그대로 둘 것" 을 알리는 표시.
LITE_KEEP = object()


def lite_mode_value(raw):
    """계정 모달이 보낸 경량 모드 값 → 저장할 값(None = 끔) 또는 LITE_KEEP(모르는 값)."""
    value = (raw or '').strip()
    if not value or value == 'off':
        return None
    return value if value in LITE_MODES else LITE_KEEP


def account_self_update(form):
    """Self-service update of the logged-in user's own name/email/password/
    language (nav-bar 'User Settings' modal). No role/permission fields —
    those stay admin-only in Settings > Users (see user_mod() below). All
    fields are validated up front; nothing is written unless every changed
    field passes."""
    error = []
    logout = False

    try:
        user = User.query.filter(
            User.id == flask_login.current_user.id).first()

        new_name = (form.name.data or '').strip().lower()
        rename = new_name and new_name != user.name
        if rename:
            if not test_username(new_name):
                error.append(str(credential_rules.invalid_username()))
            elif User.query.filter(User.name == new_name, User.id != user.id).count():
                error.append(gettext("That username is already taken."))

        new_email = (form.email.data or '').strip()
        change_email = new_email and new_email != user.email
        if change_email and User.query.filter(
                User.email == new_email, User.id != user.id).count():
            error.append(gettext("Another user already has that email address."))

        change_password = bool(form.password_new.data)
        if change_password:
            if not test_password(form.password_new.data):
                error.append(str(credential_rules.invalid_password()))
            elif form.password_new.data != form.password_repeat.data:
                error.append(gettext(
                    "Passwords do not match. Please try again."))

        if not error:
            if rename:
                user.name = new_name
            if change_email:
                user.email = new_email
            if change_password:
                user.set_password(form.password_new.data)
                # Force re-login so the session is confirmed against the new
                # password rather than continuing to ride the old one.
                logout = True
            if form.language.data in LANGUAGES or not form.language.data:
                user.language = form.language.data or None
                # "Browser Default" 를 고르면 세션 키를 **지운다**. None 을 넣어
                # 두면 get_locale() 이 `session.get("language") and ...` 로 걸러
                # 내긴 하지만, 세션에 죽은 키가 남아 다음에 읽는 코드가 "언어가
                # 설정돼 있다" 로 오해할 여지를 남긴다.
                if user.language:
                    session['language'] = user.language
                else:
                    session.pop('language', None)
            # 사용자 지정 이름을 UI 언어로 번역해 보여줄지. 체크박스라 두 상태만
            # 오지만, 저장하는 순간 NULL(미지정)이 명시값이 된다.
            # (docs/design/user-string-live-translation.md)
            #
            # 전역 기능이 꺼져 있으면 모달에 이 칸이 없어 폼에도 값이 실리지
            # 않는다 — 그때 False 로 덮으면 나중에 전역을 켰을 때 사용자가
            # 끈 적도 없이 꺼진 채로 남으므로, 그 경우는 손대지 않는다.
            if hasattr(form, 'translate_user_strings'):
                try:
                    from aot.ai.services.user_string_translator import is_enabled
                    if is_enabled():
                        user.translate_user_strings = bool(
                            form.translate_user_strings.data)
                except Exception:
                    pass

            # Personal display timezone (IANA). Valid zone stored; blank/invalid
            # → None (system default). (timezone-management.md §7)
            if hasattr(form, 'timezone'):
                tz_val = (form.timezone.data or '').strip()
                if tz_val:
                    from aot.utils.timekit import resolve_tz, SOURCE_EXPLICIT
                    if resolve_tz(tz_val)[1] == SOURCE_EXPLICIT:
                        user.timezone = tz_val
                else:
                    user.timezone = None

            # 화면 배율(%) — 모바일(폰·태블릿)·컴퓨터 각각 90~150, 5 단위(모달 셀렉트와
            # 같은 범위). 빈 값 = 기본(모바일 115 · 컴퓨터 100) → None. 범위 밖 값은
            # 무시한다(저장값 유지). 적용은 templates/_screen_zoom.html.
            for zoom_field in ('ui_zoom_phone', 'ui_zoom_desktop'):
                if not hasattr(form, zoom_field):
                    continue
                zoom_val = (getattr(form, zoom_field).data or '').strip()
                if not zoom_val:
                    setattr(user, zoom_field, None)
                elif (zoom_val.isdigit() and 90 <= int(zoom_val) <= 150
                        and int(zoom_val) % 5 == 0):
                    setattr(user, zoom_field, int(zoom_val))

            # 경량 모드 — 빈 값 = 끔(None), 'phone'·'always' 만 받는다. 모르는 값은 무시
            # (저장값 유지). 적용은 templates/_lite_mode.html.
            # 요청에 칸이 있을 때만 — WTForms 필드는 늘 있으므로 hasattr 로는 못 가른다.
            # 경량 모드 칸이 없는 옛 화면(배포 전에 열어 둔 탭)이 저장하면 끔으로 덮어쓰게 된다.
            from flask import request as _req
            if 'ui_lite_mode' in _req.form:
                lite_val = lite_mode_value(form.ui_lite_mode.data)
                if lite_val is not LITE_KEEP:
                    user.ui_lite_mode = lite_val
            db.session.commit()
    except Exception as except_msg:
        error.append(except_msg)

    action = '{action} {controller}'.format(
        action=TRANSLATIONS['modify']['title'],
        controller=TRANSLATIONS['user']['title'])
    flash_success_errors(error, action, url_for('routes_general.home'))

    return logout


def user_mod(form):
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }
    logout = False

    try:
        mod_user = User.query.filter(
            User.unique_id == form.user_id.data).first()
        # Captured before any mutation so the audit entry can show the change.
        previous_role_id = mod_user.role_id
        previous_email = mod_user.email
        password_changed = bool(form.password_new.data)
        mod_user.email = form.email.data
        mod_user.full_name = (form.full_name.data or '').strip() or None

        if form.code.data == "0":
            mod_user.code = None
        elif form.code.data:
            try:
                code_int = int(form.code.data)
                if len(str(code_int)) < 4:
                    messages["error"].append("Keypad code must be a numerical value of 4 or more digits")
                mod_user.code = code_int
            except Exception:
                messages["error"].append("Keypad code must be a numerical value of 4 or more digits")

        # Only change the password if it's entered in the form
        if form.password_new.data != '':
            if not utils_general.user_has_permission('reset_password'):
                messages["error"].append("Cannot change user password")
            if not test_password(form.password_new.data):
                messages["error"].append(
                    str(credential_rules.invalid_password()))
            if form.password_new.data != form.password_repeat.data:
                messages["error"].append(gettext(
                    "Passwords do not match. Please try again."))
            mod_user.password_hash = bcrypt.hashpw(
                form.password_new.data.encode('utf-8'),
                bcrypt.gensalt())
            # `user_id` 칸은 unique_id(문자열)다 — `current_user.id`(정수)와
            # 비교하면 늘 달라 자기 자신의 비밀번호를 바꿔도 로그아웃되지
            # 않았다(user_del 의 같은 버그와 동일 패턴). 다른 기기의 세션·
            # remember 토큰은 password_hash 변경만으로 session_auth_hash 가
            # 달라져 다음 요청에서 이미 끊긴다(User.session_auth_hash 참조) —
            # 여기서 로그아웃시키는 것은 지금 이 탭이 그 순간까지 들고 있는
            # 세션을 즉시 정리해 주는 것뿐이다.
            if flask_login.current_user.unique_id == form.user_id.data:
                logout = True

        current_user_name = User.query.filter(
            User.unique_id == form.user_id.data).first().name
        if (mod_user.role_id == 1 and
                mod_user.role_id != form.role_id.data and
                flask_login.current_user.name == current_user_name):
            messages["error"].append(
                "Cannot change currently-logged in user's role from Admin")

        # 계정 사용 여부. 자기 자신을 끄면 다음 요청에서 로그아웃되고, 마지막
        # 관리자를 끄면 아무도 설정에 들어올 수 없게 되므로 둘 다 막는다.
        # (권한 강등에 이미 같은 성격의 가드가 있다 — 아래 last Admin 검사)
        previous_enabled = mod_user.is_enabled
        if not form.is_enabled.data:
            if flask_login.current_user.unique_id == form.user_id.data:
                messages["error"].append(gettext(
                    "Cannot disable the currently logged-in account."))
            elif mod_user.role_id == 1:
                active_admins = User.query.filter(
                    User.role_id == 1, User.is_enabled.is_(True)).count()
                if active_admins <= 1:
                    messages["error"].append(gettext(
                        "Cannot disable the last Administrator."))

        if not messages["error"]:
            # [Security] Prevent demoting the last Admin
            if mod_user.role_id == 1 and form.role_id.data != 1:
                admin_count = User.query.filter_by(role_id=1).count()
                if admin_count <= 1:
                     messages["error"].append(gettext("Cannot demote the last Administrator."))
                     return messages, logout

            mod_user.role_id = form.role_id.data
            mod_user.is_enabled = bool(form.is_enabled.data)
            mod_user.theme = form.theme.data
            if previous_enabled and not mod_user.is_enabled:
                # 꺼진 계정은 지워진 계정과 같게 본다 — 이 사람이 책임자인
                # 예약은 멈추지 않고 "책임자 없음" 으로 돌려 드러낸다. 끄기와
                # 한 커밋으로 묶는다(설계 §6-2a).
                from aot.ai.services.ai_scheduler_service import AISchedulerService
                AISchedulerService.release_owner_jobs(
                    mod_user, reason='owner account disabled', commit=False)
            db.session.commit()
            # Role changes are the security-relevant part here — record the
            # role transition explicitly rather than dumping the whole row
            # (which would put the password hash in the audit trail).
            audit_log(audit.USER_MODIFY, target_type='User',
                      target_id=mod_user.unique_id, target_name=mod_user.name,
                      before={'role_id': previous_role_id,
                              'email': previous_email,
                              'is_enabled': previous_enabled},
                      after={'role_id': mod_user.role_id,
                             'email': mod_user.email,
                             'is_enabled': mod_user.is_enabled},
                      detail='password changed' if password_changed else None)
            messages["success"].append('{action} {controller} {user}'.format(
                action=TRANSLATIONS['modify']['title'],
                controller=TRANSLATIONS['user']['title'],
                user=mod_user.name))
    except Exception as except_msg:
        messages["error"].append(except_msg)

    return messages, logout


def user_approve(form):
    """Approve a pending Google-signup account (see routes_authentication.py
    login_google_callback), allowing it to log in."""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    try:
        user = User.query.filter(
            User.unique_id == form.user_id.data).first()
        if user is None:
            messages["error"].append(gettext("User not found"))
        elif user.is_approved:
            messages["info"].append(gettext(
                "%(user)s is already approved", user=user.name))
        else:
            user.is_approved = True
            db.session.commit()
            messages["success"].append(gettext(
                "Approved %(user)s", user=user.name))
    except Exception as except_msg:
        messages["error"].append(except_msg)

    return messages


def user_del(form):
    """Delete user from SQL database"""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    # `user_id` 칸은 계정의 unique_id(문자열)다 — 정수 `id` 와 비교하면
    # 늘 달라 자기 자신을 지울 수 있었다.
    if form.user_id.data == flask_login.current_user.unique_id:
        messages["error"].append("Cannot delete the currently-logged in user")

    if not messages["error"]:
        try:
            user = User.query.filter(
                User.unique_id == form.user_id.data).first()
            if user is None:
                messages["error"].append(gettext("User not found"))
                return messages

            # [Security] Prevent deleting the last Admin
            if user.role_id == 1:
                admin_count = User.query.filter_by(role_id=1).count()
                if admin_count <= 1:
                    messages["error"].append(gettext("Cannot delete the last Administrator."))
                    return messages

            deleted_name = user.name
            deleted_uid = user.unique_id
            deleted_role = user.role_id
            # 이 사람이 책임자인 예약은 멈추지 않고 "책임자 없음" 으로 돌려
            # 스케줄러 화면에 드러낸다 — 말없이 면제되지 않게(설계 §6-2a).
            # 풀기와 삭제는 한 커밋이다 — 삭제가 실패하면 풀기도 되돌린다.
            from aot.ai.services.ai_scheduler_service import AISchedulerService
            try:
                AISchedulerService.release_owner_jobs(user, commit=False)
                db.session.delete(user)
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            audit_log(audit.USER_DELETE, target_type='User',
                      target_id=deleted_uid, target_name=deleted_name,
                      before={'name': deleted_name, 'role_id': deleted_role})
            messages["success"].append('{action} {controller} {user}'.format(
                action=TRANSLATIONS['delete']['title'],
                controller=TRANSLATIONS['user']['title'],
                user=deleted_name))
        except Exception as except_msg:
            messages["error"].append(except_msg)

    return messages


#
# API Key Management
#

def api_key_add(form):
    messages = {
        "success": [], "info": [], "warning": [], "error": []
    }
    if form.validate():
        new_key = APIKey()
        new_key.name = form.name.data
        new_key.provider = form.provider.data
        new_key.key = form.key.data
        new_key.url = form.url.data
        new_key.tag = form.tag.data
        new_key.description = form.description.data
        try:
            new_key.save()
            messages["success"].append(_("API Key '{}' has been added.").format(new_key.name))
        except Exception as e:
            messages["error"].append(str(e))
    else:
        for field, errors in form.errors.items():
            for error in errors:
                messages["error"].append(f"{getattr(form, field).label.text}: {error}")
    return messages


def api_key_mod(form):
    messages = {
        "success": [], "info": [], "warning": [], "error": []
    }
    try:
        mod_key = APIKey.query.filter(APIKey.unique_id == form.api_key_id.data).first()
        if mod_key:
            mod_key.name = form.name.data
            mod_key.provider = form.provider.data
            mod_key.key = form.key.data
            mod_key.url = form.url.data
            mod_key.tag = form.tag.data
            mod_key.description = form.description.data
            db.session.commit()
            messages["success"].append(_("API Key '{}' has been modified.").format(mod_key.name))
        else:
            messages["error"].append(_("Could not find the API key to modify."))
    except Exception as e:
        messages["error"].append(str(e))
    return messages


def api_key_del(form):
    messages = {
        "success": [], "info": [], "warning": [], "error": []
    }
    try:
        key_to_del = APIKey.query.filter(APIKey.unique_id == form.api_key_id.data).first()
        if key_to_del:
            name = key_to_del.name
            key_to_del.delete()
            messages["success"].append(_("API Key '{}' has been deleted.").format(name))
        else:
            messages["error"].append(_("Could not find the API key to delete."))
    except Exception as e:
        messages["error"].append(str(e))
    return messages


def auto_register_api_key(value, name, provider, tag=None, url=None, description=None):
    """
    Automatically register an API key if it doesn't already exist.
    """
    try:
        # Check if key already exists (search by value)
        existing = APIKey.query.filter_by(key=value).first()
        if existing:
            return False
            
        new_key = APIKey()
        new_key.name = name
        new_key.provider = provider
        new_key.key = value
        new_key.tag = tag
        new_key.url = url
        new_key.description = description or f"Automatically registered from {provider}"
        new_key.save()
        return True
    except Exception as e:
        logger.error(f"Failed to auto-register API key: {e}")
        return False



def get_api_key_usage(api_key_val):
    """
    Search for API key usage across various modules options.
    Returns a list of dictionaries with usage details.
    """
    if not api_key_val:
        return []

    usage = []

    # 1. Inputs
    for item in Input.query.all():
        if item.custom_options and api_key_val in item.custom_options:
            usage.append({'type': 'Input', 'name': item.name, 'id': item.unique_id})

    # 2. Outputs
    for item in Output.query.all():
        if item.custom_options and api_key_val in item.custom_options:
            usage.append({'type': 'Output', 'name': item.name, 'id': item.unique_id})

    # 3. Output Channels
    for item in OutputChannel.query.all():
        if item.custom_options and api_key_val in item.custom_options:
            parent = Output.query.filter(Output.unique_id == item.output_id).first()
            p_name = parent.name if parent else "Unknown Output"
            usage.append({'type': 'Channel', 'name': f"{p_name} - {item.name}", 'id': item.unique_id})

    # 4. Custom Controllers (Functions)
    for item in CustomController.query.all():
        if item.custom_options and api_key_val in item.custom_options:
            usage.append({'type': 'Function', 'name': item.name, 'id': item.unique_id})

    # 5. Actions
    for item in Actions.query.all():
        if item.custom_options and api_key_val in item.custom_options:
            usage.append({'type': 'Action', 'name': f"Action ({item.action_type})", 'id': item.unique_id})

    # 6. Input Channels
    for item in InputChannel.query.all():
        if item.custom_options and api_key_val in item.custom_options:
            parent = Input.query.filter(Input.unique_id == item.input_id).first()
            p_name = parent.name if parent else "Unknown Input"
            usage.append({'type': 'Input Channel', 'name': f"{p_name} - {item.name}", 'id': item.unique_id})

    # 7. Conditionals
    for item in Conditional.query.all():
        if item.custom_options and api_key_val in item.custom_options:
            usage.append({'type': 'Conditional', 'name': item.name, 'id': item.unique_id})

    # 8. AI Entries
    try:
        for item in AIEntry.query.all():
            if item.api_key and api_key_val in item.api_key:
                usage.append({'type': 'AI', 'name': item.name, 'id': item.unique_id})
    except Exception:
        pass

    return usage


#
# Settings modifications
#


def _twin_settings_apply(mod_misc, form, messages, audit_before):
    """디지털트윈(실험) 토글·실행 시각을 Misc 에 반영한다.

    낮은 사양 잠금은 화면(토글 비활성)과 여기서 **이중으로** 건다 — 화면만 막으면 직접 POST 로
    잠긴 기기에서도 켜진다. 잠긴 기기에서 켜려는 요청은 거부하고 저장된 값을 건드리지 않는다.
    잠긴 기기에서 켜지 않는 요청(비활성 체크박스는 늘 '끔' 으로 온다)은 플래그를 끈다.
    판정은 aot/utils/twin_gate.py 가 정본이다.
    """
    from aot.utils import twin_gate

    want = bool(form.twin_enabled.data)
    have = bool(mod_misc.twin_enabled)
    supported, reason = twin_gate.twin_supported()
    if want and not supported:
        messages["warning"].append(gettext(
            'The Digital Twin cannot be turned on: %(reason)s',
            reason=twin_lock_text(reason)))
        want = have
    if want != have:
        audit_before['twin_enabled'] = have
        mod_misc.twin_enabled = want

    # 실행 시각은 설정 > 디지털트윈 페이지로 옮겼다. 옛 화면(칸이 아직 있는 요청)만 여기서 받는다.
    from flask import request
    if 'twin_run_times' in request.form:
        _twin_run_times_apply(mod_misc, form.twin_run_times.data, messages, audit_before)


def _twin_run_times_apply(mod_misc, raw, messages, audit_before):
    from aot.utils import twin_gate
    norm, err = twin_gate.normalize_run_times(raw)
    if err:
        messages["error"].append(gettext(
            'Digital Twin run times must look like 06:10,18:10 (HH:MM, comma separated, '
            'at most %(n)s).', n=twin_gate.MAX_RUN_TIMES))
    elif norm != (mod_misc.twin_run_times or twin_gate.DEFAULT_RUN_TIMES):
        audit_before['twin_run_times'] = mod_misc.twin_run_times
        mod_misc.twin_run_times = norm


def settings_twin_mod(form):
    """설정 > 디지털트윈 저장 — 실행 시각, 예보 입력 자동 만들기."""
    messages = {"success": [], "info": [], "warning": [], "error": []}
    if not form.validate():
        for field, errors in form.errors.items():
            for error in errors:
                messages["error"].append(gettext(
                    "Error in the %(field)s field - %(err)s", field=getattr(form, field).label.text, err=error))
        return messages
    mod_misc = Misc.query.first()
    before = {}
    _twin_run_times_apply(mod_misc, form.twin_run_times.data, messages, before)
    want = bool(form.twin_auto_forecast.data)
    have = True if mod_misc.twin_auto_forecast is None else bool(mod_misc.twin_auto_forecast)
    if want != have:
        before['twin_auto_forecast'] = mod_misc.twin_auto_forecast
        mod_misc.twin_auto_forecast = want
    if messages["error"]:
        db.session.rollback()
        return messages
    try:
        db.session.commit()
        audit_log(audit.SETTINGS_CHANGE, target_type='Misc', target_name='Digital Twin Settings',
                  before=before,
                  after={k: getattr(mod_misc, k) for k in before})
        invalidate_misc_cache()
        messages["success"].append('{action} {controller}'.format(
            action=TRANSLATIONS['modify']['title'], controller=gettext('Digital Twin (Experimental)')))
    except Exception as e:
        db.session.rollback()
        messages["error"].append(str(e))
    return messages


def _data_retention_apply(mod_misc, form, messages, audit_before):
    """설정 > 일반 '데이터 보관' 한 칸 → `misc.data_layers.retention_days`(예보 발표본·분석 이력, 설계 §5).

    칸이 없는 요청(옛 화면)은 건드리지 않는다. 범위를 벗어나면 저장하지 않고 알린다. 버킷 보존은 하루 한 번 점검이
    맞추지만, 바꾼 값은 바로 반영해 본다(Influx 가 꺼져 있어도 저장은 된다).
    """
    from flask import request
    from aot.utils import data_retention

    if 'data_retention_days' not in request.form:
        return
    try:
        days = data_retention.validate_days(form.data_retention_days.data)
    except ValueError:
        lo, hi = data_retention.USER_BOUNDS
        messages["error"].append(gettext(
            'Data retention must be between %(lo)s and %(hi)s days.', lo=lo, hi=hi))
        return
    if days == data_retention.user_days(mod_misc.data_layers or {}):
        return
    audit_before['data_retention_days'] = data_retention.user_days(mod_misc.data_layers or {})
    mod_misc.data_layers = data_retention.merged_config(mod_misc.data_layers, days)
    try:
        from aot.utils import influx_layers
        influx_layers.invalidate()
        influx_layers.apply_retention(influx_layers.desired_retention_days(mod_misc.data_layers))
    except Exception:
        logger.warning('Data retention was saved but not applied to Influx yet', exc_info=True)


def retention_panel_context():
    """설정 > 일반 '데이터 보관' 칸이 그리는 값: 보관 일수, 범위, 마지막 점검에서 나온 한 문장."""
    from aot.utils import data_retention

    misc = Misc.query.first()
    cfg = (misc.data_layers if misc is not None else None) or {}
    check = cfg.get(data_retention.CHECK_KEY) or {}
    warns = check.get('warnings') or []
    status = ''
    if 'disk_low' in warns:
        free = check.get('free_bytes')
        status = gettext('Storage is running low (%(gb).1f GB left). A shorter retention frees space.',
                         gb=(free or 0) / float(1 << 30))
    elif 'many_points' in warns:
        status = gettext('A lot of forecast and twin data has piled up. A shorter retention reduces it.')
    elif check.get('orphans'):
        status = gettext('Records of %(n)s deleted forecast input(s) stay until the retention ends.',
                         n=check['orphans'])
    elif check.get('at') and check.get('mode') == 'layered':
        status = gettext('Last checked %(when)s. All good.', when=_local_stamp(misc, check['at']))
    lo, hi = data_retention.USER_BOUNDS
    return {'days': data_retention.user_days(cfg), 'min': lo, 'max': hi,
            'status': status, 'warn': bool(warns)}


def _local_stamp(misc, epoch):
    try:
        import datetime
        from aot.utils.timekit import FARM, to_tz
        at = to_tz(float(epoch), getattr(misc, 'timezone', None) or FARM)
        return at.strftime('%Y-%m-%d %H:%M')
    except Exception:
        return ''


def twin_panel_context():
    """설정 > 일반 '디지털트윈 (실험)' 그룹이 그리는 값. 판정은 twin_gate 가 정본.

    running 은 하트비트가 신선할 때만 True — 서비스가 설치되지 않았거나 멈췄으면 False.
    `state` 는 토글 아래에 보일 다섯 상태(`twin_service_state`). 시각은 Misc.timezone 으로 바꿔 보인다.
    """
    from aot.utils import twin_gate

    supported, reason = twin_gate.twin_supported()
    hb = twin_gate.read_heartbeat() or {}
    running = not twin_gate.heartbeat_stale(heartbeat=hb)
    misc = Misc.query.first()

    def _local(value):
        at = twin_gate._parse_ts(value)
        if at is None:
            return ''
        try:
            from aot.utils.timekit import FARM, tz_of
            at = at.astimezone(tz_of(getattr(misc, 'timezone', None) or FARM))
        except Exception:
            pass
        return at.strftime('%Y-%m-%d %H:%M')

    return {
        'supported': supported,
        'lock_reason': twin_lock_text(reason),
        'enabled': bool(misc is not None and misc.twin_enabled),
        'run_times': (misc.twin_run_times if misc is not None and misc.twin_run_times
                      else twin_gate.DEFAULT_RUN_TIMES),
        'auto_forecast': (True if misc is None or getattr(misc, 'twin_auto_forecast', None) is None
                          else bool(misc.twin_auto_forecast)),
        'running': running,
        'state': twin_state_info(supported, bool(misc is not None and misc.twin_enabled), hb),
        'status': hb.get('status') if running else None,
        'version': hb.get('version') or '',
        'last_run_at': _local(hb.get('last_run_at')),
        'sites': hb.get('sites') or 0,
        'plots': hb.get('plots') or 0,
        'failures': hb.get('failures') or 0,
        'service_locked_reason': twin_lock_text(hb.get('locked_reason') or '') if running else '',
    }


# 서비스가 하트비트에 쓰는 status 중 "플래그가 켜져 일하는 중" 인 것 — aot/twin/gate.py 의 HB_IDLE·
# HB_RUNNING('running')·HB_ERROR('error'). 'idle' 은 떠 있으나 플래그를 아직 못 본(꺼짐·대기) 상태다.
_TWIN_WORKING = ('running', 'error')
# 하트비트가 끊긴 서비스를 기다리며 화면이 다시 묻는 간격(ms). 시작 중은 서비스가 플래그를 보는 간격
# (poll_s 60 초) 안에 바뀌므로 짧게, 응답 없음은 관리자가 명령을 실행하길 기다리므로 길게.
_TWIN_POLL_MS = {'starting': 5000, 'unresponsive': 20000}


def twin_service_state(supported, flag, hb, now=None):
    """토글 아래에 보일 상태 코드 — 새 DB 칸 없이 플래그·잠금·하트비트로만 판정한다.

    locked        이 기기는 잠겨 있다(파이 모델·기기 메모리) — 앱의 `twin_supported()` 만으로 판정한다.
                  하트비트의 `locked` 는 보지 않는다: 프로파일 잠금 시절에 남은 낡은 `locked` 하트비트가 지금은
                  supported 인 기기를 영원히 '잠김' 으로 보여 설치 명령 안내를 가리기 때문이다. 앱과 서비스는
                  같은 판정 함수를 쓰므로 실제 잠금은 놓치지 않는다.
    off           플래그 꺼짐
    unresponsive  플래그 켜짐 + 하트비트가 없거나 낡았다(서비스가 안 떠 있다)
    starting      플래그 켜짐 + 하트비트 신선 + 아직 일하는 중이 아님(서비스가 플래그를 보기 전)
    running       플래그 켜짐 + 하트비트 신선 + 일하는 중(대기·계산·실패 회차 모두)
    """
    from aot.utils import twin_gate
    hb = hb or {}
    if not supported:
        return 'locked'
    if not flag:
        return 'off'
    if twin_gate.heartbeat_stale(heartbeat=hb, now=now):
        return 'unresponsive'
    return 'running' if hb.get('status') in _TWIN_WORKING else 'starting'


def twin_install_command():
    """하트비트가 없는 기존 직접 설치에서 관리자가 한 번 실행할 명령. Docker 는 웹 앱이 대신 띄우므로 ''."""
    from aot.config import DOCKER_CONTAINER
    return '' if DOCKER_CONTAINER else 'sudo %s/aot/scripts/upgrade_commands.sh install-aottwin' % INSTALL_DIRECTORY


def twin_state_info(supported, flag, hb):
    """`twin_service_state` + 화면 문구(번역됨). 일반·디지털트윈 설정 화면과 상태 조회 API 가 같이 쓴다.
    잠김의 사유는 화면이 `lock_reason` 으로 따로 보인다."""
    code = twin_service_state(supported, flag, hb)
    text = {'locked': gettext('Locked'), 'off': gettext('Switched off'), 'starting': gettext('Starting'),
            'running': gettext('Running'), 'unresponsive': gettext('Not responding')}[code]
    hint = ''
    command = ''
    if code == 'starting':
        hint = gettext('The service picks up the switch within a minute. This page updates by itself.')
    elif code == 'unresponsive':
        command = twin_install_command()
        hint = (gettext('The Digital Twin service is not answering. If AoT was installed before the service '
                        'became part of the default setup, an administrator needs to run this once:') if command else
                gettext('The Digital Twin service is not answering. AoT starts it by itself, which can take '
                        'a few minutes. This page updates by itself.'))
    return {'code': code, 'text': text, 'hint': hint, 'command': command,
            'poll_ms': _TWIN_POLL_MS.get(code, 0)}


def twin_lock_text(reason):
    """잠금 reason 코드(twin_gate.twin_supported) → 사용자에게 보일 번역 문구."""
    from aot.utils import twin_gate
    if reason == twin_gate.REASON_PI_MODEL:
        return gettext('This Raspberry Pi model is too small.')
    if reason == twin_gate.REASON_LOW_MEMORY:
        return gettext('This device has less than %(gb)s GB of memory.',
                       gb=twin_gate.TWIN_MIN_MEM_GB)
    return ''


def _matter_toggle(enable, messages):
    """New value of Misc.matter_enabled for a request to turn Matter on/off.

    Off is refused while Matter devices exist: the Matter page is the only
    place they are managed, so hiding it would strand them. On checks the
    global 'matter' dependencies (config.DEPENDENCIES_GENERAL): a native
    install is sent to the dependency page to install them; a Docker image
    already carries them (requirements.txt), and an in-container install would
    not reach the daemon container or survive an update (design C6), so a
    Docker image without them is told to update instead.
    """
    if not enable:
        from aot.databases.models import CustomController
        in_use = CustomController.query.filter_by(device='device_matter_node').count()
        if in_use:
            messages["warning"].append(gettext(
                'Matter stays on: remove the %(n)s Matter device(s) in Settings > Matter first.',
                n=in_use))
            return True
        return False

    from aot.aot_flask.utils.utils_general import return_dependencies
    unmet, _met, _msg = return_dependencies('matter')
    if unmet:
        if os.environ.get('DOCKER_CONTAINER', '').lower() in ('true', '1', 'yes'):
            messages["warning"].append(gettext(
                'This AoT image does not include the packages Matter needs. '
                'Update AoT to a newer image, then open Settings > Matter.'))
        else:
            messages["info"].append(gettext(
                'Install the packages Matter needs, then open Settings > Matter.'))
            messages["redirect"] = url_for('routes_admin.admin_dependencies', device='matter')
    return True


def stats_detail_value(opt_out, detail_opt_in):
    """Detailed statistics are on only when basic statistics are not opted out."""
    return bool(detail_opt_in) and not opt_out


def settings_general_mod(form):
    """Modify General settings."""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    if form.validate():
        if (form.output_usage_report_span.data == 'monthly' and
                not 0 < form.output_usage_report_day.data < 29):
            messages["error"].append("Day Options: Daily: 1-7 (1=Monday), Monthly: 1-28")
        elif (form.output_usage_report_span.data == 'weekly' and
                not 0 < form.output_usage_report_day.data < 8):
            messages["error"].append("Day Options: Daily: 1-7 (1=Monday), Monthly: 1-28")

        if not messages["error"]:
            try:
                reload_frontend = False
                mod_misc = Misc.query.first()

                # Security-relevant settings are recorded individually rather
                # than dumping the whole Misc row (which holds credentials).
                _audit_before = {
                    'force_https': mod_misc.force_https,
                    'hostname_override': mod_misc.hostname_override,
                }

                if mod_misc.force_https != form.force_https.data:
                    mod_misc.force_https = form.force_https.data
                    reload_frontend = True

                # 농장 전역 기본 시간대. **이 값에 UI 가 없었다.**
                # `Misc.timezone` 은 모델 기본값 'UTC' 로 설치되는데 어떤 화면도
                # 이것을 쓰지 않아, 한 번 깔린 서버는 영영 UTC 로 남았다.
                # 설정 화면의 'Timezone' 은 `User.timezone`(개인 표시용)이라
                # 그것을 바꿔도 데몬 로그 asctime(`utils/logging_setup.py`),
                # 감사로그 표시(`routes_page.page_audit_log`), 시퀀스·타이머의
                # 창 해석(`utils/timekit.resolve_tz` 시스템 폴백)은 그대로다 —
                # 실측(2026-09-21): 사용자가 개인 시간대를
                # Asia/Seoul 로 바꿨는데도 로그는 계속 UTC 로 찍혔다.
                #
                # 빈 값은 "건드리지 않음" 으로 본다. 유효하지 않은 이름은
                # 저장하지 않고 오류로 돌려준다 — 잘못된 tz 가 들어가면 모든
                # 예약의 벽시계 해석이 한꺼번에 틀어진다.
                #
                # 장치는 시간대 사본을 갖지 않는다 — 배치 없는 장치는 읽을 때 이 값으로 푼다.
                if hasattr(form, 'system_timezone'):
                    tz_val = (form.system_timezone.data or '').strip()
                    if tz_val:
                        from aot.utils.timekit import resolve_tz, SOURCE_EXPLICIT
                        if resolve_tz(tz_val)[1] != SOURCE_EXPLICIT:
                            messages["error"].append(gettext(
                                "Unknown timezone: %(tz)s", tz=tz_val))
                        else:
                            if tz_val != mod_misc.timezone:
                                _audit_before['timezone'] = mod_misc.timezone
                                mod_misc.timezone = tz_val

                mod_misc.rpyc_timeout = form.rpyc_timeout.data
                mod_misc.daemon_debug_mode = form.daemon_debug_mode.data
                mod_misc.hide_alert_success = form.hide_success.data
                mod_misc.hide_alert_info = form.hide_info.data
                mod_misc.hide_alert_warning = form.hide_warning.data
                mod_misc.hide_ai_messages = form.hide_ai_messages.data
                mod_misc.ai_card_auto = form.ai_card_auto.data
                try:
                    mod_misc.ai_shortcut_url = ai_shortcut.normalize(form.ai_shortcut_url.data)
                except ValueError:
                    messages["error"].append(gettext(
                        'AI shortcut link must be an https address (for example https://claude.ai/new). '
                        'It was not changed.'))
                mod_misc.hide_tooltips = form.hide_tooltips.data
                if bool(mod_misc.matter_enabled) != bool(form.matter_enabled.data):
                    _audit_before['matter_enabled'] = bool(mod_misc.matter_enabled)
                    mod_misc.matter_enabled = _matter_toggle(
                        bool(form.matter_enabled.data), messages)
                _twin_settings_apply(mod_misc, form, messages, _audit_before)
                _data_retention_apply(mod_misc, form, messages, _audit_before)

                mod_misc.sample_rate_controller_conditional = form.sample_rate_controller_conditional.data
                mod_misc.sample_rate_controller_function = form.sample_rate_controller_function.data
                mod_misc.sample_rate_controller_input = form.sample_rate_controller_input.data
                mod_misc.sample_rate_controller_output = form.sample_rate_controller_output.data
                mod_misc.sample_rate_controller_pid = form.sample_rate_controller_pid.data
                mod_misc.sample_rate_controller_widget = form.sample_rate_controller_widget.data

                if form.use_database.data == "influxdb_1":
                    mod_misc.measurement_db_name = "influxdb"
                    mod_misc.measurement_db_version = "1"
                elif form.use_database.data == "influxdb_2":
                    mod_misc.measurement_db_name = "influxdb"
                    mod_misc.measurement_db_version = "2"

                mod_misc.measurement_db_retention_policy = form.measurement_db_retention_policy.data
                mod_misc.measurement_db_host = form.measurement_db_host.data
                mod_misc.measurement_db_port = form.measurement_db_port.data
                mod_misc.measurement_db_dbname = form.measurement_db_dbname.data
                if form.measurement_db_user.data:
                    mod_misc.measurement_db_user = form.measurement_db_user.data
                if (form.measurement_db_password.data and
                        form.measurement_db_password.data.strip() != '' and
                        form.measurement_db_password.data != mod_misc.measurement_db_password):
                    mod_misc.measurement_db_password = form.measurement_db_password.data

                mod_misc.grid_cell_height = form.grid_cell_height.data
                mod_misc.max_amps = form.max_amps.data
                mod_misc.output_usage_volts = form.output_stats_volts.data
                mod_misc.output_usage_cost = form.output_stats_cost.data
                mod_misc.output_usage_currency = form.output_stats_currency.data
                mod_misc.output_usage_dayofmonth = form.output_stats_day_month.data
                mod_misc.output_usage_report_gen = form.output_usage_report_gen.data
                mod_misc.output_usage_report_span = form.output_usage_report_span.data
                mod_misc.output_usage_report_day = form.output_usage_report_day.data
                mod_misc.output_usage_report_hour = form.output_usage_report_hour.data
                mod_misc.stats_opt_out = form.stats_opt_out.data
                # Detailed tier is only valid while basic statistics are on.
                mod_misc.stats_detail_opt_in = stats_detail_value(
                    form.stats_opt_out.data, form.stats_detail_opt_in.data)
                mod_misc.stats_areas = bool(form.stats_areas.data)
                mod_misc.enable_upgrade_check = form.enable_upgrade_check.data
                mod_misc.net_test_ip = form.net_test_ip.data
                mod_misc.net_test_port = form.net_test_port.data
                mod_misc.net_test_timeout = form.net_test_timeout.data

                mod_ai_settings = AIGlobalSettings.query.first()
                if mod_ai_settings is None:
                    mod_ai_settings = AIGlobalSettings()
                    db.session.add(mod_ai_settings)
                mod_ai_settings.ai_enabled = form.ai_enabled.data
                mod_ai_settings.mcp_http_enabled = form.mcp_http_enabled.data
                mod_ai_settings.user_string_translation_enabled = \
                    form.user_string_translation_enabled.data

                mod_user = User.query.filter(
                    User.id == flask_login.current_user.id).first()
                mod_user.landing_page = form.landing_page.data
                mod_user.index_page = form.index_page.data
                mod_user.language = form.language.data

                db.session.commit()
                audit_log(audit.SETTINGS_CHANGE, target_type='Misc',
                          target_name='General Settings',
                          before=_audit_before,
                          after={'force_https': mod_misc.force_https,
                                 'hostname_override': mod_misc.hostname_override,
                                 # 전역 tz 는 모든 예약의 벽시계 해석을 바꾸므로
                                 # 바뀐 경우 반드시 남긴다(바뀌지 않았으면
                                 # _audit_before 에도 없어 before/after 가 모두
                                 # 조용하다).
                                 **({'timezone': mod_misc.timezone}
                                    if 'timezone' in _audit_before else {}),
                                 **({'matter_enabled': bool(mod_misc.matter_enabled)}
                                    if 'matter_enabled' in _audit_before else {}),
                                 **({'twin_enabled': bool(mod_misc.twin_enabled)}
                                    if 'twin_enabled' in _audit_before else {}),
                                 **({'twin_run_times': mod_misc.twin_run_times}
                                    if 'twin_run_times' in _audit_before else {})})
                invalidate_misc_cache()
                control = DaemonControl()
                control.refresh_daemon_misc_settings()
                messages["success"].append('{action} {controller}'.format(
                    action=TRANSLATIONS['modify']['title'],
                    controller=gettext("General Settings")))

                if reload_frontend:
                    # Reload web server
                    logger.info("Reloading frontend in 10 seconds")
                    reload_frontend(delay_sec=10, logger=logger)

            except Exception as except_msg:
                messages["error"].append(except_msg)
    else:
        for field, errors in form.errors.items():
            for error in errors:
                messages["error"].append(
                    gettext("Error in the %(field)s field - %(err)s",
                        field=getattr(form, field).label.text,
                        err=error))

    return messages


def settings_map_mod(form):
    """Modify common map location settings."""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    if not form.validate():
        for field, errors in form.errors.items():
            for error in errors:
                messages["error"].append(
                    gettext("Error in the %(field)s field - %(err)s",
                            field=getattr(form, field).label.text,
                            err=error))
        return messages

    lat = form.map_latitude.data
    lng = form.map_longitude.data
    label = form.map_location_label.data

    # Require both or neither
    if (lat is None) ^ (lng is None):
        messages["error"].append(gettext("Enter both latitude and longitude, or leave both empty."))
        return messages

    try:
        mod_misc = Misc.query.first()
        if mod_misc is None:
            messages["error"].append(gettext("Misc settings row not found"))
            return messages

        mod_misc.map_latitude = lat
        mod_misc.map_longitude = lng
        mod_misc.map_location_label = label or ''

        db.session.commit()
        messages["success"].append(gettext("Default map location has been saved."))
    except Exception as except_msg:
        messages["error"].append(str(except_msg))

    return messages


def settings_diagnostic_mod(form):
    """
    Placeholder for diagnostic settings handler.
    Currently no diagnostic settings are persisted, so just validate and return.
    """
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    if not form.validate():
        for field, errors in form.errors.items():
            for error in errors:
                messages["error"].append(
                    gettext("Error in the %(field)s field - %(err)s",
                            field=getattr(form, field).label.text,
                            err=error))
        return messages

    # Regenerate widget HTML (settings/diagnostic button)
    if getattr(form, "regenerate_widget_html", None) and form.regenerate_widget_html.data:
        try:
            settings_regenerate_widget_html()
            flash(gettext("Widget HTML regeneration started."), "success")
        except Exception as exc:
            logger.exception("Error while regenerating widget HTML")
            flash(gettext("Failed to regenerate widget HTML: %(err)s", err=exc), "error")
        return messages

    # Dispatch each button to its handler (one action per submit)
    if getattr(form, "delete_dashboard_elements", None) and form.delete_dashboard_elements.data:
        settings_diagnostic_delete_dashboard_elements()
        return messages
    if getattr(form, "delete_inputs", None) and form.delete_inputs.data:
        settings_diagnostic_delete_inputs()
        return messages
    if getattr(form, "delete_notes_tags", None) and form.delete_notes_tags.data:
        settings_diagnostic_delete_notes_tags()
        return messages
    if getattr(form, "delete_outputs", None) and form.delete_outputs.data:
        settings_diagnostic_delete_outputs()
        return messages
    if getattr(form, "delete_functions", None) and form.delete_functions.data:
        settings_diagnostic_delete_functions()
        return messages
    if getattr(form, "delete_settings_database", None) and form.delete_settings_database.data:
        settings_diagnostic_delete_settings_database()
        return messages
    if getattr(form, "delete_file_dependency", None) and form.delete_file_dependency.data:
        settings_diagnostic_delete_file('dependency')
        return messages
    if getattr(form, "delete_file_upgrade", None) and form.delete_file_upgrade.data:
        settings_diagnostic_delete_file('upgrade')
        return messages
    if getattr(form, "recreate_influxdb_db_1", None) and form.recreate_influxdb_db_1.data:
        settings_diagnostic_recreate_influxdb_db_1()
        return messages
    if getattr(form, "recreate_influxdb_db_2", None) and form.recreate_influxdb_db_2.data:
        settings_diagnostic_recreate_influxdb_db_2()
        return messages
    if getattr(form, "reset_email_counter", None) and form.reset_email_counter.data:
        settings_diagnostic_reset_email_counter()
        return messages
    if getattr(form, "install_dependencies", None) and form.install_dependencies.data:
        settings_diagnostic_install_dependencies()
        return messages
    if getattr(form, "upgrade_master", None) and form.upgrade_master.data:
        settings_diagnostic_upgrade_master()
        return messages

    messages["info"].append(gettext("No diagnostic settings to save."))
    return messages


def settings_function_import(form):
    """
    Receive a function module file, check it for errors, add it to AoT controller list
    """
    action = '{action} {controller}'.format(
        action=gettext("Import"),
        controller=TRANSLATIONS['controller']['title'])
    error = []

    controller_info = None

    try:
        install_dir = os.path.abspath(INSTALL_DIRECTORY)
        tmp_directory = os.path.join(install_dir, 'aot/functions/tmp_functions')
        assure_path_exists(tmp_directory)
        assure_path_exists(PATH_FUNCTIONS_CUSTOM)
        tmp_name = 'tmp_function_testing.py'
        full_path_tmp = os.path.join(tmp_directory, tmp_name)

        if not form.import_controller_file.data:
            error.append('No file present')
        elif form.import_controller_file.data.filename == '':
            error.append('No file name')
        else:
            form.import_controller_file.data.save(full_path_tmp)

        try:
            controller_info, status = load_module_from_file(full_path_tmp, 'functions')
            if not controller_info or not hasattr(controller_info, 'FUNCTION_INFORMATION'):
                error.append("Could not load FUNCTION_INFORMATION dictionary from "
                             "the uploaded controller module")
        except Exception:
            error.append("Could not load uploaded file as a python module:\n"
                         "{}".format(traceback.format_exc()))

        dict_controllers = parse_function_information()
        list_controllers = []
        for each_key in dict_controllers.keys():
            list_controllers.append(each_key.lower())

        if not error:
            if 'function_name_unique' not in controller_info.FUNCTION_INFORMATION:
                error.append(
                    "'function_name_unique' not found in "
                    "FUNCTION_INFORMATION dictionary")
            elif controller_info.FUNCTION_INFORMATION['function_name_unique'] == '':
                error.append("'function_name_unique' is empty")
            elif controller_info.FUNCTION_INFORMATION['function_name_unique'].lower() in list_controllers:
                error.append(
                    "'function_name_unique' is not unique, there "
                    "is already an controller with that name ({})".format(
                        controller_info.FUNCTION_INFORMATION['function_name_unique'].lower()))

            if 'function_name' not in controller_info.FUNCTION_INFORMATION:
                error.append("'function_name' not found in FUNCTION_INFORMATION dictionary")
            elif controller_info.FUNCTION_INFORMATION['function_name'] == '':
                error.append("'function_name' is empty")

            if 'dependencies_module' in controller_info.FUNCTION_INFORMATION:
                if not isinstance(controller_info.FUNCTION_INFORMATION['dependencies_module'], list):
                    error.append("'dependencies_module' must be a list of tuples")
                else:
                    for each_dep in controller_info.FUNCTION_INFORMATION['dependencies_module']:
                        if not isinstance(each_dep, tuple):
                            error.append("'dependencies_module' must be a list of tuples")
                        elif len(each_dep) != 3:
                            error.append("'dependencies_module': tuples in list must have 3 items")
                        elif not each_dep[0] or not each_dep[1] or not each_dep[2]:
                            error.append(
                                "'dependencies_module': tuples in list must "
                                "not be empty")
                        elif each_dep[0] not in ['internal', 'pip-pypi', 'apt']:
                            error.append(
                                "'dependencies_module': first in tuple "
                                "must be 'internal', 'pip-pypi', "
                                "or 'apt'")

        if not error:
            # Determine filename
            unique_name = '{}.py'.format(controller_info.FUNCTION_INFORMATION['function_name_unique'].lower())

            # Move module from temp directory to function directory
            full_path_final = os.path.join(PATH_FUNCTIONS_CUSTOM, unique_name)
            os.rename(full_path_tmp, full_path_final)

            # Reload frontend to refresh the controllers
            reload_frontend(logger=logger)
            flash(gettext('Frontend reloaded to scan for new Controller Modules'), 'success')

    except Exception as err:
        logger.exception("Function Import")
        error.append("Exception: {}".format(err))

    flash_success_errors(error, action, url_for('routes_settings.settings_function'))


def settings_function_delete(form):
    action = '{action} {controller}'.format(
        action=gettext("Import"),
        controller=TRANSLATIONS['controller']['title'])
    error = []

    controller_device_name = form.controller_id.data
    file_name = '{}.py'.format(form.controller_id.data.lower())
    full_path_file = os.path.join(PATH_FUNCTIONS_CUSTOM, file_name)

    if not error:
        # Check if any Controller entries exist
        controller_dev = CustomController.query.filter(
            CustomController.device == controller_device_name).count()
        if controller_dev:
            error.append("Cannot delete Controller Module if there are still "
                         "Controller entries using it. Deactivate and delete all "
                         "Controller entries that use this module before deleting "
                         "the module.")

    if not error:
        os.remove(full_path_file)

        # Reload frontend to refresh the controllers
        reload_frontend(logger=logger)
        flash(gettext('Frontend reloaded to scan for new Controller Modules'), 'success')

    flash_success_errors(error, action, url_for('routes_settings.settings_function'))


def settings_action_import(form):
    """
    Receive an action module file, check it for errors, add it to AoT controller list
    """
    action = '{action} {controller}'.format(
        action=gettext("Import"),
        controller=TRANSLATIONS['actions']['title'])
    error = []

    action_info = None

    try:
        install_dir = os.path.abspath(INSTALL_DIRECTORY)
        tmp_directory = os.path.join(install_dir, 'aot/actions/tmp_actions')
        assure_path_exists(tmp_directory)
        assure_path_exists(PATH_ACTIONS_CUSTOM)
        tmp_name = 'tmp_action_testing.py'
        full_path_tmp = os.path.join(tmp_directory, tmp_name)

        if not form.import_action_file.data:
            error.append('No file present')
        elif form.import_action_file.data.filename == '':
            error.append('No file name')
        else:
            form.import_action_file.data.save(full_path_tmp)

        try:
            action_info, status = load_module_from_file(full_path_tmp, 'actions')
            if not action_info or not hasattr(action_info, 'ACTION_INFORMATION'):
                error.append("Could not load ACTION_INFORMATION dictionary from "
                             "the uploaded action module")
        except Exception:
            error.append("Could not load uploaded file as a python module:\n"
                         "{}".format(traceback.format_exc()))

        dict_actions = parse_action_information()
        list_actions = []
        for each_key in dict_actions.keys():
            list_actions.append(each_key.lower())

        if not error:
            if 'name_unique' not in action_info.ACTION_INFORMATION:
                error.append(
                    "'name_unique' not found in "
                    "ACTION_INFORMATION dictionary")
            elif action_info.ACTION_INFORMATION['name_unique'] == '':
                error.append("'name_unique' is empty")
            elif action_info.ACTION_INFORMATION['name_unique'].lower() in list_actions:
                error.append(
                    "'name_unique' is not unique, there "
                    "is already an action with that name ({})".format(
                        action_info.ACTION_INFORMATION['name_unique'].lower()))

            if 'name' not in action_info.ACTION_INFORMATION:
                error.append("'name' not found in ACTION_INFORMATION dictionary")
            elif action_info.ACTION_INFORMATION['name'] == '':
                error.append("'name' is empty")

            if 'dependencies_module' in action_info.ACTION_INFORMATION:
                if not isinstance(action_info.ACTION_INFORMATION['dependencies_module'], list):
                    error.append("'dependencies_module' must be a list of tuples")
                else:
                    for each_dep in action_info.ACTION_INFORMATION['dependencies_module']:
                        if not isinstance(each_dep, tuple):
                            error.append("'dependencies_module' must be a list of tuples")
                        elif len(each_dep) != 3:
                            error.append("'dependencies_module': tuples in list must have 3 items")
                        elif not each_dep[0] or not each_dep[1] or not each_dep[2]:
                            error.append(
                                "'dependencies_module': tuples in list must "
                                "not be empty")
                        elif each_dep[0] not in ['internal', 'pip-pypi', 'apt']:
                            error.append(
                                "'dependencies_module': first in tuple "
                                "must be 'internal', 'pip-pypi', "
                                "or 'apt'")

        if not error:
            # Determine filename
            unique_name = '{}.py'.format(action_info.ACTION_INFORMATION['name_unique'].lower())

            # Move module from temp directory to function directory
            full_path_final = os.path.join(PATH_ACTIONS_CUSTOM, unique_name)
            os.rename(full_path_tmp, full_path_final)

            # Reload frontend to refresh the actions
            reload_frontend(logger=logger)
            flash(gettext('Frontend reloaded to scan for new Action Modules'), 'success')

    except Exception as err:
        logger.exception("Action Import")
        error.append("Exception: {}".format(err))

    flash_success_errors(error, action, url_for('routes_settings.settings_action'))


def settings_action_delete(form):
    action = '{action} {controller}'.format(
        action=gettext("Import"),
        controller=TRANSLATIONS['actions']['title'])
    error = []

    action_device_name = form.action_id.data
    file_name = '{}.py'.format(form.action_id.data.lower())
    full_path_file = os.path.join(PATH_ACTIONS_CUSTOM, file_name)

    # Check if any action entries exist
    action_dev = Actions.query.filter(
        Actions.action_type == action_device_name).count()
    if action_dev:
        error.append("Cannot delete Action Module if there are still "
                     "Action entries using it. Delete all "
                     "Action entries that use this module before deleting "
                     "the module.")

    if not error:
        os.remove(full_path_file)

        # Reload frontend to refresh the actions
        reload_frontend(logger=logger)
        flash(gettext('Frontend reloaded to scan for new Action Modules'), 'success')

    flash_success_errors(error, action, url_for('routes_settings.settings_function'))


def settings_input_import(form):
    """
    Receive an input module file, check it for errors, add it to AoT input list
    """
    action = '{action} {controller}'.format(
        action=gettext("Import"),
        controller=TRANSLATIONS['input']['title'])
    error = []

    input_info = None

    try:
        # correct_format = 'AoT_AOTVERSION_Settings_DBVERSION_HOST_DATETIME.zip'
        install_dir = os.path.abspath(INSTALL_DIRECTORY)
        tmp_directory = os.path.join(install_dir, 'aot/inputs/tmp_inputs')
        assure_path_exists(tmp_directory)
        assure_path_exists(PATH_INPUTS_CUSTOM)
        tmp_name = 'tmp_input_testing.py'
        full_path_tmp = os.path.join(tmp_directory, tmp_name)

        if not form.import_input_file.data:
            error.append('No file present')
        elif form.import_input_file.data.filename == '':
            error.append('No file name')
        else:
            form.import_input_file.data.save(full_path_tmp)

        try:
            input_info, status = load_module_from_file(full_path_tmp, 'inputs')
            if not input_info and status != "success":
                error.append(status)
            if input_info and not hasattr(input_info, 'INPUT_INFORMATION'):
                error.append("Could not load INPUT_INFORMATION dictionary from "
                             "the uploaded input module")
        except Exception:
            error.append("Could not load uploaded file as a python module:\n"
                         "{}".format(traceback.format_exc()))

        dict_inputs = parse_input_information()
        list_inputs = []
        for each_key in dict_inputs.keys():
            list_inputs.append(each_key.lower())

        if not error:
            if 'input_name_unique' not in input_info.INPUT_INFORMATION:
                error.append(
                    "'input_name_unique' not found in "
                    "INPUT_INFORMATION dictionary")
            elif input_info.INPUT_INFORMATION['input_name_unique'] == '':
                error.append("'input_name_unique' is empty")
            elif input_info.INPUT_INFORMATION['input_name_unique'].lower() in list_inputs:
                error.append(
                    "'input_name_unique' is not unique, there "
                    "is already an input with that name ({})".format(
                        input_info.INPUT_INFORMATION['input_name_unique'].lower()))

            if 'input_manufacturer' not in input_info.INPUT_INFORMATION:
                error.append(
                    "'input_manufacturer' not found in "
                    "INPUT_INFORMATION dictionary")
            elif input_info.INPUT_INFORMATION['input_manufacturer'] == '':
                error.append("'input_manufacturer' is empty")

            if 'input_name' not in input_info.INPUT_INFORMATION:
                error.append("'input_name' not found in INPUT_INFORMATION dictionary")
            elif input_info.INPUT_INFORMATION['input_name'] == '':
                error.append("'input_name' is empty")

            if 'measurements_name' not in input_info.INPUT_INFORMATION:
                error.append(
                    "'measurements_name' not found in "
                    "INPUT_INFORMATION dictionary")
            elif input_info.INPUT_INFORMATION['measurements_name'] == '':
                error.append("'measurements_name' list is empty")

            if 'measurements_dict' not in input_info.INPUT_INFORMATION:
                error.append(
                    "'measurements_dict' not found in "
                    "INPUT_INFORMATION dictionary")
            elif not input_info.INPUT_INFORMATION['measurements_dict']:
                if ('measurements_variable_amount' in input_info.INPUT_INFORMATION and
                   input_info.INPUT_INFORMATION['measurements_variable_amount']):
                    pass
                else:
                    error.append("'measurements_dict' list is empty")
            else:
                # Check that units and measurements exist in database
                for _, each_unit_measure in input_info.INPUT_INFORMATION['measurements_dict'].items():
                    if (each_unit_measure['unit'] not in UNITS and
                            not Unit.query.filter(Unit.name_safe == each_unit_measure['unit']).count()):
                        error.append(
                            "Unit not found in database. "
                            "Add the unit '{}' to the database before importing.".format(
                                each_unit_measure['unit']))
                    if (each_unit_measure['measurement'] not in MEASUREMENTS and
                            not Measurement.query.filter(Measurement.name_safe == each_unit_measure['measurement']).count()):
                        error.append(
                            "Measurement not found in database. "
                            "Add the measurement '{}' to the database before importing.".format(
                                each_unit_measure['measurement']))

            if 'dependencies_module' in input_info.INPUT_INFORMATION:
                if not isinstance(input_info.INPUT_INFORMATION['dependencies_module'], list):
                    error.append("'dependencies_module' must be a list of tuples")
                else:
                    for each_dep in input_info.INPUT_INFORMATION['dependencies_module']:
                        if not isinstance(each_dep, tuple):
                            error.append("'dependencies_module' must be a list of tuples")
                        elif len(each_dep) != 3:
                            error.append("'dependencies_module': tuples in list must have 3 items")
                        elif not each_dep[0] or not each_dep[1] or not each_dep[2]:
                            error.append("'dependencies_module': tuples in list must not be empty")
                        elif each_dep[0] not in ['internal', 'pip-pypi', 'apt']:
                            error.append(
                                "'dependencies_module': first in tuple "
                                "must be 'internal', 'pip-pypi', "
                                "or 'apt'")

        if not error:
            # Determine filename
            unique_name = '{}.py'.format(input_info.INPUT_INFORMATION['input_name_unique'].lower())

            # Move module from temp directory to custom_input directory
            full_path_final = os.path.join(PATH_INPUTS_CUSTOM, unique_name)
            os.rename(full_path_tmp, full_path_final)

            # Reload frontend to refresh the inputs
            reload_frontend(logger=logger)
            flash(gettext('Frontend reloaded to scan for new Input Modules'), 'success')

    except Exception as err:
        error.append("Exception: {}".format(err))

    flash_success_errors(error, action, url_for('routes_settings.settings_input'))


def settings_input_delete(form):
    action = '{action} {controller}'.format(
        action=gettext("Import"),
        controller=TRANSLATIONS['input']['title'])
    error = []

    input_device_name = form.input_id.data
    file_name = '{}.py'.format(form.input_id.data.lower())
    full_path_file = os.path.join(PATH_INPUTS_CUSTOM, file_name)

    if not error:
        # Check if any Input entries exist
        input_dev = Input.query.filter(Input.device == input_device_name).count()
        if input_dev:
            error.append("Cannot delete Input Module if there are still "
                         "Input entries using it. Deactivate and delete all "
                         "Input entries that use this module before deleting "
                         "the module.")

    if not error:
        os.remove(full_path_file)

        # Reload frontend to refresh the inputs
        reload_frontend(logger=logger)
        flash(gettext('Frontend reloaded to scan for new Input Modules'), 'success')

    flash_success_errors(error, action, url_for('routes_settings.settings_input'))


def settings_output_import(form):
    """
    Receive an output module file, check it for errors, add it to AoT output list
    """
    action = '{action} {controller}'.format(
        action=gettext("Import"),
        controller=TRANSLATIONS['output']['title'])
    error = []

    output_info = None

    try:
        # correct_format = 'AoT_AOTVERSION_Settings_DBVERSION_HOST_DATETIME.zip'
        install_dir = os.path.abspath(INSTALL_DIRECTORY)
        tmp_directory = os.path.join(install_dir, 'aot/outputs/tmp_outputs')
        assure_path_exists(tmp_directory)
        assure_path_exists(PATH_OUTPUTS_CUSTOM)
        tmp_name = 'tmp_output_testing.py'
        full_path_tmp = os.path.join(tmp_directory, tmp_name)

        if not form.import_output_file.data:
            error.append('No file present')
        elif form.import_output_file.data.filename == '':
            error.append('No file name')
        else:
            form.import_output_file.data.save(full_path_tmp)

        try:
            output_info, status = load_module_from_file(full_path_tmp, 'outputs')
            if not output_info or not hasattr(output_info, 'OUTPUT_INFORMATION'):
                error.append("Could not load OUTPUT_INFORMATION dictionary from "
                             "the uploaded output module")
        except Exception:
            error.append("Could not load uploaded file as a python module:\n"
                         "{}".format(traceback.format_exc()))

        dict_outputs = parse_output_information()
        list_outputs = []
        for each_key in dict_outputs.keys():
            list_outputs.append(each_key.lower())

        if not error:
            if 'output_name_unique' not in output_info.OUTPUT_INFORMATION:
                error.append(
                    "'output_name_unique' not found in "
                    "OUTPUT_INFORMATION dictionary")
            elif output_info.OUTPUT_INFORMATION['output_name_unique'] == '':
                error.append("'output_name_unique' is empty")
            elif output_info.OUTPUT_INFORMATION['output_name_unique'].lower() in list_outputs:
                error.append(
                    "'output_name_unique' is not unique, there "
                    "is already an output with that name ({})".format(
                        output_info.OUTPUT_INFORMATION['output_name_unique'].lower()))

            if 'output_name' not in output_info.OUTPUT_INFORMATION:
                error.append("'output_name' not found in OUTPUT_INFORMATION dictionary")
            elif output_info.OUTPUT_INFORMATION['output_name'] == '':
                error.append("'output_name' is empty")

            if 'measurements_dict' not in output_info.OUTPUT_INFORMATION:
                error.append("'measurements_dict' not found in OUTPUT_INFORMATION dictionary")
            elif not output_info.OUTPUT_INFORMATION['measurements_dict']:
                if ('measurements_variable_amount' in output_info.OUTPUT_INFORMATION and
                   output_info.OUTPUT_INFORMATION['measurements_variable_amount']):
                    pass
                else:
                    error.append("'measurements_dict' list is empty")
            else:
                # Check that units and measurements exist in database
                for _, each_unit_measure in output_info.OUTPUT_INFORMATION['measurements_dict'].items():
                    if (each_unit_measure['unit'] not in UNITS and
                            not Unit.query.filter(Unit.name_safe == each_unit_measure['unit']).count()):
                        error.append(
                            "Unit not found in database. "
                            "Add the unit '{}' to the database before importing.".format(
                                each_unit_measure['unit']))
                    if (each_unit_measure['measurement'] not in MEASUREMENTS and
                            not Measurement.query.filter(Measurement.name_safe == each_unit_measure['measurement']).count()):
                        error.append(
                            "Measurement not found in database. "
                            "Add the measurement '{}' to the database before importing.".format(
                                each_unit_measure['measurement']))

            if 'dependencies_module' in output_info.OUTPUT_INFORMATION:
                if not isinstance(output_info.OUTPUT_INFORMATION['dependencies_module'], list):
                    error.append("'dependencies_module' must be a list of tuples")
                else:
                    for each_dep in output_info.OUTPUT_INFORMATION['dependencies_module']:
                        if not isinstance(each_dep, tuple):
                            error.append("'dependencies_module' must be a list of tuples")
                        elif len(each_dep) != 3:
                            error.append("'dependencies_module': tuples in list must have 3 items")
                        elif not each_dep[0] or not each_dep[1] or not each_dep[2]:
                            error.append("'dependencies_module': tuples in list must not be empty")
                        elif each_dep[0] not in ['internal', 'pip-pypi', 'apt']:
                            error.append(
                                "'dependencies_module': first in tuple "
                                "must be 'internal', 'pip-pypi', "
                                "or 'apt'")

        if not error:
            # Determine filename
            unique_name = '{}.py'.format(output_info.OUTPUT_INFORMATION['output_name_unique'].lower())

            # Move module from temp directory to custom_output directory
            full_path_final = os.path.join(PATH_OUTPUTS_CUSTOM, unique_name)
            os.rename(full_path_tmp, full_path_final)

            # Reload frontend to refresh the outputs
            reload_frontend(logger=logger)
            flash(gettext('Frontend reloaded to scan for new Output Modules'), 'success')

    except Exception as err:
        error.append("Exception: {}".format(err))

    flash_success_errors(error, action, url_for('routes_settings.settings_output'))


def settings_output_delete(form):
    action = '{action} {controller}'.format(
        action=gettext("Import"),
        controller=TRANSLATIONS['output']['title'])
    error = []

    output_device_name = form.output_id.data
    file_name = '{}.py'.format(form.output_id.data.lower())
    full_path_file = os.path.join(PATH_OUTPUTS_CUSTOM, file_name)

    if not error:
        # Check if any Output entries exist
        output_dev = Output.query.filter(Output.output_type == output_device_name).count()
        if output_dev:
            error.append("Cannot delete Output Module if there are still "
                         "Output entries using it. Delete all Output entries "
                         "that use this module before deleting the module.")

    if not error:
        os.remove(full_path_file)

        # Reload frontend to refresh the outputs
        reload_frontend(logger=logger)
        flash(gettext('Frontend reloaded to scan for new Output Modules'), 'success')

    flash_success_errors(error, action, url_for('routes_settings.settings_output'))


def settings_widget_import(form):
    """
    Receive an widget module file, check it for errors, add it to AoT widget list
    """
    action = '{action} {controller}'.format(
        action=gettext("Import"),
        controller=TRANSLATIONS['widget']['title'])
    error = []

    widget_info = None

    try:
        # correct_format = 'AoT_AOTVERSION_Settings_DBVERSION_HOST_DATETIME.zip'
        install_dir = os.path.abspath(INSTALL_DIRECTORY)
        tmp_directory = os.path.join(install_dir, 'aot/widgets/tmp_widgets')
        assure_path_exists(tmp_directory)
        assure_path_exists(PATH_WIDGETS_CUSTOM)
        tmp_name = 'tmp_widget_testing.py'
        full_path_tmp = os.path.join(tmp_directory, tmp_name)

        if not form.import_widget_file.data:
            error.append('No file present')
        elif form.import_widget_file.data.filename == '':
            error.append('No file name')
        else:
            form.import_widget_file.data.save(full_path_tmp)

        try:
            widget_info, status = load_module_from_file(full_path_tmp, 'widgets')
            if not widget_info or not hasattr(widget_info, 'WIDGET_INFORMATION'):
                error.append("Could not load WIDGET_INFORMATION dictionary from "
                             "the uploaded widget module")
        except Exception:
            error.append("Could not load uploaded file as a python module:\n"
                         "{}".format(traceback.format_exc()))

        dict_widgets = parse_widget_information()
        list_widgets = []
        for each_key in dict_widgets.keys():
            list_widgets.append(each_key.lower())

        if not error:
            if 'widget_name_unique' not in widget_info.WIDGET_INFORMATION:
                error.append("'widget_name_unique' not found in WIDGET_INFORMATION dictionary")
            elif widget_info.WIDGET_INFORMATION['widget_name_unique'] == '':
                error.append("'widget_name_unique' is empty")
            elif widget_info.WIDGET_INFORMATION['widget_name_unique'].lower() in list_widgets:
                error.append(
                    "'widget_name_unique' is not unique, there "
                    "is already an widget with that name ({})".format(
                        widget_info.WIDGET_INFORMATION['widget_name_unique'].lower()))

            if 'widget_name' not in widget_info.WIDGET_INFORMATION:
                error.append("'widget_name' not found in WIDGET_INFORMATION dictionary")
            elif widget_info.WIDGET_INFORMATION['widget_name'] == '':
                error.append("'widget_name' is empty")

            if 'dependencies_module' in widget_info.WIDGET_INFORMATION:
                if not isinstance(widget_info.WIDGET_INFORMATION['dependencies_module'], list):
                    error.append("'dependencies_module' must be a list of tuples")
                else:
                    for each_dep in widget_info.WIDGET_INFORMATION['dependencies_module']:
                        if not isinstance(each_dep, tuple):
                            error.append("'dependencies_module' must be a list of tuples")
                        elif len(each_dep) != 3:
                            error.append("'dependencies_module': tuples in list must have 3 items")
                        elif not each_dep[0] or not each_dep[1] or not each_dep[2]:
                            error.append("'dependencies_module': tuples in list must not be empty")
                        elif each_dep[0] not in ['internal', 'pip-pypi', 'apt']:
                            error.append(
                                "'dependencies_module': first in tuple "
                                "must be 'internal', 'pip-pypi', "
                                "or 'apt'")

        if not error:
            # Determine filename
            unique_name = '{}.py'.format(widget_info.WIDGET_INFORMATION['widget_name_unique'].lower())

            # Move module from temp directory to custom_widget directory
            full_path_final = os.path.join(PATH_WIDGETS_CUSTOM, unique_name)
            os.rename(full_path_tmp, full_path_final)

            generate_widget_html()

            # Reload frontend to refresh the widgets
            reload_frontend(logger=logger)
            flash(gettext('Frontend reloaded to scan for new Widget Modules'), 'success')

    except Exception as err:
        error.append("Exception: {}".format(err))

    flash_success_errors(error, action, url_for('routes_settings.settings_widget'))


def settings_widget_delete(form):
    action = '{action} {controller}'.format(
        action=gettext("Import"),
        controller=TRANSLATIONS['widget']['title'])
    error = []

    widget_device_name = form.widget_id.data
    file_name = '{}.py'.format(form.widget_id.data.lower())
    full_path_file = os.path.join(PATH_WIDGETS_CUSTOM, file_name)

    if not error:
        # Check if any Widget entries exist
        widget_dev = Widget.query.filter(Widget.graph_type == widget_device_name).count()
        if widget_dev:
            error.append("Cannot delete Widget Module if there are still "
                         "Widget entries using it. Delete all Widget entries "
                         "that use this module before deleting the module.")

    if not error:
        os.remove(full_path_file)

        # Reload frontend to refresh the widgets
        reload_frontend(logger=logger)
        flash(gettext('Frontend reloaded to scan for new Widget Modules'), 'success')

    flash_success_errors(error, action, url_for('routes_settings.settings_widget'))


def settings_measurement_add(form):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['add']['title'],
        controller=TRANSLATIONS['measurement']['title'])
    error = []
    choices_meas = choices_measurements(Measurement.query.all())

    new_measurement = Measurement()
    new_measurement.name = form.name.data
    new_measurement.units = ",".join(form.units.data)

    name_safe = re.sub('[^0-9a-zA-Z]+', '_', form.id.data)
    if name_safe.endswith('_'):
        name_safe = name_safe[:-1]
    if name_safe in choices_meas:
        error.append("Measurement name already exists: {name}".format(
            name=name_safe))

    new_measurement.name_safe = name_safe

    try:
        if not error:
            new_measurement.save()
            flash(gettext(
                "Measurement with ID %(id)s (%(uuid)s) successfully added",
                id=new_measurement.id,
                uuid=new_measurement.unique_id),
                  "success")
    except sqlalchemy.exc.OperationalError as except_msg:
        error.append(except_msg)
    except sqlalchemy.exc.IntegrityError as except_msg:
        error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_measurement'))


def settings_measurement_mod(form):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['modify']['title'],
        controller=TRANSLATIONS['measurement']['title'])
    error = []
    try:
        mod_measurement = Measurement.query.filter(
            Measurement.unique_id == form.measurement_id.data).first()
        mod_measurement.name = form.name.data
        mod_measurement.units = ",".join(form.units.data)

        name_safe = re.sub('[^0-9a-zA-Z]+', '_', form.id.data)
        if name_safe.endswith('_'):
            name_safe = name_safe[:-1]

        if name_safe != mod_measurement.name_safe:  # Change measurement name
            # Ensure no Inputs depend on this measurement
            for _, each_data in parse_input_information().items():
                if 'measurements_dict' in each_data:
                    for _, each_channel_data in each_data['measurements_dict'].items():
                        if ('measurement' in each_channel_data and
                                each_channel_data['measurement'] == mod_measurement.name_safe):
                            error.append(
                                "Cannot change the name of this measurement "
                                "because an Input depends on it.")
            # Ensure a measurement doesn't already exist with the new name
            if (Measurement.query.filter(
                    and_(Measurement.name_safe == name_safe,
                         Measurement.unique_id != mod_measurement.unique_id)).count() or
                    name_safe in MEASUREMENTS):
                error.append("Measurement name already exists: {name}".format(
                    name=name_safe))
            else:
                mod_measurement.name_safe = name_safe

        if not error:
            db.session.commit()
    except Exception as except_msg:
        error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_measurement'))


def settings_measurement_del(unique_id):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['delete']['title'],
        controller=TRANSLATIONS['measurement']['title'])
    error = []

    measurement = Measurement.query.filter(
        Measurement.unique_id == unique_id).first()

    # Ensure no Inputs depend on this measurement
    for _, each_data in parse_input_information().items():
        if 'measurements_dict' in each_data:
            for _, each_channel_data in each_data['measurements_dict'].items():
                if ('measurement' in each_channel_data and
                        each_channel_data['measurement'] == measurement.name_safe):
                    error.append("Cannot delete this measurement because "
                                 "an Input depends on it.")

    try:
        if not error:
            delete_entry_with_id(Measurement, unique_id)
    except Exception as except_msg:
        error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_measurement'))


def settings_unit_add(form):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['add']['title'],
        controller=gettext("Unit"))
    error = []
    choices_unit = choices_units(Unit.query.all())

    if form.validate():
        name_safe = re.sub('[^0-9a-zA-Z]+', '_', form.id.data)
        if name_safe.endswith('_'):
            name_safe = name_safe[:-1]

        if name_safe in choices_unit:
            error.append("Unit name already exists: {name}".format(
                name=name_safe))

        new_unit = Unit()
        new_unit.name_safe = name_safe
        new_unit.name = form.name.data
        new_unit.unit = form.unit.data

        try:
            if not error:
                new_unit.save()
                flash(gettext(
                    "Unit with ID %(id)s (%(uuid)s) successfully added",
                    id=new_unit.id,
                    uuid=new_unit.unique_id),
                    "success")
        except sqlalchemy.exc.OperationalError as except_msg:
            error.append(except_msg)
        except sqlalchemy.exc.IntegrityError as except_msg:
            error.append(except_msg)

        flash_success_errors(
            error, action, url_for('routes_settings.settings_measurement'))
    else:
        flash_form_errors(form)


def settings_unit_mod(form, *_args, **_kwargs):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['modify']['title'],
        controller=gettext("Unit"))
    error = []
    try:
        mod_unit = Unit.query.filter(
            Unit.unique_id == form.unit_id.data).first()

        name_safe = re.sub('[^0-9a-zA-Z]+', '_', form.id.data)
        if name_safe.endswith('_'):
            name_safe = name_safe[:-1]

        conversions = Conversion.query.filter(or_(
            Conversion.convert_unit_from == mod_unit.name_safe,
            Conversion.convert_unit_to == mod_unit.name_safe
        )).count()

        if (Unit.query.filter(
                and_(Unit.name_safe == name_safe,
                     Unit.unique_id != form.unit_id.data)).count() or
                name_safe in UNITS):
            error.append("Unit name already exists: {name}".format(
                name=name_safe))
        elif mod_unit.name_safe != name_safe:
            if conversions:
                error.append(
                    "Unit belongs to a conversion."
                    "Delete conversion(s) before changing unit.")
            else:
                # Ensure no Inputs depend on this measurement
                for _, each_data in parse_input_information().items():
                    if 'measurements_dict' in each_data:
                        for _, each_channel_data in each_data['measurements_dict'].items():
                            if ('unit' in each_channel_data and
                                    each_channel_data['unit'] == mod_unit.name_safe):
                                error.append(
                                    "Cannot change the name of this unit "
                                    "because an Input depends on it.")

        mod_unit.name = form.name.data
        mod_unit.unit = form.unit.data
        mod_unit.name_safe = name_safe

        if not error:
            db.session.commit()
    except Exception as except_msg:
        error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_measurement'))


def settings_unit_del(unique_id):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['delete']['title'],
        controller=gettext("Unit"))
    error = []

    del_unit = Unit.query.filter(
        Unit.unique_id == unique_id).first()

    conversions = Conversion.query.filter(or_(
        Conversion.convert_unit_from == del_unit.name_safe,
        Conversion.convert_unit_to == del_unit.name_safe
    )).count()

    if conversions:
        error.append(
            "Unit belongs to a conversion."
            "Delete conversion(s) before deleting unit.")

    # Ensure no Inputs depend on this unit
    for _, each_data in parse_input_information().items():
        if 'measurements_dict' in each_data:
            for _, each_channel_data in each_data['measurements_dict'].items():
                if ('unit' in each_channel_data and
                        each_channel_data['unit'] == del_unit.name_safe):
                    error.append("Cannot delete this unit because an "
                                 "Input depends on it.")

    try:
        if not error:
            delete_entry_with_id(Unit, unique_id)
    except Exception as except_msg:
        error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_measurement'))


def settings_convert_add(form):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['add']['title'],
        controller=gettext("Conversion"))
    error = []

    conversion = Conversion.query.all()

    conversion_str = '{fr}_to_{to}'.format(
        fr=form.convert_unit_from.data, to=form.convert_unit_to.data)
    if conversion_str in all_conversions(conversion):
        error.append("Conversion '{cs}' already exists.".format(
            cs=conversion_str))

    if 'x' not in form.equation.data:
        error.append("'x' must appear in the equation.")

    if form.validate():
        new_conversion = Conversion()
        new_conversion.convert_unit_from = form.convert_unit_from.data
        new_conversion.convert_unit_to = form.convert_unit_to.data
        new_conversion.equation = form.equation.data

        try:
            if not error:
                new_conversion.save()
                flash(gettext(
                    "Conversion with ID %(id)s (%(uuid)s) successfully added",
                    id=new_conversion.id,
                    uuid=new_conversion.unique_id),
                    "success")
        except sqlalchemy.exc.OperationalError as except_msg:
            error.append(except_msg)
        except sqlalchemy.exc.IntegrityError as except_msg:
            error.append(except_msg)

        flash_success_errors(
            error, action, url_for('routes_settings.settings_measurement'))
    else:
        flash_form_errors(form)


def settings_convert_mod(form, *_args, **_kwargs):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['modify']['title'],
        controller=gettext("Conversion"))
    error = []

    if 'x' not in form.equation.data:
        error.append("'x' must appear in the equation")

    try:
        mod_conversion = Conversion.query.filter(
            Conversion.unique_id == form.conversion_id.data).first()

        # Don't allow conversion to be changed for an active controller
        error = check_conversion_being_used(mod_conversion, error, state='active')

        if not error:
            # Don't allow from conversion to be changed for an inactive controller
            if mod_conversion.convert_unit_from != form.convert_unit_from.data:
                error = check_conversion_being_used(mod_conversion, error, state='inactive')

            if not mod_conversion.protected:
                mod_conversion.convert_unit_from = form.convert_unit_from.data
                mod_conversion.convert_unit_to = form.convert_unit_to.data
            mod_conversion.equation = form.equation.data
            db.session.commit()
    except Exception as except_msg:
        error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_measurement'))


def settings_conversion_add(form, *_args, **_kwargs):
    """
    Compatibility wrapper for routes that still call the legacy name.
    """
    return settings_convert_add(form)


def settings_conversion_mod(form, *_args, **_kwargs):
    """
    Compatibility wrapper for routes that still call the legacy name.
    """
    return settings_convert_mod(form)


def choices_conversions(conversions, units):
    """
    Return a list of conversion choices for templates expecting this helper.
    Format matches other choice helpers: [{'item': 'C_to_F', 'value': 'uuid'}, ...]
    """
    unit_lookup = {u.name_safe: u.name for u in units} if units else {}
    choices = []
    for conv in conversions:
        from_label = unit_lookup.get(conv.convert_unit_from, conv.convert_unit_from)
        to_label = unit_lookup.get(conv.convert_unit_to, conv.convert_unit_to)
        label = f"{from_label}_to_{to_label}"
        choices.append({
            'item': label,
            'value': conv.unique_id
        })
    return choices


def settings_convert_del(unique_id):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['delete']['title'],
        controller=gettext("Conversion"))
    error = []

    try:
        conv = Conversion.query.filter(
            Conversion.unique_id == unique_id).first()

        # Don't allow conversion to be changed for an active controller
        error = check_conversion_being_used(conv, error, state='active')

        if not error:
            # Delete conversion from any controllers
            remove_conversion_from_controllers(unique_id)
            delete_entry_with_id(Conversion, unique_id)
    except Exception as except_msg:
        error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_measurement'))


def check_conversion_being_used(conv, error, state=None):
    """
    Check if a controller is currently active/inactive and using the conversion
    If so, cannot edit the database/modify the conversion
    """
    try:
        device_measurements = DeviceMeasurements.query.all()

        list_measurements = [Input, PID,]

        for each_device_type in list_measurements:
            for each_device in each_device_type.query.all():
                for each_meas in device_measurements:
                    if (each_device.unique_id == each_meas.device_id and
                            conv.unique_id == each_meas.conversion_id):

                        detected_device = each_device_type.query.filter(
                            each_device_type.unique_id == each_meas.device_id).first()

                        if ((state == 'active' and detected_device.is_activated) or
                                (state == 'inactive' and not detected_device.is_activated)):
                            error.append(
                                "Conversion [{cid}] ({conv}): "
                                "Currently in use for measurement {meas}, "
                                "for device {dev}".format(
                                    cid=conv.id,
                                    conv=conv.unique_id,
                                    meas=each_meas.unique_id,
                                    dev=each_meas.device_id))
    except Exception as except_msg:
        error.append(except_msg)
    return error


def remove_conversion_from_controllers(conv_id):
    """
    Find measurements using the conversion and delete the reference to the conversion_id
    """
    device_measurements = DeviceMeasurements.query.all()

    for each_meas in device_measurements:
        if each_meas.conversion_id == conv_id:
            each_meas.conversion_id = ''

    db.session.commit()


def settings_pi_mod(form):
    """
    Change Pi Settings
    Commands found at
    https://github.com/raspberrypi-ui/rc_gui/blob/master/src/rc_gui.c
    """
    error = []
    status = None
    action_str = None

    if not raspi_config_available():
        flash(gettext("This system has no raspi-config (not a Raspberry Pi "
                      "installation, or running in Docker); nothing was changed."),
              "error")
        return

    if form.enable_i2c.data:
        _, _, status = cmd_output("raspi-config nonint do_i2c 0", user='root')
        action_str = "Enable I2C"
    elif form.disable_i2c.data:
        _, _, status = cmd_output("raspi-config nonint do_i2c 1", user='root')
        action_str = "Disable I2C"
    elif form.enable_one_wire.data:
        _, _, status = cmd_output("raspi-config nonint do_onewire 0", user='root')
        action_str = "Enable 1-Wire"
    elif form.disable_one_wire.data:
        _, _, status = cmd_output("raspi-config nonint do_onewire 1", user='root')
        action_str = "Disable 1-Wire"
    elif form.enable_serial.data:
        _, _, status = cmd_output("raspi-config nonint do_serial_hw 0", user='root')
        action_str = "Enable Serial Hardware"
    elif form.disable_serial.data:
        _, _, status = cmd_output("raspi-config nonint do_serial_hw 1", user='root')
        action_str = "Disable Serial Hardware"
    elif form.enable_serial_console.data:
        _, _, status = cmd_output("raspi-config nonint do_serial_cons 0", user='root')
        action_str = "Enable Serial Login Shell"
    elif form.disable_serial_console.data:
        _, _, status = cmd_output("raspi-config nonint do_serial_cons 1", user='root')
        action_str = "Disable Serial Login Shell"
    elif form.enable_spi.data:
        _, _, status = cmd_output("raspi-config nonint do_spi 0", user='root')
        action_str = "Enable SPI"
    elif form.disable_spi.data:
        _, _, status = cmd_output("raspi-config nonint do_spi 1", user='root')
        action_str = "Disable SPI"
    elif form.enable_ssh.data:
        _, _, status = cmd_output("raspi-config nonint do_ssh 0", user='root')
        action_str = "Enable SSH"
    elif form.disable_ssh.data:
        _, _, status = cmd_output("raspi-config nonint do_ssh 1", user='root')
        action_str = "Disable SSH"
    elif form.change_hostname.data:
        if is_valid_hostname(form.hostname.data):
            _, _, status = cmd_output(
                "raspi-config nonint do_hostname {host}".format(
                    host=form.hostname.data))
        else:
            error.append(
                "Invalid hostname. Hostnames are composed of series of "
                "labels concatenated with dots, as are all domain names. "
                "Hostnames must be 1 to 63 characters and may contain only "
                "the ASCII letters 'a' through 'z' (in a case-insensitive "
                "manner), the digits '0' through '9', and the hyphen ('-').")
        action_str = "Change Hostname to '{host}'".format(
            host=form.hostname.data)
    elif form.change_pigpiod_sample_rate.data:
        if form.pigpiod_sample_rate.data not in ['low', 'high', 'disabled', 'uninstalled']:
            error.append(
                "Valid pigpiod options: Uninstall, Disable, 1 ms, or 5 ms. "
                "Invalid option: {op}".format(
                    op=form.pigpiod_sample_rate.data))
        else:
            # Stop the AoT daemon
            cmd = f"{INSTALL_DIRECTORY}/aot/scripts/aot_wrapper daemon_stop" \
                  f" | ( while IFS= read -r line; do echo \"[$(date +'%Y-%m-%d %H:%M:%S')] $line\"; done ) 2>&1"
            stop_daemon = subprocess.Popen(cmd, shell=True)
            stop_daemon.wait()

            if (form.pigpiod_sample_rate.data != 'uninstalled' and
                    form.pigpiod_state.data == 'uninstalled'):
                # Install pigpiod (sample rate of 1 ms)
                cmd = f"{INSTALL_DIRECTORY}/aot/scripts/aot_wrapper install_pigpiod" \
                      f" | ( while IFS= read -r line; do echo \"[$(date +'%Y-%m-%d %H:%M:%S')] $line\"; done ) 2>&1"
                install_pigpiod = subprocess.Popen(cmd, shell=True)
                install_pigpiod.wait()

            # Disable pigpiod
            cmd = f"{INSTALL_DIRECTORY}/aot/scripts/aot_wrapper disable_pigpiod" \
                  f" | ( while IFS= read -r line; do echo \"[$(date +'%Y-%m-%d %H:%M:%S')] $line\"; done ) 2>&1"
            disable_pigpiod = subprocess.Popen(cmd, shell=True)
            disable_pigpiod.wait()

            if form.pigpiod_sample_rate.data == 'low':
                # Install pigpiod (sample rate of 1 ms)
                cmd = f"{INSTALL_DIRECTORY}/aot/scripts/aot_wrapper enable_pigpiod_low" \
                      f" | ( while IFS= read -r line; do echo \"[$(date +'%Y-%m-%d %H:%M:%S')] $line\"; done ) 2>&1"
                enable_pigpiod_1ms = subprocess.Popen(cmd, shell=True)
                enable_pigpiod_1ms.wait()
            elif form.pigpiod_sample_rate.data == 'high':
                # Install pigpiod (sample rate of 5 ms)
                cmd = f"{INSTALL_DIRECTORY}/aot/scripts/aot_wrapper enable_pigpiod_high" \
                      f" | ( while IFS= read -r line; do echo \"[$(date +'%Y-%m-%d %H:%M:%S')] $line\"; done ) 2>&1"
                enable_pigpiod_5ms = subprocess.Popen(cmd, shell=True)
                enable_pigpiod_5ms.wait()
            elif form.pigpiod_sample_rate.data == 'disabled':
                # Disable pigpiod (user selected disable)
                cmd = f"{INSTALL_DIRECTORY}/aot/scripts/aot_wrapper enable_pigpiod_disabled" \
                      f" | ( while IFS= read -r line; do echo \"[$(date +'%Y-%m-%d %H:%M:%S')] $line\"; done ) 2>&1"
                disable_pigpiod = subprocess.Popen(cmd, shell=True)
                disable_pigpiod.wait()
            elif form.pigpiod_sample_rate.data == 'uninstalled':
                # Uninstall pigpiod (user selected disable)
                cmd = f"{INSTALL_DIRECTORY}/aot/scripts/aot_wrapper uninstall_pigpiod" \
                      f" | ( while IFS= read -r line; do echo \"[$(date +'%Y-%m-%d %H:%M:%S')] $line\"; done ) 2>&1"
                uninstall_pigpiod = subprocess.Popen(cmd, shell=True)
                uninstall_pigpiod.wait()

            # Start the AoT daemon
            cmd = f"{INSTALL_DIRECTORY}/aot/scripts/aot_wrapper daemon_start" \
                  f" | ( while IFS= read -r line; do echo \"[$(date +'%Y-%m-%d %H:%M:%S')] $line\"; done ) 2>&1"
            start_daemon = subprocess.Popen(cmd, shell=True)
            start_daemon.wait()

    if action_str is None:
        return

    if status:
        error.append("Unknown error executing command to {action}".format(
            action=action_str))

    action = '{controller}: {action}'.format(
        controller=gettext("Pi Settings"),
        action=action_str)

    flash_success_errors(error, action, url_for('routes_settings.settings_pi'))


def settings_alert_mod(form_mod_alert):
    """Modify Alert settings."""
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['modify']['title'],
        controller=gettext("Alert Settings"))
    error = []

    try:
        if form_mod_alert.validate():
            mod_smtp = SMTP.query.one()
            if form_mod_alert.send_test.data:
                if mod_smtp.password_unreadable:
                    flash(gettext("The saved SMTP password cannot be read on this system (settings may have been restored from another installation). Enter the password again and save."), "error")
                    return redirect(url_for('routes_settings.settings_alerts'))
                try:
                    # 저장하지 않고도 시험할 수 있게 화면에 입력된 값을 쓰고,
                    # 비워 둔 항목(비밀번호 등)만 저장값으로 채운다.
                    rc = send_email(
                        form_mod_alert.smtp_host.data or mod_smtp.host,
                        form_mod_alert.smtp_protocol.data or mod_smtp.protocol,
                        form_mod_alert.smtp_port.data or None,
                        form_mod_alert.smtp_user.data or mod_smtp.user,
                        form_mod_alert.smtp_password.data or mod_smtp.passw,
                        form_mod_alert.smtp_from_email.data or mod_smtp.email_from,
                        form_mod_alert.send_test_to_email.data,
                        gettext("This is a test email from AoT"))
                    if rc == 0:
                        flash(gettext("Test email sent to %(recip)s. Check your "
                                      "inbox to see if it was successful.",
                                      recip=form_mod_alert.send_test_to_email.data),
                              "success")
                    else:
                        flash(gettext("Test email failed. Please check SMTP host/port, protocol, and credentials."), "error")
                    return redirect(url_for('routes_settings.settings_alerts'))
                except Exception as exc:
                    logger.exception("Test email failed")
                    flash(gettext("Test email failed: %(err)s", err=exc), "error")
                    return redirect(url_for('routes_settings.settings_alerts'))
            else:
                mod_smtp.host = form_mod_alert.smtp_host.data
                if form_mod_alert.smtp_port.data:
                    mod_smtp.port = form_mod_alert.smtp_port.data
                else:
                    mod_smtp.port = None
                mod_smtp.protocol = form_mod_alert.smtp_protocol.data
                mod_smtp.user = form_mod_alert.smtp_user.data or ''
                if form_mod_alert.smtp_password.data:
                    mod_smtp.passw = form_mod_alert.smtp_password.data
                mod_smtp.email_from = form_mod_alert.smtp_from_email.data
                mod_smtp.hourly_max = form_mod_alert.smtp_hourly_max.data
                # Gmail 호환을 위한 기본 포트/프로토콜 권장값 자동 설정 및 경고
                if mod_smtp.host and 'gmail.com' in mod_smtp.host:
                    if not mod_smtp.port:
                        mod_smtp.port = 587  # STARTTLS
                    if not mod_smtp.protocol:
                        mod_smtp.protocol = 'tls'
                    if mod_smtp.email_from and mod_smtp.user and mod_smtp.email_from != mod_smtp.user:
                        flash(gettext("For Gmail, the From email usually needs to match the login email. If needed, set From to %(user)s.", user=mod_smtp.user), "warning")
                if mod_smtp.protocol in ['unencrypted', 'unencrypted_no_login']:
                    flash(gettext("Insecure SMTP protocol configured. Use TLS/SSL if possible."), "warning")
                db.session.commit()
        else:
            form_error_messages(form_mod_alert, error)
    except Exception as except_msg:
        error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_alerts'))


def settings_diagnostic_delete_inputs():
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['delete']['title'],
        controller=TRANSLATIONS['input']['title'])
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    inputs = db_retrieve_table(Input)
    device_measurements = db_retrieve_table(DeviceMeasurements)
    display_order = db_retrieve_table(DisplayOrder, entry='first')

    if not messages["error"]:
        try:
            for each_input in inputs:
                # Deactivate any active controllers using the input
                if each_input.is_activated:
                    # messages = input_deactivate_associated_controllers(
                    #     messages, each_input.unique_id)
                    messages = controller_activate_deactivate(
                        messages, 'deactivate', 'Input', each_input.unique_id)

                # Delete all measurements associated with the input
                for each_measurement in device_measurements:
                    if each_measurement.device_id == each_input.unique_id:
                        db.session.delete(each_measurement)

                # [Phase C] 장치가 사라지면 바인딩을 끝낸다 — 도형은 미배정 슬롯으로
                # 남는다(위치 마커만 예외). 이 일괄 삭제는 raw db.session.delete 라
                # 예전에는 도형·바인딩을 하나도 정리하지 않았다.
                from aot.space.device_binding import end_all_for_device
                end_all_for_device(each_input.unique_id)
                from aot.utils.code_verification import delete_python_file
                delete_python_file('input', each_input.unique_id)
                # Delete the input
                db.session.delete(each_input)
            display_order.input = ''  # Clear the order
            db.session.commit()
        except Exception as except_msg:
            messages["error"].append(str(except_msg))

    flash_success_errors(
        messages["error"],
        action,
        url_for('routes_settings.settings_diagnostic'))


def settings_diagnostic_delete_dashboard_elements():
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['delete']['title'],
        controller=TRANSLATIONS['dashboard']['title'])
    error = []

    dashboard = db_retrieve_table(Dashboard)
    widget = db_retrieve_table(Widget)

    if not error:
        try:
            for each_dash in dashboard:
                db.session.delete(each_dash)
                db.session.commit()

            for each_widget in widget:
                db.session.delete(each_widget)
                db.session.commit()

            Dashboard(id=1, name='Default').save()
        except Exception as except_msg:
            error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_diagnostic'))


def settings_diagnostic_delete_notes_tags():
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['delete']['title'],
        controller='{}/{}'.format(TRANSLATIONS['tag']['title'],
                                  TRANSLATIONS['note']['title']))
    error = []

    if not error:
        try:
            for each_tag in db_retrieve_table(NoteTags):
                db.session.delete(each_tag)
                db.session.commit()
            for each_note in db_retrieve_table(Notes):
                db.session.delete(each_note)
                db.session.commit()
        except Exception as except_msg:
            error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_diagnostic'))


def settings_diagnostic_delete_outputs():
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['delete']['title'],
        controller=TRANSLATIONS['output']['title'])
    error = []

    output = db_retrieve_table(Output)
    output_channels = db_retrieve_table(OutputChannel)
    display_order = db_retrieve_table(DisplayOrder, entry='first')

    if not error:
        try:
            for each_output in output:
                channels = output_channels.filter(
                    OutputChannel.output_id == each_output.unique_id)
                for each_output_channel in channels:
                    db.session.delete(each_output_channel)

                # [Phase C] 장치가 사라지면 바인딩을 끝낸다 — 도형은 미배정 슬롯으로
                # 남는다(위치 마커만 예외). 이 일괄 삭제는 raw db.session.delete 라
                # 예전에는 도형·바인딩을 하나도 정리하지 않았다.
                from aot.space.device_binding import end_all_for_device
                end_all_for_device(each_output.unique_id)
                from aot.utils.code_verification import delete_python_file
                delete_python_file('output', each_output.unique_id)
                db.session.delete(each_output)
                db.session.commit()
            display_order.output = ''
            db.session.commit()
        except Exception as except_msg:
            error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_diagnostic'))


def settings_diagnostic_delete_functions():
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['delete']['title'],
        controller=TRANSLATIONS['controller']['title'])
    error = []

    display_order = db_retrieve_table(DisplayOrder, entry='first')

    if not error:
        try:
            for each_func in db_retrieve_table(CustomController):
                # [Phase C] 장치가 사라지면 바인딩을 끝낸다 — 도형은 미배정 슬롯으로
                # 남는다(위치 마커만 예외). 이 일괄 삭제는 raw db.session.delete 라
                # 예전에는 도형·바인딩을 하나도 정리하지 않았다.
                from aot.space.device_binding import end_all_for_device
                end_all_for_device(each_func.unique_id)
                db.session.delete(each_func)
                db.session.commit()
            display_order.function = ''
            db.session.commit()
        except Exception as except_msg:
            error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_diagnostic'))


def settings_diagnostic_delete_settings_database():
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['delete']['title'],
        controller='Settings Database')
    error = []

    if not error:
        try:
            # Use the config-resolved live DB path, not a hardcoded /opt/AoT path.
            # The old literal '/opt/AoT/databases/aot.db' existed on no deployment
            # (GIS uses aot/databases; Docker uses the aot_data volume via
            # AOT_LOCAL_DIR), so this delete silently failed everywhere.
            os.remove(SQL_DATABASE_AOT)
            reload_frontend(logger=logger)
        except Exception as except_msg:
            error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_diagnostic'))


def settings_diagnostic_delete_file(delete_type):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['delete']['title'],
        controller=gettext("File"))
    error = []

    if not error:
        try:
            file_remove = None
            if delete_type == 'dependency':
                file_remove = os.path.abspath(DEPENDENCY_INIT_FILE)
            elif delete_type == 'upgrade':
                file_remove = os.path.abspath(UPGRADE_INIT_FILE)
            if file_remove:
                if os.path.isfile(file_remove):
                    os.remove(file_remove)
                else:
                    error.append("File not found: {}".format(file_remove))
            else:
                error.append("Unknown file: {}".format(delete_type))
        except Exception as except_msg:
            error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_diagnostic'))


def settings_diagnostic_recreate_influxdb_db_1():
    action = gettext("Recreate InfluxDB 1.x Database")
    error = []

    if not error:
        try:
            command = f'/bin/bash {INSTALL_DIRECTORY}/aot/scripts/upgrade_commands.sh recreate-influxdb-1-db'
            p = subprocess.Popen(command, shell=True)
            p.communicate()
        except Exception:
            logger.exception()
    
    flash_success_errors(
        error, action, url_for('routes_settings.settings_diagnostic'))


def settings_diagnostic_recreate_influxdb_db_2():
    action = gettext("Recreate InfluxDB 2.x Database")
    error = []

    if not error:
        try:
            command = f'/bin/bash {INSTALL_DIRECTORY}/aot/scripts/upgrade_commands.sh recreate-influxdb-2-db'
            p = subprocess.Popen(command, shell=True)
            p.communicate()
        except Exception:
            logger.exception()
    
    flash_success_errors(
        error, action, url_for('routes_settings.settings_diagnostic'))


def settings_diagnostic_reset_email_counter():
    action = gettext("Reset Email Counter")
    error = []

    if not error:
        try:
            smtp_settings = SMTP.query.first()
            smtp_settings.email_count = 0
            smtp_settings.smtp_wait_timer = time.time() + 3600
            db.session.commit()
        except Exception as except_msg:
            error.append(except_msg)

    flash_success_errors(
        error, action, url_for('routes_settings.settings_diagnostic'))


def settings_diagnostic_install_dependencies():
    action = gettext("Install Dependencies")
    error = []

    if not error:
        try:
            def install_dependencies():
                cmd = "{pth}/aot/scripts/aot_wrapper update_dependencies" \
                      " | ( while IFS= read -r line; do echo \"[$(date +'%Y-%m-%d %H:%M:%S')] $line\"; done ) >> {log} 2>&1".format(
                    pth=INSTALL_DIRECTORY,
                    log=DEPENDENCY_LOG_FILE)
                _, _, _ = cmd_output(cmd, user="root")

                # Daemon first: in Docker the frontend restart terminates
                # this very thread, so it must be the last action.
                restart_daemon(logger=logger)
                restart_frontend(delay_sec=3, logger=logger)

            install_deps = threading.Thread(target=install_dependencies)
            install_deps.start()
        except Exception as except_msg:
            error.append(except_msg)

    flash(gettext(
        "Installation of dependencies has been initiated. "
        "This can take a while. You can view the progress in the Dependency Log. "
        "At completion, the frontend and backend will be restarted."), "success")
    flash_success_errors(
        error, action, url_for('routes_settings.settings_diagnostic'))


def settings_regenerate_widget_html():
    try:
        logger.info("Starting widget HTML regeneration...")
        errors = generate_widget_html()
        
        if errors:
            logger.error(f"Widget HTML regeneration completed with errors: {errors}")
            raise Exception("; ".join(errors))
        
        logger.info("Widget HTML regeneration completed successfully.")

        logger.info("Reloading frontend in 10 seconds")
        reload_frontend(delay_sec=10, logger=logger)
        
    except Exception:
        logger.exception("Regenerating widget HTML")
        raise


def settings_diagnostic_upgrade_master():
    action = gettext("Set to Upgrade to Master")
    error = []

    if not error:
        try:
            # config is a package now (aot/config/__init__.py); the old single
            # module path aot/config.py no longer exists, which made this
            # "Set to Upgrade to Master" toggle a silent no-op.
            path_config = os.path.join(INSTALL_DIRECTORY, "aot/config/__init__.py")

            if not os.path.exists(path_config):
                logger.error(f"Path doesn't exist: {path_config}")
                return

            with open(path_config) as fin, NamedTemporaryFile(dir='.', delete=False) as fout:
                for line in fin:
                    if line.startswith("FORCE_UPGRADE_MASTER = False"):
                        line = "FORCE_UPGRADE_MASTER = True\n"
                    fout.write(line.encode('utf8'))
                os.rename(fout.name, path_config)
            os.chmod(path_config, stat.S_IRGRP | stat.S_IWGRP | stat.S_IROTH)
            set_user_grp(path_config, 'aot', 'aot')
            flash_success_errors(
                error, action, url_for('routes_settings.settings_diagnostic'))
            return
        except Exception as except_msg:
            error.append(except_msg)
            flash_success_errors(
                error, action, url_for('routes_settings.settings_diagnostic'))
            return
        finally:
            command = '/bin/bash {path}/aot/scripts/upgrade_commands.sh web-server-restart'.format(
                path=INSTALL_DIRECTORY)
            subprocess.Popen(command, shell=True)


def is_valid_hostname(hostname):
    if len(hostname) > 255:
        return False
    if hostname[-1] == ".":
        hostname = hostname[:-1] # strip exactly one dot from the right, if present
    allowed = re.compile("(?!-)[A-Z\d-]{1,63}(?<!-)$", re.IGNORECASE)
    return all(allowed.match(x) for x in hostname.split("."))


def settings_map_mod(form):
    """Modify common map location settings."""
    messages = {
        "success": [],
        "info": [],
        "warning": [],
        "error": []
    }

    if not form.validate():
        for field, errors in form.errors.items():
            for error in errors:
                messages["error"].append(
                    gettext("Error in the %(field)s field - %(err)s",
                            field=getattr(form, field).label.text,
                            err=error))
        return messages

    lat = form.map_latitude.data
    lng = form.map_longitude.data
    label = form.map_location_label.data

    # Require both or neither
    if (lat is None) ^ (lng is None):
        messages["error"].append(gettext("Please enter both latitude and longitude, or leave both empty."))
        return messages

    try:
        mod_misc = Misc.query.first()
        if mod_misc is None:
            messages["error"].append(gettext("Misc settings row not found"))
            return messages

        mod_misc.map_latitude = lat
        mod_misc.map_longitude = lng
        mod_misc.map_location_label = label or ''

        db.session.commit()
        messages["success"].append(gettext("Map default location saved."))
    except Exception as except_msg:
        messages["error"].append(str(except_msg))

    return messages

import json

def settings_custom_ui_mod(form):
    from flask import request
    import re
    messages = {"success": [], "info": [], "warning": [], "error": []}
    try:
        mod_misc = Misc.query.first()
        try:
            theme_dict = json.loads(mod_misc.custom_theme_json or '{}')
        except Exception:
            theme_dict = {}

        from aot.aot_flask.forms.forms_settings import THEME_COLOR_FIELDS, migrate_theme_dict
        # 저장 전에 구 필드명(2026-07 통합 이전)을 정리 — 이후 for 루프가 신규
        # 필드셋만으로 채우므로, 여기서 마이그레이션해두면 이번 저장으로
        # theme_dict 에서 구 키가 영구히 사라진다(자연 치유).
        theme_dict = migrate_theme_dict(theme_dict)
        color_fields = THEME_COLOR_FIELDS
        color_re = re.compile(r'^#[0-9a-fA-F]{6}$')

        # Read color values directly from request.form — bypasses WTForms
        # field validation (e.g. IntegerField errors) that would block the save.
        # CSRF is already enforced at app level via CSRFProtect().
        for field in color_fields:
            val = request.form.get(field, '').strip()
            if val:
                if not color_re.match(val):
                    messages["error"].append(f"Invalid color format for {field}: {val}. Must be #RRGGBB")
                else:
                    theme_dict[field] = val
            else:
                # Field submitted blank (e.g. reset-to-default) — drop the stale
                # stored value instead of silently keeping the old custom color.
                theme_dict.pop(field, None)

        if not messages["error"]:
            mod_misc.custom_theme_json = json.dumps(theme_dict)
            mod_misc.custom_css = request.form.get('custom_css', '')

            new_layout = request.form.get('custom_layout', '') or ''
            # Guard: never write 'None' or garbage to layout file
            current_layout = mod_misc.custom_layout or ''
            if current_layout != new_layout:
                mod_misc.custom_layout = new_layout
                assure_path_exists(PATH_TEMPLATE_USER)
                update_layout(new_layout)

            mod_misc.brand_display = request.form.get('brand_display', '') or ''
            mod_misc.title_display = request.form.get('title_display', '') or ''
            val_override = request.form.get('hostname_override', '').strip()
            mod_misc.hostname_override = '' if val_override.lower() in ('none', '') else val_override
            if getattr(form, 'brand_image', None) and form.brand_image.data:
                mod_misc.brand_image = form.brand_image.data.read()
            height_str = request.form.get('brand_image_height', '').strip()
            if height_str.isdigit():
                mod_misc.brand_image_height = int(height_str)
            mod_misc.favicon_display = request.form.get('favicon_display', '')
            if getattr(form, 'brand_favicon', None) and form.brand_favicon.data:
                mod_misc.brand_favicon = form.brand_favicon.data.read()

            db.session.commit()
            # inject_variables()의 Misc 캐시(TTL 10초)를 즉시 만료시킨다. 이걸
            # 빼면 저장 직후 렌더되는 페이지가 최대 10초 동안 옛 테마를 들고
            # 있고, /custom.css 의 캐시 버전 토큰도 옛 값으로 나가 링크가
            # 그대로라 브라우저가 새 CSS 를 받지 않는다.
            invalidate_misc_cache()
            messages["success"].append("Custom UI and theme colors saved successfully.")
    except Exception as except_msg:
        messages["error"].append(str(except_msg))

    return messages


def settings_chirpstack_mod(form):
    """Save the global ChirpStack LNS connection (gRPC server + API token + MQTT broker)."""
    messages = {"success": [], "info": [], "warning": [], "error": []}
    try:
        mod_misc = Misc.query.first()
        mod_misc.chirpstack_grpc_server = (form.chirpstack_grpc_server.data or '').strip()

        # form.chirpstack_api_token.data is the APIKey's unique_id (the SelectField
        # choices are built from APIKey.unique_id/name, not the raw key -- see
        # settings_chirpstack()). Resolve it to the actual key string here; storing
        # the unique_id directly (the prior bug) made every saved ChirpStack
        # connection authenticate with a UUID instead of the real token.
        selected_id = (form.chirpstack_api_token.data or '').strip()
        if selected_id:
            api_key = APIKey.query.filter_by(unique_id=selected_id).first()
            mod_misc.chirpstack_api_token = (api_key.key or '').strip() if api_key else ''
        else:
            mod_misc.chirpstack_api_token = ''

        mod_misc.chirpstack_mqtt_host = (form.chirpstack_mqtt_host.data or '').strip()
        try:
            mod_misc.chirpstack_mqtt_port = int(form.chirpstack_mqtt_port.data or 1883)
        except (TypeError, ValueError):
            mod_misc.chirpstack_mqtt_port = 1883
        db.session.commit()
        messages["success"].append(gettext("ChirpStack connection saved."))
    except Exception as except_msg:
        messages["error"].append(str(except_msg))
    return messages
