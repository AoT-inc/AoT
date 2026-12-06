#!/usr/bin/env python3
"""지도 데이터 무결성 체커 (읽기 전용).

GeoShape 는 도형의 종류를 두 곳에 들고 있다 — `type` 컬럼과
`feature.properties.aot_type`. 코드는 aot_type 을 정본으로 취급하지만
(geo_overlays.py 의 `props.get('aot_type', 'feature')`), 둘이 어긋나도 막는
장치가 없다. 그리고 `type` 컬럼에는 `default='feature'` 라는 조용한 폴백이
있어서, 도형을 만드는 코드가 type 을 한 번 빠뜨리면 에러 없이 'feature' 가
들어간다.

어긋난 뒤가 진짜 문제다. save_overlays() 는 갱신 대상도 삭제 범위도 전부
`type=target_type` 으로 스코프하므로, type 이 어긋나 있으면 "기존 것 없음"으로
판정해 UPDATE 대신 INSERT 하고 옛 행은 삭제 범위 밖이라 그대로 남는다. 저장
한 번에 같은 도형이 두 벌이 되는데 아무 에러도 안 난다.

오염은 즉시 드러나지 않는다. 읽는 경로마다 기준이 달라(어떤 곳은 type, 어떤
곳은 aot_type, collect_devices 는 필터 없음) 부분적으로만 망가진 채 몇 주씩
굴러가다, 업그레이드로 읽기 경로가 바뀌거나 정상 데이터가 하나 들어오는
순간 드러난다. 그래서 항상 "업데이트 직후" 발견되지만 원인은 훨씬 전이다.

  2026-07-28  clone_map_config() 가 type 을 안 넘겨 김제 지도 도형 98개가
              'feature' 로 복제됨 → 3분 뒤 편집기 저장이 올바른 타입으로 한 벌
              더 INSERT → 두 벌. 6일간 아무도 몰랐고, 08-03 시설 하나를
              추가하자 "예전 시설이 지도에서 사라짐"으로 표면화됐다.

검사 항목 13종 (GeoShape 9 + GeoPlot 4):
  type-mismatch   type 컬럼 ≠ properties.aot_type
  duplicate       같은 지도 안에서 (종류, 기하) 가 겹치는 도형.
                  좌표는 --tolerance(기본 1e-6 도, 약 0.1m) 로 반올림해 비교한다
                  — 완전 일치만 보면 저장 사이에 라벨이 몇 m 움직인 중복을 놓친다.
                  장치를 매단 도형은 **장치 신원까지 같아야** 중복이다: 마커는
                  등록 시 부모 구역 중심점에 놓이므로 서로 다른 장치의 마커가
                  같은 좌표에 겹치는 것이 정상이다(2026-09-06 Japan 지도에서
                  장치 15개가 그렇게 보고됐고, keep_suggestion 을 따랐다면
                  멀쩡한 마커 14개가 지워졌다).
  dangling-link   Input/Output/PID/Trigger/Conditional/CustomController/Function
                  의 map_overlay_id 가 없는 GeoShape.id 를 가리킴
  orphan-facility GeoFacility.shape_uuid 가 없는 GeoShape 를 가리킴
  orphan-label    라벨의 parent_node_id 가 어떤 도형에도 해소되지 않음
  equipment-sprinkler-marker  equipment_collection 번들 **안쪽** JSON 에 남은
                  스프링클러 점 마커(sub_type='sprinkler'). duplicate 검사는
                  DUP_EXEMPT_TYPES 때문에 번들 안을 못 보므로 따로 연다 — 정본
                  이미터는 sprinkler_coverage 하나뿐이고 점 마커는 화면용
                  장식이라 애초에 저장돼선 안 된다(2026-09-03 사건, cleanup은
                  fix_geo_sprinkler_markers.py).

공간-장치 바인딩(docs/design/geo-device-binding.md) 관련 3종:

  orphan-device-shape  GeoShape.device_id 가 실존하지 않는 장치를 가리킴.
                  장치 삭제 진입점 17곳(utils 7 + tab_service 7 + 진단 3) 중
                  도형을 정리하는 곳은 4곳뿐이라, 나머지로 지운 장치의 도형은
                  아무 에러 없이 남아 지도에 계속 그려진다. dangling-link 는
                  사망 컬럼 map_overlay_id 만 보므로 이걸 못 잡는다.
  dangling-fitting  GeoFacility 의 JSON 참조(fittings.actuator_id/input_id,
                  actuators.device_uuid, sensors.device_id,
                  weather_bindings.input_uuid)가 실존하지 않는 장치를 가리킴.
                  JSON 안이라 DB 가 볼 수 없고 어느 삭제 경로도 정리하지
                  않는다 — 탐지가 유일한 방어다.
  duplicate-fitting-id  GeoFacility.fittings 안에서 같은 id 를 쓰는 설비가 둘
                  이상. id 는 설비의 신원인데 읽는 쪽마다 해석이 다르다 —
                  면적·유량은 행마다 더하고, 배선은 첫 행이, 베이 귀속은
                  마지막 행이 이긴다. 편집기의 삭제도 id 로 지우므로 하나를
                  지우면 쌍둥이까지 사라진다. identical=True 면 내용도 같아
                  합쳐도 잃을 것이 없고, False 면 사람이 봐야 한다.
  binding-drift   레거시 저장처에는 있는데 geo_binding 에 현재 바인딩이 없는
                  연결. 두 저장처가 공존하는 Phase B 완료 전까지의 감시자다.
                  geo_binding 테이블이 없는 설치에서는 건너뛴다.
                  **자리는 매여 있고 컬럼만 옛 장치를 가리키는** 경우는 제외한다 —
                  L4(C-4) 부터 컬럼은 읽지도 쓰지도 않아 교체 때 따라가지 않는다.
                  세면 숫자가 영영 0 이 되지 않고 진짜 드리프트(자리에 바인딩이
                  아예 없음 = p7_05 가 못 옮긴 연결)가 그 잡음에 묻힌다.

공간 구획(docs/design/geo-plot-instance.md) 관련 9종:

  plot-bad-geometry   기하가 Polygon/MultiPolygon 이 아님(VP-1). 지도에
                  아예 그려지지 않는다 — 목록에는 있는데 화면에 없는 상태.
  plot-bad-dates      ended_on < started_on (VP-2).
  plot-embedded-ref   feature.properties 에 device_id/색 사본 각인(VP-4).
                  사본은 원본이 바뀌어도 따라오지 않아 조용히 갈린다.
  plot-phantom-map    GeoMap 행이 없는 geo_id — 자동 삭제 금지.
  plot-no-location    기하도 시설 부모도 없음(VP-7). 지도에 그려지지 않고
                          어떤 소속 판정에도 걸리지 않는 유령 구획이다.
  plot-dangling-facility  실존하지 않는 시설을 가리킴. 기하 없는 구획이면
                          위치의 정본이 통째로 사라진 상태다.
  plot-unknown-bay    시설은 있는데 그 구역이 없다(bay_count 축소·구역 병합).
                          지도에서 시설 외피로 슬그머니 넓어질 뿐 에러가 없다.
  plot-dangling-program   프로그램을 지웠는데 구획이 계속 가리킨다. 단계·목표·
                          예상 종료일이 사라지는데 화면에는 "프로그램 없음" 으로
                          만 보인다.
  plot-program-kind-mismatch  구획과 프로그램의 대상 종류가 다르다. 쓰기
                          게이트웨이가 막지만 **그것을 지나지 않은 행**은 아무도
                          보지 않는다(게이트웨이 이전 행·백필·직접 수정).
                          에러가 나지 않고, 화면에는 그럴듯한 단계와 목표가
                          뜬 채 그 값이 제어로 흐른다.

  ⚠ 구획끼리의 **겹침은 검사하지 않는다.** 간작·혼작이 정상이다(VP-3).
    "겹치면 안 될 것 같다"는 직관으로 검사를 추가하지 말 것.

쓰기는 일절 하지 않는다. 운영 서버에 그대로 돌려도 안전하다.

사용:
    python3 -m aot.scripts.check_geo_integrity              # 전체 검사
    python3 -m aot.scripts.check_geo_integrity --map <uuid> # 지도 하나만
    python3 -m aot.scripts.check_geo_integrity --json       # 기계 판독용
    python3 -m aot.scripts.check_geo_integrity --quiet      # 요약만

종료 코드 0 = 정상, 1 = 문제 발견, 2 = 검사 자체 실패.

@phase active
@stability stable
"""
import argparse
import json
import math
import sys
from collections import defaultdict

