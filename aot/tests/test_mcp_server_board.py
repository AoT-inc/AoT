# coding=utf-8
"""AI 조합 화면(board) 서버 단계 — 설계 `2026-12-02_ai-compose-screen_design.md` §4–§6, 계약 `..._contract.md`.

고정하는 계약:
  1. 파생표: 호출 결과 → board 블록(장소+측정+출력, 측정값, 승인 대기→대상+confirm, 확인 결과→confirm 끝 상태, 기능).
     풀리지 않는 id 는 짐작하지 않고 블록을 만들지 않는다. 오류·모호한 대상은 아무것도 하지 않는다.
  2. 문: 외부 연결 · 화면 `board` 표시 · 따라가기 꺼짐/묻기/자동 · `_show_on_screen='off'`. 묻기는 대화의 첫 명령만 확인 대기.
  3. 소유: 조합 화면이 있으면 server_viz 는 올리지 않고 card.state='on_board', 없으면 지금처럼 올린다.
  4. 큐: 끝나지 않은 같은 대화의 board 명령에 합쳐진다. 공용 분당 한도를 넘으면 조용히 건너뛴다(감사에 한 줄).
  5. 모든 블록이 계약의 키·타입을 지키고, board 의 예외는 도구 응답을 바꾸지 않는다.
"""
import json
import time
import unittest
from unittest import mock

from aot.tools.domain import server_board as sb
from aot.tools.domain import server_viz
from aot.utils import web_presence as wp


def _out(body):
    return [{'type': 'text', 'text': json.dumps(body, ensure_ascii=False)}]


_CTX = {'scope_user_uuid': 'board-u1', 'transport': 'mcp_http', 'tool_profile': None, 'session_key': 's1'}
_ROW = {'browser_key': 'bk-board-1', 'client_state': json.dumps({'board': 1}), 'follow_mode': 'auto'}

_PLACE = {'status': 'success', 'target_id': 'place-1', 'target_type': 'plot',
          'place': {'name': '3포장', 'kind': 'plot'},
          'sensors': {'temperature': {'avg': 24.5, 'unit': 'C', 'unit_label': '°C'},
                      'humidity': {'avg': 61.0, 'unit': 'percent'}}}

_MREF = {'measurement_id': 'm-1', 'measurement': 'temperature', 'unit': 'C', 'device_id': 'dev-1'}
_OREF = {'output_id': 'out-1', 'name': '환기창', 'channel': 'ch-1', 'output_kind': 'switch'}

_CONTRACT = {
    'place': ({}, {'lines': list}),
    'measure': ({'device_id': str, 'measurement_id': str, 'measure_type': str, 'unit': str, 'max_age_s': int},
                {'value': (int, float, type(None))}),
    'output': ({'output_id': str, 'channel': str, 'output_kind': str, 'value_type': str, 'control_kind': str,
                'channel_num': int},
               {'state': (str, int, float, type(None))}),
    'input': ({'input_id': str}, {'active': (bool, type(None))}),
    'function': ({'function_id': str, 'func_kind': str}, {'active': (bool, type(None))}),
    'confirm': ({'confirmation_id': str, 'text': str, 'physical': bool, 'expires_at': str,
                 'output_key': (str, type(None)), 'requested_state': (str, int, float, type(None))},
                {'status': str, 'message': (str, type(None))}),
}


def _check_block(tc, b):
    tc.assertIn(b['kind'], _CONTRACT)
    data_spec, snap_spec = _CONTRACT[b['kind']]
    tc.assertTrue(b['key'].startswith('%s:%s:%s' % (b['kind'], b['target']['type'], b['target']['id'])))
    tc.assertIsInstance(b['label'], str)
    tc.assertIn('at', b['snapshot'])
    tc.assertRegex(b['snapshot']['at'], r'[+-]\d\d:\d\d$')          # 오프셋 있는 ISO
    for k, t in data_spec.items():
        tc.assertIn(k, b['data'], k)
        tc.assertIsInstance(b['data'][k], t, k)
    for k, t in snap_spec.items():
        tc.assertIn(k, b['snapshot'], k)
        tc.assertIsInstance(b['snapshot'][k], t, k)
    if b['kind'] == 'place':
        tc.assertLessEqual(len(b['snapshot']['lines']), 3)


