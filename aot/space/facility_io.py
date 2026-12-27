# coding=utf-8
"""
Facility I/O Manager.
CRUD for GeoFacility records and their linked GeoShape outer/bay polygons.
"""
import json
from copy import deepcopy
from datetime import datetime
from uuid import uuid4
from flask import current_app

from sqlalchemy.orm.attributes import flag_modified

from aot.databases.models import GeoShape, GeoFacility
from aot.databases.models.geo import _flatten_coords
from aot.databases.sqla import db
from aot.utils.timekit import naive_utc, utc_now, iso_utc


def _shift_coords(coords, dlng, dlat):
    """Recursively translate a GeoJSON coordinates array by (dlng, dlat)."""
    if not coords:
        return coords
    if isinstance(coords[0], (int, float)):
        return [coords[0] + dlng, coords[1] + dlat] + list(coords[2:])
    return [_shift_coords(c, dlng, dlat) for c in coords]


def _shift_geometry(geometry, dlng, dlat):
    """Translate a GeoJSON geometry dict by (dlng, dlat) degrees. Non-destructive."""
    if not geometry or not geometry.get('coordinates'):
        return geometry
    shifted = deepcopy(geometry)
    shifted['coordinates'] = _shift_coords(shifted['coordinates'], dlng, dlat)
    return shifted


def _dedupe_fittings(fittings):
    """설비 목록에서 id 중복을 걸러 (정리된 목록, 오류) 를 돌려준다.

    id 는 설비의 신원이고, 읽는 쪽은 전부 그렇게 믿는다 — 면적·유량 합산은
    행마다 한 번씩 더하고(facility_calc, irrigation_nozzles), 장치 배선은 첫
    행이 이기고(device_binding), 베이 귀속은 마지막 행이 이기고
    (facility_bays), 편집기의 삭제는 id 로 지운다(removeMany). 즉 겹친 id
    하나가 세 소비자에게 서로 다른 답을 주고, 하나를 지우면 쌍둥이까지
    사라진다. 여기서 걸러내지 않으면 그 어긋남이 조용히 저장된다.

    내용까지 같은 행은 정보 손실 없이 하나로 합친다. 내용이 다르면 합칠 수
    없다 — 어느 쪽이 진짜인지는 데이터가 말해주지 않는다(실측된 두 사례가
    정확히 반대였다: 낡은 치수 대 현재 치수인 외피 창은 낡은 쪽을 버려야
    했고, 같은 id 를 받은 스프링클러 둘은 **양쪽 다 실재**해서 하나에 새 id
    를 줘야 했다). 그래서 조용히 고르지 않고 거절한다.
    """
    if not isinstance(fittings, list):
        return fittings, None

    seen = {}
    cleaned = []
    collapsed = []
    conflicts = []
    for item in fittings:
        if not isinstance(item, dict) or not item.get('id'):
            cleaned.append(item)
            continue
        fid = item['id']
        if fid not in seen:
            seen[fid] = item
            cleaned.append(item)
            continue
        try:
            same = json.dumps(seen[fid], sort_keys=True, default=str) == \
                   json.dumps(item, sort_keys=True, default=str)
        except (TypeError, ValueError):
            same = False
        if same:
            collapsed.append(fid)          # 완전히 같은 행 — 하나만 남긴다
        else:
            conflicts.append(fid)

    if conflicts:
        names = ', '.join(sorted(set(conflicts))[:5])
        more = '' if len(set(conflicts)) <= 5 else (
            ' 외 %d건' % (len(set(conflicts)) - 5))
        return None, (
            '설비 id 가 겹칩니다: %s%s. 같은 id 를 가진 항목의 내용이 서로 달라 '
            '자동으로 합칠 수 없습니다 — 하나를 지우면 나머지도 함께 사라지므로 '
            '저장하지 않았습니다. `python -m aot.scripts.check_geo_integrity` 로 '
            '어느 항목인지 확인하세요.' % (names, more)
        )

    if collapsed:
        current_app.logger.warning(
            '[FacilityManager] 내용이 같은 중복 설비 %d건을 하나로 합쳤습니다: %s',
            len(collapsed), ', '.join(sorted(set(collapsed))[:10]))
    return cleaned, None


def _forecast_inputs_in_sensor_fittings(fittings):
    """실내·실외 센서 설비에 **예보 입력**이 묶였으면 거부 문구, 아니면 None.

    센서 설비(kind='sensor', sensor_role indoor/outdoor)는 "지금 값" 자리다.
    드라이버가 `data_time='forecast'`(몇 시간 뒤 예보 — OPEN_METEO_HOURLY_FORECAST)인
    입력을 여기 두면 "+6h 강수" 가 실외 강우로 읽혀 지금 오지 않는 비로 창이
    닫힌다. 환경제어 결정(2026-10-13, E4)은 경고가 아니라 **저장 거부**다.
    예보는 기상 탭의 예보 바인딩(weather_bindings)으로 연결한다 — 그쪽은 막지 않는다.

    표식이 없는 드라이버는 '현재' 다 — `OPEN_METEO_FORECAST`(지금 칸 모델값)를
    일사 센서로 쓰는 기존 설치(구마모토)는 그대로 저장된다. 판정을 못 하면
    막지 않는다.
    """
    if not isinstance(fittings, list):
        return None
    by_input = {}
    for f in fittings:
        if not isinstance(f, dict) or f.get('kind') != 'sensor':
            continue
        iid = f.get('input_id')
        if isinstance(iid, str) and iid.strip():
            by_input.setdefault(iid.strip(), []).append(f)
    if not by_input:
        return None
    try:
        from aot.utils.inputs import (FORECAST_TIME_MISUSE_MESSAGE,
                                      forecast_time_device_ids)
        hits = forecast_time_device_ids(list(by_input))
    except Exception:                                       # noqa: BLE001
        current_app.logger.debug('[FacilityManager] 예보 입력 판정 실패',
                                 exc_info=True)
        return None
    if not hits:
        return None
    names = {}
    try:
        from aot.databases.models import Input
        names = dict(Input.query.with_entities(Input.unique_id, Input.name)
                     .filter(Input.unique_id.in_(sorted(hits))).all())
    except Exception:                                       # noqa: BLE001
        names = {}
    items = []
    for iid in sorted(hits):
        for f in by_input[iid]:
            role = '실외' if (f.get('sensor_role') or 'indoor') == 'outdoor' else '실내'
            items.append("%s 센서 '%s' ← 입력 '%s'" % (
                role, f.get('name') or f.get('id') or '?', names.get(iid) or iid))
    more = '' if len(items) <= 5 else ' 외 %d건' % (len(items) - 5)
    return ('%s. 저장하지 않았습니다: %s%s.'
            % (FORECAST_TIME_MISUSE_MESSAGE, ', '.join(items[:5]), more))


# 설비끼리 서로를 가리키는 자리. 관수 노즐은 배관을, 배관·노즐·밸브는 레이어를
# 가리킨다 — id 를 새로 발급하면 이 참조도 같이 옮겨야 한다.
# 지형 표본 간격. 한국 DEM 타일(z12)의 화소 간격이 약 15 m 라 더 촘촘해도 얻는 것이 없다.
TERRAIN_SAMPLE_STEP_M = 15