from aot.start_flask_ui import app
from aot.databases.models import (
    Camera, Conditional, CustomController, Function, GeoBinding, GeoFacility,
    GeoMap, GeoShape, Input, Output, PID, Trigger)


# map_overlay_id 를 들고 있는 모델 전부. 하나라도 빠지면 그 모델의 끊어진
# 참조를 놓친다 — 2026-08-03 정리 작업이 이 목록을 안 보고 진행해 Input 5건 +
# Output 6건의 참조를 끊었다.
OVERLAY_LINK_MODELS = (
    Input, Output, PID, Trigger, Conditional, CustomController, Function)

# 중복 판정에서 제외하는 종류. equipment_collection 은 한 행이
# FeatureCollection 을 통째로 담는 번들이라 기하 비교 대상이 아니다.
DUP_EXEMPT_TYPES = {'equipment_collection'}

# 장치 uuid 를 담을 수 있는 모델 전부(= geo_integrity_ddl.BINDABLE_DEVICE_TABLES).
# 도형 마커는 Function·PID·Trigger 에도 붙으므로 Input/Output 만 보면
# 정상 마커를 고아로 오진한다.
DEVICE_MODELS = (
    Input, Output, CustomController, Function, PID, Trigger, Conditional,
    Camera)

# GeoFacility 안에서 장치를 가리키는 (컬럼, 키) 전부. 2026-08-08 실측으로
# JSON 을 전수 순회해 뽑았다 — fittings 와 actuators 는 컬럼도 키 이름도
# 다르므로 하나만 보면 나머지를 놓친다.
FACILITY_DEVICE_REFS = (
    ('fittings', 'actuator_id'),
    ('fittings', 'input_id'),
    ('actuators', 'device_uuid'),
    ('sensors', 'device_id'),
    ('weather_bindings', 'input_uuid'),
)


def _feature(shape):
    """GeoShape.feature 를 dict 로 정규화. SQLite 는 JSON 컬럼을 문자열로
    돌려주는 경우가 있어 여기서 한 번 흡수한다."""
    raw = shape.feature
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return {}
    return raw if isinstance(raw, dict) else {}


def _props(shape):
    return _feature(shape).get('properties') or {}


def _node_id(shape):
    """도형의 논리 식별자. get_overlays() 가 node_id 없는 레거시 행에
    unique_id 를 백필하므로 여기서도 같은 규칙을 쓴다."""
    return _props(shape).get('node_id') or shape.unique_id


def _geom_key(shape, tolerance):
    """기하를 좌표 반올림 후 정규화 문자열로. 없으면 None.

    tolerance 로 반올림하는 이유: 같은 도형을 두 번 저장하는 사이 라벨/마커가
    몇 m 움직이면 좌표가 미세하게 달라진다. 완전 일치만 보면 그런 중복을
    놓친다(2026-08-03 라벨 4쌍이 정확히 이 이유로 1차 정리에서 빠졌다)."""
    geom = _feature(shape).get('geometry')
    if not isinstance(geom, dict) or not geom.get('type'):
        return None

    ndigits = max(0, -int(round(math.log10(tolerance)))) if tolerance > 0 else 12

    def _round(node):
        if isinstance(node, (int, float)):
            return round(float(node), ndigits)
        if isinstance(node, (list, tuple)):
            return [_round(x) for x in node]
        return node

    return json.dumps(
        {'type': geom['type'], 'coordinates': _round(geom.get('coordinates'))},
        sort_keys=True)


def _json_items(blob):
    """JSON 컬럼을 dict 항목 리스트로. 문자열 저장·dict 저장 모두 흡수."""
    raw = blob
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return []
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        return [x for x in raw.values() if isinstance(x, dict)]
    return []


def _binding_drift(shapes, device_ids):
    """레거시 저장처에는 있는데 현재 바인딩에는 없는 연결을 찾는다.

    Phase B 완료 전까지 두 저장처가 공존하므로, 새 연결이 한쪽에만 생기면
    조용히 갈린다. 죽은 참조는 애초에 바인딩을 만들지 않기로 한 것이므로
    (백필 정책) 드리프트에서 제외한다 — 그건 orphan-device-shape 의 몫이다.

    geo_binding 테이블이 없으면(p6_27 이전 설치) 빈 목록.

    존재 확인을 `try: 조회 except: return []` 로 하지 않는 이유: 그러면 테이블이
    **있는데 조회가 실패하는 경우**(부분 적용된 마이그레이션, 컬럼 누락, DB 파손)
    까지 함께 삼켜서 "드리프트 0건"으로 보고한다. 검사기가 아무것도 못 본 것과
    문제가 없는 것이 화면에서 구분되지 않는 것 — 이 레포가 반복해서 당한 실패
    모드다. inspector 로 "없음"만 명시적으로 처리하면 나머지 실패는 collect()
    바깥으로 올라가 `ERROR: 검사 실패`(종료 2)로 드러난다.

    (참고: 실측 결과 없는 테이블 조회가 SQLAlchemy 세션을 오염시키지는
    않는다 — 후속 ORM 조회도 미커밋 쓰기의 commit 도 정상이다. 이 함수의
    근거는 세션 보호가 아니라 위의 '침묵 실패 방지'다.)
    """
    from aot.aot_flask.extensions import db
    from sqlalchemy import inspect as sa_inspect

    try:
        if 'geo_binding' not in sa_inspect(db.engine).get_table_names():
            return []
    except Exception:
        return []

    current = set()
    bound_slots = set()
    for b in GeoBinding.query.filter(GeoBinding.valid_to.is_(None)).all():
        current.add((b.spatial_kind, b.spatial_id, b.role, b.device_id))
        bound_slots.add((b.spatial_kind, b.spatial_id, b.role))

    from aot.databases.geo_marker_kinds import MARKER_TYPE
    roles = {MARKER_TYPE: 'marker', 'device': 'area'}
    out = []
    for s in shapes:
        raw = (getattr(s, 'device_id', None) or '').strip()   # 컬럼은 p7_06 에서 사라졌다
        role = roles.get(s.type)
        if not raw or role is None:
            continue
        did = raw.split('::')[0]
        if did not in device_ids:
            continue                       # 죽은 참조 — 다른 검사 담당
        if ('shape', s.unique_id, role) in bound_slots:
            # 자리는 매여 있고 컬럼만 옛 장치를 가리킨다 — 드리프트가 아니다.
            # L4(C-4) 부터 컬럼은 **아무도 쓰지도 읽지도 않는다**: 장치를 갈아끼워도
            # (마커든 구역이든) 컬럼은 따라가지 않으므로 옛 값이 남는다. 그걸
            # 드리프트로 세면 교체가 있었던 설치에서 숫자가 영영 0 이 되지 않고,
            # 그 잡음 뒤로 **진짜** 드리프트(자리에 바인딩이 아예 없는 경우 =
            # p7_05 백필이 못 옮긴 연결)가 묻힌다. 컬럼 제거 가드가 보는 숫자가
            # 정확히 그것이다.
            continue
        if ('shape', s.unique_id, role, did) not in current:
            out.append({
                'source': 'geo_shape.device_id',
                'shape_id': s.id,
                'spatial_id': s.unique_id,
                'role': role,
                'device_id': did,
            })
    return out


