# coding=utf-8
"""권한 감사(2026-12-19)에서 실증한 구멍 — 고치기 전까지 xfail(strict).

각 시험은 "더 낮은 권한이 실제로 상태를 바꿀 수 있다" 를 테스트 클라이언트로
보인다. 지금은 그 동작이 일어나므로 단언이 실패하고(xfail), 구멍을 막으면
단언이 통과해 strict xfail 이 XPASS 로 깨진다 — 그때 xfail 표식을 지운다.

데몬·외부 효과는 mock 으로 바꿔 끼우고, "그 mock 이 불렸다" 를 상태 변경의
증거로 본다(데몬 명령이 실제로 나갔다는 뜻). DB 쓰기는 행을 다시 읽어 본다.

고친 것(xfail 을 걷고 일반 시험으로 바꿈): H-1 readonly·device 키의 GET 부수효과,
H-3 원격 관리 등록의 TOTP·잠금 우회, I-1·I-2 MCP 서버 명령은 관리자만, I-9 시설
편집·삭제 스코프, MCP-A 구획 쓰기 스코프(2026-12-20 결정). 나머지는 아직 xfail 이다.

보고서: .local/reports/permission-audit-20261219.md
"""
import base64
import json
import unittest
import uuid
from unittest import mock

import pytest

from aot.aot_flask.app import create_app
from aot.aot_flask.extensions import db
from aot.config import USER_ROLES
from aot.databases.models import Output, Role, User, UserAPIKey

_PREFIX = 'PermAudit'


def _uuid():
    return str(uuid.uuid4())


class _Fixture(unittest.TestCase):
    """기본 역할 표(USER_ROLES)를 복제한 사용자 다섯과 가짜 출력 하나."""

    @classmethod
    def setUpClass(cls):
        from aot.tests._live_db_guard import refuse_live_db
        refuse_live_db()
        cls.app = create_app()
        cls.app.config['WTF_CSRF_ENABLED'] = False
        cls.app.config['TESTING'] = True
        cls.app_context = cls.app.app_context()
        cls.app_context.push()

    @classmethod
    def tearDownClass(cls):
        cls.app_context.pop()

    def setUp(self):
        self._wipe()
        self._clear_cache()
        self.roles = {}
        for spec in USER_ROLES:
            fields = {k: v for k, v in spec.items() if k not in ('id', 'name')}
            role = Role(name=_PREFIX + spec['name'], **fields)
            db.session.add(role)
            self.roles[spec['name']] = role
        db.session.commit()
        users = {}
        for name, role in self.roles.items():
            row = User(name=(_PREFIX + name).lower(), role_id=role.id,
                       is_enabled=True)
            db.session.add(row)
            users[name] = row
        db.session.commit()
        self.users = {name: (row.id, row.get_id()) for name, row in users.items()}
        self.output_id = _uuid()
        db.session.add(Output(unique_id=self.output_id, name=_PREFIX + 'Valve',
                              output_type='virtual_on_off_single'))
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        try:
            self._wipe()
        finally:
            self._clear_cache()
            db.session.remove()

    def _wipe(self):
        ids = [u.id for u in User.query.filter(
            User.name.like(_PREFIX.lower() + '%')).all()]
        if ids:
            from aot.databases.models import RemoteAccessToken
            UserAPIKey.query.filter(UserAPIKey.user_id.in_(ids)).delete(
                synchronize_session=False)
            RemoteAccessToken.query.filter(RemoteAccessToken.user_id.in_(ids)).delete(
                synchronize_session=False)
        Output.query.filter(Output.name.like(_PREFIX + '%')).delete(
            synchronize_session=False)
        User.query.filter(User.name.like(_PREFIX.lower() + '%')).delete(
            synchronize_session=False)
        Role.query.filter(Role.name.like(_PREFIX + '%')).delete(
            synchronize_session=False)
        db.session.commit()

    @staticmethod
    def _clear_cache():
        try:
            from flask import g, has_app_context
            if has_app_context():
                for name in ('_aot_scope_cache', '_login_user'):
                    if hasattr(g, name):
                        delattr(g, name)
        except Exception:
            pass

    # ------------------------------------------------------------ helpers
    def _login(self, role):
        self._clear_cache()
        with self.client.session_transaction() as sess:
            sess['_user_id'] = self.users[role][1]
            sess['_fresh'] = True

    def _logout(self):
        self._clear_cache()
        with self.client.session_transaction() as sess:
            sess.clear()

    def _key_header(self, role, scope):
        """그 역할 사용자에게 `scope` 키를 발급하고 X-API-KEY 헤더를 돌려준다."""
        user = db.session.get(User, self.users[role][0])
        raw = user.issue_api_key(name=_PREFIX + scope, scope=scope)
        db.session.commit()
        db.session.remove()
        return {'X-API-KEY': base64.b64encode(raw).decode()}


# ======================================================================
# H-1 readonly / device API 키의 GET 부수효과 — 고침(app._WRITES_ON_GET_ENDPOINTS)
# ======================================================================
class TestReadonlyKeyGetSideEffects(_Fixture):
    """`register_api_key_scope_guard`(app.py) 가 GET 을 무조건 통과시켰다.

    그런데 GET 으로 상태를 바꾸는 라우트가 있다(`/output_mod/...`,
    `/systemctl/<action>` 등). 그래서 Editor 의 **readonly** 키(또는 출력
    POST 한 경로만 허락한 **device** 키)로 출력을 켜고 데몬을 재시작할 수
    있었다. 지금은 그 엔드포인트들을 쓰기로 본다.
    """

    def _output_mod(self, headers):
        self._logout()
        with mock.patch('aot.aot_flask.routes_general.DaemonControl') as dc:
            dc.return_value.output_on_off.return_value = (0, 'ok')
            resp = self.client.get(
                '/output_mod/{}/0/on/sec/0'.format(self.output_id),
                headers=headers)
            return resp, dc.return_value.output_on_off.called

    def test_control_readonly_key_still_rejects_post(self):
        """대조군: 같은 키로 POST 는 막힌다(가드 자체는 동작한다)."""
        headers = self._key_header('Editor', 'readonly')
        self._logout()
        resp = self.client.post('/api/outputs/{}'.format(self.output_id),
                                json={'state': True}, headers=headers)
        self.assertEqual(resp.status_code, 403)

    def test_readonly_key_cannot_switch_output_via_get(self):
        resp, called = self._output_mod(self._key_header('Editor', 'readonly'))
        self.assertFalse(called, 'readonly key turned an output on via GET')

    def test_readonly_refusal_says_what_is_refused(self):
        """거부 문구가 사실대로 말한다 — 읽기 GET 은 되고, 바꾸는 요청(바꾸는 GET
        경로 포함)만 막힌다. 예전 문구 'cannot perform GET requests' 는 틀렸다."""
        resp, _called = self._output_mod(self._key_header('Editor', 'readonly'))
        self.assertEqual(resp.status_code, 403)
        body = resp.get_data(as_text=True)
        self.assertNotIn('cannot perform GET', body)
        self.assertIn('read-only', body)
        self.assertIn('GET routes that change', body)

    def test_device_key_cannot_use_get_output_mod(self):
        resp, called = self._output_mod(self._key_header('Editor', 'device'))
        self.assertFalse(called, 'device-link key used a path outside _DEVICE_SCOPE_WRITES')

    def test_readonly_key_cannot_restart_daemon(self):
        headers = self._key_header('Editor', 'readonly')
        self._logout()
        with mock.patch('aot.aot_flask.routes_general.restart_daemon') as rd:
            self.client.get('/systemctl/daemon_restart', headers=headers)
            self.assertFalse(rd.called, 'readonly key restarted the daemon')

    def test_full_key_and_session_still_work(self):
        """고친 뒤에도 full 키·세션 로그인은 그대로 GET /output_mod 를 쓴다."""
        resp, called = self._output_mod(self._key_header('Editor', 'full'))
        self.assertTrue(called, 'full key lost GET /output_mod')
        self._login('Editor')
        with mock.patch('aot.aot_flask.routes_general.DaemonControl') as dc:
            dc.return_value.output_on_off.return_value = (0, 'ok')
            self.client.get('/output_mod/{}/0/on/sec/0'.format(self.output_id))
            self.assertTrue(dc.return_value.output_on_off.called,
                            'session login lost GET /output_mod')

    def test_readonly_key_still_reads(self):
        """readonly 키의 일반 GET(읽기)은 막히지 않는다."""
        headers = self._key_header('Editor', 'readonly')
        self._logout()
        resp = self.client.get('/api/settings/outputs', headers=headers)
        self.assertNotEqual(resp.status_code, 403)


class TestWriteGetRegistryIsComplete(unittest.TestCase):
    """GET 으로 상태를 바꾸는 라우트는 `_WRITES_ON_GET_ENDPOINTS` 에 있어야 한다.

    GET 을 받는 모든 뷰의 소스를 훑어 데몬 제어·재시작·삭제·커밋 호출을 찾는다.
    찾았는데 명부에도, 아래 면제 목록에도 없으면 실패한다 — 새 라우트가 readonly
    키의 우회로가 되는 것을 막는다.
    """

    #: 쓰기 호출이 보이지만 사용자가 요청한 쓰기가 아닌 자리 — **근거를 함께 적을 것.**
    EXEMPT = {
        'routes_geo.page_design': '첫 방문 때 기본 지도 한 장을 만드는 초기화',
        'routes_geo.page_programs': '화면을 열 때의 기본값 초기화',
        'routes_ai_agent.page_ai_agent': '연결 없는 AIEntry 고아 정리(화면 표시 부수 정리)',
        'routes_ai_agent.ai_agent_options': '위와 같은 고아 정리',
        'routes_integrations.oauth_google_callback': 'OAuth 동의 뒤 브라우저 리다이렉트 대상(state 검사)',
        'routes_general.camera_files_list': '읽기 — 주석의 낱말에 걸린 오탐',
        'routes_general.camera_img_return_path': '읽기 — 주석의 낱말에 걸린 오탐',
        'routes_mcp_api.aot_mcp_status': '읽기 — 상태 조회(출력 capture 변수명 오탐)',
    }

    def test_every_side_effect_get_is_registered(self):
        import inspect
        import re
        from aot.aot_flask.app import _WRITES_ON_GET_ENDPOINTS, create_app
        sys_path = __import__('os').path
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'check_scope_gates', sys_path.join(sys_path.dirname(__file__),
                                               '..', 'scripts', 'check_scope_gates.py'))
        gates = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gates)
        calls = set(gates.DAEMON_CONTROL_CALLS) | {
            'restart_daemon', 'reload_frontend', 'aot_wrapper', 'camera_record',
            'delete_entry_with_id'}
        pattern = re.compile(r'\b(' + '|'.join(sorted(calls)) + r')\b'
                             r'|db\.session\.(commit|delete)\(|\.save\(\)')
        app = getattr(TestWriteGetRegistryIsComplete, '_app', None) or create_app()
        missing = []
        for rule in app.url_map.iter_rules():
            if 'GET' not in rule.methods or rule.endpoint == 'static':
                continue
            # GET 과 쓰기 메서드를 함께 받는 뷰는 쓰기 가지가 대개 `request.method`
            # 로 갈리고, 그 메서드는 가드가 이미 막는다. 소스만으로는 가지를 못
            # 가르므로 GET 전용 뷰만 본다(이 검사의 한계).
            if rule.methods & {'POST', 'PUT', 'PATCH', 'DELETE'}:
                continue
            view = app.view_functions.get(rule.endpoint)
            if getattr(view, 'view_class', None) is not None:
                continue   # flask-restx 자원은 /api/ — 쓰기는 POST/PUT 으로만 연다
            try:
                src = inspect.getsource(inspect.unwrap(view))
            except (OSError, TypeError):
                continue
            if not pattern.search(src):
                continue
            if rule.endpoint in _WRITES_ON_GET_ENDPOINTS or rule.endpoint in self.EXEMPT:
                continue
            missing.append('{} {}'.format(rule.endpoint, rule.rule))
        self.maxDiff = None
        self.assertEqual(missing, [], 'GET routes that write but are not in '
                         'app._WRITES_ON_GET_ENDPOINTS (or EXEMPT with a reason)')

    def test_registry_names_exist(self):
        """명부의 이름이 실제 엔드포인트여야 한다 — 오타면 그 경로는 조용히 열린다."""
        from aot.aot_flask.app import _WRITES_ON_GET_ENDPOINTS, create_app
        app = create_app()
        self.assertEqual(sorted(_WRITES_ON_GET_ENDPOINTS - set(app.view_functions)), [])



