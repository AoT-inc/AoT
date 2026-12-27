# coding=utf-8
"""지도 경로 즐겨찾기 — 담기·이름·공유·지우기·목록 (표: `geo_saved_route`).

길 찾기 카드(`static/js/geo/aot-map-route.js`)가 `/api/geo/routes` 로 부르고, 외부 MCP 는 `find.routes`(읽기)·
`record.route`(담기·이름 바꾸기)로 쓴다. 지우기는 화면에서만 한다(AI 에게 지우기를 주지 않는다, 사용자 결정 2026-12-17).

담는 것은 들르는 곳(이름·좌표)과 이동 방법뿐이다 — 선은 꺼낼 때 다시 구한다. 보이는 범위·고칠 수 있는 사람은
장소 즐겨찾기(`geo_favorites.py`)와 같다: 공유된 것은 모두 보고 고치고, 개인용은 담은 사람만, 공유 여부는 담은 사람만 바꾼다.
"""
import json
import math

from aot.aot_flask.extensions import db
from aot.databases.models import GeoSavedRoute

MAX_ROUTES = 100
MAX_POINTS = 10           # geo_routes.MAX_PLACES 와 같다
NAME_MAX = 80
POINT_NAME_MAX = 120
MODES = ('car', 'walk')


class SavedRouteError(Exception):
    def __init__(self, code, message, status=400, candidates=None):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status
        self.candidates = candidates or []


def _points_of(row):
    try:
        pts = json.loads(row.points or '[]')
    except ValueError:
        return []
    return pts if isinstance(pts, list) else []


def to_dict(row, user=None):
    return {'id': row.id, 'name': row.name, 'mode': row.mode or 'car', 'points': _points_of(row),
            'created_by': row.created_by or '', 'shared': bool(row.shared),
            'mine': user is not None and row.created_by == user}


def brief(row):
    """AI 에게 주는 한 줄 — 이름·이동 방법·들르는 곳 이름(좌표·담은 사람은 싣지 않는다)."""
    return {'id': row.id, 'name': row.name, 'mode': row.mode or 'car',
            'points': [p.get('name') for p in _points_of(row)], 'shared': bool(row.shared)}


def _visible(user):
    rows = GeoSavedRoute.query.order_by(GeoSavedRoute.sort_order, GeoSavedRoute.id).all()
    return [r for r in rows if r.shared or (user is not None and r.created_by == user)]


def listing(user=None):
    return [to_dict(r, user) for r in _visible(user)]


def search(query='', limit=20, user=None):
    """이름·들르는 곳 이름에 글자가 든 것(대소문자 무시)."""
    q = str(query or '').strip().casefold()
    out = []
    for r in _visible(user):
        names = [r.name or ''] + [str(p.get('name') or '') for p in _points_of(r)]
        if not q or any(q in n.casefold() for n in names):
            out.append(r)
    try:
        limit = max(1, int(limit))
    except (TypeError, ValueError):
        limit = 20
    return out[:limit]


def find_one(ref, user=None):
    """id 또는 정확한 이름(대소문자 무시) → 행 하나. 없으면 not_found, 같은 이름이 여럿이면 ambiguous."""
    rows = _visible(user)
    text = str(ref or '').strip()
    if not text:
        raise SavedRouteError('bad_input', 'Which saved route? Give its name or id.')
    if text.isdigit():
        hit = [r for r in rows if r.id == int(text)]
        if hit:
            return hit[0]
    hit = [r for r in rows if (r.name or '').strip().casefold() == text.casefold()]
    if len(hit) == 1:
        return hit[0]
    if len(hit) > 1:
        raise SavedRouteError('ambiguous', "Several saved routes are named '%s'." % text, 409,
                              [{'id': r.id, 'name': r.name} for r in hit])
    raise SavedRouteError('not_found', "No saved route '%s'." % text, 404)


def clean_points(raw):
    """[{name, lat, lng}, ...] → 검사한 목록. 2~10곳, 좌표는 범위 안의 수."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if not isinstance(raw, (list, tuple)) or len(raw) < 2:
        raise SavedRouteError('bad_points', 'A route needs at least two places.')
    if len(raw) > MAX_POINTS:
        raise SavedRouteError('bad_points', 'At most %d places in one route.' % MAX_POINTS)
    out = []
    for p in raw:
        try:
            lat, lng = float(p['lat']), float(p['lng'])
        except (KeyError, TypeError, ValueError):
            raise SavedRouteError('bad_points', 'Each place needs numeric lat and lng.') from None
        if not (math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180):
            raise SavedRouteError('bad_points', 'lat/lng out of range')
        name = str(p.get('name') or p.get('label') or '').strip()[:POINT_NAME_MAX] or '%.5f, %.5f' % (lat, lng)
        out.append({'name': name, 'lat': round(lat, 6), 'lng': round(lng, 6)})
    return out


def clean_mode(mode):
    m = str(mode or 'car').strip().lower()
    m = {'drive': 'car', 'driving': 'car', 'walking': 'walk', 'foot': 'walk'}.get(m, m)
    if m not in MODES:
        raise SavedRouteError('bad_mode', "mode must be 'car' or 'walk'")
    return m


def _clean_name(name):
    clean = str(name or '').strip()[:NAME_MAX]
    if not clean:
        raise SavedRouteError('bad_name', 'name must not be empty')
    return clean


def _name_taken(name, user, except_id=None):
    return any(r.id != except_id and (r.name or '').strip().casefold() == name.casefold() for r in _visible(user))


def add(name, points, mode='car', created_by=None, shared=True):
    name = _clean_name(name)
    pts, mode = clean_points(points), clean_mode(mode)
    if _name_taken(name, created_by):
        raise SavedRouteError('duplicate_name', "A saved route named '%s' already exists." % name, 409)
    if GeoSavedRoute.query.count() >= MAX_ROUTES:
        raise SavedRouteError('limit', 'Too many saved routes (max %d).' % MAX_ROUTES, 409)
    last = db.session.query(db.func.max(GeoSavedRoute.sort_order)).scalar()
    row = GeoSavedRoute(name=name, points=json.dumps(pts, ensure_ascii=False), mode=mode,
                        created_by=created_by, shared=bool(shared),
                        sort_order=(last if last is not None else 0.0) + 1.0)
    db.session.add(row)
    db.session.commit()
    return row


def _editable(route_id, user):
    row = GeoSavedRoute.query.filter_by(id=route_id).first()
    if row is None or not (row.shared or row.created_by == user):
        raise SavedRouteError('not_found', 'Saved route not found', 404)
    return row


def update(route_id, user, name=None, points=None, mode=None, shared=None):
    """이름·들르는 곳·이동 방법·공유 여부를 고친다. 공유 여부는 담은 사람만 바꾼다."""
    row = _editable(route_id, user)
    if name is not None:
        clean = _clean_name(name)
        if _name_taken(clean, user, except_id=row.id):
            raise SavedRouteError('duplicate_name', "A saved route named '%s' already exists." % clean, 409)
        row.name = clean
    if points is not None:
        row.points = json.dumps(clean_points(points), ensure_ascii=False)
    if mode is not None:
        row.mode = clean_mode(mode)
    if shared is not None:
        if row.created_by != user:
            raise SavedRouteError('forbidden', 'Only the owner can change sharing', 403)
        row.shared = bool(shared)
    db.session.commit()
    return row


def remove(route_id, user=None):
    row = _editable(route_id, user)
    db.session.delete(row)
    db.session.commit()
