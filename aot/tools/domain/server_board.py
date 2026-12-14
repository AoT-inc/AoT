# -*- coding: utf-8 -*-
"""AI 조합 화면(board) — 한 대화의 조회·제어 호출에서 서버가 화면 블록을 만들어 사용자 브라우저에 보낸다.

설계 정본: `.local/plans/2026-12-02_ai-compose-screen_design.md` §4–§6, 전선 계약: `..._contract.md`.
새 도구·인자 이름은 없다 — 이미 있는 호출(overview.place, measure.latest/history, control.device_set/function_on/off/
confirm)의 결과에서 파생한다. 명령은 `web_presence` 의 명령 대기열에 `board` 한 건으로 들어간다(호출당 하나, 끝나지 않은
같은 화면의 board 명령에는 합쳐진다).

올리는 때(문은 `server_card.skip_reason` 과 같다): 외부 연결 · 사용자 있음 · 화면 도구가 묶음에 있음 · `_show_on_screen`
이 off 가 아님 · 화면 하나가 `screen_follow` 와 같은 방식으로 골라짐 · 그 화면이 동기화로 `board` 를 알려 옴.
따라가기 꺼짐이면 화면이 후보에서 빠져 아무것도 하지 않는다. 묻기(ask)면 대화의 첫 board 명령은 확인 대기로 둔다.

이 모듈은 조회·제어 응답을 **바꾸지 않는다**(값 카드의 주인만 `owns_values` 로 server_viz 에 알린다). 어떤 예외도
도구 응답으로 새지 않는다. 레이블은 결과·DB 의 이름이고 UUID 는 `target`/`data` 에만 있다. 모르는 id 는 짐작하지
않는다 — 풀지 못한 블록은 만들지 않는다.
"""
import json
import logging
import threading
import time

from aot.tools.domain import server_card
from aot.utils import timekit

logger = logging.getLogger(__name__)

TTL_S = 600
MAX_BLOCKS = 14            # P2: 보드는 AI 카드 안에서 스크롤된다 — 장소 조회가 입력·출력·함수를 다 보이도록 넉넉히
MAX_SEED_MEASURE = 4
MAX_SEED_OUTPUT = 3
MAX_SEED_INPUT = 3
MAX_SEED_FUNCTION = 2
MAX_FUNCTION_PROBES = 30   # 장소 소속 id 중 함수인지 풀어 보는 최대 수(풀이마다 DB 조회)
MAX_MEASURE_CHANNELS = 4
PLACE_LINES = 3
MEASURE_MAX_AGE_S = 600
PRIMARY_CHANNELS = ('temperature', 'humidity', 'moisture', 'co2', 'illuminance', 'ph')

#: 이 대화가 이미 board 를 한 번 올렸는가 — 묻기(ask) 모드에서 첫 명령만 확인을 받는다. 메모리뿐(재시작하면 첫 것부터 다시).
_BOARDED = {}
_BOARDED_LOCK = threading.Lock()
_BOARDED_MAX = 512


# ── 문과 화면 고르기 ─────────────────────────────────────────────────────────

def _target_screen(ctx, show, now):
    """board 를 받을 화면 행, 없으면 None. (문 + 화면 고르기 + 그 화면의 `board` 표시)"""
    if server_card.skip_reason(ctx, show) is not None:
        return None
    from aot.tools import screen_follow
    from aot.utils import web_presence as wp
    _how, screen = screen_follow._parse_show(show)
    picked, _problem = screen_follow._pick_screen(ctx.get('scope_user_uuid'), now, screen=screen,
                                                  session_key=ctx.get('session_key'))
    if picked is None:
        return None
    row = picked[0]
    if wp.follow_mode(row) == 'off' or not wp.client_flag(row, 'board'):
        return None
    return row


def owns_values(ctx, show=None, tool=None, op=None, body=None, arguments=None):
    """이 호출의 값 카드(게이지·spark)를 board 가 맡는가 — 맡으면 server_viz 는 올리지 않는다.

    `tool`·`op`·`body` 를 주면 board 가 실제로 블록을 만들 수 있을 때만 맡는다(못 만들면 카드가 대신 올라간다)."""
    if tool is not None and not _wants_board(tool, op, show):
        return False
    try:
        if _target_screen(ctx or {}, show, time.time()) is None:
            return False
        if tool is not None and body is not None:
            return bool(derive(tool, op, body, arguments or {}))
        return True
    except Exception:                                       # noqa: BLE001
        logger.debug('[server_board] ownership check failed', exc_info=True)
        return False


