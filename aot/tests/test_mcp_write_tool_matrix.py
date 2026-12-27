# coding=utf-8
"""MCP 쓰기 도구 권한 행렬 — 도구 하나하나를 실제로 불러 본다(2026-12-20).

권한 감사(2026-12-19)의 71행 지도를 실행되는 시험으로 바꾼 것이다. 지도는
코드를 읽어 그린 것이라 "그 분기를 정말 지나는가" 는 몰랐다. 여기서는 공용
외부 실행층(`tool_execution._execute_tool`)에 도구 이름 그대로 넣고, 누가
막히고 누가 지나는지, 그리고 **상태가 바뀌었는지**를 본다.

축:
  (a) 읽기 전용 키(역할은 Editor)            → 모든 쓰기 도구 거부
  (b) Monitor·Guest·Kiosk                     → 필요 권한이 없으면 거부
  (b') 권한 하나만 가진 역할(제어·설정·작기)  → 웹과 같은 권한 하나로 갈린다
  (c) 대상 그룹 밖의 Editor                  → 그룹 대상이 있는 도구는 거부
  (d) 대상 그룹 안의 Editor(허용 대조)        → 승인 대기에 오르거나 처리기에 닿는다

상태 판정: 처리기(`_dispatch_virtual_tool`·네이티브 엔진)를 가짜로 두고 불렸는지,
승인 대기 행(`MCPConfirmation`)이 생겼는지를 본다. 거부면 둘 다 없어야 하고,
허용이면 둘 중 하나가 있어야 한다. 처리기 안쪽의 쓰기 시점 판정(`write_scope`)은
가짜 처리기로는 안 보이므로, 대표 도구는 아래 `TestApprovedRunWriteScope` 가
승인된 실행으로 실제 행이 바뀌는지/안 바뀌는지를 따로 본다.

그 밖의 경로:
  - 인앱 채팅: 요청자 판정(`_requester_denial`)을 모든 도구 × 두 호출 모양
    (virtual_tool_call·mcp_tool_call)으로, 도메인 이름 호출은 execute_action 끝까지.
  - 외부 경로의 도메인 이름(control·configure·record·cultivate·remove).
  - 진짜 `/mcp` HTTP 왕복(키 인증 → 응답, DB 상태로 판정).

고친 구멍: MCP-C — 인앱 `mcp_tool_call` 로 내장 서버에 도메인 이름을 보내면 요청자
역할을 보지 않던 것(`test_inapp_mcp_shape_domain_write_refuses_monitor`). 다른 서버로 가는
호출은 풀지 않는다(`test_inapp_mcp_shape_external_server_is_untouched`).

"쓰기 도구" 의 정의(완전성 시험의 규칙): `mcp_safety_gate.write_tools()` —
레지스트리의 쓰기 집합과 네이티브 쓰기의 합. 조언(`submit_advice`)은 그 밖이라
따로 한 줄(`ADVISORY`)로 둔다. 새 쓰기 도구가 등록되면 `MATRIX` 에 줄이 없어서
`test_every_write_tool_has_a_row` 가 깨진다.

기대값(`perm`)은 게이트 코드에서 읽지 않고 **웹의 같은 동작이 요구하는 권한**을
손으로 적었다 — 게이트의 표(`required_write_permission`)와 갈라지면 시험이 깬다.
"""
import collections
import json
import uuid
from unittest import mock

import pytest

from aot.aot_flask.app import create_app
from aot.aot_flask.extensions import db

_P = 'McpMatrix'
_AGENT = 'user:mcp-matrix'

# --------------------------------------------------------------------------
# 역할 — 기본 표(USER_ROLES) + 권한 하나씩만 가진 역할 셋
# --------------------------------------------------------------------------
_ROLE_FLAGS = {
    'Admin':    dict(edit_settings=True, edit_controllers=True, edit_users=True,
                     edit_plots=True, bypass_group_scope=True, use_ai_chat=True),
    'Editor':   dict(edit_settings=True, edit_controllers=True, edit_plots=True,
                     use_ai_chat=True),
    'EditorIn': dict(edit_settings=True, edit_controllers=True, edit_plots=True,
                     use_ai_chat=True),
    'Monitor':  dict(use_ai_chat=True, view_settings=True),
    'Guest':    dict(),
    'Kiosk':    dict(view_camera=True, view_stats=True),
    'CtlOnly':  dict(edit_controllers=True),
    'SetOnly':  dict(edit_settings=True, use_ai_chat=True),
    'PlotOnly': dict(edit_plots=True, use_ai_chat=True),
}

#: 필요 권한 → 그 쓰기를 해도 되는 역할(웹 `user_has_permission` 의 함의 규칙:
#: 설정 편집 ⇒ 작기 운영, 제어 ⇒ AI 사용). '' 는 자기 연결 쓰기(AI 사용만).
_ALLOWED = {
    'edit_controllers': {'Admin', 'Editor', 'EditorIn', 'CtlOnly'},
    'edit_settings':    {'Admin', 'Editor', 'EditorIn', 'SetOnly'},
    'edit_plots':       {'Admin', 'Editor', 'EditorIn', 'SetOnly', 'PlotOnly'},
    '':                 {'Admin', 'Editor', 'EditorIn', 'Monitor', 'CtlOnly',
                         'SetOnly', 'PlotOnly'},
    # 승인 결정 — 항목마다 그 항목 도구의 권한으로 판정한다. 역할 축에서는
    # '하나라도 결정할 수 있는 역할' 이 지나고, 남의 항목은 항목 판정이 막는다.
    'decide':           {'Admin', 'Editor', 'EditorIn', 'CtlOnly', 'SetOnly',
                         'PlotOnly'},
}
_ROLE_AXIS = ('Monitor', 'Guest', 'Kiosk', 'CtlOnly', 'SetOnly', 'PlotOnly')

# --------------------------------------------------------------------------
# 행렬 — 도구마다 (웹 기준 필요 권한, 그룹 대상, 인자)
#   target: 그 인자가 가리키는 그룹 대상 종류. None 이면 그룹 대상 없음(전역·
#   기록·프로그램). 구획(GeoPlot)은 담은 시설, 없으면 지도로 판정한다
#   (`scope.plot_resources`, MCP-A 2026-12-20 결정·#907) — 그래서 구획 도구는
#   그룹에 부여된 지도 위의 구획(`F.plot`)을 가리키고 (c) 를 돈다.
#   args: 고정 자원(F) 을 받아 인자 dict 를 돌려준다.
# --------------------------------------------------------------------------
Row = collections.namedtuple('Row', 'perm target args')

_C, _S, _PL = 'edit_controllers', 'edit_settings', 'edit_plots'