def _stale_legacy_refs(device_ids):
    """원장에서 **끝난** 연결이 시설 레거시 컬럼에 그대로 남은 자리를 찾는다.

    바인딩이 끝날 때(`unbind`·`rebind`·장치 삭제) 시설 JSON 의
    `fittings[].actuator_id` 같은 레거시 사본은 정리되지 않는다. 예전
    리졸버는 "지금 유효한 바인딩이 없다" 를 "원장에 오른 적 없다" 와 같이
    봐서 그 사본을 폴백으로 되돌려 줬고, 끊은 연결이 되살아났다.

    실측(2026-09-25 로컬): イチゴ 의 측창 슬롯이 9/6 에 끊긴 `측창: 좌/우`
    (육묘장3 소유)를 되돌려 받아, 쿠마모토 코디네이터가 19일간 육묘장3 의
    측창을 제어했다. 원장은 그동안 내내 정답을 갖고 있었다.

    지금 리졸버는 이런 슬롯을 빈 슬롯으로 읽는다(`device_binding.VACATED`).
    그래도 이 검사를 severe 로 두는 이유는 둘이다 — ① 이 검사는 업그레이드
    **전** 운영 서버에도 돌리는데, 거기서는 옛 리졸버가 아직 끊긴 장치를
    제어하고 있다. ② 빈 슬롯이 됐다는 것 자체를 사람이 알아야 한다 — 그
    시설은 그 창을 **아무도 제어하지 않는** 상태다.

    죽은 참조(장치가 아예 없음)는 `dangling-fitting` 이 맡는다.
    """
    from aot.aot_flask.extensions import db
    from sqlalchemy import inspect as sa_inspect
    try:
        if 'geo_binding' not in sa_inspect(db.engine).get_table_names():
            return []
    except Exception:
        return []

    from aot.space.device_binding import _FACILITY_REFS
    history = {}          # (spatial_kind, spatial_id, role) -> (유효 여부, 마지막 장치, 끝난 시각)
    for b in GeoBinding.query.filter(
            GeoBinding.spatial_kind.in_(('fitting', 'actuator'))).all():
        key = (b.spatial_kind, b.spatial_id, b.role)
        live, last_dev, ended = history.get(key, (False, None, None))
        if b.valid_to is None:
            history[key] = (True, b.device_id, None)
        elif not live and (ended is None or b.valid_to > ended):
            history[key] = (False, b.device_id, b.valid_to)

    out = []
    for fac in GeoFacility.query.all():
        for column, key, kind, role in _FACILITY_REFS:
            for item in _json_items(getattr(fac, column, None)):
                raw = str(item.get(key) or '').strip()
                if not raw or not item.get('id'):
                    continue
                if raw.split('::')[0] not in device_ids:
                    continue               # 죽은 참조 — dangling-fitting 담당
                slot = (kind, '%s:%s' % (fac.unique_id, item['id']), role)
                live, last_dev, ended = history.get(slot, (None, None, None))
                if live is False:          # 이력은 있는데 지금 유효한 것이 없다
                    out.append({
                        'facility': fac.name,
                        'facility_uuid': fac.unique_id,
                        'column': column,
                        'key': key,
                        'item_id': item.get('id'),
                        'kind': item.get('kind') or item.get('role'),
                        'legacy_device': raw,
                        'ended_device': last_dev,
                        'ended_at': ended.isoformat() if ended else None,
                    })
    return out


