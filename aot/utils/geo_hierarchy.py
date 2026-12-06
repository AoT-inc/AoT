"""Site → zone (and deeper) GeoShape hierarchy resolution.

포함 판정의 기준점은 `containment_point()` 하나다 — 이 도메인은 "읽는 경로마다
기준이 다름"으로 이미 크게 데었고, 포함 판정도 그랬다(2026-08-14 실측: 완전포함
`contains(g)` · 대표점 · 중심점 `centroid` 세 갈래가 동시에 돌고 있었다).


GeoShape.parent_id is the intended parent FK, but in production data it is
left NULL on every site/zone row (checked 2026-07-24) — the only real signal
that a zone belongs to a site is that the zone's polygon is drawn spatially
inside the site's polygon on the map. AIContextService.get_spatial_hierarchy
already has a spatial fallback, but it only tests Point-in-polygon (device
markers), never Polygon-in-polygon (a zone inside a site), so it silently
flattens site/zone into unrelated siblings. This module is the one place
that resolves that relationship properly, so every AI tool/service that
needs "which zones belong to this site" computes it the same way.
"""
import json as _json


def _parse_geometry(shape_row):
    try:
        from shapely.geometry import shape as _shapely_shape
    except Exception:
        return None
    try:
        feat = shape_row.feature if isinstance(shape_row.feature, dict) else _json.loads(shape_row.feature or '{}')
        geometry = feat.get('geometry')
        if not geometry:
            return None
        g = _shapely_shape(geometry)
        return g if g.is_valid else None
    except Exception:
        return None


def containment_point(g):
    """포함 판정에 쓸 대표점. 소속 판정의 단일 기준이다.

    **완전 포함(`contains(g)`)을 쓰지 말 것.** 경계를 조금 넘은 도형이 통째로
    빠져 소속이 한 단계 위로 밀린다 — 실측에서 밸브 담당구역 10개가 자기 zone
    (`1-4` 등)을 못 찾고 site(`1포장`)로 밀렸고, zone 하나는 부모를 아예 잃었다.

    **`centroid` 도 쓰지 말 것.** 오목한 폴리곤(ㄷ자 구역·도넛 필지)에서는
    중심점이 자기 밖으로 나가 남의 구역에 떨어지거나 아무 데도 안 걸린다.
    `representative_point()` 는 반드시 내부에 있음이 보장된다. (현재 데이터에는
    그런 도형이 0개라 아직 증상이 없을 뿐, 구역을 ㄷ자로 그리는 순간 터진다.)

    Point 기하는 그 자신이 대표점이라 마커 판정은 지금과 완전히 동일하다.
    """
    if g is None:
        return None
    try:
        return g if g.geom_type == 'Point' else g.representative_point()
    except Exception:
        return None


def pick_smallest_container(point, candidates, own_area=0.0):
    """point 를 담는 candidates 중 가장 작은(가장 구체적인) 것의 key.

    **포함 판정에서 승자를 고르는 유일한 정본.** 겹치는 site/zone 후보
    사이의 동점 규칙이 예전에는 세 곳에 따로 있었고 셋이 서로 달랐다
    (2026-09-25 실측): 이 파일의 `build_geo_parent_map()` 은 면적으로,
    `device_membership._best_container()` 는 "zone 이 site 를 이기되 zone
    끼리는 먼저 반환된 쪽" 으로, `geo_overlays.find_containing_shape()` 도
    같은 "먼저 반환된 쪽" 이었다 — 셋 다 문서에는 "가장 작은/구체적인 것"
    이라고 적어 뒀는데 실제로 그렇게 동작한 것은 이 파일 하나뿐이었다.
    zone 끼리 겹치지 않는 한(정상적인 지도 대부분) 세 규칙의 답은 우연히
    같았지만(zone 이 보통 site 보다 작으므로), 김제 site '3포장' 처럼
    zone 끼리 겹치면 갈렸다(`aot/tests/geo/test_geo_overlap_containment_tiebreak.py`
    실증). 이제 그 세 곳 모두 이 함수 하나를 부른다.

    `candidates` 는 `(key, polygon, area)` 튜플의 iterable이다. `key` 는
    호출자가 돌려받고 싶은 값(예: 도형 id, GeoShape 행, GeoShape.id)일 뿐,
    이 함수는 그 정체를 모른 채 면적만 본다.

    `own_area` 보다 작은 candidate 는 제외한다 — 자기보다 작은 도형은
    부모가 될 수 없다(`build_geo_parent_map()` 의 기존 가드와 동일한 근거,
    대표점 판정이 완전 포함처럼 암묵적으로 이것을 보장하지 않기 때문).
    점(마커)처럼 자기 면적이 없는 대상은 기본값 0 이 그대로 통과시킨다.

    면적이 정확히 같은 candidate 끼리는 여전히 먼저 나온 쪽이 이긴다 —
    그런 동점은 이 함수가 생기기 전부터 `build_geo_parent_map()` 에도
    있던, 실측 0건인 자리라 새로 만드는 문제가 아니다.
    """
    best = None
    for key, polygon, area in candidates:
        # 면적 0 은 퇴화 도형이다(자기 교차 나비넥타이는 shapely 면적이 0 인데
        # 일부 점에 contains=True 를 준다). 두면 "가장 작은 것" 으로 항상 이긴다.
        if not area or area <= 0 or area < own_area:
            continue
        try:
            if not polygon.contains(point):
                continue
        except Exception:
            continue
        if best is None or area < best[1]:
            best = (key, area)
    return best[0] if best else None


