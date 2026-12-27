# coding=utf-8
"""`water_net/adapters.py` (시설 fitting·지도 feature → 회로) 와 `water_net/graph.py` 의 부품 자리 찾기(`_part_spot`).

지도 좌표는 실제 위경도(35.8N 127.1E 근처)를 쓰고 길이는 등장방형 환산(1도=111,320 m, 경도는 cos(lat) 곱)으로 독립 계산한다.
점적 물량(줄 길이 ÷ 간격 × 점적기 유량)은 손으로 계산한 값과 맞춘다.
"""
import math

import pytest

from aot.functions.utils.water_net import adapters as A
from aot.functions.utils.water_net import graph as G

LNG0, LAT0 = 127.1, 35.8
KX = 111_320.0 * math.cos(math.radians(LAT0))      # 경도 1도 = m
KY = 111_320.0


def _ll(x_m, y_m):
    """원점에서 (동 x_m, 북 y_m) 떨어진 위경도."""
    return [LNG0 + x_m / KX, LAT0 + y_m / KY]


def _line(*pts, **props):
    return {'type': 'Feature', 'properties': props,
            'geometry': {'type': 'LineString', 'coordinates': [_ll(*p) for p in pts]}}


def _point(x, y, **props):
    return {'type': 'Feature', 'properties': props, 'geometry': {'type': 'Point', 'coordinates': _ll(x, y)}}


class TestFacilityParsing:
    def test_pt_and_pos_pt(self):
        assert A._pt([1, '2', 3]) == (1.0, 2.0, 3.0)
        assert A._pt([1, 2]) is None and A._pt('abc') is None and A._pt(None) is None
        assert A._pos_pt({'position': {'x': 1, 'y': 2, 'z': 3}}) == (1.0, 2.0, 3.0)
        assert A._pos_pt({'position': {'x': 1, 'z': 3}}) == (1.0, 0.0, 3.0)         # y 생략 = 0
        assert A._pos_pt({'position': {'x': 1}}) is None
        assert A._pos_pt({'position': [1, 2, 3]}) is None and A._pos_pt({}) is None

    def test_polyline_joins_consecutive_segments_and_keeps_real_gaps(self):
        pipe = {'segments': [{'from': [0, 0, 0], 'to': [0, 0, 5]},
                             {'from': [0, 0, 5.05], 'to': [0, 0, 10]},        # 5 cm 틈 → 이어진 것으로 본다
                             {'from': [3, 0, 20], 'to': [3, 0, 30]}]}          # 10 m 틈 → 끊긴 점을 그대로 둔다
        assert A._polyline(pipe) == [(0, 0, 0), (0, 0, 5), (0, 0, 10), (3, 0, 20), (3, 0, 30)]

    def test_polyline_skips_unreadable_segments_and_handles_empty(self):
        pipe = {'segments': ['junk', {'from': [0, 0, 0]}, {'from': [0, 0, 0], 'to': [0, 0, 4]}]}
        assert A._polyline(pipe) == [(0, 0, 0), (0, 0, 4)]
        assert A._polyline({}) == [] and A._polyline({'segments': []}) == [] and A._polyline({'segments': 'x'}) == []

    def test_emitter_and_valve_conversion(self):
        e = A.facility_emitter({'id': 'e1', 'position': {'x': 1, 'y': 0, 'z': 2}, 'flow_lph': '30',
                                'sub_type': 'drip', 'pipe_id': 'p'})
        assert (e.id, e.kind, e.flow_lph, e.pipe_id, e.point) == ('e1', 'drip', 30.0, 'p', (1.0, 0.0, 2.0))
        assert A.facility_emitter({'id': 'e2'}).flow_lph is None and A.facility_emitter({'id': 'e2'}).kind == 'sprinkler'
        v = A.facility_valve({'id': 'v', 'attach_t': 'x', 'pipe_id': 'p'})
        assert v.attach_t == 0.5 and v.kind == 'valve_inline'                  # 읽을 수 없는 비율은 가운데
        assert A.facility_valve({'id': 'v'}).attach_t is None

    def test_layer_network_and_fittings_split_by_layer(self):
        fits = [{'kind': 'irrigation_layer', 'id': 'L1'}, {'kind': 'irrigation_layer', 'id': 'L2'},
                {'kind': 'irrigation_pipe', 'layer_id': 'L1', 'id': 'p1', 'sub_type': 'main', 'is_vertical': True,
                 'segments': [{'from': [0, 0, 0], 'to': [0, 3, 0]}]},
                {'kind': 'irrigation_valve', 'layer_id': 'L1', 'id': 'v1'},
                {'kind': 'irrigation_device', 'layer_id': 'L2', 'id': 'd1', 'position': {'x': 0, 'z': 0}},
                {'kind': 'fan', 'layer_id': 'L1'}]
        nets = A.from_facility_fittings(fits)
        assert set(nets) == {'L1', 'L2'}
        assert [p.id for p in nets['L1'].pipes] == ['p1'] and nets['L1'].pipes[0].vertical is True
        assert len(nets['L1'].parts) == 1 and nets['L1'].emitters == []
        assert [e.id for e in nets['L2'].emitters] == ['d1'] and nets['L2'].pipes == []
        assert A.from_facility_fittings(None) == {} and A.from_facility_fittings([{'kind': 'fan'}]) == {}