def collect(map_uuid=None, tolerance=1e-6):
    """모든 검사를 돌리고 {검사이름: [문제, ...]} 를 돌려준다. 읽기 전용."""
    shapes = (GeoShape.query.filter_by(geo_id=map_uuid).all() if map_uuid
              else GeoShape.query.all())
    all_shapes = GeoShape.query.all()          # 참조 검사는 항상 전역 기준
    by_id = {s.id: s for s in all_shapes}
    by_uuid = {s.unique_id: s for s in all_shapes}
    map_names = {m.unique_id: m.name for m in GeoMap.query.all()}

    findings = defaultdict(list)

    def _where(shape):
        return {'shape_id': shape.id,
                'map': map_names.get(shape.geo_id, shape.geo_id),
                'name': _props(shape).get('name')}

    # ── type ↔ aot_type ────────────────────────────────────────────────
    for s in shapes:
        aot_type = _props(s).get('aot_type')
        if aot_type and aot_type != s.type:
            findings['type-mismatch'].append(
                dict(_where(s), type=s.type, aot_type=aot_type))

    # ── 같은 지도 안의 (종류, 기하) 중복 ────────────────────────────────
    #
    # 장치를 매단 도형은 **기하가 같아도 중복이 아니다.** 마커는 장치를
    # 등록할 때 부모 구역의 중심점에 놓이므로(ai_action_service → place_device),
    # 한 번에 여러 장치를 등록하면 서로 다른 장치의 마커가 정확히 같은
    # 좌표에 겹쳐 앉는다 — 사람이 지도에서 끌어 떼기 전까지 그 상태가 정상이다.
    # 실측(2026-09-06, Japan 지도): 장치 15개(側窓·天窓·バルブ·ポンプ…)의
    # 마커가 한 점에 모여 있었고, 이 검사는 그것을 "중복 15건" 으로 보고하며
    # `keep_suggestion` 으로 하나만 남기라고 권했다 — 그대로 따르면 멀쩡한
    # 장치 마커 14개가 지워진다.
    #
    # 마커의 진짜 중복 규칙(같은 지도·장치·채널에 마커 둘)은 이미 DB 인덱스
    # geo_itg_i2_marker_unique 가 막는다. 여기서는 장치 신원을 키에 더해,
    # "같은 장치가 같은 자리에 두 번" 인 경우만 중복으로 남긴다(채널 NULL/'0'
    # 비대칭으로 인덱스를 비켜 간 레거시 행이 그 경우다).
    # 장치 신원은 바인딩에서 읽는다(L4 — 컬럼은 더 쓰지 않는다). 컬럼만 있는
    # 옛 행은 컬럼으로 받쳐 준다.
    bound_identity = {}
    try:
        for b in GeoBinding.query.filter(
                GeoBinding.spatial_kind == 'shape',
                GeoBinding.valid_to.is_(None)).all():
            bound_identity.setdefault(b.spatial_id,
                                      (b.device_id, b.channel_id or '0'))
    except Exception:
        bound_identity = {}
    groups = defaultdict(list)
    for s in shapes:
        if s.type in DUP_EXEMPT_TYPES:
            continue
        key = _geom_key(s, tolerance)
        if key:
            identity = bound_identity.get(s.unique_id) or (
                (s.device_id, s.channel_id or '0')
                if getattr(s, 'device_id', None) else None)  # p7_06 이후엔 항상 None
            groups[(s.geo_id, s.type, key, identity)].append(s)
    for (geo_id, stype, _, _identity), members in groups.items():
        if len(members) > 1:
            members.sort(key=lambda s: s.id)
            findings['duplicate'].append({
                'map': map_names.get(geo_id, geo_id),
                'type': stype,
                'name': _props(members[0]).get('name'),
                'shape_ids': [s.id for s in members],
                'keep_suggestion': members[0].id,
            })

    # ── 끊어진 map_overlay_id ──────────────────────────────────────────
    for model in OVERLAY_LINK_MODELS:
        if not hasattr(model, 'map_overlay_id'):
            continue
        for row in model.query.filter(model.map_overlay_id.isnot(None)).all():
            if row.map_overlay_id not in by_id:
                findings['dangling-link'].append({
                    'model': model.__name__,
                    'name': getattr(row, 'name', None),
                    'unique_id': getattr(row, 'unique_id', None),
                    'map_overlay_id': row.map_overlay_id,
                })

    # ── 고아 GeoFacility ───────────────────────────────────────────────
    _facility_shape_uuids = set()
    for fac in GeoFacility.query.all():
        _facility_shape_uuids.add(fac.shape_uuid)
        if fac.shape_uuid not in by_uuid:
            findings['orphan-facility'].append({
                'facility': fac.name,
                'facility_uuid': fac.unique_id,
                'shape_uuid': fac.shape_uuid,
                'map': map_names.get(fac.geo_id, fac.geo_id),
            })

    # ── 등록되지 않은 시설 도형 (위와 **반대 방향**) ───────────────────
    #
    # `type='facility'` 인데 `GeoFacility` 행이 없다. geo/design 에서 시설
    # 종류로 그렸지만 시설 편집기에서 등록하지 않은 경우다(로컬 실측 4건).
    #
    # 조용한 이유: 지도에는 멀쩡히 그려지고 아무 에러도 안 난다. 그런데 시설
    # 모달은 `GeoFacility` 로 열리므로 **눌러도 아무 일이 일어나지 않는다** —
    # 필지 모달의 목록은 이제 그런 줄을 아예 빼므로(존재하지 않는 링크를 만들지
    # 않는다) 화면에서는 더 안 보인다. 그래서 이 검사가 유일한 통로다.
    for shape in shapes:
        if shape.type != 'facility':
            continue
        if shape.unique_id in _facility_shape_uuids:
            continue
        props = (shape.feature or {}).get('properties') or {}
        findings['unregistered-facility-shape'].append({
            'shape_uuid': shape.unique_id,
            'name': props.get('label_name') or props.get('name'),
            'map': map_names.get(shape.geo_id, shape.geo_id),
        })

    # ── 부모를 잃은 라벨 ───────────────────────────────────────────────
    nodes_by_map = defaultdict(set)
    for s in all_shapes:
        nodes_by_map[s.geo_id].add(_node_id(s))
    for s in shapes:
        parent = _props(s).get('parent_node_id')
        if parent and parent not in nodes_by_map[s.geo_id]:
            findings['orphan-label'].append(
                dict(_where(s), type=s.type, parent_node_id=parent))

    # ── 실존하지 않는 장치를 가리키는 도형 ──────────────────────────────
    # 장치 삭제 경로 17곳 중 도형을 정리하는 곳은 4곳뿐이라, 나머지 13곳으로
    # 지운 장치의 도형은 아무 에러 없이 남는다. 지금까지 이걸 보는 검사가
    # 없었다(dangling-link 는 사망 컬럼 map_overlay_id 만 본다).
    device_ids = set()
    for model in DEVICE_MODELS:
        try:
            device_ids.update(
                r[0] for r in model.query.with_entities(model.unique_id).all())
        except Exception:
            continue
    # 장치 연결의 정본은 현재 바인딩이다(L4 — 컬럼은 p7_06 에서 지웠다). 현재
    # 바인딩이 실존하지 않는 장치를 가리키는 도형을 찾는다.
    _by_uid = {s.unique_id: s for s in shapes}
    try:
        _current = GeoBinding.query.filter(
            GeoBinding.spatial_kind == 'shape',
            GeoBinding.valid_to.is_(None)).all()
    except Exception:
        _current = []
    for b in _current:
        s = _by_uid.get(b.spatial_id)
        if s is None or b.device_id in device_ids:
            continue
        findings['orphan-device-shape'].append(
            dict(_where(s), type=s.type, device_id=b.device_id,
                 channel_id=b.channel_id))

    # ── 같은 id 를 쓰는 설비 ────────────────────────────────────────────
    # id 는 설비의 신원이고 읽는 쪽마다 다르게 해석한다 — 면적·유량은 행마다
    # 더하고, 배선은 첫 행이, 베이 귀속은 마지막 행이 이긴다. 그래서 겹친 id
    # 하나가 소비자별로 다른 답을 만든다. 저장 경로는 이제 막지만(2026-09-08),
    # 이미 들어와 있는 것과 다른 경로로 들어온 것은 여기서만 보인다.
    # 자동으로 고치지 않는다: 실측된 두 사례가 정확히 반대였다 — 낡은 치수 대
    # 현재 치수인 외피 창은 낡은 쪽을 버려야 했고, 같은 id 를 받은 스프링클러
    # 둘은 양쪽 다 실재해서 하나에 새 id 를 줘야 했다.
    for fac in GeoFacility.query.all():
        by_id = defaultdict(list)
        for item in _json_items(getattr(fac, 'fittings', None)):
            fid = item.get('id')
            if fid:
                by_id[fid].append(item)
        for fid, items in by_id.items():
            if len(items) < 2:
                continue
            try:
                identical = len({json.dumps(i, sort_keys=True, default=str)
                                 for i in items}) == 1
            except (TypeError, ValueError):
                identical = False
            findings['duplicate-fitting-id'].append({
                'facility': fac.name,
                'facility_uuid': fac.unique_id,
                'item_id': fid,
                'kind': items[0].get('kind'),
                'count': len(items),
                # 내용까지 같으면 하나로 합쳐도 잃을 것이 없다. 다르면 어느
                # 쪽이 진짜인지 사람이 봐야 한다.
                'identical': identical,
            })

    # ── 실존하지 않는 장치를 가리키는 시설 참조 ─────────────────────────
    # JSON blob 안의 참조는 어느 삭제 경로도 정리하지 않는다 — DB 가 볼 수
    # 없는 자리이기 때문이다. 그래서 탐지 계층이 유일한 방어다.
    for fac in GeoFacility.query.all():
        for column, key in FACILITY_DEVICE_REFS:
            for item in _json_items(getattr(fac, column, None)):
                raw = str(item.get(key) or '').strip()
                if not raw:
                    continue
                if raw.split('::')[0] not in device_ids:
                    findings['dangling-fitting'].append({
                        'facility': fac.name,
                        'facility_uuid': fac.unique_id,
                        'column': column,
                        'key': key,
                        'item_id': item.get('id'),
                        'kind': item.get('kind') or item.get('role'),
                        'device_id': raw,
                        'map': map_names.get(fac.geo_id, fac.geo_id),
                    })

    # ── 원장이 끊은 연결이 시설 레거시 컬럼에 남음 (2026-09-25) ──────────
    # `binding-drift` 는 **지도 도형만** 본다. 시설 fitting·actuators 의
    # 레거시 참조와 원장을 대조하는 검사는 처음부터 없었다 — 그래서 이
    # 부류가 한 번도 보고된 적이 없다.
    for item in _stale_legacy_refs(device_ids):
        findings['stale-legacy-ref'].append(item)

    # ── 레거시 저장처 ↔ geo_binding 드리프트 ────────────────────────────
    # 이중 저장 기간(Phase B 완료 전)의 감시자. 백필 이후 새로 생긴 연결이
    # 바인딩에 반영되지 않으면 여기서 드러난다. 테이블이 없는 설치
    # (p6_27 이전)에서는 검사 자체를 건너뛴다 — 없는 것은 어긋날 수 없다.
    drift = _binding_drift(shapes, device_ids)
    if drift:
        findings['binding-drift'].extend(drift)

    # ── 유령 지도 (GeoMap 행 없는 geo_id) ───────────────────────────────
    # 자동 삭제 금지: get_overlays 는 GeoMap 존재를 확인하지 않으므로
    # 위젯에 저장된 낡은 map_uuid 로 여전히 렌더링될 수 있다. 위젯
    # custom_options 참조 여부를 확인한 뒤 사람이 처분을 정한다.
    # (I8 트리거는 신규 유령 생성만 막는다 — 기존 행은 여기 보고가 전부다.)
    phantom = defaultdict(list)
    for s in shapes:
        if s.geo_id not in map_names:
            phantom[s.geo_id].append(s.id)
    for geo_id, ids in phantom.items():
        findings['phantom-map'].append({
            'geo_id': geo_id, 'shape_count': len(ids),
            'shape_ids': ids[:20]})

    # ── 식생 구획(작기) ────────────────────────────────────────────────
    _collect_plots(findings, map_uuid, map_names)
    _check_containment_cache(findings, map_uuid, map_names)

    # ── equipment_collection 번들 안의 스프링클러 점 마커 잔존/중복 ───────
    # DUP_EXEMPT_TYPES 가 'equipment_collection' 을 통째로 빼므로 위의
    # duplicate 검사는 번들 **안쪽** JSON 은 못 본다 — 여기서 따로 연다.
    _check_equipment_bundle_sprinklers(findings, shapes, map_names, tolerance)

    # ── 장치 위치 드리프트 (L0, 보고만) ─────────────────────────────────
    # 판정 본체는 check_device_location_drift 하나다. 상세·verbose 는 거기서.
    if not map_uuid:
        _check_device_location_drift(findings)

    return dict(findings), len(shapes)