def build_geo_parent_map(all_shapes, use_cache=True):
    """Map every GeoShape.id -> its parent's id (or None), across the given
    shape rows. parent_id wins when set; otherwise the smallest site/zone
    polygon that spatially contains the shape (Point marker OR Polygon
    zone/site) is used.

    **캐시가 있으면 기하를 파싱하지 않는다.** 파싱 자체가 비용의 큰 몫이라
    (실측 42.5ms/150도형) "포함 판정만 건너뛰기" 로는 거의 아껴지지 않는다.
    캐시는 파생값일 뿐이고 정본은 기하다 — 어긋나면 기하가 맞다.
    """
    if use_cache:
        hit = _parent_map_from_cache(all_shapes)
        if hit is not None:
            return hit

    geoms = {s.id: _parse_geometry(s) for s in all_shapes}
    # 부모 후보는 **같은 지도** 안에서만 고른다. 지도마다 좌표계가 같아서
    # 다른 지도의 도형도 기하로는 "감싼다" — 예전에는 지도를 가리지 않아,
    # 시험용 지도(New Design Map)의 '농장' 이 김제 지도의 '3포장' 을 자식으로
    # 삼았고, 3포장은 트리 최상위에서 사라졌다(2026-10-08 실측 — 지도를 넘는
    # 부모 5건). 장치 소속(device_membership.load_containers)은 처음부터
    # 지도 단위였다 — 같은 질문에 두 기준이 있던 것을 여기서 맞춘다.
    containers_by_map = {}
    for s in all_shapes:
        g = geoms.get(s.id)
        if (s.type in ('site', 'zone') and g is not None
                and g.geom_type in ('Polygon', 'MultiPolygon')):
            containers_by_map.setdefault(getattr(s, 'geo_id', None), []).append(
                (s.id, g))
    valid_ids = {s.id for s in all_shapes}

    def _find_parent(s):
        if s.parent_id:
            if s.parent_id in valid_ids:
                return s.parent_id
            # parent_id 가 존재하지 않는 도형을 가리키면(dangling) 그 값을
            # 믿지 않는다 — 그대로 반환하면 이 도형은 루트로도(부모값이
            # None 이 아니므로) 누구의 자식으로도(그 parent_id 를 가진
            # 도형이 실재하지 않으므로) 안 잡혀 트리 어디에도 나타나지
            # 않고 조용히 사라진다. 공간 포함 검사로 재시도하고, 그것도
            # 실패하면 최후에 None(루트)으로 노출한다 — "안 보임"보다
            # "위치가 아리송한 채로라도 보임" 이 낫다.
        g = geoms.get(s.id)
        if g is None or g.geom_type not in ('Point', 'Polygon', 'MultiPolygon'):
            return None
        pt = containment_point(g)
        if pt is None:
            return None
        # 자기보다 작은 도형은 부모가 될 수 없다. 완전 포함 판정은 이것을
        # 암묵적으로 보장했지만(작은 zone 이 큰 site 를 통째로 담을 수는 없다)
        # 대표점으로 바꾸면 그 보호가 사라진다 — 실측에서 site '2포장' 의
        # 대표점이 하필 자기 안의 zone '2-2' 에 떨어져, 자식이 부모로 뒤집혔다.
        own_area = getattr(g, 'area', 0.0) or 0.0
        candidates = [(cid, cg, getattr(cg, 'area', 0.0) or 0.0)
                     for cid, cg in containers_by_map.get(
                         getattr(s, 'geo_id', None), ())
                     if cid != s.id]
        return pick_smallest_container(pt, candidates, own_area=own_area)

    result = {s.id: _find_parent(s) for s in all_shapes}
    if use_cache:
        _store_parent_map(all_shapes, result)
    return result