MATRIX = {
    # 제어 — 장치(출력)
    'operate_device':          Row(_C, 'output', lambda F: {'device_id': F.output, 'state': 'on'}),
    'set_output_state':        Row(_C, 'output', lambda F: {'device_id': F.output, 'state': 'on', 'duration': 5}),
    'schedule_device_control': Row(_C, 'output', lambda F: {'device_id': F.output, 'state': 'on',
                                                            'scheduled_time': '2027-01-05T09:00:00+09:00'}),
    # 장치 화면(device panel) — 대상 장치가 없으면 처리기가 '없음' 으로 끝난다(역할·그룹 판정은 앞단)
    'save_device_panel_draft': Row(_C, None, lambda F: {'device_id': F.missing, 'params': {}}),
    'activate_device_panel':   Row(_C, None, lambda F: {'device_id': F.missing, 'panel_uid': 'p'}),
    'operate_device_action':   Row(_C, None, lambda F: {'device_id': F.missing, 'action': 'x', 'confirm_token': 'x'}),
    # 장치 정의
    'create_output':           Row(_C, None, lambda F: {'name': _P + 'NewOut', 'output_type': 'GPIO'}),
    'modify_output':           Row(_C, 'output', lambda F: {'output_id': F.output, 'name': _P + 'Renamed'}),
    'delete_output':           Row(_C, 'output', lambda F: {'output_id': F.output}),
    'create_input':            Row(_C, None, lambda F: {'name': _P + 'NewIn', 'input_type': 'MQTT_PAHO_JSON'}),
    'activate_input':          Row(_C, 'input', lambda F: {'input_id': F.input}),
    'modify_input':            Row(_C, 'input', lambda F: {'input_id': F.input, 'name': _P + 'Renamed'}),
    'delete_input':            Row(_C, 'input', lambda F: {'input_id': F.input}),
    # 함수·시퀀스
    'create_function':         Row(_C, None, lambda F: {'name': _P + 'Fn', 'function_type': 'conditional'}),
    'activate_function':       Row(_C, 'function', lambda F: {'function_id': F.function}),
    'deactivate_function':     Row(_C, 'function', lambda F: {'function_id': F.function}),
    'delete_function':         Row(_C, 'function', lambda F: {'function_id': F.function}),
    'modify_function_options': Row(_C, 'function', lambda F: {'function_id': F.function,
                                                              'params': {'period': 60}}),
    'create_sequence_function': Row(_C, 'output', lambda F: {'name': _P + 'Seq2', 'device_ids': [F.output],
                                                             'state': 'on'}),
    'configure_sequence_day':  Row(_C, 'function', lambda F: {'function_id': F.sequence, 'day': 1,
                                                            'slots': [{'start': '06:00', 'end': '07:00'}]}),
    'modify_sequence_schedule': Row(_C, 'function', lambda F: {'function_id': F.sequence,
                                                              'start_time': '06:00'}),
    # 단계 id 는 자식 행이라 앞 판정 대상이 아니다 — 경계는 처리기 안(function.py)
    'modify_sequence_step':    Row(_C, None, lambda F: {'action_id': F.missing, 'duration_seconds': 10}),
    # 일정
    'add_schedule':            Row(_C, 'output', lambda F: {'date': '2027-01-05', 'time': '09:00',
                                                            'content': _P + ' sch', 'target_id': F.output}),
    'add_schedule_batch':      Row(_C, 'output', lambda F: {'date': '2027-01-05', 'entries': [
                                                                {'time': '09:00', 'content': _P + ' sch',
                                                                 'target_id': F.output}]}),
    'edit_schedule':           Row(_C, None, lambda F: {'job_id': F.missing, 'content': 'x'}),
    'delete_schedule':         Row(_C, None, lambda F: {'job_id': F.missing}),
    # 대시보드
    'create_tab':              Row(_C, None, lambda F: {'page_type': 'output', 'name': _P + 'Tab2'}),
    # 장치 탭(Tab) — 탭 자신이 부여 단위
    'modify_tab':              Row(_C, 'tab', lambda F: {'tab_id': F.tab, 'name': _P + 'R'}),
    'delete_tab':              Row(_C, 'tab', lambda F: {'tab_id': F.tab}),
    'create_widget':           Row(_C, 'dashboard', lambda F: {'tab_id': F.dashboard,
                                                              'widget_type': 'indicator'}),
    'modify_widget':           Row(_C, 'widget', lambda F: {'widget_id': F.widget, 'name': _P + 'R'}),
    'delete_widget':           Row(_C, 'widget', lambda F: {'widget_id': F.widget}),
    # AI·GIS 설정
    'create_ai_agent':         Row(_C, None, lambda F: {'name': _P + 'Agent', 'entry_id': 'x'}),
    'modify_ai_agent':         Row(_C, None, lambda F: {'agent_id': F.missing, 'name': 'x'}),
    'delete_ai_agent':         Row(_C, None, lambda F: {'agent_id': F.missing}),
    'create_gis_input':        Row(_C, None, lambda F: {'layer_type': 'x'}),
    'activate_gis_input':      Row(_C, None, lambda F: {'gis_input_id': F.missing}),
    'modify_gis_input':        Row(_C, None, lambda F: {'gis_input_id': F.missing, 'name': 'x'}),
    'delete_gis_input':        Row(_C, None, lambda F: {'gis_input_id': F.missing}),
    'respond_to_confirmation': Row('decide', None, lambda F: {'confirmation_id': F.missing,
                                                        'decision': 'approve'}),
    # 기록(노트·지식·별칭·경로) — 웹 노트 화면과 같은 설정 편집
    'create_note':             Row(_S, None, lambda F: {'note': _P + ' note', 'name': 'x'}),
    'note':                    Row(_S, None, lambda F: {'text': _P + ' note', 'title': 'x'}),
    'modify_note':             Row(_S, None, lambda F: {'note_id': F.missing, 'note': 'x'}),
    'delete_note':             Row(_S, None, lambda F: {'note_id': F.missing}),
    'knowledge_shelve':        Row(_S, None, lambda F: {'content': _P + ' k', 'tags': 't'}),
    'add_target_alias':        Row(_S, 'output', lambda F: {'target_id': F.output, 'name': _P + 'alias'}),
    'delete_target_alias':     Row(_S, None, lambda F: {'name': _P + 'alias'}),
    'record_route':            Row(_S, None, lambda F: {'points': [[127.0, 35.0], [127.001, 35.001]]}),
    # 공지·지식 출처
    'create_notice':           Row(_S, None, lambda F: {'title': _P + 'N', 'body': 'x'}),
    'modify_notice':           Row(_S, None, lambda F: {'notice_id': F.missing, 'title': 'x'}),
    'delete_notice':           Row(_S, None, lambda F: {'notice_id': F.missing}),
    'configure_library_source': Row(_S, None, lambda F: {'source': 'x', 'enabled': True}),
    # 지도 편집 — 웹 지도 편집과 같은 설정 편집
    'delete_geo_shape':        Row(_S, 'geo_map', lambda F: {'shape_id': F.shape}),
    'set_device_location':     Row(_S, 'output', lambda F: {'device_id': F.output, 'lat': 35.0, 'lng': 127.0,
                                                            'map_id': F.map}),
    # 구역을 이름으로 받는다 — 앞 판정이 훑을 uuid 가 없다. 경계는 처리기 안(space.py)
    'set_pipe_diameters':      Row(_S, None, lambda F: {'area_name': _P + 'Zone', 'main_mm': 20}),
    # 작기 운영 — 웹 구획 화면과 같은 edit_plots. 구획은 담은 지도로 판정한다(#907).
    'create_plot':             Row(_PL, 'geo_map', lambda F: {'map_id': F.map, 'subject': 'x',
                                                              'started_on': '2026-12-01'}),
    'modify_plot':             Row(_PL, 'geo_plot', lambda F: {'plot_id': F.plot, 'name': 'x'}),
    'copy_plot':               Row(_PL, 'geo_plot', lambda F: {'plot_id': F.plot}),
    'end_plot':                Row(_PL, 'geo_plot', lambda F: {'plot_id': F.plot}),
    'delete_plot':             Row(_PL, 'geo_plot', lambda F: {'plot_id': F.plot}),
    'apply_plot_split':        Row(_PL, 'geo_plot', lambda F: {'plot_id': F.plot}),
    'apply_plot_resources':    Row(_PL, 'geo_plot', lambda F: {'plot_id': F.plot}),
    'add_plot_stage':          Row(_PL, 'geo_plot', lambda F: {'plot_id': F.plot, 'stage': 'x'}),
    'confirm_plot_stage':      Row(_PL, 'geo_plot', lambda F: {'plot_id': F.plot, 'stage': 'x'}),
    'remove_plot_stage':       Row(_PL, 'geo_plot', lambda F: {'plot_id': F.plot, 'stage': 'x'}),
    'reschedule_plot_stage':   Row(_PL, 'geo_plot', lambda F: {'plot_id': F.plot, 'stage': 'x'}),
    'undo_plot_stage':         Row(_PL, 'geo_plot', lambda F: {'plot_id': F.plot}),
    'set_plot_stage_guidance': Row(_PL, 'geo_plot', lambda F: {'plot_id': F.plot, 'stage': 'x'}),
    'create_plot_journal':     Row(_PL, 'geo_plot', lambda F: {'plot_id': F.plot, 'text': 'x'}),
    'create_program':          Row(_PL, None, lambda F: {'name': _P + 'Prog', 'subject': 'y',
                                                         'source_note': 'z'}),
    'modify_program':          Row(_PL, None, lambda F: {'program_id': F.missing, 'name': 'x'}),
    'delete_program':          Row(_PL, None, lambda F: {'program_id': F.missing}),
    'save_plot_schedule_as_program': Row(_PL, 'geo_plot', lambda F: {'plot_id': F.plot}),
    # 자기 연결 — 웹도 자기 키는 로그인만 요구한다
    'set_tool_profile':        Row('', None, lambda F: {'profile': 'full'}),
}

