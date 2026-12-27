# coding=utf-8
"""그룹 스코프 판정의 **정본**.

정본 설계: `docs/design/access-scope-groups.md` (원칙 3)

이 모듈 하나만 "이 사람이 이것을 조작할 수 있는가" 를 답한다. B 단계에서
"볼 수 있는가" 가 추가될 때도 **여기에 메서드가 하나 느는 것**이지 두 번째
판정자가 생기는 것이 아니다.

이 저장소가 가장 크게 데인 실패 모양이 "읽는 경로마다 기준이 다름" 이다
(GeoShape 의 `type` vs `aot_type`). 접근 제어에서 같은 일이 나면 증상은
"가끔 남의 것이 조작된다" 이고, 그건 보안 사고다.

## A0 단계 — 아무도 아직 이것을 부르지 않는다

모델과 이 모듈이 먼저 서고, 강제는 A1a 에서 켠다. 그래서 지금 이 파일이
있다는 사실만으로 동작이 바뀌면 안 된다(`test_scope_a0_inert.py` 가 고정한다).

## 세 가지 함정

1. **`operable_resource_uuids()` 는 "제한 없음" 을 `None` 으로 돌려준다.**
   빈 집합으로 돌려주면 호출자가 그것으로 필터링해 **전부 감춘다.** 없음과
   전부는 정반대인데 파이썬에서는 둘 다 falsy 다.
2. **캐시는 요청 단위(`flask.g`)까지만.** 세션이나 프로세스에 담으면 권한을
   회수해도 그 사람은 세션이 끝날 때까지 계속 쓴다.
3. **요청 컨텍스트 밖은 시스템 호출로 본다**(데몬·스크립트 — 설계 §6-1).
   요청 **안**에서 사용자가 없으면 그것은 시스템이 아니라 미인증이므로
   거부한다. 이 둘을 뭉치면 로그인 안 한 요청이 데몬 권한을 얻는다.
"""
import json
import logging

logger = logging.getLogger(__name__)

#: 장치 종류 → 모델. 장치의 스코프 정본은 **그 장치의 탭 하나**다(설계 §4-3).
#: 대시보드 위젯·지도 마커·시설 fitting 은 장치를 참조할 뿐이고, 참조하는
#: 컨테이너가 늘어난다고 조작 권한이 넓어지지 않는다 — 합집합으로 판정하면
#: 감춘 장치의 위젯을 공개 대시보드에 얹는 것만으로 스코프가 샌다.
_DEVICE_MODEL_NAMES = ('Input', 'Output', 'Function', 'Conditional',
                       'Trigger', 'PID', 'CustomController', 'Camera')


def _models():
    """모델을 늦게 import 한다 — 이 모듈이 모델 패키지 import 사슬에 끼면
    순환이 생긴다(`extensions` → 모델 → 라우트 → 여기)."""
    from aot.databases.models import (Camera, Conditional, CustomController, Function,
                                      GroupGrant, Input, Output, PID, Role,
                                      Trigger, User, UserGroupMember)
    return {
        'GroupGrant': GroupGrant,
        'UserGroupMember': UserGroupMember,
        'Role': Role,
        'User': User,
        'Output': Output,
        'devices': (Input, Output, Function, Conditional, Trigger, PID,
                    CustomController, Camera),
    }


# ---------------------------------------------------------------- 요청 캐시

def _cache():
    """요청 단위 캐시. 요청 컨텍스트가 없으면 매번 새 dict — 즉 캐시 없음.

    프로세스 캐시로 올리고 싶어지는 자리인데, 올리면 그룹 변경이 즉시 반영되지
    않는다. 권한 **회수**가 늦게 반영되는 것은 접근 제어에서 버그가 아니라
    사고다.
    """
    try:
        from flask import g, has_request_context
        if not has_request_context():
            return {}
        if not hasattr(g, '_aot_scope_cache'):
            g._aot_scope_cache = {}
        return g._aot_scope_cache
    except Exception:
        return {}


# ---------------------------------------------------------------- 신원 해석

class _System(object):
    """요청 컨텍스트 밖의 호출자(데몬·스크립트·백그라운드 잡).

    설계 §6-1 — 제어 논리는 스코프를 모른다. 감춘 센서가 공유 난방기를 켜는
    함수의 입력일 수 있고 그 함수는 남의 장치를 움직인다. 그룹 스코프는
    "보기와 조작" 의 경계이지 "제어 논리" 의 경계가 아니다.
    """
    __slots__ = ()


SYSTEM = _System()


def _resolve_user(user):
    """판정 대상 사용자. `SYSTEM` 이면 면제, `None` 이면 거부.

    **요청 밖 = 시스템, 요청 안에서 미인증 = 거부.** 이 둘을 뭉치면 로그인하지
    않은 요청이 데몬 권한을 얻는다.
    """
    if user is not None:
        return user
    try:
        from flask import has_request_context
        if not has_request_context():
            return SYSTEM
    except Exception:
        return SYSTEM

    try:
        import flask_login
        current = flask_login.current_user
        if not current or not current.is_authenticated:
            # MCP·AI 가 연 가짜 요청에는 로그인한 사람이 없다. 실행층이 호출 동안
            # 묶어 둔 사람(`write_scope.acting_as`)이 있으면 그 사람이 호출자다 —
            # 웹용 삭제 유틸(`output_del` 등)이 같은 대상의 수정과 같은 판정을 받는다
            # (26-11-04 실측 S1: 관리자·구성원도 묶인 출력 삭제가 거부됐다).
            from aot.aot_flask.access import write_scope
            principal = write_scope.current()
            if principal is not None and not principal.anonymous:
                return principal.user()
            return None
        models = _models()
        return models['User'].query.filter(
            models['User'].name == current.name).first()
    except Exception as exc:                     # pragma: no cover - 방어
        logger.warning("[scope] 사용자 해석 실패: %s", exc)
        return None


# ---------------------------------------------------------------- 전역 판정

