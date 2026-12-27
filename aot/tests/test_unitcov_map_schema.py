# coding=utf-8
"""`aot/aot_flask/geo/map_schema.py` — 옛 Leaflet 지도 내보내기(v1) → v2 변환.

`flask geo` 가져오기(cli_geo)가 이 변환을 거친다. 규칙이 틀리면 가져온 지도에서 장치 마커가 사라지거나
동적으로 다시 만들어질 연결선이 두 벌이 된다.
"""
from datetime import datetime

import pytest

from aot.aot_flask.geo.map_schema import CURRENT_VERSION, MapSchemaMigration as M
from aot.databases.geo_marker_kinds import MARKER_TYPE


def _f(**props):
    return {'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': [127.0, 37.0]},
            'properties': props}


def _fc(*features, **extra):
    d = {'type': 'FeatureCollection', 'features': list(features)}
    d.update(extra)
    return d


class TestDetectVersion:
    @pytest.mark.parametrize('data,expected', [
        (None, 0), ({}, 0), ([], 0), ('x', 0),
        ({'features': []}, 1),
        ({'schema_version': 2}, 2),
        ({'schema_version': '2'}, 2),
        ({'schema_version': 'v2'}, 1),
        ({'schema_version': 3}, 3),
    ])
    def test_versions(self, data, expected):
        assert M.detect_version(data) == expected

    def test_needs_migration(self):
        assert M.needs_migration({'features': []}) is True
        assert M.needs_migration({'schema_version': CURRENT_VERSION}) is False


class TestMigrateV1:
    def test_current_version_is_returned_untouched(self):
        data = _fc(_f(aot_type='device'), schema_version=2)
        r = M.migrate(data)
        assert r.migrated is False and r.data is data
        assert (r.from_version, r.to_version) == (2, 2)
        assert r.report == []

    def test_newer_version_is_not_downgraded(self):
        data = {'schema_version': 5, 'features': []}
        r = M.migrate(data)
        assert r.migrated is False and r.to_version == 5

    def test_drops_no_save_and_connection_features(self):
        r = M.migrate(_fc(_f(no_save=True, aot_type='label_dynamic'),
                          _f(aot_type='connection'),
                          _f(aot_type='zone', label_name='A')))
        assert [f['properties']['aot_type'] for f in r.data['features']] == ['zone']
        assert any('no_save' in line for line in r.report)
        assert any('connection' in line for line in r.report)

    def test_device_renamed_and_device_id_copied_to_unique_id(self):
        r = M.migrate(_fc(_f(aot_type='device', device_id='dev-1'),
                          _f(aot_type='device', device_id='dev-2', unique_id='keep')))
        p1, p2 = (f['properties'] for f in r.data['features'])
        assert p1['aot_type'] == MARKER_TYPE and p1['unique_id'] == 'dev-1'
        assert p2['unique_id'] == 'keep'
        assert "Renamed 2 'device' → 'aot_device'" in r.report

    def test_integer_parent_id_removed_but_string_kept(self):
        r = M.migrate(_fc(_f(aot_type='zone', parent_id=3, label_name='z'),
                          _f(aot_type='zone', parent_id='uuid-p', label_name='y')))
        p1, p2 = (f['properties'] for f in r.data['features'])
        assert 'parent_id' not in p1
        assert p2['parent_id'] == 'uuid-p'

    @pytest.mark.parametrize('kind', ['site', 'zone', 'facility'])
    def test_label_name_filled_from_label_then_name(self, kind):
        r = M.migrate(_fc(_f(aot_type=kind, label='L'), _f(aot_type=kind, name='N'),
                          _f(aot_type=kind, label_name='keep', label='L')))
        names = [f['properties']['label_name'] for f in r.data['features']]
        assert names == ['L', 'N', 'keep']

    def test_label_name_not_added_for_other_kinds(self):
        r = M.migrate(_fc(_f(aot_type='path', label='L')))
        assert 'label_name' not in r.data['features'][0]['properties']

    def test_orphan_label_aux_removed_and_attached_one_kept(self):
        r = M.migrate(_fc(_f(aot_type='zone', node_id='n1', label_name='z'),
                          _f(aot_type='label_aux', parent_node_id='n1'),
                          _f(aot_type='label_aux', parent_node_id='gone')))
        kinds = [(f['properties']['aot_type'], f['properties'].get('parent_node_id'))
                 for f in r.data['features']]
        assert kinds == [('zone', None), ('label_aux', 'n1')]
        assert 'Removed 1 orphan label_aux (no matching parent)' in r.report

    def test_input_is_not_mutated(self):
        feat = _f(aot_type='device', device_id='d', parent_id=1)
        data = _fc(feat)
        M.migrate(data)
        assert feat['properties'] == {'aot_type': 'device', 'device_id': 'd', 'parent_id': 1}
        assert 'schema_version' not in data

    def test_result_metadata_and_version(self):
        r = M.migrate(_fc(metadata={'name': 'farm'}))
        assert r.migrated is True and (r.from_version, r.to_version) == (1, CURRENT_VERSION)
        assert r.data['schema_version'] == CURRENT_VERSION
        md = r.data['metadata']
        assert md['name'] == 'farm' and md['migrated_from_version'] == 1
        assert datetime.fromisoformat(md['migrated_at']).utcoffset() is not None

    def test_empty_object_is_treated_as_legacy(self):
        r = M.migrate({})
        assert r.migrated is True and r.data['features'] == []
        assert r.from_version == 0

    def test_features_none_is_tolerated(self):
        r = M.migrate({'features': None})
        assert r.data['features'] == [] and r.report == []

    def test_feature_with_null_properties_does_not_crash(self):
        feat = {'type': 'Feature', 'geometry': None, 'properties': None}
        r = M.migrate(_fc(feat, _f(aot_type='zone', label_name='z')))
        assert len(r.data['features']) == 2

    def test_null_properties_feature_does_not_hide_orphan_detection(self):
        r = M.migrate(_fc({'type': 'Feature', 'geometry': None, 'properties': None},
                          _f(aot_type='zone', node_id='n1', label_name='z'),
                          _f(aot_type='label_aux', parent_node_id='n1'),
                          _f(aot_type='label_aux', parent_node_id='gone')))
        assert [f['properties'].get('aot_type') for f in r.data['features']] == [None, 'zone', 'label_aux']