def _parent_map_from_cache(all_shapes):
    """캐시가 **이 도형 전부** 를 덮을 때만 쓴다. 하나라도 빠지면 None.

    부분 히트를 쓰지 않는 이유: 빠진 것을 채우려면 어차피 기하를 파싱해야
    하고, 그러면 아낀 것이 없다. 전부-아니면-전무가 판단도 단순하다.
    """
    try:
        from aot.space import containment_cache as cc
    except Exception:
        return None
    by_uuid = {s.unique_id: s for s in all_shapes if s.unique_id}
    if len(by_uuid) != len(all_shapes):
        return None          # uuid 없는 행이 섞이면 캐시로 표현할 수 없다
    cached = cc.load(kind=cc.KIND_SHAPE)
    out = {}
    for s in all_shapes:
        key = (cc.KIND_SHAPE, s.unique_id)
        if key not in cached:
            return None
        puid = cached[key]
        if puid is None:
            out[s.id] = None
        else:
            parent = by_uuid.get(puid)
            if parent is None:
                return None  # 부모가 이 집합 밖 — 캐시가 낡았다
            if getattr(parent, 'geo_id', None) != getattr(s, 'geo_id', None):
                # 지도를 넘는 부모는 옛 판정이 남긴 값이다(build_geo_parent_map
                # 주석). TTL(24시간)을 기다리지 않고 지금 다시 계산한다.
                return None
            out[s.id] = parent.id
    return out


def _store_parent_map(all_shapes, id_map):
    try:
        from aot.space import containment_cache as cc
    except Exception:
        return
    uuid_by_id = {s.id: s.unique_id for s in all_shapes}
    entries = []
    for s in all_shapes:
        if not s.unique_id:
            continue
        pid = id_map.get(s.id)
        entries.append((cc.KIND_SHAPE, s.unique_id,
                        uuid_by_id.get(pid) if pid else None,
                        getattr(s, 'geo_id', None)))
    cc.store(entries)


def owning_facility_uuid(shape_row):
    """이 도형이 속한 시설의 `GeoFacility.unique_id`, 없으면 None.

    그룹 스코프 판정 전용(`docs/design/access-scope-groups.md` §6-2a·§8-2,
    "구역 대상 쓰기는 그것을 담은 시설, 없으면 지도의 스코프를 따른다" —
    2026-09-23 결정). 호출자는 `scope.shape_resources()` 하나다.
    구역(zone)·부지(site) 자체는 grant 단위가 아니다(`resource_type` 어휘에
    없다) — 그런데 노트·일정이 그 uuid 를 `target_id` 로 받을 수 있어서, 판정이
    이 관계를 모르면 탭·지도·시설의 그룹 제한을 전부 건너뛴다.

    판정 순서(가장 구체적인 것부터):

      1. **시설 외곽선 자신**(`type == 'facility'`) — 그 시설.
      2. **시설 내부 구획**(`type == 'facility_bay'`) — 부모 도형은 보통
         그 외곽선이다(정확한 FK, `facility_io.py` 가 그렇게 쓴다). 공간
         계산이 필요 없다. 부모가 비었거나 시설 외곽선이 아니거나 그 외곽선의
         시설 행이 없으면 **3으로 내려간다** — 곧장 None(=지도)으로 돌려주면
         시설 안에 그려진 구획이 시설 제한을 건너뛰고 지도로만 판정된다.
      3. **그 외**(zone·site·feature·마커 등) — 같은 지도 위 시설 외곽선들과
         공간 포함을 본다. 기준점은 `containment_point()` — 이 모듈의 다른
         모든 포함 판정과 같다. 여러 시설이 겹치면 **가장 작은 것**이 이긴다
         (가장 구체적인 부모, `build_geo_parent_map()` 과 같은 동점 규칙).

    시설 외곽선이 없거나(고아 `shape_uuid`) 어떤 시설에도 안 걸리면 None —
    호출자는 그 도형의 지도(`geo_id`)로 물러선다. **zone 이 "부모 없음" 이
    되는 경우는 없다** — geo_id 는 NOT NULL 이라 지도가 항상 있다.
    """
    from aot.databases.models import GeoFacility, GeoShape

    if shape_row is None:
        return None

    if shape_row.type == 'facility':
        fac = GeoFacility.query.filter_by(shape_uuid=shape_row.unique_id).first()
        return fac.unique_id if fac else None

    if shape_row.type == 'facility_bay' and shape_row.parent_id:
        parent = GeoShape.query.filter_by(id=shape_row.parent_id).first()
        if parent is not None and parent.type == 'facility':
            fac = GeoFacility.query.filter_by(shape_uuid=parent.unique_id).first()
            if fac is not None:
                return fac.unique_id
        # 부모 FK 로 시설을 못 찾았다 — 아래 공간 포함으로 내려간다.

    g = _parse_geometry(shape_row)
    if g is None:
        return None
    pt = containment_point(g)
    if pt is None:
        return None
    # 자기보다 작은 시설은 부모가 될 수 없다 — `build_geo_parent_map()` 의
    # 같은 가드와 같은 근거다. 대표점으로 판정하면 그 보호가 저절로 오지
    # 않는다(작은 부지가 큰 시설을 대표점 하나로 "담는" 뒤집힘이 가능하다).
    own_area = getattr(g, 'area', 0.0) or 0.0

    facilities = [fac for fac in
                  GeoFacility.query.filter_by(geo_id=shape_row.geo_id).all()
                  if fac.shape_uuid]
    # 외곽선은 한 번에 읽는다 — 시설마다 한 번씩 읽으면 판정 한 번이 시설
    # 수만큼 질의가 된다(쓰기 판정은 요청마다 여러 번 돈다).
    outlines = {}
    if facilities:
        for row in GeoShape.query.filter(GeoShape.unique_id.in_(
                sorted({fac.shape_uuid for fac in facilities}))).all():
            outlines.setdefault(row.unique_id, row)

    candidates = []
    for fac in facilities:
        fshape = outlines.get(fac.shape_uuid)
        if fshape is None:
            continue
        fg = _parse_geometry(fshape)
        if fg is None or fg.geom_type not in ('Polygon', 'MultiPolygon'):
            continue
        candidates.append((fac.unique_id, fg, getattr(fg, 'area', 0.0) or 0.0))
    return pick_smallest_container(pt, candidates, own_area=own_area)