def scoping_active():
    """이 설치가 그룹 스코프를 **쓰고 있는가**. grant 가 0건이면 False.

    대부분의 설치는 그룹이 없다(단일 팀). 원칙 2(미지정 = 전원 공개)가 이
    최적화를 가능하게 한다 — grant 테이블이 비어 있으면 아무 자원도 제한되지
    않으므로 **판정 자체를 건너뛸 수 있다.** 그러지 않으면 그룹을 쓰지 않는
    사람들이 비용만 낸다(설계 §8-6).
    """
    cache = _cache()
    if 'active' in cache:
        return cache['active']
    try:
        active = _models()['GroupGrant'].query.first() is not None
    except Exception as exc:
        # 테이블이 아직 없는 설치(마이그레이션 전)에서 판정이 앱을 막으면 안
        # 된다. 없으면 스코프를 쓰지 않는 것과 같다.
        logger.debug("[scope] grant 조회 실패, 스코프 비활성으로 본다: %s", exc)
        active = False
    cache['active'] = active
    return active


def is_exempt(user=None):
    """이 사람이 그룹 스코프 면제인가 (`roles.bypass_group_scope`).

    `role_id == 1` 로 판정하지 않는다 — 역할 id 라는 우연한 값에 보안 경계를
    걸면 "관리자와 동급인 두 번째 역할" 을 만들 수 없다.

    ⚠ **서비스 계정(`auth_provider='system'`)을 여기서 면제하지 말 것.**
    `grant_impact` 는 그 계정을 세지 않는데(사람이 아니라 "잃는 사람" 이 될 수
    없다) 여기서도 그럴 것 같지만, 근거가 다르다 — **외부 MCP 클라이언트가 그
    계정의 키로 붙는다.** 면제하면 외부에서 붙은 클라이언트가 스코프를 통째로
    벗어난다.

    내부 AI 의 호출이 면제되는 것은 계정 때문이 아니라 **요청 컨텍스트가 없기
    때문**이다(`SYSTEM`). A2 에서 이 경로를 배선할 때 서비스 계정 행을
    `user=` 로 넘기면 안 된다 — 넘기는 순간 판정 근거가 계정으로 바뀌고,
    그러면 내부 AI 는 아무것도 못 하게 되거나(지금 상태) 여기를 면제로 고쳐
    외부까지 함께 열게 된다. 둘 다 틀렸다.
    """
    subject = _resolve_user(user)
    if subject is SYSTEM:
        return True
    if subject is None:
        return False
    cache = _cache()
    key = ('exempt', getattr(subject, 'id', None))
    if key in cache:
        return cache[key]
    models = _models()
    role = models['Role'].query.filter(
        models['Role'].id == subject.role_id).first()
    result = bool(role is not None and getattr(role, 'bypass_group_scope', False))
    cache[key] = result
    return result


def groups_for_user(user=None):
    """이 사람이 속한 그룹 uuid 집합 (frozenset).

    다중 소속은 **합집합**이다 — 그룹을 하나 더 받을수록 권한이 넓어진다.
    교집합은 직관에 정면으로 반해서 아무도 못 쓴다(설계 §3-2).
    """
    subject = _resolve_user(user)
    if subject is SYSTEM or subject is None:
        return frozenset()
    cache = _cache()
    key = ('groups', getattr(subject, 'id', None))
    if key in cache:
        return cache[key]
    models = _models()
    rows = models['UserGroupMember'].query.filter(
        models['UserGroupMember'].user_uuid == subject.unique_id).all()
    result = frozenset(r.group_uuid for r in rows)
    cache[key] = result
    return result


# ---------------------------------------------------------------- 자원 판정

def _grants_for(resource_type, resource_uuid):
    """그 자원에 붙은 (group_uuid, level) 목록. 캐시된다."""
    cache = _cache()
    key = ('grants', resource_type, resource_uuid)
    if key in cache:
        return cache[key]
    GroupGrant = _models()['GroupGrant']
    rows = GroupGrant.query.filter(
        GroupGrant.resource_type == resource_type,
        GroupGrant.resource_uuid == resource_uuid).all()
    result = [(r.group_uuid, r.level) for r in rows]
    cache[key] = result
    return result


def can_operate(resource_type, resource_uuid, user=None):
    """이 사람이 이 자원을 **조작**할 수 있는가.

    역할(동사)은 보지 않는다 — 이것은 목적어 축이고, 호출자가 이미 자기
    역할 검사를 통과한 뒤에 부른다. 실효 권한은 둘의 곱이다.

    grant 가 없는 자원은 **누구나** 조작한다(원칙 2, default-open).
    """
    if not resource_uuid:
        # 대상을 모르면 스코프가 판정할 것이 없다. 여기서 False 를 돌려주면
        # 대상이 없는 정상 작업(전역 설정 등)까지 막힌다 — 그런 작업은 애초에
        # 이 함수를 부르지 않아야 한다.
        return True
    if not scoping_active():
        return True
    if is_exempt(user):
        return True

    grants = _grants_for(resource_type, resource_uuid)
    if not grants:
        return True                      # 미지정 = 전원 공개

    from aot.databases.models.user_group import LEVEL_OPERATE
    mine = groups_for_user(user)
    return any(g in mine and level == LEVEL_OPERATE for g, level in grants)