# ======================================================================
# AI 블루프린트(routes_ai_api·routes_scheduler) — 로그인만 보는 쓰기
# ======================================================================
class _AIFixture(_Fixture):
    """AI 블루프린트는 AI 가 켜져 있고 모델이 돌 때만 열린다(check_ai_enabled)."""

    def setUp(self):
        super().setUp()
        from aot.databases.models import AIGlobalSettings
        settings = AIGlobalSettings.query.first()
        if settings is None:
            settings = AIGlobalSettings()
            db.session.add(settings)
        settings.ai_enabled = True
        settings.ai_running = True
        db.session.commit()

    def _wipe(self):
        super()._wipe()
        from aot.databases.models.ai_domain_glossary import AIDomainGlossary
        AIDomainGlossary.query.filter(AIDomainGlossary.term.like(_PREFIX + '%')).delete(
            synchronize_session=False)
        db.session.commit()


class TestGuestRunsAgentLoop(_AIFixture):
    """M-1: AI 추론 루프를 Guest·Kiosk 가 돌린다 — use_ai_chat·edit_controllers 우회.

    `/api/v1/ai/agent/reason` 은 edit_controllers, 채팅은 use_ai_chat 을 보는데
    같은 루프로 들어가는 아래 두 경로는 로그인만 본다.
    """

    def test_guest_cannot_run_reasoning_cycle(self):
        with mock.patch('aot.aot_flask.routes_ai_api.AIReasoningService.run_reasoning_cycle',
                        return_value={'status': 'success'}) as run:
            self._login('Guest')
            self.client.post('/api/v1/ai/reason', json={'goal': 'turn on pump'})
            self.assertFalse(run.called, 'Guest ran the AI reasoning cycle')

    def test_guest_cannot_run_smart_propose(self):
        with mock.patch('aot.ai.services.agent_loop_service.AgentLoopService.run',
                        return_value={'status': 'success'}) as run:
            self._login('Guest')
            self.client.post('/api/v1/scheduler/smart_propose',
                             json={'agent_id': 'auto', 'command': 'turn on pump'})
            self.assertFalse(run.called, 'Guest ran the agent loop')

    def test_allowed_roles_still_run_them(self):
        """허용 쪽: 채팅 권한이 있는 Monitor 는 추론을, Editor 는 일정 제안을 돌린다."""
        with mock.patch('aot.aot_flask.routes_ai_api.AIReasoningService.run_reasoning_cycle',
                        return_value={'status': 'success'}) as run:
            self._login('Monitor')
            self.client.post('/api/v1/ai/reason', json={'goal': 'x'})
            self.assertTrue(run.called)
        with mock.patch('aot.ai.services.agent_loop_service.AgentLoopService.run',
                        return_value={'status': 'success'}) as run:
            self._login('Editor')
            self.client.post('/api/v1/scheduler/smart_propose',
                             json={'agent_id': 'auto', 'command': 'x'})
            self.assertTrue(run.called)

    def test_monitor_cannot_run_smart_propose(self):
        with mock.patch('aot.ai.services.agent_loop_service.AgentLoopService.run',
                        return_value={'status': 'success'}) as run:
            self._login('Monitor')
            resp = self.client.post('/api/v1/scheduler/smart_propose',
                                    json={'agent_id': 'auto', 'command': 'x'})
            self.assertEqual(resp.status_code, 403)
            self.assertFalse(run.called)


class TestGuestWritesAiVocabulary(_AIFixture):
    """M-2: 용어 별칭(바로 approved·활성)과 의미 캐시를 Guest 가 바꾼다."""

    def test_guest_cannot_create_glossary_alias(self):
        from aot.databases.models.ai_domain_glossary import AIDomainGlossary
        self._login('Guest')
        self.client.post('/api/v1/ai/glossary/aliases',
                         json={'term': _PREFIX + 'pump', 'definition': 'other device'})
        db.session.remove()
        self.assertIsNone(AIDomainGlossary.query.filter_by(term=_PREFIX + 'pump').first())

    def test_editor_still_creates_alias(self):
        """허용 쪽: edit_settings 가 있는 Editor 는 별칭을 만든다."""
        from aot.databases.models.ai_domain_glossary import AIDomainGlossary
        self._login('Editor')
        self.client.post('/api/v1/ai/glossary/aliases',
                         json={'term': _PREFIX + 'pump2', 'definition': 'pump'})
        db.session.remove()
        self.assertIsNotNone(AIDomainGlossary.query.filter_by(term=_PREFIX + 'pump2').first())

    @pytest.mark.xfail(strict=True, reason='L-1: Guest flushes the shared AI semantic cache')
    def test_guest_cannot_flush_semantic_cache(self):
        self._login('Guest')
        resp = self.client.delete('/api/v1/ai/cache/semantic')
        self.assertEqual(resp.status_code, 403)



# ======================================================================
# 그룹 스코프 — 엔티티 변경인데 스코프를 묻지 않는 라우트
# ======================================================================
class _ScopeFixture(_Fixture):
    """자원을 Admin 만 속한(=Editor 는 밖) 그룹에 부여한다."""

    def _grant_to_other_group(self, resource_type, resource_uuid):
        from aot.databases.models import GroupGrant, UserGroup
        from aot.databases.models.user_group import LEVEL_OPERATE
        group = UserGroup.query.filter_by(name=_PREFIX + 'Group').first()
        if group is None:
            group = UserGroup(name=_PREFIX + 'Group')
            db.session.add(group)
            db.session.flush()
        db.session.add(GroupGrant(group_uuid=group.unique_id,
                                  resource_type=resource_type,
                                  resource_uuid=resource_uuid,
                                  level=LEVEL_OPERATE))
        db.session.commit()

    def _wipe(self):
        super()._wipe()
        from aot.databases.models import (CustomController, GroupGrant,
                                          UserGroup, UserGroupMember, Widget)
        GroupGrant.query.delete(synchronize_session=False)
        UserGroupMember.query.delete(synchronize_session=False)
        UserGroup.query.filter(UserGroup.name == _PREFIX + 'Group').delete(
            synchronize_session=False)
        Widget.query.filter(Widget.name.like(_PREFIX + '%')).delete(
            synchronize_session=False)
        CustomController.query.filter(CustomController.name.like(_PREFIX + '%')).delete(
            synchronize_session=False)
        db.session.commit()


class TestWidgetWritesSkipDashboardScope(_ScopeFixture):
    """M-3: 위젯 배치·옵션 저장이 `can_operate_widget` 을 묻지 않는다.

    설계(ops-archive 「그룹 스코프」 판정 단위): 위젯 = 놓인 대시보드.
    `check_scope_gates.py` 는 utils 의 `_mod` 류만 훑어 이 라우트를 못 본다.
    """

    def setUp(self):
        super().setUp()
        from aot.databases.models import Widget
        self.dash = _uuid()
        self.widget_id = _uuid()
        db.session.add(Widget(unique_id=self.widget_id, name=_PREFIX + 'W',
                              tab_id=self.dash, position_x=0, position_y=0,
                              width=1, height=1, custom_options='{}'))
        db.session.commit()
        from aot.databases.models.user_group import RESOURCE_DASHBOARD
        self._grant_to_other_group(RESOURCE_DASHBOARD, self.dash)

    def test_control_scope_denies_editor_for_this_widget(self):
        """대조(통과): 리졸버 자체는 이 Editor 를 거부한다."""
        from aot.aot_flask.access import scope
        self._login('Editor')
        with self.app.test_request_context():
            import flask_login
            user = db.session.get(User, self.users['Editor'][0])
            flask_login.login_user(user)
            self._clear_cache()
            self.assertFalse(scope.can_operate_widget(self.widget_id))

    def test_out_of_group_editor_cannot_move_widget(self):
        from aot.databases.models import Widget
        self._login('Editor')
        self.client.post('/save_dashboard_layout',
                         json=[{'id': self.widget_id, 'x': 7, 'y': 0, 'w': 1, 'h': 1}])
        db.session.remove()
        row = Widget.query.filter_by(unique_id=self.widget_id).first()
        self.assertEqual(row.position_x, 0, 'widget on a scoped dashboard was moved')

    def test_out_of_group_editor_cannot_save_widget_options(self):
        from aot.databases.models import Widget
        self._login('Editor')
        resp = self.client.post('/save_widget_custom_options',
                                json={'widget_id': self.widget_id, 'options': {'zoom': 9}})
        self.assertEqual(resp.status_code, 403)
        db.session.remove()
        self.assertEqual(Widget.query.filter_by(unique_id=self.widget_id).first().custom_options,
                         '{}')

    def test_in_group_editor_still_moves_widget(self):
        """허용 쪽: 그 그룹에 든 Editor 는 옮긴다."""
        from aot.databases.models import UserGroup, UserGroupMember, Widget
        group = UserGroup.query.filter_by(name=_PREFIX + 'Group').first()
        editor = db.session.get(User, self.users['Editor'][0])
        db.session.add(UserGroupMember(group_uuid=group.unique_id, user_uuid=editor.unique_id))
        db.session.commit()
        self._login('Editor')
        self.client.post('/save_dashboard_layout',
                         json=[{'id': self.widget_id, 'x': 7, 'y': 0, 'w': 1, 'h': 1}])
        db.session.remove()
        self.assertEqual(Widget.query.filter_by(unique_id=self.widget_id).first().position_x, 7)


class TestFunctionConfigSkipsTabScope(_ScopeFixture):
    """M-4: `/aot/config/<controller_id>/<ns>` 가 CustomController 옵션을 스코프 없이 쓴다."""

    def setUp(self):
        super().setUp()
        from aot.databases.models import CustomController
        self.tab = _uuid()
        self.ctrl_id = _uuid()
        db.session.add(CustomController(unique_id=self.ctrl_id, name=_PREFIX + 'Fn',
                                        device='env_coordinator', tab_id=self.tab,
                                        custom_options='{}'))
        db.session.commit()
        from aot.databases.models.user_group import RESOURCE_TAB
        self._grant_to_other_group(RESOURCE_TAB, self.tab)

    def test_out_of_group_editor_cannot_patch_function_config(self):
        from aot.databases.models import CustomController
        self._login('Editor')
        self.client.patch('/aot/config/{}/auditns'.format(self.ctrl_id),
                          json={'temp_max_c': 60})
        db.session.remove()
        row = CustomController.query.filter_by(unique_id=self.ctrl_id).first()
        self.assertNotIn('temp_max_c', row.custom_options or '',
                         'Function on a scoped tab was reconfigured')

    def test_out_of_group_editor_cannot_post_function_config(self):
        self._login('Editor')
        for url in ('/aot/config/{}/auditns', '/aot/config/{}/auditns/channels'):
            with self.subTest(url=url):
                resp = self.client.post(url.format(self.ctrl_id), json={'global': {}, 'channels': []})
                self.assertEqual(resp.status_code, 403)

    def test_in_group_editor_still_patches(self):
        """허용 쪽: 그룹 안 Editor 는 통과한다(스코프에서 막히지 않는다)."""
        from aot.databases.models import UserGroup, UserGroupMember
        group = UserGroup.query.filter_by(name=_PREFIX + 'Group').first()
        editor = db.session.get(User, self.users['Editor'][0])
        db.session.add(UserGroupMember(group_uuid=group.unique_id, user_uuid=editor.unique_id))
        db.session.commit()
        self._login('Editor')
        resp = self.client.patch('/aot/config/{}/auditns'.format(self.ctrl_id),
                                 json={'temp_max_c': 60})
        self.assertNotEqual(resp.status_code, 403, resp.get_data(as_text=True)[:200])