def geo_descendant_shapes(root_shape, all_shapes=None, use_cache=True):
    """Every GeoShape nested under root_shape (e.g. a site's child zones),
    breadth-first, deepest levels included. Returns GeoShape rows.
    """
    if all_shapes is None:
        from aot.databases.models import GeoShape
        all_shapes = GeoShape.query.all()

    parent_map = build_geo_parent_map(all_shapes, use_cache=use_cache)
    children_map = {}
    for s in all_shapes:
        pid = parent_map.get(s.id)
        if pid is not None:
            children_map.setdefault(pid, []).append(s)

    out, seen, frontier = [], {root_shape.id}, [root_shape.id]
    while frontier:
        nxt = []
        for pid in frontier:
            for child in children_map.get(pid, []):
                if child.id in seen:
                    continue
                seen.add(child.id)
                nxt.append(child.id)
                out.append(child)
        frontier = nxt
    return out


def geo_descendant_recs(root_shape, use_cache=True):
    """자손을 **경량 레코드**로 — 기하가 필요 없는 호출자용.

    `geo_descendant_shapes()` 는 ORM 행을 돌려주는데, 그러려면 `GeoShape` 를
    통째로 읽어야 한다(실측 16.8ms/150행). 자손에서 실제로 읽는 것은
    `unique_id` · `device_id` · `type` · `geo_id` · `name` 뿐이라, 부모 관계가
    캐시돼 있으면 그 조회가 통째로 불필요하다 — `_resolve_note_target_ids`
    의 site 확장 경로 22.6ms 가 거의 전부 여기였다.

    부모 캐시가 비어 있으면(첫 호출·무효화 직후) 기하로 파생해야 하므로
    ORM 경로로 물러선다. 그때도 결과는 같고 비용만 옛날과 같다.
    """
    if use_cache:
        try:
            from aot.space import shape_index
            recs = shape_index.all_shapes()
            pmap = _parent_map_from_cache(recs)
            if pmap is not None:
                by_id = {r.id: r for r in recs}
                children = {}
                for r in recs:
                    pid = pmap.get(r.id)
                    if pid is not None:
                        children.setdefault(pid, []).append(r)
                out, seen, frontier = [], {root_shape.id}, [root_shape.id]
                while frontier:
                    nxt = []
                    for pid in frontier:
                        for ch in children.get(pid, []):
                            if ch.id in seen:
                                continue
                            seen.add(ch.id)
                            nxt.append(ch.id)
                            out.append(ch)
                    frontier = nxt
                del by_id
                return out
        except Exception:
            pass

    # 폴백 — ORM. 반환 모양은 같게 맞춘다(호출자가 분기하지 않도록).
    from aot.space.shape_index import ShapeRec
    from aot.space.device_binding import devices_for_shapes
    descendants = list(geo_descendant_shapes(root_shape, use_cache=use_cache))
    dev_of = devices_for_shapes(descendants)   # 바인딩이 정본 — 컬럼은 읽지 않는다
    out = []
    for s in descendants:
        name = ''
        try:
            feat = s.feature if isinstance(s.feature, dict) else _json.loads(s.feature or '{}')
            props = feat.get('properties') or {}
            name = str(props.get('name') or props.get('label')
                       or props.get('title') or '').strip()
        except Exception:
            pass
        out.append(ShapeRec(s.id, s.unique_id, s.type, s.parent_id,
                            dev_of.get(s.unique_id), s.geo_id, name))
    return out