def denied_resource_uuids(resource_type, user=None):
    """조작이 **거부되는** 자원 uuid 집합. 제한이 없으면 빈 집합.

    ⚠ **허용 목록이 아니라 거부 목록을 돌려주는 것이 의도다.**

    허용 목록은 default-open 과 모양이 맞지 않는다. grant 가 붙지 않은 자원은
    여전히 전원 공개이므로 허용 목록에는 그것들까지 전부 들어가야 하고, 그러면
    "제한 없음" 을 빈 집합으로 표현할 수 없어 `None` 같은 특별값이 필요해진다 —
    그리고 파이썬에서 `None` 과 `set()` 은 **둘 다 falsy** 라, 호출자가
    `if not allowed:` 로 뭉뚱그리는 순간 "제한 없음" 이 "전부 금지" 로 조용히
    뒤집힌다.

    거부 목록에는 그 뒤집힘이 없다. 빈 집합 = 아무것도 안 막는다 = default-open
    이고, 새로 생긴 자원은 목록에 없으므로 자동으로 열린다.
    """
    if not scoping_active() or is_exempt(user):
        return frozenset()

    from aot.databases.models.user_group import LEVEL_OPERATE
    GroupGrant = _models()['GroupGrant']
    mine = groups_for_user(user)

    restricted = {}
    for row in GroupGrant.query.filter(
            GroupGrant.resource_type == resource_type).all():
        restricted.setdefault(row.resource_uuid, []).append(
            (row.group_uuid, row.level))

    return frozenset(
        uid for uid, grants in restricted.items()
        if not any(g in mine and lv == LEVEL_OPERATE for g, lv in grants))


# ---------------------------------------------------------------- 장치 판정

def _base_id(value):
    """`<uuid>::<채널>` 꼴의 장치 참조에서 uuid 만. 판정은 **실제로 쓰일 id** 로 해야 한다 —
    판정은 통째 문자열로 하고 처리기는 `::` 뒤를 떼어 쓰면, 접미사 하나로 검사를 건너뛴다
    (check-then-strip 우회)."""
    if isinstance(value, str) and '::' in value:
        return value.split('::', 1)[0]
    return value


def tab_of_device(device_uuid):
    """장치가 속한 탭 uuid. 없으면 None.

    **탭 없는 장치는 정상이다**(`tab_id` 는 nullable). 원칙 2 를 따라 탭 없음 =
    미지정 = 전원 공개로 본다. 그것이 스코프의 구멍이므로
    `check_scope_grants.py` 의 `unscoped-device` 가 건수를 계속 보인다.
    """
    return _device_info(device_uuid)[0]


def _device_info(device_uuid):
    """(탭 uuid, 소유 장치 uuid, Output 인가) — 한 번의 조회로 같이 읽고 요청 단위로 캐시한다.

    소유 장치는 `parent_device_id`(primary 부모)뿐이다 — `DeviceMember` 로 이어진 참조(secondary)는
    물려받지 않는다. 남의 출력을 내 장치에 연결했다고 그 출력의 주인이 조작을 잃으면 안 된다.
    `Output 인가` 는 소유 장치의 그룹을 **물려받는 쪽**이 출력뿐이기 때문에 같이 돌려준다
    (입력은 자기 탭 판정 그대로).
    """
    device_uuid = _base_id(device_uuid)
    if not device_uuid:
        return (None, None, False, None)
    cache = _cache()
    key = ('dev_info', device_uuid)
    if key in cache:
        return cache[key]
    models = _models()
    result = (None, None, False, None)
    for model in models['devices']:
        row = model.query.filter(model.unique_id == device_uuid).first()
        if row is not None:
            is_out = model is models['Output']
            result = (row.tab_id, getattr(row, 'parent_device_id', None), is_out,
                      getattr(row, 'output_type', None) if is_out else None)
            break
    cache[key] = result
    return result


def can_operate_by_assignment(device_uuid, user=None):
    """이 사람이 이 장치(출력)를 **장치 부여**(`device`)로 조작할 수 있는가 — 탭은 보지 않는다.

    장치 자신의 부여와, 출력이면 그것을 소유한 장치(사슬)의 부여만 본다. 부여가 없거나(기본)
    면제된 사람이면 늘 True. `can_operate_device` 가 탭 판정에 **더해** 이 함수를 부르고,
    시설 단위 제어처럼 컨테이너(시설)로 판정하는 자리는 탭 규칙을 새로 적용하지 않으려고 이것만 부른다.
    """
    device_uuid = _base_id(device_uuid)
    if not device_uuid:
        return True
    if not scoping_active():
        return True
    if is_exempt(user):
        return True
    from aot.databases.models.user_group import RESOURCE_DEVICE
    if not can_operate(RESOURCE_DEVICE, device_uuid, user=user):
        return False
    if _inherited_device_denies(device_uuid, user=user):
        return False
    return not _paired_legs_deny(device_uuid, user=user)


def paired_refs_deny(output_type, channel_option_dicts, user=None):
    """저장하려는 **새 옵션**이 이 사람에게 거부되는 릴레이를 가리키는가.

    짝 액추에이터가 아니거나, 스코프가 꺼져 있거나, 면제된 사람이면 False(추가 조회 없음).
    없는 출력을 가리키는 참조는 부여가 없으므로 거부하지 않는다.
    """
    from aot.outputs.paired_actuator_common import (
        is_paired_actuator, paired_leg_output_ids)
    if not is_paired_actuator(output_type):
        return False
    if not scoping_active() or is_exempt(user):
        return False
    for opts in channel_option_dicts:
        for leg in paired_leg_output_ids(opts):
            if not can_operate_by_assignment(leg, user=user):
                return True
    return False


def _paired_legs_deny(device_uuid, user=None, _seen=None):
    """짝 액추에이터 출력이 구동하는 밑단 릴레이 중 하나라도 **장치 부여**로 거부되는가.

    탭 규칙은 밑단에 적용하지 않는다(시설 제어와 같은 이유). 짝 타입이 아니면 추가 조회가 없다.
    읽을 수 없는 참조·없는 릴레이는 거부하지 않는다. 합성이 합성을 가리켜도 순환 방지를 둔다.
    """
    from aot.outputs.paired_actuator_common import (
        is_paired_actuator, paired_leg_output_ids)
    otype = _device_info(device_uuid)[3]
    if not is_paired_actuator(otype):
        return False
    cache = _cache()
    key = ('paired_legs', device_uuid)
    if key not in cache:
        legs = []
        try:
            from aot.databases.models import OutputChannel
            for ch in OutputChannel.query.filter(
                    OutputChannel.output_id == device_uuid).all():
                try:
                    opts = json.loads(ch.custom_options) if ch.custom_options else {}
                except Exception:
                    opts = {}
                for leg in paired_leg_output_ids(opts):
                    leg = _base_id(leg)          # 'A::0' 도 A — 순환 방지·판정이 같은 id 로 본다
                    if leg and leg not in legs:
                        legs.append(leg)
        except Exception:
            legs = []
        cache[key] = legs
    seen = set(_seen or ()) | {device_uuid}
    for leg in cache[key]:
        leg = _base_id(leg)
        if not leg or leg in seen:
            continue
        if not can_operate('device', leg, user=user):
            return True
        if _inherited_device_denies(leg, user=user):
            return True
        if _paired_legs_deny(leg, user=user, _seen=seen):
            return True
    return False


