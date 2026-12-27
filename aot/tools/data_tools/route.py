"""길 찾기 — `find_route`(외부 MCP 의 `find.route`), 경로 즐겨찾기 `find_routes`·`record_route`
(`find.routes`·`record.route`), 지도 위젯에 길 그리기(`screen.act action=route`)의 처리기.

장소 이름들을 차례로 지나는 길의 시간·거리(차·걷기). 지도 길 찾기와 같은 길(`geo_routes.plan`)·같은 키·
같은 하루 한도를 쓴다. 장소는 'lat,lng' → 공유 즐겨찾기 → 주소 검색 순으로 읽고(`geo_routes.resolve_place`),
뜻이 여럿이면 후보를 돌려준다. 선(geometry)은 싣지 않는다.

경로 즐겨찾기는 부른 키 주인(`user_id`, 실행층이 인증에서 넣는다)의 것과 공유된 것만 보인다 — 화면의
`/api/geo/routes` 와 같은 규칙(`geo_saved_routes.py`). AI 는 지우지 못한다(화면에서만).

화면에 그려진 길(사람이 손으로 만든 것도)은 화면이 보고한 상태(`client_state.route`)에서 읽는다. 그 길의
들르는 곳 이름은 좌표 없이 AI 에게 보이고, AI 가 그 이름을 다시 쓰면 화면의 좌표로 읽는다(다시 검색하지 않는다).

`space.py`·`system.py` 가 크기 한도(`check_code_quality_ratchet.py`)에 걸려 여기로 나눴다(`water.py` 와 같다).
"""
import json
import time

#: 화면이 보고한 길을 이 시간(초)이 지나면 읽지 않는다 — 화면은 몇 초마다 다시 보고한다.
_ROUTE_STATE_MAX_AGE_S = 60


def _user_name(user_id):
    """키 주인(User.unique_id) → 사용자 이름(즐겨찾기의 created_by). 사람이 없는 호출은 None."""
    if not user_id:
        return None
    from aot.databases.models import User
    u = User.query.filter(User.unique_id == str(user_id)).first()
    return u.name if u is not None else None


def _error(e):
    out = {"status": "error", "code": e.code, "message": e.message}
    if getattr(e, 'candidates', None):
        out["candidates"] = e.candidates
    return out


def screen_route_raw(row, now=None):
    """화면 행 → 화면이 보고한 길 dict(들르는 곳에 좌표 포함) 또는 None."""
    now = time.time() if now is None else now
    if not row or not row.get('client_state') or now - (row.get('client_at') or 0) > _ROUTE_STATE_MAX_AGE_S:
        return None
    try:
        raw = json.loads(row['client_state']).get('route')
    except (ValueError, AttributeError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get('points'), list):
        return None
    return raw


def route_seen(raw, map_names):
    """get_screen 에 싣는 길 — 지도 이름·들르는 곳 이름·방법·시간·거리. 좌표는 싣지 않는다."""
    if not isinstance(raw, dict):
        return None
    pts = [str((p or {}).get('name') or '')[:60] for p in (raw.get('points') or [])[:10] if isinstance(p, dict)]
    if not pts:
        return None
    out = {'map': map_names.get(str(raw.get('widget_id'))) or None, 'points': pts, 'mode': raw.get('mode') or 'car'}
    try:
        if raw.get('duration_s') is not None:
            out['min'] = max(1, int(round(float(raw['duration_s']) / 60)))
            out['km'] = round(float(raw['distance_m']) / 1000, 1)
    except (TypeError, ValueError, KeyError):
        pass
    if raw.get('state') in ('busy', 'error', 'incomplete'):
        out['state'] = raw['state']
    return {k: v for k, v in out.items() if v is not None}