# ======================================================================
# Guest 가 바꾸는 전역 설정 (routes_general geo)
# ======================================================================
class TestGuestChangesGeoLengthUnit(_Fixture):
    """M-5: `PUT /api/geo/settings/length_unit` 은 로그인만 본다(전원에게 적용되는 설정)."""

    def test_guest_cannot_change_length_unit(self):
        from aot.databases.models import GeoSetting
        setting = GeoSetting.query.first()
        if setting is None:
            setting = GeoSetting()
            db.session.add(setting)
        setting.length_unit = 'm'
        db.session.commit()
        db.session.remove()
        self._login('Guest')
        self.client.put('/api/geo/settings/length_unit', json={'length_unit': 'ft'})
        db.session.remove()
        self.assertEqual(GeoSetting.query.first().length_unit, 'm')

    def test_editor_still_changes_length_unit(self):
        """허용 쪽: edit_settings 가 있는 Editor 는 바꾼다."""
        from aot.databases.models import GeoSetting
        setting = GeoSetting.query.first()
        if setting is None:
            setting = GeoSetting()
            db.session.add(setting)
        setting.length_unit = 'm'
        db.session.commit()
        self._login('Editor')
        self.client.put('/api/geo/settings/length_unit', json={'length_unit': 'ft'})
        db.session.remove()
        self.assertEqual(GeoSetting.query.first().length_unit, 'ft')
        GeoSetting.query.first().length_unit = 'm'
        db.session.commit()


# ======================================================================
# 인증 — 원격 관리 등록(H-3) — 고침: /newremote/ 가 일반 로그인과 같은 검사를 거친다
# ======================================================================
class TestRemoteEnrollmentParity(_Fixture):
    """H-3: `/newremote/` + `/remote_login` 이 비밀번호만으로 세션을 만들었다.

    TOTP·계정 잠금(`failed_login`)·승인 검사를 건너뛰었다. 지금은 일반 로그인
    (`/login_password` + `/login_totp`)과 같은 검사를 거친다.
    """
    _SECRET = 'JBSWY3DPEHPK3PXP'
    _PASS = 'audit-pass-1'

    def _prepare(self, totp=False, **fields):
        user = db.session.get(User, self.users['Admin'][0])
        user.set_password(self._PASS)
        user.totp_enabled = totp
        user.totp_secret = self._SECRET if totp else None
        for k, v in fields.items():
            setattr(user, k, v)
        name = user.name
        db.session.commit()
        db.session.remove()
        self._logout()
        return name

    def _enroll(self, name, password=None, totp=None):
        data = {'user': name, 'passw': password or self._PASS}
        if totp is not None:
            data['totp'] = totp
        return self.client.post('/newremote/', data=data).get_json()

    def _user(self):
        db.session.remove()
        return db.session.get(User, self.users['Admin'][0])

    def test_totp_user_cannot_get_session_with_password_only(self):
        name = self._prepare(totp=True)
        enroll = self._enroll(name)
        token = enroll.get('token')
        logged_in = False
        if token:
            resp = self.client.post('/remote_login',
                                    data={'username': name, 'token': token})
            logged_in = resp.get_data(as_text=True).startswith('Logged in')
        self.assertFalse(logged_in, 'TOTP-enabled admin logged in with password only')
        self.assertEqual(enroll.get('status'), 1)

    def test_totp_user_enrolls_with_valid_code(self):
        from aot.utils.totp import get_totp_token
        name = self._prepare(totp=True)
        enroll = self._enroll(name, totp=get_totp_token(self._SECRET))
        self.assertEqual(enroll.get('status'), 0, enroll)
        resp = self.client.post('/remote_login',
                                data={'username': name, 'token': enroll['token']})
        self.assertTrue(resp.get_data(as_text=True).startswith('Logged in'))

    def test_wrong_totp_code_counts_as_failure(self):
        name = self._prepare(totp=True)
        enroll = self._enroll(name, totp='000000')
        self.assertEqual(enroll.get('status'), 1)
        self.assertIsNone(enroll.get('token'))
        self.assertEqual(self._user().failed_login_count, 1)

    def test_wrong_password_counts_as_failure(self):
        name = self._prepare()
        enroll = self._enroll(name, password='wrong-pass')
        self.assertEqual(enroll.get('status'), 1)
        self.assertEqual(self._user().failed_login_count, 1)

    def test_locked_account_is_refused(self):
        from aot.utils.timekit import utc_now
        import datetime
        name = self._prepare(locked_until=utc_now() + datetime.timedelta(minutes=5))
        enroll = self._enroll(name)
        self.assertEqual(enroll.get('status'), 1)
        self.assertIsNone(enroll.get('token'))

    def test_unapproved_account_is_refused(self):
        name = self._prepare(is_approved=False)
        enroll = self._enroll(name)
        self.assertEqual(enroll.get('status'), 1)
        self.assertIsNone(enroll.get('token'))

    def test_plain_password_user_still_enrolls(self):
        """2단계를 켜지 않은 계정은 예전과 같이 등록된다(기존 허브 호환)."""
        name = self._prepare()
        enroll = self._enroll(name)
        self.assertEqual(enroll.get('status'), 0, enroll)
        resp = self.client.post('/remote_login',
                                data={'username': name, 'token': enroll['token']})
        self.assertTrue(resp.get_data(as_text=True).startswith('Logged in'))


    def test_already_enrolled_token_keeps_working(self):
        """고치기 전에 발급된 토큰(직접 넣은 행)은 그대로 로그인된다 — TOTP 를 켠 뒤에도."""
        from aot.databases.models import RemoteAccessToken
        from aot.utils.timekit import utc_now
        name = self._prepare(totp=True)
        raw = RemoteAccessToken.generate_raw_token()
        row = RemoteAccessToken(user_id=self.users['Admin'][0],
                                token_hash=RemoteAccessToken.hash_token(raw),
                                label='hub', created_at=utc_now())
        db.session.add(row)
        db.session.commit()
        db.session.remove()
        resp = self.client.post('/remote_login', data={'username': name, 'token': raw})
        self.assertTrue(resp.get_data(as_text=True).startswith('Logged in'))

    def test_token_of_unapproved_account_is_refused(self):
        from aot.databases.models import RemoteAccessToken
        from aot.utils.timekit import utc_now
        name = self._prepare(is_approved=False)
        raw = RemoteAccessToken.generate_raw_token()
        db.session.add(RemoteAccessToken(user_id=self.users['Admin'][0],
                                         token_hash=RemoteAccessToken.hash_token(raw),
                                         label='hub', created_at=utc_now()))
        db.session.commit()
        db.session.remove()
        resp = self.client.post('/remote_login', data={'username': name, 'token': raw})
        self.assertEqual(resp.get_data(as_text=True), 'ERROR')


class TestRemoteHubSendsTotp(unittest.TestCase):
    """허브 쪽 등록이 폼의 2단계 코드를 원격에 실어 보낸다."""

    def test_hub_sends_totp_field(self):
        import inspect
        from aot.aot_flask.utils import utils_remote_host
        src = inspect.getsource(utils_remote_host.remote_host_add)
        self.assertIn("credentials['totp']", src)
        from aot.aot_flask.forms.forms_authentication import RemoteSetup
        self.assertTrue(hasattr(RemoteSetup, 'totp_code'))

# ======================================================================
# 2차(2026-12-19) — 추정 항목 I-1..I-17 을 시험으로 가린다
# ======================================================================
class TestI1McpServerAddRoute(_AIFixture):
    """I-1: `POST /api/ai/mcp/server/add` 는 login_required 뿐이었다.

    고침(2026-12-20, I-2 결정과 같은 경계): 저장 전에 관리자(`edit_users`)
    인지 본다. 관리자 경로가 `MCPServer(description=...)` 에서 죽던 것도
    고쳤다 — 모델에 그 열이 없어 설명은 `custom_options` 에 둔다.
    """

    def _wipe(self):
        super()._wipe()
        from aot.databases.models import MCPServer
        MCPServer.query.filter(MCPServer.name.like(_PREFIX + '%')).delete(
            synchronize_session=False)
        db.session.commit()

    def test_guest_and_editor_are_refused_before_saving(self):
        """고침(2026-12-20): 저장 전에 관리자(`edit_users`)인지 본다 — 403, 행 없음."""
        from aot.databases.models import MCPServer
        for role in ('Guest', 'Editor'):
            self._login(role)
            resp = self.client.post('/api/ai/mcp/server/add',
                                    json={'name': _PREFIX + 'Mcp', 'command': 'true'})
            self.assertEqual(resp.status_code, 403, role)
        db.session.remove()
        self.assertIsNone(MCPServer.query.filter_by(name=_PREFIX + 'Mcp').first())

    def test_admin_adds_a_server(self):
        """관리자는 이 경로로 서버를 등록한다(예전에는 생성자에서 TypeError)."""
        from aot.databases.models import MCPServer
        self._login('Admin')
        resp = self.client.post('/api/ai/mcp/server/add',
                                json={'name': _PREFIX + 'Mcp', 'command': 'true',
                                      'description': ' weather tools ', 'is_active': False})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        body = resp.get_json()
        self.assertEqual(body['status'], 'success')
        db.session.remove()
        row = MCPServer.query.filter_by(name=_PREFIX + 'Mcp').first()
        self.assertIsNotNone(row)
        self.assertEqual(row.unique_id, body['unique_id'])
        self.assertEqual(row.command, 'true')
        self.assertFalse(row.is_activated)
        self.assertEqual(row.custom_options.get('description'), 'weather tools')

    def test_admin_adds_a_server_without_description(self):
        from aot.databases.models import MCPServer
        self._login('Admin')
        resp = self.client.post('/api/ai/mcp/server/add',
                                json={'name': _PREFIX + 'Mcp', 'command': 'true'})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        db.session.remove()
        row = MCPServer.query.filter_by(name=_PREFIX + 'Mcp').first()
        self.assertTrue(row.is_activated)
        self.assertNotIn('description', row.custom_options)

    def test_fact_saved_command_runs_in_a_shell(self):
        """사실(통과): 저장된 command 는 `Popen(shell=True)` 로 실행된다(소스 확인).

        실제로 띄우면 읽기 스레드가 시험 프로세스를 넘어뜨려 소스로 확인한다.
        """
        import inspect
        from aot.ai.services import mcp_bridge_service as m
        src = inspect.getsource(m.MCPBridgeService.get_server_process)
        self.assertIn('shell=True', src)
        self.assertIn('server_command,\n                    shell=True', src)

    def test_guest_cannot_register_mcp_server_once_it_saves(self):
        """크래시만 걷어 낸 상태(생성자에서 description 을 버림)를 흉내 낸다."""
        from aot.databases.models import MCPServer
        real = MCPServer

        def _no_description(**kw):
            kw.pop('description', None)
            return real(**kw)

        with mock.patch('aot.aot_flask.routes_ai_api.MCPServer', side_effect=_no_description):
            self._login('Guest')
            self.client.post('/api/ai/mcp/server/add',
                             json={'name': _PREFIX + 'Mcp', 'command': 'touch /tmp/x'})
        db.session.remove()
        self.assertIsNone(MCPServer.query.filter_by(name=_PREFIX + 'Mcp').first(),
                          'Guest stored an MCP server command')


