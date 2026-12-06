# coding=utf-8
"""Camera footprint + cameras_seeing + map payload + MCP facts."""
import math
import unittest

from aot.space import camera_coverage as C
from aot.space.device_location import PlaceRef, Placement
from aot.tests.geo.test_camera_aim import _Base, _pt, CAM, MAP
from aot.aot_flask.extensions import db
from aot.aot_flask.geo.device_placement import place_device
from aot.databases.models import Camera, GeoShape

LAT, LNG = 36.0, 127.0


def _m(coord):
    return ((coord[0] - LNG) * 111320.0 * math.cos(math.radians(LAT)),
            (coord[1] - LAT) * 111320.0)


class TestFootprint(unittest.TestCase):
    def test_none_without_aim(self):
        self.assertIsNone(C.footprint(LAT, LNG, None, 90))

    def test_sector_north_closed(self):
        f = C.footprint(LAT, LNG, {'heading_deg': 0}, None)
        ring = f['coordinates'][0]
        self.assertEqual(ring[0], ring[-1])
        ys = [_m(p)[1] for p in ring]
        self.assertAlmostEqual(max(ys), 30.0, delta=0.5)
        self.assertGreaterEqual(min(ys), -0.01)

    def test_down_tilt_trapezoid_east(self):
        f = C.footprint(LAT, LNG, {'heading_deg': 90, 'tilt_deg': -45,
                                   'mount_height_m': 3}, 90)
        pts = [_m(p) for p in f['coordinates'][0][:-1]]
        self.assertEqual(len(pts), 4)
        self.assertTrue(all(e > 0 for e, _ in pts))       # all east of camera
        self.assertLess(max(e for e, _ in pts), 30.01)

    def test_cap_when_horizontal(self):
        f = C.footprint(LAT, LNG, {'heading_deg': 180, 'tilt_deg': 0,
                                   'mount_height_m': 3}, 60, max_range_m=10)
        self.assertAlmostEqual(min(_m(p)[1] for p in f['coordinates'][0]), -10, delta=0.2)

    def test_compass(self):
        self.assertEqual([C.compass8(h) for h in (0, 44, 90, 200, 359)],
                         ['N', 'NE', 'E', 'S', 'N'])

    def test_aim_view_fitting_has_reason(self):
        pl = Placement((LAT, LNG), (), None, 'fitting', None, 'device', 'facility',
                       {'heading_deg': 10.0}, 'fitting')
        v = C.aim_view(pl, None)
        self.assertIsNone(v['footprint'])
        self.assertEqual(v['footprint_reason'], 'fitting_position_unknown')
        self.assertTrue(v['hfov_assumed'])


class TestSeeing(_Base):
    def _plot(self, name, lat0, lng0, d=0.0001):
        ring = [[lng0, lat0], [lng0 + d, lat0], [lng0 + d, lat0 + d],
                [lng0, lat0 + d], [lng0, lat0]]
        s = GeoShape(geo_id=MAP, type='plot', unique_id='plot-' + name, feature={
            'type': 'Feature', 'geometry': {'type': 'Polygon', 'coordinates': [ring]},
            'properties': {'name': name}})
        db.session.add(s)
        db.session.commit()
        return s

    def test_seeing_and_overlay(self):
        place_device(CAM, MAP, LAT, LNG, device_type='camera', name='c',
                     aim={'heading_deg': 0}, commit=True)
        near = self._plot('near', LAT + 0.00005, LNG - 0.00005)   # ~5m north
        far = self._plot('far', LAT - 0.001, LNG)                # south
        seen = C.cameras_seeing(near)
        self.assertEqual([r['unique_id'] for r in seen], [CAM])
        self.assertEqual(seen[0]['looking']['compass'], 'N')
        self.assertEqual(C.cameras_seeing(far), [])
        # group scope is the caller's check (space must not import the web layer)
        self.assertEqual(C.cameras_seeing(near, allow=lambda uid: False), [])
        self.assertEqual(len(C.cameras_seeing(near, allow=lambda uid: uid == CAM)), 1)
        from aot.aot_flask.geo.geo_overlays import GeoOverlayManager
        out, err = GeoOverlayManager.get_overlays(MAP)
        cams = [f for f in out['features'] if f['properties'].get('device_type') == 'camera']
        self.assertEqual(len(cams), 1)
        p = cams[0]['properties']
        self.assertEqual(p['aim']['heading_deg'], 0.0)
        self.assertEqual(p['footprint']['type'], 'Polygon')
        self.assertTrue(p['hfov_assumed'])
        other = [f for f in out['features'] if f['properties'].get('device_type') != 'camera']
        self.assertTrue(all('footprint' not in f['properties'] for f in other))

    def test_collect_devices_lists_camera(self):
        from flask import current_app
        from flask_babel import Babel
        Babel(current_app)
        from aot.aot_flask.utils.utils_geo import collect_devices
        un = collect_devices(None, True)
        row = [d for d in un if d['type'] == 'camera']
        self.assertEqual(len(row), 1)
        self.assertFalse(row[0]['is_on_map'])
        self.assertIsNone(row[0]['aim'])
        place_device(CAM, MAP, LAT, LNG, device_type='camera', name='c',
                     aim={'heading_deg': 270}, commit=True)
        for mu in (None, MAP):
            r = [d for d in collect_devices(None, True, map_uuid=mu) if d['type'] == 'camera']
            self.assertEqual(len(r), 1, mu)
            r = r[0]
            self.assertTrue(r['is_on_map'])
            self.assertAlmostEqual(r['lat'], LAT, 6)
            self.assertEqual(r['aim']['heading_deg'], 270.0)
            self.assertEqual(r['footprint']['type'], 'Polygon')
            self.assertTrue(r['hfov_assumed'])
        other = [d for d in collect_devices(None, True, map_uuid='nomap') if d['type'] == 'camera']
        self.assertEqual(other, [])

    def test_mcp_facts(self):
        place_device(CAM, MAP, LAT, LNG, device_type='camera', name='c',
                     aim={'heading_deg': 90, 'tilt_deg': -10}, commit=True)
        f = C.camera_facts(CAM)
        self.assertEqual(f['looking'], {'heading_deg': 90.0, 'compass': 'E', 'tilt_deg': -10.0})


if __name__ == '__main__':
    unittest.main()
