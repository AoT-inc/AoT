# coding=utf-8
"""`aot/utils/water_net_link.py` — 지도 회로의 설계 여유·MCP 요약·공급 자원 한 줄·구역별 공급 원천.

계산(회로 풀이)은 `water_net` 패키지가 하고 여기는 그 결과를 읽는 쪽이므로, 경계(DB·Influx·시계)만 대체하고
요약 규칙(큰 순 정렬·상한·'모름'을 0 으로 채우지 않기)과 물리 환산(탱크 용량 ÷ 수요 = 버티는 분)을 시험한다.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import pytz

from aot.functions.utils.water_net import graph as G
from aot.functions.utils.water_net import result as R
from aot.utils import water_net_link as L

SEOUL = pytz.timezone('Asia/Seoul')


class TestNumber:
    @pytest.mark.parametrize('meta,expect', [({'a': '12.5'}, 12.5), ({'a': 3}, 3.0), ({'a': 0}, None),
                                             ({'a': -4}, None), ({'a': 'x'}, None), ({}, None), (None, None),
                                             ({'a': None}, None)])
    def test_positive_numbers_only(self, meta, expect):
        assert L._number(meta, 'a') == expect

    def test_rev_none_for_unknown_or_no_supply_marker(self):
        assert L._rev_or_none(None) is None and L._rev_or_none('') is None and L._rev_or_none('none') is None
        assert L._rev_or_none('abc123') == 'abc123'


def _net(sources=(), emitters=()):
    return SimpleNamespace(component_emitters=lambda comp: list(emitters), component_sources=lambda comp: list(sources))


def _src(kind, **meta):
    return G.Part(id=kind, kind=kind, meta=meta)


class TestBudget:
    def test_pump_ratio_and_tank_minutes_follow_demand(self):
        # 수요 = (3000+3000 L/h) = 6000 L/h → 100 L/min.  펌프 150 L/min → 1.5 배, 탱크 3000 L → 30 분
        em = [G.Emitter(id='a'), G.Emitter(id='b')]
        flows = {'a': 3000.0, 'b': 3000.0}                                # flows 의 단위는 L/h
        net = _net([_src('pump', rated_lpm=150), _src('tank', capacity_l=3000)], em)
        got = L._budget(net, 0, flows)
        assert got['demand_lpm'] == 100.0 and got['pump_lpm'] == 150.0 and got['pump_ratio'] == 1.5
        assert got['tank_l'] == 3000.0 and got['tank_min'] == 30.0
        assert got['pump_note'] is None and got['tank_note'] is None

    def test_no_pump_and_no_tank_are_reasons_not_zeros(self):
        got = L._budget(_net([], [G.Emitter(id='a')]), 0, {'a': 600.0})
        assert got['pump_note'] == 'no-pump' and got['tank_note'] == 'no-tank'
        assert got['pump_lpm'] is None and got['tank_l'] is None

    def test_unrated_pump_or_tank_is_called_out(self):
        net = _net([_src('pump'), _src('pump', rated_lpm=50), _src('tank', capacity_l=0)], [G.Emitter(id='a')])
        got = L._budget(net, 0, {'a': 600.0})
        assert got['pump_note'] == 'no-rating' and got['pump_lpm'] is None
        assert got['tank_note'] == 'no-capacity'

    def test_zero_demand_keeps_capacity_but_says_no_demand(self):
        net = _net([_src('pump', rated_lpm=40), _src('tank', capacity_l=500)], [G.Emitter(id='a')])
        got = L._budget(net, 0, {})
        assert got['demand_lpm'] is None and got['pump_lpm'] == 40.0 and got['pump_ratio'] is None
        assert got['pump_note'] == 'no-demand' and got['tank_l'] == 500.0 and got['tank_note'] == 'no-demand'

    def test_several_pumps_and_tanks_add_up(self):
        net = _net([_src('pump', rated_lpm=30), _src('pump', rated_lpm=20), _src('tank', capacity_l=100),
                    _src('tank', capacity_l=200), _src('filter_disc')], [G.Emitter(id='a')])
        got = L._budget(net, 0, {'a': 1200.0})                             # 20 L/min
        assert got['pump_lpm'] == 50.0 and got['pump_ratio'] == 2.5 and got['tank_min'] == 15.0


class FakeWater:
    def __init__(self, result, caveats=None):
        self.result, self.caveats = result, caveats or []


def _run(oid, t0, litres=10.0, design=12.0, secs=600.0, mm=0.5, rev='rev1'):
    return {'output_id': oid, 't0': t0, 't1': t0 + secs, 'litres': litres, 'design_litres': design, 'seconds': secs,
            'mm': mm, 'network_rev': rev}


def _result(runs, live_from=None):
    return {'runs': runs, 'network_rev': 'revX', 'live_from': live_from, 'supply': [],
            'totals': {'litres': round(sum(r['litres'] for r in runs), 1),
                       'design_litres': round(sum(r['design_litres'] for r in runs), 1), 'mm': 1.0,
                       'seconds': sum(r['seconds'] for r in runs), 'runs': len(runs), 'kwh': 0.4,
                       'kwh_basis': 'rated', 'pump_hours': 0.2}}


@pytest.fixture
def outputs(monkeypatch):
    from aot.databases import models
    rows = {}

    class Q:
        def filter(self, *a):
            return self

        def all(self):
            return [SimpleNamespace(unique_id=k, name=v) for k, v in rows.items()]
    monkeypatch.setattr(models, 'Output', SimpleNamespace(query=Q(), unique_id=SimpleNamespace(in_=lambda v: list(v))))
    return rows


class TestSummarize:
    def test_no_result_reports_missing_basis_not_zero(self, outputs):
        out = L._summarize(FakeWater(None), {'k': 1}, SEOUL)
        assert out['litres'] is None and out['caveats'] == ['water-no-flow-basis'] and out['k'] == 1
        out = L._summarize(FakeWater(None, ['supply-unknown']), {}, SEOUL)
        assert out['caveats'] == ['supply-unknown']

    def test_per_output_sums_sorted_by_litres_with_names_and_short_id_fallback(self, outputs):
        outputs.update({'out-aaaaaaaa-1': '밸브A'})
        runs = [_run('out-aaaaaaaa-1', 1000, litres=10.04), _run('out-bbbbbbbb-2', 2000, litres=30.0),
                _run('out-aaaaaaaa-1', 3000, litres=25.0)]
        out = L._summarize(FakeWater(_result(runs)), {}, SEOUL)
        assert [o['output'] for o in out['outputs']] == ['밸브A', 'out-bbbb']      # 35.04 > 30
        assert out['outputs'][0]['litres'] == 35.0 and out['outputs'][0]['hours'] == pytest.approx(0.3, abs=0.01)
        assert out['litres'] == 65.0 and out['runs'] == 3 and out['network_rev'] == 'revX'

    def test_totals_and_hours(self, outputs):
        out = L._summarize(FakeWater(_result([_run('o', 0, secs=5400.0)])), {}, SEOUL)
        assert out['hours'] == 1.5 and out['kwh'] == 0.4 and out['kwh_basis'] == 'rated' and out['pump_hours'] == 0.2

    def test_computed_from_is_local_date_of_first_live_day(self, outputs):
        live = datetime(2026, 3, 9, 15, 30, tzinfo=timezone.utc).timestamp()      # 서울 3/10 00:30
        assert L._summarize(FakeWater(_result([_run('o', 0)], live_from=live)), {}, SEOUL)['computed_from'] == '2026-03-10'
        assert L._summarize(FakeWater(_result([_run('o', 0)], live_from=None)), {}, SEOUL)['computed_from'] is None

    def test_output_list_is_capped_and_overflow_counted(self, outputs):
        runs = [_run('o%02d' % i, i * 100, litres=float(i)) for i in range(L.MCP_MAX_OUTPUTS + 3)]
        out = L._summarize(FakeWater(_result(runs)), {}, SEOUL)
        assert len(out['outputs']) == L.MCP_MAX_OUTPUTS and out['outputs_more'] == 3
        assert out['outputs'][0]['litres'] == float(L.MCP_MAX_OUTPUTS + 2)

    def test_recent_runs_are_latest_first_capped_and_hide_no_supply_marker(self, outputs):
        runs = [_run('o', 100 * i, rev='none' if i == 6 else 'r') for i in range(8)]
        out = L._summarize(FakeWater(_result(runs)), {}, SEOUL)
        assert [r['t0'] for r in out['recent_runs']] == [700, 600, 500, 400, 300]
        assert out['recent_runs'][1]['network_rev'] is None and out['recent_runs'][0]['network_rev'] == 'r'
        assert 'outputs_more' not in out

    def test_empty_runs_skip_the_name_query(self, monkeypatch, outputs):
        out = L._summarize(FakeWater(_result([])), {}, SEOUL)
        assert out['outputs'] == [] and out['recent_runs'] == [] and out['runs'] == 0


class TestRecentSupply:
    NOW = datetime(2026, 3, 10, 5, 0, tzinfo=timezone.utc)

    @pytest.fixture(autouse=True)
    def wire(self, monkeypatch):
        from aot.databases import models
        from aot.utils import influx, timekit
        monkeypatch.setattr(L, 'utc_now', lambda: self.NOW)
        monkeypatch.setattr(timekit, 'tz_of', lambda where, *a, **k: SEOUL)
        self.points = []
        self.plots = []
        monkeypatch.setattr(influx, 'read_layer_points', lambda *a, **k: list(self.points))

        class Q:
            def filter(s, *a):
                return s

            def all(s):
                return list(self.plots)
        monkeypatch.setattr(models, 'GeoPlot', SimpleNamespace(
            query=Q(), unique_id=SimpleNamespace(in_=lambda v: list(v)), ended_on=SimpleNamespace(is_=lambda x: x)))

    def _day(self, local_day, channel, value, plot='p1'):
        ts = SEOUL.localize(datetime(2026, 3, local_day)).timestamp()
        return (ts, value, {'device_id': plot, 'channel': str(channel)})

    def test_influx_failure_gives_empty_context_not_error(self, monkeypatch):
        from aot.utils import influx
        monkeypatch.setattr(influx, 'read_layer_points', lambda *a, **k: (_ for _ in ()).throw(OSError('down')))
        assert L.recent_supply() == []

    def test_no_stored_days_means_no_line(self):
        assert L.recent_supply() == []
        self.points = [(1.0, 5.0, {'device_id': 'p1', 'channel': 'x'})]        # 채널이 숫자가 아니면 건너뛴다
        assert L.recent_supply() == []

    def test_sums_days_in_window_and_reports_last_watering_day(self):
        self.plots = [SimpleNamespace(unique_id='p1', name='딸기', ended_on=None)]
        self.points = [self._day(8, 0, 100.0), self._day(8, 2, 0.5), self._day(9, 0, 0.0), self._day(9, 2, 0.0),
                       self._day(7, 0, 50.25), self._day(7, 2, 0.25)]
        got = L.recent_supply(days=7)
        assert got == [{'type': 'moisture', 'source': '딸기', 'plot_id': 'p1', 'value': 150.2, 'unit': 'L',
                        'mm': 0.75, 'window_days': 7, 'basis': 'estimated', 'last_run': '2026-03-08'}]

    def test_days_older_than_window_are_dropped_and_known_zero_is_kept(self):
        self.plots = [SimpleNamespace(unique_id='p1', name=None, ended_on=None)]
        self.points = [self._day(1, 0, 999.0), self._day(9, 0, 0.0)]          # 3/1 은 7일 창(3/3~) 밖
        got = L.recent_supply(days=7)
        assert got[0]['value'] == 0.0 and got[0]['last_run'] is None and got[0]['mm'] is None
        assert got[0]['source'] == 'p1'                                         # 이름이 없으면 id

    def test_plot_with_only_old_days_is_not_listed(self):
        self.plots = [SimpleNamespace(unique_id='p1', name='x', ended_on=None)]
        self.points = [self._day(1, 0, 10.0)]
        assert L.recent_supply(days=3) == []


class TestAreaSources:
    def test_only_site_and_zone_with_supplied_circuits_contribute_and_names_merge(self, monkeypatch):
        poly = {'type': 'Polygon', 'coordinates': [[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]]}
        from shapely.geometry import Point
        net = SimpleNamespace(parts=[object()], frame=None)
        monkeypatch.setattr(L, 'network_for_map', lambda m: net if m == 'm1' else None)
        monkeypatch.setattr(L, '_emitter_points', lambda n: {'e1': Point(1, 1), 'e2': Point(5, 5)})
        seen = []

        def circuits(n, inside):
            seen.append(list(inside))
            return [{'supplied': True, 'sources': [{'name': '관정', 'kind': 'source_well'},
                                                   {'name': None, 'kind': 'tank'}]},
                    {'supplied': False, 'sources': [{'name': '버림', 'kind': 'x'}]}]
        monkeypatch.setattr(L, '_circuits', circuits)

        def shape(geo, typ, name, geometry=poly):
            return SimpleNamespace(geo_id=geo, type=typ, feature={'properties': {'name': name}, 'geometry': geometry})
        rows = [shape('m1', 'zone', '1동'), shape('m1', 'site', '1동'), shape('m1', 'device', 'x'),
                shape('m2', 'zone', '무회로'), shape('m1', 'zone', '깨짐', geometry={'type': 'Polygon',
                                                                                  'coordinates': 'bad'}),
                shape('m1', 'zone', '선', geometry={'type': 'LineString', 'coordinates': [[0, 0], [1, 1]]})]
        got = L.area_sources(rows)
        assert got == {'1동': '관정, tank'}                  # 같은 이름 둘은 합치되 중복 원천은 한 번
        assert seen == [['e1'], ['e1']]

    def test_area_without_supplied_circuit_has_no_value(self, monkeypatch):
        from shapely.geometry import Point
        monkeypatch.setattr(L, 'network_for_map', lambda m: SimpleNamespace(parts=[1]))
        monkeypatch.setattr(L, '_emitter_points', lambda n: {'e': Point(1, 1)})
        monkeypatch.setattr(L, '_circuits', lambda n, i: [{'supplied': False, 'sources': []}])
        row = SimpleNamespace(geo_id='m', type='zone', feature={'properties': {'name': 'A'}, 'geometry': {
            'type': 'Polygon', 'coordinates': [[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]]}})
        assert L.area_sources([row]) == {'A': None}


class TestDeviceKindsAndCovers:
    def test_legacy_shapes_look_up_device_kind_once_per_device(self, monkeypatch):
        from aot.space import device_binding
        calls = []
        monkeypatch.setattr(device_binding, 'device_kinds_for_shapes', lambda rows: {'s1': 'input'})
        monkeypatch.setattr(device_binding, 'resolve_device_kind', lambda did: calls.append(did) or 'output')
        rows = [SimpleNamespace(unique_id='s1'), SimpleNamespace(unique_id='s2'), SimpleNamespace(unique_id='s3'),
                SimpleNamespace(unique_id='s4')]
        devices = {'s1': 'dA', 's2': 'dB', 's3': 'dB', 's4': None}
        got = L._device_kinds(rows, devices)
        assert got == {'s1': 'input', 's2': 'output', 's3': 'output'} and calls == ['dB']


def _box(x0, y0, x1, y1):
    return {'type': 'Polygon', 'coordinates': [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]}


class TestCovers:
    def _wire(self, monkeypatch, rows, devices, kinds):
        from aot.databases import models
        from aot.space import device_binding

        class Q:
            def filter_by(self, **kw):
                return self

            def all(self):
                return rows
        monkeypatch.setattr(models, 'GeoShape', SimpleNamespace(query=Q()))
        monkeypatch.setattr(device_binding, 'devices_for_shapes', lambda r: devices)
        monkeypatch.setattr(L, '_device_kinds', lambda r, d: kinds)
        monkeypatch.setattr(device_binding, '_device_names', lambda ids: {i: 'name-' + str(i) for i in ids})

    def test_output_region_is_union_of_its_polygons_and_lists_emitters_inside(self, monkeypatch):
        from shapely.geometry import Point
        rows = [SimpleNamespace(unique_id='s1', feature={'geometry': _box(0, 0, 2, 2)}),
                SimpleNamespace(unique_id='s2', feature={'geometry': _box(4, 0, 6, 2)}),
                SimpleNamespace(unique_id='s3', feature={'geometry': _box(0, 0, 9, 9)}),      # 입력(센서)이라 무시
                SimpleNamespace(unique_id='s4', feature={'geometry': {'type': 'Polygon', 'coordinates': 'bad'}}),
                SimpleNamespace(unique_id='s5', feature={'geometry': {'type': 'Polygon', 'coordinates': []}}),
                SimpleNamespace(unique_id='s6', feature=None)]
        self._wire(monkeypatch, rows, {'s1': 'O1', 's2': 'O1', 's3': 'I1', 's4': 'O2', 's5': 'O3', 's6': None},
                   {'s1': 'output', 's2': 'output', 's3': 'input', 's4': 'output', 's5': 'output'})
        pts = {'in1': Point(1, 1), 'in2': Point(5, 1), 'gap': Point(3, 1), 'out': Point(8, 8)}
        covers = L._covers('m', pts)
        assert len(covers) == 1 and covers[0].output_id == 'O1' and covers[0].name == 'name-O1'
        assert sorted(covers[0].emitter_ids) == ['in1', 'in2']                  # 두 폴리곤 사이 빈 곳은 포함 안 됨

    def test_no_output_polygons_gives_no_covers(self, monkeypatch):
        self._wire(monkeypatch, [], {}, {})
        assert L._covers('m', {}) == []


class TestAreaRows:
    def test_only_areas_that_contain_emitters_are_listed_with_their_circuits(self, monkeypatch):
        from shapely.geometry import Point
        from aot.databases import models
        from aot.space import device_membership
        from aot.utils import water_terrain

        rows = [SimpleNamespace(unique_id='z1', type='zone', feature={'geometry': _box(0, 0, 4, 4)}),
                SimpleNamespace(unique_id='z2', type='zone', feature={'geometry': _box(10, 10, 14, 14)}),   # 노즐 없음
                SimpleNamespace(unique_id='z3', type='site', feature={'geometry': {'type': 'Point',
                                                                                    'coordinates': [1, 1]}}),
                SimpleNamespace(unique_id='z4', type='site', feature={'geometry': {'type': 'Polygon',
                                                                                    'coordinates': 'bad'}}),
                SimpleNamespace(unique_id='z5', type='site', feature=None)]

        class Q:
            def filter(self, *a):
                return self

            def all(self):
                return rows
        monkeypatch.setattr(models, 'GeoShape', SimpleNamespace(query=Q(), geo_id=1, type=SimpleNamespace(
            in_=lambda v: v)))
        monkeypatch.setattr(device_membership, 'place_label', lambda row: 'label-' + row.unique_id)
        monkeypatch.setattr(L, '_circuits', lambda net, inside: [{'emitters': len(inside)}])
        monkeypatch.setattr(L, '_pressure_rows', lambda net, m, inside, elev, terrain: [])
        blocks = []
        monkeypatch.setattr(water_terrain, 'area_block', lambda net, m, inside, where: blocks.append(where) or {'x': 1})
        points = {'e1': Point(1, 1), 'e2': Point(2, 2)}
        out = L._area_rows(object(), 'm', points, terrain=None)
        assert out == [{'id': 'z1', 'type': 'zone', 'name': 'label-z1', 'emitters': 2,
                        'circuits': [{'emitters': 2}], 'pressure': []}]
        assert blocks == []                                  # 지형을 명시했으면 활성 DEM 블록은 싣지 않는다
        out = L._area_rows(object(), 'm', points)             # 기본: 활성 DEM 블록을 붙인다
        assert out[0]['terrain'] == {'x': 1} and blocks == ['z1']

    def test_no_dem_block_means_no_terrain_key(self, monkeypatch):
        from shapely.geometry import Point
        from aot.databases import models
        from aot.space import device_membership
        from aot.utils import water_terrain

        class Q:
            def filter(self, *a):
                return self

            def all(self):
                return [SimpleNamespace(unique_id='z1', type='zone', feature={'geometry': _box(0, 0, 4, 4)})]
        monkeypatch.setattr(models, 'GeoShape', SimpleNamespace(query=Q(), geo_id=1, type=SimpleNamespace(
            in_=lambda v: v)))
        monkeypatch.setattr(device_membership, 'place_label', lambda row: 'L')
        monkeypatch.setattr(L, '_circuits', lambda net, inside: [])
        monkeypatch.setattr(L, '_pressure_rows', lambda *a: [])
        monkeypatch.setattr(water_terrain, 'area_block', lambda *a: None)
        assert 'terrain' not in L._area_rows(object(), 'm', {'e': Point(1, 1)})[0]
