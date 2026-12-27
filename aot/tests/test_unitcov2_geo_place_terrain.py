# coding=utf-8
"""`aot/utils/place_terrain.py` — 장소(대지·구역·구획)의 지형 요약의 방어·캐시·백그라운드 경로.

정상 경로의 경사·향·표면적은 기존 시험(`test_place_terrain.py`, 기울어진 평면 DEM)이 다룬다. 여기서는 그 평면 DEM 을 다시 쓰되
깨진 입력·일부 읽기 실패·마감 시한·캐시 정리·예약을 시험한다. 읽을 수 없는 값을 0 으로 채우지 않는 것이 핵심 원칙이다.
"""
import json
import math
import os
import time

import pytest

from aot.utils import place_terrain as pt

LNG0, LAT0 = 127.578, 35.196
KX = math.radians(1.0) * pt.EARTH_R * math.cos(math.radians(LAT0))
KY = math.radians(1.0) * pt.EARTH_R


class Plane:
    """z = base + gx·동(m) + gy·북(m) — 독립 계산이 쉬운 평면."""
    version = 'plane-v1'

    def __init__(self, gx=0.0, gy=0.0, base=100.0, cell=4.0, holes=None, raise_first=False):
        self.gx, self.gy, self.base, self.cell, self.holes = gx, gy, base, cell, holes
        self.raise_first, self.calls, self.deadlines = raise_first, 0, []

    def cell_m(self, lat=0.0):
        return self.cell

    def elevation(self, lng, lat, fetch=True, _deadline=None):
        self.calls += 1
        self.deadlines.append(_deadline)
        if self.raise_first and self.calls == 1:
            raise RuntimeError('first read fails')
        if self.holes and self.holes(lng, lat):
            return None
        return self.base + self.gx * (lng - LNG0) * KX + self.gy * (lat - LAT0) * KY


def square(half_m, cx=0.0, cy=0.0):
    ring = [[LNG0 + (cx + sx * half_m) / KX, LAT0 + (cy + sy * half_m) / KY]
            for sx, sy in [(-1, -1), (1, -1), (1, 1), (-1, 1), (-1, -1)]]
    return {'type': 'Polygon', 'coordinates': [ring]}


class TestGeometryGuards:
    def test_feature_wrapper_is_unwrapped_and_non_polygons_rejected(self):
        g = square(10)
        assert pt._geometry({'type': 'Feature', 'geometry': g}) == g
        assert pt._geometry({'type': 'Point', 'coordinates': [1, 2]}) is None
        assert pt._geometry(None) is None and pt._geometry('x') is None
        assert pt._geometry({'type': 'Feature', 'geometry': None}) is None

    def test_zero_area_polygon_has_no_local_frame(self):
        flat = {'type': 'Polygon', 'coordinates': [[[LNG0, LAT0], [LNG0 + 0.001, LAT0], [LNG0 + 0.002, LAT0],
                                                   [LNG0, LAT0]]]}
        assert pt._local_polygon(flat) is None
        assert pt.summarize(flat, Plane()) is None

    def test_self_intersecting_bowtie_is_repaired_not_rejected(self):
        # 비대칭 나비넥타이(두 날개 면적이 달라 부호 있는 면적이 0 이 아니다): 교차하지만 면적은 있다
        ring = [[LNG0, LAT0], [LNG0 + 0.002, LAT0 + 0.001], [LNG0 + 0.002, LAT0], [LNG0, LAT0 + 0.0005], [LNG0, LAT0]]
        lp = pt._local_polygon({'type': 'Polygon', 'coordinates': [ring]})
        assert lp is not None and lp[0].is_valid and lp[0].area > 0

    def test_local_metres_match_equirectangular_reference(self):
        poly, (lng0, lat0), (kx, ky) = pt._local_polygon(square(50))
        assert poly.area == pytest.approx(100.0 * 100.0, rel=1e-6)
        assert lng0 == pytest.approx(LNG0) and lat0 == pytest.approx(LAT0)
        assert ky == pytest.approx(111194.9, rel=1e-4)          # 6371008.8 m × π/180