def _blocks(ops):
    return [o['block'] for o in ops if o['op'] == 'upsert']


class DeriveTest(unittest.TestCase):

    def _derive(self, tool, op, body, args=None, **patches):
        base = {'_place_seed': {}, '_measure_ref': None, '_output_ref': None, '_function_ref': None,
                '_confirmation': None, '_resolve_input': None, '_resolve_output': None}
        base.update(patches)
        stack = [mock.patch.object(sb, name, return_value=val) for name, val in base.items()]
        for p in stack:
            p.start()
        try:
            return sb.derive(tool, op, body, args or {})
        finally:
            for p in stack:
                p.stop()

    def test_place_overview_makes_place_block_with_lines(self):
        ops = self._derive('overview', 'place', dict(_PLACE))
        (b,) = _blocks(ops)
        self.assertEqual('place:plot:place-1', b['key'])
        self.assertEqual('3포장', b['label'])
        self.assertEqual([], b['snapshot']['lines'])      # P2: 사실은 서버가 올리는 장소 카드가 말한다 — 같은 사실을 두 번 보이지 않는다
        _check_block(self, b)

    def test_place_seeds_input_function_measure_output_blocks_within_limit(self):
        measures = [sb._measure_block('온습도%d' % i, dict(_MREF, device_id='d%d' % i, measurement_id='m%d' % i), None)
                    for i in range(4)]
        outputs = [sb._output_block(dict(_OREF, output_id='o%d' % i, channel='c%d' % i)) for i in range(3)]
        inputs = [sb._input_block('i%d' % i, '입력%d' % i, i % 2 == 0) for i in range(3)]
        funcs = [sb._function_block({'function_id': 'f%d' % i, 'name': '함수%d' % i, 'func_kind': 'conditional'}, True)
                 for i in range(2)]
        ops = self._derive('overview', 'place', dict(_PLACE),
                           _place_seed={'inputs': inputs, 'measures': measures, 'outputs': outputs, 'functions': funcs})
        blocks = _blocks(ops)
        self.assertLessEqual(len(blocks), sb.MAX_BLOCKS)
        self.assertEqual(1, sum(b['kind'] == 'place' for b in blocks))
        self.assertEqual(3, sum(b['kind'] == 'output' for b in blocks))
        self.assertEqual(3, sum(b['kind'] == 'input' for b in blocks))
        self.assertEqual(2, sum(b['kind'] == 'function' for b in blocks))
        self.assertEqual(4, sum(b['kind'] == 'measure' for b in blocks))
        self.assertEqual({'input_id': 'i0'}, next(b for b in blocks if b['kind'] == 'input')['data'])
        self.assertEqual('conditional', next(b for b in blocks if b['kind'] == 'function')['data']['func_kind'])
        for b in blocks:
            _check_block(self, b)

    def test_place_without_resolved_ids_is_place_only(self):
        self.assertEqual(['place'], [b['kind'] for b in _blocks(self._derive('overview', 'place', dict(_PLACE)))])

    def test_farm_overview_and_errors_do_nothing(self):
        self.assertEqual([], self._derive('overview', 'place', {'status': 'success', 'scope': 'farm'}))
        self.assertEqual([], sb.derive('overview', 'place', {'status': 'success', 'place': {'name': 'x'}}, {}))

    def test_measure_latest_upserts_one_block_per_channel(self):
        body = {'status': 'success', 'device_id': 'dev-1', 'name': '3포장 온습도', 'measurement': 'temperature',
                'value': 26.4, 'unit': 'C',
                'channels': [{'measurement': 'temperature', 'value': 26.4, 'unit': 'C'},
                             {'measurement': 'humidity', 'value': 61.0, 'unit': 'percent'}]}
        refs = {'temperature': dict(_MREF), 'humidity': dict(_MREF, measurement_id='m-2', measurement='humidity')}
        with mock.patch.object(sb, '_measure_ref', side_effect=lambda d, m: refs.get(m)):
            ops = sb.derive('measure', 'latest', body, {})
        blocks = _blocks(ops)
        self.assertEqual(['measure:input:dev-1:m-1', 'measure:input:dev-1:m-2'], [b['key'] for b in blocks])
        self.assertEqual(26.4, blocks[0]['snapshot']['value'])
        self.assertIn('3포장 온습도', blocks[0]['label'])
        for b in blocks:
            _check_block(self, b)

    def test_measure_with_unresolved_measurement_makes_no_block(self):
        body = {'status': 'success', 'device_id': 'dev-1', 'name': 'x', 'measurement': 'mystery', 'value': 1.0,
                'unit': 'x'}
        self.assertEqual([], self._derive('measure', 'latest', body))

    def test_measure_history_resolves_the_device_from_the_target(self):
        body = [{'device_name': '온습도', 'measurement': 'temperature',
                 'readings': [{'t': 'a', 'v': 22.0, 'u': 'C'}, {'t': 'b', 'v': 24.0, 'u': 'C'}]}]
        ops = self._derive('measure', 'history', body, {'target': '온습도'},
                           _resolve_input=('dev-1', '온습도'), _measure_ref=dict(_MREF))
        (b,) = _blocks(ops)
        self.assertEqual(24.0, b['snapshot']['value'])
        _check_block(self, b)

    def test_measure_history_with_several_targets_does_nothing(self):
        body = [{'device_name': 'a', 'measurement': 'temperature', 'readings': [{'t': 'a', 'v': 1.0, 'u': 'C'}]}]
        self.assertEqual([], self._derive('measure', 'history', body, {'target': ['a', 'b']},
                                          _resolve_input=('dev-1', 'a'), _measure_ref=dict(_MREF)))

    def test_device_set_pending_makes_output_and_confirm(self):
        body = {'status': 'pending_approval', 'confirmation_id': 'c-1', 'expires_in_sec': 900,
                'confirm_with_user': 'Turn 환기창 on'}
        conf = {'tool_name': 'operate_device', 'params': {'device_id': 'out-1', 'state': 'on'},
                'status': 'pending', 'result': {}}
        ops = self._derive('control', 'device_set', body, {'target': '환기창', 'state': 'on'},
                           _confirmation=conf, _output_ref=dict(_OREF))
        out, confirm = _blocks(ops)
        self.assertEqual(['output', 'confirm'], [out['kind'], confirm['kind']])
        self.assertEqual(out['key'], confirm['data']['output_key'])
        self.assertEqual('Turn 환기창 on', confirm['data']['text'])      # 게이트의 되읽기, AI 글이 아니다
        self.assertEqual('on', confirm['data']['requested_state'])
        self.assertTrue(confirm['data']['physical'])
        self.assertEqual('pending', confirm['snapshot']['status'])
        self.assertEqual('confirm:approval:c-1', confirm['key'])
        for b in (out, confirm):
            _check_block(self, b)

    def test_device_set_set_value_requests_the_number(self):
        body = {'status': 'pending_approval', 'confirmation_id': 'c-2', 'confirm_with_user': 't'}
        conf = {'tool_name': 'operate_device', 'params': {'device_id': 'out-1', 'state': 'set_value', 'value': 40},
                'status': 'pending', 'result': {}}
        ops = self._derive('control', 'device_set', body, {}, _confirmation=conf,
                           _output_ref=dict(_OREF, output_kind='value'))
        self.assertEqual(40, _blocks(ops)[-1]['data']['requested_state'])

    def test_device_set_executed_directly_updates_output_only(self):
        ops = self._derive('control', 'device_set', {'status': 'success'}, {'target': 'out-1', 'state': 'on'},
                           _output_ref=dict(_OREF))
        self.assertEqual(['output'], [b['kind'] for b in _blocks(ops)])

    def test_device_set_with_unresolved_output_does_nothing(self):
        body = {'status': 'pending_approval', 'confirmation_id': 'c-3', 'confirm_with_user': 't'}
        conf = {'tool_name': 'operate_device', 'params': {'device_id': 'gone'}, 'status': 'pending', 'result': {}}
        self.assertEqual([], self._derive('control', 'device_set', body, {}, _confirmation=conf))

    def test_function_on_pending_makes_function_and_confirm(self):
        body = {'status': 'pending_approval', 'confirmation_id': 'c-4', 'confirm_with_user': 'Activate 환기',
                'expires_in_sec': 900}
        conf = {'tool_name': 'activate_function', 'params': {'function_id': 'fn-1'}, 'status': 'pending',
                'result': {}}
        ops = self._derive('control', 'function_on', body, {}, _confirmation=conf,
                           _function_ref={'function_id': 'fn-1', 'name': '환기', 'active': False})
        fn, confirm = _blocks(ops)
        self.assertEqual('function:function:fn-1', fn['key'])
        self.assertFalse(confirm['data']['physical'])
        self.assertEqual('on', confirm['data']['requested_state'])
        for b in (fn, confirm):
            _check_block(self, b)

    def _confirm(self, row_status, body=None, result=None):
        conf = {'tool_name': 'operate_device', 'params': {'device_id': 'out-1', 'state': 'on'},
                'status': row_status, 'result': result or {}}
        with mock.patch.object(sb, '_confirmation', return_value=conf), \
                mock.patch.object(sb, '_output_ref', return_value=dict(_OREF)), \
                mock.patch.object(sb, '_read_back', return_value='Turn 환기창 on'):
            return _blocks(sb.derive('control', 'confirm', body or {'status': 'success'}, {'target': 'c-1'}))

    def test_confirm_result_executed(self):
        out, confirm = self._confirm('executed')
        self.assertEqual('output', out['kind'])
        self.assertEqual('executed', confirm['snapshot']['status'])
        self.assertEqual('Turn 환기창 on', confirm['data']['text'])
        _check_block(self, confirm)

    def test_confirm_result_unconfirmed_failed_rejected(self):
        self.assertEqual('unconfirmed', self._confirm('executed', {'status': 'success', 'unconfirmed': True})[-1]
                         ['snapshot']['status'])
        failed = self._confirm('failed', {'status': 'error', 'message': 'timeout'})[-1]
        self.assertEqual(('failed', 'timeout'), (failed['snapshot']['status'], failed['snapshot']['message']))
        self.assertEqual('rejected', self._confirm('rejected', {'status': 'success'})[-1]['snapshot']['status'])

    def test_executed_confirm_does_not_carry_the_ai_instruction_text(self):
        """성공 응답의 말은 AI 에게 하는 지시다 — 화면 블록에는 싣지 않는다."""
        _out, confirm = self._confirm('executed', {'status': 'success', 'message': 'Do NOT call the tool again'})
        self.assertIsNone(confirm['snapshot']['message'])

    def test_confirm_still_pending_does_nothing(self):
        self.assertEqual([], self._confirm('pending'))

    def test_other_calls_and_errors_do_nothing(self):
        self.assertEqual([], sb.derive('weather', 'now', {}, {}))
        self.assertEqual([], sb.derive('control', 'device_set', {'status': 'error'}, {}))
        self.assertEqual([], sb.derive('control', 'device_set', {'status': 'needs_disambiguation'}, {}))