def geo_descendant_unique_ids(root_shape, all_shapes=None):
    """Convenience wrapper: unique_ids of geo_descendant_shapes()."""
    return [s.unique_id for s in geo_descendant_shapes(root_shape, all_shapes=all_shapes) if s.unique_id]


# ─── 노트·일정이 붙을 수 있는 자리 전부 ────────────────────────────────────
#
# "3포장의 예정을 요약해" 는 3포장 **안에서 일어나는 일** 을 묻는 것이지 3포장
# 도형 자체에 붙은 것만 묻는 것이 아니다. 그런데 조회는 `target_id ==` 정확
# 일치였다 — 실측(2026-08-18, 김제): `search_schedule('3포장')` 이 0건을 돌려
# 주는데 실제로는 구역에 1건, 그 안 식생에 2건이 있었다.
#
# 더 나쁜 것은 **에러가 아니라 0건** 이라는 점이다. AI 는 그것을 "예정 없음"
# 으로 읽고 "충돌 없습니다" 라고 답한다. 없는 것과 못 찾는 것이 같은 응답이라
# 틀린 답이 확신에 찬 문장으로 나온다.
#
# 한 대상 아래에는 **정체성이 여러 벌** 있어서 도형 uuid 만으로는 부족하다:
#   - 시설: `GeoFacility.unique_id` ≠ 그 시설 도형의 `unique_id`.
#     노트·일정은 GeoFacility 쪽에 붙는데 기하는 도형 쪽이다.
#   - 장치 마커: 노트는 마커가 아니라 그 Input/Output 의 uuid 에 붙는다
#     (`shape.device_id`).
#   - 식생: `GeoPlot` 은 GeoShape 가 **아니라서** 자손 순회에 아예 안
#     들어간다. 소속 컬럼도 없어 기하로 판정해야 한다.
# 하나라도 빠뜨리면 그 종류에 붙은 것만 조용히 사라진다.