class TestSummarizeDefensive:
    def test_failing_first_probe_does_not_stop_the_summary(self):
        s = pt.summarize(square(40), Plane(gy=0.1, raise_first=True))
        assert s['state'] == pt.STATE_READY

    def test_broken_cell_size_falls_back_to_ten_metres(self):
        class NoCell(Plane):
            def cell_m(self, lat=0.0):
                raise RuntimeError('no tile size yet')
        assert pt.summarize(square(100), NoCell(gy=0.1))['cell_m'] == 10.0

    def test_sampler_that_raises_everywhere_means_nothing_readable(self):
        class Dead(Plane):
            def elevation(self, *a, **k):
                raise RuntimeError('down')
        assert pt.summarize(square(40), Dead()) == {'state': None}

    def test_unread_centres_make_it_partial_and_are_counted_never_zero_filled(self):
        # 동쪽 절반이 읽히지 않는 DEM
        s = pt.summarize(square(60), Plane(gy=0.2, holes=lambda lng, lat: lng > LNG0))
        assert s['state'] == pt.STATE_PARTIAL and s['unread_points'] > 0
        assert s['elevation_m']['min'] >= 100 - 13 and s['elevation_m']['max'] <= 100 + 13   # 0 으로 채웠다면 min=0

    def test_one_sided_gradient_when_a_neighbour_is_unreadable(self):
        # 북쪽 이웃만 못 읽는 곳에서도 남쪽 이웃으로 경사를 낸다
        s = pt.summarize(square(40), Plane(gy=0.5, holes=lambda lng, lat: lat > LAT0 + 39 / KY))
        assert 'slope_deg' in s and s['slope_deg'] == pytest.approx(math.degrees(math.atan(0.5)), abs=1.0)

    def test_tiny_polygon_falls_back_to_the_centroid_node(self):
        s = pt.summarize(square(0.5), Plane(gx=0.3, cell=20.0))
        assert s['state'] == pt.STATE_READY and 'elevation_m' in s

    def test_deadline_in_the_past_reads_nothing(self):
        assert pt.summarize(square(40), Plane(gy=0.1), deadline=time.time() - 1) == {'state': None}

    def test_deadline_is_forwarded_to_the_sampler(self):
        p = Plane(gy=0.1)
        far = time.time() + 1000
        pt.summarize(square(30), p, deadline=far)
        assert set(p.deadlines) == {far}

    def test_flat_ground_has_flat_aspect_and_no_angle(self):
        s = pt.summarize(square(40), Plane())
        assert s['aspect'] == 'flat' and 'aspect_deg' not in s and s['slope_deg'] == 0.0
        assert s['surface_area_m2'] == pytest.approx(80 * 80, rel=0.001)

    def test_east_facing_slope_reports_east_downslope(self):
        s = pt.summarize(square(80), Plane(gx=-0.3))                # 서쪽이 높아 동쪽으로 내려간다
        assert s['aspect'] == 'E' and s['aspect_deg'] == pytest.approx(90, abs=2)


class TestCacheFiles:
    def test_cache_root_follows_local_dir_env_then_database_path(self, tmp_path, monkeypatch):
        monkeypatch.setenv('AOT_LOCAL_DIR', str(tmp_path))
        assert pt.cache_root() == str(tmp_path / 'place_terrain_cache')
        monkeypatch.delenv('AOT_LOCAL_DIR')
        assert pt.cache_root().endswith('place_terrain_cache')

    def test_key_changes_with_geometry_and_dem_version_not_key_order(self):
        s1, s2 = Plane(), Plane()
        s2.version = 'other'
        g = square(10)
        assert pt.cache_key(g, s1) == pt.cache_key(json.loads(json.dumps(g)), s1)
        assert pt.cache_key(g, s1) != pt.cache_key(g, s2)
        assert pt.cache_key(g, s1) != pt.cache_key(square(11), s1)
        assert pt.cache_key({'a': 1, 'b': 2}, s1) == pt.cache_key({'b': 2, 'a': 1}, s1)

    def test_roundtrip_and_missing_and_corrupt(self, tmp_path):
        pt.write_entry('k', {'state': 'ready'}, root=str(tmp_path))
        assert pt.read_entry('k', root=str(tmp_path)) == {'state': 'ready'}
        assert pt.read_entry('nope', root=str(tmp_path)) is None
        (tmp_path / 'bad.json').write_text('{x')
        assert pt.read_entry('bad', root=str(tmp_path)) is None

    def test_write_failure_is_swallowed(self, tmp_path):
        blocker = tmp_path / 'file'
        blocker.write_text('x')
        pt.write_entry('k', {'a': 1}, root=str(blocker / 'sub'))      # 폴더를 만들 수 없다 — 예외 없이 끝난다

    def test_prune_keeps_the_newest_files(self, tmp_path):
        for i in range(5):
            p = tmp_path / ('f%d.json' % i)
            p.write_text('{}')
            os.utime(p, (1000 + i, 1000 + i))
        pt._prune(str(tmp_path), keep=2)
        assert sorted(os.listdir(tmp_path)) == ['f3.json', 'f4.json']
        pt._prune(str(tmp_path), keep=10)                              # 이미 적으면 그대로
        assert len(os.listdir(tmp_path)) == 2

    def test_prune_on_missing_root_is_harmless(self, tmp_path):
        pt._prune(str(tmp_path / 'absent'))