def resolve_points(raw, shown=None, here_rows=()):
    """AI 가 준 장소들 → [{name, lat, lng}]. 화면에 그려진 길의 이름과 같으면 그 좌표를 먼저 쓴다.
    '여기'·'current location' 은 `here_rows`(화면 행) 가 알려 온 현재 위치다."""
    from aot.aot_flask.geo import geo_routes
    known = {}
    for p in (shown or {}).get('points') or []:
        try:
            known.setdefault(str(p['name']).strip().casefold(),
                             {'name': str(p['name']), 'lat': float(p['lat']), 'lng': float(p['lng'])})
        except (KeyError, TypeError, ValueError):
            continue
    out = []
    for i, item in enumerate(geo_routes._places(raw)):
        hit = known.get(item.strip().casefold()) if isinstance(item, str) else None
        if hit:
            out.append(dict(hit))
            continue
        try:
            p = local_point(item, here_rows) or geo_routes.resolve_place(item)
        except geo_routes.PlaceError as e:
            e.message = 'Place %d: %s' % (i + 1, e.message)
            raise
        out.append({'name': p['name'], 'lat': p['lat'], 'lng': p['lng']})
    return out


def _shared_favorite_named(text):
    from aot.aot_flask.geo import geo_favorites
    t = text.casefold()
    return any((f['name'] or '').strip().casefold() == t
               for f in geo_favorites.search(text, limit=geo_favorites.MAX_FAVORITES, user=None))


def aot_place(text):
    """AoT 의 곳 이름(대지·구역·시설·구획·장치, '3포장 3-1' 같은 계층 이름도) → {name, lat, lng} 또는 None.

    길 찾기가 '3포장' 을 못 읽어 AI 가 구획 목록·주소를 돌아 좌표를 구하고, 화면에 길을 그리려고 그 대지 창을 열었다
    (26-12-17 맥 음성: 제어 카드가 떴다). 이름 해석은 다른 도구와 같은 길(`_resolve_core`)이고 읽기만 한다.
    말 일부를 버리고 맞춘 것(`ignored_terms`)은 쓰지 않는다 — '김제시청' 이 대지 '김제' 가 되면 안 된다.
    같은 이름의 공유 즐겨찾기가 있으면 그것을 쓴다(None). 여러 곳이면 PlaceError(ambiguous)."""
    from aot.aot_flask.geo import geo_routes
    from aot.tools.aot_data_tool_service import AoTDataToolService as S
    from aot.utils.device_tz import resolve_location_coords
    if not isinstance(text, str) or not text.strip() or geo_routes._LATLNG.match(text.strip()):
        return None
    text = text.strip()
    if _shared_favorite_named(text):
        return None
    res = S._resolve_core(text)
    tid, kind, name = res['result'][:3]
    if kind == 'ambiguous':
        cands = S._ambiguous_places(text) or []
        raise geo_routes.PlaceError('ambiguous', "'%s' names several places." % text,
                                    [{'name': c.get('use_name') or c.get('name'), 'address': c.get('where', '')}
                                     for c in cands[:geo_routes._CANDIDATES]])
    if not tid or res.get('ignored_terms'):
        return None
    lat, lng = resolve_location_coords(tid)
    if lat is None or lng is None:
        return None
    return {'name': name or text, 'lat': float(lat), 'lng': float(lng)}


#: '여기' 로 읽는 말 — 화면이 알려 온 현재 위치(기기 위치·보던 지도의 중심·지도에서 고른 곳).
HERE_WORDS = frozenset({'here', 'current location', 'my location', 'current position', 'my position',
                        '여기', '여기서', '여기에서', '이곳', '현재 위치', '현재위치', '내 위치', '지금 위치', '지금 여기'})
HERE_NAME = 'Current location'
#: 화면이 알려 온 현재 위치를 쓰는 기한(측정 뒤) — get_screen 의 `here` 와 같다(`_SCREEN_HERE_MAX_AGE_S`).
_HERE_MAX_AGE_S = 600
#: 출처 우선순위 — 기기 위치가 사람이 고른 곳·보던 지도 중심보다 앞선다.
_HERE_RANK = {'gps': 0, None: 0, 'pick': 1, 'search': 1, 'favorite': 1, 'center': 2}


def is_here(item):
    return isinstance(item, str) and item.strip().casefold() in HERE_WORDS