def _plot_ids_inside(shape_ids, geo_ids=None, use_cache=True):
    """주어진 도형들 안에 있는 활성 GeoPlot 의 unique_id.

    식생은 소속 컬럼이 없다(설계상 소속은 저장하지 않고 파생한다 —
    docs/design/geo-vegetation-plot.md). 쓰기(장치 소속)에는 맞는 원칙이지만
    읽기에서는 "식생만 안 보인다" 로 나타나므로, 조회 시점에 기하로 판정한다.
    """
    from shapely.geometry import shape as _shapely_shape
    from aot.databases.models import GeoShape, GeoPlot
    from aot.space import plot_context

    if not shape_ids:
        return []

    # 캐시가 활성 구획 **전부** 를 덮으면 기하를 아예 돌지 않는다. 실측에서
    # 이 함수가 계층 질의 비용의 대부분이었다(73.9ms 중 72.4ms).
    want = set(shape_ids)
    try:
        if not use_cache:
            raise RuntimeError('cache disabled')
        from aot.space import containment_cache as cc
        cached = cc.load(kind=cc.KIND_PLANTING)
        actives = GeoPlot.query.filter(GeoPlot.ended_on.is_(None))
        if geo_ids:
            actives = actives.filter(GeoPlot.geo_id.in_(list(geo_ids)))
        actives = actives.all()
        keys = [(cc.KIND_PLANTING, p.unique_id) for p in actives]
        if keys and all(k in cached for k in keys):
            # 지도를 넘는 부모가 하나라도 있으면 옛 판정이 남긴 캐시다 —
            # 기하로 다시 계산한다(아래 후보 선정 주석).
            parents = {cached[k] for k in keys if cached[k]}
            parent_map_of = dict(
                GeoShape.query.with_entities(GeoShape.unique_id,
                                             GeoShape.geo_id)
                .filter(GeoShape.unique_id.in_(list(parents))).all()
            ) if parents else {}
            if all(cached[k] is None
                   or parent_map_of.get(cached[k]) == p.geo_id
                   for p, k in zip(actives, keys)):
                return [p.unique_id for p, k in zip(actives, keys)
                        if cached[k] in want]
    except Exception:
        pass

    polys = []
    for row in GeoShape.query.filter(GeoShape.unique_id.in_(list(shape_ids))).all():
        try:
            g = _parse_geometry(row)
            if g is not None and not g.is_empty:
                polys.append((row.geo_id, g))
        except Exception:
            continue
    if not polys:
        return []

    q = GeoPlot.query.filter(GeoPlot.ended_on.is_(None))
    if geo_ids:
        q = q.filter(GeoPlot.geo_id.in_(list(geo_ids)))

    # 캐시에 적는 값은 **호출 범위와 무관해야 한다.** 후보를 이번 질의의
    # shape_ids 로 잡으면, '3-2' 만 물어 본 순간 3-1 의 구획들이 "부모 없음"
    # 으로 캐시되고, 그 뒤 '3포장' 질의가 캐시 히트로 그것들을 통째로 빠뜨린다
    # — 에러 없이 결과만 줄어드는, 가장 찾기 어려운 종류의 오답이다.
    # 그래서 후보는 **그 지도의 site/zone 전체**로 고정한다.
    cand_q = GeoShape.query.filter(GeoShape.type.in_(('site', 'zone')))
    if geo_ids:
        cand_q = cand_q.filter(GeoShape.geo_id.in_(list(geo_ids)))
    # 후보는 구획과 **같은 지도** 의 것만 — 다른 지도의 구역이 기하로 감싸도
    # 부모가 아니다(build_geo_parent_map 주석, 2026-10-08).
    named_by_map = {}
    zone_ids_by_map = {}
    for row in cand_q.all():
        if row.type == 'zone':
            zone_ids_by_map.setdefault(row.geo_id, set()).add(row.unique_id)
        try:
            g = _parse_geometry(row)
            if g is not None and not g.is_empty:
                named_by_map.setdefault(row.geo_id, []).append(
                    (row.unique_id, g, getattr(g, 'area', 0.0) or 0.0))
        except Exception:
            continue

    out, entries = [], []
    for pl in q.all():
        try:
            geom = plot_context.geometry_of(pl)
            pt = containment_point(_shapely_shape(geom))
            if pt is None:
                continue
            # 사람이 고른 구역이 같은 지도에 있으면 그것이 이긴다 —
            # `plot_geometry.zone_for_plot` 과 같은 규칙(그쪽 docstring).
            chosen = getattr(pl, 'chosen_zone_uuid', None)
            if chosen and chosen in zone_ids_by_map.get(pl.geo_id, ()):
                parent = chosen
            else:
                # 동점 규칙은 정본 하나로 — 자체 루프는 면적 0 도형을 거르지 않았다.
                parent = pick_smallest_container(
                    pt, named_by_map.get(pl.geo_id, ()))
            # 반환 판정은 **이번 질의 범위**로, 캐시는 절대값으로.
            if parent is not None and parent in want:
                out.append(pl.unique_id)
            elif parent is None and any(gid == pl.geo_id and poly.contains(pt)
                                        for gid, poly in polys):
                # 후보 site/zone 어디에도 안 들어가지만 물어본 도형(시설 등)
                # 안에는 있는 경우 — 결과에는 넣되 캐시에는 부모 없음으로 적는다.
                out.append(pl.unique_id)
            entries.append((pl.unique_id, parent, pl.geo_id))
        except Exception:
            continue

    try:
        if use_cache:
            from aot.space import containment_cache as cc
            cc.store([(cc.KIND_PLANTING, u, p, g) for (u, p, g) in entries])
    except Exception:
        pass
    return out