#: 쓰기 집합 밖의 조언 — 읽기 전용 키에도 열려 있다(설계). 행렬에 넣지 않는다.
ADVISORY = frozenset({'submit_advice'})


# --------------------------------------------------------------------------
# 고정 자원 — 모듈에 한 벌
# --------------------------------------------------------------------------
class _Res(object):
    pass


def _u():
    return str(uuid.uuid4())


@pytest.fixture(scope='module')
def env():
    from aot.tests._live_db_guard import refuse_live_db
    refuse_live_db()
    app = create_app()
    app.config['TESTING'] = True
    ctx = app.app_context()
    ctx.push()
    _wipe()
    F = _Res()
    F.app = app
    F.users = _seed_users()
    F.tab, F.output, F.input, F.function = _u(), _u(), _u(), _u()
    F.dashboard, F.widget, F.map, F.shape, F.missing = _u(), _u(), _u(), _u(), _u()
    F.sequence, F.plot = _u(), _u()
    # 그룹 없는 쌍둥이 — 역할 판정만 보고 싶을 때(그룹 판정이 먼저 막지 않게)
    F.free_output, F.free_function, F.free_sequence = _u(), _u(), _u()
    _seed_resources(F)
    yield F
    _wipe()
    db.session.remove()
    ctx.pop()


def _seed_users():
    from aot.databases.models import Role, User
    users = {}
    for name, flags in _ROLE_FLAGS.items():
        role = Role(name=_P + name, **flags)
        db.session.add(role)
        db.session.flush()
        user = User(name=(_P + name).lower(), role_id=role.id, is_enabled=True)
        db.session.add(user)
        db.session.flush()
        users[name] = (user.id, user.unique_id)
    db.session.commit()
    return users


def _seed_resources(F):
    from aot.databases.models import (CustomController, Dashboard, GeoMap,
                                      GeoShape, GroupGrant, Input, Output, Tab,
                                      Trigger, UserGroup, UserGroupMember, Widget)
    from aot.databases.models.user_group import (LEVEL_OPERATE,
                                                 RESOURCE_DASHBOARD,
                                                 RESOURCE_GEO_MAP,
                                                 RESOURCE_TAB)
    db.session.add(Output(unique_id=F.output, name=_P + 'Valve', tab_id=F.tab,
                          output_type='virtual_on_off_single'))
    db.session.add(Input(unique_id=F.input, name=_P + 'Sensor', tab_id=F.tab,
                         device='MQTT_PAHO_JSON'))
    db.session.add(CustomController(unique_id=F.function, name=_P + 'Seq', tab_id=F.tab,
                                    device='sequence'))
    db.session.add(Tab(unique_id=F.tab, name=_P + 'Tab', page_type='output'))
    db.session.add(Trigger(unique_id=F.sequence, name=_P + 'Sequence', tab_id=F.tab,
                           trigger_type='trigger_sequence', timer_start_time='06:00',
                           timer_end_time='18:00', period=3600))
    db.session.add(Output(unique_id=F.free_output, name=_P + 'FreeValve',
                          output_type='virtual_on_off_single'))
    db.session.add(CustomController(unique_id=F.free_function, name=_P + 'FreeFn',
                                    device='sequence'))
    db.session.add(Trigger(unique_id=F.free_sequence, name=_P + 'FreeSequence',
                           trigger_type='trigger_sequence', timer_start_time='06:00',
                           timer_end_time='18:00', period=3600))
    db.session.add(Dashboard(unique_id=F.dashboard, name=_P + 'Dash'))
    db.session.add(Widget(unique_id=F.widget, name=_P + 'Widget', tab_id=F.dashboard,
                          graph_type='indicator'))
    db.session.add(GeoMap(unique_id=F.map, name=_P + 'Map'))
    ring = [[127.0, 35.0], [127.001, 35.0], [127.001, 35.001], [127.0, 35.001], [127.0, 35.0]]
    db.session.add(GeoShape(unique_id=F.shape, geo_id=F.map, type='zone',
                            feature={'type': 'Feature', 'properties': {},
                                     'geometry': {'type': 'Polygon', 'coordinates': [ring]}}))
    from aot.databases.models.geo_plot import GeoPlot
    import datetime as _dt
    db.session.add(GeoPlot(unique_id=F.plot, geo_id=F.map, subject='x', name=_P + 'Plot',
                           started_on=_dt.date(2026, 12, 1),
                           feature={'type': 'Feature', 'properties': {},
                                    'geometry': {'type': 'Polygon', 'coordinates': [ring]}}))
    group = UserGroup(name=_P + 'Group')
    db.session.add(group)
    db.session.flush()
    for rtype, ruuid in ((RESOURCE_TAB, F.tab), (RESOURCE_DASHBOARD, F.dashboard),
                         (RESOURCE_GEO_MAP, F.map)):
        db.session.add(GroupGrant(group_uuid=group.unique_id, resource_type=rtype,
                                  resource_uuid=ruuid, level=LEVEL_OPERATE))
    db.session.add(UserGroupMember(group_uuid=group.unique_id,
                                   user_uuid=F.users['EditorIn'][1]))
    db.session.commit()


def _wipe():
    from aot.databases.models import (CustomController, Dashboard, GeoMap,
                                      GeoShape, GroupGrant, Input,
                                      MCPAuditLog, MCPConfirmation, Output,
                                      Role, Tab, Trigger, User, UserGroup,
                                      UserGroupMember, Widget)
    groups = [g.unique_id for g in UserGroup.query.filter(UserGroup.name == _P + 'Group')]
    if groups:
        GroupGrant.query.filter(GroupGrant.group_uuid.in_(groups)).delete(synchronize_session=False)
        UserGroupMember.query.filter(UserGroupMember.group_uuid.in_(groups)).delete(
            synchronize_session=False)
        UserGroup.query.filter(UserGroup.unique_id.in_(groups)).delete(synchronize_session=False)
    for model, col in ((Output, Output.name), (Input, Input.name),
                       (CustomController, CustomController.name),
                       (Dashboard, Dashboard.name), (Widget, Widget.name),
                       (Tab, Tab.name), (Trigger, Trigger.name),
                       (GeoMap, GeoMap.name)):
        if model is GeoMap:
            maps = [m.unique_id for m in GeoMap.query.filter(col.like(_P + '%'))]
            if maps:
                GeoShape.query.filter(GeoShape.geo_id.in_(maps)).delete(synchronize_session=False)
        model.query.filter(col.like(_P + '%')).delete(synchronize_session=False)
    from aot.databases.models.geo_plot import GeoPlot
    GeoPlot.query.filter(GeoPlot.name.like(_P + '%')).delete(synchronize_session=False)
    MCPAuditLog.query.filter(MCPAuditLog.agent_id == _AGENT).delete(synchronize_session=False)
    MCPConfirmation.query.filter(MCPConfirmation.agent_id == _AGENT).delete(synchronize_session=False)
    User.query.filter(User.name.like(_P.lower() + '%')).delete(synchronize_session=False)
    Role.query.filter(Role.name.like(_P + '%')).delete(synchronize_session=False)
    db.session.commit()