def _inherited_device_denies(device_uuid, user=None):
    """출력이 **소유 장치(와 그 소유 장치 사슬)** 의 장치 부여에서 거부되는가.

    탭이 아니라 부모 자신의 `device` 부여를 따른다. 사슬은 순환 방지를 두고 끝까지 간다.
    """
    from aot.databases.models.user_group import RESOURCE_DEVICE
    _tab, parent, is_output, _otype = _device_info(device_uuid)
    if not is_output:
        return False
    seen = {device_uuid}
    while parent and parent not in seen:
        seen.add(parent)
        if not can_operate(RESOURCE_DEVICE, parent, user=user):
            return True
        parent = _device_info(parent)[1]
    return False


def can_operate_device(device_uuid, user=None):
    """이 사람이 이 장치를 조작할 수 있는가.

    판정 근거는 **그 장치의 탭**이고, 장치에 **장치 부여**(`device`)가 붙어 있으면
    그것을 **더해서** 좁힌다 — 둘 다 통과해야 한다. 장치 부여는 탭이 거부한 것을
    열지 못한다. 장치 부여가 없으면(기본) 탭 판정 그대로다.
    """
    device_uuid = _base_id(device_uuid)
    if not scoping_active():
        return True
    if is_exempt(user):
        return True
    from aot.databases.models.user_group import RESOURCE_DEVICE, RESOURCE_TAB
    tab_uuid = tab_of_device(device_uuid)
    if tab_uuid and not can_operate(RESOURCE_TAB, tab_uuid, user=user):
        return False
    # 탭 없음 = 미지정 = 전원 공개. 장치 부여(출력이면 소유 장치의 부여까지)를 더해 좁힌다.
    return can_operate_by_assignment(device_uuid, user=user)


def is_scoped_device(device_uuid):
    """스코프 판정 대상인 장치인가 — 탭이 있거나 장치 부여가 붙어 있다.

    `tab_of_device(...) is not None` 으로 "장치인가" 를 묻던 자리가 탭 없는 장치에
    장치 부여가 붙은 경우를 놓치지 않게 이것을 쓴다.
    """
    device_uuid = _base_id(device_uuid)
    if not device_uuid:
        return False
    tab, parent, is_output, _otype = _device_info(device_uuid)
    if tab is not None or (is_output and parent):
        return True
    return bool(_grants_for('device', device_uuid))


def resolve_device_token(token, allow_partial=True):
    """이름일 수 있는 토큰을 실제 장치 unique_id 로 최선을 다해 바꾼다.

    스코프 판정 **직전에만** 쓴다. `can_operate_device` 는 uuid 로 `tab_of_
    device()` 를 찾을 뿐 이름을 풀지 않으므로, 이름으로 지정된 장치를 그대로
    넘기면 조회가 실패해 "탭 없음 = 전원 공개" 로 통과한다 — 이름으로 지정한
    예약/도구 호출이 스코프 재검사를 조용히 우회하던 사고(2026-09-18,
    `ai_scheduler_service._scope_denies`).

    `allow_partial=True` 가 기본이다 — `schedule_device_control_tool` 등 실제
    실행 단계가 부분 이름까지 허용하므로, 여기서 더 좁게 풀면 실행 시점에는
    통과할 호출이 재검사에서는 (엉뚱하게) "탭 없음" 으로 잘못 통과하거나 새
    장치를 못 찾아 원본 문자열이 그대로 남는 폭이 실행 폭과 어긋난다.

    해석 실패(없음/이름 겹침)면 **원래 값을 그대로** 돌려준다 — 여기서
    거부로 몰지 않는다. 그런 장치가 실제로 없거나 모호하면 실행 단계가 이미
    막는다.
    """
    if not token:
        return token
    try:
        from aot.services.resolvers.device_resolver import resolve_output
        match = resolve_output(token, allow_partial=allow_partial)
        if match.row is not None:
            return match.row.unique_id
    except Exception:
        logger.exception('[scope] 장치 토큰 해석 실패 — 원본 값 유지: %s', token)
    return token


def can_operate_widget(widget_uuid, user=None):
    """위젯 실행 판정. 근거는 **그 위젯이 놓인 대시보드**다.

    위젯은 장치가 아니라 화면 요소라 탭(장치 탭)으로 판정할 수 없다. 그리고
    `Widget.tab_id` 는 FK 선언이 `tab.unique_id` 를 가리키지만 실제로 담기는
    값은 **dashboard 의 uuid** 다 — FK 강제가 꺼져 있어 이 어긋남은 에러를
    내지 않는다(CLAUDE.md 에 적힌 그 함정).
    """
    if not scoping_active():
        return True
    if is_exempt(user):
        return True
    from aot.databases.models import Widget
    from aot.databases.models.user_group import RESOURCE_DASHBOARD
    row = Widget.query.filter(Widget.unique_id == widget_uuid).first()
    if row is None or not row.tab_id:
        return True                      # 미지정 = 전원 공개
    return can_operate(RESOURCE_DASHBOARD, row.tab_id, user=user)


