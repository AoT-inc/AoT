# coding=utf-8
"""DJI WPML (.kmz) export of a work path. The format is experimental in AoT and
untested on a real controller; these tests pin the file shape and the safety
defaults decided on 2026-12-21 (end: noAction, RC loss: the aircraft's own
lost-signal action, no waypoint actions)."""
import io
import zipfile
from xml.etree import ElementTree as ET

import pytest

from aot.tests.geo.test_field_path import RECT, _plan, _poly
from aot.utils.field_path import adapters, planner

NS = {'kml': adapters.KML_NS, 'wpml': adapters.WPML_NS}
FILES = ('wpmz/template.kml', 'wpmz/waylines.wpml')


@pytest.fixture(scope='module')
def export():
    path = _plan(_poly(RECT), altitude_m=15, speed_mps=4)
    body = adapters.to_wpml_kmz(path)
    zf = zipfile.ZipFile(io.BytesIO(body))
    roots = {name: ET.fromstring(zf.read(name)) for name in FILES}
    return path, body, zf, roots


def _w(el, tag):
    return el.find('wpml:%s' % tag, NS)


def _placemarks(root):
    return root.findall('kml:Document/kml:Folder/kml:Placemark', NS)


def test_registered_as_export_format():
    build, extension, mimetype = adapters.FORMATS['dji_wpml']
    assert build is adapters.to_wpml_kmz
    assert extension == 'kmz'
    assert mimetype == 'application/vnd.google-earth.kmz'


def test_archive_layout(export):
    _path, _body, zf, _roots = export
    assert zf.testzip() is None
    assert sorted(zf.namelist()) == ['wpmz/res/', 'wpmz/template.kml',
                                     'wpmz/waylines.wpml']


def test_both_files_are_wpml_kml(export):
    _path, _body, zf, roots = export
    for name in FILES:
        assert zf.read(name).startswith(b"<?xml version='1.0' encoding='UTF-8'?>")
        root = roots[name]
        assert root.tag == '{%s}kml' % adapters.KML_NS
        assert root.find('kml:Document/wpml:missionConfig', NS) is not None


def test_coordinates_are_lon_lat_and_match_the_path(export):
    path, _body, _zf, roots = export
    expected = planner.waypoints(path)
    for name in FILES:
        got = []
        for pm in _placemarks(roots[name]):
            lon, lat = (float(v) for v in
                        pm.find('kml:Point/kml:coordinates', NS).text.split(','))
            got.append((lon, lat))
        assert len(got) == len(expected)
        for (lon, lat), (elon, elat) in zip(got, expected):
            assert abs(lon - elon) < 1e-7 and abs(lat - elat) < 1e-7
        # Fixture field is at lon 127, lat 35.8: swapped order would fail here.
        assert all(126 < lon < 128 and 35 < lat < 36 for lon, lat in got)


def test_waypoint_index_is_continuous_from_zero(export):
    path, _body, _zf, roots = export
    n = len(planner.waypoints(path))
    assert n >= 4
    for name in FILES:
        idx = [int(_w(pm, 'index').text) for pm in _placemarks(roots[name])]
        assert idx == list(range(n))


def test_safety_defaults(export):
    _path, _body, _zf, roots = export
    for name in FILES:
        cfg = roots[name].find('kml:Document/wpml:missionConfig', NS)
        assert _w(cfg, 'finishAction').text == 'noAction'
        assert _w(cfg, 'exitOnRCLost').text == 'executeLostAction'
        assert _w(cfg, 'executeRCLostAction').text == 'goBack'
        assert _w(cfg, 'flyToWaylineMode').text == 'safely'


@pytest.mark.parametrize('tag', ['actionGroup', 'startActionGroup', 'action',
                                 'actionActuatorFunc', 'payloadParam'])
def test_no_actions_of_any_kind(export, tag):
    _path, _body, _zf, roots = export
    for name in FILES:
        assert roots[name].find('.//wpml:%s' % tag, NS) is None


def test_heights_relative_to_takeoff(export):
    _path, _body, _zf, roots = export
    tpl, way = roots['wpmz/template.kml'], roots['wpmz/waylines.wpml']
    folder = tpl.find('kml:Document/kml:Folder', NS)
    assert _w(_w(folder, 'waylineCoordinateSysParam'), 'heightMode').text \
        == 'relativeToStartPoint'
    assert float(_w(folder, 'globalHeight').text) == 15
    wfolder = way.find('kml:Document/kml:Folder', NS)
    assert _w(wfolder, 'executeHeightMode').text == 'relativeToStartPoint'
    assert {float(_w(pm, 'executeHeight').text) for pm in _placemarks(way)} == {15}
    assert {float(_w(pm, 'waypointSpeed').text) for pm in _placemarks(way)} == {4}


def test_required_mission_config_present(export):
    _path, _body, _zf, roots = export
    required = ['flyToWaylineMode', 'finishAction', 'exitOnRCLost',
                'executeRCLostAction', 'takeOffSecurityHeight',
                'globalTransitionalSpeed']
    for name in FILES:
        cfg = roots[name].find('kml:Document/wpml:missionConfig', NS)
        for tag in required:
            assert _w(cfg, tag) is not None, (name, tag)
        drone, payload = _w(cfg, 'droneInfo'), _w(cfg, 'payloadInfo')
        assert int(_w(drone, 'droneEnumValue').text) == adapters.DJI_DRONE_ENUM_DEFAULT
        assert int(_w(drone, 'droneSubEnumValue').text) == adapters.DJI_DRONE_SUB_ENUM_DEFAULT
        assert int(_w(payload, 'payloadEnumValue').text) == adapters.DJI_PAYLOAD_ENUM_DEFAULT
    way_cfg = roots['wpmz/waylines.wpml'].find('kml:Document/wpml:missionConfig', NS)
    assert float(_w(way_cfg, 'globalRTHHeight').text) == 15
    for name in FILES:
        folder = roots[name].find('kml:Document/kml:Folder', NS)
        assert _w(folder, 'templateId').text == '0'
    way_folder = roots['wpmz/waylines.wpml'].find('kml:Document/kml:Folder', NS)
    assert _w(way_folder, 'waylineId').text == '0'


def test_same_path_same_bytes(export):
    path, body, _zf, _roots = export
    assert adapters.to_wpml_kmz(path) == body