class TestLocalFrame:
    def test_roundtrip_and_scale(self):
        f = A.LocalFrame(LNG0, LAT0)
        p = f.to_local(*_ll(30.0, 40.0))
        assert p[0] == pytest.approx(30.0, abs=1e-6) and p[1] == 0.0 and p[2] == pytest.approx(40.0, abs=1e-6)
        assert f.to_lnglat(p) == pytest.approx(_ll(30.0, 40.0), abs=1e-7)
        # 위도 35.8 에서 경도 0.001° ≈ 90.3 m (cos 35.8° = 0.811)
        assert f.to_local(LNG0 + 0.001, LAT0)[0] == pytest.approx(0.001 * 111_320 * 0.8110, rel=1e-3)

    def test_coords_by_geometry_type(self):
        assert A._coords({'type': 'Point', 'coordinates': [1, 2]}) == [[1, 2]]
        assert A._coords({'type': 'LineString', 'coordinates': [[1, 2], [3, 4]]}) == [[1, 2], [3, 4]]
        assert A._coords({'type': 'Polygon', 'coordinates': [[[0, 0], [1, 0], [1, 1], [0, 0]]]}) == \
            [[0, 0], [1, 0], [1, 1], [0, 0]]
        assert A._coords({'type': 'Polygon', 'coordinates': []}) == []
        assert A._coords({'type': 'MultiPoint', 'coordinates': [[1, 2]]}) == [] and A._coords(None) == []

    def test_frame_of_uses_extent_middle_and_none_without_coordinates(self):
        f = A.frame_of([_line((0, 0), (100, 0)), _point(0, 50)])
        assert f.lng0 == pytest.approx(LNG0 + 50 / KX) and f.lat0 == pytest.approx(LAT0 + 25 / KY)
        assert A.frame_of([]) is None and A.frame_of([{'geometry': None}, None]) is None

    def test_feature_ids_fall_back_and_never_repeat(self):
        used = set()
        assert A._feature_id({'node_id': 'n1'}, used, 'p0') == 'n1'
        assert A._feature_id({'id': 'n1'}, used, 'p1') == 'n1#p1'                  # 중복은 접미사
        assert A._feature_id({'_aot_draw_id': 'd'}, used, 'p2') == 'd'
        assert A._feature_id({}, used, 'p3') == 'p3'

    def test_emitter_position_prefers_stored_circle_centre_then_vertex_mean(self):
        feat = {'geometry': {'type': 'Polygon', 'coordinates': [[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]]}}
        assert A._emitter_lnglat(feat, {'center_lng': 127.2, 'center_lat': 35.9}) == (127.2, 35.9)
        assert A._emitter_lnglat(feat, {}) == pytest.approx((0.8, 0.8))             # 닫는 점 포함 5점 평균
        assert A._emitter_lnglat({'geometry': None}, {}) is None


