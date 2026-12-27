# coding=utf-8
"""Work path endpoints: geometry source, permission, stale-preview refusal."""
import json
import types
from unittest import mock

import pytest
from flask import Flask

from aot.aot_flask import routes_geo_field_path as routes
from aot.utils.field_path import planner

GEOM = {'type': 'Polygon', 'coordinates': [[
    [127.0, 35.8], [127.0011, 35.8], [127.0011, 35.80055], [127.0, 35.80055],
    [127.0, 35.8]]]}
PARAMS = {'work_width_m': 6, 'margin_m': 3, 'altitude_m': 15}


def _row(own=True):
    return types.SimpleNamespace(
        id=7, unique_id='p1', has_own_geometry=lambda: own,
        feature={'geometry': GEOM} if own else None,
        facility_uuid=None if own else 'f1')


def _call(view, body, row=None, denied=None):
    app = Flask(__name__)
    query = mock.Mock()
    query.filter_by.return_value.first.return_value = row
    with app.test_request_context(method='POST', json=body), \
            mock.patch.object(routes, 'GeoPlot', mock.Mock(query=query)), \
            mock.patch.object(routes, '_require_edit', lambda: denied):
        out = view.__wrapped__('p1')
        resp = app.make_response(out)
        resp.direct_passthrough = False
        resp.get_data()
        return resp


def _export(**kw):
    body = {'params': PARAMS, 'format': 'qgc_plan',
            'geometry_hash': planner.geometry_hash(GEOM)}
    body.update(kw)
    return _call(routes.api_plot_work_path_export, body, row=_row())


def test_preview():
    resp = _call(routes.api_plot_work_path, {'params': PARAMS}, row=_row())
    assert resp.status_code == 200
    assert resp.get_json()['path']['stats']['swaths'] > 3
    assert resp.get_json()['geometry'] == GEOM


@pytest.mark.parametrize('view', [routes.api_plot_work_path,
                                  routes.api_plot_work_path_export])
def test_oversized_body_is_refused(view):
    resp = _call(view, {'params': PARAMS, 'pad': 'x' * routes.MAX_BODY_BYTES},
                 row=_row())
    assert resp.status_code == 413


def test_permission_is_checked_first():
    resp = _call(routes.api_plot_work_path, {'params': PARAMS},
                 row=_row(), denied=({'ok': False}, 403))
    assert resp.status_code == 403


def test_unknown_plot():
    resp = _call(routes.api_plot_work_path, {'params': PARAMS}, row=None)
    assert resp.status_code == 404


def test_facility_plot_is_refused():
    resp = _call(routes.api_plot_work_path, {'params': PARAMS},
                 row=_row(own=False))
    assert resp.get_json()['code'] == 'no_own_geometry'


def test_bad_param_names_the_field():
    resp = _call(routes.api_plot_work_path,
                 {'params': {'work_width_m': 6, 'margin_m': 0}}, row=_row())
    assert resp.get_json() == {'ok': False, 'code': 'bad_param', 'field': 'margin_m'}


@pytest.mark.parametrize('body', [{}, {'params': []},
                                  {'params': PARAMS, 'exclusions': 'x'}])
def test_malformed_body(body):
    resp = _call(routes.api_plot_work_path, body, row=_row())
    assert resp.status_code == 400


def test_export_qgc():
    resp = _export()
    assert resp.status_code == 200
    assert 'work-path-7.plan' in resp.headers['Content-Disposition']
    items = json.loads(resp.get_data())['mission']['items']
    assert [i['command'] for i in items[:2]] == [178, 16]


def test_export_dji_wpml():
    resp = _export(format='dji_wpml')
    assert resp.status_code == 200
    assert 'work-path-7.kmz' in resp.headers['Content-Disposition']
    assert resp.mimetype == 'application/vnd.google-earth.kmz'
    import io
    import zipfile
    names = zipfile.ZipFile(io.BytesIO(resp.get_data())).namelist()
    assert 'wpmz/waylines.wpml' in names and 'wpmz/template.kml' in names


def test_export_refuses_a_stale_preview():
    resp = _export(geometry_hash='0' * 16)
    assert resp.status_code == 409


def test_export_without_altitude():
    resp = _export(params={'work_width_m': 6})
    assert resp.get_json()['code'] == 'no_altitude'


def test_export_unknown_format():
    assert _export(format='exe').status_code == 400