def _collect_plots(findings, map_uuid, map_names):
    """GeoPlot 불변식 VP-1·VP-2·VP-4·VP-7 + 유령 지도 + 죽은 시설 참조.

    GeoPlot 은 GeoShape 가 아니라 별도 테이블이므로 위 검사들의 대상이
    아니다(그것이 이 설계의 요점이다 — docs/design/geo-vegetation-plot.md).
    대신 자기 불변식은 여기서 함께 본다: 검사기를 둘로 나누면 한쪽만 돌리는
    운용이 생기고, 그러면 안 도는 쪽이 조용히 썩는다.

    **겹침은 검사하지 않는다.** 간작·혼작은 정상이다(VP-3) — 여기에 겹침
    검사를 추가하지 말 것.
    """
    try:
        from aot.databases.models import GeoPlot
    except ImportError:
        return          # 마이그레이션 전 설치 — 검사할 것이 없다

    try:
        rows = (GeoPlot.query.filter_by(geo_id=map_uuid).all() if map_uuid
                else GeoPlot.query.all())
    except Exception:
        # 테이블이 아직 없는 서버(p6_34 미적용). 검사 실패로 올리지 않는다 —
        # 나머지 8종의 판정을 가리면 안 된다.
        return

    forbidden = ('device_id', 'channel_id', 'color', 'zone_uuid', 'zone_id')

    # 시설 부모 참조(p6_39)를 대조할 실존 시설 id 집합.
    try:
        from aot.databases.models import GeoFacility
        facilities = {f.unique_id: f for f in GeoFacility.query.all()}
    except Exception:
        facilities = {}
    facility_ids = set(facilities)

    # 프로그램은 구획보다 훨씬 적다 — 한 번에 읽어 두고 대조한다.
    # 테이블이 없는 설치(업그레이드 전)에서는 두 검사를 건너뛴다: 없는 것을
    # 근거로 "끊어졌다" 고 말하면 정상 서버가 매번 문제로 잡힌다.
    program_kinds = {}
    have_programs = True
    try:
        from aot.databases.models import GeoProgram
        program_kinds = {p.unique_id: (p.kind or 'vegetation')
                         for p in GeoProgram.query.all()}
    except Exception:
        have_programs = False

    _bay_cache = {}

    def _facility_bay_ids(uuid):
        """시설의 구역 id 집합. 목록을 못 만드는 시설(치수 미입력)은 빈 집합 —
        근거 없이 "없는 구역" 이라고 말하지 않는다."""
        if uuid in _bay_cache:
            return _bay_cache[uuid]
        ids = set()
        try:
            from aot.space.facility_bays import plot_bay_ids
            ids = plot_bay_ids(facilities[uuid])
        except Exception:
            ids = set()
        _bay_cache[uuid] = ids
        return ids

    _cap_cache = {}

    def _facility_bay_capacities(uuid):
        """시설의 구역 총량 `{bay_id: {...}}` (p6_50). 못 읽으면 빈 dict —
        근거 없이 "총량이 없다" 고 말하지 않는다."""
        if uuid in _cap_cache:
            return _cap_cache[uuid]
        caps = {}
        try:
            from aot.space.plot_context import bay_capacities
            caps = bay_capacities(facilities[uuid]) or {}
        except Exception:
            caps = {}
        _cap_cache[uuid] = caps
        return caps

    for r in rows:
        where = {'plot_id': r.id, 'unique_id': r.unique_id,
                 'subject': r.subject,
                 'map': map_names.get(r.geo_id, r.geo_id)}

        feat = r.feature if isinstance(r.feature, dict) else {}
        geom = feat.get('geometry') if isinstance(feat, dict) else None
        gtype = (geom or {}).get('type')
        facility_uuid = getattr(r, 'facility_uuid', None)

        # 기하가 **없는 것**은 시설 구획(p6_39)에서 정상이다 — 위치의 정본이
        # 부모(facility_uuid/bay_id)다. 그래서 VP-1(폴리곤이어야 한다)은 기하가
        # 있을 때만 본다. 여기서 거르지 않으면 정상 시설 구획이 전부 위반으로
        # 올라와, 진짜 위반이 그 안에 묻힌다.
        if geom is not None:
            if gtype not in ('Polygon', 'MultiPolygon'):
                findings['plot-bad-geometry'].append(
                    dict(where, geometry_type=gtype))
        elif not facility_uuid:
            # VP-7 — 기하도 부모도 없다. 어디에도 없는 구획이라 지도에 그려지지
            # 않고 어떤 소속 판정에도 걸리지 않는다.
            findings['plot-no-location'].append(dict(where))

        # 죽은 시설 참조. 시설을 지웠는데 구획이 남으면 위치의 정본이 사라진
        # 것이라, 기하 없는 구획은 그 순간 지도에서 통째로 사라진다.
        if facility_uuid and facility_uuid not in facility_ids:
            findings['plot-dangling-facility'].append(
                dict(where, facility_uuid=facility_uuid,
                     has_geometry=bool(geom)))
        elif facility_uuid and getattr(r, 'bay_id', None):
            # 시설은 살아 있는데 그 **구역**이 없다. bay_count 를 줄이거나 구역을
            # 병합하면 생긴다 — 에러가 나지 않고, 지도에서는 시설 외피로 슬그머니
            # 넓어질 뿐이라 아무도 모른 채 굴러간다. 저장 시점에도 경고하지만
            # (facility_io._orphaned_plots) 그때 넘긴 것이 여기 남는다.
            valid = _facility_bay_ids(facility_uuid)
            if valid and r.bay_id not in valid:
                findings['plot-unknown-bay'].append(
                    dict(where, facility_uuid=facility_uuid, bay_id=r.bay_id))

        # 몫은 적혀 있는데 분모가 없다 (p6_50). 총량을 지우거나 구역을 다시
        # 구성하면 생긴다 — `{'amount': 4}` 만 남은 구획은 화면에서 "4" 라는
        # 단위 없는 숫자가 되고, 사람은 그것이 베드인지 %인지 알 수 없다.
        # 값을 지우지는 않는다(총량을 다시 적으면 그대로 되살아난다) — 그래서
        # 자동으로 낫지 않고, 이 검사만이 그 상태를 본다.
        alloc = getattr(r, 'allocation', None)
        if isinstance(alloc, dict) and alloc.get('amount') is not None:
            if not facility_uuid:
                findings['plot-orphan-allocation'].append(
                    dict(where, amount=alloc.get('amount'), reason='no-facility'))
            elif facility_uuid in facility_ids:
                caps = _facility_bay_capacities(facility_uuid)
                if not caps.get(getattr(r, 'bay_id', None)):
                    findings['plot-orphan-allocation'].append(
                        dict(where, facility_uuid=facility_uuid,
                             bay_id=getattr(r, 'bay_id', None),
                             amount=alloc.get('amount'), reason='no-capacity'))

        if r.ended_on and r.started_on and r.ended_on < r.started_on:
            findings['plot-bad-dates'].append(
                dict(where, started_on=str(r.started_on),
                     ended_on=str(r.ended_on)))

        props = (feat.get('properties') or {}) if isinstance(feat, dict) else {}
        embedded = [k for k in forbidden if k in props]
        if embedded:
            findings['plot-embedded-ref'].append(
                dict(where, keys=embedded))

        if r.geo_id not in map_names:
            findings['plot-phantom-map'].append(
                dict(where, geo_id=r.geo_id))

        # 프로그램 참조 2종. 쓰기 게이트웨이(`plot_io.save_plot`)가 붙일 때와
        # 종류만 바꿀 때 둘 다 막지만, **그 게이트웨이를 지나지 않은 행**은
        # 아무도 보지 않는다 — 게이트웨이가 생기기 전에 만들어진 행, 백필,
        # 사람이 직접 고친 DB. 이 도메인이 반복해서 겪은 모양 그대로다.
        prog_uuid = getattr(r, 'program_uuid', None)
        if prog_uuid and have_programs:
            prog_kind = program_kinds.get(prog_uuid)
            if prog_kind is None:
                # 프로그램을 지웠는데 구획이 남았다. 단계·목표·예상 종료일이
                # 통째로 사라지는데 화면에는 "프로그램 없음" 으로만 보인다.
                findings['plot-dangling-program'].append(
                    dict(where, program_uuid=prog_uuid))
            elif prog_kind != (getattr(r, 'kind', None) or 'vegetation'):
                # 종류가 어긋난 채 붙어 있다. **에러가 나지 않는다** — 화면에는
                # 그럴듯한 단계와 목표가 뜨고, 그 값이 그대로 제어로 흐른다.
                findings['plot-program-kind-mismatch'].append(
                    dict(where, plot_kind=(getattr(r, 'kind', None)
                                           or 'vegetation'),
                         program_kind=prog_kind, program_uuid=prog_uuid))


