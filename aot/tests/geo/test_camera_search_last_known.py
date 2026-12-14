# coding=utf-8
"""Cameras the AI can find: kind words, last known spot, PTZ range.

2026-12-07 aot-006: '카메라'·'CCTV'·'씨씨티비' found nothing (names are 'D3'…),
a camera taken off the map lost its place for good, and a PTZ camera had no
way to say how far it turns.
"""
import math
import unittest

from aot.aot_flask.extensions import db
from aot.aot_flask.geo.device_placement import (delete_shape, place_device,
                                                unplace_device)
from aot.databases.models import Camera, GeoShape
from aot.space import camera_aim as A
from aot.space import camera_coverage as C
from aot.space import device_binding as B
from aot.space import device_kind as K
from aot.space import device_location as L
from aot.tests.geo.test_camera_aim import CAM, MAP, _Base

LAT, LNG = 36.0, 127.0
D = 0.001


def _poly(lat0, lng0, d, name):
    ring = [[lng0, lat0], [lng0 + d, lat0], [lng0 + d, lat0 + d],
            [lng0, lat0 + d], [lng0, lat0]]
    return {'type': 'Feature', 'geometry': {'type': 'Polygon', 'coordinates': [ring]},
            'properties': {'name': name}}


class TestKindWords(unittest.TestCase):
    def test_camera_words(self):
        for w in ('카메라', 'CCTV', 'cctv', '씨씨티비', 'IP 카메라', 'Camera', 'カメラ', '摄像头'):
            self.assertEqual(K.kind_for_word(w), 'camera', w)
        for w in ('밸브', 'D3', '', None, '구례'):
            self.assertIsNone(K.kind_for_word(w), w)


class TestPtzAim(unittest.TestCase):
    def test_validate(self):
        self.assertEqual(A.validate_aim({'heading_deg': 10, 'pan_range_deg': 360})
                         ['pan_range_deg'], 360.0)
        for bad in (0, -5, 361):
            with self.assertRaises(A.AimError):
                A.validate_aim({'heading_deg': 10, 'pan_range_deg': bad})

    def test_full_circle_footprint(self):
        f = C.footprint(LAT, LNG, {'heading_deg': 0, 'pan_range_deg': 360}, 60)
        ring = f['coordinates'][0]
        self.assertEqual(ring[0], ring[-1])
        for p in ring:     # every point on the 30 m circle — no apex
            e = (p[0] - LNG) * 111320.0 * math.cos(math.radians(LAT))
            n = (p[1] - LAT) * 111320.0
            self.assertAlmostEqual(math.hypot(e, n), 30.0, delta=0.3)

    def test_partial_range_is_wider_than_lens(self):
        narrow = C.footprint(LAT, LNG, {'heading_deg': 0}, 60)
        wide = C.footprint(LAT, LNG, {'heading_deg': 0, 'pan_range_deg': 180}, 60)

        def span(f):
            return max(p[0] for p in f['coordinates'][0]) - min(p[0] for p in f['coordinates'][0])
        self.assertGreater(span(wide), span(narrow))

    def test_looking_carries_range(self):
        self.assertEqual(C.looking({'heading_deg': 90, 'pan_range_deg': 120})['pan_range_deg'],
                         120.0)
        self.assertNotIn('pan_range_deg', C.looking({'heading_deg': 90}))


class _Site(_Base):
    def setUp(self):
        super().setUp()
        GeoShape(unique_id='site-1', geo_id=MAP, type='site',
                 feature=_poly(LAT, LNG, D, '구례')).save()
        GeoShape(unique_id='site-2', geo_id=MAP, type='site',
                 feature=_poly(LAT + 1, LNG + 1, D, '진안')).save()
        self.inside = (LAT + D / 2, LNG + D / 2)


class TestLastKnown(_Site):
    def test_never_placed(self):
        self.assertEqual(C.camera_facts(CAM), {'placed': False})

    def test_placed_then_unplaced_keeps_spot_and_aim(self):
        place_device(CAM, MAP, *self.inside, device_type='camera', name='cam',
                     aim={'heading_deg': 45, 'pan_range_deg': 360}, commit=True)
        f = C.camera_facts(CAM)
        self.assertEqual(f['where'], ['구례'])
        self.assertEqual(f['looking']['compass'], 'NE')
        self.assertEqual(C.camera_place_uids(CAM), {'site-1'})

        unplace_device(CAM, MAP, commit=True)
        self.assertEqual(L.locate('camera', CAM).basis, 'none')   # control unaffected
        f = C.camera_facts(CAM)
        self.assertFalse(f['placed'])
        self.assertEqual(f['last_seen']['where'], ['구례'])
        self.assertEqual(f['last_seen']['looking']['pan_range_deg'], 360.0)
        self.assertTrue(f['last_seen']['at'].endswith('Z') or '+00:00' in f['last_seen']['at'])
        self.assertEqual(C.camera_place_uids(CAM), {'site-1'})

    def test_moved_marker_remembers_latest_point(self):
        place_device(CAM, MAP, LAT + 0.5, LNG + 0.5, device_type='camera', commit=True)
        place_device(CAM, MAP, *self.inside, device_type='camera', commit=True)
        unplace_device(CAM, MAP, commit=True)
        lk = L.last_known(CAM)
        self.assertAlmostEqual(lk['point'][0], self.inside[0], 6)
        self.assertEqual([n for _u, n in lk['chain']], ['구례'])

    def test_marker_deleted_as_shape(self):
        m = place_device(CAM, MAP, *self.inside, device_type='camera', commit=True)
        delete_shape(m.unique_id, commit=True)
        self.assertEqual(L.last_known(CAM)['chain'][0][1], '구례')

    def test_marker_placed_before_this_change_unplaced(self):
        # Markers written before params['last'] existed: unplace still snapshots.
        m = place_device(CAM, MAP, *self.inside, device_type='camera', commit=True)
        row = B.current_one('shape', m.unique_id, role='marker')
        row.params = None
        db.session.commit()
        unplace_device(CAM, MAP, commit=True)
        self.assertIsNotNone(L.last_known(CAM))


class TestSearch(_Site):
    def setUp(self):
        super().setUp()
        Camera(unique_id='cam-d3', name='D3', library='x', camera_type='onvif').save()
        Camera(unique_id='cam-d4', name='D4', library='x', camera_type='onvif').save()
        place_device('cam-d3', MAP, *self.inside, device_type='camera', commit=True)

    def _search(self, q):
        from aot.tools.aot_data_tool_service import AoTDataToolService as S
        return S.search_devices(query=q)

    def _cams(self, out):
        return sorted(r['name'] for r in out['results'] if r.get('type') == 'camera')

    def test_kind_word_lists_every_camera(self):
        for q in ('카메라', 'CCTV', '씨씨티비', 'camera'):
            self.assertEqual(self._cams(self._search(q)), ['D3', 'D4', 'cam'], q)

    def test_name_plus_kind_word_keeps_the_named_one(self):
        self.assertEqual(self._cams(self._search('D3 카메라')), ['D3'])

    def test_place_scoped(self):
        self.assertEqual(self._cams(self._search('구례 카메라')), ['D3'])
        self.assertEqual(self._cams(self._search('진안 카메라')), [])
        unplace_device('cam-d3', MAP, commit=True)
        out = self._search('구례 카메라')
        self.assertEqual(self._cams(out), ['D3'])
        d3 = [r for r in out['results'] if r.get('name') == 'D3'][0]
        self.assertFalse(d3['placed'])
        self.assertEqual(d3['last_seen']['where'], ['구례'])


if __name__ == '__main__':
    unittest.main()