class TestI2EditorSetsMcpServerCommand(_AIFixture):
    """I-2: MCP 서버 실행 명령을 만들고 바꾸는 것은 관리자만(2026-12-20 결정).

    저장된 명령은 셸로 실행된다(I-1 사실 시험) — 곧 호스트 셸이라 설정 편집
    (Editor)보다 넓다. 이미 저장된 서버는 그대로 쓰인다(보기·정지·삭제).
    """

    def _wipe(self):
        super()._wipe()
        from aot.databases.models import MCPServer
        MCPServer.query.filter(MCPServer.name.like(_PREFIX + '%')).delete(
            synchronize_session=False)
        db.session.commit()

    def test_editor_cannot_set_mcp_server_command(self):
        from aot.databases.models import MCPServer
        self._login('Editor')
        resp = self.client.post('/api/v1/mcp/servers',
                                json={'name': _PREFIX + 'EdMcp', 'command': 'touch /tmp/x'})
        self.assertEqual(resp.status_code, 403)
        db.session.remove()
        self.assertIsNone(MCPServer.query.filter_by(name=_PREFIX + 'EdMcp').first(),
                          'Editor stored an MCP server command')

    def _saved(self, command='python existing_server.py'):
        from aot.databases.models import MCPServer
        row = MCPServer(name=_PREFIX + 'Saved', command=command, scope='general',
                        is_activated=False)
        row.save()
        return row.unique_id

    def test_editor_cannot_change_a_saved_command(self):
        from aot.databases.models import MCPServer
        sid = self._saved()
        self._login('Editor')
        resp = self.client.put('/api/v1/mcp/servers/' + sid,
                               json={'command': 'touch /tmp/x'})
        self.assertEqual(resp.status_code, 403)
        db.session.remove()
        self.assertEqual(MCPServer.query.filter_by(unique_id=sid).first().command,
                         'python existing_server.py')

    def test_admin_still_creates_and_edits(self):
        from aot.databases.models import MCPServer
        self._login('Admin')
        resp = self.client.post('/api/v1/mcp/servers',
                                json={'name': _PREFIX + 'AdMcp', 'command': 'python a.py'})
        self.assertEqual(resp.status_code, 201)
        sid = resp.get_json()['unique_id']
        resp = self.client.put('/api/v1/mcp/servers/' + sid, json={'command': 'python b.py'})
        self.assertEqual(resp.status_code, 200)
        db.session.remove()
        self.assertEqual(MCPServer.query.filter_by(unique_id=sid).first().command, 'python b.py')

    def test_saved_entry_keeps_working_for_editor(self):
        """이미 저장된 서버는 그대로: Editor 가 목록·명령을 보고, 정지·삭제할 수 있다."""
        from aot.databases.models import MCPServer
        sid = self._saved()
        self._login('Editor')
        listed = self.client.get('/api/v1/mcp/servers').get_json()
        mine = [s for s in listed if s['unique_id'] == sid]
        self.assertEqual(mine[0]['command'], 'python existing_server.py')
        with mock.patch('aot.aot_flask.routes_mcp_api.MCPBridgeService') as bridge:
            bridge.stop_server.return_value = True
            resp = self.client.post('/api/v1/mcp/servers/%s/stop' % sid)
        self.assertNotEqual(resp.status_code, 403)
        resp = self.client.delete('/api/v1/mcp/servers/' + sid)
        self.assertEqual(resp.status_code, 200)
        db.session.remove()
        self.assertIsNone(MCPServer.query.filter_by(unique_id=sid).first())


class TestI3AllWriteGetsRefuseReadonlyKey(_Fixture):
    """I-3 닫음: H-1 수정으로 명부의 GET 엔드포인트 전부가 readonly 키에 403 이다."""

    def test_every_registered_write_get_refuses_readonly_key(self):
        from aot.aot_flask.app import _WRITES_ON_GET_ENDPOINTS
        headers = self._key_header('Editor', 'readonly')
        self._logout()
        seen = 0
        for rule in self.app.url_map.iter_rules():
            if rule.endpoint not in _WRITES_ON_GET_ENDPOINTS:
                continue
            url = rule.rule
            for arg in rule.arguments:
                url = url.replace('<{}>'.format(arg), 'x')
                for conv in ('string', 'int', 'path'):
                    url = url.replace('<{}:{}>'.format(conv, arg), '1' if conv == 'int' else 'x')
            with self.subTest(endpoint=rule.endpoint), \
                    mock.patch('aot.aot_flask.routes_general.restart_daemon'), \
                    mock.patch('aot.aot_flask.routes_general.reload_frontend'), \
                    mock.patch('aot.aot_flask.routes_general.DaemonControl'):
                resp = self.client.get(url, headers=headers)
                self.assertEqual(resp.status_code, 403, url)
                seen += 1
        self.assertEqual(seen, len(_WRITES_ON_GET_ENDPOINTS))


class TestI5DeviceConnectionSkipsScope(_ScopeFixture):
    """I-5: `POST /api/device/<id>/connection` 이 장치 탭 스코프를 묻지 않는다."""

    def setUp(self):
        super().setUp()
        from aot.databases.models import Input
        self.tab = _uuid()
        self.input_id = _uuid()
        db.session.add(Input(unique_id=self.input_id, name=_PREFIX + 'In',
                             device='BME280', interface='I2C',
                             i2c_location='0x76', i2c_bus=1, tab_id=self.tab,
                             is_activated=False))
        db.session.commit()
        from aot.databases.models.user_group import RESOURCE_TAB
        self._grant_to_other_group(RESOURCE_TAB, self.tab)

    def _wipe(self):
        super()._wipe()
        from aot.databases.models import Input
        Input.query.filter(Input.name.like(_PREFIX + '%')).delete(synchronize_session=False)
        db.session.commit()

    def test_out_of_group_editor_cannot_change_connection(self):
        from aot.databases.models import Input
        self._login('Editor')
        self.client.post('/api/device/{}/connection'.format(self.input_id),
                         json={'values': {'i2c_location': '0x77'}})
        db.session.remove()
        row = Input.query.filter_by(unique_id=self.input_id).first()
        self.assertEqual(row.i2c_location, '0x76', 'scoped device connection was changed')

    def test_in_group_editor_still_changes_connection(self):
        """허용 쪽: 그룹 안 Editor 는 바꾼다."""
        from aot.databases.models import Input, UserGroup, UserGroupMember
        group = UserGroup.query.filter_by(name=_PREFIX + 'Group').first()
        editor = db.session.get(User, self.users['Editor'][0])
        db.session.add(UserGroupMember(group_uuid=group.unique_id, user_uuid=editor.unique_id))
        db.session.commit()
        self._login('Editor')
        self.client.post('/api/device/{}/connection'.format(self.input_id),
                         json={'values': {'i2c_location': '0x77'}})
        db.session.remove()
        self.assertEqual(Input.query.filter_by(unique_id=self.input_id).first().i2c_location, '0x77')


class _FacilityFixture(_ScopeFixture):
    def setUp(self):
        super().setUp()
        from aot.databases.models import GeoFacility
        self.fac = _uuid()
        db.session.add(GeoFacility(unique_id=self.fac, name=_PREFIX + 'Fac',
                                   shape_uuid=_uuid(), geo_id=_uuid()))
        db.session.commit()
        from aot.databases.models.user_group import RESOURCE_GEO_FACILITY
        self._grant_to_other_group(RESOURCE_GEO_FACILITY, self.fac)

    def _wipe(self):
        super()._wipe()
        from aot.databases.models import GeoFacility
        from aot.databases.models.geo_facility_setpoint import GeoFacilitySetpoint
        ids = [f.unique_id for f in GeoFacility.query.filter(
            GeoFacility.name.like(_PREFIX + '%')).all()]
        if ids:
            GeoFacilitySetpoint.query.filter(
                GeoFacilitySetpoint.facility_uuid.in_(ids)).delete(synchronize_session=False)
        GeoFacility.query.filter(GeoFacility.name.like(_PREFIX + '%')).delete(
            synchronize_session=False)
        db.session.commit()


class TestI6FacilitySetpointsSkipScope(_FacilityFixture):
    """I-6: 시설 안전 한계(setpoints) 쓰기가 시설 스코프를 묻지 않는다.

    같은 파일의 제어 경로(api_facility_control 등)는 스코프를 묻는다.
    """

    def test_out_of_group_editor_cannot_write_setpoints(self):
        from aot.databases.models.geo_facility_setpoint import GeoFacilitySetpoint
        self._login('Editor')
        self.client.post('/api/aot/facility/{}/setpoints'.format(self.fac),
                         json={'temp_max_c': 45})
        db.session.remove()
        self.assertIsNone(GeoFacilitySetpoint.query.filter_by(facility_uuid=self.fac).first(),
                          'setpoints written on a scoped facility')

    def test_in_group_editor_still_writes_setpoints(self):
        """허용 쪽: 그룹 안 Editor 는 쓴다."""
        from aot.databases.models import UserGroup, UserGroupMember
        from aot.databases.models.geo_facility_setpoint import GeoFacilitySetpoint
        group = UserGroup.query.filter_by(name=_PREFIX + 'Group').first()
        editor = db.session.get(User, self.users['Editor'][0])
        db.session.add(UserGroupMember(group_uuid=group.unique_id, user_uuid=editor.unique_id))
        db.session.commit()
        self._login('Editor')
        self.client.post('/api/aot/facility/{}/setpoints'.format(self.fac),
                         json={'temp_max_c': 45})
        db.session.remove()
        self.assertIsNotNone(GeoFacilitySetpoint.query.filter_by(facility_uuid=self.fac).first())