def here_point(rows, now=None):
    """화면 행들(AI 조작 허용)이 알려 온 현재 위치 중 하나 → {name, lat, lng}. 없으면 PlaceError(no_place).

    위치는 화면이 측정해 브라우저에만 두고 동기화로 알려 온다(저장하지 않는다). 기기 위치를 먼저, 같으면 최근 것."""
    from aot.aot_flask.geo import geo_routes
    now = time.time() if now is None else now
    best = None
    for row in (rows() if callable(rows) else rows) or ():
        if not row or not row.get('ai_allowed') or now - (row.get('client_at') or 0) > _ROUTE_STATE_MAX_AGE_S:
            continue
        try:
            raw = json.loads(row.get('client_state') or '{}').get('here')
            lat, lng = float(raw['lat']), float(raw['lng'])
            age = float(raw.get('age_s') or 0) + max(0.0, now - (row.get('client_at') or now))
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        if not (-90 <= lat <= 90 and -180 <= lng <= 180) or age > _HERE_MAX_AGE_S:
            continue
        key = (_HERE_RANK.get(raw.get('src'), 1), age)
        if best is None or key < best[0]:
            best = (key, {'name': HERE_NAME, 'lat': lat, 'lng': lng})
    if best is None:
        raise geo_routes.PlaceError('no_place', "The current location is not known: no screen shared one in the last "
                                    "10 minutes. Ask the user to tap 'current location' on the map, or name a place.")
    return best[1]


def local_point(item, here_rows=()):
    """'여기' → 현재 위치, AoT 곳 이름 → 그 자리, 아니면 None(즐겨찾기·주소는 geo_routes 가 읽는다)."""
    if is_here(item):
        return here_point(here_rows)
    return aot_place(item)


def _user_screens(user_id):
    from aot.utils import web_presence as wp
    return wp.recent(user_id) if user_id else []


def with_aot_places(raw, here_rows=()):
    """points 의 '여기'·AoT 곳 이름을 좌표 dict 로 바꾼 목록(나머지는 그대로) — 즐겨찾기·주소는 geo_routes 가 읽는다."""
    from aot.aot_flask.geo import geo_routes
    out = []
    for i, item in enumerate(geo_routes._places(raw)):
        try:
            out.append(local_point(item, here_rows) or item)
        except geo_routes.PlaceError as e:
            e.message = 'Place %d: %s' % (i + 1, e.message)
            raise
    return out


def saved_points(raw, user):
    """points 가 경로 즐겨찾기 이름 하나면 그 길(들르는 곳, 방법), 아니면 None — 정확한 이름만(짐작하지 않는다)."""
    from aot.aot_flask.geo import geo_saved_routes as S
    if isinstance(raw, str) and raw.strip()[:1] == '[':
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    items = raw if isinstance(raw, (list, tuple)) else ([raw] if isinstance(raw, str) else [])
    if len(items) != 1 or not isinstance(items[0], str):
        return None
    try:
        row = S.find_one(items[0], user)
    except S.SavedRouteError as e:
        if e.code == 'ambiguous':
            raise
        return None
    return S.to_dict(row)['points'], row.mode