#: 모델 이름 → 그 행의 스코프를 무엇으로 판정하는가 (A1b).
#:
#: 여기 **없는 모델은 스코프 대상이 아니다**(True). 채널·조건·액션 같은 자식
#: 행들이 그렇다 — 부모를 지울 권한이 있으면 자식도 함께 지워지고, 자식마다
#: 따로 물으면 같은 질문을 두 번 하는 것이 된다.
_SCOPED_BY_OWN_TAB = ('Input', 'Output', 'Function', 'Conditional',
                      'Trigger', 'PID', 'CustomController')
_SCOPED_BY_SELF = {
    'Tab': 'tab',
    'Dashboard': 'dashboard',
    'GeoMap': 'geo_map',
    'GeoFacility': 'geo_facility',
}


def can_operate_record(table, record_uuid, user=None):
    """모델 클래스(또는 이름)와 uuid 로 판정한다 — 엔티티 CRUD 용 (A1b).

    삭제는 `delete_entry_with_id()` 라는 한 곳을 지나므로 여기서 한 번 물으면
    모든 삭제 경로가 같은 경계를 지난다. **호출자마다 규칙을 두면 갈라지고,
    갈라지면 느슨한 쪽이 실질 권한이 된다.**

    ⚠ **`Tab` 은 자기 자신이 부여 단위다.** 탭을 지우거나 이름을 바꾸는 것은
    그 탭에 걸린 부여의 대상을 바꾸는 일이라, 안에 든 장치를 조작할 수 있는
    사람만 할 수 있어야 한다. 여기를 빼면 스코프 밖 사람이 **탭을 지워서**
    안의 장치를 미지정(=전원 공개)으로 만들 수 있다.
    """
    if not scoping_active():
        return True
    if is_exempt(user):
        return True
    if not record_uuid:
        return True

    name = table if isinstance(table, str) else getattr(table, '__name__', '')
    if name in _SCOPED_BY_OWN_TAB:
        return can_operate_device(record_uuid, user=user)
    if name == 'Widget':
        return can_operate_widget(record_uuid, user=user)
    resource_type = _SCOPED_BY_SELF.get(name)
    if resource_type:
        return can_operate(resource_type, record_uuid, user=user)
    return True                          # 스코프 대상이 아닌 모델


_UUID_RE = None


def _looks_like_uuid(value):
    global _UUID_RE
    if not isinstance(value, str) or len(value) != 36:
        return False
    if _UUID_RE is None:
        import re
        _UUID_RE = re.compile(
            r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-'
            r'[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')
    return bool(_UUID_RE.match(value))


_UUID_FIND_RE = None


def _uuid_candidates(text):
    """문자열 안의 uuid 모양 조각 전부 — 앞뒤 공백·다른 글자에 붙은 것까지.

    예전에는 문자열 **전체**가 정확히 36자 uuid 일 때만 봤다. 그런데 처리기는
    값을 `strip()` 해서 쓰고(`_target_by_id`), 함수 동작 옵션은 장치를
    `'<출력 uuid>,<채널 uuid>'` 처럼 붙여 담는다. 그래서 `' ' + uuid` 나 붙인
    값은 판정을 빠져나가고 처리기에서는 그대로 쓰였다(2026-09-23 재현).
    이제 문자열 속 uuid 조각을 전부 찾는다 — hex·하이픈이 아닌 글자가 경계다.
    대소문자는 소문자로 맞춘 값도 함께 낸다(DB 의 uuid 는 소문자다).

    본문(노트 내용 등)에 다른 그룹 자원의 uuid 를 적어 넣은 쓰기도 거부된다.
    일부러 넓게 본다 — 좁게 보는 쪽의 실패는 남의 장치가 움직이는 것이다.
    """
    global _UUID_FIND_RE
    if _UUID_FIND_RE is None:
        import re
        _UUID_FIND_RE = re.compile(
            r'(?<![0-9A-Fa-f-])[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-'
            r'[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}(?![0-9A-Fa-f-])')
    for match in _UUID_FIND_RE.finditer(text):
        value = match.group(0)
        yield value
        lowered = value.lower()
        if lowered != value:
            yield lowered


#: 인자 훑기의 한계 — 중첩 깊이와 목록 하나의 길이. 넘으면 **거부**한다
#: (`scan_limits_exceeded`). 예전에는 넘는 부분을 조용히 건너뛰어, 일괄 도구에
#: 항목 201개를 주면 201번째가 판정 밖에서 실행됐다(2026-09-23 재현).
SCAN_MAX_DEPTH = 8
SCAN_MAX_ITEMS = 200

#: 한계를 넘어 판정하지 못했다는 표지 — `can_operate_tool_call` 이 거부 uuid
#: 자리에 돌려준다(빈 값이 아니어야 호출자가 통과로 오인하지 않는다).
SCAN_LIMIT = 'scan-limit'


def scan_limits_exceeded(payload, depth=0):
    """인자가 훑기 한계(깊이·목록 길이)를 넘는가."""
    if isinstance(payload, dict):
        if depth > SCAN_MAX_DEPTH:
            return True
        return any(scan_limits_exceeded(v, depth + 1) for v in payload.values())
    if isinstance(payload, (list, tuple, set)):
        if depth > SCAN_MAX_DEPTH or len(payload) > SCAN_MAX_ITEMS:
            return True
        return any(scan_limits_exceeded(v, depth + 1) for v in payload)
    return False


def _uuid_values(payload, depth=0):
    """인자 안에 있는 uuid 값 전부 (중첩·문자열 속 조각 포함).

    한계(`SCAN_MAX_DEPTH`)를 넘는 부분은 보지 않는다 — 그런 인자는
    `can_operate_tool_call` 이 먼저 `scan_limits_exceeded` 로 거부한다.
    """
    if depth > SCAN_MAX_DEPTH:           # 순환·과도한 중첩 방어
        return
    if isinstance(payload, str):
        if len(payload) >= 36:
            for found in _uuid_candidates(payload):
                yield found
    elif isinstance(payload, dict):
        for value in payload.values():
            for found in _uuid_values(value, depth + 1):
                yield found
    elif isinstance(payload, (list, tuple, set)):
        for value in payload:
            for found in _uuid_values(value, depth + 1):
                yield found