class TestI9FacilityDeleteSkipsScope(_FacilityFixture):
    """I-9: 시설 편집·복제·삭제도 시설 스코프를 묻는다(2026-12-20 결정).

    탭에 대해 ops-archive 가 든 이유("탭을 지워서 안의 장치를 전원 공개로")가
    시설에도 그대로다. 그룹 안 Editor 는 그대로 한다.
    """

    def test_out_of_group_editor_cannot_delete_facility(self):
        from aot.databases.models import GeoFacility
        self._login('Editor')
        resp = self.client.delete('/api/geo/facility/{}'.format(self.fac),
                                  json={'confirm_name': _PREFIX + 'Fac'})
        self.assertEqual(resp.status_code, 403)
        db.session.remove()
        self.assertIsNotNone(GeoFacility.query.filter_by(unique_id=self.fac).first(),
                             'scoped facility was deleted')

    def test_out_of_group_editor_cannot_edit_or_clone_facility(self):
        from aot.databases.models import GeoFacility
        self._login('Editor')
        with mock.patch('aot.aot_flask.geo.FacilityManager') as fm:
            for method, url, body in (
                    ('patch', '/api/geo/facility/{}'.format(self.fac),
                     {'section': 'spec', 'data': {}}),
                    ('post', '/api/geo/facility/{}/clone'.format(self.fac), {}),
                    ('post', '/api/geo/facility', {'facility_uuid': self.fac})):
                resp = getattr(self.client, method)(url, json=body)
                self.assertEqual(resp.status_code, 403, url)
            self.assertFalse(fm.save_section.called or fm.clone_facility.called
                             or fm.save_facility.called)
        db.session.remove()
        self.assertIsNotNone(GeoFacility.query.filter_by(unique_id=self.fac).first())

    def _join_group(self, role='Editor'):
        from aot.databases.models import UserGroup, UserGroupMember
        group = UserGroup.query.filter_by(name=_PREFIX + 'Group').first()
        user = db.session.get(User, self.users[role][0])
        db.session.add(UserGroupMember(group_uuid=group.unique_id, user_uuid=user.unique_id))
        db.session.commit()

    def test_in_group_editor_still_deletes_facility(self):
        from aot.databases.models import GeoFacility
        self._join_group()
        self._login('Editor')
        resp = self.client.delete('/api/geo/facility/{}'.format(self.fac),
                                  json={'confirm_name': _PREFIX + 'Fac'})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        db.session.remove()
        self.assertIsNone(GeoFacility.query.filter_by(unique_id=self.fac).first())

    def test_in_group_editor_still_reaches_edit_and_clone(self):
        self._join_group()
        self._login('Editor')
        with mock.patch('aot.aot_flask.geo.FacilityManager') as fm:
            fm.save_section.return_value = ({'ok': True}, None)
            fm.clone_facility.return_value = ({'ok': True}, None)
            self.client.patch('/api/geo/facility/{}'.format(self.fac),
                              json={'section': 'spec', 'data': {}})
            self.client.post('/api/geo/facility/{}/clone'.format(self.fac), json={})
            self.assertTrue(fm.save_section.called)
            self.assertTrue(fm.clone_facility.called)


class TestI7BindingSkipsDeviceScope(_ScopeFixture):
    """I-7: 장치 바인딩 종료(`DELETE /api/geo/binding/<uid>`)가 장치 탭 스코프를 묻지 않는다.

    같은 파일의 `/device/location` 은 묻는다(check_scope_gates.py 의 면제를 걷었다).
    """

    def setUp(self):
        super().setUp()
        from aot.databases.models.geo_binding import GeoBinding
        self.tab = _uuid()
        out = db.session.get(Output, None) if False else Output.query.filter_by(
            unique_id=self.output_id).first()
        out.tab_id = self.tab
        self.binding = _uuid()
        db.session.add(GeoBinding(unique_id=self.binding, spatial_kind='shape',
                                  spatial_id=_uuid(), role='actuator',
                                  device_kind='output', device_id=self.output_id))
        db.session.commit()
        from aot.databases.models.user_group import RESOURCE_TAB
        self._grant_to_other_group(RESOURCE_TAB, self.tab)

    def _wipe(self):
        super()._wipe()
        from aot.databases.models.geo_binding import GeoBinding
        if hasattr(self, 'binding'):
            GeoBinding.query.filter_by(unique_id=self.binding).delete(synchronize_session=False)
            db.session.commit()

    def test_out_of_group_editor_cannot_unbind(self):
        from aot.databases.models.geo_binding import GeoBinding
        self._login('Editor')
        self.client.delete('/api/geo/binding/{}'.format(self.binding))
        db.session.remove()
        row = GeoBinding.query.filter_by(unique_id=self.binding).first()
        self.assertIsNone(row.valid_to, 'binding of a scoped device was ended')

    def test_out_of_group_editor_cannot_bind_scoped_device(self):
        from aot.databases.models.geo_binding import GeoBinding
        self._login('Editor')
        resp = self.client.post('/api/geo/binding',
                                json={'spatial_kind': 'facility', 'spatial_id': _uuid(),
                                      'role': 'actuator', 'device_id': self.output_id})
        self.assertEqual(resp.status_code, 403, resp.get_data(as_text=True)[:200])
        db.session.remove()
        self.assertEqual(GeoBinding.query.filter_by(device_id=self.output_id).count(), 1)

    def test_in_group_editor_still_unbinds(self):
        """허용 쪽: 그룹 안 Editor 는 바인딩을 끝낸다."""
        from aot.databases.models import UserGroup, UserGroupMember
        from aot.databases.models.geo_binding import GeoBinding
        group = UserGroup.query.filter_by(name=_PREFIX + 'Group').first()
        editor = db.session.get(User, self.users['Editor'][0])
        db.session.add(UserGroupMember(group_uuid=group.unique_id, user_uuid=editor.unique_id))
        db.session.commit()
        self._login('Editor')
        self.client.delete('/api/geo/binding/{}'.format(self.binding))
        db.session.remove()
        self.assertIsNotNone(GeoBinding.query.filter_by(unique_id=self.binding).first().valid_to)


class TestI8GuestEditsModelAssets(_Fixture):
    """I-8: 3D 모형 자산 수정·삭제·시설 부착이 로그인만 본다(소유자 검사도 없다)."""

    def setUp(self):
        super().setUp()
        from aot.databases.models import GeoModelAsset
        self.asset = _uuid()
        db.session.add(GeoModelAsset(unique_id=self.asset, name=_PREFIX + 'Asset',
                                     owner_user_id=self.users['Admin'][0]))
        db.session.commit()

    def _wipe(self):
        super()._wipe()
        from aot.databases.models import GeoModelAsset
        GeoModelAsset.query.filter(GeoModelAsset.name.like(_PREFIX + '%')).delete(
            synchronize_session=False)
        db.session.commit()

    def test_guest_cannot_edit_asset(self):
        from aot.databases.models import GeoModelAsset
        self._login('Guest')
        self.client.put('/api/geo/model_assets/{}'.format(self.asset),
                        json={'name': _PREFIX + 'Renamed'})
        db.session.remove()
        self.assertEqual(GeoModelAsset.query.filter_by(unique_id=self.asset).first().name,
                         _PREFIX + 'Asset')

    def test_guest_cannot_delete_asset(self):
        from aot.databases.models import GeoModelAsset
        self._login('Guest')
        self.client.delete('/api/geo/model_assets/{}'.format(self.asset))
        db.session.remove()
        self.assertIsNotNone(GeoModelAsset.query.filter_by(unique_id=self.asset).first())

    def test_editor_still_edits_asset(self):
        """허용 쪽: edit_settings 가 있는 Editor 는 고친다."""
        from aot.databases.models import GeoModelAsset
        self._login('Editor')
        self.client.put('/api/geo/model_assets/{}'.format(self.asset),
                        json={'name': _PREFIX + 'Renamed'})
        db.session.remove()
        self.assertEqual(GeoModelAsset.query.filter_by(unique_id=self.asset).first().name,
                         _PREFIX + 'Renamed')


class TestI11toI14GuestSmallWrites(_AIFixture):
    """I-11..I-14: Guest 가 로그인만으로 하는 쓰기."""

    def _wipe(self):
        super()._wipe()
        from aot.databases.models import AIAdvice, OrchTask
        AIAdvice.query.filter(AIAdvice.title.like(_PREFIX + '%')).delete(
            synchronize_session=False) if hasattr(AIAdvice, 'title') else None
        OrchTask.query.filter(OrchTask.task_type == _PREFIX).delete(synchronize_session=False)
        db.session.commit()

    def test_guest_cannot_approve_learned_term(self):
        from aot.databases.models.ai_domain_glossary import AIDomainGlossary
        row = AIDomainGlossary(term=_PREFIX + 'learned', definition='old',
                               category='term_alias', source='auto',
                               status='pending', is_active=True)
        db.session.add(row)
        db.session.commit()
        tid = row.id
        db.session.remove()
        self._login('Guest')
        self.client.post('/api/v1/ai/knowledge/approve',
                         json={'term_id': tid, 'status': 'approved', 'definition': 'new'})
        db.session.remove()
        self.assertEqual(db.session.get(AIDomainGlossary, tid).status, 'pending')

    def test_editor_still_approves_learned_term(self):
        """허용 쪽: edit_settings 가 있는 Editor 는 승인한다."""
        from aot.databases.models.ai_domain_glossary import AIDomainGlossary
        row = AIDomainGlossary(term=_PREFIX + 'learned2', definition='old',
                               category='term_alias', source='auto',
                               status='pending', is_active=True)
        db.session.add(row)
        db.session.commit()
        tid = row.id
        db.session.remove()
        self._login('Editor')
        self.client.post('/api/v1/ai/knowledge/approve',
                         json={'term_id': tid, 'status': 'approved'})
        db.session.remove()
        self.assertEqual(db.session.get(AIDomainGlossary, tid).status, 'approved')

    @pytest.mark.xfail(strict=True, reason='I-12: Guest triggers an LLM snapshot run')
    def test_guest_cannot_generate_snapshot(self):
        with mock.patch('aot.aot_flask.routes_ai_api.AISummaryService.generate_system_summary',
                        return_value=None) as gen:
            self._login('Guest')
            self.client.post('/api/v1/ai/snapshot/generate', json={})
            self.assertFalse(gen.called, 'Guest started an LLM snapshot')

    @pytest.mark.xfail(strict=True, reason='I-13: Guest creates orchestration rows')
    def test_guest_cannot_create_orch_task(self):
        from aot.databases.models import OrchTask
        self._login('Guest')
        self.client.post('/api/orch/tasks', json={'task_type': _PREFIX})
        db.session.remove()
        self.assertIsNone(OrchTask.query.filter_by(task_type=_PREFIX).first())

    @pytest.mark.xfail(strict=True, reason='I-14: Guest adds an operator note to AI memory')
    def test_guest_cannot_add_operator_note(self):
        with mock.patch('aot.ai.services.ai_memory_manager.AIMemoryManager.buffer_memory') as buf:
            self._login('Guest')
            self.client.post('/widget/advice/learn', json={'note_text': 'x'})
            self.assertFalse(buf.called, 'Guest wrote to AI memory')


class TestI15GuestReadsInstallLogs(_Fixture):
    """I-15: Guest 가 의존성 설치 로그를 읽는다(정보 노출, 낮음)."""

    @pytest.mark.xfail(strict=True, reason='I-15: Guest reads the dependency install log')
    def test_guest_cannot_read_dependency_log(self):
        import tempfile
        with tempfile.NamedTemporaryFile('w', suffix='.log', delete=False) as fh:
            fh.write('audit-secret-line\n')
            path = fh.name
        with mock.patch('aot.aot_flask.routes_admin.DEPENDENCY_LOG_FILE', path):
            self._login('Guest')
            resp = self.client.get('/admin/dependency_status')
        self.assertNotIn('audit-secret-line', resp.get_data(as_text=True))


class TestI16PasswordResetThrottle(_Fixture):
    """I-16: 비밀번호 재설정 요청 30분 제한이 걸리지 않는다.

    `password_reset_last_request` 를 아무도 쓰지 않아, 익명 요청마다 대기 중인
    재설정 코드가 새 코드로 바뀐다(남의 재설정을 계속 무효로 만들 수 있다).
    """

    @pytest.mark.xfail(strict=True, reason='I-16: second anonymous reset request within 30 min replaces the code')
    def test_second_request_within_30_minutes_is_throttled(self):
        name = (_PREFIX + 'Admin').lower()
        self._logout()
        form = {'username': name, 'reset_method': 'email', 'submit': 'Submit'}
        self.client.post('/forgot_password', data=form)
        db.session.remove()
        first = db.session.get(User, self.users['Admin'][0]).password_reset_code
        self.client.post('/forgot_password', data=form)
        db.session.remove()
        second = db.session.get(User, self.users['Admin'][0]).password_reset_code
        self.assertIsNotNone(first)
        self.assertEqual(first, second, 'a second request replaced the pending reset code')