class GateTest(unittest.TestCase):

    def setUp(self):
        sb._BOARDED.clear()
        self.queued = []

        def fake_queue(user, key, args, confirmed, now=None):
            self.queued.append({'user': user, 'key': key, 'args': args, 'confirmed': confirmed})
            return 'cid', 'added'
        self.patches = [
            mock.patch.object(wp, 'queue_board', fake_queue),
            mock.patch.object(sb, 'derive', lambda *a, **k: [{'op': 'clear'}]),
            mock.patch('aot.utils.ai_screen_cards.card_auto_enabled', lambda: True),
            mock.patch('aot.tools.screen_follow._pick_screen', self._pick),
            mock.patch.object(wp, 'auto_confirmed', lambda row, now=None: True),
            mock.patch.object(wp, 'has_grant', lambda row, now=None: False),
        ]
        self.row = dict(_ROW)
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def _pick(self, user, now, screen=None, session_key=None):
        return ((self.row, True), None) if self.row else (None, None)

    def _run(self, ctx=None, show=None, tool='control', op='device_set', out=None):
        body = out if out is not None else {'status': 'success'}
        res = _out(body)
        got = sb.post_for(None, tool, op, res, ctx or _CTX, show, {})
        self.assertIs(res, got)                                 # 응답은 그대로
        return got

    def test_auto_mode_queues_one_confirmed_command_with_session(self):
        self._run()
        (q,) = self.queued
        self.assertTrue(q['confirmed'])
        self.assertEqual('bk-board-1', q['key'])
        self.assertEqual('s1', q['args']['session'])
        self.assertEqual(600, q['args']['ttl_s'])

    def test_ask_mode_confirms_only_after_the_first_command_and_a_grant(self):
        self.row['follow_mode'] = 'ask'
        self._run()
        with mock.patch.object(wp, 'has_grant', lambda row, now=None: True):
            self._run()
        self.assertEqual([False, True], [q['confirmed'] for q in self.queued])

    def test_follow_off_screen_is_not_used(self):
        self.row['follow_mode'] = 'off'
        self._run()
        self.assertEqual([], self.queued)

    def test_no_board_flag_in_client_state(self):
        self.row['client_state'] = json.dumps({'page': 'x'})
        self._run()
        self.assertEqual([], self.queued)

    def test_no_screen_picked(self):
        self.row = None
        self._run()
        self.assertEqual([], self.queued)

    def test_not_external_transport_and_no_user(self):
        self._run(ctx=dict(_CTX, transport=None))
        self._run(ctx=dict(_CTX, scope_user_uuid=None))
        self.assertEqual([], self.queued)

    def test_show_off_and_card_setting_off(self):
        self._run(show='off')
        self.assertEqual([], self.queued)
        with mock.patch('aot.utils.ai_screen_cards.card_auto_enabled', lambda: False):
            self._run()
        self.assertEqual([], self.queued)

    def test_failed_lookup_does_nothing(self):
        self._run(out={'status': 'error', 'error': 'x'})
        self.assertEqual([], self.queued)

    def test_rate_limit_skips_with_an_audit_note(self):
        notes = []
        with mock.patch.object(wp, 'queue_board', lambda *a, **k: (None, 'rate')), \
                mock.patch.object(sb, '_audit', notes.append):
            self._run()
        self.assertEqual(['board:skipped rate limited'], notes)

    def test_an_exception_never_changes_the_tool_result(self):
        with mock.patch.object(sb, 'derive', side_effect=RuntimeError('boom')):
            got = self._run()
        self.assertEqual({'status': 'success'}, json.loads(got[0]['text']))

    def test_explaining_lookups_show_blocks_only_when_asked(self):
        """설명용 조회(장소 요약·측정)는 블록을 띄우지 않는다 — `_show_on_screen` 을 명시해서 켰을 때만(26-12-11 1안)."""
        for tool, op in sorted(sb.LOOKUP_OPS):
            with self.subTest(tool=tool, op=op):
                self.queued.clear()
                self._run(tool=tool, op=op)
                self._run(tool=tool, op=op, show='auto')
                self.assertEqual([], self.queued)
                self._run(tool=tool, op=op, show='on')
                self.assertEqual(1, len(self.queued))

    def test_control_and_p3_ops_still_show_blocks(self):
        for tool, op in sorted(sb.OPS - sb.LOOKUP_OPS):
            with self.subTest(tool=tool, op=op):
                self.queued.clear()
                sb.post_for(None, tool, op, _out({'status': 'success'}), _CTX, None, {})   # screen.act 는 한 줄을 덧붙인다
                self.assertEqual(1, len(self.queued))

    def test_ops_outside_the_table_are_ignored(self):
        res = _out({'status': 'success'})
        self.assertIs(res, sb.post_for(None, 'weather', 'now', res, _CTX, None, {}))
        self.assertEqual([], self.queued)