_FITTING_REF_KEYS = ('layer_id', 'pipe_id', 'connected_main_id', 'draw_id')


def _remint_cloned_fitting_ids(fittings):
    """복제본의 설비 id 를 새로 발급한다(외피 파생 id 는 그대로 둔다).

    복제는 원본의 id 를 그대로 물려받았다. 원본에 겹친 id 가 있으면 복제본도
    같이 물려받고(실측: 육묘장과 그 복제본이 같은 잔재를 함께 갖고 있었다),
    나중에 한쪽을 고쳐도 다른 쪽은 조용히 옛 값을 유지한다.

    외피 파생 id(`env_...`)는 건드리지 않는다 — 구조에서 유도되는 이름이라
    다시 그려질 때 같은 이름으로 만들어지고, 저장본과 짝지어지는 근거가 바로
    그 이름이다. 여기서 새 이름을 주면 짝을 잃는다.
    """
    if not isinstance(fittings, list):
        return fittings

    remap = {}
    for fit in fittings:
        if not isinstance(fit, dict):
            continue
        old = fit.get('id')
        if not old or str(old).startswith('env_'):
            continue
        prefix = str(old)[0] if str(old)[:1].isalpha() else 'F'
        remap[old] = '%s%s%04x%s' % (
            prefix, format(int(naive_utc(utc_now()).timestamp() * 1000), 'x'),
            len(remap) % 0x10000, uuid4().hex[:6])

    if not remap:
        return fittings

    for fit in fittings:
        if not isinstance(fit, dict):
            continue
        if fit.get('id') in remap:
            fit['id'] = remap[fit['id']]
        for key in _FITTING_REF_KEYS:
            if fit.get(key) in remap:
                fit[key] = remap[fit[key]]
    return fittings


def _geometry_centroid(geometry):
    """GeoJSON geometry dict → (lat, lng) centroid tuple, or None if no coordinates."""
    if not geometry:
        return None
    coords_raw = geometry.get('coordinates')
    if not coords_raw:
        return None
    pts = _flatten_coords(coords_raw)
    if not pts:
        return None
    avg_lng = sum(p[0] for p in pts) / len(pts)
    avg_lat = sum(p[1] for p in pts) / len(pts)
    return (avg_lat, avg_lng)


def _layout_error(data):
    """페이로드의 `layout` 검사. 통과하면(또는 null 이면) None, 아니면 거절 문구.

    구조 오류만 막는다(`facility_layout.validate_layout`). 기존 오류 방식대로 저장 전체를 거절한다.
    """
    layout = data.get('layout')
    if layout is None:
        return None
    from .facility_layout import validate_layout
    errs = validate_layout(layout)
    if not errs:
        return None
    return 'Invalid layout: ' + '; '.join(
        '%s(%s)' % (e.get('code'), e.get('path')) for e in errs[:5])


def _center_of(g3d):
    """`geometry_3d` 의 지도 중심 `(lng, lat)`, 없으면 None."""
    try:
        return float(g3d['center_lng']), float(g3d['center_lat'])
    except (KeyError, TypeError, ValueError):
        return None


def legacy_layout_input(data, stored_bays=None):
    """폼 값(`/compute` 페이로드) → 저장했을 때의 구역이 나오는 `layout_from_legacy` 입력.

    폼의 `bays` 는 구역 편집기 값이라 단동이면 비어 있다. 저장 경로는 이때 `main` 구역을 만들고
    (`save_facility`), 구획 `bay_id` 도 그 id 를 쓴다. 같은 id 가 나와야 그려도 구획이 끊기지 않는다.
    """
    spec = dict(data)
    zones = [b for b in (data.get('bays') or [])
             if isinstance(b, dict) and b.get('bay_start') and b.get('bay_end')]
    if not zones:
        if stored_bays:
            spec['bays'] = stored_bays
        elif (data.get('structure') or 'single') == 'single':
            spec['bays'] = [{'id': 'main', 'name': data.get('name')}]
    return spec


def _base_layout(data, stored_layout, stored_bays=None, base_layout=None):
    """새 모형과 견줄 옛 모형 — 저장된 모형, 없으면 지금 폼 값을 읽어 변환한 모형.

    `base_layout` 은 서버 안에서만 준다(복제). 요청 본문의 값을 받으면 그 값이 시설 중심을 옮긴다.
    """
    from .facility_layout import layout_from_legacy
    return stored_layout or base_layout or layout_from_legacy(
        legacy_layout_input(data, stored_bays))


def _derive_layout_shape(layout, data, stored_layout, stored_bays=None, base_layout=None):
    """모형 → `(새 중심, 시설 도형)`. 만들 수 없으면 `(None, None)`.

    도형은 사람이 정하지 않고 전 층 외형의 합집합에서 유도한다. 화면이 보낸 도형은 쓰지 않는다
    — 화면 값과 서버 값이 갈릴 틈을 없앤다. 박스가 바뀌면 로컬 `(0, 0)` 이 지도에서 그대로
    있도록 중심을 옮긴다(`facility_layout.recenter`).
    """
    from .facility_layout import footprint_geometry, layout_bounds, recenter

    g3d = data.get('geometry_3d') or {}
    center = _center_of(g3d)
    if center is None:
        return None, None
    deg = g3d.get('orientation_deg') or 0
    new_b = layout_bounds(layout)
    old_b = layout_bounds(_base_layout(data, stored_layout, stored_bays, base_layout))
    if new_b is None:
        return None, None
    if old_b is not None:
        center = recenter(center[0], center[1], deg, old_b, new_b)
    return center, footprint_geometry(layout, center[0], center[1], deg)


def _keep_capacity(layout, data, stored_layout, stored_bays=None, base_layout=None):
    """저장될 모형에 저장된 구역 총량을 얹는다 — 낡은 편집본이 총량을 지우거나 되살리지 못하게.

    `capacity` 는 `/bay_capacity` 만 쓴다(`facility_layout.merged_capacity`). 편집본에는 옛 값이
    복사되어 있거나 항목 자체가 없을 수 있다. 옛 구역의 총량은 `bays` 에 있으므로 함께 본다.
    암묵 공간에 적힌 총량이면 항목을 다시 만든다.
    """
    from .facility_layout import merged_capacity, validate_layout
    base = deepcopy(_base_layout(data, stored_layout, stored_bays, base_layout))
    if validate_layout(base) or validate_layout(layout):
        return layout
    metas = {b['id']: b['capacity'] for b in stored_bays or []
             if isinstance(b, dict) and b.get('id') and b.get('capacity')}
    for s in base.get('spaces') or []:
        if s.get('id') in metas and 'capacity' not in s:
            s['capacity'] = metas[s['id']]
    caps = merged_capacity(base, layout)
    out = deepcopy(layout)
    spaces = out.get('spaces') or []
    for s in spaces:
        if stored_layout:            # 처음 만드는 모형에는 낡을 값이 없다. 들어온 값을 그대로 둔다
            s.pop('capacity', None)
        if s.get('id') in caps:
            s['capacity'] = caps[s['id']]
    have = {s.get('id') for s in spaces}
    for sid, cap in caps.items():
        if sid not in have:          # 항목이 없는 암묵 공간 `space_<block>`
            spaces.append({'id': sid, 'block_id': sid[len('space_'):], 'capacity': cap})
    out['spaces'] = spaces
    return out