def descendant_target_ids(root_shape, all_shapes=None, include_self=True,
                          use_cache=True):
    """이 대상 아래에서 노트·일정이 붙을 수 있는 target_id 전부.

    돌려주는 것은 `(ids, breakdown)` — `breakdown` 은 무엇을 얼마나 훑었는지를
    사람과 AI 에게 말하기 위한 것이다. **개수를 함께 돌려주는 이유**: 결과가
    0건일 때 "정말 없다" 와 "못 찾았다" 를 구분할 근거가 그것뿐이다.
    """
    from aot.databases.models import GeoFacility

    ids, breakdown = [], {'self': 0, 'shapes': 0, 'facilities': 0,
                          'devices': 0, 'plots': 0}
    if root_shape is None:
        return ids, breakdown

    # 판정 **영역**에는 root 가 항상 들어간다 — `include_self` 는 결과 목록에
    # root 자신의 uuid 를 넣을지만 정한다. 둘을 같이 묶었더니
    # `include_self=False` 로 부른 화면에서 **root 안에 직접 있는 구획이 통째로
    # 빠졌다**(구역 '3-1' 모달 예정 0건 — 그 안 식생의 예정 2건이 있는데도).
    shape_ids = []
    if root_shape.unique_id:
        shape_ids.append(root_shape.unique_id)
        if include_self:
            ids.append(root_shape.unique_id)
            breakdown['self'] = 1

    # 자손에서 읽는 것은 uuid·device_id·type·geo_id 뿐이라 경량 레코드로
    # 충분하다 — ORM 전체 조회(16.8ms)를 지운다.
    kids = (geo_descendant_recs(root_shape, use_cache=use_cache)
            if all_shapes is None
            else geo_descendant_shapes(root_shape, all_shapes=all_shapes,
                                       use_cache=use_cache))
    for k in kids:
        if k.unique_id:
            ids.append(k.unique_id)
            shape_ids.append(k.unique_id)
            breakdown['shapes'] += 1
        # 장치 마커의 노트는 마커가 아니라 그 Input/Output 에 붙는다.
        if k.device_id:
            ids.append(str(k.device_id).split('::')[0])
            breakdown['devices'] += 1

    # 시설은 정체성이 둘이다 — 노트·일정은 GeoFacility uuid 쪽에 붙는다.
    fac_shape_ids = [s.unique_id for s in ([root_shape] + list(kids))
                     if s.type == 'facility' and s.unique_id]
    if fac_shape_ids:
        try:
            for f in GeoFacility.query.filter(
                    GeoFacility.shape_uuid.in_(fac_shape_ids)).all():
                if f.unique_id:
                    ids.append(f.unique_id)
                    breakdown['facilities'] += 1
        except Exception:
            pass

    geo_ids = {s.geo_id for s in ([root_shape] + list(kids)) if getattr(s, 'geo_id', None)}
    try:
        for pid in _plot_ids_inside(shape_ids, geo_ids=geo_ids,
                                        use_cache=use_cache):
            ids.append(pid)
            breakdown['plots'] += 1
    except Exception:
        pass

    # 순서를 지키며 중복 제거 — 첫 항목이 root 자신이어야 호출자가 "자기 것"
    # 을 먼저 보여줄 수 있다.
    seen, uniq = set(), []
    for i in ids:
        if i and i not in seen:
            seen.add(i)
            uniq.append(i)
    return uniq, breakdown


# ── 접힌 zone (단일 구역 현장) ─────────────────────────────────────────
#
# site 안에 zone 이 **딱 하나**이고 그 zone 이 site 와 같은 땅·같은 이름·
# 자기만의 사용자 데이터가 없으면, 계층 한 겹은 사용자에게 같은 것을 두 번
# 보여 줄 뿐이다. 데이터 모델(3계층)·상속은 그대로 두고 **표시만** 접는다.
#
# **판정은 이 함수 하나다.** 프론트·MCP·웹 API 는 결과(`collapsed` 플래그)만
# 소비하고 스스로 다시 판정하지 않는다 — 판정이 두 곳이면 어긋난다.
# **애매하면 접지 않는다**(구조를 숨기는 쪽이 위험하다).
COLLAPSE_MIN_OVERLAP = 0.98

# 프론트 `aot-geo-stats.js` 의 isDefaultName 과 같은 목록.
import re as _re
_DEFAULT_SHAPE_NAME_RE = _re.compile(
    r'^(New site|New zone|Site|대지|구역|Zone|새 대지|새 구역)\s*\d*$', _re.I)


def _shape_display_name(shape_row):
    try:
        feat = shape_row.feature if isinstance(shape_row.feature, dict) \
            else _json.loads(shape_row.feature or '{}')
    except Exception:
        return ''
    props = (feat or {}).get('properties') or {}
    return str(props.get('label_name') or props.get('name') or '').strip()


def _zone_has_own_user_data(zone_row):
    """zone 에만 붙은 사용자 데이터 — 사진·대표 항목·감춘 행·설명 등.

    `meta_json` 에 값이 하나라도 있으면 있는 것으로 본다(알려진 키만 보면 새로
    생긴 키를 놓친다 — 애매하면 접지 않는다).
    """
    meta = getattr(zone_row, 'meta_json', None)
    if not meta:
        return False
    if not isinstance(meta, dict):
        return True
    return any(v not in (None, '', [], {}, False) for v in meta.values())


def _overlap_ok(site_g, zone_g, min_ratio=COLLAPSE_MIN_OVERLAP):
    try:
        if site_g is None or zone_g is None:
            return False
        if site_g.geom_type not in ('Polygon', 'MultiPolygon') \
                or zone_g.geom_type not in ('Polygon', 'MultiPolygon'):
            return False
        sa, za = site_g.area, zone_g.area
        if not sa or not za or sa <= 0 or za <= 0:
            return False
        inter = site_g.intersection(zone_g).area
        return (inter / sa) >= min_ratio and (inter / za) >= min_ratio
    except Exception:
        return False