class OwnershipTest(unittest.TestCase):
    _READING = {"status": "success", "device_id": "d1", "name": "3포장 온습도", "measurement": "temperature",
                "timestamp": "2026-11-06T10:00:00+09:00", "value": 26.4, "unit": "°C"}

    def _viz(self, owned):
        posted = []

        def fake_execute(app, name, args, **kw):
            posted.append(name)
            return _out({'status': 'posted', 'card': 'abcd1234'})
        with mock.patch('aot.tools.tool_execution._execute_tool', fake_execute), \
                mock.patch('aot.utils.ai_screen_cards.card_auto_enabled', lambda: True), \
                mock.patch.object(sb, 'owns_values', lambda ctx, show=None, *a: owned):
            got = server_viz.post_for(None, 'measure', 'latest', _out(dict(self._READING)),
                                      {'scope_user_uuid': 'u', 'transport': 'mcp_http', 'tool_profile': None}, None)
        return json.loads(got[0]['text']), posted

    def test_viz_skips_only_when_the_board_owns(self):
        body, posted = self._viz(True)
        self.assertEqual({'state': 'on_board'}, body['card'])
        self.assertEqual([], posted)
        body, posted = self._viz(False)
        self.assertEqual('posted', body['card']['state'])
        self.assertEqual(['screen_action'], posted)

    def test_owns_values_follows_the_same_gates(self):
        row = dict(_ROW)
        with mock.patch('aot.utils.ai_screen_cards.card_auto_enabled', lambda: True), \
                mock.patch('aot.tools.screen_follow._pick_screen', lambda *a, **k: ((row, True), None)):
            self.assertTrue(sb.owns_values(_CTX))
            self.assertFalse(sb.owns_values(_CTX, show='off'))
            self.assertFalse(sb.owns_values(dict(_CTX, transport=None)))
            row['client_state'] = '{}'
            self.assertFalse(sb.owns_values(_CTX))

    def test_owns_values_needs_blocks_to_show(self):
        """board 가 블록을 못 만들면 값 카드를 board 에 넘기지 않는다(화면에 아무것도 안 뜨는 길을 막는다)."""
        row = dict(_ROW)
        with mock.patch('aot.utils.ai_screen_cards.card_auto_enabled', lambda: True), \
                mock.patch('aot.tools.screen_follow._pick_screen', lambda *a, **k: ((row, True), None)):
            with mock.patch.object(sb, 'derive', lambda *a: []):
                self.assertFalse(sb.owns_values(_CTX, 'on', 'measure', 'latest', {}, {}))
            with mock.patch.object(sb, 'derive', lambda *a: [{'op': 'upsert'}]):
                self.assertTrue(sb.owns_values(_CTX, 'on', 'measure', 'latest', {}, {}))
                # 명시하지 않은 설명용 조회는 board 가 맡지 않는다 — 값 카드 한 장이 대신 오른다
                self.assertFalse(sb.owns_values(_CTX, None, 'measure', 'latest', {}, {}))


