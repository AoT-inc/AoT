# coding=utf-8
"""Saved work paths (`GeoFieldPath`): save, list, delete, map listing.

The planner stays pure (`aot/utils/field_path/`); this module is the only place
that reads or writes the table. A saved path is "stale" when the plot outline no
longer matches the fingerprint taken at save time; nothing here rewrites stale
rows, the person re-saves after looking at the new path.
"""
from aot.aot_flask.extensions import db
from aot.databases.models import GeoFieldPath, GeoPlot
from aot.space import plot_context
from aot.utils.field_path import planner
from aot.utils.timekit import iso_utc, utc_now

MAX_NAME = 128
# Per plot. Each row carries a path snapshot; an unbounded list would make the
# map widget payload grow without anyone noticing.
MAX_PER_PLOT = 50
# ~1 cm; keeps the stored snapshot small without changing what is drawn.
_DIGITS = 7


def _current_hash(row):
    """Outline fingerprint of a plot, or None when it has no own geometry."""
    if row is None or not row.has_own_geometry():
        return None
    return planner.geometry_hash(plot_context.geometry_of(row))


def snapshot(path):
    """What the widget draws: the lines and the summary numbers, nothing else."""
    return {
        'segments': [
            {'kind': seg['kind'],
             'line': [[round(p[0], _DIGITS), round(p[1], _DIGITS)]
                      for p in seg['line']]}
            for seg in path.get('segments') or []],
        'stats': path.get('stats') or {},
    }


def to_dict(item, current_hash, with_path=False):
    out = {
        'uuid': item.unique_id,
        'plot_uuid': item.plot_uuid,
        'name': item.name,
        'params': item.params,
        'exclusions': item.exclusions or [],
        'stale': current_hash is None or item.geometry_hash != current_hash,
        'updated_at': iso_utc(item.updated_at) if item.updated_at else None,
    }
    if with_path:
        out['path'] = item.path
    return out


def list_for_plot(row):
    current = _current_hash(row)
    items = (GeoFieldPath.query.filter_by(plot_uuid=row.unique_id)
             .order_by(GeoFieldPath.name, GeoFieldPath.id).all())
    return [to_dict(i, current) for i in items]


def save(row, geometry, name, raw_params, exclusions, path, path_uuid=None,
         user=None):
    """Create or overwrite one saved path -> (dict, error code).

    `path` must be the planner's answer for exactly these inputs over the
    plot's current `geometry`: the caller plans, this only stores.
    """
    name = (name or '').strip()
    if not name or len(name) > MAX_NAME:
        return None, 'bad_name'
    if planner.is_blocked(path):
        return None, 'blocked'
    if path_uuid:
        item = GeoFieldPath.query.filter_by(unique_id=path_uuid).first()
        # Another plot's path is "not found" from here, not a move.
        if item is None or item.plot_uuid != row.unique_id:
            return None, 'not_found'
    else:
        count = GeoFieldPath.query.filter_by(plot_uuid=row.unique_id).count()
        if count >= MAX_PER_PLOT:
            return None, 'too_many'
        item = GeoFieldPath(plot_uuid=row.unique_id, created_at=utc_now())
        db.session.add(item)
    item.name = name
    item.params = raw_params
    item.exclusions = exclusions
    item.geometry_hash = planner.geometry_hash(geometry)
    item.path = snapshot(path)
    item.updated_at = utc_now()
    item.updated_by = user
    db.session.commit()
    return to_dict(item, item.geometry_hash), None


def plot_uuid_of(path_uuid):
    """저장된 경로가 속한 구획 uuid. 없으면 None."""
    item = GeoFieldPath.query.filter_by(unique_id=path_uuid).first()
    return item.plot_uuid if item is not None else None


def delete(path_uuid):
    """-> True when a row was removed."""
    item = GeoFieldPath.query.filter_by(unique_id=path_uuid).first()
    if item is None:
        return False
    db.session.delete(item)
    db.session.commit()
    return True


def delete_for_plot(plot_uuid):
    """Remove a plot's saved paths inside the caller's transaction (no commit)."""
    return GeoFieldPath.query.filter_by(plot_uuid=plot_uuid).delete(
        synchronize_session=False)


def _altitude(params):
    """Saved flight height in metres, or None (params are stored as typed)."""
    try:
        value = float((params or {}).get('altitude_m'))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def list_for_map(map_uuid):
    """Saved paths of the plots active on a map, with snapshots (map widget)."""
    plots = {p.unique_id: p for p in plot_context.active_plots(map_uuid)}
    if not plots:
        return []
    items = (GeoFieldPath.query
             .filter(GeoFieldPath.plot_uuid.in_(list(plots)))
             .order_by(GeoFieldPath.name, GeoFieldPath.id).all())
    hashes = {}
    out = []
    for item in items:
        plot = plots[item.plot_uuid]
        if item.plot_uuid not in hashes:
            hashes[item.plot_uuid] = _current_hash(plot)
        entry = to_dict(item, hashes[item.plot_uuid], with_path=True)
        # The widget floats the path at its flight height (None: on the ground).
        entry['altitude_m'] = _altitude(entry.pop('params'))
        entry.pop('exclusions')
        entry['plot_name'] = plot.name or plot.subject
        out.append(entry)
    return out


def plot_row(plot_uuid):
    return GeoPlot.query.filter_by(unique_id=plot_uuid).first()