def layout_totals(layout, envelope=None):
    """모형의 시설 합계(`compile_layout` 의 `totals`). 모형이 없거나 올바르지 않으면 None.

    표시 전용 — `computed` 를 대신하지 않는다(제어·코디네이터·트윈·난방부하가 `computed` 를 읽는다).
    """
    from . import facility_layout as fl
    if not isinstance(layout, dict) or fl.validate_layout(layout):
        return None
    return fl.compile_layout(layout, envelope)['totals']


def _preview_notes(layout, data, stored_bays):
    """편집 중인 모형으로 본 `control_notes` — 저장했을 때의 구역으로 판정한다."""
    from .facility_bays import control_notes
    return control_notes(dict(legacy_layout_input(data, stored_bays), layout=layout))


def layout_preview(data, stored_layout=None, stored_bays=None):
    """`/api/geo/facility/compute` 응답에 더할 모형 값. DB 를 쓰지 않는다.

    · `layout` 이 없는 페이로드 → `layout_draft`: 지금 폼 값을 읽어 변환한 모형.
    · 있으면 → `layout_errors`(`validate_layout` 의 `{code, path, message}`, 화면이 문구로 바꾼다),
      오류가 없을 때 `layout_compiled`, `layout_totals`, `outer_geometry`, `center`, `location_changes`.

    `layout_totals` 는 검토 단계의 바닥·체적·외피 표시 전용이다(`compile_layout` 의 `totals`).
    저장·제어가 읽는 `computed`(`facility_calc`)는 건드리지 않는다.
    """
    from . import facility_layout as fl

    layout = data.get('layout')
    if not layout:
        if stored_layout:
            out = {'layout_draft': stored_layout}
            totals = layout_totals(stored_layout, data.get('envelope'))
            if totals:
                out['layout_totals'] = totals
            out['control_notes'] = _preview_notes(stored_layout, data, stored_bays)
            return out
        return {'layout_draft': fl.layout_from_legacy(legacy_layout_input(data, stored_bays))}
    errors = fl.validate_layout(layout)
    out = {'layout_errors': errors}
    if errors:
        return out
    out['layout_compiled'] = fl.compile_layout(layout, data.get('envelope'))
    out['layout_totals'] = out['layout_compiled']['totals']
    out['layout_zones'] = fl.layout_zones(layout, data.get('envelope'))
    out['control_notes'] = _preview_notes(layout, data, stored_bays)
    center, geom = _derive_layout_shape(layout, data, stored_layout, stored_bays)
    if geom:
        out['outer_geometry'] = geom
        out['center'] = list(center)
    base = _base_layout(data, stored_layout, stored_bays)
    if not fl.validate_layout(base):
        out['location_changes'] = fl.location_changes(base, layout, data.get('fittings'))
    return out


# ── 부분 저장(PATCH) ─────────────────────────────────────────────────────────
# 저장된 시설에서 한 묶음만 고쳐 보낼 때 쓴다. 저장 경로는 `save_facility` 하나로 둔다 —
# 부분 저장이 따로 쓰면 도형 유도·구역 재생성·바인딩 동기화 규칙이 두 벌이 된다. 그래서
# **저장된 시설을 전체 저장 페이로드 꼴로 되돌린 뒤** 고친 묶음만 덮어 `save_facility` 에 넘긴다.
#
# 묶음 → 그 묶음이 고칠 수 있는 키. 목록에 없는 키는 거절한다(조용히 버리면 클라이언트는
# 저장됐다고 믿는다).
SECTION_KEYS = {
    'fittings': ('fittings', 'actuators', 'view_options'),
    'envelope': ('envelope',),
    'spec': ('name', 'preset', 'structure', 'bay_count', 'geometry_3d', 'notes', 'layout', 'bays'),
    'position': ('geo_id', 'outer_geometry', 'site_shape_uuid', 'geometry_3d'),
    'connections': ('weather_bindings', 'groups', 'view_options'),
}
# 통째로 바꾸지 않고 저장된 값 위에 얹는 키. `geometry_3d` 는 치수(spec)와 중심·회전(position)이
# 한 dict 에 섞여 있어 한쪽 묶음이 다른 쪽 값을 지우면 안 되고, `view_options` 도 표시 필터
# (fittings)와 라벨 색 구간(connections)이 한 dict 에 있다.
_SHALLOW_MERGE_KEYS = ('geometry_3d', 'view_options')


def _bays_input_from_stored(bays):
    """저장된 `bays`(save_facility 가 만든 메타) → 다시 저장할 때의 `bays` 입력.

    구역 범위(bay_start/bay_end)는 그대로, 다경간 구역 도형은 `polygon_shape_uuid` 의 도형을
    읽어 `geometry` 로 되돌린다 — save_facility 는 구역 도형을 지우고 입력으로 다시 만든다.
    작물·센서 구역·총량은 그대로 싣는다(복제와 달리 같은 시설이다).
    """
    out = []
    for b in (bays if isinstance(bays, list) else []):
        if not isinstance(b, dict):
            continue
        entry = {k: deepcopy(b.get(k)) for k in ('id', 'name', 'crop', 'sensor_zone', 'capacity')
                 if b.get(k) is not None}
        if b.get('bay_start') and b.get('bay_end'):
            entry['bay_start'] = b['bay_start']
            entry['bay_end'] = b['bay_end']
        poly_uuid = b.get('polygon_shape_uuid')
        if poly_uuid:
            bay_shape = GeoShape.query.filter_by(unique_id=poly_uuid).first()
            if bay_shape and isinstance(bay_shape.feature, dict):
                entry['geometry'] = deepcopy(bay_shape.feature.get('geometry'))
        out.append(entry)
    return out


def stored_payload(stored):
    """`FacilityManager._to_dict(row, include_shape=True)` → 전체 저장 페이로드.

    편집 화면의 `readForm()` 이 보내는 것과 같은 꼴이다. 장치 참조는 `_to_dict` 가 바인딩으로
    맞춘 값을 쓴다 — 편집 화면도 GET 으로 받은 그 값을 저장하므로, 여기서 DB 의 JSON 원문을
    쓰면 다른 화면에서 바꾼 바인딩을 부분 저장이 되돌린다.

    `layout`·`site_shape_uuid` 는 싣지 않는다: 키가 없으면 save_facility 가 저장된 모형과
    대지를 그대로 둔다(그 묶음을 고칠 때만 키가 생긴다).
    """
    s = stored or {}
    g3d = deepcopy(s.get('geometry_3d') or {})
    outer = (s.get('outer_feature') or {}).get('geometry') if isinstance(s.get('outer_feature'), dict) else None
    single = s.get('structure') == 'single'
    first_bay = (s.get('bays') or [{}])[0] if isinstance(s.get('bays'), list) and s.get('bays') else {}
    payload = {
        'facility_uuid': s.get('unique_id'),
        'geo_id': s.get('geo_id'),
        'name': s.get('name'),
        'preset': s.get('preset'),
        'structure': s.get('structure'),
        'bay_count': s.get('bay_count'),
        'outer_geometry': deepcopy(outer),
        'geometry_3d': g3d,
        'envelope': deepcopy(s.get('envelope')),
        'actuators': deepcopy(s.get('actuators')),
        'fittings': deepcopy(s.get('fittings') or []),
        'view_options': deepcopy(s.get('view_options')),
        'computed': deepcopy(s.get('computed')),
        'notes': s.get('notes') or '',
        'weather_bindings': deepcopy(s.get('weather_bindings') or []),
        'groups': deepcopy(s.get('groups') or {}),
        'bays': _bays_input_from_stored(s.get('bays')),
    }
    # 단동은 구역 메타를 페이로드 최상위에서 다시 만든다(save_facility 'single' 분기).
    if single and isinstance(first_bay, dict):
        payload['crop'] = first_bay.get('crop')
        payload['sensor_zone'] = deepcopy(first_bay.get('sensor_zone') or [])
    return payload


