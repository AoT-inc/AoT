# coding=utf-8
"""API 키별 도구 묶음(operations / configuration) — 1단계 기구.

고정하는 계약:

  1. 분류는 tool_registry 의 표 하나(_MCP_PROFILE)다. MCP 표면의 도구마다
     정확히 한 번 배정돼 있고, 운영 ⊆ 설정이다.
  2. 외부 키의 tools/list 는 그 키의 묶음만 싣는다(역할·읽기 전용 숨김과 함께).
     인앱 AI(묶음 None)는 제한이 없다.
  3. 묶음 밖 호출은 외부 전송(stdio·HTTP·REST)에서만 거절한다 — 승인 큐에
     들어가지 않고, 감사에 call_state=refused·reason_code=tool_profile 로 남으며,
     메시지가 묶음 이름과 바꾸는 곳을 말한다. 인앱 AI 는 막지 않는다.
  4. 서버 안내문과 get_system_brief 가 묶음을 알린다(표준 호스트는 목록에 없는
     도구를 모델에게 주지 않으므로 거절 메시지에 기대지 않는다).
  5. 운영 도구의 설명·응답 문자열은 운영 밖 도구 이름을 부르지 않는다(R6).
  6. 기존 키는 기동 때 한 번, 최근 90일 사용 기록으로 배정된다.
  7. AOT_MCP_TOOL_PROFILES=0 이면 예전과 같다(되돌리기).
  8. 마이그레이션 p6_75 는 멱등이고 앱이 기대하는 머리다.
  9. (2026-09-24 후속) 실행 가능한 도구는 전부 표에 명시된다. 서비스 계정
     키(인앱 물리 제어의 stdio 경로)는 제한이 없다. get_tool_detail·
     open_drawer 도 묶음 밖이면 같은 거절로 답한다. 묶음 밖 승인 요청은
     이름을 가리고 거절만 받는다. knowledge_shelve 안내는 쓸 수 있는
     연결의 knowledge_search 응답에만 있다. 묶음 변경은 폐기와 같은 문턱.
 10. (2026-09-29 모듈 분할) 묶음 = 운영(항상) + 고른 설정 모듈. 설정 도구마다
     정확히 한 모듈이다(양방향). 'configuration' 은 모듈 전부(앞으로 생길 것
     포함), 'operations' 는 모듈 없음 — 기존 키는 변환 없이 전과 같은 목록을
     받는다. 모듈 M 도구의 설명·응답은 운영 ∪ M 밖 도구를 가리키지 않는다
     (모듈 R6). 모듈마다 크기를 래칫으로 기록한다. 안내문은 꺼진 모듈을 한
     줄씩, 거절은 그 도구의 모듈 이름을 말한다. 마이그레이션 p6_80.

라이브 DB 를 쓰지 않는다(conftest 의 임시 DB, 마이그레이션은 임시 sqlite).
"""
import ast
import base64
import collections
import inspect
import io
import json
import os
import re
import textwrap
import types
import unittest
from datetime import datetime, timedelta
from unittest import mock

import pytest

from aot.tests.test_api_key_generate_route import _UsersSubmitAppFixture
from aot.tools import tool_registry as R

_PREFIX = 'ProfTest'

OPS = R.TOOL_PROFILE_OPERATIONS
CFG = R.TOOL_PROFILE_CONFIGURATION
MODS = R.TOOL_MODULES
_SWITCH_PLACE = 'Manage > System Management > Users > API Key'


def _catalog_names():
    """MCP 표면 전량(서랍 끔) — 카탈로그 + 네이티브 + 특수 디스패치."""
    from aot.tools import tool_execution as te
    return ({t['tool_name'] for t in R.virtual_tools()}
            | set(te._NATIVE_TOOLS)
            | {t['name'] for t in te._EXTRA_TOOLS})


def _executable_names():
    """실행층이 실제로 부를 수 있는 이름 — 처리기가 있는 선언 도구 + 네이티브 +
    특수 디스패치. 카탈로그(tools/list)에 없어도 use_tool 로 닿는다."""
    from aot.tools import tool_execution as te
    return (set(R.build_tool_map()) | set(te._NATIVE_TOOLS)
            | {t['name'] for t in te._EXTRA_TOOLS})


def _catalog_definitions():
    """이름 → MCP 도구 정의(앱 없이). 네이티브 스키마는 장치 목록을 싣지
    않는다(R1, 2026-09-24) — 그래서 앱 없이 잰 크기가 현장의 크기와 같다
    (TestSchemaRules.test_native_schemas_do_not_grow_with_devices)."""
    from aot.tools import tool_execution as te
    from aot.tools.aot_native_tool_engine import AoTNativeToolEngine as N
    out = {t['tool_name']: {'name': t['tool_name'],
                            'description': t['description'],
                            'inputSchema': t['input_schema']}
           for t in R.virtual_tools()}
    out['get_sensor_reading'] = N._schema_get_sensor_reading([])
    out['list_available_devices'] = N._schema_list_available_devices([])
    out['set_output_state'] = N._schema_set_output_state([])
    for t in te._EXTRA_TOOLS:
        out[t['name']] = dict(t)
    return out


def _name_pattern(names):
    return re.compile(r'\b(' + '|'.join(
        sorted((re.escape(n) for n in names), key=len, reverse=True)) + r')\b')


# ---------------------------------------------------------------------------
# 1. 분류표 (앱 불필요)
# ---------------------------------------------------------------------------

class TestDomainPromotedTools(unittest.TestCase):
    """도메인 운영으로 올린 6개(재설계 PR 4·5): 실행·권한은 운영이고, 옛 tools/list 는 원래 모듈을 켠 묶음에서만 싣는다."""

    def test_they_are_operations_for_execution_and_the_domain_surface(self):
        for name in R.DOMAIN_PROMOTED_TOOLS:
            self.assertIn(name, R.profile_tools(OPS), name)

    def test_the_old_list_shows_them_only_where_their_module_is_on(self):
        self.assertEqual(frozenset(R.DOMAIN_PROMOTED_TOOLS), R.legacy_hidden_tools(OPS))
        self.assertEqual(frozenset(), R.legacy_hidden_tools(CFG))
        self.assertEqual({'modify_notice', 'delete_notice', 'delete_note'}, R.legacy_hidden_tools('operations+map'))
        self.assertEqual({'nearest', 'get_address'}, R.legacy_hidden_tools('operations+library'))

    def test_their_old_module_names_real_modules_and_tools(self):
        for name, module in R.DOMAIN_PROMOTED_TOOLS.items():
            self.assertIn(module, MODS, name)
            self.assertTrue(R.is_declared_tool(name), name)

    def test_the_domain_surface_lists_their_operations_for_an_operations_key(self):
        from aot.tools.domain import surface
        from aot.tools.domain.registry_data import OPS as DOPS
        ents = {e['name']: e['inputSchema']['properties']['op']['enum']
                for e in surface.entries(DOPS, lambda n: R.tool_in_profile(n, OPS), set(R.approval_required_tools()))
                if 'op' in e['inputSchema']['properties']}
        for tool, op in (('find', 'nearest'), ('find', 'address'), ('record', 'notice_edit'), ('remove', 'delete'),
                         ('record', 'note'), ('remove', 'delete')):
            self.assertIn(op, ents[tool], (tool, op))


class TestClassificationTable(unittest.TestCase):

    def test_every_mcp_tool_has_exactly_one_profile(self):
        table = R.mcp_profile_table()
        catalog = _catalog_names()
        self.assertEqual(sorted(catalog - set(table)), [],
                         'MCP 표면에 있는데 묶음 배정이 없는 도구')
        known = catalog | _executable_names()
        self.assertEqual(sorted(n for n in set(table) - known
                                if not R.is_declared_tool(n)), [],
                         '묶음 표에 있는데 선언도 실행도 안 되는 이름')
        allowed = {OPS, CFG, 'retired', 'drawer'}
        for name, value in table.items():
            self.assertIn(value, allowed, name)
        # 운영 집합과 설정 전용 집합은 서로소이고, retired·서랍 기구와 합치면
        # 표 전부다 — 한 도구가 두 곳에서 "처음 등장" 하지 않는다.
        ops, cfg = R.profile_tools(OPS), R.profile_tools(CFG)
        cfg_only = cfg - ops
        self.assertTrue(ops <= cfg, '운영은 설정에 포함돼야 한다')
        self.assertEqual(ops & cfg_only, frozenset())
        rest = {n for n, v in table.items() if v in ('retired', 'drawer')}
        self.assertEqual(set(ops) | set(cfg_only) | rest, set(table))

    def test_every_callable_tool_is_classified(self):
        """실행할 수 있는 도구는 전부 표에 명시돼 있다(D2, 2026-09-24).

        "표에 없으면 설정" 규칙은 안전장치로 남지만, 거기에 기대는 도구가
        있으면 안 된다 — 배정은 사람이 본 판단이어야 한다."""
        missing = sorted(_executable_names() - set(R.mcp_profile_table()))
        self.assertEqual(missing, [], '실행되는데 묶음 표에 없는 도구')

    def test_decided_assignments(self):
        """설계 확인(2026-09-23 검증 반영)으로 정한 자리."""
        ops = R.profile_tools(OPS)
        cfg_only = R.profile_tools(CFG) - ops
        for name in ('submit_advice', 'list_advice',
                     'modify_function_options', 'modify_sequence_schedule',
                     'confirm_plot_stage', 'reschedule_plot_stage',
                     'undo_plot_stage', 'apply_plot_resources', 'end_plot',
                     'respond_to_confirmation', 'get_local_time',
                     'operate_device', 'get_sensor_reading',
                     'read_manual',
                     # 프로필 벤치마크(26-09-24) lat_19 — 운영 안내문이
                     # 약속하는 "시퀀스 운전 시간" 조정.
                     'modify_sequence_step'):
            self.assertIn(name, ops, name)
        # 위치 조회(주소·거리·가까운 것)와 공지 고치기·지우기는 도메인 운영으로 올랐다(2026-11-03 재설계 PR 4) —
        # 옛 목록은 원래 모듈을 켠 묶음에서만 싣는다(`DOMAIN_PROMOTED_TOOLS`, 아래 시험).
        for name in ('nearest', 'get_address', 'modify_notice', 'delete_notice'):
            self.assertIn(name, ops, name)
        for name in ('configure_sequence_day', 'create_sequence_function',
                     'list_programs', 'get_program',
                     'list_device_types', 'list_ai_agents', 'create_function',
                     'create_input', 'create_plot', 'modify_plot'):
            self.assertIn(name, cfg_only, name)
        for name in ('set_output_state', 'list_available_devices'):
            self.assertTrue(R.is_retired_from_mcp(name), name)
            self.assertNotIn(name, R.profile_tools(CFG))
        for name in ('open_drawer', 'get_tool_detail', 'use_tool'):
            self.assertTrue(R.is_drawer_machinery(name), name)

    def test_profile_values_match_the_model(self):
        from aot.databases.models import user_api_key as model
        self.assertEqual(tuple(model.TOOL_PROFILES), tuple(R.TOOL_PROFILES))

    def test_unknown_values_narrow_to_operations(self):
        self.assertEqual(R.normalize_tool_profile(None), OPS)
        self.assertEqual(R.normalize_tool_profile(''), OPS)
        self.assertEqual(R.normalize_tool_profile('Configuration'), OPS)
        self.assertEqual(R.normalize_tool_profile(CFG), CFG)

    def test_membership_rules(self):
        self.assertTrue(R.tool_in_profile('create_function', None))
        self.assertTrue(R.tool_in_profile('set_output_state', None))
        self.assertFalse(R.tool_in_profile('create_function', OPS))
        self.assertTrue(R.tool_in_profile('create_function', CFG))
        self.assertFalse(R.tool_in_profile('set_output_state', CFG))
        self.assertTrue(R.tool_in_profile('open_drawer', OPS))
        # 표에 없는 이름은 설정으로 친다 — 운영 표면이 조용히 커지지 않게.
        self.assertFalse(R.tool_in_profile('get_function_doc', OPS))
        self.assertTrue(R.tool_in_profile('get_function_doc', CFG))
        # 서비스 계정 표지는 저장값이 아니다 — 좁히면 운영이다.
        self.assertEqual(R.normalize_tool_profile(R.TOOL_PROFILE_UNRESTRICTED),
                         OPS)

    # --- 설정 모듈(2026-09-29) ------------------------------------------------

    def test_every_setup_tool_is_in_exactly_one_module(self):
        """설정 도구마다 정확히 한 모듈이고, 모듈 도구의 합이 곧 설정 전용이다."""
        raw = R.mcp_module_table()
        allowed = {OPS, 'retired', 'drawer'} | set(MODS)
        for name, value in raw.items():
            self.assertIn(value, allowed, name)
        cfg_only = R.profile_tools(CFG) - R.profile_tools(OPS)
        seen = collections.Counter()
        for m in MODS:
            tools = R.module_tools(m)
            self.assertTrue(tools, '빈 모듈: %s' % m)
            seen.update(tools)
            for n in tools:
                self.assertEqual(R.mcp_module_of(n), m, n)
                self.assertEqual(R.mcp_profile_of(n), CFG, n)
        self.assertEqual(sorted(n for n, c in seen.items() if c > 1), [])
        self.assertEqual(set(seen), set(cfg_only),
                         '설정 전용 도구와 모듈 도구의 합이 다르다')
        for n in set(raw) - set(cfg_only):
            self.assertIsNone(R.mcp_module_of(n), n)

    def test_decided_module_assignments(self):
        """배정 근거는 tool_registry._MCP_PROFILE 의 주석. 경계에 있던 것들."""
        expect = {
            'plots': ('create_plot', 'propose_plot_split', 'add_plot_stage',
                      'save_plot_schedule_as_program', 'list_programs',
                      'get_program', 'create_program'),
            'map': ('set_device_location', 'delete_geo_shape'),
            'automation': ('create_function', 'delete_function',
                           'create_sequence_function', 'configure_sequence_day'),
            'devices': ('list_device_types', 'get_device_type_options',
                        'create_input', 'modify_output', 'create_gis_input'),
            'dashboard': ('list_dashboards', 'list_widget_types', 'create_widget',
                          'create_tab'),
            'library': ('knowledge_shelve', 'configure_library_source'),
            'admin': ('get_system_update_status', 'get_storage_tier_status',
                      'list_ai_agents', 'create_ai_agent'),
        }
        self.assertEqual(set(expect), set(MODS))
        for m, names in expect.items():
            for n in names:
                self.assertEqual(R.mcp_module_of(n), m, n)

    def test_module_names_match_the_model_and_screen(self):
        from aot.aot_flask.forms.forms_settings import \
            API_KEY_TOOL_MODULE_CHOICES
        from aot.databases.models import user_api_key as model
        self.assertEqual(tuple(model.TOOL_MODULES), tuple(MODS))
        self.assertEqual(model.TOOL_PROFILE_SEP, R.TOOL_PROFILE_SEP)
        self.assertEqual(tuple(v for v, _label in API_KEY_TOOL_MODULE_CHOICES),
                         tuple(MODS))
        self.assertEqual(set(R.TOOL_MODULE_SUMMARIES), set(MODS))
        # 모듈 이름은 묶음 값의 조각이다 — 구분 기호·쉼표가 들어가면 안 된다.
        for m in MODS:
            self.assertRegex(m, r'^[a-z]+$')

    def test_profile_values_round_trip(self):
        """모든 모듈 부분집합(2^7) — 화면·저장·스냅샷이 같은 값으로 돈다."""
        import itertools
        from aot.databases.models import user_api_key as model
        for k in range(len(MODS) + 1):
            for combo in itertools.combinations(MODS, k):
                spec = R.compose_tool_profile(combo)
                self.assertEqual(R.parse_tool_profile(spec), spec)
                self.assertEqual(R.normalize_tool_profile(spec), spec)
                self.assertEqual(R.profile_modules(spec), frozenset(combo))
                cols = model.tool_profile_columns(spec)
                self.assertEqual(R.profile_from_storage(*cols), spec)
                self.assertEqual(model.tool_profile_columns(OPS, combo), cols)
                self.assertEqual(model.tool_profile_spec(None, combo), spec)
                self.assertEqual(R.profile_tools(spec), R.profile_tools(OPS)
                                 | frozenset().union(*(R.module_tools(m)
                                                       for m in combo)))
        self.assertEqual(R.compose_tool_profile(()), OPS)
        self.assertEqual(R.compose_tool_profile(MODS), CFG)
        self.assertEqual(R.compose_tool_profile(['map', 'plots', 'map']),
                         'operations+plots+map')

    def test_legacy_values_keep_their_meaning(self):
        """기존 두 값은 뜻 그대로 — 저장값 변환이 필요 없다. 'configuration' 은
        모듈 칸을 보지 않고 언제나 모듈 전부(앞으로 생길 모듈 포함)다."""
        ops, cfg = R.profile_tools(OPS), R.profile_tools(CFG)
        union = frozenset().union(*(R.module_tools(m) for m in MODS))
        self.assertEqual(cfg, ops | union)
        self.assertEqual(R.profile_modules(CFG), frozenset(MODS))
        self.assertEqual(R.profile_modules(OPS), frozenset())
        self.assertEqual(R.profile_from_storage(CFG, None), CFG)
        self.assertEqual(R.profile_from_storage(CFG, 'plots'), CFG)
        self.assertEqual(R.profile_from_storage(OPS, None), OPS)
        self.assertEqual(R.profile_from_storage(OPS, ''), OPS)
        self.assertEqual(R.profile_from_storage(None, 'plots'), OPS)
        self.assertEqual(R.profile_from_storage(OPS, ','.join(MODS)), CFG)

    def test_unknown_modules_narrow(self):
        self.assertEqual(R.normalize_tool_profile('operations+plots+bogus'),
                         'operations+plots')
        self.assertEqual(R.normalize_tool_profile('operations+bogus'), OPS)
        self.assertEqual(R.normalize_tool_profile('configuration+plots'), OPS)
        self.assertEqual(R.normalize_tool_profile('plots'), OPS)
        self.assertEqual(R.normalize_tool_profile(frozenset({'plots'})), OPS)
        self.assertEqual(R.profile_from_storage(OPS, 'plots, bogus'),
                         'operations+plots')
        # 화면·요청 값은 엄격히 — 하나라도 모르면 None(호출자가 거절한다).
        for bad in ('operations+plots+bogus', 'plots', 'operations+', None,
                    'everything', 'configuration+plots'):
            self.assertIsNone(R.parse_tool_profile(bad), bad)

    def test_module_membership(self):
        p = 'operations+plots+map'
        for n in ('create_plot', 'nearest', 'operate_device', 'open_drawer'):
            self.assertTrue(R.tool_in_profile(n, p), n)
        for n in ('create_function', 'list_device_types', 'set_output_state'):
            self.assertFalse(R.tool_in_profile(n, p), n)
        # 표에 없는 이름은 모듈을 **전부** 켠 묶음에만 보인다.
        self.assertFalse(R.tool_in_profile('get_function_doc', p))
        self.assertFalse(R.tool_in_profile(
            'get_function_doc', R.compose_tool_profile(MODS[:-1])))
        self.assertTrue(R.tool_in_profile(
            'get_function_doc', R.TOOL_PROFILE_SEP.join((OPS,) + MODS)))