def _first_of_conversation(user, session):
    key = (user, session or '')
    with _BOARDED_LOCK:
        first = key not in _BOARDED
        _BOARDED[key] = time.time()
        if len(_BOARDED) > _BOARDED_MAX:
            for k in sorted(_BOARDED, key=_BOARDED.get)[:_BOARDED_MAX // 2]:
                _BOARDED.pop(k, None)
    return first


# ── 진입점 ───────────────────────────────────────────────────────────────────

#: board 가 보는 호출 — (도구, op).
OPS = frozenset({('overview', 'place'), ('measure', 'latest'), ('measure', 'history'), ('measure', 'output_state'),
                 ('control', 'device_set'), ('control', 'function_on'), ('control', 'function_off'),
                 ('control', 'confirm'),
                 # P3: 사용자가 "제어 장치를 카드로" 라고 한 호출 — 장소·장치를 대상으로 준 조회와 화면 열기도 제어 블록을 올린다.
                 ('screen', 'act'), ('find', 'controllable'), ('overview', 'control_state')})


#: 설명용 조회 — 블록을 띄우지 않는다(26-12-11 사용자 결정 1안 「목적에 따라 띄우기」). AI 가 설명하는 동안 조회마다
#: 장소의 입력·측정·출력·함수 블록(최대 14개, 10분)이 쌓여 화면을 가렸다. 이 조회의 결과는 서버 자동 카드·값 카드 한 장과
#: AI 의 말이 전한다. 블록이 뜨는 것은 제어·승인(control.*)·제어 장치를 보여 달라는 호출(P3)·`_show_on_screen` 을 명시해서
#: 켠 조회뿐이다.
LOOKUP_OPS = frozenset({('overview', 'place'), ('measure', 'latest'), ('measure', 'history'),
                        ('measure', 'output_state')})


def _wants_board(tool, op, show):
    """이 호출이 블록을 띄울 때인가 — 설명용 조회는 사용자가(AI 를 통해) 화면에 보여 달라고 명시했을 때만."""
    if (tool, op) not in OPS:
        return False
    if (tool, op) in LOOKUP_OPS:
        from aot.tools import screen_follow
        return screen_follow.show_is_explicit_on(show)
    return True


def post_for(app, tool, op, out, ctx, show=None, arguments=None):
    """호출 결과 `out` 에서 board 명령을 만들어 큐에 넣는다. 응답은 **언제나 그대로** 돌려준다."""
    if not _wants_board(tool, op, show):
        return out
    sink = []
    try:
        note = _post(app, tool, op, out, ctx or {}, show, arguments or {}, sink)
        if note:
            _audit(note)
    except Exception:                                       # noqa: BLE001
        logger.exception('[server_board] failed')
    if sink and (tool, op) == ('screen', 'act'):
        out = _tell_posted(out)
    return out


def _tell_posted(out):
    """screen.act 가 제어 카드를 올렸으면 AI 가 알도록 한 줄만 덧붙인다(손으로 카드를 또 만들지 않게). 못 하면 그대로."""
    try:
        body = json.loads(out[0]['text'])
        if not isinstance(body, dict):
            return out
        body['controls'] = ("Its controls are now on the user's screen as cards (outputs, functions, inputs "
                            "they can switch). Do not build cards by hand.")
        item = dict(out[0])
        item['text'] = json.dumps(body, ensure_ascii=False)
        return [item] + list(out[1:])
    except Exception:                                       # noqa: BLE001
        return out


def _audit(note):
    try:
        from aot.tools.domain import dispatch
        dispatch._record_screen_outcome(note)
    except Exception:                                       # noqa: BLE001
        logger.debug('[server_board] audit note failed', exc_info=True)


def _post(app, tool, op, out, ctx, show, arguments, sink=None):
    try:
        body = json.loads(out[0]['text'])
    except (TypeError, ValueError, KeyError, IndexError):
        return None
    if not isinstance(body, (dict, list)):
        return None
    failed_only = False
    if isinstance(body, dict) and (body.get('error') or body.get('status') in (
            'error', 'refused', 'rejected', 'expired', 'needs_disambiguation', 'not_found')):
        if (tool, op) == ('screen', 'act'):                 # 지도 위젯이 없어 열기만 실패해도 제어 카드는 올릴 수 있다 — 다른 오류(어느 화면인지 모름·AI 조작 꺼짐 …)는 아니다
            if not str(body.get('error') or '').startswith('No map widget'):
                return None
        elif not (tool == 'control' and op == 'confirm'):   # 확인 결과의 실패는 블록에 실패로 적는다
            return None
        else:
            failed_only = True
    now = time.time()
    row = _target_screen(ctx, show, now)
    if row is None:
        return None
    user = ctx.get('scope_user_uuid')
    ops = server_card.in_user_locale(app, user, lambda: derive(tool, op, body, arguments))
    if failed_only:                                         # 오류 응답은 실행이 실패한 행만 — 남의 id 가 오류로 돌아온 경우는 싣지 않는다
        ops = [o for o in ops if o.get('op') != 'upsert' or o['block']['kind'] != 'confirm'
               or (o['block'].get('snapshot') or {}).get('status') == 'failed']
    if not ops:
        return None
    from aot.utils import web_presence as wp
    first = _first_of_conversation(user, ctx.get('session_key'))
    mode = wp.follow_mode(row)
    if mode == 'ask':
        confirmed = (not first) and wp.has_grant(row, now)
    else:
        confirmed = bool(wp.auto_confirmed(row, now) or wp.has_grant(row, now))
    args = {'session': ctx.get('session_key') or 'default', 'ttl_s': TTL_S, 'ops': ops}
    cid, how = wp.queue_board(user, row['browser_key'], args, confirmed, now=now)
    if cid is None:
        return 'board:skipped rate limited'
    if sink is not None:
        sink.append(cid)
    return None


# ── 파생표(설계 §4) ──────────────────────────────────────────────────────────

def derive(tool, op, body, arguments):
    """(도구, op, 결과) → board ops 목록. 풀리지 않는 것은 비운다(빈 목록 = 아무것도 하지 않음)."""
    if (tool, op) == ('overview', 'place'):
        return _place_ops(body)
    if (tool, op) in (('measure', 'latest'), ('measure', 'history')):
        return _measure_ops(op, body, arguments)
    if (tool, op) == ('measure', 'output_state'):
        return _output_state_ops(body)
    if (tool, op) in (('screen', 'act'), ('find', 'controllable'), ('overview', 'control_state')):
        return _controls_ops(tool, op, body, arguments)
    if tool == 'control' and op == 'confirm':
        return _confirm_ops(body, arguments)
    if tool == 'control' and op in ('device_set', 'function_on', 'function_off'):
        return _control_ops(op, body, arguments)
    return []


def _now_iso():
    return timekit.iso_utc(timekit.utc_now())


def _block(kind, ttype, tid, label, snapshot, data, channel=None):
    key = '%s:%s:%s' % (kind, ttype, tid) + ((':%s' % channel) if channel not in (None, '') else '')
    target = {'type': ttype, 'id': tid}
    if channel not in (None, ''):
        target['channel'] = channel
    return {'key': key, 'kind': kind, 'target': target, 'label': str(label or ''),
            'snapshot': dict(snapshot, at=_now_iso()), 'data': data}


def _upsert(block):
    return {'op': 'upsert', 'block': block}


def _num_or_none(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


# 장소 -------------------------------------------------------------------------

def _place_ops(body):
    if not isinstance(body, dict) or body.get('scope') == 'farm':
        return []
    tid, ttype = body.get('target_id'), body.get('target_type')
    name = server_card._name_of(body)
    if not (tid and ttype and name):
        return []
    # P2: 사실(요약 줄)은 서버가 올리는 장소 카드가 이미 말한다 — 보드 장소 블록은 이름과 [지도에서 보기]만 둔다(같은 사실을 두 번 보이지 않는다).
    place = _block('place', str(ttype), str(tid), name, {'lines': []}, {})
    seeds = _place_seed(str(tid))
    parts = [place] + seeds.get('inputs', []) + seeds.get('measures', []) + seeds.get('outputs', []) \
        + seeds.get('functions', [])
    return [_upsert(b) for b in parts[:MAX_BLOCKS]]


# 제어 블록 요청(P3) -----------------------------------------------------------

_CONTROL_ACTS = (None, '', 'open_map_item', 'highlight')


def _controls_ops(tool, op, body, arguments):
    """대상(장소·구획·출력·입력 이름/id)을 준 조회·화면 열기 → 그 대상의 제어 블록.

    새 이름 없이 기존 호출에 얹는다: screen.act(대상만 — 열기), find.controllable(place), overview.control_state(시설).
    장치가 상한(출력 3·함수 2·입력 3·전체 14)을 넘으면 도구 결과가 쓰는 순서(`_place_seed` — 입력 이름순·장치 목록순)의 앞쪽이다."""
    if not isinstance(arguments, dict):
        return []
    if (tool, op) == ('screen', 'act'):
        if arguments.get('action') not in _CONTROL_ACTS or not isinstance(body, dict) \
                or body.get('reason_code') in ('registry_check_failed', 'use_card'):
            return []
    ref = arguments.get('target')
    if not isinstance(ref, str) or not ref.strip():
        return []
    try:
        from aot.tools.aot_data_tool_service import AoTDataToolService as S
        dev = _device_by_name(ref.strip())
        if dev:                                             # 이름이 장치와 같은 지도 도형이 있어도 장치를 부른 것이다
            tid, ttype, name = dev[0], dev[1], dev[2]
        else:
            tid, ttype, name, _la, _ln = S._resolve_note_target(ref.strip())
    except Exception:                                       # noqa: BLE001 — 범위 밖·모호·없음: 짐작하지 않는다
        logger.debug('[server_board] control target not resolved', exc_info=True)
        return []
    if not tid or ttype in (None, 'ambiguous'):
        return []
    tid = str(tid)
    if ttype == 'output':
        ref_o = _output_ref(tid)
        return [_upsert(_output_block(ref_o))] if ref_o else []
    if ttype == 'input':
        row = _input_row(tid)
        return [_upsert(_input_block(tid, row[0], row[1]))] if row else []
    if ttype not in ('site', 'zone', 'facility', 'plot'):
        return []
    seeds = _place_seed(tid)
    parts = [_block('place', str(ttype), tid, name or '', {'lines': []}, {})] + seeds.get('outputs', []) \
        + seeds.get('functions', []) + seeds.get('inputs', [])
    if len(parts) < 2:                                       # 제어할 것이 없으면 장소 블록만 덩그러니 올리지 않는다
        return []
    return [_upsert(b) for b in parts[:MAX_BLOCKS]]


def _device_by_name(ref):
    """id 나 이름이 정확히 하나의 출력·입력을 가리키면 (id, 종류, 이름), 아니면 None."""
    try:
        from aot.databases.models import Output
        from aot.databases.models.input import Input
        hits = []
        for model, kind in ((Output, 'output'), (Input, 'input')):
            rows = model.query.filter((model.unique_id == ref) | (model.name == ref)).all()
            hits += [(r.unique_id, kind, r.name or ref) for r in rows]
        return hits[0] if len(hits) == 1 else None
    except Exception:                                       # noqa: BLE001
        return None


def _input_row(input_id):
    try:
        from aot.databases.models.input import Input
        from aot.services.resolvers.device_resolver import ai_excluded
        r = Input.query.filter_by(unique_id=input_id).first()
        if r is None or ai_excluded(r):
            return None
        return (r.name or r.device or r.unique_id, bool(r.is_activated))
    except Exception:                                       # noqa: BLE001
        return None


def _place_seed(place_id):
    """장소 안 장치 → {'inputs','measures','outputs','functions': [블록…]}. 소속·id 를 못 풀면 빈 dict(장소 블록만)."""
    try:
        from aot.tools.aot_native_tool_engine import AoTNativeToolEngine as E
        members = E._place_members(place_id)
        if not members:
            return {}
        devices = [d for d in E._get_ai_devices() if d['device_id'] in members]
    except Exception:                                       # noqa: BLE001
        logger.debug('[server_board] place seed failed', exc_info=True)
        return {}
    measures, outputs, inputs, functions = [], [], [], []
    known = set()
    for d in devices:
        known.add(d['device_id'])
        if d['kind'] == 'input' and len(measures) < MAX_SEED_MEASURE:
            ref = _primary_measure_ref(d['device_id'])
            if ref:
                measures.append(_measure_block(d['name'], ref, None))
        elif d['kind'] == 'output' and len(outputs) < MAX_SEED_OUTPUT:
            ref = _output_ref(d['device_id'])
            if ref:
                outputs.append(_output_block(ref))
    inputs = _input_blocks(members)
    known.update(b['target']['id'] for b in inputs)
    functions = _function_blocks(members, known)
    return {'inputs': inputs, 'measures': measures, 'outputs': outputs, 'functions': functions}


# 입력(켜기·끄기) --------------------------------------------------------------

def _input_blocks(members):
    """장소 소속 중 입력 장치 → input 블록(켜진 것도 꺼진 것도 — 꺼진 입력을 카드에서 켤 수 있어야 한다). AI 판단 제외 장치는 뺀다."""
    try:
        from aot.databases.models.input import Input
        from aot.services.resolvers.device_resolver import ai_excluded
        rows = Input.query.filter(Input.unique_id.in_(list(members))).order_by(Input.name).all()
        out = []
        for r in rows:
            if ai_excluded(r):
                continue
            out.append(_input_block(r.unique_id, r.name or r.device or r.unique_id, bool(r.is_activated)))
            if len(out) >= MAX_SEED_INPUT:
                break
        return out
    except Exception:                                       # noqa: BLE001
        logger.debug('[server_board] input seed failed', exc_info=True)
        return []


def _input_block(input_id, name, active=None):
    return _block('input', 'input', str(input_id), name, {'active': active if isinstance(active, bool) else None},
                  {'input_id': str(input_id)})


def _function_blocks(members, known):
    """장소 소속 id 중 함수(조건부·트리거·PID·사용자 함수)로 풀리는 것만 function 블록으로. 풀이는 상한까지만."""
    out = []
    try:
        probes = [m for m in sorted(members) if m not in known][:MAX_FUNCTION_PROBES]
    except Exception:                                       # noqa: BLE001
        return out
    for mid in probes:
        ref = _function_ref(str(mid))
        if ref and ref.get('func_kind'):
            out.append(_function_block(ref, ref.get('active')))
            if len(out) >= MAX_SEED_FUNCTION:
                break
    return out


def _output_state_ops(body):
    """measure.output_state — 응답이 가리키는 출력(들)을 output 블록으로(id 를 풀 수 있는 것만)."""
    items = body.get('results') if isinstance(body, dict) and isinstance(body.get('results'), list) else \
        ([body] if isinstance(body, dict) else [])
    ops = []
    for it in items[:MAX_SEED_OUTPUT]:
        if isinstance(it, dict) and it.get('device_id'):
            ref = _output_ref(str(it['device_id']))
            if ref:
                ops.append(_upsert(_output_block(ref)))
    return ops


# 측정값 -----------------------------------------------------------------------

def _measure_refs(device_id):
    """장치 → 켜진 측정 정의들 [{measurement_id, measurement, unit}] (DB). 실패하면 빈 목록."""
    try:
        from aot.databases.models import DeviceMeasurements
        rows = DeviceMeasurements.query.filter_by(device_id=device_id, is_enabled=True).order_by(
            DeviceMeasurements.id).all()
        return [{'measurement_id': r.unique_id, 'measurement': r.measurement or '', 'unit': r.unit or '',
                 'device_id': device_id} for r in rows]
    except Exception:                                       # noqa: BLE001
        logger.debug('[server_board] measurement lookup failed', exc_info=True)
        return []


def _primary_measure_ref(device_id):
    refs = _measure_refs(device_id)
    for word in PRIMARY_CHANNELS:
        for r in refs:
            if word in r['measurement'].lower():
                return r
    return refs[0] if refs else None


def _measure_ref(device_id, measurement):
    """장치+측정 이름 → 측정 정의 하나. 이름이 겹치거나 없으면 None(짐작하지 않는다)."""
    hits = [r for r in _measure_refs(device_id) if r['measurement'] == str(measurement)]
    return hits[0] if len(hits) == 1 else None


def _unit_text(unit, measurement=None):
    from aot.tools.domain import display_names, server_viz
    sym = None
    try:
        sym = display_names.names(measurement, unit)[1]
    except Exception:                                       # noqa: BLE001
        pass
    return sym or server_viz._unit_disp(unit) or ''


def _measure_block(device_name, ref, value, unit=None):
    label = ('%s %s' % (device_name, server_card._measure(ref['measurement']))).strip() if device_name \
        else server_card._measure(ref['measurement'])
    data = {'device_id': ref['device_id'], 'measurement_id': ref['measurement_id'], 'measure_type': 'input',
            'unit': unit if unit is not None else _unit_text(ref['unit'], ref['measurement']),
            'max_age_s': MEASURE_MAX_AGE_S}
    return _block('measure', 'input', ref['device_id'], label, {'value': _num_or_none(value)}, data,
                  channel=ref['measurement_id'])


def _input_devices(op, body, arguments):
    """measure 결과 → [(device_id, device_name, {측정이름: (값, 단위)})]. 대상이 하나로 풀리지 않으면 빈 목록."""
    rows = []
    if op == 'latest':
        items = body.get('results') if isinstance(body, dict) and isinstance(body.get('results'), list) else \
            ([body] if isinstance(body, dict) else [])
        for it in items:
            if not isinstance(it, dict) or not it.get('device_id'):
                continue
            chans = it.get('channels') if isinstance(it.get('channels'), list) else [it]
            vals = {c.get('measurement'): (c.get('value'), c.get('unit_label') or c.get('unit'))
                    for c in chans if isinstance(c, dict) and c.get('measurement')}
            rows.append((str(it['device_id']), it.get('name'), vals))
        return rows
    # history — 행에는 장치 id 가 없다: 호출의 대상 이름을 공용 해석으로 푼다(모호하면 비운다).
    series = body if isinstance(body, list) else (body.get('results') if isinstance(body, dict) else None)
    series = [s for s in (series or ()) if isinstance(s, dict) and 'readings' in s]
    tokens = arguments.get('target')
    tokens = tokens if isinstance(tokens, list) else ([tokens] if tokens else [])
    if len(tokens) != 1 or not series:
        return []
    found = _resolve_input(str(tokens[0]))
    if not found:
        return []
    vals = {}
    for s in series:
        pts = [r for r in s.get('readings') or () if isinstance(r, dict) and _num_or_none(r.get('v')) is not None]
        if s.get('measurement') and pts:
            vals[s['measurement']] = (pts[-1]['v'], pts[-1].get('u'))
    return [(found[0], found[1], vals)]


def _resolve_input(token):
    try:
        from aot.tools.aot_data_tool_service import AoTDataToolService as S
        row, _kind, err = S._read_device(token)
        if err or row is None:
            return None
        return str(row.unique_id), getattr(row, 'name', None)
    except Exception:                                       # noqa: BLE001
        logger.debug('[server_board] input resolve failed', exc_info=True)
        return None


def _measure_ops(op, body, arguments):
    ops = []
    for device_id, name, vals in _input_devices(op, body, arguments):
        for meas, (value, unit) in list(vals.items())[:MAX_MEASURE_CHANNELS]:
            ref = _measure_ref(device_id, meas)
            if ref is None:
                continue
            ops.append(_upsert(_measure_block(name, ref, value, unit=(_unit_text(unit, meas) if unit else None))))
            if len(ops) >= MAX_MEASURE_CHANNELS:
                return ops
    return ops


# 출력·기능 --------------------------------------------------------------------

def _output_ref(output_id):
    """출력 → {output_id, name, channel(첫 채널 id), output_kind}. 못 풀면 None."""
    try:
        from aot.databases.models import Output, OutputChannel
        from aot.utils import outputs as O
        out = Output.query.filter_by(unique_id=output_id).first()
        if out is None:
            return None
        ch = OutputChannel.query.filter_by(output_id=output_id).order_by(OutputChannel.channel).first()
        kind, vtype = 'switch', ''
        typ = getattr(out, 'output_type', None)
        if typ and typ not in O.outputs_on_off() and (typ in O.outputs_value() or typ in O.outputs_pwm()):
            kind = 'value'
            vtype = 'pwm' if typ in O.outputs_pwm() else 'value'   # /output_mod 의 output_type 자리(출력 페이지와 같다)
        # 개폐형(짝 액추에이터·자기 위치 출력)은 지도 창처럼 [닫기][정지][열기] + 개도 슬라이더로 그린다 — 명령은 지도와 같은
        # /api/outputs/<id> {position|state, channel(번호)} 길이라 채널 번호를 함께 싣는다(26-12-11 사용자: 측창도 모달처럼).
        ckind = ''
        try:
            from aot.outputs.paired_actuator_common import PAIRED_ACTUATOR_OUTPUT_TYPES, is_self_positioning_output
            if typ and (typ in PAIRED_ACTUATOR_OUTPUT_TYPES or is_self_positioning_output(typ)):
                kind, ckind = 'value', 'value_3way'
        except Exception:                                   # noqa: BLE001
            logger.debug('[server_board] actuator kind check failed', exc_info=True)
        return {'output_id': out.unique_id, 'name': out.name or '', 'channel': ch.unique_id if ch else '0',
                'output_kind': kind, 'value_type': vtype, 'control_kind': ckind,
                'channel_num': int(ch.channel) if ch is not None and ch.channel is not None else 0}
    except Exception:                                       # noqa: BLE001
        logger.debug('[server_board] output lookup failed', exc_info=True)
        return None


def _output_block(ref, state=None):
    return _block('output', 'output', ref['output_id'], ref['name'], {'state': state},
                  {'output_id': ref['output_id'], 'channel': ref['channel'], 'output_kind': ref['output_kind'],
                   'value_type': ref.get('value_type', ''), 'control_kind': ref.get('control_kind', ''),
                   'channel_num': ref.get('channel_num', 0)},
                  channel=ref['channel'])


def _function_ref(token):
    """기능 id·이름 → {function_id, name}. 모호하면 None."""
    try:
        from aot.services.resolvers.function_resolver import resolve_function
        match = resolve_function(token)
        if match.error or match.row is None:
            return None
        # 카드의 켜기·끄기는 `/api/geo/function/<kind>/…/activate` 가 받는 종류 이름으로 부른다. 입력(Input)은 함수가 아니다 — 비운다.
        fk = {'Conditional': 'conditional', 'Trigger': 'trigger', 'PID': 'pid', 'Function': 'custom'}.get(match.kind, '')
        return {'function_id': match.row.unique_id, 'name': getattr(match.row, 'name', '') or '',
                'active': getattr(match.row, 'is_activated', None), 'func_kind': fk}
    except Exception:                                       # noqa: BLE001
        logger.debug('[server_board] function lookup failed', exc_info=True)
        return None


def _function_block(ref, active=None):
    return _block('function', 'function', ref['function_id'], ref['name'],
                  {'active': active if isinstance(active, bool) else None},
                  {'function_id': ref['function_id'], 'func_kind': ref.get('func_kind', '')})


def _confirmation(cid):
    """승인 행 → {tool_name, params(dict), status, result(dict)}. 없으면 None."""
    try:
        from aot.databases.models import MCPConfirmation
        row = MCPConfirmation.query.filter_by(unique_id=cid).first()
        if row is None:
            return None

        def load(txt):
            try:
                v = json.loads(txt or '{}')
                return v if isinstance(v, dict) else {}
            except ValueError:
                return {}
        return {'tool_name': row.tool_name, 'params': load(row.modified_params_json or row.params_json),
                'status': row.status, 'result': load(row.result_json)}
    except Exception:                                       # noqa: BLE001
        logger.debug('[server_board] confirmation lookup failed', exc_info=True)
        return None


def _requested_state(params):
    state = str(params.get('state') or '').lower()
    if state in ('on', 'off'):
        return state
    if state == 'set_value':
        return _num_or_none(params.get('value'))
    return None


def _targets_of(params, key_one, key_many):
    ids = params.get(key_many) if isinstance(params.get(key_many), list) else None
    if ids is None:
        one = params.get(key_one)
        ids = one if isinstance(one, list) else ([one] if one else [])
    return [str(i) for i in ids][:2]


def _control_ops(op, body, arguments):
    """control.device_set/function_on/off — 승인 대기면 대상 블록 + confirm, 바로 실행됐으면 대상 블록만."""
    if not isinstance(body, dict):
        return []
    cid = body.get('confirmation_id') if body.get('status') == 'pending_approval' else None
    target_blocks, requested = [], None
    if cid:
        conf = _confirmation(str(cid))
        if conf is None:
            return []
        params = conf['params']
        requested = _requested_state(params) if op == 'device_set' else ('on' if op == 'function_on' else 'off')
        target_blocks = _target_blocks(op, _targets_of(params, 'device_id' if op == 'device_set' else 'function_id',
                                                       'device_ids' if op == 'device_set' else 'function_ids'))
    else:
        if body.get('status') not in ('success', 'executed'):
            return []
        tokens = arguments.get('target')
        tokens = tokens if isinstance(tokens, list) else ([tokens] if tokens else [])
        target_blocks = _target_blocks(op, [str(t) for t in tokens][:2], by_name=True)
    if not target_blocks:
        return []
    ops = [_upsert(b) for b in target_blocks]
    if cid:
        label = target_blocks[0]['label']
        out_key = next((b['key'] for b in target_blocks if b['kind'] == 'output'), None)
        expires = timekit.iso_utc(timekit.utc_now() + _delta(body.get('expires_in_sec')))
        ops.append(_upsert(_block(
            'confirm', 'approval', str(cid), label, {'status': 'pending', 'message': None},
            {'confirmation_id': str(cid), 'text': str(body.get('confirm_with_user') or ''),
             'physical': op == 'device_set', 'expires_at': expires, 'output_key': out_key,
             'requested_state': requested})))
    return ops


def _delta(seconds):
    from datetime import timedelta
    return timedelta(seconds=seconds if _num_or_none(seconds) else 900)


def _target_blocks(op, ids, by_name=False):
    blocks = []
    for i in ids:
        if op == 'device_set':
            ref = _output_ref(i)
            if ref is None and by_name:
                found = _resolve_output(i)
                ref = _output_ref(found) if found else None
            if ref:
                blocks.append(_output_block(ref))
        else:
            ref = _function_ref(i)
            if ref:
                blocks.append(_function_block(ref, ref.get('active') if by_name else None))
    return blocks


def _resolve_output(token):
    try:
        from aot.tools.aot_data_tool_service import AoTDataToolService as S
        row, _kind, err = S._read_device(token, kinds=('output',))
        return None if err or row is None else str(row.unique_id)
    except Exception:                                       # noqa: BLE001
        logger.debug('[server_board] output resolve failed', exc_info=True)
        return None


def _read_back(conf):
    try:
        from aot.tools import mcp_safety_gate
        return str(mcp_safety_gate.read_back_text(conf['tool_name'], conf['params']) or '')
    except Exception:                                       # noqa: BLE001
        logger.debug('[server_board] read-back failed', exc_info=True)
        return ''


# 확인 결과 --------------------------------------------------------------------

_STATUS_FROM_ROW = {'executed': 'executed', 'failed': 'failed', 'rejected': 'rejected', 'expired': 'expired',
                    'consumed': 'executed'}


def _confirm_ids(body, arguments):
    ids = []
    many = arguments.get('confirmation_ids')
    if isinstance(many, list):
        ids += [str(i) for i in many]
    one = arguments.get('target') or arguments.get('confirmation_id')
    if one:
        ids += [str(i) for i in (one if isinstance(one, list) else [one])]
    return list(dict.fromkeys(ids))[:2]


def _confirm_ops(body, arguments):
    """control.confirm — 승인 행의 결과로 confirm 블록을 끝 상태로 바꾸고, 대상 출력은 새로 올려 빠른 갱신에 들어가게 한다."""
    if not isinstance(body, dict):
        return []
    ops = []
    for cid in _confirm_ids(body, arguments):
        conf = _confirmation(cid)
        if conf is None:
            continue
        status = _STATUS_FROM_ROW.get(conf['status'])
        if status is None:
            continue
        unconfirmed = bool(body.get('unconfirmed') or (conf['result'] or {}).get('unconfirmed'))
        if status == 'executed' and unconfirmed:
            status = 'unconfirmed'
        # 응답 본문의 말(say·message)은 AI 에게 하는 지시다 — 화면에는 싣지 않는다. 실패한 행의 결과 문구만 싣는다.
        res = conf['result'] or {}
        message = (body.get('message') or res.get('error') or res.get('message')) if status == 'failed' else None
        params = conf['params']
        is_fn = 'function' in str(conf['tool_name'])
        blocks = _target_blocks('function_on' if is_fn else 'device_set',
                                _targets_of(params, 'function_id' if is_fn else 'device_id',
                                            'function_ids' if is_fn else 'device_ids'))
        out_key = next((b['key'] for b in blocks if b['kind'] == 'output'), None)
        ops += [_upsert(b) for b in blocks]
        label = blocks[0]['label'] if blocks else ''
        ops.append(_upsert(_block(
            'confirm', 'approval', cid, label, {'status': status, 'message': str(message) if message else None},
            {'confirmation_id': cid, 'text': _read_back(conf), 'physical': not is_fn,
             'expires_at': _now_iso(), 'output_key': out_key,
             'requested_state': _requested_state(params)})))
    return ops