def merge_section(base, section, data):
    """전체 저장 페이로드 `base` 에 묶음 `section` 의 `data` 만 덮는다 → (payload, error).

    - `fittings`: 목록이면 구성요소 목록 자체, dict 면 SECTION_KEYS 의 키.
    - `envelope`: dict. `{'envelope': {...}}` 꼴이면 그 안을, 아니면 dict 전체를 외피로 본다.
    - 그 밖: SECTION_KEYS 의 키만 담은 dict.
    `geometry_3d`·`view_options` 는 저장된 값 위에 얹고(_SHALLOW_MERGE_KEYS), 나머지는 바꾼다.
    """
    if section not in SECTION_KEYS:
        return None, "Unknown section: %s" % (section,)
    if section == 'fittings' and isinstance(data, list):
        data = {'fittings': data}
    elif section == 'envelope' and isinstance(data, dict) and set(data) != {'envelope'}:
        data = {'envelope': data}
    if not isinstance(data, dict):
        return None, "Section data must be an object"
    allowed = SECTION_KEYS[section]
    unknown = sorted(k for k in data if k not in allowed)
    if unknown:
        return None, "Fields not in section %s: %s" % (section, ', '.join(unknown))
    payload = deepcopy(base or {})
    for key, value in data.items():
        if key in _SHALLOW_MERGE_KEYS and isinstance(value, dict):
            merged = dict(payload.get(key) or {})
            merged.update(deepcopy(value))
            payload[key] = merged
        else:
            payload[key] = deepcopy(value)
    return payload, None