def _check_equipment_bundle_sprinklers(findings, shapes, map_names, tolerance):
    """equipment_collection 번들 안의 스프링클러 점 마커(sub_type='sprinkler')를 본다.

    정본 이미터는 `sprinkler_coverage`(원형 커버리지) 하나뿐이고, 점 마커는
    편집 세션에서만 보이는 화면용 장식이라 저장돼서는 안 된다(aot-geo-stats.js
    "sprinkler_coverage is the canonical emitter; sprinkler dot markers are
    ephemeral", plot_journal._EMITTER_SUB_TYPE). 그런데 클라이언트의
    `_loadAllFeatures` 는 이 점을 애초에 다시 불러오지 않으므로, 한 번 저장된
    점은 다음 세션에서 클라이언트 자신도 보지 못해 지울 방법이 없었다 —
    재생성할 때마다 새 사본만 쌓였다(2026-09-03 실측: 나주 지도 이미터 274개에
    점 마커 2,466개, 한 지점에 최대 8겹, 274곳은 옛 유량(850)과 새 유량(70)이
    함께 남음). 저장 경로는 이제 이 마커를 아예 안 보내도록 고쳤지만
    (geo_overlays._is_ephemeral_sprinkler_marker), **이미 쌓인 데이터**는
    이 검사만이 본다 — DUP_EXEMPT_TYPES 가 번들 자체는 기하 비교 대상에서
    빼므로 위의 duplicate 검사는 번들 안쪽 JSON 을 못 본다.

    좌표는 tolerance 로 반올림해 비교한다(duplicate 검사와 동일한 이유 —
    완전 일치만 보면 편집 중 미세하게 움직인 중복을 놓친다).
    """
    ndigits = max(0, -int(round(math.log10(tolerance)))) if tolerance > 0 else 12

    for s in shapes:
        if s.type != 'equipment_collection':
            continue
        bundle = _feature(s)
        feats = bundle.get('features') if isinstance(bundle, dict) else None
        if not isinstance(feats, list):
            continue

        markers = [f for f in feats
                   if isinstance(f, dict)
                   and (f.get('properties') or {}).get('sub_type') == 'sprinkler']
        if not markers:
            continue

        by_coord = defaultdict(list)
        for f in markers:
            coords = (f.get('geometry') or {}).get('coordinates')
            if not (isinstance(coords, list) and len(coords) >= 2):
                continue
            key = (round(coords[0], ndigits), round(coords[1], ndigits))
            by_coord[key].append(f.get('properties', {}).get('node_id'))

        max_at_point = max((len(v) for v in by_coord.values()), default=0)
        findings['equipment-sprinkler-marker'].append({
            'map': map_names.get(s.geo_id, s.geo_id),
            'shape_id': s.id,
            'marker_count': len(markers),
            'distinct_locations': len(by_coord),
            'max_duplicate_at_one_point': max_at_point,
        })