def _resource_of_uuid(record_uuid):
    """이 uuid 가 어떤 스코프 대상인가. 아니면 None.

    ⚠ **인자 이름이 아니라 값으로 찾는다.** 도구 59개의 인자 이름은 제각각이고
    (`device_id`·`unique_id`·`output_id`·`function_id`…), 대부분은 기계 판독
    가능한 스키마조차 없다(매니페스트가 산문이다). 이름 목록으로 찾으면 **새
    도구가 다른 이름을 쓰는 순간 조용히 새고**, 그 사실은 남의 장치가 움직인
    뒤에야 드러난다. 값으로 찾으면 새 도구도 자동으로 덮인다.
    """
    cache = _cache()
    key = ('res_of', record_uuid)
    if key in cache:
        return cache[key]

    from aot.databases.models import (Dashboard, GeoFacility, GeoMap, Tab,
                                      Widget)
    result = None
    if is_scoped_device(record_uuid):
        result = ('device', record_uuid)
    else:
        for model, kind in ((Widget, 'widget'), (Tab, 'tab'),
                            (Dashboard, 'dashboard'), (GeoMap, 'geo_map'),
                            (GeoFacility, 'geo_facility')):
            if model.query.filter(model.unique_id == record_uuid).first():
                result = (kind, record_uuid)
                break
    cache[key] = result
    return result


# ---------------------------------------------------------------- 지도 도형

def _shape_container(shape):
    """지도 도형을 **담은** 스코프 대상 — [(kind, uuid)] 한 줄.

    구역(zone)·부지(site)·시설 외곽선·시설 내부 구획(facility_bay) 같은 도형은
    그 자신이 grant 단위가 아니다(`resource_type` 어휘에 없다). 그래서 판정은
    도형을 담은 자원으로 옮겨서 한다(설계 §6-2a·§8-2, 2026-09-23 결정):

      1. 그 도형을 외곽선으로 쓰는 시설(`GeoFacility.shape_uuid`) — 시설 자신.
      2. 그 도형을 담은 시설(`geo_hierarchy.owning_facility_uuid` —
         facility_bay 는 부모 FK, 그 밖은 `containment_point()` 공간 포함,
         겹치면 가장 작은 시설).
      3. 없으면 그 지도(`geo_id`). `geo_id` 는 NOT NULL 이라 "부모 없는 구역"
         은 없다 — 시설 밖이면 지도로 떨어지는 것이 곧 규칙이다.
    """
    uid = getattr(shape, 'unique_id', None)
    if uid:
        from aot.databases.models import GeoFacility
        own = [row.unique_id for row in GeoFacility.query.filter(
            GeoFacility.shape_uuid == uid).all() if row.unique_id]
        if own:
            return [('geo_facility', fid) for fid in own]
    from aot.utils.geo_hierarchy import owning_facility_uuid
    facility_uuid = owning_facility_uuid(shape)
    if facility_uuid:
        return [('geo_facility', facility_uuid)]
    geo_id = getattr(shape, 'geo_id', None)
    if geo_id:
        return [('geo_map', geo_id)]
    return []


def shape_resources(shape):
    """지도 도형 하나가 걸리는 스코프 대상 전부 — [(kind, uuid)].

    연결된 장치(바인딩 — 그 장치의 탭으로 판정)와, 도형을 담은
    시설 또는 지도(`_shape_container`). **둘 다** 통과해야 그 도형에 쓸 수
    있다. 쓰기 시점 강제(`write_scope.enforce`)와 앞 판정
    (`can_operate_uuid` → `can_operate_tool_call`)이 이 함수 하나를 쓴다 —
    판정이 두 벌이면 한쪽만 고치고 잊는다(원칙 3).
    """
    if shape is None:
        return []
    cache = _cache()
    key = ('shape_res', getattr(shape, 'unique_id', None) or id(shape))
    if key in cache:
        return list(cache[key])
    out = []
    # 연결된 장치는 바인딩이 정본이다(L4 — 컬럼은 읽지 않는다). 컬럼을 보면
    # 컬럼이 비어도 되는 날부터 이 판정이 조용히 빠진다(권한 구멍).
    from aot.space.device_binding import device_for_shape
    device_id = device_for_shape(shape)
    if isinstance(device_id, str) and device_id.strip():
        found = _resource_of_uuid(device_id.strip())
        if found is not None:
            out.append(found)
    out.extend(_shape_container(shape))
    cache[key] = tuple(out)
    return out


def resources_of_uuid(record_uuid):
    """uuid 하나 → 판정할 스코프 대상 목록. 스코프 대상이 아니면 [].

    장치·위젯·탭·대시보드·지도·시설은 자기 자신(`_resource_of_uuid`), 지도
    도형은 `shape_resources()`, 구획은 `plot_resources()` 로 옮긴다. 그 밖
    (노트·측정 id 등)은 [].
    """
    if not isinstance(record_uuid, str) or not record_uuid:
        return []
    record_uuid = _base_id(record_uuid)
    found = _resource_of_uuid(record_uuid)
    if found is not None:
        return [found]
    from aot.databases.models import GeoShape
    shape = GeoShape.query.filter(GeoShape.unique_id == record_uuid).first()
    if shape is not None:
        return shape_resources(shape)
    from aot.databases.models.geo_plot import GeoPlot
    plot = GeoPlot.query.filter(GeoPlot.unique_id == record_uuid).first()
    return plot_resources(plot)