class QueueTest(unittest.TestCase):
    """실제 `web_presence.db`(시험용 경로)로 합치기와 한도를 본다."""

    def setUp(self):
        self.user = 'board-queue-u'
        self.key = 'board-queue-k'
        conn = wp._connect()
        try:
            with conn:
                conn.execute("DELETE FROM command WHERE user_id=?", (self.user,))
        finally:
            conn.close()

    def _args(self, session, *keys):
        return {'session': session, 'ttl_s': 600,
                'ops': [{'op': 'upsert', 'block': {'key': k, 'kind': 'confirm' if k.startswith('confirm') else 'measure'}}
                        for k in keys]}

    def _rows(self):
        conn = wp._connect()
        try:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM command WHERE user_id=? AND action='board'", (self.user,)).fetchall()]
        finally:
            conn.close()

    def test_unfinished_board_command_is_merged_not_piled_up(self):
        now = time.time()
        cid1, how1 = wp.queue_board(self.user, self.key, self._args('s', 'measure:a'), True, now=now)
        cid2, how2 = wp.queue_board(self.user, self.key, self._args('s', 'measure:b', 'measure:a'), True, now=now + 1)
        self.assertEqual(('added', 'merged', cid1), (how1, how2, cid2))
        (row,) = self._rows()
        self.assertEqual('board', row['source'])
        ops = json.loads(row['args'])['ops']
        self.assertEqual(['measure:b', 'measure:a'], [o['block']['key'] for o in ops])    # 같은 key 는 뒤가 이기고 맨 뒤로

    def test_merge_caps_at_six_dropping_old_non_confirm_blocks(self):
        now = time.time()
        wp.queue_board(self.user, self.key, self._args('s', 'confirm:approval:c', 'measure:1', 'measure:2'), True, now=now)
        wp.queue_board(self.user, self.key, self._args('s', 'measure:3', 'measure:4', 'measure:5', 'measure:6'),
                       True, now=now + 1)
        keys = [o['block']['key'] for o in json.loads(self._rows()[0]['args'])['ops']]
        self.assertEqual(6, len(keys))
        self.assertIn('confirm:approval:c', keys)
        self.assertNotIn('measure:1', keys)

    def test_other_session_replaces_and_clear_resets(self):
        now = time.time()
        wp.queue_board(self.user, self.key, self._args('s', 'measure:a'), True, now=now)
        wp.queue_board(self.user, self.key, self._args('t', 'measure:z'), True, now=now + 1)
        args = json.loads(self._rows()[0]['args'])
        self.assertEqual('t', args['session'])
        self.assertEqual(['measure:z'], [o['block']['key'] for o in args['ops']])
        merged = wp._merge_board_ops(args['ops'], [{'op': 'clear'}] + self._args('t', 'measure:q')['ops'])
        self.assertEqual([{'op': 'clear'}, 'measure:q'], [merged[0], merged[1]['block']['key']])

    def test_finished_command_is_not_merged_into(self):
        now = time.time()
        cid, _ = wp.queue_board(self.user, self.key, self._args('s', 'measure:a'), True, now=now)
        conn = wp._connect()
        try:
            with conn:
                conn.execute("UPDATE command SET status='done' WHERE id=?", (cid,))
        finally:
            conn.close()
        cid2, how = wp.queue_board(self.user, self.key, self._args('s', 'measure:b'), True, now=now + 1)
        self.assertEqual('added', how)
        self.assertNotEqual(cid, cid2)

    def test_over_the_shared_rate_limit_is_skipped(self):
        now = time.time()
        for i in range(wp.RATE_PER_MIN):
            wp.add_command(self.user, 'other-key-%d' % i, 'toast', {}, confirmed=True, now=now)
        self.assertEqual((None, 'rate'), wp.queue_board(self.user, self.key, self._args('s', 'measure:a'), True,
                                                       now=now + 1))
        self.assertEqual([], self._rows())

    def test_client_flag(self):
        self.assertTrue(wp.client_flag({'client_state': '{"board": 1}'}, 'board'))
        self.assertFalse(wp.client_flag({'client_state': '{"board": 0}'}, 'board'))
        self.assertFalse(wp.client_flag({'client_state': 'not json'}, 'board'))
        self.assertFalse(wp.client_flag(None, 'board'))