def _check_containment_cache(findings, map_uuid, map_names):
    """포함 관계 캐시가 기하와 어긋나는가.

    **정본은 기하다.** 캐시(`geo_containment_cache`)는 파생값이고, 어긋나면
    캐시가 틀린 것이다 — 이 검사는 그 방향으로만 읽는다.

    드리프트가 보인다는 것은 기하를 바꾸면서 `containment_cache.invalidate()`
    를 부르지 않은 경로가 있다는 뜻이다. 캐시에 TTL(10분) 안전망이 있어 스스로
    낫지만, 그 사이에는 화면과 AI 가 낡은 소속을 본다. 그래서 **어느 경로가
    빠졌는지 알려주는 것**이 이 검사의 목적이다.

    읽기 전용이다 — 고치지 않는다. 캐시를 지우는 것은 언제든 안전하지만,
    검사기가 데이터를 건드리기 시작하면 운영 서버에 돌릴 수 없게 된다.
    """
    try:
        from aot.databases.models import GeoContainmentCache, GeoShape
        from aot.utils.geo_hierarchy import build_geo_parent_map
    except ImportError:
        return

    try:
        rows = GeoContainmentCache.query.filter_by(child_kind='shape').all()
    except Exception:
        return          # 테이블이 아직 없는 서버(p6_38 미적용)
    if not rows:
        return

    try:
        shapes = (GeoShape.query.filter_by(geo_id=map_uuid).all() if map_uuid
                  else GeoShape.query.all())
        truth_by_id = build_geo_parent_map(shapes, use_cache=False)
    except Exception:
        return

    uuid_by_id = {sh.id: sh.unique_id for sh in shapes}
    by_uuid = {sh.unique_id: sh for sh in shapes}
    cached = {r.child_uuid: r.parent_uuid for r in rows}

    for sh in shapes:
        if sh.unique_id not in cached:
            continue        # 미계산은 드리프트가 아니다
        want = uuid_by_id.get(truth_by_id.get(sh.id))
        got = cached[sh.unique_id]
        if want != got:
            findings['containment-cache-drift'].append({
                'shape_id': sh.id, 'unique_id': sh.unique_id,
                'type': sh.type,
                'map': map_names.get(sh.geo_id, sh.geo_id),
                'cached_parent': got, 'geometry_says': want,
            })
    del by_uuid


HEADINGS = {
    'type-mismatch':   'type 컬럼과 properties.aot_type 불일치',
    'duplicate':       '같은 지도 안 (종류, 기하) 중복',
    'dangling-link':   '끊어진 map_overlay_id',
    'orphan-facility': '고아 GeoFacility (도형 없음)',
    'unregistered-facility-shape': '시설로 등록되지 않은 facility 도형 (열리지 않는다)',
    'orphan-label':    '부모를 잃은 라벨',
    'phantom-map':     '유령 지도 (GeoMap 행 없는 geo_id) — 자동삭제 금지',
    'orphan-device-shape': '실존하지 않는 장치를 가리키는 도형 (고아 도형)',
    'dangling-fitting':    '실존하지 않는 장치를 가리키는 시설 참조',
    'duplicate-fitting-id': '같은 id 를 쓰는 설비 (identical=True 면 내용도 동일)',
    'stale-legacy-ref':    '원장이 끊은 연결이 시설 레거시 컬럼에 남음 (그 슬롯은 지금 빈 자리)',
    'binding-drift':       '레거시 저장처에는 있는데 geo_binding 에 없는 연결',
    'plot-bad-geometry': '식생 구획이 폴리곤이 아님 (VP-1)',
    'plot-bad-dates':    '식생 구획의 종료일이 파종일보다 빠름 (VP-2)',
    'plot-embedded-ref': '식생 구획 feature 에 장치/색 사본 각인 (VP-4)',
    'plot-phantom-map':  '유령 지도의 식생 구획 — 자동삭제 금지',
    'plot-no-location':  '기하도 시설도 없는 식생 구획 (VP-7)',
    'plot-dangling-facility': '실존하지 않는 시설을 가리키는 식생 구획',
    'plot-unknown-bay':  '없는 구역을 가리키는 식생 구획 (구역 구성 변경)',
    'plot-orphan-allocation': '몫(수량)은 있는데 구역 총량이 없는 구획',
    'plot-dangling-program': '실존하지 않는 프로그램을 가리키는 구획',
    'plot-program-kind-mismatch': '구획과 프로그램의 대상 종류가 다름',
    'containment-cache-drift': '포함 캐시가 기하와 불일치 (무효화 누락 경로)',
    'equipment-sprinkler-marker': 'equipment_collection 안에 남은 스프링클러 점 마커(비정본, 저장돼선 안 됨)',
    'device-location-drift': '장치 위치 L4 기준 위반(레거시 전용 마커·자리와 50m 초과·explicit tz 자리 없음·없는 map_config) — 보고만',
}