def plot_resources(plot):
    """구획 하나가 걸리는 스코프 대상 — [(kind, uuid)] 한 줄.

    구획은 그 자신이 grant 단위가 아니다. 지도 도형과 같은 규칙으로 담은
    자원에서 판정한다: 시설 구획(`facility_uuid`)은 그 시설, 아니면 그 지도
    (`geo_id`, NOT NULL). 구획 쓰기가 지도 스코프를 건너뛰던 구멍(권한 감사
    MCP-A, 2026-12-20 결정 — 제어와 같은 방식으로 스코프를 건다).
    앞 판정(`resources_of_uuid`)과 쓰기 시점(`write_scope._row_refs`)이 이
    함수 하나를 쓴다.
    """
    if plot is None:
        return []
    facility_uuid = getattr(plot, 'facility_uuid', None)
    if facility_uuid:
        return [('geo_facility', facility_uuid)]
    geo_id = getattr(plot, 'geo_id', None)
    if geo_id:
        return [('geo_map', geo_id)]
    return []


def _can_operate_kind(kind, resource_uuid, user=None):
    if kind == 'device':
        return can_operate_device(resource_uuid, user=user)
    if kind == 'widget':
        return can_operate_widget(resource_uuid, user=user)
    from aot.databases.models.user_group import (RESOURCE_DASHBOARD,
                                                 RESOURCE_GEO_FACILITY,
                                                 RESOURCE_GEO_MAP,
                                                 RESOURCE_TAB)
    resource_type = {'tab': RESOURCE_TAB, 'dashboard': RESOURCE_DASHBOARD,
                     'geo_map': RESOURCE_GEO_MAP,
                     'geo_facility': RESOURCE_GEO_FACILITY}.get(kind)
    if resource_type is None:
        return False                     # 모르는 종류 — 좁은 쪽으로
    return can_operate(resource_type, resource_uuid, user=user)


def can_operate_uuid(record_uuid, user=None):
    """이 사람이 이 uuid 가 가리키는 것을 조작할 수 있는가.

    `resources_of_uuid()` 가 돌려준 대상 **전부**를 통과해야 한다. 스코프
    대상이 아닌 uuid 는 통과(판정할 자원이 없다). 지도 도형(구역·부지·시설
    외곽선·시설 구획)은 그것을 담은 시설, 없으면 지도로 판정한다 — 설계
    §6-2a·§8-2.

    ⚠ 앞 판정(짐작)용이다. 경계는 처리기가 실제 대상을 쥔 자리의
    `write_scope.enforce` 이고, 그것도 같은 `shape_resources()` 를 쓴다.
    """
    if not scoping_active():
        return True
    if is_exempt(user):
        return True
    for kind, resource_uuid in resources_of_uuid(record_uuid):
        if not _can_operate_kind(kind, resource_uuid, user=user):
            return False
    return True


def can_operate_tool_call(tool_name, arguments, user=None, write_tools=None):
    """AI·MCP 도구 호출 하나를 판정한다 (A2).

    정본 설계: `docs/design/access-scope-groups.md` §6-2

    **읽기 도구는 보지 않는다** — A 범위에서 보기는 전원 공개다(§1-A).
    쓰기 도구만 대상이고, 인자 안의 uuid 를 전부 훑어 그중 스코프 대상이
    하나라도 거부되면 거부한다. 다 훑지 못하는 인자(`scan_limits_exceeded`)는
    `(False, SCAN_LIMIT)` 로 거부한다.

    ⚠ **이것은 짐작이다 — 경계가 아니다.** 처리기는 대상을 이름·별칭·자식
    행 id 로도 풀기 때문에 인자만 보고는 다 알 수 없다. 경계는 처리기가 실제
    대상을 손에 쥔 자리의 `write_scope.enforce` 다(설계 §6-2a). 이 함수는 어차피
    거부될 호출이 승인 큐에 들어가지 않게 하는 이른 거부로 남는다.

    `user` 가 `None` 이고 요청 컨텍스트도 없으면 **사람이 없는 호출**이라
    면제다(§6-1·§6-2 — 백그라운드 AI 잡·주기 요약). 그 면제는 A1 이 막은 것을
    여는 구멍이므로 설계 문서와 매뉴얼에 적혀 있다.

    ⚠ **서비스 계정을 `user=` 로 넘기지 말 것.** 내부 AI 의 면제 근거는 계정이
    아니라 **사람이 없다는 것**이다(`is_exempt` 주석 참조). 넘기면 판정 근거가
    계정으로 바뀌어, 내부 AI 가 아무것도 못 하게 되거나 그것을 고치려다 외부
    클라이언트까지 함께 열게 된다.
    """
    if not scoping_active():
        return True, None
    if write_tools is None:
        try:
            from aot.tools.mcp_safety_gate import write_tools as _wt
            write_tools = _wt()
        except Exception:
            return True, None
    if tool_name not in write_tools:
        return True, None
    if is_exempt(user):
        return True, None

    # 다 훑지 못하는 인자는 거부한다 — 건너뛴 자리가 곧 우회로다. 판정
    # 사본에 덧붙인 풀린 id 목록(`tool_execution.SCOPE_RESOLVED_KEY`)은 호출자가
    # 보낸 것이 아니라 세지 않는다(항목마다 id 가 둘 풀리면 정상 일괄도 넘는다).
    _sent = ({k: v for k, v in arguments.items()
              if k != '_scope_resolved_targets'}
             if isinstance(arguments, dict) else arguments)
    if scan_limits_exceeded(_sent):
        return False, SCAN_LIMIT

    # 판정은 `can_operate_uuid()` 하나에 맡긴다 — 지도 도형(구역 등)을 담은
    # 시설·지도로 옮기는 규칙도 거기 있다. 돌려주는 "거부된 id" 는 인자에
    # **실제로 있던 값**이다(안에서 시설·지도로 옮겨 판정했더라도) — 호출자가
    # 자기가 준 인자에서 원인을 찾을 수 있어야 한다.
    for value in dict.fromkeys(_uuid_values(arguments)):
        if not can_operate_uuid(value, user=user):
            return False, value
    return True, None


#: 거부 문구. **모든 거부가 같은 말을 해야 한다** — 자리마다 다르게 쓰면
#: 사용자는 "권한이 없다" 와 "고장났다" 를 구분하지 못하고, 지원 요청이
#: 들어와도 어느 게이트가 막았는지 알 수 없다.
def deny_message():
    try:
        from flask_babel import gettext
        return gettext(
            "This resource is assigned to another group. "
            "Ask an administrator for access.")
    except Exception:                    # pragma: no cover - 번역 없는 환경
        return "This resource is assigned to another group."