class TestFromMapFeatures:
    def test_builds_pipes_emitters_parts_with_metric_geometry(self):
        feats = [_line((0, 0), (100, 0), sub_type='pipe_main', label='주관', diameter_mm='50', material='PE'),
                 _line((50, 0), (50, 40), sub_type='pipe_branch', node_id='b1'),
                 _point(50, 40, sub_type='sprinkler_coverage', flow='60'),
                 _point(10, 0, sub_type='valve_inline', label='밸브'),
                 _point(20, 0, sub_type='sprinkler_coverage', flow=0),
                 _point(30, 0, sub_type='not_water'),
                 {'type': 'Feature', 'properties': {'sub_type': 'pipe_main'}, 'geometry': {'type': 'Point',
                                                                                         'coordinates': _ll(1, 1)}},
                 'junk']
        net = A.from_map_features(feats)
        assert [p.sub_type for p in net.pipes] == ['main', 'branch']
        main = net.pipes[0]
        assert main.diameter_mm == 50.0 and main.material == 'PE' and main.name == '주관'
        assert G.line_length(main.line) == pytest.approx(100.0, rel=1e-3)
        assert [e.flow_lph for e in net.emitters] == [60.0, None]                   # 0 은 '유량 모름'
        assert [p.kind for p in net.parts] == ['valve_inline'] and net.parts[0].name == '밸브'
        assert net.frame is not None and net.pipes[1].diameter_mm is None

    def test_emitter_without_any_position_is_skipped(self):
        f = {'type': 'Feature', 'properties': {'sub_type': 'sprinkler_coverage'}, 'geometry': None}
        net = A.from_map_features([f, _line((0, 0), (10, 0), sub_type='pipe_main')])
        assert net.emitters == []

    def test_no_coordinates_means_no_network(self):
        assert A.from_map_features([]) is None and A.from_map_features(None) is None
        assert A.from_map_features([{'geometry': None}]) is None

    def test_drip_line_becomes_one_emitter_with_count_times_flow(self):
        # 100 m 줄, 0.3 m 간격 → int(333.3)=333 점적기 × 2 L/h = 666 L/h
        feats = [_line((0, 0), (100, 0), sub_type='pipe_branch', node_id='drip1', is_drip=True,
                       drip_config={'interval': 0.3, 'flow': 2.0})]
        net = A.from_map_features(feats)
        e = net.emitters[0]
        assert e.kind == 'drip' and e.id == 'drip:drip1' and e.pipe_id == 'drip1'
        assert e.count == 333 and e.flow_lph == pytest.approx(666.0)

    @pytest.mark.parametrize('cfg', [{}, {'interval': 0, 'flow': 2}, {'interval': 0.3}, {'interval': 0.3, 'flow': 0},
                                    {'interval': 'x', 'flow': 'y'}])
    def test_drip_without_interval_or_flow_has_no_flow_not_invented(self, cfg):
        net = A.from_map_features([_line((0, 0), (100, 0), sub_type='pipe_branch', is_drip=True, drip_config=cfg)])
        assert net.emitters[0].flow_lph is None

    def test_drip_midpoint_is_half_of_the_line(self):
        net = A.from_map_features([_line((0, 0), (100, 0), sub_type='pipe_branch', is_drip=True,
                                         drip_config={'interval': 1, 'flow': 1})])
        pipe, e = net.pipes[0], net.emitters[0]
        assert G.dist_xz(e.point, pipe.line[0]) == pytest.approx(G.line_length(pipe.line) / 2, rel=1e-3)