if __name__ == '__main__':
    unittest.main()


class ControlRequestTest(unittest.TestCase):
    """P3 — 대상(장소·장치)을 준 screen.act / find.controllable / overview.control_state 도 제어 블록을 올린다."""

    _SEED = {
        'outputs': [sb._output_block(dict(_OREF, output_id='o%d' % i, channel='c%d' % i)) for i in range(3)],
        'functions': [sb._function_block({'function_id': 'f1', 'name': '환기', 'func_kind': 'conditional'}, True)],
        'inputs': [sb._input_block('i1', '온습도', True)],
        'measures': [sb._measure_block('온도', dict(_MREF), None)],
    }

    def _derive(self, tool, op, body, args, resolved, **patches):
        base = {'_place_seed': self._SEED, '_device_by_name': None}
        base.update(patches)
        from aot.tools.aot_data_tool_service import AoTDataToolService as S
        ps = [mock.patch.object(sb, n, return_value=v) for n, v in base.items()]
        ps.append(mock.patch.object(S, '_resolve_note_target', side_effect=resolved if isinstance(resolved, Exception)
                                    else None, return_value=None if isinstance(resolved, Exception) else resolved))
        for p in ps:
            p.start()
        try:
            return sb.derive(tool, op, body, args)
        finally:
            for p in ps:
                p.stop()

    def test_act_on_a_place_posts_place_outputs_functions_inputs_without_measures(self):
        ops = self._derive('screen', 'act', {'status': 'success'}, {'target': '3포장'},
                           ('place-1', 'plot', '3포장', None, None))
        kinds = [o['block']['kind'] for o in ops]
        self.assertEqual(['place', 'output', 'output', 'output', 'function', 'input'], kinds)
        self.assertEqual('3포장', ops[0]['block']['label'])
        for o in ops:
            _check_block(self, o['block'])

    def test_lookups_with_a_place_target_post_the_same_blocks(self):
        for tool, op in (('find', 'controllable'), ('overview', 'control_state')):
            ops = self._derive(tool, op, {'status': 'success'}, {'target': '3포장'},
                               ('place-1', 'facility', '3포장', None, None))
            self.assertEqual(6, len(ops), (tool, op))

    def test_act_with_other_actions_or_failures_posts_nothing(self):
        r = ('place-1', 'plot', '3포장', None, None)
        self.assertEqual([], self._derive('screen', 'act', {'status': 'success'},
                                          {'target': '3포장', 'action': 'navigate'}, r))
        self.assertEqual([], self._derive('screen', 'act', {'status': 'error', 'reason_code': 'use_card'},
                                          {'target': '3포장'}, r))
        # 어느 화면인지 모르거나 AI 조작이 꺼진 오류는 아무것도 올리지 않는다(결과에 '카드가 올랐다' 고 적히면 안 된다)
        sink = []
        with mock.patch.object(sb, '_target_screen', return_value=dict(_ROW)), \
                mock.patch.object(sb, 'derive', return_value=[{'op': 'upsert', 'block': {}}]):
            sb._post(None, 'screen', 'act', _out({'status': 'error', 'error': 'Which screen? Several are open'}),
                     _CTX, None, {'target': '3포장'}, sink)
        self.assertEqual([], sink)
        # 지도 위젯이 없어 열기만 실패한 경우에도 제어 카드는 올라간다
        self.assertEqual(6, len(self._derive('screen', 'act', {'status': 'error', 'error': 'No map widget'},
                                             {'target': '3포장'}, r)))
        self.assertEqual([], self._derive('screen', 'act', {'status': 'success'}, {}, r))

    def test_ambiguous_missing_or_out_of_scope_target_posts_nothing(self):
        for resolved in ((None, 'ambiguous', None, None, None), (None, None, None, None, None), PermissionError('x')):
            self.assertEqual([], self._derive('screen', 'act', {'status': 'success'}, {'target': 'x'}, resolved))

    def test_place_without_controls_posts_nothing(self):
        self.assertEqual([], self._derive('screen', 'act', {'status': 'success'}, {'target': '빈곳'},
                                          ('p', 'zone', '빈곳', None, None), _place_seed={'measures': []}))

    def test_act_on_one_output_posts_that_output_block_only(self):
        ops = self._derive('screen', 'act', {'status': 'success'}, {'target': '환기창'},
                           ('out-1', 'output', '환기창', None, None), _output_ref=dict(_OREF))
        self.assertEqual(['output:output:out-1:ch-1'], [o['block']['key'] for o in ops])

    def test_act_on_one_input_posts_that_input_block_only(self):
        ops = self._derive('screen', 'act', {'status': 'success'}, {'target': '온습도'},
                           ('in-1', 'input', '온습도', None, None), _input_row=('온습도', True))
        self.assertEqual(['input:input:in-1'], [o['block']['key'] for o in ops])

    def test_result_tells_the_ai_the_controls_are_on_screen_and_has_no_uuid(self):
        out = sb._tell_posted(_out({'status': 'success', 'done': 'open plot 3포장'}))
        body = json.loads(out[0]['text'])
        self.assertIn('controls are now on the user', body['controls'])
        self.assertEqual('success', body['status'])

    def test_a_name_that_is_exactly_one_device_wins_over_a_same_named_shape(self):
        ops = self._derive('screen', 'act', {'status': 'success'}, {'target': '환기창'},
                           ('shape-1', 'zone', '환기창', None, None), _output_ref=dict(_OREF),
                           _device_by_name=('out-1', 'output', '환기창'))
        self.assertEqual(['output:output:out-1:ch-1'], [o['block']['key'] for o in ops])