class RouteToolsMixin:

    @classmethod
    def find_route(cls, points=None, mode=None, time=None, user_id=None, **extra):
        """[읽기전용] 차례로 지나는 길의 시간·거리. `time` 은 출발 시각(오프셋 없으면 농장 시계), 비우면 지금."""
        from aot.aot_flask.geo import geo_routes
        try:
            items = geo_routes._places(points)
            rows = lambda: _user_screens(user_id)
            return geo_routes.plan_between(with_aot_places(items, rows), mode=mode, at=time)
        except geo_routes.RouteError as e:
            return _error(e)

    @classmethod
    def find_routes(cls, query=None, limit=None, user_id=None, **extra):
        """[읽기전용] 경로 즐겨찾기 — 공유된 것과 부른 키 주인의 것. 이름·들르는 곳 이름으로 거른다."""
        from aot.aot_flask.geo import geo_saved_routes as S
        rows = S.search(query, limit or 20, user=_user_name(user_id))
        return {"status": "ok", "routes": [S.brief(r) for r in rows]}

    @classmethod
    def record_route(cls, name=None, points=None, mode=None, query=None, screen=None, user_id=None, **extra):
        """[기록 쓰기] 경로 즐겨찾기 담기(points 없으면 화면에 그려진 길) · query 로 고른 것의 이름·길 바꾸기."""
        from aot.aot_flask.geo import geo_routes, geo_saved_routes as S
        user = _user_name(user_id)
        try:
            if query not in (None, ''):
                row = S.find_one(query, user)
                pts = resolve_points(points, None) if points not in (None, '', []) else None
                row = S.update(row.id, user, name=name if name not in (None, '') else None,
                               points=pts, mode=mode if mode not in (None, '') else None)
                return {"status": "ok", "changed": S.brief(row)}
            if points in (None, '', []):
                shown, problem = cls._route_on_screen(user_id, screen)
                if problem:
                    return {"status": "error", "code": "no_route_shown", "message": problem}
                pts, mode = shown['points'], mode or shown.get('mode')
            else:
                pts = resolve_points(points, None)
            row = S.add(name, pts, mode or 'car', created_by=user, shared=True)
            return {"status": "ok", "saved": S.brief(row)}
        except (S.SavedRouteError, geo_routes.RouteError) as e:
            return _error(e)

    @classmethod
    def _route_on_screen(cls, user_id, screen=None):
        """키 주인의 화면 중 길이 그려진 것 하나 → (길, 문제 문장). 여럿이면 고르지 않는다."""
        from aot.utils import web_presence as wp
        if not user_id:
            return None, "This connection is not tied to an AoT user, so no screen can be read. Give points."
        if screen:
            row = wp.resolve_screen(user_id, str(screen).strip())
            if row is None:
                return None, cls._screen_which_error(user_id, str(screen))
            rows = [row]
        else:
            rows = [r for r in wp.recent(user_id) if r.get('ai_allowed')]
        found = [(r, screen_route_raw(r)) for r in rows]
        found = [(r, raw) for r, raw in found if raw and len(raw.get('points') or []) >= 2]
        if not found:
            return None, "No route is shown on the user's screen. Give points (places in order)."
        if len(found) > 1:
            return None, ("Routes are shown on several screens; none was assumed. Pass `screen` as one of: %s."
                          % "; ".join("%s = %s" % (r['browser_key'][:12], r.get('device') or 'browser')
                                      for r, _raw in found[:5]))
        return found[0][1], None

    @classmethod
    def _screen_route_args(cls, target, widget, points, mode):
        """screen_action action=route — 지도 위젯 하나에 길을 그리거나 바꾼다 → (화면 JS 에 넘길 args, 문제 문장).

        points 가 없으면 그 지도에 그려진 길의 들르는 곳을 그대로 쓴다("걸어서로 바꿔 줘").
        경로 즐겨찾기 이름 하나면 그 길이다. 길을 구하는 것(키·하루 한도)은 화면이 지도 길 찾기와 같은 길로 한다."""
        from aot.aot_flask.geo import geo_routes, geo_saved_routes as S
        w, problem = cls._screen_pick_map(target, widget)
        if problem:
            return None, problem
        shown = screen_route_raw(target)
        if shown and str(shown.get('widget_id')) != w.unique_id:
            shown = None
        try:
            if points in (None, '', []):
                if not shown or len(shown.get('points') or []) < 2:
                    return None, "points is required: places in visiting order (no route is shown on that map yet)."
                pts, mode = resolve_points([p.get('name') for p in shown['points']], shown), mode or shown.get('mode')
            else:
                saved = saved_points(points, _user_name(target.get('user_id')))
                if saved:
                    pts, mode = saved[0], mode or saved[1]
                else:
                    pts = resolve_points(points, shown, lambda: [target] + _user_screens(target.get('user_id')))
            mode = S.clean_mode(mode)
        except (S.SavedRouteError, geo_routes.RouteError) as e:
            cand = getattr(e, 'candidates', None)
            return None, e.message + ((" Candidates: %s. Ask the user which one." % "; ".join(
                "%s (%s)" % (c.get('name'), c.get('address') or c.get('id')) for c in cand[:5])) if cand else "")
        names = " → ".join(p['name'] for p in pts)
        return {'widget_id': w.unique_id, 'points': pts, 'mode': mode,
                'describe': "show the %s route %s on map '%s'" % (mode, names, w.name or '')}, None