class FacilityManager:
    """Manages GeoFacility records and their linked GeoShape polygons.

    Atomically synchronizes:
      - Outer polygon  → GeoShape (type='facility')
      - Facility specs → GeoFacility
      - Bay polygons   → GeoShape (type='facility_bay', parent_id=outer.id)

    @phase active
    """

    @staticmethod
    def list_facilities(geo_id=None, include_shape=True):
        """List facilities, optionally filtered by GeoMap unique_id.

        include_shape=True (default): outer_feature is attached so the map
        can render facility footprints + 3D extrusion without a second roundtrip.
        """
        try:
            query = GeoFacility.query
            if geo_id:
                query = query.filter_by(geo_id=geo_id)
            rows = query.order_by(GeoFacility.updated_at.desc()).all()
            # [Phase B] 바인딩 색인을 한 번만 만든다 — 시설마다 조회하면
            # 목록 길이만큼 쿼리가 나간다(실측: 시설 11개 → 11회).
            try:
                from .device_binding import build_facility_index
                bindex = build_facility_index([r.unique_id for r in rows])
            except Exception:
                bindex = None
            return [FacilityManager._to_dict(r, include_shape=include_shape,
                                             binding_index=bindex)
                    for r in rows], None
        except Exception as e:
            current_app.logger.error(f"FacilityManager.list error: {e}")
            return None, str(e)

    @staticmethod
    def get_facility(facility_uuid):
        """Get one facility by unique_id with its outer polygon feature."""
        try:
            row = GeoFacility.query.filter_by(unique_id=facility_uuid).first()
            if not row:
                return None, "Facility not found"
            return FacilityManager._to_dict(row, include_shape=True), None
        except Exception as e:
            current_app.logger.error(f"FacilityManager.get error: {e}")
            return None, str(e)

    @staticmethod
    def save_facility(data, user_id=None, base_layout=None):
        """Upsert facility (outer shape + spec + bay shapes) in one transaction.

        Payload keys:
          facility_uuid (optional) — present for update, absent for create
          geo_id (required)        — GeoMap.unique_id
          name, preset, structure, bay_count
          outer_geometry           — GeoJSON geometry of the outer polygon
          geometry_3d, envelope, actuators, fittings, computed, notes
          bays                     — list of {id, geometry, crop, sensor_zone, name}

        Fittings (G1 policy): list of placed 3D elements; authoritative for
        vent area and airflow when present.
        """
        facility_uuid = data.get('facility_uuid')
        geo_id = data.get('geo_id')
        outer_geometry = data.get('outer_geometry')
        bays_input = data.get('bays', []) or []
        site_shape_uuid = data.get('site_shape_uuid')

        if not geo_id:
            return None, "Missing geo_id"
        if not facility_uuid and not outer_geometry:
            return None, "Missing outer_geometry for new facility"

        # 트랜잭션을 열기 전에 본다 — 거절할 페이로드라면 도형·베이를 손대기
        # 전에 돌아서야 한다.
        fittings_clean, fittings_error = _dedupe_fittings(data.get('fittings') or [])
        if fittings_error:
            return None, fittings_error
        forecast_error = _forecast_inputs_in_sensor_fittings(fittings_clean)
        if forecast_error:
            return None, forecast_error
        from aot.space.camera_aim import validate_fittings_aim
        aim_error = validate_fittings_aim(fittings_clean)
        if aim_error:
            return None, aim_error
        layout_error = _layout_error(data) if 'layout' in data else None
        if layout_error:
            return None, layout_error

        # Resolve site → parent_id mapping (option Y: hierarchy via GeoShape.parent_id)
        parent_site_id = None
        if site_shape_uuid:
            site_shape = GeoShape.query.filter_by(
                unique_id=site_shape_uuid, type='site'
            ).first()
            if site_shape:
                parent_site_id = site_shape.id

        # Outer polygon feature builder (geo_shape.feature is NOT NULL)
        # [I6] aot_type 은 저장하지 않는다 — type 컬럼이 정본, 읽기 시 주입.
        def _build_feature(geometry, name):
            return {
                'type': 'Feature',
                'geometry': geometry,
                'properties': {
                    'name': name or 'New Facility',
                }
            }

        try:
            # 1. Resolve or create facility + outer shape
            # Pattern: instantiate empty, set attrs, then add — matches geo_overlays.py
            # so SQLAlchemy reliably tracks JSON column writes before flush.
            if facility_uuid:
                facility = GeoFacility.query.filter_by(unique_id=facility_uuid).first()
                if not facility:
                    return None, "Facility not found"
                shape = GeoShape.query.filter_by(unique_id=facility.shape_uuid).first()
                if not shape:
                    if not outer_geometry:
                        return None, "Missing outer_geometry to recover deleted shape"
                    shape = GeoShape()
                    shape.type = 'facility'
                    shape.geo_id = geo_id
                    shape.feature = _build_feature(outer_geometry, data.get('name'))
                    db.session.add(shape)
                    db.session.flush()
                    current_app.logger.info(
                        f"[FacilityManager] auto-recovered shape {shape.unique_id} "
                        f"for facility {facility_uuid}"
                    )
            else:
                facility = GeoFacility()
                shape = GeoShape()
                shape.type = 'facility'
                shape.geo_id = geo_id
                shape.feature = _build_feature(outer_geometry, data.get('name'))
                db.session.add(shape)
                db.session.flush()
                current_app.logger.info(
                    f"[FacilityManager] created new shape {shape.unique_id} "
                    f"(geo_id={geo_id}, has_geometry={outer_geometry is not None})"
                )

            # 시설 모형(F3)이 있으면 도형은 모형에서 유도한다. 페이로드의 도형은 치수로 만든
            # 직사각형이거나 편집 중 미리보기라 정본이 아니다. 키가 없는 저장은 저장된 모형을 본다.
            eff_layout = data['layout'] if 'layout' in data else facility.layout
            derived_center = None
            if eff_layout:
                derived_center, derived_geom = _derive_layout_shape(
                    eff_layout, data, facility.layout,
                    facility.bays if isinstance(facility.bays, list) else None, base_layout)
                if derived_geom:
                    outer_geometry = derived_geom
                    data['geometry_3d'] = dict(data.get('geometry_3d') or {},
                                               center_lng=derived_center[0],
                                               center_lat=derived_center[1])
                else:
                    derived_center = None

            # Defensive: feature must never be None at this point
            if shape.feature is None:
                shape.feature = _build_feature(outer_geometry or {}, data.get('name'))

            # 2. Update outer polygon feature on existing shape (if geometry provided)
            if outer_geometry:
                shape.feature = _build_feature(outer_geometry, data.get('name'))
            shape.geo_id = geo_id
            shape.updated_at = naive_utc(utc_now())

            # Apply site hierarchy: only overwrite parent_id when explicitly sent.
            # `site_shape_uuid` absent in payload → keep existing parent_id (do nothing).
            # `site_shape_uuid` empty string → clear parent_id (user de-selected site).
            if 'site_shape_uuid' in data:
                shape.parent_id = parent_site_id  # None when uuid is empty/invalid

            # 3. Facility spec
            facility.shape_uuid = shape.unique_id
            facility.geo_id = geo_id
            facility.name = data.get('name', facility.name or 'New Facility')
            facility.preset = data.get('preset', 'standard_arch')
            facility.structure = data.get('structure', 'single')
            facility.bay_count = data.get('bay_count', 1)
            facility.geometry_3d = data.get('geometry_3d')
            facility.envelope = data.get('envelope')
            facility.actuators = data.get('actuators')
            # Fittings: list of placed elements from the 3D editor (FittingsUI).
            # Authoritative source for vent area & airflow simulation (G1 policy).
            facility.fittings = fittings_clean
            flag_modified(facility, 'fittings')  # SQLAlchemy JSON 컬럼 변경 강제 감지
            # layout(시설 모형, F2): 페이로드에 키가 있을 때만 쓴다. 편집 화면이 아직 layout 을 편집하지
            # 않으므로(F3) 키 없는 저장이 모형을 지우면 안 된다. null 은 '모형을 없애고 옛 경로로'.
            if 'layout' in data:
                facility.layout = data.get('layout') and _keep_capacity(
                    data['layout'], data, facility.layout,
                    facility.bays if isinstance(facility.bays, list) else None, base_layout)
                flag_modified(facility, 'layout')
            # view_options: UI 표시 옵션 (카테고리 가시성 + 액추에이터 표시 순서).
            # AoT_map 위젯도 동일 값 읽음. actuator_order 는 위젯의 드래그 정렬에서
            # 별도 엔드포인트로 저장되므로, 디자인 에디터 저장 페이로드에 없을 때
            # 기존 값을 보존해 순서 유실을 막는다.
            new_view_options = data.get('view_options') or None
            try:
                prev_order = (facility.view_options or {}).get('actuator_order')
                if prev_order:
                    if isinstance(new_view_options, dict):
                        if 'actuator_order' not in new_view_options:
                            new_view_options['actuator_order'] = prev_order
                    elif new_view_options is None:
                        new_view_options = {'actuator_order': prev_order}
            except Exception:
                pass
            facility.view_options = new_view_options
            flag_modified(facility, 'view_options')  # JSON 컬럼 변경 강제 감지
            facility.computed = data.get('computed')
            # weather_bindings: 기상/예보 Input 장치 연결 목록.
            # 사용자가 어떤 예보 서비스(OpenMeteo, OWM, KMA, ...)를 연결하든
            # measurement_type 으로 식별하고 facility_sensors.read_forecast_sensors() 가 읽는다.
            if 'weather_bindings' in data:
                facility.weather_bindings = data.get('weather_bindings') or []
                flag_modified(facility, 'weather_bindings')
            # groups: 복합 액추에이터 그룹 정의 (multi_stage, stacked, windward_diff 등).
            # env_coordinator 의 group_expander 가 이 설정으로 팔로워 명령을 확장한다.
            if 'groups' in data:
                facility.groups = data.get('groups') or {}
                flag_modified(facility, 'groups')
            facility.notes = data.get('notes', '')
            facility.updated_at = naive_utc(utc_now())
            if user_id and not facility.created_by:
                facility.created_by = str(user_id)

            if facility.id is None:
                db.session.add(facility)
            db.session.flush()

            # 4. Rebuild bay shapes (connected only)
            outer_shape_id = shape.id
            old_bays = GeoShape.query.filter_by(
                geo_id=geo_id, type='facility_bay', parent_id=outer_shape_id
            ).all()
            for ob in old_bays:
                db.session.delete(ob)

            bays_meta = []
            # 구역 총량(p6_50)은 **시설을 다시 저장해도 살아남아야 한다.**
            # `bays_meta` 는 저장할 때마다 통째로 재생성되므로(위 도형 삭제 참조),
            # 사람이 적어 둔 총량이 여기서 그냥 사라진다 — 도형을 한 번 고쳤을
            # 뿐인데 구획의 분모가 없어지고 "4/12 베드" 가 "4" 로 읽힌다.
            # 그래서 id 로 이어받는다. 페이로드가 명시하면 그쪽이 이긴다.
            _prev_caps = {}
            for _b in (facility.bays if isinstance(facility.bays, list) else []):
                if isinstance(_b, dict) and _b.get('id') and _b.get('capacity'):
                    _prev_caps[_b['id']] = _b['capacity']

            def _with_cap(meta, src=None):
                cap = (src or {}).get('capacity')
                if cap is None:
                    cap = _prev_caps.get(meta.get('id'))
                if cap is not None:
                    meta['capacity'] = cap
                return meta

            # 구역(zone) 정의 — 편집기 구역 UI 가 보내는 bay 범위 항목.
            # {id, name, crop, bay_start, bay_end} (1-based, inclusive).
            # 폴리곤은 만들지 않는다: 슬라이스 좌표는 geometry_3d 에서 파생
            # (facility_bays.compute_bay_slices). 범위가 유효한 항목만 저장.
            zone_input = [
                b for b in bays_input
                if isinstance(b, dict) and b.get('bay_start') and b.get('bay_end')
            ]
            if zone_input:
                try:
                    _bc = int(facility.bay_count or 1)
                except (TypeError, ValueError):
                    _bc = 1
                for z in sorted(zone_input, key=lambda b: int(b.get('bay_start') or 0)):
                    try:
                        s, e = int(z['bay_start']), int(z['bay_end'])
                    except (TypeError, ValueError):
                        continue
                    if not (1 <= s <= e <= _bc):
                        continue
                    default_id = 'bay_%d' % s if s == e else 'bay_%d_%d' % (s, e)
                    bays_meta.append(_with_cap({
                        'id':        str(z.get('id') or default_id),
                        'name':      z.get('name'),
                        'crop':      z.get('crop'),
                        'bay_start': s,
                        'bay_end':   e,
                    }, z))
            elif facility.structure == 'connected' and bays_input:
                for bay in bays_input:
                    bay_geom = bay.get('geometry')
                    if not bay_geom:
                        continue
                    bay_shape = GeoShape(
                        type='facility_bay',
                        geo_id=geo_id,
                        parent_id=outer_shape_id,
                        feature={
                            'type': 'Feature',
                            'geometry': bay_geom,
                            'properties': {
                                'crop': bay.get('crop'),
                                'name': bay.get('name'),
                            }
                        }
                    )
                    db.session.add(bay_shape)
                    db.session.flush()
                    bays_meta.append(_with_cap({
                        'id': bay.get('id'),
                        'polygon_shape_uuid': bay_shape.unique_id,
                        'crop': bay.get('crop'),
                        'sensor_zone': bay.get('sensor_zone', []),
                        'name': bay.get('name'),
                    }, bay))
            elif facility.structure == 'single':
                bays_meta = [_with_cap({
                    'id': 'main',
                    'polygon_shape_uuid': shape.unique_id,
                    'crop': data.get('crop'),
                    'sensor_zone': data.get('sensor_zone', []),
                    'name': data.get('name'),
                }, data)]

            facility.bays = bays_meta

            # Backfill gps_lat/gps_lng on linked Notes when geometry is placed or updated.
            # Notes with target_type='facility' that have no position yet (or had stale position)
            # are updated to the polygon centroid so they appear on the map automatically.
            if outer_geometry:
                centroid = _geometry_centroid(outer_geometry)
                if centroid:
                    from aot.databases.models import Notes
                    linked_notes = Notes.query.filter_by(
                        target_type='facility',
                        target_id=facility.unique_id,
                    ).all()
                    for n in linked_notes:
                        n.gps_lat, n.gps_lng = centroid

            # [Phase C] 저장된 JSON 과 바인딩을 맞춘다.
            #
            # 이게 없으면 시설 편집기에서 fitting 의 장치를 **비워도 화면에는
            # 계속 옛 장치가 보인다** — 읽기(_to_dict)가 바인딩을 정본으로
            # 쓰기 때문에, 저장은 됐는데 바인딩이 그대로면 읽기가 저장을
            # 이긴다. Phase B-1 이 읽기를 바인딩으로 옮긴 순간 생긴 구멍이다.
            #
            # 페이로드가 아니라 **저장된 facility** 를 기준으로 부른다: 부분
            # 저장에서 페이로드를 기준으로 삼으면 "빠진 것 = 지운 것"이 되어
            # 멀쩡한 배정이 끊긴다(save_overlays 가 그 프로토콜로 도형을 잃었다).
            try:
                from aot.space import device_binding
                with db.session.begin_nested():
                    device_binding.sync_facility_bindings(facility)
            except Exception as exc:
                current_app.logger.warning(
                    '[FacilityIO] 바인딩 동기화 실패(facility=%s) — %s',
                    facility.unique_id, exc)

            db.session.commit()

            # 구역 구성이 바뀌면 그 구역을 가리키던 **활성 구획**이 갈 곳을
            # 잃는다. 시설 구획은 위치의 정본이 `bay_id` 문자열이라, 구역이
            # 사라져도 에러가 나지 않고 지도에서 시설 외피로 슬그머니 넓어질
            # 뿐이다 — 저장한 사람은 아무것도 못 본다.
            #
            # **막지는 않는다.** 온실 구조를 바꾸는 것은 정당한 작업이고, 막으면
            # 구획을 먼저 지우는 것 말고는 길이 없어진다. 대신 무엇이 갈 곳을
            # 잃었는지 응답에 실어 사람이 결정하게 한다(문서 §대가 1).
            orphaned = FacilityManager._orphaned_plots(facility)

            return {
                'ok': True,
                'facility_uuid': facility.unique_id,
                'shape_uuid': shape.unique_id,
                'bays': bays_meta,
                'orphaned_plots': orphaned,
                # 제어가 맡지 않는 구역의 활성 구획 — 조용히 빠지지 않게 저장한 사람에게 말한다.
                'unlinked_plots': FacilityManager._unlinked_plots(facility),
                # 서버가 유도한 값(F3) — 화면은 이것으로 자기 도형·중심을 맞춘다.
                'outer_geometry': outer_geometry if derived_center else None,
                'center': list(derived_center) if derived_center else None,
            }, None

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"FacilityManager.save error: {e}")
            return None, str(e)

    @staticmethod
    def _unlinked_plots(facility):
        """`layout` 시설에서 어느 옛 구역에도 이어지지 않은 구역의 활성 구획 목록.

        그 구획의 작물 목표는 구역을 정한 코디네이터에 닿지 않는다. 구역을 안 정한 코디네이터는
        시설의 모든 구획을 후보로 본다. `layout` 이 없는 시설은 빈 목록이다.
        """
        try:
            from aot.databases.models import GeoPlot
            from .facility_bays import zone_control_bays

            links = zone_control_bays(facility)
            lost = [zid for zid, bays in links.items() if not bays]
            if not lost:
                return []
            rows = GeoPlot.query.filter(
                GeoPlot.facility_uuid == facility.unique_id,
                GeoPlot.bay_id.in_(lost),
                GeoPlot.ended_on.is_(None),
            ).all()
            return [{'unique_id': r.unique_id, 'subject': r.subject, 'bay_id': r.bay_id}
                    for r in rows]
        except Exception as exc:
            current_app.logger.warning(
                '[FacilityIO] 구획 제어 연결 판정 실패(facility=%s): %s',
                getattr(facility, 'unique_id', None), exc)
            return []

    @staticmethod
    def _orphaned_plots(facility):
        """저장된 시설에서 **없는 구역을 가리키는 활성 구획** 목록.

        판정은 저장된 시설을 기준으로 한다 — 페이로드가 아니다. 부분 저장에서
        "페이로드에 없는 것 = 없앤 것" 으로 읽으면 멀쩡한 구역이 사라진 것으로
        잡힌다(`sync_facility_bindings` 가 같은 이유로 저장된 facility 를 본다).

        구역이 지정되지 않은 구획(`bay_id` NULL = 시설 전체)은 대상이 아니다.
        """
        try:
            from aot.databases.models import GeoPlot
            from .facility_bays import plot_bay_ids

            # 구획 저장(`plot_io`)과 같은 판정이다. 시설 모형(F3)이 있으면 그 구역이 구획의 자리다.
            valid = plot_bay_ids(facility)
            if not valid:
                # 구역 목록을 못 만드는 시설(치수 미입력)에서는 판정하지 않는다 —
                # 근거 없이 "갈 곳을 잃었다" 고 말하면 멀쩡한 구획이 매 저장마다
                # 경고로 뜬다.
                return []

            rows = GeoPlot.query.filter(
                GeoPlot.facility_uuid == facility.unique_id,
                GeoPlot.bay_id.isnot(None),
                GeoPlot.ended_on.is_(None),
            ).all()
            out = [{'unique_id': r.unique_id, 'subject': r.subject, 'bay_id': r.bay_id}
                   for r in rows if r.bay_id not in valid]
            if out:
                current_app.logger.warning(
                    '[FacilityIO] 시설 %s 의 구역 구성 변경으로 활성 구획 %d 건이 '
                    '없는 구역을 가리킵니다: %s', facility.unique_id, len(out),
                    ', '.join('%s(%s)' % (o['subject'], o['bay_id']) for o in out))
            return out
        except Exception as exc:
            current_app.logger.warning(
                '[FacilityIO] 고아 구획 판정 실패(facility=%s): %s',
                getattr(facility, 'unique_id', None), exc)
            return []

    @staticmethod
    def save_section(facility_uuid, section, data, user_id=None):
        """한 묶음만 저장한다(PATCH). 저장된 시설을 페이로드로 되돌려 `merge_section` 으로
        그 묶음만 덮고, 저장 자체는 `save_facility` 가 한다 — 응답도 그것과 같다."""
        row = GeoFacility.query.filter_by(unique_id=facility_uuid).first()
        if not row:
            return None, "Facility not found"
        payload, error = merge_section(
            stored_payload(FacilityManager._to_dict(row, include_shape=True)), section, data)
        if error:
            return None, error
        return FacilityManager.save_facility(payload, user_id=user_id)

    @staticmethod
    def clone_facility(source_uuid, user_id=None):
        """Duplicate a facility: same geometry/spec, device bindings reset to empty.

        Reuses save_facility's create path (new GeoShape, bay rebuild, binding
        sync) so the clone goes through the one verified code path. Device
        reference fields (fittings[].actuator_id/input_id/measurement_id,
        actuators[].device_uuid, weather_bindings) are stripped before
        handoff — sync_facility_bindings skips any slot with no device_id
        (device_binding.py `_want()`), so a cleared reference simply means no
        binding gets created for that slot. `sensors`/`commissioning_state`
        are legacy/derived columns save_facility never writes, so the new
        row keeps their column defaults (empty) automatically.
        """
        source = GeoFacility.query.filter_by(unique_id=source_uuid).first()
        if not source:
            return None, "Source facility not found"

        shape = GeoShape.query.filter_by(unique_id=source.shape_uuid).first()
        outer_geometry = (shape.feature or {}).get('geometry') if shape else None
        if not outer_geometry:
            return None, "Source facility has no placed geometry to copy"

        # Offset the clone east of the source by ~1.15x its own footprint width
        # so it lands next to the original instead of exactly on top of it
        # (an identical-geometry overlap is invisible on the map and trips
        # check_geo_integrity's duplicate detector). Falls back to a small
        # fixed offset (~20m) for a degenerate/point-like footprint.
        pts = _flatten_coords(outer_geometry.get('coordinates'))
        if pts:
            lngs = [p[0] for p in pts]
            width = max(lngs) - min(lngs)
            dlng = width * 1.15 if width > 1e-9 else 0.0002
        else:
            dlng = 0.0002
        outer_geometry = _shift_geometry(outer_geometry, dlng, 0.0)

        parent_site_uuid = None
        if shape and shape.parent_id:
            parent_site = GeoShape.query.filter_by(id=shape.parent_id, type='site').first()
            if parent_site:
                parent_site_uuid = parent_site.unique_id

        fittings = deepcopy(source.fittings) or []
        for fit in fittings:
            if isinstance(fit, dict):
                fit.pop('actuator_id', None)
                fit.pop('input_id', None)
                fit.pop('measurement_id', None)
        fittings = _remint_cloned_fitting_ids(fittings)

        actuators = deepcopy(source.actuators)
        actuator_items = actuators.values() if isinstance(actuators, dict) else (actuators or [])
        for a in actuator_items:
            if isinstance(a, dict):
                a.pop('device_uuid', None)

        # bays: strip crop/sensor_zone (device refs), keep zone ranges or
        # geometry so save_facility can recreate 'connected'-structure bay
        # shapes. Ignored entirely for 'single' structure (see save_facility).
        bays_input = []
        for b in (deepcopy(source.bays) or []):
            if not isinstance(b, dict):
                continue
            entry = {'id': b.get('id'), 'name': b.get('name'), 'crop': None, 'sensor_zone': []}
            if b.get('bay_start') and b.get('bay_end'):
                entry['bay_start'] = b['bay_start']
                entry['bay_end'] = b['bay_end']
            poly_uuid = b.get('polygon_shape_uuid')
            if poly_uuid:
                bay_shape = GeoShape.query.filter_by(unique_id=poly_uuid).first()
                if bay_shape and bay_shape.feature:
                    # Same translation as the outer polygon, so bays stay
                    # aligned with the shifted footprint.
                    entry['geometry'] = _shift_geometry(
                        (bay_shape.feature or {}).get('geometry'), dlng, 0.0)
            bays_input.append(entry)

        payload = {
            'geo_id': source.geo_id,
            'name': f"{source.name} 복제" if source.name else 'New Facility',
            'preset': source.preset,
            'structure': source.structure,
            'bay_count': source.bay_count,
            'outer_geometry': outer_geometry,
            'geometry_3d': deepcopy(source.geometry_3d),
            'envelope': deepcopy(source.envelope),
            'actuators': actuators,
            'fittings': fittings,
            'computed': deepcopy(source.computed),
            'notes': '',
            'bays': bays_input,
            'view_options': deepcopy(source.view_options),
            'weather_bindings': [],
            'groups': deepcopy(source.groups) or {},
        }
        if source.layout is not None:
            payload['layout'] = deepcopy(source.layout)   # 모형 좌표는 시설 로컬 — 이동과 무관
            # 도형은 저장할 때 모형과 중심에서 유도하므로(F3) 복제의 이동은 중심에 건다.
            # 박스는 원본과 같다 — `base_layout` 이 없으면 옛 치수와 견주어 시설이 밀린다.
            center = _center_of(source.geometry_3d)
            if center:
                payload['geometry_3d']['center_lng'] = center[0] + dlng
        if parent_site_uuid:
            payload['site_shape_uuid'] = parent_site_uuid

        result, err = FacilityManager.save_facility(
            payload, user_id=user_id, base_layout=deepcopy(source.layout))
        if err:
            return result, err

        # Carry over fields save_facility never writes (timezone override,
        # 3D asset override) — these aren't device references, so copying
        # them keeps the clone visually/behaviorally identical apart from
        # the reset bindings.
        try:
            new_facility = GeoFacility.query.filter_by(unique_id=result['facility_uuid']).first()
            if new_facility:
                new_facility.timezone = source.timezone
                new_facility.tz_source = source.tz_source
                new_facility.model_asset_uuid = source.model_asset_uuid
                new_facility.model_transform = deepcopy(source.model_transform)
                new_facility.render_mode = source.render_mode
                db.session.commit()
        except Exception as exc:
            db.session.rollback()
            current_app.logger.warning(
                '[FacilityIO] 복제 후 부가필드 복사 실패(facility=%s) — %s',
                result.get('facility_uuid'), exc)

        return result, None

    @staticmethod
    def delete_facility(facility_uuid, confirm_name=None):
        """Delete a facility — Constitution Art.5 confirmation enforced.

        Removes GeoFacility, outer GeoShape, and all bay shapes
        (parent_id=outer.id, type='facility_bay').
        """
        try:
            facility = GeoFacility.query.filter_by(unique_id=facility_uuid).first()
            if not facility:
                return None, "Facility not found"

            if confirm_name is None or confirm_name != facility.name:
                return None, (
                    f"Confirmation required: reply with exact facility name "
                    f"'{facility.name}' to delete."
                )

            shape = GeoShape.query.filter_by(unique_id=facility.shape_uuid).first()
            if shape:
                bays = GeoShape.query.filter_by(parent_id=shape.id, type='facility_bay').all()
                for b in bays:
                    db.session.delete(b)
                db.session.delete(shape)

            db.session.delete(facility)
            db.session.commit()
            from aot.utils import data_retention
            data_retention.on_target_deleted('facility', facility_uuid)     # 최신 곡선만 치운다
            return {'ok': True, 'deleted': facility_uuid}, None
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"FacilityManager.delete error: {e}")
            return None, str(e)

    @staticmethod
    def _to_dict(f, include_shape=False, binding_index=None):
        d = {
            'unique_id': f.unique_id,
            'shape_uuid': f.shape_uuid,
            'geo_id': f.geo_id,
            'name': f.name,
            'preset': f.preset,
            'structure': f.structure,
            'bay_count': f.bay_count,
            'geometry_3d': f.geometry_3d,
            'envelope': f.envelope,
            'actuators': f.actuators,
            'fittings': f.fittings or [],
            'groups': f.groups or {},
            'view_options': f.view_options or None,
            'bays': f.bays,
            'computed': f.computed,
            'notes': f.notes,
            'weather_bindings': f.weather_bindings or [],
            'layout': f.layout or None,
            'created_at': iso_utc(f.created_at) if f.created_at else None,
            'updated_at': iso_utc(f.updated_at) if f.updated_at else None,
        }
        # [Phase B] 장치 참조(fittings.actuator_id/input_id,
        # actuators.device_uuid)를 geo_binding 기준으로 맞춘다. 이 한 곳이
        # 시설 JSON 의 유일한 출구라, 여기 걸면 하위 소비처
        # (facility_integration · irrigation_nozzles · facility_wind ·
        # facility_calc · 3D 위젯)가 한 줄도 안 바뀌고 바인딩을 읽는다.
        # 바인딩이 없으면 저장된 값 그대로(폴백) — 전환기 동안 안전하다.
        try:
            from .device_binding import resolve_facility_payload
            resolve_facility_payload(f.unique_id, d, index=binding_index)
        except Exception as exc:
            # 해석 실패가 시설 조회 자체를 막으면 안 된다 — 폴백 값이 이미
            # payload 에 들어 있으므로 종전 동작으로 계속 간다.
            current_app.logger.warning(
                '[FacilityIO] 바인딩 해석 실패(%s) — 저장값으로 계속: %s',
                f.unique_id, exc)

        # bay 슬라이스(폭 방향 로컬 미터 구간) — 지도/3D 위젯의 구역 라벨 배치용.
        # 지연 import: facility_bays 는 모델만 다루는 순수 계산 모듈.
        try:
            from .facility_bays import compute_bay_slices
            d['bay_slices'] = compute_bay_slices(d)
        except Exception:
            d['bay_slices'] = []
        # 시설 모형(F3)의 구역 — 구획·검토 화면이 읽는다. `bay_slices` 는 제어가 보는 옛 구역 그대로다.
        if d.get('layout'):
            try:
                from .facility_bays import control_notes
                from .facility_layout import layout_bounds, layout_zones
                d['control_notes'] = control_notes(d)
                d['layout_zones'] = layout_zones(d['layout'], d.get('envelope'))
                d['layout_totals'] = layout_totals(d['layout'], d.get('envelope'))
                b = layout_bounds(d['layout'])
                # 지도 중심에 놓이는 로컬 점 — 지도 위젯이 fitting 을 놓을 때 쓴다(옛 치수는 맞지 않다).
                d['layout_center'] = [(b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0] if b else None
            except Exception:
                current_app.logger.warning('[FacilityManager] 구역 계산 실패(%s)', f.unique_id,
                                           exc_info=True)
                d['layout_zones'] = []
        # 구역 총량(p6_50) — 구획의 몫이 이것을 분모로 삼는다. 시설 런타임
        # (`/api/aot/facility/<uuid>/runtime`)이 이미 같은 값을 내보내는데,
        # **시설 편집기는 그 API 를 쓰지 않는다.** 두 화면이 같은 폼을 쓰므로
        # 여기서도 내야 접미("/12 베드")가 화면마다 갈리지 않는다.
        try:
            from .plot_context import bay_capacities
            d['bay_capacities'] = bay_capacities(f)
        except Exception:
            d['bay_capacities'] = {}
        if include_shape and f.shape is not None:
            d['outer_feature'] = f.shape.feature
            d['parent_id'] = f.shape.parent_id
            # 지도 3D 가 지형 경사면을 구할 표본(모형 로컬 [x, z] 미터). 보기 값이라 저장하지 않는다.
            try:
                from .facility_layout import footprint_points, layout_from_legacy
                # 저장된 layout 이 있으면 그 덩어리 외곽이, 없으면 기존 시설을 읽을 때 변환한 모형이 표본이다.
                d['terrain_samples'] = footprint_points(
                    d['layout'] if d.get('layout') else layout_from_legacy(d), TERRAIN_SAMPLE_STEP_M)
            except Exception:
                current_app.logger.debug('[FacilityManager] 지형 표본 실패', exc_info=True)
                d['terrain_samples'] = []
            # Resolve parent site (option Y) for client-side selector restore
            if f.shape.parent_id:
                site_shape = GeoShape.query.filter_by(id=f.shape.parent_id).first()
                if site_shape and site_shape.type == 'site':
                    d['parent_site_uuid'] = site_shape.unique_id
                    site_props = (site_shape.feature or {}).get('properties', {}) if isinstance(site_shape.feature, dict) else {}
                    d['parent_site_name'] = site_props.get('name', '')
        return d
