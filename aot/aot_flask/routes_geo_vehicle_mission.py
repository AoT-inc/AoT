# coding=utf-8
"""Upload a saved work path to a MAVLink vehicle as a mission (stage 3).

Two calls, one route. `dry_run` re-plans the saved path, checks the vehicle and returns what
would be sent plus a short-lived token; the second call carries the token and sends. Nothing
here arms, starts, or changes the mode of the vehicle: the operator starts the mission from
their own ground station. The work is in `aot/utils/field_path/mission_upload.py`, shared with
the device panel action; this file only checks who may ask.

Who may: `edit_plots` and group scope of the path's plot (same gate as the other work path
routes), plus `edit_controllers`; the vehicle's own group scope is checked in the service.
"""
from flask import jsonify, request
from flask_login import login_required

from aot.aot_flask.routes_geo import blueprint
from aot.aot_flask.routes_geo_plot import _require_edit
from aot.aot_flask.utils import utils_general
from aot.databases.models import GeoFieldPath
from aot.utils.field_path import mission_upload


@blueprint.route('/api/geo/work-path/<string:path_uuid>/upload', methods=['POST'])
@login_required
def api_work_path_upload(path_uuid):
    item = GeoFieldPath.query.filter_by(unique_id=path_uuid).first()
    denied = _require_edit(item.plot_uuid if item is not None else None)
    if denied:
        return denied
    if not utils_general.user_has_permission('edit_controllers'):
        return jsonify({'ok': False, 'message': 'Permission Denied'}), 403
    if item is None:
        body, status = mission_upload.failure('not_found')
        return jsonify(body), status

    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    body, status = mission_upload.upload(
        item, data.get('input_uuid'), dry_run=bool(data.get('dry_run')),
        token=data.get('token'))
    return jsonify(body), status