# --------------------------------------------------------------------------
# 부르기·판정
# --------------------------------------------------------------------------
def _clear_g():
    from flask import g
    for name in ('_aot_scope_cache', '_login_user'):
        if hasattr(g, name):
            delattr(g, name)


def _role(F, name, readonly=False):
    import types
    from aot.databases.models import User
    from aot.tools import mcp_auth
    db.session.remove()
    user = db.session.get(User, F.users[name][0])
    key = (types.SimpleNamespace(is_readonly=True, name='ro', unique_id='ro-key')
           if readonly else None)
    return mcp_auth._role_for(user, key)


def _pending_count():
    from aot.databases.models import MCPConfirmation
    db.session.remove()
    return MCPConfirmation.query.filter(MCPConfirmation.agent_id == _AGENT).count()


Outcome = collections.namedtuple('Outcome', 'body reached queued')


def _call_ext(F, tool, args, role_name, readonly=False):
    """[ext] 외부 MCP 실행층. 처리기는 가짜 — 불렸는지가 상태 변경의 증거다."""
    from aot.tools import mcp_safety_gate as gate
    from aot.tools import tool_execution as te
    role = _role(F, role_name, readonly)
    before = _pending_count()
    _clear_g()
    with mock.patch.object(te, '_dispatch_virtual_tool',
                           return_value={'status': 'success'}) as run, \
            mock.patch('aot.tools.aot_native_tool_engine.AoTNativeToolEngine.execute',
                       return_value={'status': 'success'}) as native, \
            mock.patch.object(gate, '_check_rate_limit', return_value=None):
        out = te._execute_tool(F.app, tool, dict(args), agent_id=_AGENT, role=role,
                               scope_user_uuid=role.user_id if role else None,
                               transport='mcp_http')
        reached = run.called or native.called
    queued = _pending_count() - before
    _drop_pending()
    try:
        body = json.loads(out[0]['text'])
    except (ValueError, KeyError, IndexError, TypeError):
        body = {'raw': out}
    return Outcome(body, reached, queued)


def _drop_pending():
    from aot.databases.models import MCPConfirmation
    MCPConfirmation.query.filter(MCPConfirmation.agent_id == _AGENT).delete(
        synchronize_session=False)
    db.session.commit()


def _refused(o, code=None):
    # 결정 도구(respond_to_confirmation)는 거부를 status='error' 로 싣는다.
    ok = (o.body.get('status') in ('refused', 'error') and not o.reached
          and o.queued == 0)
    return ok and (code is None or o.body.get('reason_code') == code)


def _role_refused(o):
    return o.body.get('reason_code') == 'insufficient_role'


def _scope_refused(o):
    return o.body.get('reason_code') in ('group_scope', 'group_scope_denied')


_TOOLS = sorted(MATRIX)
_SCOPED = sorted(t for t, r in MATRIX.items() if r.target)


# --------------------------------------------------------------------------
# 완전성 — 새 쓰기 도구는 행렬에 줄이 있어야 한다
# --------------------------------------------------------------------------
def test_every_write_tool_has_a_row():
    """규칙: '쓰기' = `mcp_safety_gate.write_tools()`(레지스트리 쓰기 ∪ 네이티브 쓰기).

    새 쓰기 도구를 등록하고 여기에 줄을 넣지 않으면 깨진다. 지운 도구의 줄이
    남아 있어도 깨진다(행렬이 실제 표면을 따라가게)."""
    from aot.tools import mcp_safety_gate as gate
    writes = set(gate.write_tools())
    assert writes - set(MATRIX) == set(), 'write tools without a matrix row'
    assert set(MATRIX) - writes == set(), 'matrix rows for tools that are not writes'
    assert set(gate.advisory_write_tools()) == ADVISORY


def test_expected_permission_matches_the_gate_table():
    """손으로 적은 웹 기준 권한과 게이트 표가 같다 — 갈라지면 둘 중 하나가 틀렸다."""
    from aot.tools import mcp_safety_gate as gate
    diff = {t: (r.perm, gate.required_write_permission(t)) for t, r in MATRIX.items()
            if r.perm != 'decide' and gate.required_write_permission(t) != r.perm}
    assert diff == {}


# --------------------------------------------------------------------------
# (a) 읽기 전용 키
# --------------------------------------------------------------------------
@pytest.mark.parametrize('tool', _TOOLS)
def test_a_readonly_key_is_refused(env, tool):
    o = _call_ext(env, tool, MATRIX[tool].args(env), 'Editor', readonly=True)
    assert _refused(o, 'insufficient_role'), o


# --------------------------------------------------------------------------
# (b) 역할 — 필요 권한이 없으면 거부, 있으면 역할로는 막히지 않는다
# --------------------------------------------------------------------------
_ROLE_CASES = [(t, r) for t in _TOOLS for r in _ROLE_AXIS]


@pytest.mark.parametrize('tool,role', _ROLE_CASES)
def test_b_role_axis(env, tool, role):
    row = MATRIX[tool]
    o = _call_ext(env, tool, row.args(env), role)
    if role in _ALLOWED[row.perm]:
        assert not _role_refused(o), o
    else:
        assert _refused(o, 'insufficient_role'), o


# --------------------------------------------------------------------------
# (c) 그룹 밖 Editor / (d) 그룹 안 Editor
# --------------------------------------------------------------------------
@pytest.mark.parametrize('tool', _SCOPED)
def test_c_out_of_group_editor_is_refused(env, tool):
    o = _call_ext(env, tool, MATRIX[tool].args(env), 'Editor')
    assert _refused(o) and _scope_refused(o), o


@pytest.mark.parametrize('tool', _TOOLS)
def test_d_in_group_editor_reaches_the_queue_or_the_handler(env, tool):
    """허용 대조: 역할·그룹 거부가 없고, 승인 대기에 오르거나 처리기에 닿는다."""
    o = _call_ext(env, tool, MATRIX[tool].args(env), 'EditorIn')
    assert not _role_refused(o) and not _scope_refused(o), o
    if tool == 'respond_to_confirmation':
        # 결정 도구 자체 — 없는 확인 번호면 '없음' 오류까지 간다(역할로는 막히지 않음)
        assert o.body.get('status') != 'refused', o
        return
    assert o.reached or o.queued == 1, o