# ---------------------------------------------------------------------------
# 2. R6 — 운영 도구는 운영 밖 도구를 가리키지 않는다
# ---------------------------------------------------------------------------

def _handler_strings(fn, service, seen, depth, out):
    """처리기와 그것이 부르는 aot.* 함수(깊이 제한)의 문자열 상수.

    docstring 은 뺀다(응답이 아니다). `self.`/`cls.` 호출은 처리기 클래스의
    메서드로, 이름 호출은 그 함수의 전역에서 찾는다."""
    fn = inspect.unwrap(fn)
    code = getattr(fn, '__code__', None)
    if code is None or code in seen:
        return
    seen.add(code)
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except (OSError, TypeError, SyntaxError):
        return
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.body and isinstance(node.body[0], ast.Expr) \
                and isinstance(getattr(node.body[0], 'value', None), ast.Constant):
            docs.add(id(node.body[0].value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in docs:
            out.append((fn.__qualname__, node.value))
    if depth <= 0:
        return
    env = getattr(fn, '__globals__', {})
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f, target = node.func, None
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            if f.value.id in ('self', 'cls', service.__name__):
                target = getattr(service, f.attr, None)
            else:
                owner = env.get(f.value.id)
                if isinstance(owner, (types.ModuleType, type)):
                    target = getattr(owner, f.attr, None)
        elif isinstance(f, ast.Name):
            target = env.get(f.id)
        if target is not None and callable(target) and \
                (getattr(target, '__module__', '') or '').startswith('aot.'):
            _handler_strings(target, service, seen, depth - 1, out)


class TestNoPointersOutsideTheProfile(unittest.TestCase):
    """목록에 없는 도구를 가리키는 문구는 모델이 주입으로 오인했다."""

    @classmethod
    def setUpClass(cls):
        import aot.ai  # noqa: F401 — providers 바인딩
        table = R.mcp_profile_table()
        cls.ops = R.profile_tools(OPS)
        cls.listed_cfg = R.profile_tools(CFG)
        cls.retired = {n for n, v in table.items() if v == 'retired'}
        # 서랍 기구는 서랍 스위치가 켜져 있으면 목록에 있다.
        cls.named = set(table) - {n for n, v in table.items() if v == 'drawer'}
        cls.outside_ops = cls.named - cls.ops
        cls.defs = _catalog_definitions()

    def _outside_module(self, module):
        """모듈 하나만 켠 키의 목록 밖 이름(운영 ∪ M 밖, 서랍 기구 제외)."""
        return self.named - R.profile_tools(R.compose_tool_profile([module]))

    def test_module_descriptions(self):
        """모듈 R6 — 모듈 M 도구의 설명은 운영 ∪ M 밖 도구를 부르지 않는다.
        M 만 켠 키에서 목록에 없는 이름이 된다. 위반이면 문구를 고치거나 서로
        가리키는 도구를 같은 모듈에 둔다(tool_registry._MCP_PROFILE 주석)."""
        hits = []
        for m in MODS:
            pat = _name_pattern(self._outside_module(m))
            for name in sorted(R.module_tools(m) & set(self.defs)):
                text = json.dumps(self.defs[name], ensure_ascii=False)
                hits += ['%s/%s -> %s' % (m, name, x)
                         for x in sorted(set(pat.findall(text)))]
        self.assertEqual(hits, [], '모듈 도구 설명이 그 모듈 밖 도구를 가리킨다')

    def test_module_handler_responses(self):
        from aot.tools.aot_data_tool_service import AoTDataToolService
        tool_map = R.build_tool_map()
        hits = collections.defaultdict(set)
        scanned = 0
        for m in MODS:
            pat = _name_pattern(self._outside_module(m))
            for name in sorted(R.module_tools(m)):
                fn = tool_map.get(name)
                if fn is None:
                    continue
                scanned += 1
                strings = []
                _handler_strings(fn, AoTDataToolService, set(), 3, strings)
                for where, text in strings:
                    for x in set(pat.findall(text)):
                        hits['%s/%s -> %s' % (m, name, x)].add(where)
        self.assertGreater(scanned, 50, '처리기를 거의 못 찾았다 — 검사가 헛돈다')
        self.assertEqual(dict(hits), {},
                         '모듈 도구의 응답 문자열이 그 모듈 밖 도구를 가리킨다')

    def test_operations_descriptions(self):
        pat = _name_pattern(self.outside_ops)
        hits = []
        for name in sorted(self.ops & set(self.defs)):
            text = json.dumps(self.defs[name], ensure_ascii=False)
            hits += ['%s -> %s' % (name, m) for m in sorted(set(pat.findall(text)))]
        self.assertEqual(hits, [], '운영 도구 설명이 운영 밖 도구를 가리킨다')

    def test_no_listed_description_points_to_a_retired_tool(self):
        pat = _name_pattern(self.retired)
        hits = []
        for name in sorted(self.listed_cfg & set(self.defs)):
            text = json.dumps(self.defs[name], ensure_ascii=False)
            hits += ['%s -> %s' % (name, m) for m in sorted(set(pat.findall(text)))]
        self.assertEqual(hits, [])

    def test_operations_handler_responses(self):
        from aot.tools.aot_data_tool_service import AoTDataToolService
        tool_map = R.build_tool_map()
        pat = _name_pattern(self.outside_ops)
        hits = collections.defaultdict(set)
        scanned = 0
        for name in sorted(self.ops):
            fn = tool_map.get(name)
            if fn is None:
                continue
            scanned += 1
            strings = []
            _handler_strings(fn, AoTDataToolService, set(), 3, strings)
            for where, text in strings:
                for m in set(pat.findall(text)):
                    hits['%s -> %s' % (name, m)].add(where)
        self.assertGreater(scanned, 40, '처리기를 거의 못 찾았다 — 검사가 헛돈다')
        self.assertEqual(dict(hits), {},
                         '운영 도구의 응답 문자열이 운영 밖 도구를 가리킨다')

    def test_scanner_catches_a_pointer(self):
        """검사가 실제로 잡는지 — 가짜 처리기로 확인한다."""
        class Fake:
            @classmethod
            def handler(cls):
                """docstring 의 create_function 은 응답이 아니다."""
                return cls._helper()

            @classmethod
            def _helper(cls):
                return {"hint": "call create_function first"}

        strings = []
        _handler_strings(Fake.handler, Fake, set(), 3, strings)
        found = {m for _w, s in strings
                 for m in _name_pattern({'create_function'}).findall(s)}
        self.assertEqual(found, {'create_function'})
        self.assertEqual(len(strings), 2)   # docstring 빼고 두 문자열


# ---------------------------------------------------------------------------
# 3. 크기 — 묶음별 상한 (2단계, 2026-09-24)
# ---------------------------------------------------------------------------

#: 크기는 **호스트가 받는 것**으로 잰다(26-09-24 결정): 그 키로 부른
#: `_get_all_tools(role, profile)` 의 결과 + 그 묶음의 서버 안내문, 저장소
#: 추정기 `_estimate_tokens`. 기준선도 같은 방법으로 쟀다 — 바뀌기 전 main
#: (7ddc96ccf, 서랍 켬 기본)의 Admin 전체 키, 실제 장치가 든 DB 사본
#: (입력 37·출력 106): 도구 34개 목록 17,454 + 안내문 881 = **18,335**.
#: 그때는 네이티브 스키마가 장치 id 를 선택지로 실어 장치 수만큼 커졌다(R1).
BASELINE_HOST_TOKENS = 18_335
#: 운영 묶음 상한 = 기준선의 115% + 화면 조작 여유.
#: 화면 조작(screen_action, 약 680)은 2026-10-10 사용자 결정으로 운영에 들어왔다 —
#: 키마다 켜는 모듈이었을 때 운영·설정 연결의 AI 가 "화면 제어 권한이 없다" 고
#: 답했다. 설명은 이미 짧아 줄일 몫이 100여 토큰뿐이라(인자 설명을 지우면 잘못
#: 부른다) 상한에 그 도구만큼 더했다. 다른 도구의 증가에 이 여유를 쓰지 말 것.
SCREEN_CONTROL_ALLOWANCE = 700
#: 26-10-13 예보에 장소·시작 인자(김제 고정 해소, 사용자 요구) — 실측 +108.
#: 다른 도구의 증가에 쓰지 말 것.
#: 임시 예외 — 후속 작업에서 다른 도구 설명을 110 이상 줄여 21,785 로 되돌림.
FORECAST_PLACE_ALLOWANCE = 110
OPERATIONS_TOKEN_CEILING = (BASELINE_HOST_TOKENS * 115 // 100
                            + SCREEN_CONTROL_ALLOWANCE
                            + FORECAST_PLACE_ALLOWANCE)              # 21,895
#: 운영 + 설정 묶음 상한(안내문 포함) — 줄이기 전 전량(서랍 끔, 136개,
#: 62,679)의 약 72%.
CONFIGURATION_TOKEN_CEILING = 45_000
#: 래칫 — 지금 잰 크기. 넘으면(3% 여유) 멈춘다. 늘리는 것이 맞다면 **이 숫자를
#: 일부러 고친다**(리뷰에서 보이게). 줄었으면 같이 내린다. 26-09-24, 같은 DB
#: 사본으로 잰 값과 테스트 DB 로 잰 값이 같다(스키마가 장치 수와 무관, R1).
#:
#: 26-09-24 두 번째 기록(21,004 / 44,000): 프로필 벤치마크(432회,
#: .local/bench/runs/*_prof_*) lat_19 "관수 5분 늘려" 가 운영 키에서 실패했다 —
#: 운영 안내문은 "시퀀스 운전 시간" 을 약속하는데 modify_sequence_step 이 설정
#: 에만 있었다. 그대로 옮기면 +1,089 라 설명·인자 설명을 줄여 옮겼고(목록
#: 19,492 → 20,084, modify_function_options 의 키 포인터 포함), 안내문에 "묶음
#: 전환은 tool_profile 거절에만" 한 줄을 더했다(882 → 920). 같은 DB 사본(입력
#: 37·출력 106)으로 쟀다 — 상한까지 81 남는다.
#: 설정 묶음은 같은 설명 축약으로 줄었다(44,497 → 44,000).
#:
#: 26-09-29 세 번째 기록(20,814 / 42,800) — "가벼운 스키마 + 풍부한 오류" 기반.
#: tool_registry._MCP_TOOL_PAYLOADS 의 선택 필드 `detail` 에 몇몇 큰 도구의
#: 중첩 item 전체 모양·반복 설명을 옮기고, tools/list 의 가벼운 쪽은
#: `{"type":"object"}` + 키 이름 한 줄로 줄였다(지운 것이 아니다 — `detail` 은
#: get_tool_detail 과 인자 문제 거절 본문(`schema`/`hint`)에서 그대로 나간다).
#: 손댄 다섯 도구와 카탈로그 전체(virtual_tools(), 129개) 토큰(추정, 이 파일의
#: _estimate_tokens):
#:   create_program            1,583 → 1,027  (-556, stages/target_defs/
#:                                              resource_defs item 축약)
#:   add_schedule_batch          837 →   618  (-219, entries item 축약 —
#:                                              R3(인자 설명 100자)에 맞춰
#:                                              한 번 더 줄였다)
#:   configure_sequence_day      854 →   637  (-217, slots item 축약)
#:   apply_plot_split            848 →   683  (-165, "propose_plot_split 과
#:                                              같음" 반복 6회를 한 문장으로)
#:   configure_library_source    815 →   752  (-63, preset 별 정확한 operation
#:                                              키 나열 — 틀리면 valid_operations
#:                                              로 돌려주므로 상세로)
#:   카탈로그 전체(129개)       42,568 → 41,348 (-1,220)
#: 손대지 않은 것(판단 근거는 최종 보고 참조): get_plot·add_schedule·
#: create_note 는 R3 예외 목록의 안전 문구(식재량 계산 인자, target_name 한
#: 개체 규칙)가 크기를 차지해 옮기지 않았고, respond_to_confirmation·
#: propose_plot_split 은 그 문구 전부가 선택 전(에러 이전) 결정 규칙이라
#: 상세로 미루면 조용한 오답 위험이 커 보류했다.
#: 같은 방법(TestHostSurfaceBudget._host_tokens, 입력 37·출력 106 DB 사본)으로
#: 잰 실측값 — 운영 상한까지 271 남는다.
#:
#: 26-10-08 네 번째 기록(20,903 / 42,891) — list_plots·get_crop_status 의
#: `limit` 을 광고했다(+109). 세 번째 기록 때 숨기고 잘린 응답의 안내문이
#: 알려 주리라 봤는데, Sonnet 이 안내문("limit 을 올려 다시")과 스키마를
#: 대조해 "도구가 설명과 다르다" 고 보고했다. 운영 상한까지 182 남는다.
#:
#: 26-10-10 다섯 번째 기록(20,647 / 41,696) — 구획 단계 6종을 묶음 도구
#: `plot_stage` 하나로 냈다(tool_registry.MCP_FACADES). 같은 날 묶기 전 값은
#: 20,947 / 42,936 이었다(10-08 기록 이후 +44 는 다른 변경). 운영 키는 그 키가
#: 고를 수 있는 3개(확인·일정 변경·되돌리기)만 실어 −300, 설정 전체는 −1,240.
#: 운영 상한까지 438 남는다. 모듈 기록(MODULE_MEASURED_TOKENS)은 카탈로그로
#: 재므로 그대로다 — 안쪽 도구는 카탈로그에 남는다.
#:
#: 26-10-10 여섯 번째 기록(20,211 / 41,260) — 일정 만들기 2종(add_schedule·
#: add_schedule_batch)을 `schedule_add` 로 묶었다(−436 / −436). 고치기·취소
#: 쌍은 묶어도 586 → 567 이라 묶지 않았다. 운영 상한까지 874 남는다.
#:
#: 26-10-10 일곱 번째 기록(20,211 / 40,986) — 공지 쓰기 3종을 `notice` 로 묶었다.
#: 운영 키에는 create_notice 하나만 보여 원래 도구 그대로 나가므로 운영은 그대로,
#: 설정 −274. 보관 쓰기 3종은 0.62 라 묶지 않았다.
#:
#: 26-10-10 여덟 번째 기록(20,802 / 41,577) — 운영에 get_place_overview(장소·농장
#: 현황 한 번에)와 set_tool_profile(이 키의 묶음 바꾸기)을 더했다(+591). 가벼움
#: 묶음(lite)은 따로 잰다(test_mcp_lite_profile, 상한 5,000). 운영 상한까지 283.
#:
#: 26-10-11 아홉 번째 기록(21,631 / 41,577) — 화면 보기·조작(get_screen·
#: screen_action)이 운영에 들어왔다(사용자 결정 — SCREEN_CONTROL_ALLOWANCE 주석).
#: 설정 묶음은 원래 화면 제어 모듈을 포함해 그대로다. 운영 상한까지 154.
#:
#: 26-10-13 열 번째 기록(21,886 / 설정 묶음은 같은 +108) — get_weather_forecast 에
#: place·start 인자를 더했다(+108, FORECAST_PLACE_ALLOWANCE). 직전 기록 21,631 은
#: 그 사이 다른 변경으로 이미 21,766 이었다(이 변경 전 main 실측). 운영 상한까지 9 (rebase 후 다른 변경 +12 포함).
#:
#: 26-10-19 열한 번째 기록(기록값 그대로) — screen_action 에 AI 수신함 카드(post)를
#: 흡수하고 설명·스키마를 상쇄해 순증이 없다(운영 21,685 → 21,680, 설정 44,091 →
#: 44,087 실측, -5/-4). 상한은 올리지 않았다.
#:
#: 26-10-19 열두 번째 기록(기록값 그대로) — screen_action 에 read 액션·attach 인자(AI 카드
#: P1)를 더해 +39(744 → 783)였고, 같은 변경에서 get_plot 의 row_spacing_cm·rows_per_bed
#: 인자 설명 중복 문장을 줄여 상쇄했다. 이 테스트 DB 실측 운영 21,888 → 21,877(-11),
#: lite 5,086 그대로. 상한 21,895·5,100 은 올리지 않았다.
#:
#: 26-10-20 열세 번째 기록(기록값 그대로) — screen_action attach 에 url(AI 카드 P4)을 더해 +4자,
#: 같은 설명의 `their` 를 지워 -6자: 783 → 782토큰(-1), 운영 21,877 → 21,876. lite 는 그대로
#: (help 전용 extra_args). 상한 21,895·5,100 은 올리지 않았다.
OPERATIONS_MEASURED_TOKENS = 21_886
CONFIGURATION_MEASURED_TOKENS = 41_577
RATCHET_SLACK = 1.03
#: 서랍을 다시 켰을 때(AOT_MCP_TOOL_TIERING=1) 운영 키의 상시 노출(카탈로그
#: 추정, 안내문 제외 — 선택 기능이라 예전 방법 그대로 둔다).
TIERED_OPERATIONS_TOKEN_CEILING = 11_500


class TestOperationsBudget(unittest.TestCase):
    """카탈로그로 재는 비교(앱 불필요). 상한은 TestHostSurfaceBudget 이 본다."""

    @staticmethod
    def _tokens(names):
        from aot.tools.tool_execution import _estimate_tokens
        defs = _catalog_definitions()
        # 표에는 카탈로그 밖의 실행 가능 도구도 있다 — 목록에 실리는 것만 잰다.
        return _estimate_tokens(json.dumps(
            [defs[n] for n in sorted(names) if n in defs], ensure_ascii=False))

    def test_configuration_is_larger_than_operations(self):
        ops = self._tokens(R.profile_tools(OPS))
        cfg = self._tokens(R.profile_tools(CFG))
        self.assertGreater(ops, 0)
        self.assertGreater(cfg, ops)

    def test_ceilings_follow_the_baseline(self):
        self.assertEqual(21_895, OPERATIONS_TOKEN_CEILING)
        self.assertLessEqual(OPERATIONS_MEASURED_TOKENS, OPERATIONS_TOKEN_CEILING)
        self.assertLessEqual(CONFIGURATION_MEASURED_TOKENS,
                             CONFIGURATION_TOKEN_CEILING)

    def test_tiered_operations_surface_within_budget(self):
        """서랍 켬(선택 기능)의 운영 키 상시 노출 = core ∩ 운영 + 승인 응답·
        서랍 기구."""
        from aot.tools import tool_execution as te
        names = ({n for n in R.profile_tools(OPS) if R.tier_of(n)[1] == 'core'}
                 | set(te._TIER_EXEMPT_TOOLS))
        tokens = self._tokens(names)
        self.assertLessEqual(tokens, TIERED_OPERATIONS_TOKEN_CEILING,
                             '서랍 켬 운영 표면이 %d 추정 토큰이다' % tokens)


#: 모듈별 크기 래칫(2026-09-29) — 그 모듈 도구 정의의 추정 토큰(카탈로그로
#: 잰다, 앱·안내문 제외). 운영 키에 모듈 M 을 켜면 목록이 대략 이만큼 는다 —
#: 키를 발급하는 사람이 고를 때 보는 숫자이기도 하다(docs ai/overview#tool-profiles).
#: 넘으면(3% 여유) 멈춘다. 늘리는 것이 맞다면 이 숫자를 일부러 고친다(리뷰에서
#: 보이게), 줄었으면 같이 내린다. 26-09-29 첫 기록, 합 23,406 = 설정 전용 전체.
MODULE_MEASURED_TOKENS = {
    'plots': 8_847,
    'map': 1_452,
    'automation': 1_977,
    'devices': 2_501,
    'dashboard': 2_908,
    'library': 4_447,
    'admin': 1_274,
}


class TestModuleBudget(unittest.TestCase):
    """모듈마다 크기를 기록한다 — 한 모듈이 조용히 불어나는 것을 보이게."""

    _tokens = staticmethod(TestOperationsBudget._tokens)

    def test_every_module_is_measured(self):
        self.assertEqual(set(MODULE_MEASURED_TOKENS), set(MODS),
                         '새 모듈이면 MODULE_MEASURED_TOKENS 에 잰 값을 적을 것')

    def test_module_ratchet(self):
        over = []
        for m in MODS:
            tokens = self._tokens(R.module_tools(m))
            self.assertGreater(tokens, 0, m)
            if tokens > int(MODULE_MEASURED_TOKENS[m] * RATCHET_SLACK):
                over.append('%s: %d (기록 %d)' % (m, tokens,
                                                   MODULE_MEASURED_TOKENS[m]))
        self.assertEqual(over, [], '모듈 크기가 기록값의 3%% 를 넘었다 — 의도한 '
                         '것이면 MODULE_MEASURED_TOKENS 를 고칠 것')

    def test_modules_add_up_to_the_configuration_surface(self):
        """모듈로 나눠도 설정 전체의 크기는 그대로다(나누기만 했다)."""
        whole = (self._tokens(R.profile_tools(CFG))
                 - self._tokens(R.profile_tools(OPS)))
        parts = sum(self._tokens(R.module_tools(m)) for m in MODS)
        self.assertLessEqual(abs(whole - parts), 20, (whole, parts))


class TestSchemaRules(unittest.TestCase):
    """줄이기 규칙(설계 §4.1) — 되돌아오면 크기가 조용히 다시 불어난다."""

    def test_native_schemas_do_not_grow_with_devices(self):
        """R1: 장치 id 를 선택지로 싣지 않는다. 장치 140대 현장에서
        get_sensor_reading 하나가 약 3천 추정 토큰이었다."""
        from aot.tools.aot_native_tool_engine import AoTNativeToolEngine as N
        ids = ['%08d-0000-4000-8000-000000000000' % i for i in range(140)]
        for name in ('get_sensor_reading', 'set_output_state'):
            build = getattr(N, '_schema_' + name)
            self.assertEqual(json.dumps(build(ids)), json.dumps(build([])), name)

    def test_no_large_or_uuid_enums(self):
        """R1: 20개 넘는 선택지나 UUID 모양 값은 카탈로그 어디에도 없다."""
        uuid_re = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-')
        hits = []

        def walk(name, node):
            if isinstance(node, dict):
                enum = node.get('enum')
                if isinstance(enum, list) and (
                        len(enum) > 20 or any(isinstance(v, str) and uuid_re.match(v)
                                              for v in enum)):
                    hits.append(name)
                for v in node.values():
                    walk(name, v)
            elif isinstance(node, list):
                for v in node:
                    walk(name, v)
        for name, d in _catalog_definitions().items():
            walk(name, d.get('inputSchema'))
        self.assertEqual(hits, [])

    def test_operations_descriptions_are_short(self):
        """R2: 운영 도구 설명은 300자. 예외는 설계 '검증 1회 반영' 6항의 안전·
        의미 문구(승인 응답의 자가 승인 방지)뿐이다."""
        exempt = {'respond_to_confirmation'}
        defs = _catalog_definitions()
        long_ = sorted('%s(%d)' % (n, len(defs[n]['description']))
                       for n in R.profile_tools(OPS)
                       if n in defs and n not in exempt
                       and len(defs[n]['description']) > 300)
        self.assertEqual(long_, [])

    def test_parameter_descriptions_are_short(self):
        """R3: 인자 설명 100자. 예외는 안전·의미 문구로 남긴 것(target_name 의
        한 개체 규칙, get_plot 의 식재량 계산 인자)과 선택 기준이 되는 측정 이름
        목록이다."""
        exempt = {('add_schedule', 'target_name'), ('create_note', 'target_name'),
                  ('get_plot', 'row_spacing_cm'), ('get_plot', 'plant_spacing_cm'),
                  ('get_plot', 'edge_margin_cm'), ('get_plot', 'bed_pitch_cm'),
                  ('get_plot', 'rows_per_bed'),
                  ('search_devices', 'measurement_type'),
                  ('respond_to_confirmation', 'confirmation_ids')}
        defs = _catalog_definitions()
        long_ = []
        for n in sorted(R.profile_tools(OPS)):
            props = ((defs.get(n) or {}).get('inputSchema') or {}).get('properties') or {}
            for k, v in props.items():
                d = v.get('description') or ''
                if len(d) > 100 and (n, k) not in exempt:
                    long_.append('%s.%s(%d)' % (n, k, len(d)))
        self.assertEqual(long_, [])

    def test_reading_pointer_where_replies_carry_reading(self):
        """B′: 응답에 `_reading` 을 싣는 도구는 설명에 따르라는 한 줄을 둔다 —
        응답에만 있으면 모델이 쓰지 않는다는 기록된 실패가 있다."""
        carriers = {'list_plots', 'get_plot', 'get_zone_sensor_summary',
                    'search_devices', 'get_device_list', 'get_map_equipment',
                    'get_output_state', 'get_crop_status', 'apply_plot_resources',
                    'get_spatial_tree'}
        defs = _catalog_definitions()
        missing = sorted(n for n in carriers if '_reading' not in defs[n]['description'])
        self.assertEqual(missing, [])

    def test_stage_tools_share_one_rule(self):
        """P3: 두 단계 도구가 같은 기준(이미 일어났나)을 말하고 서로를 가리킨다."""
        defs = _catalog_definitions()
        confirm = defs['confirm_plot_stage']['description']
        resched = defs['reschedule_plot_stage']['description']
        self.assertIn('reschedule_plot_stage', confirm)
        self.assertIn('already happened', confirm)
        self.assertIn('confirm_plot_stage', resched)
        self.assertIn('AHEAD', resched)
        self.assertNotIn('nothing to confirm', confirm,
                         'stage_proposal 이 null 이어도 재배자가 말한 전환은 확인한다')
        from aot.tools.aot_data_tool_service import AoTDataToolService as S
        self.assertIn('confirm_plot_stage', S.STAGE_TOOL_RULE)
        self.assertIn('reschedule_plot_stage', S.STAGE_TOOL_RULE)

    def test_multi_target_arguments_are_capped(self):
        """3-F: 여러 대상 인자는 목록이고, 상한을 설명이 말한다."""
        defs = _catalog_definitions()
        for tool, arg in (('get_output_state', 'device_ids'),
                          ('get_sensor_detail', 'loc_ids'),
                          ('get_plot', 'plot_ids'),
                          ('search_notes', 'target_names'),
                          ('get_sensor_reading', 'device_ids')):
            prop = defs[tool]['inputSchema']['properties'][arg]
            self.assertEqual('array', prop['type'], tool)
            self.assertIn('10', prop['description'], tool)


# ---------------------------------------------------------------------------
# 3-b. 상세 기구(2026-09-29) — "가벼운 스키마 + 풍부한 오류".
#
# 몇몇 큰 도구(create_program, add_schedule_batch, configure_sequence_day,
# apply_plot_split, configure_library_source)는 tool_registry._MCP_TOOL_PAYLOADS
# 에 선택 필드 `detail` 을 들고 있다 — 중첩 item 의 전체 모양, 반복 설명의
# 원본을 옮겨 둔 자리다. 아래는 그 기반이 지키는 세 가지 계약이다.
# ---------------------------------------------------------------------------

class TestSchemaDetail(unittest.TestCase):

    @staticmethod
    def _with_detail():
        """`detail` 을 가진 카탈로그 항목들 — 없으면 이 테스트 자체가 헛돈다."""
        return [p for p in R._MCP_TOOL_PAYLOADS if p.get('detail')]

    def test_at_least_one_tool_has_detail(self):
        self.assertGreater(len(self._with_detail()), 0,
                           '상세를 든 도구가 하나도 없다 — 아래 테스트가 아무것도 안 본다')

    def test_detail_never_leaks_into_tools_list(self):
        """(a) `detail` 은 virtual_tools()(tools/list)에 새지 않는다."""
        for entry in R.virtual_tools():
            self.assertNotIn('detail', entry, entry.get('tool_name'))
            self.assertEqual({'tool_name', 'description', 'input_schema'},
                             set(entry), entry.get('tool_name'))

    def test_detail_property_names_match_the_light_schema(self):
        """(c) 가벼운 쪽 속성 이름 = 상세 쪽 속성 이름(둘 다 있는 속성 한정),
        그리고 가벼운 쪽 required ⊆ 상세 쪽 required — 상세로 옮기며 인자
        이름이나 필수 여부가 조용히 바뀌면 안 된다."""
        for payload in self._with_detail():
            name = payload['tool_name']
            detail_schema = payload['detail'].get('input_schema')
            if detail_schema is None:
                continue
            light_props = set(payload['input_schema'].get('properties') or {})
            detail_props = set(detail_schema.get('properties') or {})
            self.assertEqual(light_props, detail_props, name)
            light_req = set(payload['input_schema'].get('required') or [])
            detail_req = set(detail_schema.get('required') or [])
            self.assertLessEqual(light_req, detail_req, name)

    def test_get_tool_detail_returns_the_richer_schema(self):
        """(b, get_tool_detail 경로) 서랍 기구로 콕 집어 물으면 상세가 나온다."""
        from aot.tools import tool_execution as te
        for payload in self._with_detail():
            name = payload['tool_name']
            detail = payload['detail']
            if not detail.get('input_schema'):
                continue
            full = dict(te._tool_schema(name) or {})
            enriched = te._tool_detail(name)
            self.assertIsNotNone(enriched, name)
            self.assertEqual(enriched.get('input_schema'), detail['input_schema'], name)
            # 가벼운 쪽보다 속성이 줄지 않는다(적어도 이름은 다 있다).
            light_props = set(full.get('properties') or {})
            rich_props = set(enriched['input_schema'].get('properties') or {})
            self.assertEqual(light_props, rich_props, name)

    def test_argument_problem_carries_the_detail_schema(self):
        """(b) 인자 문제로 거절될 때 상세가 오류 본문에 실린다 — _pre_gate_validation
        경로(필수 인자 빠짐)와 _dispatch_virtual_tool 경로(핸들러 서명의 필수
        인자 빠짐) 둘 다."""
        from aot.tools import tool_execution as te

        # _pre_gate_validation: add_schedule_batch 의 'entries' 는 스키마도
        # 필수고 핸들러에도 기본값이 없다 — 이 앞단이 잡는다.
        body = te._pre_gate_validation('add_schedule_batch', {'date': '2026-01-01'},
                                       role=None)
        self.assertIsNotNone(body)
        self.assertIn('entries', body['message'])
        self.assertIn('schema', body)
        self.assertEqual(set(body['schema']['properties']),
                         set(R.tool_detail('add_schedule_batch')['input_schema']['properties']))

        # _dispatch_virtual_tool: configure_sequence_day 를 인자 없이 부르면
        # 핸들러 서명에서 day/slots 가 빠졌다고 여기서 잡는다.
        out = te._dispatch_virtual_tool('configure_sequence_day', {'function_id': 'x'})
        self.assertEqual(out['status'], 'error')
        self.assertIn('day', out['message'])
        self.assertIn('slots', out['message'])
        self.assertIn('schema', out)
        self.assertEqual(set(out['schema']['properties']),
                         set(R.tool_detail('configure_sequence_day')['input_schema']['properties']))

    def test_tool_without_detail_gets_no_stray_keys(self):
        """상세가 없는 도구의 오류 본문에는 schema/hint 가 끼어들지 않는다."""
        from aot.tools import tool_execution as te
        self.assertIsNone(R.tool_detail('resolve_target'))
        out = te._dispatch_virtual_tool('resolve_target', {})
        self.assertEqual(out['status'], 'error')
        self.assertIn('target_name', out['message'])
        self.assertNotIn('schema', out)
        self.assertNotIn('hint', out)


# ---------------------------------------------------------------------------
# 4. 서버 안내문·거절 본문 (앱 불필요)
# ---------------------------------------------------------------------------

class TestServerInstructions(unittest.TestCase):

    def setUp(self):
        from aot.tools import tool_execution as te
        self.te = te

    def test_operations_note_names_the_profile_and_where_to_switch(self):
        text = self.te._server_instructions(OPS)
        self.assertIn("'operations' tool profile", text)
        self.assertIn(_SWITCH_PLACE, text)
        # 분야만 말하고 도구 이름은 싣지 않는다.
        cfg_only = R.profile_tools(CFG) - R.profile_tools(OPS)
        self.assertEqual(_name_pattern(cfg_only).findall(text), [])

    def test_note_lists_on_modules_and_each_off_module(self):
        """켠 모듈은 이름만, 꺼진 모듈은 한 줄씩 무엇을 담는지 — 모델이 "X
        모듈이 꺼져 있다" 고 말할 수 있게. 도구 이름은 싣지 않는다."""
        cfg_only = R.profile_tools(CFG) - R.profile_tools(OPS)
        text = self.te._server_instructions('operations+plots+map')
        self.assertIn("'operations+plots+map' tool profile", text)
        self.assertIn('Setup modules on: plots, map.', text)
        for m in MODS:
            line = '- %s: %s' % (m, R.TOOL_MODULE_SUMMARIES[m])
            if m in ('plots', 'map'):
                self.assertNotIn(line, text, m)
            else:
                self.assertIn(line, text, m)
        self.assertIn(_SWITCH_PLACE, text)
        self.assertEqual(_name_pattern(cfg_only).findall(text), [])
        ops = self.te._server_instructions(OPS)
        self.assertNotIn('Setup modules on', ops)
        for m in MODS:
            self.assertIn('- %s: ' % m, ops, m)
        cfg = self.te._server_instructions(CFG)
        self.assertNotIn('Setup modules off', cfg)
        self.assertIn(', '.join(MODS), cfg)
        self.assertEqual(_name_pattern(cfg_only).findall(cfg), [])

    def test_switch_place_follows_the_connection_kind(self):
        """키 연결은 키 화면, 키 없는 OAuth 연결은 설정의 AI 도구 목록."""
        from aot.tools import mcp_auth
        link_place = 'Settings > General > AI Tool List'
        key_role = mcp_auth.RoleInfo(name='Editor', can_write=True, user_id='u',
                                     key_id='k1')
        link_role = mcp_auth.RoleInfo(name='Editor', can_write=True,
                                      user_id='u', link_id=7)
        by_key = self.te._server_instructions(OPS, key_role)
        by_link = self.te._server_instructions(OPS, link_role)
        self.assertIn(_SWITCH_PLACE, by_key)
        self.assertNotIn(link_place, by_key)
        self.assertIn(link_place, by_link)
        self.assertNotIn(_SWITCH_PLACE, by_link)
        # role 이 없으면 기존대로 키 화면.
        self.assertIn(_SWITCH_PLACE, self.te._server_instructions(OPS))
        tool = sorted(R.profile_tools(CFG) - R.profile_tools(OPS))[0]
        body = self.te._profile_refusal_body(tool, OPS, link_role)
        self.assertIn(link_place, body['message'])
        self.assertNotIn(_SWITCH_PLACE, body['message'])
        body = self.te._profile_refusal_body(tool, OPS, key_role)
        self.assertIn(_SWITCH_PLACE, body['message'])

    def test_plots_summary_mentions_assigning_a_program(self):
        self.assertIn('assign to unassigned plots', R.TOOL_MODULE_SUMMARIES['plots'])

    def test_refusal_names_the_module(self):
        from aot.tools import mcp_auth
        editor = mcp_auth.RoleInfo(name='Editor', can_write=True, user_id='u',
                                   can_edit_settings=True, can_use_ai_chat=True,
                                   can_edit_plots=True,
                                   tool_profile='operations+plots')
        body = self.te._profile_refusal('create_function', 'operations+plots',
                                        'mcp_http', role=editor)
        self.assertEqual(body['reason_code'], 'tool_profile')
        self.assertEqual(body['tool_profile'], 'operations+plots')
        self.assertEqual(body['tool_module'], 'automation')
        self.assertIn("'automation' setup module", body['message'])
        self.assertIn('(operations+plots)', body['message'])
        self.assertIn(_SWITCH_PLACE, body['message'])
        self.assertIsNone(self.te._profile_refusal(
            'create_plot', 'operations+plots', 'mcp_http', role=editor))
        # 표에 없는(배정 전) 이름 — 어느 모듈인지 모르므로 "전부" 라고 말한다.
        with mock.patch.object(R, 'is_declared_tool', return_value=True):
            body = self.te._profile_refusal('get_function_doc',
                                            'operations+plots', 'mcp_http',
                                            role=editor)
        self.assertIn('every setup module', body['message'])
        self.assertNotIn('tool_module', body)

    def test_drawer_switch_accepts_common_true_values(self):
        for v, on in (('1', True), ('true', True), ('YES', True), (' On ', True),
                      ('0', False), ('false', False), ('off', False), ('', False),
                      ('2', False)):
            with mock.patch.dict(os.environ, {'AOT_MCP_TOOL_TIERING': v}):
                self.assertIs(on, self.te._tiering_enabled(), repr(v))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('AOT_MCP_TOOL_TIERING', None)
            self.assertFalse(self.te._tiering_enabled())

    def test_unrestricted_has_no_profile_note(self):
        self.assertNotIn('TOOL PROFILE', self.te._server_instructions())
        self.assertNotIn('TOOL PROFILE', self.te._server_instructions(None))

    def test_switch_off_drops_the_note(self):
        with mock.patch.dict(os.environ, {'AOT_MCP_TOOL_PROFILES': '0'}):
            self.assertNotIn('TOOL PROFILE', self.te._server_instructions(OPS))

    def test_drawer_list_follows_the_profile(self):
        with mock.patch.dict(os.environ, {'AOT_MCP_TOOL_TIERING': '1'}):
            ops = self.te._server_instructions(OPS)
            cfg = self.te._server_instructions(CFG)
        # 장치 정의 서랍은 설정 묶음에만 도구가 있다.
        self.assertNotIn('definition (', ops)
        self.assertIn('definition (', cfg)

    def test_refusal_body(self):
        from aot.tools import mcp_auth
        te = self.te
        editor = mcp_auth.RoleInfo(name='Editor', can_write=True, user_id='u',
                                   can_edit_settings=True, can_use_ai_chat=True,
                                   can_edit_plots=True, tool_profile=OPS)
        body = te._profile_refusal('create_function', OPS, 'mcp_http',
                                   role=editor)
        self.assertEqual(body['reason_code'], 'tool_profile')
        self.assertIn('(operations)', body['message'])
        self.assertIn(_SWITCH_PLACE, body['message'])
        # 바꾸는 사람은 키 소유자가 아니라 사용자 편집 권한을 가진 관리자다(F4).
        self.assertIn('administrator (user-edit permission)', body['message'])
        self.assertNotIn('key owner', body['message'])
        self.assertNotIn('key owner', te._server_instructions(OPS))
        # 쓰기 도구의 performed:false 는 실행층이 해석 규칙과 함께 붙인다.
        self.assertNotIn('performed', body)
        self.assertIs(te._profile_refusal('list_device_types', OPS,
                                          'rest')['performed'], False)
        self.assertIsNone(te._profile_refusal('create_function', OPS, 'in_app'))
        self.assertIsNone(te._profile_refusal('create_function', None, 'mcp_http'))
        self.assertIsNone(te._profile_refusal('operate_device', OPS, 'mcp_http'))
        self.assertIsNone(te._profile_refusal('open_drawer', OPS, 'mcp_http'))
        # 모르는 이름은 실행층의 "Unknown tool" 이 답한다.
        self.assertIsNone(te._profile_refusal('no_such_tool_x', OPS, 'mcp_http'))
        self.assertIn('operate_device', te._profile_refusal(
            'set_output_state', CFG, 'mcp_stdio')['message'])

    def test_switch_hint_only_for_profile_refusals(self):
        """조언 전용 모드(write_disabled)는 서버 전체 설정이다 — 묶음을 바꾸라고
        하지 않고, 바꿔도 안 된다고 말한다. 프로필 벤치마크(26-09-24) lat_24:
        운영 키의 모델이 이 거절을 보고 설정 묶음으로 바꾸라고 안내했다."""
        from aot.tools import mcp_auth
        from aot.tools import mcp_safety_gate as gate
        editor = mcp_auth.RoleInfo(name='Editor', can_write=True, user_id='u',
                                   can_edit_settings=True, can_use_ai_chat=True,
                                   can_edit_plots=True, tool_profile=OPS)
        with mock.patch.dict(os.environ, {'AOT_MCP_WRITE_ENABLED': '0'}):
            for tool in ('operate_device', 'create_note'):
                body = gate.role_refusal(tool, editor)
                self.assertEqual('write_disabled', body['reason_code'], tool)
                self.assertNotIn(_SWITCH_PLACE, body['message'], tool)
                self.assertIn('not this key', body['message'], tool)
                self.assertIn('would not change it', body['message'], tool)
        # 전환 안내는 tool_profile 거절에만 있다.
        self.assertIn(_SWITCH_PLACE, self.te._profile_refusal(
            'create_function', OPS, 'mcp_http', role=editor)['message'])
        # 서버 안내문도 전환 안내를 그 경우로 좁힌다.
        text = self.te._server_instructions(OPS)
        self.assertIn("'tool_profile' refusal", text)
        self.assertIn('never for other refusals', text)

    def test_no_switch_hint_when_permissions_block_it_anyway(self):
        """읽기 전용 키의 쓰기 도구 — 묶음을 바꿔도 못 쓰므로 바꾸라고 하지 않는다."""
        from aot.tools import mcp_auth
        readonly = mcp_auth.RoleInfo(name='Editor', can_write=False, user_id='u',
                                     can_edit_settings=False,
                                     can_use_ai_chat=True, can_edit_plots=False,
                                     tool_profile=OPS)
        body = self.te._profile_refusal('create_function', OPS, 'mcp_http',
                                        role=readonly)
        self.assertEqual(body['reason_code'], 'tool_profile')
        self.assertNotIn(_SWITCH_PLACE, body['message'])
        self.assertIn('would not help', body['message'])
        # 읽기 도구는 바꾸면 풀리므로 안내가 붙는다.
        body = self.te._profile_refusal('list_device_types', OPS, 'mcp_http',
                                        role=readonly)
        self.assertIn(_SWITCH_PLACE, body['message'])


# ---------------------------------------------------------------------------
# 5. 앱이 필요한 경로 — 인증·목록·실행·백필
# ---------------------------------------------------------------------------

class _AppFixture(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        # create_app() 이 고른 DB 가 곧 이 픽스처가 만지는 DB 다 — 라이브면 거부.
        from aot.tests._live_db_guard import refuse_live_db
        refuse_live_db()
        from aot.aot_flask.app import create_app
        cls.app = create_app()
        cls.app.config['WTF_CSRF_ENABLED'] = False
        cls.app.config['TESTING'] = True
        cls.ctx = cls.app.app_context()
        cls.ctx.push()
        # 이 클래스가 시작하기 전에 있던 감사 행은 건드리지 않는다. 내부 AI 진입점
        # (`execute_for_agent`)은 에이전트 id 를 'internal-ai' 로 남겨 이름으로는
        # 우리 것을 알아볼 수 없으므로, 시작 시점 이후에 생긴 행도 우리 것으로 센다.
        from aot.aot_flask.extensions import db
        from aot.databases.models import MCPAuditLog
        cls._audit_floor = db.session.query(
            db.func.max(MCPAuditLog.id)).scalar() or 0

    @classmethod
    def tearDownClass(cls):
        cls.ctx.pop()

    def setUp(self):
        from aot.aot_flask.extensions import db
        from aot.config import USER_ROLES
        from aot.databases.models import Role, User
        self.db = db
        # 이 픽스처의 시험들은 옛 표면(안쪽 도구 목록)을 본다 — 기본이 도메인 표면으로 바뀐 뒤에도 고정.
        self._env = mock.patch.dict(os.environ, {
            'AOT_MCP_WRITE_ENABLED': '1', 'AOT_MCP_REQUIRE_AUTH': '1',
            'AOT_MCP_TOOL_PROFILES': '1', 'AOT_MCP_SURFACE': 'legacy'})
        self._env.start()
        self._wipe()
        roles = {}
        for spec in USER_ROLES:
            fields = {k: v for k, v in spec.items() if k not in ('id', 'name')}
            role = Role(name=_PREFIX + spec['name'], **fields)
            db.session.add(role)
            roles[spec['name']] = role
        db.session.commit()
        for name in ('Admin', 'Editor', 'Monitor'):
            db.session.add(User(name=(_PREFIX + name).lower(),
                                role_id=roles[name].id, is_enabled=True))
        db.session.commit()

    def tearDown(self):
        try:
            self._wipe()
        finally:
            self._env.stop()
            self.db.session.remove()

    def _wipe(self):
        from aot.databases.models import (MCPAuditLog, MCPConfirmation, Role,
                                          User, UserAPIKey)
        db = self.db
        db.session.rollback()
        ids = [u.id for u in User.query.filter(
            User.name.like(_PREFIX.lower() + '%')).all()]
        if ids:
            UserAPIKey.query.filter(UserAPIKey.user_id.in_(ids)).delete(
                synchronize_session=False)
        # 이 파일이 만든 행만 — 테이블 전체를 지우면 라이브 DB 의 감사 기록이
        # 사라진다(2026-10-10). 에이전트 id 가 사용자 이름(`proftest*`)을 품거나
        # 승인 대기 시험용 'test-agent' 인 것만 우리 것이다.
        self._mine_audit().delete(synchronize_session=False)
        self._mine_confirmations().delete(synchronize_session=False)
        User.query.filter(User.name.like(_PREFIX.lower() + '%')).delete(
            synchronize_session=False)
        Role.query.filter(Role.name.like(_PREFIX + '%')).delete(
            synchronize_session=False)
        db.session.commit()

    @staticmethod
    def _mine_keys():
        """이 파일의 사용자(`proftest*`)가 가진 키 — 키를 건드리는 시험은 이것만."""
        from aot.databases.models import User, UserAPIKey
        ids = [u.id for u in User.query.filter(
            User.name.like(_PREFIX.lower() + '%')).all()]
        return UserAPIKey.query.filter(UserAPIKey.user_id.in_(ids))

    @staticmethod
    def _service_key_ids(service_id):
        from aot.databases.models import UserAPIKey
        return {k.id for k in UserAPIKey.query.filter(
            UserAPIKey.user_id == service_id).all()}

    @classmethod
    def _mine_audit(cls):
        from aot.databases.models import MCPAuditLog
        return MCPAuditLog.query.filter(
            MCPAuditLog.agent_id.like('%' + _PREFIX.lower() + '%')
            | (MCPAuditLog.id > cls._audit_floor))

    @staticmethod
    def _mine_confirmations():
        from aot.databases.models import MCPConfirmation
        return MCPConfirmation.query.filter(
            MCPConfirmation.agent_id.like('%' + _PREFIX.lower() + '%')
            | (MCPConfirmation.agent_id == 'test-agent'))

    def _user(self, who):
        from aot.databases.models import User
        return User.query.filter(User.name == (_PREFIX + who).lower()).first()

    def _issue(self, who, scope='full', profile=OPS):
        raw = self._user(who).issue_api_key('client', scope, tool_profile=profile)
        self.db.session.commit()
        return base64.b64encode(raw).decode()

    def _auth(self, key):
        from aot.tools import mcp_auth
        ok, _agent, role, err = mcp_auth.authenticate_http({'X-API-KEY': key})
        self.assertTrue(ok, err)
        return role

    def _listed(self, role, tiered=False):
        """그 키가 tools/list 로 **닿는** 도구 이름. 묶음 도구(MCP_FACADES)는
        그 키에 실린 operation(= 안쪽 도구 이름)으로 펼친다 — 묶음 판정의 뜻은
        "무엇을 부를 수 있는가" 이지 "목록 몇 줄인가" 가 아니다."""
        from aot.tools import mcp_auth
        from aot.tools import tool_execution as te
        return te.reachable_tool_names(te._get_all_tools(
            self.app, role=role, tiered=tiered,
            profile=mcp_auth.tool_profile_of(role)))


class TestHostSurfaceBudget(_AppFixture):
    """호스트가 받는 크기 — 그 키의 tools/list 결과 + 그 묶음의 서버 안내문."""

    def _host_tokens(self, profile):
        from aot.tools import tool_execution as te
        role = self._auth(self._issue('Admin', 'full', profile))
        with mock.patch.dict(os.environ, {'AOT_MCP_TOOL_TIERING': '0'}):
            tools = te._get_all_tools(self.app, role=role, profile=profile)
            text = te._server_instructions(profile)
        # annotations(읽기 전용 표시)는 모델에 실리지 않는다 — 빼고 잰다.
        return (te._estimate_tokens(json.dumps(te.model_view(tools),
                                               ensure_ascii=False))
                + te._estimate_tokens(text))

    def test_operations_within_ceiling(self):
        tokens = self._host_tokens(OPS)
        self.assertLessEqual(
            tokens, OPERATIONS_TOKEN_CEILING,
            '운영 키가 받는 목록+안내문이 %d 추정 토큰이다(상한 %d = 기준선 %d 의 '
            '115%%). 도구를 운영으로 올렸거나 설명이 길어졌다 — 도구가 아니라 '
            '설명을 줄일 것: 결과 읽는 법은 응답의 _reading 으로(B′), 설명에는 '
            '고르는 기준과 포인터 한 줄만'
            % (tokens, OPERATIONS_TOKEN_CEILING, BASELINE_HOST_TOKENS))

    def test_configuration_within_ceiling(self):
        tokens = self._host_tokens(CFG)
        self.assertLessEqual(tokens, CONFIGURATION_TOKEN_CEILING,
                             '운영 + 설정 키가 받는 목록+안내문이 %d 추정 토큰이다'
                             % tokens)

    def test_each_module_adds_about_its_measured_size(self):
        """운영 + 모듈 하나인 키 — 운영 키보다 크고, 그 모듈의 기록 크기(래칫
        여유 포함) + 안내문 차이만큼만 크다. 인증부터 목록까지 모듈 묶음 값이
        그대로 흐르는지도 함께 본다."""
        ops = self._host_tokens(OPS)
        for m in MODS:
            with self.subTest(module=m):
                tokens = self._host_tokens(R.compose_tool_profile([m]))
                self.assertGreater(tokens, ops)
                self.assertLessEqual(
                    tokens, ops + int(MODULE_MEASURED_TOKENS[m] * RATCHET_SLACK)
                    + 30)
                self.assertLessEqual(tokens, CONFIGURATION_TOKEN_CEILING)

    def test_ratchet(self):
        """지금 크기에서 3% 넘게 늘면 멈춘다 — 상한 아래라도 조금씩 불어나는
        것을 리뷰에서 보이게 한다. 늘리는 것이 맞으면 *_MEASURED_TOKENS 를
        고친다."""
        for profile, measured in ((OPS, OPERATIONS_MEASURED_TOKENS),
                                  (CFG, CONFIGURATION_MEASURED_TOKENS)):
            tokens = self._host_tokens(profile)
            self.assertLessEqual(
                tokens, int(measured * RATCHET_SLACK),
                '%s 키 표면이 %d 추정 토큰으로 기록값 %d 의 3%% 를 넘었다 — '
                '의도한 것이면 test_mcp_tool_profiles 의 *_MEASURED_TOKENS 를 '
                '고칠 것' % (profile, tokens, measured))


class TestAuthenticationCarriesTheProfile(_AppFixture):

    def test_key_profile_reaches_the_role(self):
        for profile in (OPS, CFG, 'operations+plots+map'):
            with self.subTest(profile=profile):
                role = self._auth(self._issue('Editor', profile=profile))
                self.assertEqual(role.tool_profile, profile)

    def test_unassigned_key_is_operations(self):
        from aot.databases.models import UserAPIKey
        key = self._issue('Editor', profile=CFG)
        self._mine_keys().update({UserAPIKey.tool_profile: None},
                                 synchronize_session=False)
        self.db.session.commit()
        self.assertEqual(self._auth(key).tool_profile, OPS)

    def test_stdio_env_key_carries_the_profile(self):
        from aot.tools import mcp_auth
        key = self._issue('Editor', profile=CFG)
        with mock.patch.dict(os.environ, {'AOT_MCP_API_KEY': key}):
            ok, _agent, role, err = mcp_auth.authenticate_stdio('client')
        self.assertTrue(ok, err)
        self.assertEqual(role.tool_profile, CFG)

    def test_service_account_and_legacy_keys(self):
        from aot.tools import mcp_auth
        service = types.SimpleNamespace(
            auth_provider=mcp_auth.SERVICE_ACCOUNT_PROVIDER)
        person = types.SimpleNamespace(auth_provider='local')
        # 서비스 계정은 행이 없어도(레거시 칸) 제한 없음, 사람의 레거시 키는 운영.
        self.assertEqual(mcp_auth.key_tool_profile(service, None),
                         R.TOOL_PROFILE_UNRESTRICTED)
        self.assertEqual(mcp_auth.key_tool_profile(
            service, types.SimpleNamespace(tool_profile=OPS)),
            R.TOOL_PROFILE_UNRESTRICTED)
        unrestricted = mcp_auth.RoleInfo(
            name='Admin', can_write=True, user_id=None,
            tool_profile=R.TOOL_PROFILE_UNRESTRICTED)
        self.assertIsNone(mcp_auth.tool_profile_of(unrestricted))
        self.assertEqual(mcp_auth.key_tool_profile(person, None), OPS)
        row = types.SimpleNamespace(tool_profile='everything')
        self.assertEqual(mcp_auth.key_tool_profile(person, row), OPS)
        # 모듈 칸 — 운영 키에만 더해지고, 모르는 모듈은 버린다.
        row = types.SimpleNamespace(tool_profile=OPS, tool_modules='map,bogus')
        self.assertEqual(mcp_auth.key_tool_profile(person, row),
                         'operations+map')
        row = types.SimpleNamespace(tool_profile=CFG, tool_modules='map')
        self.assertEqual(mcp_auth.key_tool_profile(person, row), CFG)
        row = types.SimpleNamespace(tool_profile=None, tool_modules='map')
        self.assertEqual(mcp_auth.key_tool_profile(person, row), OPS)

    def test_in_app_snapshot_is_unrestricted(self):
        from aot.tools import mcp_auth
        role = mcp_auth._role_for(mcp_auth.ensure_service_account())
        self.assertIsNone(role.tool_profile)

    def test_auth_off_uses_the_default_profile(self):
        from aot.tools import mcp_auth
        self.assertEqual(mcp_auth.tool_profile_of(None), OPS)
        with mock.patch.dict(os.environ, {'AOT_MCP_DEFAULT_TOOL_PROFILE': CFG}):
            self.assertEqual(mcp_auth.tool_profile_of(None), CFG)
        with mock.patch.dict(os.environ, {'AOT_MCP_TOOL_PROFILES': '0'}):
            self.assertIsNone(mcp_auth.tool_profile_of(None))


class TestListing(_AppFixture):
    """운영/설정 × 전체/읽기 전용 키."""

    _MACHINERY = {'open_drawer', 'get_tool_detail', 'use_tool'}

    def test_operations_full_key(self):
        names = self._listed(self._auth(self._issue('Editor', 'full', OPS)))
        extra = names - self._MACHINERY - R.profile_tools(OPS)
        self.assertEqual(sorted(extra), [])
        for n in ('operate_device', 'modify_function_options', 'submit_advice',
                  'respond_to_confirmation', 'confirm_plot_stage',
                  'modify_sequence_step'):
            self.assertIn(n, names)
        for n in ('create_function', 'list_device_types', 'set_output_state',
                  'list_available_devices', 'configure_sequence_day'):
            self.assertNotIn(n, names)

    def test_configuration_full_key(self):
        names = self._listed(self._auth(self._issue('Editor', 'full', CFG)))
        for n in ('operate_device', 'create_function', 'list_device_types',
                  'modify_sequence_step', 'create_plot'):
            self.assertIn(n, names)
        for n in ('set_output_state', 'list_available_devices'):
            self.assertNotIn(n, names)

    def test_operations_readonly_key(self):
        from aot.tools import mcp_safety_gate as gate
        names = self._listed(self._auth(self._issue('Editor', 'readonly', OPS)))
        self.assertEqual(sorted(names & gate.write_tools()), [])
        self.assertIn('submit_advice', names)   # 조언은 읽기 전용 키에도 열려 있다
        self.assertIn('get_sensor_detail', names)
        self.assertNotIn('list_device_types', names)

    def test_configuration_readonly_key(self):
        from aot.tools import mcp_safety_gate as gate
        names = self._listed(self._auth(self._issue('Editor', 'readonly', CFG)))
        self.assertEqual(sorted(names & gate.write_tools()), [])
        self.assertIn('list_device_types', names)   # 설정 쪽 읽기는 보인다
        self.assertNotIn('create_function', names)

    def test_configuration_adds_to_operations(self):
        ops = self._listed(self._auth(self._issue('Editor', 'full', OPS)))
        cfg = self._listed(self._auth(self._issue('Editor', 'full', CFG)))
        self.assertTrue(ops < cfg)

    def test_tiered_listing_and_drawers_stay_inside_the_profile(self):
        from aot.tools import tool_execution as te
        role = self._auth(self._issue('Editor', 'full', OPS))
        with mock.patch.dict(os.environ, {'AOT_MCP_TOOL_TIERING': '1'}):
            listed = self._listed(role, tiered=None)
            index = te._open_drawer(self.app, {}, role=role, profile=OPS)
            inside = {n for d in index['drawers'] for n in d['tools']}
            opened = te._open_drawer(self.app, {'drawer': 'function'},
                                     role=role, profile=OPS)
            detail = te._get_tool_detail(
                self.app, {'tool_name': 'create_function'}, role=role,
                profile=OPS)
        cfg_only = R.profile_tools(CFG) - R.profile_tools(OPS)
        self.assertEqual(sorted((listed | inside) & cfg_only), [])
        self.assertIn('use_tool', listed)
        opened_names = {t['name'] for t in opened['tools']}
        self.assertIn('modify_function_options', opened_names)
        self.assertNotIn('create_function', opened_names)
        # 묶음 밖 도구의 정의는 "Unknown tool" 이 아니라 호출과 같은 거절이다(F3).
        self.assertEqual(detail['reason_code'], 'tool_profile')
        self.assertIn('administrator (user-edit permission)', detail['message'])

    def test_lookups_outside_the_profile_say_so(self):
        """get_tool_detail·open_drawer 가 묶음 밖을 조용히 비우지 않는다(F3)."""
        from aot.tools import tool_execution as te
        role = self._auth(self._issue('Editor', 'full', OPS))
        drawer = te._open_drawer(self.app, {'drawer': 'definition'}, role=role,
                                 profile=OPS)
        self.assertEqual(drawer['reason_code'], 'tool_profile')
        self.assertIn("'definition' drawer", drawer['message'])
        self.assertIn(_SWITCH_PLACE, drawer['message'])
        retired = te._get_tool_detail(self.app, {'tool_name': 'set_output_state'},
                                      role=role, profile=OPS)
        self.assertIn('operate_device', retired['message'])
        # 모르는 이름은 그대로 Unknown tool.
        unknown = te._get_tool_detail(self.app, {'tool_name': 'no_such_tool_x'},
                                      role=role, profile=OPS)
        self.assertIn('Unknown tool', unknown['error'])
        # 읽기 전용 키 + 쓰기 도구 — 바꿔도 못 쓰니 안내 없이 거절.
        ro = self._auth(self._issue('Editor', 'readonly', OPS))
        body = te._get_tool_detail(self.app, {'tool_name': 'create_function'},
                                   role=ro, profile=OPS)
        self.assertEqual(body['reason_code'], 'tool_profile')
        self.assertNotIn(_SWITCH_PLACE, body['message'])
        # 설정 묶음이면 그대로 연다.
        cfg = self._auth(self._issue('Editor', 'full', CFG))
        opened = te._open_drawer(self.app, {'drawer': 'definition'}, role=cfg,
                                 profile=CFG)
        self.assertGreater(opened['count'], 0)

    def test_in_app_listing_is_unrestricted(self):
        """인앱 AI 의 목록은 도메인 명부다 — 묶음 제한이 없다(설정 도구까지)."""
        from aot.tools import mcp_auth
        from aot.tools import tool_execution as te
        role = mcp_auth._role_for(mcp_auth.ensure_service_account())
        names = {t['name'] for t in te._get_all_tools(self.app, role=role,
                                                      tiered=False)}
        for n in ('create_function', 'set_output_state', 'list_available_devices'):
            self.assertIn(n, names)
        agent_names = {t['name'] for t in te.tools_for_agent(self.app)}
        self.assertIn('configure', agent_names)
        self.assertIn('control', agent_names)

    def test_in_app_listing_is_domain_regardless_of_switches(self):
        """인앱 목록은 외부 표면·서랍 스위치와 무관하게 도메인 명부다(26-11 5단계) —
        옛 도구 이름도 서랍 기구도 없다."""
        from aot.tools import tool_execution as te
        from aot.tools.domain.registry import DOMAIN_TOOLS
        base = {t['name'] for t in te.tools_for_agent(self.app)}
        self.assertTrue(base <= set(DOMAIN_TOOLS), base - set(DOMAIN_TOOLS))
        for env in ({'AOT_MCP_TOOL_TIERING': '1'}, {'AOT_MCP_SURFACE': 'legacy'}):
            with mock.patch.dict(os.environ, env):
                same = {t['name'] for t in te.tools_for_agent(self.app)}
            self.assertEqual(base, same, '스위치 %s 가 인앱 목록을 바꿨다' % env)

    def test_external_listing_has_no_drawer_machinery_by_default(self):
        """서랍을 끈(기본) 외부 목록에는 open_drawer·get_tool_detail·use_tool 이
        없다. 켜면 돌아온다."""
        role = self._auth(self._issue('Editor', 'full', OPS))
        env = {k: v for k, v in os.environ.items() if k != 'AOT_MCP_TOOL_TIERING'}
        with mock.patch.dict(os.environ, env, clear=True):
            names = self._listed(role, tiered=None)
        for n in ('open_drawer', 'get_tool_detail', 'use_tool'):
            self.assertNotIn(n, names)
        self.assertIn('respond_to_confirmation', names)
        self.assertIn('get_plot', names)
        with mock.patch.dict(os.environ, dict(env, AOT_MCP_TOOL_TIERING='1'),
                             clear=True):
            tiered = self._listed(role, tiered=None)
        self.assertIn('open_drawer', tiered)
        self.assertIn('use_tool', tiered)

    def test_switch_off_restores_the_full_surface(self):
        role = self._auth(self._issue('Editor', 'full', OPS))
        with mock.patch.dict(os.environ, {'AOT_MCP_TOOL_PROFILES': '0'}):
            names = self._listed(role)
        self.assertIn('create_function', names)
        self.assertIn('set_output_state', names)


class TestOutOfProfileCalls(_AppFixture):

    def _call(self, tool, role, transport, args=None):
        from aot.tools import mcp_auth
        from aot.tools import tool_execution as te
        out = te._execute_tool(self.app, tool, dict(args or {}),
                               agent_id='user:%s' % _PREFIX.lower(), role=role,
                               scope_user_uuid=getattr(role, 'user_id', None),
                               transport=transport,
                               tool_profile=mcp_auth.tool_profile_of(role))
        return json.loads(out[0]['text'])

    def _last_audit(self):
        from aot.databases.models import MCPAuditLog
        self.db.session.remove()
        return self._mine_audit().order_by(MCPAuditLog.id.desc()).first()

    def test_refused_on_every_external_transport(self):
        from aot.databases.models import MCPConfirmation
        from aot.tools import tool_execution as te
        role = self._auth(self._issue('Editor', 'full', OPS))
        with mock.patch.object(te, '_dispatch_virtual_tool') as run:
            for transport in ('mcp_stdio', 'mcp_http', 'rest'):
                for tool, permission in (('create_function', 'write'),
                                         ('list_device_types', 'read')):
                    with self.subTest(transport=transport, tool=tool):
                        body = self._call(tool, role, transport,
                                          {'name': 'x', 'function_type': 'y'})
                        self.assertEqual(body['status'], 'refused', body)
                        self.assertEqual(body['reason_code'], 'tool_profile')
                        self.assertEqual(body['call_state'], 'refused')
                        self.assertIs(body['performed'], False)
                        self.assertEqual(body['tool_profile'], OPS)
                        self.assertIn('(operations)', body['message'])
                        self.assertIn(_SWITCH_PLACE, body['message'])
                        row = self._last_audit()
                        self.assertEqual(row.tool_name, tool)
                        self.assertEqual(row.call_state, 'refused')
                        self.assertEqual(row.result_summary, 'tool_profile')
                        self.assertEqual(row.transport, transport)
                        self.assertEqual(row.permission, permission)
            run.assert_not_called()
        self.assertEqual(self._mine_confirmations().count(), 0)

    def test_retired_tool_is_refused_for_keys(self):
        role = self._auth(self._issue('Editor', 'full', CFG))
        with mock.patch('aot.tools.aot_native_tool_engine.AoTNativeToolEngine'
                        '.execute') as run:
            body = self._call('set_output_state', role, 'mcp_http',
                              {'device_id': 'x', 'state': 'on'})
            run.assert_not_called()
        self.assertEqual(body['reason_code'], 'tool_profile')
        self.assertIn('operate_device', body['message'])

    def test_use_tool_does_not_bypass(self):
        from aot.tools import tool_execution as te
        role = self._auth(self._issue('Editor', 'full', OPS))
        with mock.patch.object(te, '_dispatch_virtual_tool') as run:
            body = self._call('use_tool', role, 'mcp_http',
                              {'tool_name': 'list_device_types', 'arguments': {}})
            run.assert_not_called()
        self.assertEqual(body['reason_code'], 'tool_profile')
        self.assertTrue(self._last_audit().via_drawer)

    def test_inside_the_profile_runs(self):
        from aot.tools import tool_execution as te
        role = self._auth(self._issue('Editor', 'full', CFG))
        with mock.patch.object(te, '_dispatch_virtual_tool',
                               return_value={'types': []}) as run:
            body = self._call('list_device_types', role, 'mcp_http')
            run.assert_called_once()
        self.assertEqual(body['call_state'], 'executed')

    def test_in_app_is_not_refused(self):
        """인앱 AI 는 같은 실행층을 지나도 묶음으로 막지 않는다."""
        from aot.tools import tool_execution as te
        role = self._auth(self._issue('Editor', 'full', OPS))
        with mock.patch.object(te, '_dispatch_virtual_tool',
                               return_value={'types': []}) as run:
            body = self._call('list_device_types', role, 'in_app')
            run.assert_called_once()
        self.assertEqual(body['call_state'], 'executed')
        # 실제 인앱 진입점 — 묶음을 넘기지 않는다.
        with mock.patch.object(te, '_dispatch_virtual_tool',
                               return_value={'types': []}) as run:
            res = te.execute_for_agent(self.app, 'list_device_types', {})
            run.assert_called_once()
        self.assertEqual(res['status'], 'success', res)

    def test_switch_off_does_not_refuse(self):
        from aot.tools import tool_execution as te
        role = self._auth(self._issue('Editor', 'full', OPS))
        with mock.patch.dict(os.environ, {'AOT_MCP_TOOL_PROFILES': '0'}), \
                mock.patch.object(te, '_dispatch_virtual_tool',
                                  return_value={'types': []}) as run:
            body = self._call('list_device_types', role, 'mcp_http')
            run.assert_called_once()
        self.assertEqual(body['call_state'], 'executed')

    def test_system_brief_names_the_profile(self):
        from aot.tools import tool_execution as te
        role = self._auth(self._issue('Editor', 'full', OPS))
        with mock.patch.object(te, '_dispatch_virtual_tool',
                               side_effect=lambda *a, **k: {'status': 'ok'}):
            body = self._call('get_system_brief', role, 'mcp_http')
            res = te.execute_for_agent(self.app, 'get_system_brief', {})
        self.assertEqual(body['tool_profile']['name'], OPS)
        self.assertIn(_SWITCH_PLACE, body['tool_profile']['note'])
        # 인앱 진입점은 묶음을 넘기지 않으므로 싣지 않는다.
        self.assertNotIn('tool_profile', res['result'])

    def test_stdio_transport_end_to_end(self):
        from aot import aot_mcp_server as srv
        from aot.tools import tool_execution as te
        key = self._issue('Editor', 'full', OPS)
        out = io.StringIO()
        server = srv.StdioMCPServer(self.app, out=out)
        with mock.patch.dict(os.environ, {'AOT_MCP_API_KEY': key}), \
                mock.patch.object(te, '_dispatch_virtual_tool') as run:
            server._handle({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                            'params': {'clientInfo': {'name': 'test'}}})
            server._handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
            server._handle({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                            'params': {'name': 'create_function',
                                       'arguments': {}}})
            run.assert_not_called()
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertIn("'operations' tool profile",
                      lines[0]['result']['instructions'])
        listed = {t['name'] for t in lines[1]['result']['tools']}
        self.assertNotIn('create_function', listed)
        self.assertIn('operate_device', listed)
        body = json.loads(lines[2]['result']['content'][0]['text'])
        self.assertEqual(body['reason_code'], 'tool_profile')


    # --- F1: 인앱 물리 제어가 지나는 서비스 계정 stdio ----------------------

    def _stdio_call(self, key, tool, args):
        from aot import aot_mcp_server as srv
        out = io.StringIO()
        server = srv.StdioMCPServer(self.app, out=out)
        # 서랍을 꺼서 전체 표면을 본다(서랍 안이냐 밖이냐가 아니라 묶음을 본다).
        with mock.patch.dict(os.environ, {'AOT_MCP_API_KEY': key,
                                          'AOT_MCP_TOOL_TIERING': '0'}):
            server._handle({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                            'params': {'clientInfo': {'name': 'test'}}})
            server._handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
            server._handle({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                            'params': {'name': tool, 'arguments': args}})
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        listed = {t['name'] for t in lines[1]['result']['tools']}
        body = json.loads(lines[2]['result']['content'][0]['text'])
        return lines[0]['result']['instructions'], listed, body

    def test_service_account_stdio_can_call_set_output_state(self):
        """PhysicalControlResolver → MCPBridgeService 는 서비스 계정 키로 stdio
        하위 프로세스에 붙어 set_output_state 를 부른다. 묶음이 이 길을 끊으면
        인앱 물리 제어가 통째로 멈춘다(2026-09-24 검토 F1)."""
        from aot.databases.models import UserAPIKey
        from aot.tools import mcp_auth
        from aot.tools import mcp_safety_gate as gate
        service = mcp_auth.ensure_service_account()
        service_id = service.id
        had = self._service_key_ids(service_id)
        key = base64.b64encode(service.issue_api_key('internal')).decode()
        self.db.session.commit()
        # 서비스 계정에는 라이브 키가 이미 있다 — 방금 발급한 것만 지운다.
        self.addCleanup(lambda: (
            self.db.session.rollback(),
            UserAPIKey.query.filter(UserAPIKey.user_id == service_id,
                                    ~UserAPIKey.id.in_(had)).delete(
                synchronize_session=False),
            self.db.session.commit()))
        run = mock.patch('aot.tools.aot_native_tool_engine.AoTNativeToolEngine'
                         '.execute', return_value={'status': 'success'})
        # 승인 게이트는 이 검사의 대상이 아니다(묶음이 먼저 막는지를 본다).
        with run as execute, mock.patch.object(gate, 'gate', return_value=None):
            text, listed, body = self._stdio_call(
                key, 'set_output_state', {'device_id': 'x', 'state': 'on'})
            execute.assert_called_once()
        self.assertNotIn('TOOL PROFILE', text)
        self.assertIn('set_output_state', listed)
        self.assertIn('create_function', listed)
        self.assertNotEqual(body.get('reason_code'), 'tool_profile', body)

        # 사람의 키(운영·설정)는 여전히 못 부른다.
        for profile in (OPS, CFG):
            with self.subTest(profile=profile), run as execute, \
                    mock.patch.object(gate, 'gate', return_value=None):
                _t, listed, body = self._stdio_call(
                    self._issue('Editor', 'full', profile), 'set_output_state',
                    {'device_id': 'x', 'state': 'on'})
                execute.assert_not_called()
                self.assertNotIn('set_output_state', listed)
                self.assertEqual(body['reason_code'], 'tool_profile')

    # --- F3: 묶음 밖 조회는 거절로 기록된다 -----------------------------------

    def test_out_of_profile_lookup_is_audited_as_refused(self):
        role = self._auth(self._issue('Editor', 'full', OPS))
        body = self._call('get_tool_detail', role, 'mcp_http',
                          {'tool_name': 'create_function'})
        self.assertEqual(body['reason_code'], 'tool_profile')
        self.assertEqual(body['call_state'], 'refused')
        self.assertEqual(self._last_audit().result_summary, 'tool_profile')

    # --- F2: 묶음 밖 도구의 승인 요청 ----------------------------------------

    def _pending(self, tool_name, params):
        from aot.databases.models import MCPConfirmation
        row = MCPConfirmation(
            expires_at=datetime.utcnow() + timedelta(seconds=300),
            tool_name=tool_name, params_json=json.dumps(params),
            agent_id='test-agent', status='pending')
        row.save()
        return row.unique_id

    def _status(self, cid):
        from aot.databases.models import MCPConfirmation
        self.db.session.remove()
        return MCPConfirmation.query.filter_by(unique_id=cid).first().status

    def test_pending_list_hides_out_of_profile_tool_names(self):
        cfg_id = self._pending('create_function', {'name': 'x'})
        ops_id = self._pending('operate_device', {'device_id': 'y'})
        role = self._auth(self._issue('Editor', 'full', OPS))
        body = self._call('list_pending_confirmations', role, 'mcp_http')
        items = {i['confirmation_id']: i for i in body['pending']}
        masked, kept = items[cfg_id], items[ops_id]
        self.assertNotIn('tool_name', masked)
        self.assertNotIn('params', masked)
        self.assertEqual(masked['domain'], 'function')
        self.assertIs(masked['can_approve_with_this_key'], False)
        self.assertEqual(kept['tool_name'], 'operate_device')
        self.assertNotIn('create_function', json.dumps(body))
        self.assertIn('out_of_profile_note', body)
        # 설정 묶음 키와 인앱은 가리지 않는다.
        cfg = self._auth(self._issue('Editor', 'full', CFG))
        body = self._call('list_pending_confirmations', cfg, 'mcp_http')
        self.assertEqual({i.get('tool_name') for i in body['pending']},
                         {'create_function', 'operate_device'})
        body = self._call('list_pending_confirmations', role, 'in_app')
        self.assertIn('create_function', json.dumps(body))

    def test_out_of_profile_request_can_be_rejected_not_approved(self):
        role = self._auth(self._issue('Editor', 'full', OPS))
        cid = self._pending('create_function', {'name': 'x'})
        body = self._call('respond_to_confirmation', role, 'mcp_http',
                          {'confirmation_id': cid, 'decision': 'approve'})
        self.assertEqual(body['reason_code'], 'tool_profile', body)
        self.assertEqual(body['call_state'], 'refused')
        self.assertNotIn('create_function', body['message'])
        self.assertIn(_SWITCH_PLACE, body['message'])
        self.assertEqual(self._status(cid), 'pending')
        body = self._call('respond_to_confirmation', role, 'mcp_http',
                          {'confirmation_id': cid, 'decision': 'reject'})
        self.assertEqual(body['status'], 'success', body)
        self.assertEqual(self._status(cid), 'rejected')

    def test_batch_approval_refuses_only_out_of_profile_items(self):
        role = self._auth(self._issue('Editor', 'full', OPS))
        cfg_id = self._pending('create_function', {'name': 'x'})
        ops_id = self._pending('create_note', {'content': 'y'})
        with mock.patch('aot.tools.mcp_safety_gate.approve',
                        return_value={'status': 'success'}) as approve:
            body = self._call('respond_to_confirmation', role, 'mcp_http',
                              {'confirmation_ids': [cfg_id, ops_id],
                               'decision': 'approve'})
        approve.assert_called_once()
        results = {r['confirmation_id']: r for r in body['results']}
        self.assertEqual(results[cfg_id]['reason_code'], 'tool_profile')
        self.assertEqual(results[ops_id]['status'], 'success')

    # --- D1: 보관 안내는 보관할 수 있는 연결에만 -----------------------------

    def _shelve_hint(self, body):
        from aot.tools.tool_execution import KNOWLEDGE_SHELVE_READING
        return KNOWLEDGE_SHELVE_READING in (body.get('_reading') or [])

    def test_knowledge_search_shelve_hint_follows_the_profile(self):
        from aot.tools import tool_execution as te
        with mock.patch.object(te, '_dispatch_virtual_tool',
                               side_effect=lambda *a, **k: {'result': 'none'}):
            ops = self._call('knowledge_search', self._auth(
                self._issue('Editor', 'full', OPS)), 'mcp_http', {'query': 'q'})
            cfg = self._call('knowledge_search', self._auth(
                self._issue('Editor', 'full', CFG)), 'mcp_http', {'query': 'q'})
            cfg_ro = self._call('knowledge_search', self._auth(
                self._issue('Editor', 'readonly', CFG)), 'mcp_http',
                {'query': 'q'})
            monitor = self._call('knowledge_search', self._auth(
                self._issue('Monitor', 'full', CFG)), 'mcp_http', {'query': 'q'})
            in_app = te.execute_for_agent(self.app, 'knowledge_search',
                                          {'query': 'q'})
        self.assertFalse(self._shelve_hint(ops))
        self.assertTrue(self._shelve_hint(cfg))
        self.assertFalse(self._shelve_hint(cfg_ro))
        self.assertFalse(self._shelve_hint(monitor))
        self.assertTrue(self._shelve_hint(in_app['result']), in_app)
        # 설명은 늘리지 않는다 — 이름은 응답에만 있다.
        desc = _catalog_definitions()['knowledge_search']['description']
        self.assertNotIn('knowledge_shelve', desc)


class TestModuleKeys(_AppFixture):
    """운영 + 고른 설정 모듈 키 — 인증부터 목록·실행·안내문·거절까지 같은 값."""

    _call = TestOutOfProfileCalls._call

    def test_configuration_key_lists_what_it_did_before(self):
        """호환 — 기존 'configuration' 키(모듈 칸 NULL)는 운영 + 모듈 전부,
        즉 모듈로 나누기 전과 같은 목록을 받는다. 전부 체크한 키와도 같다."""
        from aot.databases.models import UserAPIKey
        cfg_key = self._issue('Admin', 'full', CFG)
        row = UserAPIKey.query.order_by(UserAPIKey.id.desc()).first()
        self.assertEqual((row.tool_profile, row.tool_modules), (CFG, None))
        cfg = self._listed(self._auth(cfg_key))
        ops = self._listed(self._auth(self._issue('Admin', 'full', OPS)))
        every = self._listed(self._auth(self._issue(
            'Admin', 'full', R.TOOL_PROFILE_SEP.join((OPS,) + MODS))))
        # 도메인 전용 안쪽 도구(DOMAIN_ONLY_TOOLS)는 옛 목록에 싣지 않는다.
        union = (frozenset().union(*(R.module_tools(m) for m in MODS)) | frozenset(R.DOMAIN_PROMOTED_TOOLS)) \
            - R.DOMAIN_ONLY_TOOLS
        self.assertEqual(cfg, every)
        self.assertEqual(cfg - ops, union & _catalog_names())
        # 'configuration' 키의 모듈 칸에 무엇이 남아 있어도 보지 않는다.
        row = self._mine_keys().filter(UserAPIKey.tool_profile == CFG).first()
        row.tool_modules = 'plots'
        self.db.session.commit()
        self.assertEqual(self._listed(self._auth(cfg_key)), cfg)

    def test_module_key_lists_operations_plus_its_modules(self):
        role = self._auth(self._issue('Editor', 'full', 'operations+plots+map'))
        self.assertEqual(role.tool_profile, 'operations+plots+map')
        names = self._listed(role)
        ops = self._listed(self._auth(self._issue('Editor', 'full', OPS)))
        self.assertTrue(ops < names)
        promoted = {n for n, m in R.DOMAIN_PROMOTED_TOOLS.items() if m in ('plots', 'map')}
        self.assertEqual(names - ops, (R.module_tools('plots') | R.module_tools('map') | promoted) & names)
        for n in ('create_plot', 'list_programs', 'nearest'):
            self.assertIn(n, names)
        for n in ('create_function', 'list_device_types', 'create_widget',
                  'set_output_state'):
            self.assertNotIn(n, names)

    def test_calls_follow_the_modules_on_every_transport(self):
        from aot.tools import tool_execution as te
        role = self._auth(self._issue('Editor', 'full', 'operations+plots'))
        with mock.patch.object(te, '_dispatch_virtual_tool',
                               return_value={'programs': []}) as run:
            for transport in ('mcp_stdio', 'mcp_http', 'rest'):
                with self.subTest(transport=transport):
                    body = self._call('create_function', role, transport,
                                      {'name': 'x', 'function_type': 'y'})
                    self.assertEqual(body['reason_code'], 'tool_profile')
                    self.assertEqual(body['tool_module'], 'automation')
                    self.assertEqual(body['tool_profile'], 'operations+plots')
                    self.assertIn("'automation' setup module", body['message'])
                    body = self._call('list_programs', role, transport)
                    self.assertEqual(body['call_state'], 'executed', body)
            self.assertEqual(run.call_count, 3)

    def test_system_brief_names_the_modules(self):
        from aot.tools import tool_execution as te
        role = self._auth(self._issue('Editor', 'full', 'operations+library'))
        with mock.patch.object(te, '_dispatch_virtual_tool',
                               side_effect=lambda *a, **k: {'status': 'ok'}):
            body = self._call('get_system_brief', role, 'mcp_http')
        self.assertEqual(body['tool_profile']['name'], 'operations+library')
        self.assertIn('Setup modules on: library.', body['tool_profile']['note'])

    def test_shelve_hint_follows_the_library_module(self):
        from aot.tools import tool_execution as te
        from aot.tools.tool_execution import KNOWLEDGE_SHELVE_READING
        with mock.patch.object(te, '_dispatch_virtual_tool',
                               side_effect=lambda *a, **k: {'result': 'none'}):
            lib = self._call('knowledge_search', self._auth(self._issue(
                'Editor', 'full', 'operations+library')), 'mcp_http',
                {'query': 'q'})
            plots = self._call('knowledge_search', self._auth(self._issue(
                'Editor', 'full', 'operations+plots')), 'mcp_http',
                {'query': 'q'})
        self.assertIn(KNOWLEDGE_SHELVE_READING, lib.get('_reading') or [])
        self.assertNotIn(KNOWLEDGE_SHELVE_READING, plots.get('_reading') or [])

    def test_stdio_end_to_end(self):
        from aot import aot_mcp_server as srv
        from aot.tools import tool_execution as te
        key = self._issue('Editor', 'full', 'operations+devices')
        out = io.StringIO()
        server = srv.StdioMCPServer(self.app, out=out)
        with mock.patch.dict(os.environ, {'AOT_MCP_API_KEY': key,
                                          'AOT_MCP_TOOL_TIERING': '0'}), \
                mock.patch.object(te, '_dispatch_virtual_tool') as run:
            server._handle({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                            'params': {'clientInfo': {'name': 'test'}}})
            server._handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
            server._handle({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                            'params': {'name': 'create_plot', 'arguments': {}}})
            run.assert_not_called()
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertIn('Setup modules on: devices.',
                      lines[0]['result']['instructions'])
        listed = {t['name'] for t in lines[1]['result']['tools']}
        self.assertIn('create_input', listed)
        self.assertNotIn('create_plot', listed)
        body = json.loads(lines[2]['result']['content'][0]['text'])
        self.assertEqual(body['tool_module'], 'plots')

    def test_partial_modules_drawer_refusal_names_the_module(self):
        from aot.tools import tool_execution as te
        role = self._auth(self._issue('Editor', 'full', 'operations+plots'))
        with mock.patch.dict(os.environ, {'AOT_MCP_TOOL_TIERING': '1'}):
            drawer = te._open_drawer(self.app, {'drawer': 'definition'},
                                     role=role, profile='operations+plots')
        self.assertEqual(drawer['reason_code'], 'tool_profile')
        self.assertIn("'devices'", drawer['message'])
        self.assertIn(_SWITCH_PLACE, drawer['message'])


class TestBackfill(_AppFixture):

    def _audit(self, agent_id, tool, days_ago):
        from aot.databases.models import MCPAuditLog
        self.db.session.add(MCPAuditLog(
            agent_id=agent_id, tool_name=tool,
            timestamp=datetime.utcnow() - timedelta(days=days_ago)))
        self.db.session.commit()

    def _null_all(self, *extra_user_ids):
        """이 테스트의 키만 비운다 — 전부 비우면 라이브 키의 묶음이 날아간다.
        시험이 직접 발급한 서비스 계정 키는 `extra_user_ids` 로 넘긴다."""
        from aot.databases.models import User, UserAPIKey
        mine = [u.id for u in User.query.filter(
            User.name.like(_PREFIX.lower() + '%')).all()] + list(extra_user_ids)
        UserAPIKey.query.filter(UserAPIKey.user_id.in_(mine)).update(
            {UserAPIKey.tool_profile: None}, synchronize_session=False)
        self.db.session.commit()

    def _profiles_of(self, who):
        from aot.databases.models import UserAPIKey
        self.db.session.remove()
        user = self._user(who)
        return {r.tool_profile for r in
                UserAPIKey.query.filter(UserAPIKey.user_id == user.id)}

    def test_agent_id_mapping(self):
        from aot.tools.mcp_auth import agent_id_belongs_to as match
        self.assertTrue(match('user:alice', 'alice'))
        self.assertTrue(match('user:alice/Claude Desktop', 'alice'))
        self.assertFalse(match('user:alice2', 'alice'))
        self.assertFalse(match('user:alic', 'alice'))
        self.assertFalse(match('unauthenticated:alice', 'alice'))
        self.assertFalse(match('alice', 'alice'))
        self.assertFalse(match(None, 'alice'))
        self.assertFalse(match('user:', ''))

    def test_assigns_by_recent_configuration_use(self):
        from aot.tools import mcp_auth
        admin, editor, monitor = (
            (_PREFIX + n).lower() for n in ('Admin', 'Editor', 'Monitor'))
        for who in ('Admin', 'Admin', 'Editor', 'Monitor'):   # Admin 은 키 둘
            self._issue(who)
        self._null_all()
        self._audit('user:%s/Claude' % admin, 'create_function', 10)   # 설정·최근
        self._audit('user:%s' % editor, 'create_input', 120)           # 설정·오래됨
        self._audit('user:%s' % editor, 'operate_device', 5)           # 운영
        self._audit('user:%sx' % monitor, 'create_plot', 3)            # 다른 사람
        self._audit('unauthenticated:%s' % monitor, 'create_plot', 3)  # 자기 신고
        counts = mcp_auth.backfill_key_tool_profiles()
        self.assertEqual(self._profiles_of('Admin'), {CFG})
        self.assertEqual(self._profiles_of('Editor'), {OPS})
        self.assertEqual(self._profiles_of('Monitor'), {OPS})
        self.assertEqual(counts[CFG], 2)
        self.assertGreaterEqual(counts[OPS], 2)

    def test_service_account_keys_become_configuration(self):
        from aot.databases.models import UserAPIKey
        from aot.tools import mcp_auth
        service = mcp_auth.ensure_service_account()
        service_id = service.id
        had = self._service_key_ids(service_id)
        service.issue_api_key('internal')
        self.db.session.commit()
        self.addCleanup(lambda: (
            self.db.session.rollback(),
            UserAPIKey.query.filter(UserAPIKey.user_id == service_id,
                                    ~UserAPIKey.id.in_(had)).delete(
                synchronize_session=False),
            self.db.session.commit()))
        self._null_all(service_id)
        mcp_auth.backfill_key_tool_profiles()
        self.db.session.remove()
        values = {r.tool_profile for r in
                  UserAPIKey.query.filter(UserAPIKey.user_id == service_id)}
        self.assertEqual(values, {CFG})

    def test_is_idempotent_and_keeps_assigned_values(self):
        from aot.databases.models import UserAPIKey
        from aot.tools import mcp_auth
        self._issue('Editor', profile=CFG)             # 이미 배정된 키
        self._issue('Monitor', profile=OPS)
        self._mine_keys().filter(UserAPIKey.tool_profile == OPS).update(
            {UserAPIKey.tool_profile: None}, synchronize_session=False)
        self.db.session.commit()
        first = mcp_auth.backfill_key_tool_profiles()
        second = mcp_auth.backfill_key_tool_profiles()
        self.assertEqual(self._profiles_of('Editor'), {CFG})
        self.assertEqual(self._profiles_of('Monitor'), {OPS})
        self.assertGreaterEqual(first[OPS], 1)
        self.assertEqual(second, {OPS: 0, CFG: 0})


# ---------------------------------------------------------------------------
# 6. 화면 — 발급 선택과 키별 바꾸기
# ---------------------------------------------------------------------------

class TestKeyProfileRoutes(_UsersSubmitAppFixture):

    def setUp(self):
        super().setUp()
        from aot.databases.models import Role, User
        with self.app.app_context():
            role = Role()
            role.name = 'Viewer'
            role.edit_users = False
            role.view_settings = True
            self.db.session.add(role)
            self.db.session.commit()
            viewer = User()
            viewer.name = 'viewer'
            viewer.email = 'viewer@example.com'
            viewer.is_enabled = True
            viewer.is_approved = True
            viewer.role_id = role.id
            viewer.set_password('another correct horse')
            self.db.session.add(viewer)
            self.db.session.commit()
            self._viewer_login = viewer.get_id()

    def _post(self, data, login=None, fresh=True):
        with self.client.session_transaction() as sess:
            sess['_user_id'] = login or self._login_id
            sess['_fresh'] = fresh
        body = {'user_id': self.user_unique_id}
        body.update(data)
        return self.client.post('/settings/users_submit', data=body).get_json()

    def _generate(self, profile=None):
        data = {'api_key_name': 'Client', 'api_key_scope': 'full',
                'user_generate_api_key': 'Generate'}
        if profile is not None:
            data['api_key_tool_profile'] = profile
        return self._post(data)

    def _change(self, key_uid, value, login=None, fresh=True):
        return self._post({'api_key_id': key_uid, 'api_key_profile_value': value,
                           'user_api_key_profile_save': '1'},
                          login=login, fresh=fresh)

    def test_new_key_defaults_to_operations(self):
        payload = self._generate()
        self.assertEqual(payload['data']['messages']['error'], [])
        self.assertEqual(self._active_keys()[0].tool_profile, OPS)

    def test_new_key_can_be_configuration(self):
        self._generate(CFG)
        self.assertEqual(self._active_keys()[0].tool_profile, CFG)

    def test_issue_api_key_narrows_unknown_values(self):
        from aot.databases.models import User
        with self.app.app_context():
            user = User.query.get(self.user_id)
            user.issue_api_key('a', 'full', tool_profile='everything')
            user.issue_api_key('b', 'full')
            self.db.session.commit()
        self.assertEqual({k.tool_profile for k in self._active_keys()}, {OPS})

    def test_change_profile_without_reissuing(self):
        from aot.databases.models import AuditLog
        self._generate()
        key = self._active_keys()[0]
        payload = self._change(key.unique_id, CFG)
        self.assertEqual(payload['data']['messages']['error'], [])
        after = self._active_keys()[0]
        self.assertEqual(after.tool_profile, CFG)
        self.assertEqual(after.key_hash, key.key_hash)      # 같은 키 그대로
        with self.app.app_context():
            row = AuditLog.query.filter(
                AuditLog.action == 'apikey.profile_change').one()
            self.assertIn(OPS, row.before_json)
            self.assertIn(CFG, row.after_json)

    def test_change_requires_user_edit_permission(self):
        self._generate()
        key = self._active_keys()[0]
        payload = self._change(key.unique_id, CFG, login=self._viewer_login)
        self.assertTrue(payload['data']['messages']['error'])
        self.assertEqual(self._active_keys()[0].tool_profile, OPS)

    def test_change_does_not_require_a_fresh_login(self):
        """키 폐기와 같은 문턱(D3) — 발급만 신선한 로그인을 요구한다."""
        self._generate()
        key = self._active_keys()[0]
        payload = self._change(key.unique_id, CFG, fresh=False)
        self.assertEqual(payload['data']['messages']['error'], [])
        self.assertEqual(self._active_keys()[0].tool_profile, CFG)
        issued = self._post({'api_key_name': 'Other', 'api_key_scope': 'full',
                             'user_generate_api_key': 'Generate'}, fresh=False)
        self.assertTrue(issued['data']['messages']['error'])
        self.assertEqual(len(self._active_keys()), 1)


    def test_change_rejects_unknown_values(self):
        self._generate()
        key = self._active_keys()[0]
        payload = self._change(key.unique_id, 'everything')
        self.assertTrue(payload['data']['messages']['error'])
        self.assertEqual(self._active_keys()[0].tool_profile, OPS)

    def test_template_offers_operations_and_modules(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..',
                            'aot_flask', 'templates', 'settings',
                            'user_detail.html')
        with open(path, encoding='utf-8') as fh:
            src = fh.read()
        self.assertIn('api_key_tool_profile', src)
        self.assertIn('name="api_key_tool_modules"', src)
        self.assertIn('user_api_key_profile_save', src)
        self.assertIn("_('Operations (always)')", src)
        # 줄마다 있는 체크박스에 name 을 주면 모든 줄의 값이 함께 전송된다.
        for box in re.findall(r'<input[^>]*data-profile-module[^>]*>', src):
            self.assertNotIn('name=', box)
        self.assertTrue(re.search(r'<input[^>]*data-profile-module', src))

    def _generate_modules(self, modules):
        return self._post({'api_key_name': 'Client', 'api_key_scope': 'full',
                           'api_key_tool_profile': OPS,
                           'api_key_tool_modules': list(modules),
                           'user_generate_api_key': 'Generate'})

    def test_new_key_with_modules(self):
        from aot.databases.models import AuditLog
        payload = self._generate_modules(['map', 'plots'])
        self.assertEqual(payload['data']['messages']['error'], [])
        key = self._active_keys()[0]
        self.assertEqual((key.tool_profile, key.tool_modules),
                         (OPS, 'plots,map'))
        self.assertEqual(key.tool_profile_spec, 'operations+plots+map')
        with self.app.app_context():
            row = AuditLog.query.filter(
                AuditLog.action == 'apikey.issue').order_by(
                AuditLog.id.desc()).first()
            self.assertIn('operations+plots+map', row.detail)

    def test_all_modules_checked_is_configuration(self):
        self._generate_modules(list(MODS) + ['bogus'])
        key = self._active_keys()[0]
        self.assertEqual((key.tool_profile, key.tool_modules), (CFG, None))

    def test_unknown_modules_are_dropped_at_issue(self):
        self._generate_modules(['bogus', 'admin'])
        key = self._active_keys()[0]
        self.assertEqual((key.tool_profile, key.tool_modules), (OPS, 'admin'))

    def test_change_modules_without_reissuing(self):
        import json as _json
        from aot.databases.models import AuditLog
        self._generate_modules(['plots'])
        key = self._active_keys()[0]
        payload = self._change(key.unique_id, 'operations+automation+devices')
        self.assertEqual(payload['data']['messages']['error'], [])
        after = self._active_keys()[0]
        self.assertEqual((after.tool_profile, after.tool_modules),
                         (OPS, 'automation,devices'))
        self.assertEqual(after.key_hash, key.key_hash)
        with self.app.app_context():
            row = AuditLog.query.filter(
                AuditLog.action == 'apikey.profile_change').one()
            before, now = _json.loads(row.before_json), _json.loads(
                row.after_json)
        self.assertEqual(before, {'tool_profile': 'operations+plots',
                                  'tool_modules': ['plots']})
        self.assertEqual(now, {'tool_profile': 'operations+automation+devices',
                               'tool_modules': ['automation', 'devices']})
        # 전부 켜면 설정 묶음, 다 끄면 운영.
        self._change(key.unique_id, R.TOOL_PROFILE_SEP.join((OPS,) + MODS))
        self.assertEqual(self._active_keys()[0].tool_modules, None)
        self.assertEqual(self._active_keys()[0].tool_profile, CFG)
        self._change(key.unique_id, OPS)
        self.assertEqual((self._active_keys()[0].tool_profile,
                          self._active_keys()[0].tool_modules), (OPS, None))

    def test_change_rejects_unknown_modules(self):
        self._generate_modules(['plots'])
        key = self._active_keys()[0]
        payload = self._change(key.unique_id, 'operations+plots+bogus')
        self.assertTrue(payload['data']['messages']['error'])
        self.assertEqual(self._active_keys()[0].tool_modules, 'plots')


class TestServiceAccountKeyScreen(_AppFixture):
    """서비스 계정의 키는 묶음과 무관하다 — 고르는 칸을 숨긴다(F5)."""

    def _render(self, user, service_account):
        from aot.aot_flask.forms import forms_settings
        # 앱 전역 context processor(대시보드·테마 행)는 이 검사와 무관해 건너뛴다.
        with self.app.test_request_context():
            return self.app.jinja_env.get_template(
                'settings/user_detail.html').render(
                user=user, themes=[],
                user_roles=[], user_api_keys=user.active_api_keys(),
                form_mod_user=forms_settings.UserMod(),
                service_account=service_account)

    def test_selector_hidden_for_service_account_keys(self):
        from aot.aot_flask import routes_settings
        self._issue('Editor')
        user = self._user('Editor')
        html = self._render(user, True)
        self.assertNotIn('data-profile-select', html)
        self.assertNotIn('api_key_tool_profile', html)
        self.assertIn('All tools (built-in AI)', html)
        html = self._render(user, False)
        self.assertIn('data-profile-select', html)
        self.assertIn('api_key_tool_profile', html)
        self.assertIn('service_account=is_service_account(user)',
                      inspect.getsource(routes_settings.settings_user_detail))

    def test_key_row_shows_its_modules_checked(self):
        self._issue('Editor', profile='operations+map+admin')
        html = self._render(self._user('Editor'), False)
        checked = set(re.findall(
            r'data-profile-module="(\w+)"\s*checked', html))
        self.assertEqual(checked, {'map', 'admin'})
        self.assertEqual(len(re.findall(r'data-profile-module="', html)),
                         len(MODS))


# ---------------------------------------------------------------------------
# 7. 마이그레이션 p6_75
# ---------------------------------------------------------------------------

_P6_75 = 'p6_75_api_key_tool_profile_20260924'


_P6_80 = 'p6_80_api_key_tool_modules_20260929'


def _load_revision(revision):
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, '..', '..', 'alembic_db', 'alembic', 'versions',
                        revision + '.py')
    spec = importlib.util.spec_from_file_location(revision, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_p6_75():
    return _load_revision(_P6_75)


def _run_migration(mod, fn, engine):
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            getattr(mod, fn)()


def test_p6_75_upgrade_downgrade_is_idempotent(tmp_path):
    import sqlalchemy as sa
    from aot.databases.models import UserAPIKey

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'mig.db'}")
    with engine.begin() as conn:
        # p6_74 시점의 모양 — 묶음 칸이 없다.
        conn.execute(sa.text(
            "CREATE TABLE user_api_key (id INTEGER PRIMARY KEY, "
            "unique_id VARCHAR(36) NOT NULL UNIQUE, user_id INTEGER NOT NULL, "
            "name VARCHAR(64), key_hash VARCHAR(64) NOT NULL UNIQUE, "
            "scope VARCHAR(16) NOT NULL DEFAULT 'full', created_at DATETIME, "
            "revoked_at DATETIME)"))
        conn.execute(sa.text(
            "INSERT INTO user_api_key (unique_id, user_id, key_hash) "
            "VALUES ('k1', 1, 'h1')"))

    def cols():
        return {c['name'] for c in sa.inspect(engine).get_columns('user_api_key')}

    base = cols()
    mod = _load_p6_75()
    for _ in range(2):
        _run_migration(mod, 'upgrade', engine)
        _run_migration(mod, 'upgrade', engine)          # 두 번 올려도 그대로
        assert cols() == base | {'tool_profile'}
        _run_migration(mod, 'downgrade', engine)
        _run_migration(mod, 'downgrade', engine)
        assert cols() == base
    _run_migration(mod, 'upgrade', engine)

    # 모듈 칸(tool_modules)은 뒤에 온 p6_80 의 몫이다.
    assert cols() == {c.name for c in UserAPIKey.__table__.columns} - {
        'tool_modules', 'approval_channel'}      # approval_channel: p7_25
    with engine.connect() as conn:
        row = conn.execute(sa.text(
            "SELECT key_hash, scope, tool_profile FROM user_api_key")).one()
    # 옛 키는 살아 있고 묶음은 비어 있다 — 기동 때 백필이 채운다.
    assert tuple(row) == ('h1', 'full', None)


def test_p6_75_follows_p6_74():
    # 머리(head) 검사는 뒤에 온 마이그레이션의 몫이다(p6_76 은
    # test_calendar_sync_status). 여기서는 사슬의 자리만 본다.
    mod = _load_p6_75()
    assert mod.revision == _P6_75
    assert mod.down_revision == 'p6_74_mcp_audit_quality_20260923'


# ---------------------------------------------------------------------------
# 8. 마이그레이션 p6_80 — 설정 모듈 칸
# ---------------------------------------------------------------------------

def test_p6_80_upgrade_downgrade_is_idempotent(tmp_path):
    import sqlalchemy as sa
    from aot.databases.models import UserAPIKey

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'mig.db'}")
    with engine.begin() as conn:
        # p6_79 시점의 모양 — 묶음 칸은 있고 모듈 칸은 없다.
        conn.execute(sa.text(
            "CREATE TABLE user_api_key (id INTEGER PRIMARY KEY, "
            "unique_id VARCHAR(36) NOT NULL UNIQUE, user_id INTEGER NOT NULL, "
            "name VARCHAR(64), key_hash VARCHAR(64) NOT NULL UNIQUE, "
            "scope VARCHAR(16) NOT NULL DEFAULT 'full', "
            "tool_profile VARCHAR(16), created_at DATETIME, "
            "revoked_at DATETIME)"))
        conn.execute(sa.text(
            "INSERT INTO user_api_key (unique_id, user_id, key_hash, "
            "tool_profile) VALUES ('k1', 1, 'h1', 'configuration'), "
            "('k2', 1, 'h2', 'operations')"))

    def cols():
        return {c['name'] for c in sa.inspect(engine).get_columns('user_api_key')}

    base = cols()
    mod = _load_revision(_P6_80)
    for _ in range(2):
        _run_migration(mod, 'upgrade', engine)
        _run_migration(mod, 'upgrade', engine)
        assert cols() == base | {'tool_modules'}
        _run_migration(mod, 'downgrade', engine)
        _run_migration(mod, 'downgrade', engine)
        assert cols() == base
    _run_migration(mod, 'upgrade', engine)

    assert cols() == {c.name for c in UserAPIKey.__table__.columns} - {
        'approval_channel'}                      # p7_25
    with engine.connect() as conn:
        rows = conn.execute(sa.text(
            "SELECT key_hash, tool_profile, tool_modules FROM user_api_key "
            "ORDER BY id")).all()
    # 기존 키는 그대로 — 모듈 칸은 비어 있고 뜻은 전과 같다(변환 불필요).
    assert [tuple(r) for r in rows] == [('h1', CFG, None), ('h2', OPS, None)]
    assert [R.profile_from_storage(p, m) for _h, p, m in rows] == [CFG, OPS]


def test_p6_80_keeps_its_place_in_the_chain():
    # 헤드인지(ALEMBIC_VERSION 과 같은지)는 단언하지 않는다 — 뒤에 마이그레이션이
    # 붙는 순간 깨진다. 헤드 일치는 check_alembic_head.py 가 본다.
    mod = _load_revision(_P6_80)
    assert mod.revision == _P6_80
    assert mod.down_revision == 'p6_79_conditional_refractory_period_20260930'