# 데이터가 실제로 안 보이거나 잘못 붙는 항목. 이게 있으면 화면이 이미 틀어져 있다.
# orphan-device-shape / dangling-fitting 을 넣는 이유: 고아 도형은 지도에
# 계속 그려지고(장치는 없는데 구역이 남는다), 죽은 fitting 참조는 시설
# 3D 의 창호·팬이 존재하지 않는 액추에이터를 가리킨 채 제어 UI 에 뜬다.
# binding-drift 는 전환기의 정합 경고라 severe 가 아니다.
# plot-bad-geometry 를 넣는 이유: 폴리곤이 아닌 구획은 지도에 아예 그려지지
# 않는다(면적 계산도 0). 목록에는 있는데 화면에 없는 상태다.
# plot-bad-dates / embedded-ref 는 정합 경고라 severe 가 아니다.
# plot-no-location / dangling-facility 를 넣는 이유는 같다 — 전자는 위치가
# 애초에 없고, 후자는 위치의 정본(부모)이 사라진 것이라 기하 없는 구획이면
# 지도에서 통째로 안 보인다. 둘 다 "목록에는 있는데 화면에 없는" 상태다.
# plot-program-kind-mismatch 를 넣는 이유: SEVERE 의 기준 중 "잘못 붙는" 쪽이다.
# 가축 프로그램이 붙은 식생 구획은 화면에 그럴듯한 단계와 목표 환경을 띄우고,
# 그 값이 제어로 흐른다 — 틀렸다는 표시가 어디에도 없다.
# plot-dangling-program 은 severe 가 아니다: 구획은 계속 보이고 파생 정보만
# 사라지므로 "화면에 없는" 것도 "잘못 붙은" 것도 아니다.
# stale-legacy-ref 를 넣는 이유: 업그레이드 전 서버(옛 리졸버)에서는 끊긴
# 장치를 **실제로 제어한다** — 남의 시설 장치를 움직이는 "잘못 붙는" 쪽이다.
# 새 리졸버에서도 그 시설 슬롯이 비어 있다는 사실은 사람이 봐야 한다.
SEVERE = ('type-mismatch', 'dangling-link', 'orphan-facility',
          'orphan-device-shape', 'dangling-fitting', 'stale-legacy-ref',
          'plot-bad-geometry', 'plot-no-location',
          'plot-dangling-facility', 'plot-program-kind-mismatch')


# 정보 항목: L4 전까지 드리프트가 있는 것이 정상이라 종료 코드에 영향을 주지
# 않는다(`--strict-location` 을 주면 다른 항목처럼 센다).
INFO_KEYS = ('device-location-drift',)


def _check_device_location_drift(findings):
    """check_device_location_drift 의 L4 기준 위반을 정보 항목으로 합류시킨다.

    sqlite 가 아닌 DB 에서는 건너뛴다(검사기가 sqlite 파일을 직접 연다).
    uuid 는 싣지 않는다 — 상세는 check_device_location_drift --verbose.
    이 항목의 실패가 전체 점검을 중단시키지 않도록 오류는 항목에 기록한다.
    """
    try:
        from aot.aot_flask.extensions import db  # noqa: PLC0415
        from aot.scripts import check_device_location_drift as dld
        path = db.engine.url.database
        if db.engine.url.get_backend_name() != 'sqlite' or not path:
            return
        con = dld.open_ro(path)
        try:
            res = dld.analyze(con)
        finally:
            con.close()
    except Exception as exc:                            # noqa: BLE001
        findings['device-location-drift'].append(
            {'criterion': 'check_failed', 'error': str(exc)})
        return
    for key, n in res['criteria'].items():
        if n:
            findings['device-location-drift'].append({'criterion': key, 'count': n})
    ro = res['report_only']
    if findings.get('device-location-drift'):
        for key in ('default_coords_rows', 'markers_bound_elsewhere'):
            if ro.get(key):
                findings['device-location-drift'].append(
                    {'criterion': key + '(보고만)', 'count': ro[key]})


def _blocking(findings, strict_location=False):
    return sum(len(v) for k, v in findings.items()
               if strict_location or k not in INFO_KEYS)


def report(findings, shape_count, quiet=False, strict_location=False):
    total = sum(len(v) for v in findings.values())
    if not total:
        print(f'OK: 도형 {shape_count}개, 문제 없음.')
        return 0

    # 출력 순서는 HEADINGS 의 선언 순서를 그대로 따른다. 예전에는 여기에
    # 별도의 키 목록이 하드코딩돼 있어서, HEADINGS 에만 검사를 추가하면
    # 집계에는 잡히는데 화면에는 안 나왔다 — 같은 사실을 두 곳에 두면
    # 반드시 갈린다는 이 도메인의 교훈이 검사기 자신에게도 적용된다.
    for key in HEADINGS:
        items = findings.get(key)
        if not items:
            continue
        print(f'\n[{key}] {HEADINGS[key]} — {len(items)}건')
        if quiet:
            continue
        for item in items[:40]:
            print('   ', json.dumps(item, ensure_ascii=False))
        if len(items) > 40:
            print(f'    ... 외 {len(items) - 40}건 (--json 으로 전체 확인)')

    severe = sum(len(findings.get(k, ())) for k in SEVERE)
    blocking = _blocking(findings, strict_location)
    if not blocking:
        print(f'\nOK: 도형 {shape_count}개, 정보 항목만 {total}건'
              ' (종료 코드 0 — --strict-location 으로 포함).')
        return 0
    print(f'\nFAIL: 도형 {shape_count}개 중 문제 {blocking}건'
          f' (표시/연결에 직접 영향 {severe}건).')
    if findings.get('type-mismatch'):
        print('  type-mismatch 는 aot_type 을 정본으로 삼아 type 을 맞추면 해소된다.')
    if findings.get('duplicate'):
        print('  duplicate 는 삭제 전에 반드시 참조를 먼저 확인할 것 —'
              ' GeoFacility.shape_uuid, GeoShape.parent_id, 그리고'
              ' 7개 모델의 map_overlay_id 전부.')
    return 1


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--map', dest='map_uuid', metavar='UUID',
                    help='지도 하나만 검사 (기본: 전체)')
    ap.add_argument('--tolerance', type=float, default=1e-6, metavar='DEG',
                    help='중복 판정 좌표 허용오차, 도 단위 (기본 1e-6 ≈ 0.1m)')
    ap.add_argument('--json', action='store_true', help='JSON 으로 출력')
    ap.add_argument('--quiet', action='store_true', help='건수 요약만')
    ap.add_argument('--strict-location', action='store_true',
                    help='장치 위치 드리프트(정보 항목)도 종료 코드에 포함')
    args = ap.parse_args()

    with app.app_context():
        try:
            findings, shape_count = collect(args.map_uuid, args.tolerance)
        except Exception as exc:                        # noqa: BLE001
            print(f'ERROR: 검사 실패 — {exc}', file=sys.stderr)
            return 2

    if args.json:
        print(json.dumps({'shape_count': shape_count, 'findings': findings},
                         ensure_ascii=False, indent=2))
        return 1 if _blocking(findings, args.strict_location) else 0

    return report(findings, shape_count, quiet=args.quiet,
                  strict_location=args.strict_location)


if __name__ == '__main__':
    sys.exit(main())