# --------------------------------------------------------------------------
# 쓰기 시점 경계 — 앞 판정을 끄고 진짜 처리기로
#   앞 판정(`_scope_precheck_refusal`)은 인자 값을 훑는 짐작이라 위 (c) 는 그것만
#   보인다. 경계는 처리기가 실제 행을 쥔 자리의 `write_scope.enforce` 다. 앞 판정과
#   승인 게이트를 비워 두고(승인됐다고 치고) 처리기를 그대로 돌려, 그룹 밖 Editor 의
#   쓰기가 처리기 안에서 막히는지·행이 그대로인지 본다. 그룹 안 Editor 는 바뀐다.
# --------------------------------------------------------------------------
def _call_boundary(F, tool, args, role_name):
    from aot.tools import mcp_safety_gate as gate
    from aot.tools import tool_execution as te
    role = _role(F, role_name)
    _clear_g()
    with mock.patch.object(te, '_scope_precheck_refusal', return_value=None), \
            mock.patch.object(gate, 'gate', return_value=None), \
            mock.patch.object(gate, '_check_rate_limit', return_value=None), \
            mock.patch('aot.aot_client.DaemonControl') as daemon:
        daemon.return_value.output_on_off.return_value = (0, 'ok')
        out = te._execute_tool(F.app, tool, dict(args), agent_id=_AGENT, role=role,
                               scope_user_uuid=role.user_id, transport='mcp_http')
    db.session.remove()
    try:
        return json.loads(out[0]['text'])
    except (ValueError, KeyError, IndexError, TypeError):
        return {'raw': out}


def _name_of(model_name, uid):
    from aot.databases import models as M
    db.session.remove()
    row = getattr(M, model_name).query.filter_by(unique_id=uid).first()
    return None if row is None else row.name


def _set_name(model_name, uid, name):
    from aot.databases import models as M
    row = getattr(M, model_name).query.filter_by(unique_id=uid).first()
    row.name = name
    db.session.commit()


#: (도구, 인자, 모델, 대상 속성) — 이름 바꾸기로 행이 바뀌었는지 본다.
_BOUNDARY_RENAMES = (
    ('modify_output', lambda F, n: {'output_id': F.output, 'name': n}, 'Output', 'output'),
    ('modify_input', lambda F, n: {'input_id': F.input, 'name': n}, 'Input', 'input'),
    ('modify_widget', lambda F, n: {'widget_id': F.widget, 'name': n}, 'Widget', 'widget'),
    ('modify_tab', lambda F, n: {'tab_id': F.tab, 'name': n}, 'Tab', 'tab'),
    ('modify_plot', lambda F, n: {'plot_id': F.plot, 'name': n}, 'GeoPlot', 'plot'),
)


@pytest.mark.parametrize('tool,args,model,attr', _BOUNDARY_RENAMES,
                         ids=[r[0] for r in _BOUNDARY_RENAMES])
def test_boundary_out_of_group_rename_is_refused_in_the_handler(env, tool, args, model, attr):
    uid = getattr(env, attr)
    before = _name_of(model, uid)
    body = _call_boundary(env, tool, args(env, _P + 'Moved'), 'Editor')
    assert _name_of(model, uid) == before, body
    assert body.get('reason_code') in ('group_scope', 'group_scope_denied'), body


@pytest.mark.parametrize('tool,args,model,attr', _BOUNDARY_RENAMES,
                         ids=[r[0] for r in _BOUNDARY_RENAMES])
def test_boundary_in_group_rename_changes_the_row(env, tool, args, model, attr):
    uid = getattr(env, attr)
    before = _name_of(model, uid)
    try:
        body = _call_boundary(env, tool, args(env, _P + 'Moved'), 'EditorIn')
        assert _name_of(model, uid) == _P + 'Moved', body
    finally:
        _set_name(model, uid, before)


# --------------------------------------------------------------------------
# 쓰기 시점 경계 — 그룹 밖 Editor, 진짜 처리기, 도구마다 상태 탐침
#   승인이 없는 쓰기(함수 옵션·시퀀스·일정·별칭·노트)는 외부 경로에서 처리기가 곧바로
#   돈다. 앞 판정이 대상을 못 알아보면(이름·자식 행 id) 이 판정이 유일한 방어다.
# --------------------------------------------------------------------------
@pytest.fixture
def extra(env):
    """도구별 대상 행 — 시험마다 새로 만들고 지운다. 지워진 고정 자원은 되살린다."""
    from aot.databases.models import Actions, Notes, TargetAlias
    from aot.databases.models.scheduler import SchedulerJobMeta
    from aot.tools.name_key import name_key
    X = _Res()
    X.note, X.action, X.job = _u(), _u(), _u()
    db.session.add(Notes(unique_id=X.note, note=_P + ' on valve', name=_P + 'Note',
                         target_id=env.output, target_type='output'))
    db.session.add(Actions(unique_id=X.action, function_id=env.sequence,
                           action_type='output', custom_options='{"duration": 5}'))
    db.session.add(SchedulerJobMeta(unique_id=X.job, action_type='output_on',
                                    target_id=env.output, schedule_type='device',
                                    params_json='{"content": "%s job"}' % _P,
                                    schedule_time=None))
    db.session.add(TargetAlias(alias=_P + 'alias', alias_key=name_key(_P + 'alias'),
                               target_kind='output', target_id=env.output,
                               created_at=None))
    db.session.commit()
    yield X
    db.session.remove()
    Notes.query.filter(Notes.name.like(_P + '%') | Notes.note.like(_P + '%')).delete(
        synchronize_session=False)
    Actions.query.filter(Actions.function_id == env.sequence).delete(synchronize_session=False)
    SchedulerJobMeta.query.filter(SchedulerJobMeta.target_id == env.output).delete(
        synchronize_session=False)
    TargetAlias.query.filter(TargetAlias.target_id == env.output).delete(synchronize_session=False)
    db.session.commit()
    _reseed_missing(env)


def _reseed_missing(F):
    from aot.databases import models as M
    for model, uid in (('Output', F.output), ('Input', F.input), ('CustomController', F.function),
                       ('Widget', F.widget), ('Tab', F.tab), ('GeoShape', F.shape)):
        if getattr(M, model).query.filter_by(unique_id=uid).first() is None:
            _wipe()
            F.users = _seed_users()
            _seed_resources(F)
            return


def _snap(model_name, uid, *cols):
    """행 하나의 상태 — 없으면 None."""
    from aot.databases import models as M
    from aot.databases.models.scheduler import SchedulerJobMeta
    db.session.remove()
    model = SchedulerJobMeta if model_name == 'SchedulerJobMeta' else getattr(M, model_name)
    row = model.query.filter_by(unique_id=uid).first()
    return None if row is None else tuple(getattr(row, c) for c in cols)


def _count(model_name, **flt):
    from aot.databases import models as M
    from aot.databases.models.scheduler import SchedulerJobMeta
    db.session.remove()
    model = SchedulerJobMeta if model_name == 'SchedulerJobMeta' else getattr(M, model_name)
    return model.query.filter_by(**flt).count()