class TestLinkPartDevices:
    def _net(self):
        feats = [_line((0, 0), (100, 0), sub_type='pipe_main'), _point(50, 0, sub_type='valve_inline', node_id='V')]
        return A.from_map_features(feats)

    def _m(self, did, x, y, kind='output'):
        lng, lat = _ll(x, y)
        return {'device_id': did, 'device_kind': kind, 'lng': lng, 'lat': lat, 'name': did}

    def test_single_marker_in_radius_links(self):
        net = self._net()
        A.link_part_devices(net, [self._m('o1', 52, 1), self._m('far', 80, 0)])
        assert net.part_devices['V']['device']['device_id'] == 'o1' and net.part_devices['V']['candidates'] == []

    def test_two_different_markers_are_ambiguous_not_guessed(self):
        net = self._net()
        A.link_part_devices(net, [self._m('o1', 51, 0), self._m('o2', 49, 0)])
        assert net.part_devices['V']['device'] is None
        assert {m['device_id'] for m in net.part_devices['V']['candidates']} == {'o1', 'o2'}

    def test_same_device_twice_is_still_one_device(self):
        net = self._net()
        A.link_part_devices(net, [self._m('o1', 51, 0), self._m('o1', 49, 0)])
        assert net.part_devices['V']['device']['device_id'] == 'o1'

    def test_marker_exactly_at_radius_counts_and_beyond_does_not(self):
        net = self._net()
        A.link_part_devices(net, [self._m('edge', 50 + A.PART_DEVICE_RADIUS_M - 0.01, 0)])
        assert 'V' in net.part_devices
        net2 = self._net()
        A.link_part_devices(net2, [self._m('out', 50 + A.PART_DEVICE_RADIUS_M + 0.5, 0)])
        assert net2.part_devices == {}

    def test_other_device_kinds_and_missing_frame_are_ignored(self):
        net = self._net()
        A.link_part_devices(net, [self._m('x', 50, 0, kind='camera')])
        assert net.part_devices == {}
        net.frame = None
        A.link_part_devices(net, [self._m('o1', 50, 0)])
        assert net.part_devices == {}
        A.link_part_devices(self._net(), None)


def _flat_net(parts=(), part_snap_m=None):
    main = G.Pipe(id='m', line=[(0.0, 0.0, 0.0), (100.0, 0.0, 0.0)], sub_type='main')
    return G.Network(pipes=[main], parts=list(parts), part_snap_m=part_snap_m)


class TestPartSpot:
    def test_part_on_its_own_pipe_projects_to_arc_length(self):
        net = _flat_net()
        part = G.Part(id='v', kind='valve_inline', point=(30.0, 0.0, 4.0), pipe_id='m')
        assert net._part_spot(part) == ('m', pytest.approx(30.0))

    def test_part_without_coordinates_uses_attach_ratio_clamped(self):
        net = _flat_net()
        assert net._part_spot(G.Part(id='v', kind='k', pipe_id='m', attach_t=0.25)) == ('m', pytest.approx(25.0))
        assert net._part_spot(G.Part(id='v', kind='k', pipe_id='m', attach_t=7)) == ('m', pytest.approx(100.0))
        assert net._part_spot(G.Part(id='v', kind='k', pipe_id='m', attach_t=-1)) == ('m', 0.0)
        assert net._part_spot(G.Part(id='v', kind='k', pipe_id='m')) == ('m', 0.0)

    def test_part_with_no_pipe_snaps_to_the_nearest_pipe(self):
        net = _flat_net()
        assert net._part_spot(G.Part(id='v', kind='k', point=(70.0, 0.0, 2.0))) == ('m', pytest.approx(70.0))

    def test_unknown_pipe_id_falls_back_to_nearest(self):
        net = _flat_net()
        assert net._part_spot(G.Part(id='v', kind='k', point=(10.0, 0.0, 1.0), pipe_id='gone'))[0] == 'm'

    def test_nothing_to_go_on_gives_none(self):
        net = _flat_net()
        assert net._part_spot(G.Part(id='v', kind='k')) is None
        assert net._part_spot(G.Part(id='v', kind='k', pipe_id='gone')) is None

    def test_snap_limit_rejects_far_parts_but_not_parts_on_a_known_pipe(self):
        net = _flat_net(part_snap_m=3.0)
        assert net._part_spot(G.Part(id='v', kind='k', point=(10.0, 0.0, 5.0))) is None
        assert net._part_spot(G.Part(id='v', kind='k', point=(10.0, 0.0, 2.9))) == ('m', pytest.approx(10.0))
        assert net._part_spot(G.Part(id='v', kind='k', point=(10.0, 0.0, 50.0), pipe_id='m'))[0] == 'm'

    def test_network_without_pipes_has_no_nearest(self):
        assert G.Network()._part_spot(G.Part(id='v', kind='k', point=(1.0, 0.0, 1.0))) is None