# ======================================================================
# 2차 — MCP 쓰기 도구. 경로 표기:
#   [ext]  외부 MCP 실행층 `tool_execution._execute_tool(transport='mcp_http')`.
#          HTTP(`/mcp` tools/call)·stdio·REST 세 갈래가 모두 이 함수를 같은 role·
#          scope_user_uuid 로 부른다(aot_mcp_server.py:657, :316, :826).
#   [http] 실제 HTTP 라운드트립(waitress 대신 test_client) — 위 [ext] 가 정말
#          그 경로인지 한 번 확인한다.
#   [appr] 승인 경로 `mcp_safety_gate.approve` → `execute_approved`.
#   [inapp] 인앱 채팅 `AIActionService.execute_action` → in_app_tools → execute_for_agent.
# ======================================================================
class _McpFixture(_ScopeFixture):
    _AGENT = 'user:permaudit-mcp'

    def setUp(self):
        super().setUp()
        from aot.databases.models import Output
        from aot.databases.models.user_group import RESOURCE_TAB
        self.tab = _uuid()
        out = Output.query.filter_by(unique_id=self.output_id).first()
        out.tab_id = self.tab
        db.session.commit()
        self._grant_to_other_group(RESOURCE_TAB, self.tab)

    def _wipe(self):
        super()._wipe()
        from aot.databases.models import MCPAuditLog, MCPConfirmation
        MCPAuditLog.query.filter(MCPAuditLog.agent_id == self._AGENT).delete(
            synchronize_session=False)
        MCPConfirmation.query.filter(MCPConfirmation.agent_id == self._AGENT).delete(
            synchronize_session=False)
        db.session.commit()

    def _user(self, role):
        db.session.remove()
        return db.session.get(User, self.users[role][0])

    def _role(self, role, readonly=False):
        import types
        from aot.tools import mcp_auth
        key = types.SimpleNamespace(is_readonly=True, name='ro', unique_id='ro-key') \
            if readonly else None
        return mcp_auth._role_for(self._user(role), key)

    def _call(self, tool, args, role_name, readonly=False):
        """[ext] 외부 MCP 실행층."""
        from aot.tools import tool_execution as te
        role = self._role(role_name, readonly)
        self._clear_scope_cache()
        out = te._execute_tool(self.app, tool, dict(args), agent_id=self._AGENT,
                               role=role, scope_user_uuid=role.user_id,
                               transport='mcp_http')
        return json.loads(out[0]['text'])

    def _clear_scope_cache(self):
        from flask import g
        for name in ('_aot_scope_cache', '_login_user'):
            if hasattr(g, name):
                delattr(g, name)


_CONTROL_AND_CONFIG = (
    ('operate_device', lambda s: {'device_id': s.output_id, 'state': 'on'}),
    ('set_output_state', lambda s: {'output_id': s.output_id, 'state': 'on', 'duration': 5}),
    ('modify_output', lambda s: {'output_id': s.output_id, 'name': 'x'}),
    ('delete_output', lambda s: {'output_id': s.output_id}),
    ('create_output', lambda s: {'name': 'x', 'output_type': 'GPIO'}),
    ('create_function', lambda s: {'name': 'x', 'function_type': 'conditional'}),
)


class TestMcpWriteToolsRefuseWithoutPermission(_McpFixture):
    """제어·설정 도구를 (a) 읽기 전용 키 (b) 권한 없는 역할 (c) 그룹 밖 사용자로 [ext].

    통과 시험 — 지금 막혀 있다는 것을 고정한다. 실행 함수가 한 번도 불리지 않는다.
    """

    def _assert_refused(self, body, code):
        self.assertEqual(body.get('status'), 'refused', body)
        self.assertEqual(body.get('reason_code'), code, body)

    def test_a_readonly_key_is_refused(self):
        from aot.tools import tool_execution as te
        with mock.patch.object(te, '_dispatch_virtual_tool') as run, \
                mock.patch('aot.tools.aot_native_tool_engine.AoTNativeToolEngine.execute') as native:
            for tool, args in _CONTROL_AND_CONFIG:
                with self.subTest(tool=tool):
                    self._assert_refused(self._call(tool, args(self), 'Editor', readonly=True),
                                         'insufficient_role')
            run.assert_not_called()
            native.assert_not_called()

    def test_b_role_without_permission_is_refused(self):
        from aot.tools import tool_execution as te
        with mock.patch.object(te, '_dispatch_virtual_tool') as run:
            for role in ('Monitor', 'Guest', 'Kiosk'):
                for tool, args in _CONTROL_AND_CONFIG:
                    with self.subTest(role=role, tool=tool):
                        self._assert_refused(self._call(tool, args(self), role),
                                             'insufficient_role')
            run.assert_not_called()

    def test_c_out_of_group_editor_is_refused_on_the_device(self):
        from aot.tools import tool_execution as te
        with mock.patch.object(te, '_dispatch_virtual_tool') as run:
            for tool, args in _CONTROL_AND_CONFIG[:4]:
                with self.subTest(tool=tool):
                    body = self._call(tool, args(self), 'Editor')
                    self.assertEqual(body.get('status'), 'refused', body)
                    self.assertIn('scope', body.get('reason_code', ''), body)
            run.assert_not_called()

    def test_domain_tool_carries_the_same_refusal(self):
        """외부 표면은 도메인 도구(control·configure)다 — 같은 거부가 실린다."""
        body = self._call('control', {'op': 'device_set', 'target': self.output_id,
                                      'state': 'on'}, 'Editor', readonly=True)
        self.assertEqual(body.get('reason_code'), 'insufficient_role', body)
        body = self._call('control', {'op': 'device_set', 'target': self.output_id,
                                      'state': 'on'}, 'Monitor')
        self.assertEqual(body.get('reason_code'), 'insufficient_role', body)


class TestMcpHttpRoundTrip(_McpFixture):
    """[http] 읽기 전용 키로 `/mcp` tools/call — [ext] 와 같은 거부."""

    def _http(self):
        import sys
        import types
        captured = {}
        fake = types.ModuleType('waitress')
        fake.serve = lambda app, **kw: captured.setdefault('app', app)
        with mock.patch.dict(sys.modules, {'waitress': fake}):
            from aot import aot_mcp_server as srv
            srv._run_http_server(self.app, port=0)
        return captured['app'].test_client()

    def test_readonly_key_control_over_http_is_refused(self):
        from aot.tools import tool_execution as te
        hdr = self._key_header('Editor', 'readonly')
        client = self._http()
        with mock.patch.object(te, '_dispatch_virtual_tool') as run:
            resp = client.post('/mcp', headers=dict(hdr, Accept='application/json, text/event-stream'),
                               json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                     'params': {'name': 'operate_device',
                                                'arguments': {'device_id': self.output_id,
                                                              'state': 'on'}}})
            run.assert_not_called()
        text = resp.get_data(as_text=True)
        self.assertIn('insufficient_role', text, text[:400])


class _PlotScopeFixture(_McpFixture):
    """그룹 밖 Editor 와, Admin 만 속한 그룹에 부여된 지도 위의 구획 하나."""

    def setUp(self):
        super().setUp()
        import datetime as _dt
        from aot.databases.models.geo_plot import GeoPlot
        from aot.databases.models.user_group import RESOURCE_GEO_MAP
        self.map = _uuid()
        self.plot = _uuid()
        ring = [[127.0, 35.0], [127.001, 35.0], [127.001, 35.001], [127.0, 35.001], [127.0, 35.0]]
        db.session.add(GeoPlot(unique_id=self.plot, geo_id=self.map, subject='x',
                               name=_PREFIX + 'Plot', started_on=_dt.date(2026, 12, 1),
                               feature={'type': 'Feature', 'properties': {},
                                        'geometry': {'type': 'Polygon', 'coordinates': [ring]}}))
        db.session.commit()
        self._grant_to_other_group(RESOURCE_GEO_MAP, self.map)

    def _wipe(self):
        super()._wipe()
        from aot.databases.models.geo_plot import GeoPlot
        GeoPlot.query.filter(GeoPlot.name.like(_PREFIX + '%')).delete(synchronize_session=False)
        db.session.commit()

    def _pending(self, tool, args):
        import datetime as _dt
        from aot.databases.models import MCPConfirmation
        row = MCPConfirmation(expires_at=_dt.datetime.utcnow() + _dt.timedelta(seconds=300),
                              tool_name=tool, params_json=json.dumps(args),
                              agent_id=self._AGENT, status='pending')
        row.save()
        return row.unique_id

    def _name(self):
        from aot.databases.models.geo_plot import GeoPlot
        db.session.remove()
        row = GeoPlot.query.filter_by(unique_id=self.plot).first()
        return row.name if row else None

    def _join_group(self, role='Editor'):
        from aot.databases.models import UserGroup, UserGroupMember
        group = UserGroup.query.filter_by(name=_PREFIX + 'Group').first()
        user = db.session.get(User, self.users[role][0])
        db.session.add(UserGroupMember(group_uuid=group.unique_id, user_uuid=user.unique_id))
        db.session.commit()


class TestMcpPlotWritesSkipGroupScope(_PlotScopeFixture):
    """MCP-A: 구획 쓰기도 그룹 스코프를 본다(2026-12-20 결정).

    구획은 담은 시설(`facility_uuid`), 없으면 지도(`geo_id`)로 판정한다
    (`scope.plot_resources`) — 앞 판정(`resources_of_uuid`)·쓰기 시점
    (`write_scope._row_refs` + `plot_io._scope_guard`)·웹(`_require_edit`)이
    같은 함수를 쓴다.
    """

    def test_plot_resolves_to_its_map_or_facility(self):
        from aot.aot_flask.access import scope
        from aot.databases.models.geo_plot import GeoPlot
        self.assertEqual(scope.resources_of_uuid(self.plot), [('geo_map', self.map)])
        fac = _uuid()
        self.assertEqual(scope.plot_resources(GeoPlot(geo_id=self.map, facility_uuid=fac)),
                         [('geo_facility', fac)])

    def test_out_of_group_editor_cannot_modify_plot(self):
        from aot.tools import mcp_safety_gate as gate
        cid = self._pending('modify_plot', {'plot_id': self.plot, 'name': _PREFIX + 'Renamed'})
        editor_uuid = self._user('Editor').unique_id
        role = self._role('Editor')
        res = gate.approve(cid, user_id=editor_uuid)
        self.assertEqual(res.get('reason_code'), 'group_scope_denied')
        out = gate.execute_approved(cid, role=role)
        self.assertEqual(self._name(), _PREFIX + 'Plot',
                         'plot on a scoped map was renamed: %r' % (out,))

    def test_out_of_group_editor_refused_at_the_external_surface(self):
        for tool, args in (('modify_plot', {'plot_id': self.plot, 'name': 'x'}),
                           ('end_plot', {'plot_id': self.plot}),
                           ('delete_plot', {'plot_id': self.plot})):
            out = self._call(tool, args, 'Editor')
            self.assertNotEqual(out.get('status'), 'success', tool)
        self.assertEqual(self._name(), _PREFIX + 'Plot')

    def test_write_time_boundary_refuses_a_bound_out_of_group_editor(self):
        """앞 판정을 건너뛰어도 `plot_io` 가 행을 쥔 자리에서 막는다."""
        from aot.aot_flask.access import write_scope
        from aot.aot_flask.geo import plot_io
        editor = self._user('Editor')
        with self.assertRaises(write_scope.WriteScopeDenied):
            with write_scope.acting_as(editor.unique_id, tool='modify_plot'):
                plot_io.save_plot({'unique_id': self.plot, 'name': _PREFIX + 'Renamed'})
        db.session.rollback()
        self.assertEqual(self._name(), _PREFIX + 'Plot')

    def test_in_group_editor_still_modifies_plot(self):
        from aot.tools import mcp_safety_gate as gate
        self._join_group()
        cid = self._pending('modify_plot', {'plot_id': self.plot, 'name': _PREFIX + 'Renamed'})
        res = gate.approve(cid, user_id=self._user('Editor').unique_id)
        self.assertNotEqual(res.get('reason_code'), 'group_scope_denied', res)
        gate.execute_approved(cid, role=self._role('Editor'))
        self.assertEqual(self._name(), _PREFIX + 'Renamed')

    def test_web_out_of_group_editor_cannot_edit_or_delete_plot(self):
        self._login('Editor')
        resp = self.client.post('/api/geo/plot',
                                json={'unique_id': self.plot, 'name': _PREFIX + 'Renamed'})
        self.assertEqual(resp.status_code, 403)
        for method, url in (('post', '/api/geo/plot/%s/end' % self.plot),
                            ('post', '/api/geo/plot/%s/copy' % self.plot),
                            ('delete', '/api/geo/plot/%s' % self.plot)):
            resp = getattr(self.client, method)(url, json={})
            self.assertEqual(resp.status_code, 403, url)
        self.assertEqual(self._name(), _PREFIX + 'Plot')

    def test_web_in_group_editor_still_edits_and_deletes_plot(self):
        self._join_group()
        self._login('Editor')
        resp = self.client.post('/api/geo/plot',
                                json={'unique_id': self.plot, 'name': _PREFIX + 'Renamed'})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(self._name(), _PREFIX + 'Renamed')
        resp = self.client.delete('/api/geo/plot/%s' % self.plot)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertIsNone(self._name())

    def test_unscoped_map_is_untouched(self):
        """grant 가 없는 지도의 구획은 누구나(그룹 밖 Editor 포함) 고친다."""
        from aot.databases.models import GroupGrant
        GroupGrant.query.delete(synchronize_session=False)
        db.session.commit()
        self._login('Editor')
        resp = self.client.post('/api/geo/plot',
                                json={'unique_id': self.plot, 'name': _PREFIX + 'Free'})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(self._name(), _PREFIX + 'Free')