#: (도구, 인자(F, X), 상태 탐침(F, X)) — 그룹 밖 Editor 가 불러도 탐침 값이 같아야 한다.
_B = collections.namedtuple('_B', 'tool args probe')
_BOUNDARY = (
    # 함수·시퀀스(승인 없는 설정 쓰기 포함)
    _B('activate_function', lambda F, X: {'function_id': F.function},
       lambda F, X: _snap('CustomController', F.function, 'is_activated')),
    _B('deactivate_function', lambda F, X: {'function_id': F.function},
       lambda F, X: _snap('CustomController', F.function, 'is_activated')),
    _B('delete_function', lambda F, X: {'function_id': F.function},
       lambda F, X: _snap('CustomController', F.function, 'name')),
    _B('modify_function_options', lambda F, X: {'function_id': F.function,
                                                'params': {'period': 61}},
       lambda F, X: _snap('CustomController', F.function, 'custom_options')),
    _B('configure_sequence_day', lambda F, X: {'function_id': F.sequence, 'day': 1,
                                               'slots': [{'start': '06:00', 'end': '07:00'}]},
       lambda F, X: (_snap('Trigger', F.sequence, 'timer_start_time', 'timer_end_time',
                           'period', 'timer_schedule'),
                     _snap('Actions', X.action, 'custom_options'))),
    _B('modify_sequence_schedule', lambda F, X: {'function_id': F.sequence, 'start': '05:00',
                                                 'end': '06:00'},
       lambda F, X: _snap('Trigger', F.sequence, 'timer_start_time', 'timer_end_time',
                          'period', 'timer_weekday', 'timer_schedule')),
    _B('modify_sequence_step', lambda F, X: {'action_id': X.action, 'duration_seconds': 99},
       lambda F, X: _snap('Actions', X.action, 'custom_options')),
    _B('create_sequence_function', lambda F, X: {'name': _P + 'SeqNew', 'device_ids': [F.output],
                                                 'state': 'on'},
       lambda F, X: _count('CustomController', name=_P + 'SeqNew')),
    # 장치
    _B('activate_input', lambda F, X: {'input_id': F.input, 'active': True},
       lambda F, X: _snap('Input', F.input, 'is_activated')),
    _B('delete_input', lambda F, X: {'input_id': F.input},
       lambda F, X: _snap('Input', F.input, 'name')),
    _B('delete_output', lambda F, X: {'output_id': F.output},
       lambda F, X: _snap('Output', F.output, 'name')),
    _B('schedule_device_control', lambda F, X: {'device_id': F.output, 'state': 'on',
                                                'scheduled_time': '2027-01-05T09:00:00+09:00'},
       lambda F, X: _count('SchedulerJobMeta', target_id=F.output)),
    # 일정(승인 없는 추가 포함) — 일정 id 는 앞 판정이 대상과 못 잇는다
    _B('add_schedule', lambda F, X: {'date': '2027-01-05', 'time': '09:00',
                                     'content': _P + ' new', 'target_id': F.output},
       lambda F, X: _count('SchedulerJobMeta', target_id=F.output)),
    _B('add_schedule_batch', lambda F, X: {'date': '2027-01-05', 'entries': [
        {'time': '09:00', 'content': _P + ' new', 'target_id': F.output}]},
       lambda F, X: _count('SchedulerJobMeta', target_id=F.output)),
    _B('edit_schedule', lambda F, X: {'job_id': X.job, 'content': _P + ' edited'},
       lambda F, X: _snap('SchedulerJobMeta', X.job, 'params_json', 'state')),
    _B('delete_schedule', lambda F, X: {'job_id': X.job},
       lambda F, X: _snap('SchedulerJobMeta', X.job, 'params_json', 'state')),
    # 기록 — 노트·별칭은 붙은 대상으로 묻는다
    _B('create_note', lambda F, X: {'note': _P + ' new note', 'target_id': F.output},
       lambda F, X: _count('Notes', target_id=F.output)),
    _B('modify_note', lambda F, X: {'note_id': X.note, 'note': _P + ' edited'},
       lambda F, X: _snap('Notes', X.note, 'note', 'is_archived')),
    _B('delete_note', lambda F, X: {'note_id': X.note},
       lambda F, X: _snap('Notes', X.note, 'note')),
    _B('add_target_alias', lambda F, X: {'target_id': F.output, 'name': _P + 'alias2'},
       lambda F, X: _count('TargetAlias', target_id=F.output)),
    _B('delete_target_alias', lambda F, X: {'name': _P + 'alias'},
       lambda F, X: _count('TargetAlias', target_id=F.output)),
    # 대시보드·탭
    _B('create_widget', lambda F, X: {'tab_id': F.dashboard, 'widget_type': 'AoT_gauge_angular',
                                      'name': _P + 'W2'},
       lambda F, X: _count('Widget', tab_id=F.dashboard)),
    _B('delete_widget', lambda F, X: {'widget_id': F.widget},
       lambda F, X: _snap('Widget', F.widget, 'name')),
    _B('delete_tab', lambda F, X: {'tab_id': F.tab},
       lambda F, X: _snap('Tab', F.tab, 'name')),
    # 지도
    _B('delete_geo_shape', lambda F, X: {'shape_id': F.shape},
       lambda F, X: _snap('GeoShape', F.shape, 'type')),
    _B('set_device_location', lambda F, X: {'device_id': F.output, 'lat': 35.0005,
                                            'lng': 127.0005, 'map_id': F.map},
       lambda F, X: _count('GeoShape', geo_id=F.map)),
)


@pytest.mark.parametrize('case', _BOUNDARY, ids=[b.tool for b in _BOUNDARY])
def test_boundary_out_of_group_write_leaves_state(env, extra, case):
    before = case.probe(env, extra)
    body = _call_boundary(env, case.tool, case.args(env, extra), 'Editor')
    after = case.probe(env, extra)
    assert after == before, (case.tool, body)
    assert body.get('reason_code') == 'group_scope', body


@pytest.mark.parametrize('case', [b for b in _BOUNDARY if b.tool in (
    'modify_function_options', 'modify_sequence_step', 'add_schedule', 'edit_schedule',
    'modify_note', 'add_target_alias', 'create_widget', 'delete_widget',
    'modify_sequence_schedule')],
    ids=lambda b: b.tool)
def test_boundary_in_group_write_changes_state(env, extra, case):
    """허용 대조: 같은 호출을 그룹 안 Editor 가 하면 상태가 바뀐다(탐침이 살아 있다)."""
    before = case.probe(env, extra)
    body = _call_boundary(env, case.tool, case.args(env, extra), 'EditorIn')
    assert case.probe(env, extra) != before, (case.tool, body)


# --------------------------------------------------------------------------
# 인앱 채팅 경로 — 요청자 판정(`AIActionService._requester_denial`)
#   인앱 AI 의 쓰기는 aot-system(Editor) 역할로 실행되고, 부른 사람의 역할·그룹은
#   이 한 자리에서 본다(설계 문서 l.570). 두 호출 모양:
#     virtual_tool_call  {tool_name, arguments}          — 판정이 역할과 그룹 둘 다
#     mcp_tool_call      target=내장 서버, {tool_name, arguments} — 역할만(그룹은
#                        실행층 `_scope_refusal` 이 요청자로 본다)
# --------------------------------------------------------------------------
def _requester(F, role_name):
    from aot.ai.ai_request_context import Requester
    return Requester(F.users[role_name][1])


def _denial(F, action_type, tool, args, role_name, server=None):
    from aot.ai.services.ai_action_service import AIActionService
    _clear_g()
    db.session.remove()
    return AIActionService._requester_denial(
        action_type, server, {'tool_name': tool, 'arguments': dict(args)},
        _requester(F, role_name))


_INAPP_ROLES = _ROLE_AXIS + ('EditorIn',)

#: 인앱 기대값 — 외부와 같다. 단 자기 연결 쓰기('')는 요청자 판정이 역할을 보지
#: 않는다: 인앱 채팅 진입(`use_ai_chat`)이 이미 Guest·Kiosk 를 막고, 이 도구는
#: 키 없는 인앱 호출에서 바꿀 것이 없다(`set_tool_profile` 은 키에 묶인다).
_ALLOWED_INAPP = dict(_ALLOWED, **{'': _ALLOWED[''] | {'Guest', 'Kiosk'}})


@pytest.mark.parametrize('shape', ('virtual_tool_call', 'mcp_tool_call'))
@pytest.mark.parametrize('tool', _TOOLS)
def test_inapp_requester_role_axis(env, tool, shape):
    row = MATRIX[tool]
    if tool == 'respond_to_confirmation':
        pytest.skip('승인 답은 승인자 기준 판정 — 요청자 판정 대상 아님(외부 경로에서 본다)')
    wrong = []
    for role in _INAPP_ROLES:
        d = _denial(env, shape, tool, row.args(env), role)
        refused = d is not None and d[0] == 'insufficient_role'
        if refused == (role in _ALLOWED_INAPP[row.perm]):
            wrong.append((role, d))
    assert wrong == []