class TestBuild:
    def test_stores_readable_summary(self, tmp_path):
        entry = pt.build(square(40), Plane(gy=0.1), 'k', root=str(tmp_path))
        assert entry['state'] == pt.STATE_READY and pt.read_entry('k', str(tmp_path)) == entry

    def test_nothing_readable_is_not_stored(self, tmp_path):
        assert pt.build(square(40), Plane(holes=lambda a, b: True), 'k', root=str(tmp_path)) is None
        assert pt.read_entry('k', str(tmp_path)) is None

    def test_non_polygon_is_not_stored(self, tmp_path):
        assert pt.build({'type': 'Point', 'coordinates': [1, 2]}, Plane(), 'k', root=str(tmp_path)) is None

    def test_exhausted_budget_stores_nothing(self, tmp_path):
        assert pt.build(square(40), Plane(gy=0.1), 'k', root=str(tmp_path), budget_s=-5) is None


class TestRequestPathAndJobs:
    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch):
        monkeypatch.setattr(pt, '_PENDING', {})
        monkeypatch.setattr(pt, '_POOL', None)

    def test_sampler_none_when_dem_module_fails(self, monkeypatch):
        from aot.utils import dem_sampler
        monkeypatch.setattr(dem_sampler, 'get_sampler', lambda: (_ for _ in ()).throw(RuntimeError('x')))
        assert pt._sampler() is None
        assert pt.terrain_for(square(10)) is None

    def test_miss_warms_and_schedules_once_within_retry_window(self, tmp_path, monkeypatch):
        queued = []
        monkeypatch.setattr(pt, '_POOL', type('P', (), {'submit': lambda self, *a: queued.append(a)})())
        s = Plane()
        assert pt.terrain_for(square(10), sampler=s, root=str(tmp_path)) == {'state': pt.STATE_WARMING}
        pt.terrain_for(square(10), sampler=s, root=str(tmp_path))
        assert len(queued) == 1
        # 재시도 간격이 지나면 다시 예약
        monkeypatch.setattr(pt, 'RETRY_AFTER_S', -1.0)
        pt.terrain_for(square(10), sampler=s, root=str(tmp_path))
        assert len(queued) == 2

    def test_schedule_false_only_reports_warming(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pt, '_schedule', lambda *a: pytest.fail('must not schedule'))
        assert pt.terrain_for(square(10), sampler=Plane(), root=str(tmp_path), schedule=False) == \
            {'state': pt.STATE_WARMING}

    def test_hit_returns_stored_entry_without_job(self, tmp_path, monkeypatch):
        s, g = Plane(), square(10)
        pt.write_entry(pt.cache_key(g, s), {'state': 'ready', 'x': 1}, root=str(tmp_path))
        monkeypatch.setattr(pt, '_schedule', lambda *a: pytest.fail('hit must not schedule'))
        assert pt.terrain_for(g, sampler=s, root=str(tmp_path)) == {'state': 'ready', 'x': 1}

    def test_run_clears_pending_only_on_success(self, tmp_path):
        pt._PENDING['ok'] = 1.0
        pt._run('ok', square(30), Plane(gy=0.1), str(tmp_path))
        assert 'ok' not in pt._PENDING
        pt._PENDING['bad'] = 1.0
        pt._run('bad', square(30), Plane(holes=lambda a, b: True), str(tmp_path))
        assert 'bad' in pt._PENDING                                      # 못 읽었으니 다음 요청이 다시 시도한다

    def test_run_swallows_unexpected_errors(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pt, 'build', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom')))
        pt._run('k', square(30), Plane(), str(tmp_path))

    def test_real_pool_runs_the_job(self, tmp_path):
        s, g = Plane(gy=0.1), square(30)
        pt.terrain_for(g, sampler=s, root=str(tmp_path))
        pt._POOL.submit(lambda: None).result(10)                         # 한 칸짜리 풀 — 앞의 일이 끝나야 이것이 돈다
        assert pt.terrain_for(g, sampler=s, root=str(tmp_path))['state'] == pt.STATE_READY
        pt._POOL.shutdown()


class TestPlotTerrain:
    ZONE_ENTRY = {'state': 'ready', 'slope_deg': 12.0}

    def _prime(self, tmp_path, geom, s, entry):
        pt.write_entry(pt.cache_key(geom, s), entry, root=str(tmp_path))

    def test_without_parent_callback_or_dem_returns_own_answer(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pt, '_sampler', lambda: None)
        assert pt.plot_terrain(square(5)) is None
        s = Plane()
        monkeypatch.setattr(pt, '_schedule', lambda *a: None)
        assert pt.plot_terrain(square(5), sampler=s, root=str(tmp_path)) == {'state': pt.STATE_WARMING}

    def test_small_plot_borrows_parent_summary_with_basis(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pt, '_schedule', lambda *a: None)
        s, small, zone = Plane(cell=10.0), square(5), square(200)       # 10×10 m < 9 셀(30×30 m)
        self._prime(tmp_path, zone, s, self.ZONE_ENTRY)
        got = pt.plot_terrain(small, parent_of=lambda: (zone, 'zone'), sampler=s, root=str(tmp_path))
        assert got['slope_deg'] == 12.0 and got['basis'] == 'zone'
        got = pt.plot_terrain(small, parent_of=lambda: (zone, None), sampler=s, root=str(tmp_path))
        assert got['basis'] == 'zone'                                    # 이름이 없으면 zone

    def test_large_plot_keeps_own_and_never_asks_for_parent(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pt, '_schedule', lambda *a: None)
        s, big = Plane(cell=4.0), square(50)
        self._prime(tmp_path, big, s, {'state': 'ready', 'own': True})
        got = pt.plot_terrain(big, parent_of=lambda: pytest.fail('no lookup for large plots'), sampler=s,
                              root=str(tmp_path))
        assert got['own'] is True and 'basis' not in got

    def test_parent_failure_or_unusable_parent_keeps_own(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pt, '_schedule', lambda *a: None)
        s, small = Plane(cell=10.0), square(5)
        warming = {'state': pt.STATE_WARMING}
        assert pt.plot_terrain(small, parent_of=lambda: (_ for _ in ()).throw(RuntimeError('x')), sampler=s,
                               root=str(tmp_path)) == warming
        assert pt.plot_terrain(small, parent_of=lambda: None, sampler=s, root=str(tmp_path)) == warming
        assert pt.plot_terrain(small, parent_of=lambda: (None, 'zone'), sampler=s, root=str(tmp_path)) == warming
        assert pt.plot_terrain(small, parent_of=lambda: (square(200), 'zone'), sampler=s,
                               root=str(tmp_path)) == warming            # 부모도 아직 warming

    def test_cell_unknown_returns_own_answer(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pt, '_schedule', lambda *a: None)

        class NoCell(Plane):
            def cell_m(self, lat=0.0):
                raise RuntimeError('x')
        assert pt.plot_terrain(square(5), parent_of=lambda: pytest.fail('x'), sampler=NoCell(),
                               root=str(tmp_path)) == {'state': pt.STATE_WARMING}

    def test_non_polygon_plot_geometry_returns_own(self, tmp_path):
        assert pt.plot_terrain({'type': 'Point', 'coordinates': [1, 2]}, parent_of=lambda: None,
                               sampler=Plane(), root=str(tmp_path)) is None