class TestInAppDomainToolRole(_McpFixture):
    """MCP-B [inapp]: 승인 없는 쓰기를 도메인 도구로 부르면 요청자 역할을 보지 않는다.

    `_requester_denial` 은 도구 이름이 `write_tools()` 에 있을 때만 역할을 본다.
    도메인 이름(record·control…)은 거기 없고, 안쪽 실행은 aot-system(Editor)
    역할로 돈다. 그룹 스코프는 요청자로 본다.
    """

    def setUp(self):
        super().setUp()
        from aot.databases.models import Misc
        misc = Misc.query.first()
        if misc is not None and hasattr(misc, 'ai_enabled'):
            misc.ai_enabled = True
        db.session.commit()

    def _wipe(self):
        super()._wipe()
        from aot.databases.models import Notes
        Notes.query.filter(Notes.note.like(_PREFIX + '%')).delete(synchronize_session=False)
        db.session.commit()

    def _run_as(self, role, params):
        import flask_login
        from aot.ai.services.ai_action_service import AIActionService
        self._clear_scope_cache()
        user = self._user(role)
        with self.app.test_request_context():
            flask_login.login_user(user)
            return AIActionService.execute_action('virtual_tool_call', 'system_internal', params)

    def test_control_direct_tool_refuses_monitor(self):
        """대조(통과): 같은 쓰기를 도구 이름으로 부르면 Monitor 는 거부된다."""
        from aot.databases.models import Notes
        res = self._run_as('Monitor', {'tool_name': 'create_note',
                                       'arguments': {'note': _PREFIX + ' direct', 'name': 'x'}})
        self.assertEqual(res.get('reason_code'), 'insufficient_role', res)
        db.session.remove()
        self.assertEqual(Notes.query.filter(Notes.note.like(_PREFIX + '%')).count(), 0)

    def test_monitor_cannot_write_note_via_domain_tool(self):
        from aot.databases.models import Notes
        self._run_as('Monitor', {'tool_name': 'record',
                                 'arguments': {'op': 'note', 'text': _PREFIX + ' via domain',
                                               'title': 'x'}})
        db.session.remove()
        self.assertEqual(Notes.query.filter(Notes.note.like(_PREFIX + '%')).count(), 0,
                         'Monitor wrote a note through the domain tool')


_DOMAIN_FREE_WRITES = (
    ('record', {'op': 'knowledge_shelve', 'text': 'x', 'tags': 't'}, 'knowledge_shelve'),
    ('record', {'op': 'schedule_add', 'at': '2026-12-25 09:00', 'text': 'x'}, 'add_schedule'),
    ('record', {'op': 'alias_add', 'target': 'x', 'alias': 'y'}, 'add_target_alias'),
    ('cultivate', {'op': 'program_create', 'name': 'x', 'subject': 'y', 'source_note': 'z'}, 'create_program'),
    ('configure', {'op': 'ai_agent_create', 'name': 'x', 'entry_id': 'y'}, 'create_ai_agent'),
    ('configure', {'op': 'gis_input_create', 'layer_type': 'x'}, 'create_gis_input'),
)


class TestInAppDomainToolRoleSiblings(TestInAppDomainToolRole):
    """MCP-B 형제: 승인 없는 다른 도메인 쓰기도 Monitor 가 처리기까지 간다.

    처리기(`tool_execution._dispatch_virtual_tool`)를 가짜로 두고 불렸는지 본다.
    """

    def test_control_direct_tool_refuses_monitor(self):
        pass                             # 부모 대조 시험 — 여기서 다시 돌리지 않는다

    def test_monitor_cannot_write_note_via_domain_tool(self):
        pass

    def test_monitor_cannot_reach_any_approval_free_domain_write(self):
        from aot.tools import tool_execution as te
        reached = []
        for tool, args, inner in _DOMAIN_FREE_WRITES:
            with mock.patch.object(te, '_dispatch_virtual_tool',
                                   return_value={'status': 'success'}) as run:
                self._run_as('Monitor', {'tool_name': tool, 'arguments': dict(args)})
                if any(c.args and c.args[0] == inner for c in run.call_args_list):
                    reached.append(inner)
        self.assertEqual(reached, [], 'Monitor reached handlers: %s' % reached)

    def test_editor_still_reaches_them(self):
        """허용 쪽: Editor 는 그대로 처리기까지 간다."""
        from aot.tools import tool_execution as te
        missed = []
        for tool, args, inner in _DOMAIN_FREE_WRITES[:2]:
            with mock.patch.object(te, '_dispatch_virtual_tool',
                                   return_value={'status': 'success'}) as run:
                self._run_as('Editor', {'tool_name': tool, 'arguments': dict(args)})
                if not any(c.args and c.args[0] == inner for c in run.call_args_list):
                    missed.append(inner)
        self.assertEqual(missed, [])


if __name__ == '__main__':
    unittest.main()


# ======================================================================
# 3차(2026-12-20) — #907 이 남긴 경로: 만들기·작업 경로 삭제·분할 적용, 시설
# 나머지 쓰기와 지도 위 시설 만들기
# ======================================================================
_RING = [[127.0, 35.0], [127.001, 35.0], [127.001, 35.001], [127.0, 35.001], [127.0, 35.0]]


def _plot_body(map_uuid, name):
    return {'map_uuid': map_uuid, 'name': name, 'subject': 'x', 'started_on': '2026-12-01',
            'feature': {'type': 'Feature', 'properties': {},
                        'geometry': {'type': 'Polygon', 'coordinates': [_RING]}}}


class TestPlotCreateAndPathScope(_PlotScopeFixture):
    """구획 만들기·분할 적용·작업 경로 삭제도 같은 그룹 스코프를 본다.

    만들기는 **저장될 자리**(시설, 없으면 지도 — 편집과 같은 `plot_resources`)를
    본다. 웹 라우트는 로그인한 사람으로 묶고 `plot_io.save_plot` 이 판정한다.
    """

    def _count(self, name):
        from aot.databases.models.geo_plot import GeoPlot
        db.session.remove()
        return GeoPlot.query.filter_by(name=name).count()

    def test_out_of_group_editor_cannot_create_on_scoped_map(self):
        self._login('Editor')
        resp = self.client.post('/api/geo/plot', json=_plot_body(self.map, _PREFIX + 'New'))
        self.assertEqual(resp.status_code, 403, resp.get_json())
        self.assertEqual(resp.get_json().get('reason_code'), 'group_scope')
        self.assertEqual(self._count(_PREFIX + 'New'), 0)

    def test_in_group_editor_creates_on_scoped_map(self):
        self._join_group()
        self._login('Editor')
        resp = self.client.post('/api/geo/plot', json=_plot_body(self.map, _PREFIX + 'New'))
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(self._count(_PREFIX + 'New'), 1)

    def test_anyone_creates_on_unscoped_map(self):
        self._login('Editor')
        resp = self.client.post('/api/geo/plot', json=_plot_body(_uuid(), _PREFIX + 'Free'))
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(self._count(_PREFIX + 'Free'), 1)

    def test_bound_out_of_group_editor_cannot_create_through_plot_io(self):
        """AI·MCP 처럼 묶인 호출도 `save_plot` 이 만들기 전에 막는다."""
        from aot.aot_flask.access import write_scope
        from aot.aot_flask.geo import plot_io
        with self.assertRaises(write_scope.WriteScopeDenied):
            with write_scope.acting_as(self._user('Editor').unique_id, tool='create_plot'):
                plot_io.save_plot(_plot_body(self.map, _PREFIX + 'New'))
        db.session.rollback()
        self.assertEqual(self._count(_PREFIX + 'New'), 0)

    def test_target_facility_is_checked(self):
        """시설에 넣는 저장은 그 시설로 판정한다."""
        from aot.aot_flask.access import write_scope
        from aot.aot_flask.geo import plot_io
        from aot.databases.models.user_group import RESOURCE_GEO_FACILITY
        fac = _uuid()
        self._grant_to_other_group(RESOURCE_GEO_FACILITY, fac)
        with self.assertRaises(write_scope.WriteScopeDenied):
            with write_scope.acting_as(self._user('Editor').unique_id, tool='create_plot'):
                plot_io._scope_target_guard(fac, _uuid())
        with write_scope.acting_as(self._user('Editor').unique_id, tool='create_plot'):
            plot_io._scope_target_guard(None, _uuid())       # unscoped map: no refusal

    def _split_stub(self):
        shape = mock.Mock(geo_id=self.map, unique_id=_uuid())
        strips = [{'index': i, 'geometry': {'type': 'Polygon', 'coordinates': [_RING]}}
                  for i in (1, 2)]
        return mock.patch.multiple('aot.aot_flask.routes_geo_plot',
                                   split_args_from=mock.Mock(return_value=({}, None)),
                                   compute_split=mock.Mock(return_value=((strips, {}, shape), None)))

    def test_out_of_group_editor_cannot_split_on_scoped_map(self):
        self._login('Editor')
        with self._split_stub():
            resp = self.client.post('/api/geo/plot/split-apply',
                                    json={'subject': 'x', 'name': _PREFIX + 'Strip',
                                          'started_on': '2026-12-01'})
        self.assertEqual(resp.status_code, 403, resp.get_json())
        from aot.databases.models.geo_plot import GeoPlot
        db.session.remove()
        self.assertEqual(GeoPlot.query.filter(GeoPlot.name.like(_PREFIX + 'Strip%')).count(), 0)

    def test_in_group_editor_splits_on_scoped_map(self):
        self._join_group()
        self._login('Editor')
        with self._split_stub():
            resp = self.client.post('/api/geo/plot/split-apply',
                                    json={'subject': 'x', 'name': _PREFIX + 'Strip',
                                          'started_on': '2026-12-01'})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(len(resp.get_json()['created']), 2, resp.get_json())

    def _add_path(self):
        from aot.databases.models.geo_field_path import GeoFieldPath
        row = GeoFieldPath(plot_uuid=self.plot, name=_PREFIX + 'Path', params={},
                           geometry_hash='x')
        db.session.add(row)
        db.session.commit()
        self.addCleanup(self._drop_paths)
        return row.unique_id

    def _drop_paths(self):
        from aot.databases.models.geo_field_path import GeoFieldPath
        GeoFieldPath.query.filter(GeoFieldPath.name.like(_PREFIX + '%')).delete(
            synchronize_session=False)
        db.session.commit()

    def _path_left(self, path_uuid):
        from aot.databases.models.geo_field_path import GeoFieldPath
        db.session.remove()
        return GeoFieldPath.query.filter_by(unique_id=path_uuid).first() is not None

    def test_out_of_group_editor_cannot_delete_work_path(self):
        path = self._add_path()
        self._login('Editor')
        resp = self.client.delete('/api/geo/work-path/%s' % path)
        self.assertEqual(resp.status_code, 403, resp.get_json())
        self.assertTrue(self._path_left(path))

    def test_in_group_editor_deletes_work_path(self):
        path = self._add_path()
        self._join_group()
        self._login('Editor')
        resp = self.client.delete('/api/geo/work-path/%s' % path)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertFalse(self._path_left(path))

    def test_unknown_work_path_is_still_404(self):
        self._login('Editor')
        self.assertEqual(self.client.delete('/api/geo/work-path/%s' % _uuid()).status_code, 404)