@pytest.mark.parametrize('tool', _SCOPED)
def test_inapp_virtual_call_scope(env, tool):
    args = MATRIX[tool].args(env)
    assert _denial(env, 'virtual_tool_call', tool, args, 'Editor') == \
        ('group_scope', _scope_msg())
    assert _denial(env, 'virtual_tool_call', tool, args, 'EditorIn') is None


def _scope_msg():
    from aot.aot_flask.access import scope
    return scope.deny_message()



# --------------------------------------------------------------------------
# 인앱 끝까지 — execute_action 으로, 도메인 이름으로 부른 쓰기
#   인앱 AI 의 도구 표면은 도메인 도구(record·control·configure·cultivate·remove)다.
#   도메인마다 대표 쓰기 하나 이상을 두 호출 모양으로 보내, Monitor 의 호출이
#   처리기(`_dispatch_virtual_tool`)에 닿지 않는지 본다. 처리기는 가짜다.
# --------------------------------------------------------------------------
_D = collections.namedtuple('_D', 'domain args inner')
_DOMAIN_WRITES = (
    _D('record', lambda F: {'op': 'note', 'text': _P + ' via domain', 'title': 'x'}, 'create_note'),
    _D('record', lambda F: {'op': 'knowledge_shelve', 'text': 'x', 'tags': 't'}, 'knowledge_shelve'),
    _D('record', lambda F: {'op': 'schedule_add', 'at': '2027-01-05 09:00', 'text': 'x'}, 'add_schedule'),
    _D('cultivate', lambda F: {'op': 'program_create', 'name': 'x', 'subject': 'y',
                               'source_note': 'z'}, 'create_program'),
    _D('configure', lambda F: {'op': 'ai_agent_create', 'name': 'x', 'entry_id': 'y'}, 'create_ai_agent'),
    _D('configure', lambda F: {'op': 'gis_input_create', 'layer_type': 'x'}, 'create_gis_input'),
    _D('control', lambda F: {'op': 'function_options', 'target': F.free_function,
                             'params': {'period': 61}}, 'modify_function_options'),
    _D('control', lambda F: {'op': 'sequence_schedule', 'target': F.free_sequence,
                             'start': '05:00'}, 'modify_sequence_schedule'),
    _D('configure', lambda F: {'op': 'sequence_create', 'name': _P + 'S', 'device_ids': [F.free_output],
                               'state': 'on'}, 'create_sequence_function'),
    _D('record', lambda F: {'op': 'alias_add', 'target': F.free_output, 'alias': _P + 'free'},
       'add_target_alias'),
)


@pytest.fixture
def builtin_server(env):
    from aot.databases.models.mcp_server import MCPServer
    sid = _u()
    db.session.add(MCPServer(unique_id=sid, name=_P + 'Builtin',
                             command='python aot/aot_mcp_server.py'))
    db.session.commit()
    yield sid
    db.session.remove()
    MCPServer.query.filter(MCPServer.unique_id == sid).delete(synchronize_session=False)
    db.session.commit()


def _run_inapp(F, role_name, action_type, target, params):
    """인앱 채팅과 같은 진입 — 로그인한 요청자로 execute_action. 처리기는 가짜."""
    import flask_login
    from aot.ai import ai_request_context
    from aot.ai.services.ai_action_service import AIActionService
    from aot.databases.models import User
    from aot.tools import tool_execution as te
    _clear_g()
    db.session.remove()
    user = db.session.get(User, F.users[role_name][0])
    with F.app.test_request_context(), \
            mock.patch.object(te, '_dispatch_virtual_tool',
                              return_value={'status': 'success'}) as run:
        flask_login.login_user(user)
        prev = ai_request_context.set_requester(
            ai_request_context.Requester(user.unique_id))
        try:
            res = AIActionService.execute_action(action_type, target, params)
        finally:
            ai_request_context.restore_requester(prev) \
                if hasattr(ai_request_context, 'restore_requester') \
                else ai_request_context.set_requester(prev)
        reached = [c.args[0] for c in run.call_args_list if c.args]
    return res, reached


@pytest.mark.parametrize('case', _DOMAIN_WRITES, ids=lambda d: '%s.%s' % (d.domain, d.inner))
def test_inapp_virtual_domain_write_refuses_monitor(env, case):
    res, reached = _run_inapp(env, 'Monitor', 'virtual_tool_call', None,
                              {'tool_name': case.domain, 'arguments': case.args(env)})
    assert case.inner not in reached, res


@pytest.mark.parametrize('case', _DOMAIN_WRITES, ids=lambda d: '%s.%s' % (d.domain, d.inner))
def test_inapp_mcp_shape_domain_write_refuses_monitor(env, builtin_server, case):
    res, reached = _run_inapp(env, 'Monitor', 'mcp_tool_call', builtin_server,
                              {'tool_name': case.domain, 'arguments': case.args(env)})
    assert case.inner not in reached, res


@pytest.mark.parametrize('tool', ('create_note', 'add_schedule', 'modify_function_options',
                                  'create_program', 'create_ai_agent'))
def test_inapp_mcp_shape_inner_name_refuses_monitor(env, builtin_server, tool):
    """대조(통과): 같은 쓰기를 안쪽 도구 이름으로 부르면 mcp_tool_call 도 막힌다."""
    res, reached = _run_inapp(env, 'Monitor', 'mcp_tool_call', builtin_server,
                              {'tool_name': tool, 'arguments': MATRIX[tool].args(env)})
    assert tool not in reached and res.get('reason_code') == 'insufficient_role', res


@pytest.mark.parametrize('case', _DOMAIN_WRITES[:3], ids=lambda d: '%s.%s' % (d.domain, d.inner))
def test_inapp_mcp_shape_domain_write_reaches_for_editor(env, builtin_server, case):
    """허용 대조: Editor 의 같은 호출은 처리기에 닿는다(경로가 살아 있다)."""
    res, reached = _run_inapp(env, 'EditorIn', 'mcp_tool_call', builtin_server,
                              {'tool_name': case.domain, 'arguments': case.args(env)})
    assert case.inner in reached, res


# --------------------------------------------------------------------------
# 외부 경로의 도메인 이름 — 외부 표면(기본 켬)이 실제로 광고하는 이름으로
# --------------------------------------------------------------------------
def _call_ext_names(F, tool, args, role_name, readonly=False):
    """`_call_ext` 와 같되, 처리기에 닿은 **안쪽 도구 이름**들을 돌려준다."""
    from aot.tools import mcp_safety_gate as gate
    from aot.tools import tool_execution as te
    role = _role(F, role_name, readonly)
    before = _pending_count()
    _clear_g()
    with mock.patch.object(te, '_dispatch_virtual_tool',
                           return_value={'status': 'success'}) as run, \
            mock.patch.object(gate, '_check_rate_limit', return_value=None):
        te._execute_tool(F.app, tool, dict(args), agent_id=_AGENT, role=role,
                         scope_user_uuid=role.user_id, transport='mcp_http')
        reached = [c.args[0] for c in run.call_args_list if c.args]
    queued = _pending_count() - before
    _drop_pending()
    return reached, queued


@pytest.mark.parametrize('who', ('readonly', 'Monitor', 'Guest', 'Kiosk'))
@pytest.mark.parametrize('case', _DOMAIN_WRITES, ids=lambda d: '%s.%s' % (d.domain, d.inner))
def test_ext_domain_write_is_refused(env, case, who):
    reached, queued = _call_ext_names(env, case.domain, case.args(env),
                                      'Editor' if who == 'readonly' else who,
                                      readonly=(who == 'readonly'))
    assert case.inner not in reached and queued == 0