def collapsed_zones_by_site(all_shapes, use_cache=True):
    """{site.id: 접힌 zone 행} — 접힌 site 만 담는다. 접힌 zone 의 id 집합은
    `{z.id for z in result.values()}`.

    조건(모두): site 아래 zone 이 정확히 1개(깊은 자손 포함) · 두 경계의 면적
    겹침이 양방향 `COLLAPSE_MIN_OVERLAP` 이상 · zone 이름이 비었거나 기본
    이름이거나 site 이름과 같음 · zone 에 사용자 데이터 없음.
    """
    all_shapes = list(all_shapes)
    parent_map = build_geo_parent_map(all_shapes, use_cache=use_cache)
    by_id = {s.id: s for s in all_shapes}

    def _site_of(s):
        seen = set()
        pid = parent_map.get(s.id)
        while pid is not None and pid not in seen:
            seen.add(pid)
            p = by_id.get(pid)
            if p is None:
                return None
            if p.type == 'site':
                return p
            pid = parent_map.get(pid)
        return None

    zones_of = {}
    for s in all_shapes:
        if s.type != 'zone':
            continue
        site = _site_of(s)
        if site is not None:
            zones_of.setdefault(site.id, []).append(s)

    # 면적이 거의 같은 zone 은 부모 판정이 뒤집힐 수 있다(zone 이 조금 더 크면
    # site 가 zone 의 자식으로 잡힌다). 그래도 "이 site 의 zone" 으로 센다 —
    # 빠뜨리면 zone 이 둘인 현장이 하나로 보여 접힌다.
    geoms = {}

    def _g(s):
        if s.id not in geoms:
            geoms[s.id] = _parse_geometry(s)
        return geoms[s.id]

    for site in all_shapes:
        if site.type != 'site':
            continue
        have = {z.id for z in zones_of.get(site.id, [])}
        for z in all_shapes:
            if (z.type == 'zone' and z.id not in have
                    and getattr(z, 'geo_id', None) == getattr(site, 'geo_id', None)
                    and _overlap_ok(_g(site), _g(z))):
                zones_of.setdefault(site.id, []).append(z)

    out = {}
    for site_id, zs in zones_of.items():
        if len(zs) != 1:
            continue
        site, zone = by_id[site_id], zs[0]
        if getattr(site, 'geo_id', None) != getattr(zone, 'geo_id', None):
            continue
        zname, sname = _shape_display_name(zone), _shape_display_name(site)
        if zname and not _DEFAULT_SHAPE_NAME_RE.match(zname) and zname != sname:
            continue
        if _zone_has_own_user_data(zone):
            continue
        if not _overlap_ok(_g(site), _g(zone)):
            continue
        out[site_id] = zone
    return out


def collapsed_zone_for_site(site_shape, all_shapes=None, use_cache=True):
    """site 의 접힌 zone 행, 아니면 None. 일괄 처리는 `collapsed_zones_by_site`."""
    if site_shape is None or getattr(site_shape, 'type', None) != 'site':
        return None
    if all_shapes is None:
        from aot.databases.models import GeoShape
        all_shapes = GeoShape.query.all()
    return collapsed_zones_by_site(all_shapes, use_cache=use_cache).get(site_shape.id)


_COLLAPSED_CACHE = {'tag': None, 'map': {}}


def collapsed_zone_site_map():
    """{접힌 zone 의 unique_id: 그 site 의 unique_id} — 표시 계층용 캐시판.

    도형이 바뀌면(추가·삭제·제자리 수정: id 최댓값·updated_at 최댓값·개수) 다시
    계산한다. 실패하면 빈 dict — 못 판정하면 접지 않는다.
    """
    try:
        from sqlalchemy import func
        from aot.aot_flask.extensions import db
        from aot.databases.models import GeoShape
        row = db.session.query(func.max(GeoShape.id), func.max(GeoShape.updated_at),
                               func.count(GeoShape.id)).one()
        tag = (row[0] or 0, row[1], row[2] or 0)
        if _COLLAPSED_CACHE['tag'] == tag:
            return dict(_COLLAPSED_CACHE['map'])
        shapes = GeoShape.query.all()
        res = collapsed_zones_by_site(shapes)
        site_uid = {s.id: s.unique_id for s in shapes}
        out = {z.unique_id: site_uid[sid] for sid, z in res.items()}
        _COLLAPSED_CACHE['tag'], _COLLAPSED_CACHE['map'] = tag, out
        return dict(out)
    except Exception:
        return {}