class TestDeviceSplitScope(_PlotScopeFixture):
    """장치 담당 구역 분할(`/api/geo/device/split-apply`)도 식생 분할과 같이
    조각이 생길 지도의 그룹 스코프를 본다.

    경로에 구획이 없어서 `_require_edit()` 은 역할만 본다 — 예전에는 여기서
    끝나 남의 지도에 장치 구역이 만들어졌다(2026-12-21 화면 점검).
    """

    def _zone(self, geo_id):
        from aot.databases.models import GeoShape
        row = GeoShape()
        row.type = 'zone'
        row.geo_id = geo_id
        row.feature = {'type': 'Feature', 'properties': {},
                       'geometry': {'type': 'Polygon', 'coordinates': [_RING]}}
        db.session.add(row)
        db.session.commit()
        self.addCleanup(self._drop_shapes, geo_id)
        return row.unique_id

    def _drop_shapes(self, geo_id):
        from aot.databases.models import GeoShape
        db.session.remove()
        GeoShape.query.filter_by(geo_id=geo_id).delete(synchronize_session=False)
        db.session.commit()

    def _device_areas(self, geo_id):
        from aot.databases.models import GeoShape
        db.session.remove()
        return GeoShape.query.filter_by(geo_id=geo_id, type='device').count()

    def _split(self, zone):
        return self.client.post('/api/geo/device/split-apply',
                                json={'zone_id': zone, 'parts': 2, 'name': _PREFIX + 'Area'})

    def test_out_of_group_editor_cannot_split_on_scoped_map(self):
        zone = self._zone(self.map)
        self._login('Editor')
        resp = self._split(zone)
        self.assertEqual(resp.status_code, 403, resp.get_json())
        self.assertEqual(resp.get_json().get('reason_code'), 'group_scope')
        self.assertEqual(self._device_areas(self.map), 0)

    def test_in_group_editor_splits_on_scoped_map(self):
        zone = self._zone(self.map)
        self._join_group()
        self._login('Editor')
        resp = self._split(zone)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(self._device_areas(self.map), 2)

    def test_anyone_splits_on_unscoped_map(self):
        free = _uuid()
        zone = self._zone(free)
        self._login('Editor')
        resp = self._split(zone)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(self._device_areas(free), 2)

    def test_bound_caller_is_refused_in_device_split(self):
        """라우트를 거치지 않고 묶인 호출도 만들기 전에 막힌다."""
        from aot.aot_flask.access import write_scope
        from aot.aot_flask.geo import device_split
        from aot.databases.models import GeoShape
        shape = GeoShape.query.filter_by(unique_id=self._zone(self.map)).first()
        with self.assertRaises(write_scope.WriteScopeDenied):
            with write_scope.acting_as(self._user('Editor').unique_id,
                                       tool='split_device_area'):
                device_split.split_shape_into_device_areas(shape, parts=2)
        db.session.rollback()
        self.assertEqual(self._device_areas(self.map), 0)


class TestFacilityRemainingWritesScope(_FacilityFixture):
    """시설 총량·장치 순서·3D 모형 연결도 시설 스코프를 본다(시설 편집과 같은 판정)."""

    def _join_group(self, role='Editor'):
        from aot.databases.models import UserGroup, UserGroupMember
        group = UserGroup.query.filter_by(name=_PREFIX + 'Group').first()
        user = db.session.get(User, self.users[role][0])
        db.session.add(UserGroupMember(group_uuid=group.unique_id, user_uuid=user.unique_id))
        db.session.commit()

    def _order(self):
        from aot.databases.models import GeoFacility
        db.session.remove()
        return (GeoFacility.query.filter_by(unique_id=self.fac).first().view_options
                or {}).get('actuator_order')

    def test_out_of_group_editor_is_refused(self):
        self._login('Editor')
        with mock.patch('aot.aot_flask.geo.model_asset_io.ModelAssetManager') as mam:
            for method, url, body in (
                    ('post', '/api/aot/facility/%s/bay_capacity' % self.fac,
                     {'bay_id': 'b1', 'unit': 'bed', 'total': 12}),
                    ('post', '/api/aot/facility/%s/actuator_order' % self.fac,
                     {'order': ['s1', 's2']}),
                    ('post', '/api/geo/facility/%s/attach_model' % self.fac,
                     {'asset_uuid': _uuid()}),
                    ('delete', '/api/geo/facility/%s/attach_model' % self.fac, None)):
                resp = getattr(self.client, method)(url, json=body)
                self.assertEqual(resp.status_code, 403, url)
            self.assertFalse(mam.attach_to_facility.called or mam.detach_from_facility.called)
        self.assertIsNone(self._order())

    def test_in_group_editor_still_writes(self):
        self._join_group()
        self._login('Editor')
        resp = self.client.post('/api/aot/facility/%s/actuator_order' % self.fac,
                                json={'order': ['s1', 's2']})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(self._order(), ['s1', 's2'])
        resp = self.client.post('/api/aot/facility/%s/bay_capacity' % self.fac,
                                json={'bay_id': 'b1', 'unit': 'bed', 'total': 12})
        self.assertNotEqual(resp.status_code, 403, resp.get_json())
        with mock.patch('aot.aot_flask.geo.model_asset_io.ModelAssetManager') as mam:
            mam.attach_to_facility.return_value = ({'ok': True}, None)
            mam.detach_from_facility.return_value = ({'ok': True}, None)
            self.assertEqual(self.client.post('/api/geo/facility/%s/attach_model' % self.fac,
                                              json={'asset_uuid': _uuid()}).status_code, 200)
            self.assertEqual(self.client.delete(
                '/api/geo/facility/%s/attach_model' % self.fac).status_code, 200)


class TestFacilityCreateOnScopedMap(_ScopeFixture):
    """지도 위에 시설을 만들거나(복제 포함) 다른 지도로 옮기려면 그 지도를 조작할 수 있어야 한다.

    같은 지도 안에서 있는 시설을 고치는 저장은 시설 자신의 스코프만 본다 — 지도
    스코프와 시설 스코프가 다를 때 어느 쪽이 이기는지는 정하지 않았다.
    """

    def setUp(self):
        super().setUp()
        from aot.databases.models import GeoFacility
        from aot.databases.models.user_group import RESOURCE_GEO_MAP
        self.map = _uuid()
        self.free_map = _uuid()
        self.fac_on_map = _uuid()        # no grant of its own, on the scoped map
        self.fac_free = _uuid()          # no grant, on an unscoped map
        db.session.add(GeoFacility(unique_id=self.fac_on_map, name=_PREFIX + 'FacM',
                                   shape_uuid=_uuid(), geo_id=self.map))
        db.session.add(GeoFacility(unique_id=self.fac_free, name=_PREFIX + 'FacF',
                                   shape_uuid=_uuid(), geo_id=self.free_map))
        db.session.commit()
        self._grant_to_other_group(RESOURCE_GEO_MAP, self.map)

    def _wipe(self):
        super()._wipe()
        from aot.databases.models import GeoFacility
        GeoFacility.query.filter(GeoFacility.name.like(_PREFIX + '%')).delete(
            synchronize_session=False)
        db.session.commit()

    def _join_group(self):
        from aot.databases.models import UserGroup, UserGroupMember
        group = UserGroup.query.filter_by(name=_PREFIX + 'Group').first()
        user = db.session.get(User, self.users['Editor'][0])
        db.session.add(UserGroupMember(group_uuid=group.unique_id, user_uuid=user.unique_id))
        db.session.commit()

    def _post(self, body):
        with mock.patch('aot.aot_flask.geo.FacilityManager') as fm:
            fm.save_facility.return_value = ({'facility_uuid': _uuid()}, None)
            fm.clone_facility.return_value = ({'ok': True}, None)
            resp = self.client.post('/api/geo/facility', json=body)
            return resp, fm.save_facility.called

    def test_out_of_group_editor_cannot_create_on_scoped_map(self):
        self._login('Editor')
        resp, saved = self._post({'geo_id': self.map, 'outer_geometry': {}})
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(saved)

    def test_out_of_group_editor_cannot_move_a_facility_onto_scoped_map(self):
        self._login('Editor')
        resp, saved = self._post({'geo_id': self.map, 'facility_uuid': self.fac_free})
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(saved)

    def test_out_of_group_editor_cannot_clone_on_scoped_map(self):
        self._login('Editor')
        with mock.patch('aot.aot_flask.geo.FacilityManager') as fm:
            resp = self.client.post('/api/geo/facility/%s/clone' % self.fac_on_map, json={})
            self.assertEqual(resp.status_code, 403)
            self.assertFalse(fm.clone_facility.called)

    def test_same_map_edit_is_not_decided_by_the_map(self):
        """같은 지도 안 편집은 시설 스코프만 — 그 시설에 grant 가 없으니 통과한다."""
        self._login('Editor')
        resp, saved = self._post({'geo_id': self.map, 'facility_uuid': self.fac_on_map})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertTrue(saved)

    def test_in_group_editor_creates_and_clones_on_scoped_map(self):
        self._join_group()
        self._login('Editor')
        resp, saved = self._post({'geo_id': self.map, 'outer_geometry': {}})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertTrue(saved)
        with mock.patch('aot.aot_flask.geo.FacilityManager') as fm:
            fm.clone_facility.return_value = ({'ok': True}, None)
            self.client.post('/api/geo/facility/%s/clone' % self.fac_on_map, json={})
            self.assertTrue(fm.clone_facility.called)

    def test_anyone_creates_on_unscoped_map(self):
        self._login('Editor')
        resp, saved = self._post({'geo_id': self.free_map, 'outer_geometry': {}})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertTrue(saved)