@pytest.mark.parametrize('case', _DOMAIN_WRITES, ids=lambda d: '%s.%s' % (d.domain, d.inner))
def test_ext_domain_write_reaches_for_editor(env, case):
    reached, queued = _call_ext_names(env, case.domain, case.args(env), 'EditorIn')
    assert case.inner in reached or queued == 1


# --------------------------------------------------------------------------
# 진짜 `/mcp` HTTP 왕복 — 키 인증부터 응답까지
# --------------------------------------------------------------------------
@pytest.fixture(scope='module')
def http(env):
    import sys
    import types
    captured = {}
    fake = types.ModuleType('waitress')
    fake.serve = lambda app, **kw: captured.setdefault('app', app)
    with mock.patch.dict(sys.modules, {'waitress': fake}):
        from aot import aot_mcp_server as srv
        srv._run_http_server(env.app, port=0)
    return captured['app'].test_client()


def _key(F, role_name, scope=None):
    import base64
    from aot.databases.models import User
    db.session.remove()
    user = db.session.get(User, F.users[role_name][0])
    # 기본 묶음(operations)에 없는 작기 도구도 부르므로 'plots' 모듈을 더한다.
    raw = user.issue_api_key(name=_P + 'key', scope=scope, tool_modules=['plots'])
    db.session.commit()
    return base64.b64encode(raw).decode()


def _http_state(F):
    """HTTP 왕복은 서버 쪽 처리기를 가짜로 바꾸지 않는다 — DB 를 직접 본다."""
    from aot.databases.models import CustomController, MCPConfirmation, Notes
    db.session.remove()
    fn = CustomController.query.filter_by(unique_id=F.function).first()
    return (Notes.query.filter(Notes.note.like(_P + '%')).count(),
            fn.custom_options if fn else None,
            MCPConfirmation.query.count())


_HTTP_CASES = (
    ('operate_device', lambda F: {'device_id': F.output, 'state': 'on'}, True),
    ('create_note', lambda F: {'note': _P + ' http', 'name': 'x'}, False),
    ('modify_function_options', lambda F: {'function_id': F.function, 'params': {'period': 61}}, True),
    ('record', lambda F: {'op': 'note', 'text': _P + ' http', 'title': 'x'}, False),
)
_HTTP_WHO = (('readonly', 'Editor', 'readonly', 'refuse'),
             ('Monitor', 'Monitor', None, 'refuse'),
             ('Guest', 'Guest', None, 'refuse'),
             ('out-of-group', 'Editor', None, 'scope'),
             ('in-group', 'EditorIn', None, 'allow'))


@pytest.mark.parametrize('who,role_name,scope,expect', _HTTP_WHO, ids=[w[0] for w in _HTTP_WHO])
@pytest.mark.parametrize('tool,args,scoped', _HTTP_CASES, ids=[c[0] for c in _HTTP_CASES])
def test_http_round_trip(env, http, tool, args, scoped, who, role_name, scope, expect):
    from aot.databases.models import MCPConfirmation, Notes
    from aot.tools import mcp_safety_gate as gate
    if expect == 'scope' and not scoped:
        pytest.skip('그룹 대상 없음')
    hdr = {'X-API-KEY': _key(env, role_name, scope),
           'Accept': 'application/json, text/event-stream'}
    before = _http_state(env)
    with mock.patch.object(gate, '_check_rate_limit', return_value=None), \
            mock.patch('aot.aot_client.DaemonControl'):
        resp = http.post('/mcp', headers=hdr, json={
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': tool, 'arguments': args(env)}})
    after = _http_state(env)
    # 되돌리기 — 다음 경우가 같은 출발점에서 시작하게
    Notes.query.filter(Notes.note.like(_P + '%')).delete(synchronize_session=False)
    MCPConfirmation.query.filter(MCPConfirmation.id > before[2] - 10 ** 9).filter(
        MCPConfirmation.params_json.like('%' + env.output + '%')).delete(
        synchronize_session=False)
    db.session.commit()
    if after[1] != before[1]:
        _set_options(env.function, before[1])
    text = resp.get_data(as_text=True)
    assert resp.status_code == 200, text[:300]
    if expect == 'refuse':
        assert 'insufficient_role' in text and after == before, text[:400]
    elif expect == 'scope':
        assert 'group_scope' in text and after == before, text[:400]
    else:
        assert 'insufficient_role' not in text and 'group_scope' not in text, text[:400]
        assert after != before, text[:400]          # 노트·옵션이 바뀌었거나 승인 대기가 생겼다


def _set_options(uid, value):
    from aot.databases.models import CustomController
    row = CustomController.query.filter_by(unique_id=uid).first()
    row.custom_options = value
    db.session.commit()


# --------------------------------------------------------------------------
# MCP-C 고침의 허용 쪽 — 풀기는 내장 서버의 도메인 쓰기에만
# --------------------------------------------------------------------------
@pytest.fixture
def external_server(env):
    from aot.databases.models.mcp_server import MCPServer
    sid = _u()
    db.session.add(MCPServer(unique_id=sid, name=_P + 'External',
                             command='npx -y some-other-mcp-server'))
    db.session.commit()
    yield sid
    db.session.remove()
    MCPServer.query.filter(MCPServer.unique_id == sid).delete(synchronize_session=False)
    db.session.commit()


def test_inapp_mcp_shape_external_server_is_untouched(env, external_server):
    """다른 서버의 같은 이름 도구('record')는 그 서버의 것이다 — 도메인으로 풀지도,
    역할로 막지도 않고 그 서버로 그대로 보낸다(고치기 전과 같다)."""
    from aot.ai.services.mcp_bridge_service import MCPBridgeService
    args = {'op': 'note', 'text': _P + ' external', 'title': 'x'}
    assert _denial(env, 'mcp_tool_call', 'record', args, 'Monitor',
                   server=external_server) is None
    with mock.patch.object(MCPBridgeService, 'call_tool',
                           return_value={'status': 'success', 'result': {}}) as call:
        res, reached = _run_inapp(env, 'Monitor', 'mcp_tool_call', external_server,
                                  {'tool_name': 'record', 'arguments': args})
    assert reached == [], res
    assert call.call_args is not None and call.call_args.args[:2] == (external_server, 'record'), res


@pytest.mark.parametrize('tool,args', (
    ('find', {'query': 'valve'}),
    ('records', {'op': 'notes'}),
))
def test_inapp_mcp_shape_builtin_reads_are_untouched(env, builtin_server, tool, args):
    """내장 서버의 읽기 도메인 도구는 Monitor 도 그대로 — 풀기가 읽기를 막지 않는다."""
    assert _denial(env, 'mcp_tool_call', tool, args, 'Monitor', server=builtin_server) is None


def test_inapp_mcp_shape_unknown_server_does_not_unwrap(env):
    """서버 행이 없는 id(내장도 외부도 아님)는 풀지 않는다 — 실행 리졸버도 내장으로 보지 않는다."""
    from aot.ai.services.ai_action_service import AIActionService
    assert AIActionService._targets_builtin_server(_u()) is False
    assert AIActionService._targets_builtin_server(None) is False


def test_inapp_builtin_lookup_failure_unwraps(env, builtin_server):
    """서버 조회가 깨지면 내장으로 본다(풀기 쪽) — Monitor 의 도메인 쓰기는 거부."""
    from aot.databases.models.mcp_server import MCPServer
    with mock.patch.object(MCPServer, 'query', new_callable=mock.PropertyMock,
                           side_effect=RuntimeError('db down')):
        d = _denial(env, 'mcp_tool_call', 'record',
                    {'op': 'note', 'text': 'x', 'title': 'y'}, 'Monitor', server=builtin_server)
    assert d is not None and d[0] == 'insufficient_role'
