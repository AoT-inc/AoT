# coding=utf-8
"""place_terrain — analytic fake DEM (a tilted plane), no network, no tiles."""
import math
import os
import tempfile
import unittest
from unittest import mock

from aot.utils import place_terrain as pt

LNG0, LAT0 = 127.578, 35.196
KX = math.radians(1.0) * pt.EARTH_R * math.cos(math.radians(LAT0))
KY = math.radians(1.0) * pt.EARTH_R


class PlaneDEM:
    """z = base + gx * east_m + gy * north_m. `holes(lng, lat)` -> True means unreadable."""
    version = 'plane-v1'

    def __init__(self, gx=0.0, gy=0.0, base=100.0, cell=4.0, holes=None):
        self.gx, self.gy, self.base, self.cell, self.holes = gx, gy, base, cell, holes
        self.calls = []

    def cell_m(self, lat=0.0):
        return self.cell

    def elevation(self, lng, lat, fetch=True, _deadline=None):
        self.calls.append(fetch)
        if self.holes and self.holes(lng, lat):
            return None
        e, n = (lng - LNG0) * KX, (lat - LAT0) * KY
        return self.base + self.gx * e + self.gy * n


def square(half_m, cx_m=0.0, cy_m=0.0):
    pts = [(-1, -1), (1, -1), (1, 1), (-1, 1), (-1, -1)]
    ring = [[LNG0 + (cx_m + sx * half_m) / KX, LAT0 + (cy_m + sy * half_m) / KY] for sx, sy in pts]
    return {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": [ring]}}


class TestSummarize(unittest.TestCase):
    def test_north_facing_slope(self):
        # rises 0.5 m per metre toward the south -> downslope faces north, 26.6 deg
        s = pt.summarize(square(100), PlaneDEM(gy=-0.5))
        self.assertEqual(s['state'], 'ready')
        self.assertAlmostEqual(s['slope_deg'], math.degrees(math.atan(0.5)), delta=0.2)
        self.assertEqual(s['aspect'], 'N')
        self.assertTrue(s['aspect_deg'] in (0, 360) or s['aspect_deg'] < 2 or s['aspect_deg'] > 358)
        self.assertAlmostEqual(s['relief_m'], 100, delta=12)          # 200 m * 0.5, grid edge loss
        self.assertAlmostEqual(s['surface_area_m2'] / 40000.0, math.sqrt(1.25), delta=0.02)
        self.assertLessEqual(s['elevation_m']['min'], s['elevation_m']['mean'])
        self.assertLessEqual(s['elevation_m']['mean'], s['elevation_m']['max'])

    def test_east_facing_and_southwest_facing(self):
        self.assertEqual(pt.summarize(square(50), PlaneDEM(gx=-0.2))['aspect'], 'E')
        self.assertEqual(pt.summarize(square(50), PlaneDEM(gx=0.2, gy=0.2))['aspect'], 'SW')

    def test_flat_ground(self):
        s = pt.summarize(square(50), PlaneDEM())
        self.assertEqual(s['aspect'], 'flat')
        self.assertNotIn('aspect_deg', s)
        self.assertEqual(s['slope_deg'], 0.0)
        self.assertEqual(s['relief_m'], 0)

    def test_node_count_is_capped(self):
        dem = PlaneDEM(gy=0.1, cell=1.0)
        pt.summarize(square(1000), dem)                       # 4 km2 at 1 m cell
        self.assertLess(len(dem.calls), 4 * pt.MAX_NODES)

    def test_tiny_plot_still_gets_slope_from_neighbours(self):
        s = pt.summarize(square(1.0), PlaneDEM(gy=-0.3, cell=4.0))     # 2 m x 2 m
        self.assertEqual(s['state'], 'ready')
        self.assertAlmostEqual(s['slope_deg'], math.degrees(math.atan(0.3)), delta=0.3)

    def test_holes_give_partial_never_zero(self):
        dem = PlaneDEM(gy=-0.5, holes=lambda lng, lat: lng > LNG0)     # east half unreadable
        s = pt.summarize(square(100), dem)
        self.assertEqual(s['state'], 'partial')
        self.assertGreater(s['unread_points'], 0)
        self.assertGreater(s['elevation_m']['min'], 0)

    def test_nothing_readable(self):
        s = pt.summarize(square(50), PlaneDEM(holes=lambda lng, lat: True))
        self.assertEqual(s, {'state': None})

    def test_not_a_polygon(self):
        self.assertIsNone(pt.summarize({"type": "Point", "coordinates": [LNG0, LAT0]}, PlaneDEM()))
        self.assertIsNone(pt.summarize(None, PlaneDEM()))

    def test_request_path_fetch_false(self):
        dem = PlaneDEM(gy=-0.5)
        pt.summarize(square(30), dem, fetch=False)
        self.assertTrue(dem.calls and not any(dem.calls))


class TestRequestPath(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        pt._PENDING.clear()

    def test_no_dem_adds_nothing(self):
        with mock.patch.object(pt, '_sampler', return_value=None):
            self.assertIsNone(pt.terrain_for(square(50), root=self.tmp.name))

    def test_miss_warms_without_fetch_then_hit(self):
        dem = PlaneDEM(gy=-0.5)
        with mock.patch.object(pt, '_schedule') as sch:
            got = pt.terrain_for(square(50), sampler=dem, root=self.tmp.name)
        self.assertEqual(got, {'state': 'warming'})
        self.assertEqual(dem.calls, [])                         # request path read no tile
        sch.assert_called_once()
        key, geom, _s, root = sch.call_args[0]
        self.assertIsNotNone(pt.build(geom, dem, key, root))   # what the background job does
        hit = pt.terrain_for(square(50), sampler=dem, root=self.tmp.name)
        self.assertEqual(hit['state'], 'ready')
        self.assertEqual(hit['aspect'], 'N')

    def test_key_changes_with_geometry_and_dem_version(self):
        dem = PlaneDEM()
        g1, g2 = square(50)['geometry'], square(60)['geometry']
        self.assertNotEqual(pt.cache_key(g1, dem), pt.cache_key(g2, dem))
        other = PlaneDEM()
        other.version = 'plane-v2'
        self.assertNotEqual(pt.cache_key(g1, dem), pt.cache_key(g1, other))

    def test_unreadable_is_not_stored(self):
        dem = PlaneDEM(holes=lambda lng, lat: True)
        key = pt.cache_key(square(50)['geometry'], dem)
        self.assertIsNone(pt.build(square(50)['geometry'], dem, key, self.tmp.name))
        self.assertFalse(os.listdir(self.tmp.name) if os.path.isdir(self.tmp.name) else [])

    def test_background_job_runs_once_per_key(self):
        dem = PlaneDEM(gy=-0.5)
        with mock.patch.object(pt, '_POOL') as pool:
            pt.terrain_for(square(50), sampler=dem, root=self.tmp.name)
            pt.terrain_for(square(50), sampler=dem, root=self.tmp.name)
        self.assertEqual(pool.submit.call_count, 1)


class TestSmallPlotUsesZone(unittest.TestCase):
    """A plot below SMALL_PLOT_CELLS DEM cells answers with its enclosing zone's terrain."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        pt._PENDING.clear()
        self.dem = PlaneDEM(gy=-0.5, cell=4.0)          # 9 cells = 144 m2
        self.zone = square(100)
        for f in (self.zone, square(2), square(20)):    # warm every cache entry
            g = pt._geometry(f)
            pt.build(g, self.dem, pt.cache_key(g, self.dem), self.tmp.name)
        self.zone_t = pt.terrain_for(self.zone, sampler=self.dem, root=self.tmp.name)

    def _plot(self, f, parent=('zone',)):
        calls = []

        def parent_of():
            calls.append(1)
            return (self.zone, parent[0]) if parent else None
        got = pt.plot_terrain(f, parent_of=parent_of, sampler=self.dem, root=self.tmp.name)
        return got, calls

    def test_small_plot_borrows_zone(self):
        got, _ = self._plot(square(2))                           # 16 m2 < 144 m2
        self.assertEqual(got['basis'], 'zone')
        self.assertEqual(got['relief_m'], self.zone_t['relief_m'])

    def test_site_parent_is_named(self):
        self.assertEqual(self._plot(square(2), parent=('site',))[0]['basis'], 'site')

    def test_large_plot_keeps_own_and_skips_parent_lookup(self):
        got, calls = self._plot(square(20))                      # 1600 m2
        self.assertNotIn('basis', got)
        self.assertEqual(calls, [])
        self.assertLess(got['relief_m'], self.zone_t['relief_m'])

    def test_no_parent_keeps_own(self):
        got, _ = self._plot(square(2), parent=None)
        self.assertNotIn('basis', got)
        self.assertEqual(got['state'], 'ready')

    def test_parent_not_ready_keeps_own(self):
        other = square(150)                                      # not built -> warming
        with mock.patch.object(pt, '_schedule'):
            got = pt.plot_terrain(square(2), parent_of=lambda: (other, 'zone'),
                                  sampler=self.dem, root=self.tmp.name)
        self.assertNotIn('basis', got)

    def test_no_dem_adds_nothing(self):
        with mock.patch.object(pt, '_sampler', return_value=None):
            self.assertIsNone(pt.plot_terrain(square(2), parent_of=lambda: (self.zone, 'zone'),
                                              root=self.tmp.name))


class TestToolHook(unittest.TestCase):
    """Lookups reach the summary through one helper on the tool service; terrain never breaks them."""

    def test_service_resolves_helper_and_swallows_errors(self):
        from aot.tools.aot_data_tool_service import AoTDataToolService as S
        with mock.patch.object(pt, 'terrain_for', return_value={'state': 'warming'}):
            self.assertEqual(S._terrain_of(square(10)), {'state': 'warming'})
        with mock.patch.object(pt, 'terrain_for', side_effect=RuntimeError('boom')):
            self.assertIsNone(S._terrain_of(square(10)))

    def test_plot_hook_swallows_errors(self):
        from aot.tools.aot_data_tool_service import AoTDataToolService as S
        row = mock.Mock(feature=square(2))
        with mock.patch.object(pt, 'plot_terrain', side_effect=RuntimeError('boom')):
            self.assertIsNone(S._plot_terrain_of(row))

if __name__ == '__main__':
    unittest.main()
