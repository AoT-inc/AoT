# coding=utf-8
"""Statistics ingest v2: basic.areas (geohash-5 cell per qualifying site)."""
import json
import os
import re
import unittest

import jsonschema
import pytest
from flask import Flask

from aot import config
from aot.aot_flask.extensions import db
from aot.databases.models import GeoBinding, GeoMap, GeoShape, Input, Output
from aot.utils import stats, stats_areas

_FIX = os.path.join(os.path.dirname(__file__), 'fixtures')
SCHEMA = json.load(open(os.path.join(_FIX, 'aot.stats.ingest.v2.schema.json')))
EXAMPLE = json.load(open(os.path.join(_FIX, 'example.ingest.v2.json')))


def _poly(lng, lat, d=0.001):
    ring = [[lng, lat], [lng, lat + d], [lng + d, lat + d], [lng + d, lat], [lng, lat]]
    return {'type': 'Feature', 'geometry': {'type': 'Polygon', 'coordinates': [ring]}, 'properties': {}}


def _point(lng, lat):
    return {'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': [lng, lat]}, 'properties': {}}


def test_geohash_known_values():
    assert stats_areas.geohash_encode(37.5665, 126.9780) == 'wydm9'
    assert stats_areas.geohash_encode(0, 0) == 's0000'
    with pytest.raises(ValueError):
        stats_areas.geohash_encode(91, 0)


def test_example_validates_against_schema():
    jsonschema.validate(EXAMPLE, SCHEMA)


def test_build_areas_caps_and_shape():
    cells = ['wydm9'] * 3 + ['wy67v']
    # 25 more distinct cells, one site each
    alpha = '0123456789bcdefghjkmnpqrstuvwxyz'
    cells += ['s000' + c for c in alpha[:25]]
    areas = stats_areas.build_areas(cells)
    assert len(areas) == 20
    assert areas[0] == {'cell': 'wydm9', 'sites': 3}
    assert len({a['cell'] for a in areas}) == 20
    assert all(len(a['cell']) == 5 and 1 <= a['sites'] <= 1000 for a in areas)
    assert stats_areas.build_areas(['bad', 'WYDM9', 'wydm']) == []
    assert stats_areas.build_areas(['wydm9'] * 2000)[0]['sites'] == 1000


class _DbCase(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite://'
        self.app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        GeoMap(unique_id='m1', name='map', category='design').save()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def site(self, uid, lng, lat, with_input=True, output=False):
        GeoShape(unique_id=uid, geo_id='m1', type='site', feature=_poly(lng, lat)).save()
        if with_input or output:
            dev = 'dev-' + uid
            GeoShape(unique_id='mk-' + uid, geo_id='m1', type='aot_device',
                     feature=_point(lng + 0.0005, lat + 0.0005)).save()
            GeoBinding(spatial_kind='shape', spatial_id='mk-' + uid, role='position',
                       device_kind='output' if output else 'input', device_id=dev).save()
            (Output if output else Input)(unique_id=dev).save()


class TestSiteCells(_DbCase):

    def test_site_with_and_without_device(self):
        self.site('a', 126.978, 37.5665)
        self.site('empty', 127.5, 36.0, with_input=False)
        self.assertEqual(stats_areas.site_cells(), ['wydm9'])

    def test_output_qualifies_and_same_cell_merges(self):
        self.site('a', 126.978, 37.5665)
        self.site('b', 126.979, 37.5670, with_input=False, output=True)
        areas = stats_areas.load_areas()
        self.assertEqual(areas, [{'cell': 'wydm9', 'sites': 2}])

    def test_zone_not_counted_and_nested_site_not_top_level(self):
        self.site('outer', 126.978, 37.5665)
        GeoShape(unique_id='inner', geo_id='m1', type='site', feature=_poly(126.9783, 37.5668, 0.0002)).save()
        GeoShape(unique_id='z', geo_id='m1', type='zone', feature=_poly(126.9782, 37.5667, 0.0003)).save()
        self.assertEqual(stats_areas.site_cells(), ['wydm9'])


class TestPayload(_DbCase):
    RAW = {'stats_opt_out': False, 'stats_detail_opt_in': False, 'stats_areas': True,
           'timezone': 'Asia/Seoul', 'alembic': 'p7_15_misc_stats_areas_20261201',
           'counts': {'inputs': {'total': 1, 'active': 1}, 'outputs': {'total': 0},
                      'pids': {'total': 0, 'active': 0}, 'conditionals': {'total': 0, 'active': 0},
                      'triggers': {'total': 0, 'active': 0}, 'functions': {'total': 0, 'active': 0}}}

    def payload(self, monkeypatch, tmp_path, **over):
        raw = dict(self.RAW, **over)
        monkeypatch.setattr(config, 'ID_FILE', str(tmp_path / 'id'))
        monkeypatch.setattr(stats, 'ID_FILE', str(tmp_path / 'id'))
        monkeypatch.setattr(stats, '_read_db', lambda d: dict(raw))
        return stats.build_payload(False, persist_id=True)

    def test_areas_in_payload_and_schema(self):
        pass

    def run_case(self, monkeypatch, tmp_path):
        self.site('a', 126.978, 37.5665)
        p = self.payload(monkeypatch, tmp_path)
        assert p['v'] == 2
        assert p['basic']['areas'] == [{'cell': 'wydm9', 'sites': 1}]
        jsonschema.validate(p, SCHEMA)
        text = json.dumps(p)
        assert not re.search(r'\d+\.\d{3,}', text.replace('uptime', ''))  # no raw coordinates
        assert '126.9' not in text and '37.56' not in text
        assert all(len(a['cell']) == 5 for a in p['basic']['areas'])
        # switch off -> no areas, still valid
        p = self.payload(monkeypatch, tmp_path, stats_areas=False)
        assert 'areas' not in p['basic']
        jsonschema.validate(p, SCHEMA)
        # no qualifying site -> absent
        GeoShape.query.delete()
        db.session.commit()
        assert 'areas' not in self.payload(monkeypatch, tmp_path)['basic']


@pytest.fixture
def pc(request):
    case = TestPayload('run_case')
    case.setUp()
    yield case
    case.tearDown()


def test_payload_cases(pc, monkeypatch, tmp_path):
    pc.run_case(monkeypatch, tmp_path)


def test_no_app_context_gives_no_areas():
    assert stats._areas() == []
