# coding=utf-8
"""Work path for an autonomous device inside one plot: preview, download, save.

Nothing is sent to a vehicle. Geometry is read from the plot on every request;
the client only supplies parameters and the exclusions drawn for this job.
Saving re-plans on the server, so a saved path is always the planner's answer
for the stored inputs. Planner: `aot/utils/field_path/`; storage:
`aot/aot_flask/geo/field_path_store.py`.
"""
import io

from flask import jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from aot.aot_flask.routes_geo import blueprint
from aot.aot_flask.geo import field_path_store
from aot.aot_flask.routes_geo_plot import _require_edit
from aot.aot_flask.utils import utils_general
from aot.databases.models import GeoPlot
from aot.space import plot_context
from aot.utils.field_path import adapters, planner

# Parameters plus a handful of hand-drawn polygons; far below this in practice.
MAX_BODY_BYTES = 256 * 1024


def _body():
    """-> (json dict, None) or (None, error response). Size is checked before parsing."""
    if (request.content_length or 0) > MAX_BODY_BYTES:
        return None, (jsonify({'ok': False, 'code': 'too_complex'}), 413)
    data = request.get_json(silent=True)
    return (data if isinstance(data, dict) else {}), None


def _plot_and_geometry(plot_uuid):
    """-> (row, geometry, None) or (row|None, None, error response)."""
    row = GeoPlot.query.filter_by(unique_id=plot_uuid).first()
    if row is None:
        return None, None, (jsonify({'ok': False, 'code': 'not_found'}), 404)
    # A facility plot resolves to the whole facility envelope. Flying a path
    # over that would be planning over a building.
    if not row.has_own_geometry():
        return row, None, (jsonify({'ok': False, 'code': 'no_own_geometry'}), 400)
    return row, plot_context.geometry_of(row), None


def _plan(geometry, data):
    """-> (path, None) or (None, error response)."""
    raw_params = data.get('params')
    exclusions = data.get('exclusions') or []
    if not isinstance(raw_params, dict) or not isinstance(exclusions, list):
        return None, (jsonify({'ok': False, 'code': 'bad_request'}), 400)
    try:
        params = planner.parse_params(raw_params)
    except planner.ParamError as exc:
        return None, (jsonify({'ok': False, 'code': 'bad_param',
                               'field': exc.field}), 400)
    return planner.plan_coverage(geometry, params, exclusions), None


@blueprint.route('/plots/<string:plot_uuid>/work-path')
@login_required
def page_plot_work_path(plot_uuid):
    if not utils_general.user_has_permission('edit_plots'):
        return redirect(url_for('routes_geo.page_plots'))
    row = GeoPlot.query.filter_by(unique_id=plot_uuid).first()
    if row is None:
        return redirect(url_for('routes_geo.page_plots'))
    geometry = plot_context.geometry_of(row) if row.has_own_geometry() else None
    return render_template(
        'pages/geo/field_path.html',
        active_page='plots', needs_map=True,
        plot_uuid=row.unique_id, plot_name=row.name or row.subject,
        plot_geometry=geometry)


@blueprint.route('/api/geo/plot/<string:plot_uuid>/work-path', methods=['POST'])
@login_required
def api_plot_work_path(plot_uuid):
    denied = _require_edit()
    if denied:
        return denied
    _row, geometry, error = _plot_and_geometry(plot_uuid)
    if error:
        return error
    data, error = _body()
    if error:
        return error
    path, error = _plan(geometry, data)
    if error:
        return error
    # The outline goes back with the path: the plot may have been redrawn since
    # the page was opened, and the path must be shown over what it was planned in.
    return jsonify({'ok': True, 'path': path, 'geometry': geometry})


@blueprint.route('/api/geo/plot/<string:plot_uuid>/work-path/export',
                 methods=['POST'])
@login_required
def api_plot_work_path_export(plot_uuid):
    denied = _require_edit()
    if denied:
        return denied
    row, geometry, error = _plot_and_geometry(plot_uuid)
    if error:
        return error
    data, error = _body()
    if error:
        return error
    fmt = adapters.FORMATS.get(str(data.get('format')))
    if fmt is None:
        return jsonify({'ok': False, 'code': 'bad_request'}), 400
    # The file must match what was previewed: a plot redrawn since then would
    # otherwise produce a path nobody has looked at.
    if data.get('geometry_hash') != planner.geometry_hash(geometry):
        return jsonify({'ok': False, 'code': 'stale'}), 409
    path, error = _plan(geometry, data)
    if error:
        return error
    build, extension, mimetype = fmt
    try:
        body = build(path)
    except adapters.ExportError as exc:
        return jsonify({'ok': False, 'code': exc.code}), 400
    return send_file(io.BytesIO(body), mimetype=mimetype, as_attachment=True,
                     download_name='work-path-%s.%s' % (row.id, extension))


def _user_name():
    try:
        return getattr(current_user, 'name', None) or None
    except Exception:
        return None


@blueprint.route('/api/geo/plot/<string:plot_uuid>/work-paths')
@login_required
def api_plot_work_paths(plot_uuid):
    denied = _require_edit()
    if denied:
        return denied
    row = field_path_store.plot_row(plot_uuid)
    if row is None:
        return jsonify({'ok': False, 'code': 'not_found'}), 404
    return jsonify({'ok': True, 'items': field_path_store.list_for_plot(row)})


@blueprint.route('/api/geo/plot/<string:plot_uuid>/work-paths', methods=['POST'])
@login_required
def api_plot_work_path_save(plot_uuid):
    """Save the inputs on screen under a name; `uuid` in the body overwrites."""
    denied = _require_edit()
    if denied:
        return denied
    row, geometry, error = _plot_and_geometry(plot_uuid)
    if error:
        return error
    data, error = _body()
    if error:
        return error
    path, error = _plan(geometry, data)
    if error:
        return error
    item, code = field_path_store.save(
        row, geometry, data.get('name'), data.get('params'),
        data.get('exclusions') or [], path,
        path_uuid=data.get('uuid') or None, user=_user_name())
    if code:
        return jsonify({'ok': False, 'code': code}), 404 if code == 'not_found' else 400
    return jsonify({'ok': True, 'item': item})


@blueprint.route('/api/geo/work-path/<string:path_uuid>', methods=['DELETE'])
@login_required
def api_work_path_delete(path_uuid):
    # 경로에 구획 id 가 없으니 저장된 경로의 구획으로 그룹 스코프를 본다 — 다른
    # 작업 경로 라우트(`<plot_uuid>` 가 경로에 있는 것)와 같은 판정이다.
    denied = _require_edit(field_path_store.plot_uuid_of(path_uuid))
    if denied:
        return denied
    if not field_path_store.delete(path_uuid):
        return jsonify({'ok': False, 'code': 'not_found'}), 404
    return jsonify({'ok': True})


@blueprint.route('/api/geo/work-paths')
@login_required
def api_map_work_paths():
    """Saved paths of the plots active on one map (dashboard map widget).

    Same read rule as `/api/geo/plots`, which the widget already uses to draw
    those plots: whoever sees a plot on the map sees its saved paths.
    """
    map_uuid = request.args.get('map_uuid') or None
    if not map_uuid:
        return jsonify({'ok': False, 'code': 'bad_request'}), 400
    return jsonify({'ok': True,
                    'items': field_path_store.list_for_map(map_uuid)})