def refusal_response():
    """웹 쓰기 라우트의 그룹 스코프 거부 응답 — (JSON, 403).

    지도 쓰기 라우트가 같은 모양으로 거부하게 한 곳에 둔다
    (`reason_code='group_scope'`, 구획 라우트 `_require_edit` 와 같다).
    """
    from flask import jsonify
    return jsonify({'ok': False, 'reason_code': 'group_scope',
                    'message': deny_message()}), 403


# ---------------------------------------------------- 부여 영향 미리보기

def grant_impact(resource_type, resource_uuid, group_uuids,
                 pending_members=None):
    """이 자원을 `group_uuids` 에만 부여하면 **누가 조작을 잃는가**.

    default-open 이 업그레이드를 무해하게 만드는 것은 grant 가 0건인 동안뿐이다.
    관리자가 탭 하나에 그룹을 처음 붙이는 순간 그 탭을 조작하던 사람들이
    **조용히** 잃는다 — 부여 화면이 그 사실을 미리 말해야 한다(원칙 2).

    §8-5 의 감사 로그가 사후 추적이라면 이것은 사전 고지다.

    Args:
        pending_members: {group_uuid: [user_uuid, ...]} — **아직 저장되지 않은**
            멤버 구성. 화면에서 멤버와 부여는 같은 폼으로 함께 저장되므로,
            저장된 멤버만 보면 방금 추가한 사람이 계속 "잃는 사람" 으로 나온다.
            그러면 미리보기가 늘 실제보다 많이 세고, 관리자는 곧 그것을 무시하게
            된다 — 무시되는 경고는 없는 것과 같다.

    Returns:
        dict: before/after/losing 인원과 잃는 사람 이름 목록.
    """
    models = _models()
    User = models['User']
    Role = models['Role']
    Member = models['UserGroupMember']

    roles = {r.id: r for r in Role.query.all()}

    def _can_control(role):
        # 애초에 조작할 수 없던 사람은 "잃는" 것이 없다. 역할 축을 무시하고
        # 세면 Monitor 까지 포함돼 숫자가 실제보다 커지고, 그 숫자를 보고
        # 부여를 망설이게 된다.
        if role is None:
            return False
        return bool(role.edit_controllers or role.edit_settings)

    # 서비스 계정은 사람이 아니다. 세면 "누가 잃는가" 에 로그인할 수도 없는
    # 이름이 섞여, 그 목록을 보고 부여를 망설이게 된다. 그리고 내부 AI 의
    # 호출은 어차피 **사람이 없는 호출**이라 면제다(설계 §6-2).
    #
    # 이름이 아니라 `auth_provider` 로 가른다 — 사람이 같은 이름을 먼저
    # 차지했을 수 있고, 그 판별 기준은 `mcp_auth.ensure_service_account()` 와
    # 같아야 한다.
    candidates = [u for u in User.query.filter(User.is_enabled.is_(True)).all()
                  if getattr(u, 'auth_provider', None) != 'system'
                  and _can_control(roles.get(u.role_id))]

    exempt = {u.unique_id for u in candidates
              if getattr(roles.get(u.role_id), 'bypass_group_scope', False)}

    # 장치 부여는 탭 판정을 **더해서** 좁힌다 — 탭이 이미 거부한 사람은 지금도, 부여 뒤에도
    # 조작하지 못하므로 "잃는 사람" 에서 뺀다(탭 부여가 없으면 모두 통과).
    if resource_type == 'device':
        tab_uuid = tab_of_device(resource_uuid)
        tab_grants = _grants_for('tab', tab_uuid) if tab_uuid else []
        if tab_grants:
            from aot.databases.models.user_group import LEVEL_OPERATE as _OP
            tab_groups = {g for g, lv in tab_grants if lv == _OP}
            tab_members = {m.user_uuid for m in Member.query.filter(
                Member.group_uuid.in_(tab_groups)).all()} if tab_groups else set()
            candidates = [u for u in candidates
                          if u.unique_id in tab_members
                          or getattr(roles.get(u.role_id), 'bypass_group_scope', False)]

    # 지금 조작 가능한 사람
    current_grants = _grants_for(resource_type, resource_uuid)
    if not current_grants:
        before = {u.unique_id for u in candidates}
    else:
        from aot.databases.models.user_group import LEVEL_OPERATE
        granted_groups = {g for g, lv in current_grants if lv == LEVEL_OPERATE}
        members = {m.user_uuid for m in Member.query.filter(
            Member.group_uuid.in_(granted_groups)).all()} if granted_groups else set()
        before = (members & {u.unique_id for u in candidates}) | exempt

    # 부여 후
    target = set(group_uuids or ())
    if not target:
        after = {u.unique_id for u in candidates}       # 부여를 비우면 전원 공개로 돌아간다
    else:
        overrides = pending_members or {}
        stored = {g for g in target if g not in overrides}
        members = set()
        if stored:
            members |= {m.user_uuid for m in Member.query.filter(
                Member.group_uuid.in_(stored)).all()}
        for group_uuid in target:
            if group_uuid in overrides:
                members |= set(overrides[group_uuid] or ())
        after = (members & {u.unique_id for u in candidates}) | exempt

    losing = before - after
    by_uuid = {u.unique_id: u for u in candidates}
    return {
        'before': len(before),
        'after': len(after),
        'losing': len(losing),
        'losing_names': sorted(
            (by_uuid[x].full_name or by_uuid[x].name) for x in losing
            if x in by_uuid),
        # 부여를 켜는 순간 아무도 조작할 수 없게 되는 경우. 관리자가 자기
        # 자신까지 잠그는 실수는 화면이 막아야 한다.
        'locks_out_everyone': len(after) == 0,
    }
