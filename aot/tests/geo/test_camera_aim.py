# coding=utf-8
"""Camera as the 8th device kind + aim on the slot (marker / fitting)."""
import ast
import os
import unittest
from datetime import timedelta

from flask import Flask

from aot.aot_flask.extensions import db
from aot.aot_flask.geo.device_placement import (MARKER_TYPE, AIM_UNSET,
                                                place_device)
from aot.databases import geo_integrity_ddl as DDL
from aot.databases.models import (Camera, GeoBinding, GeoFacility, GeoMap,
                                  GeoShape)
from aot.space import camera_aim as A
from aot.space import device_binding as B
from aot.space import device_kind as K
from aot.space import device_location as L
from aot.utils.timekit import utc_now

MAP = 'map-cam-1'
CAM = 'cam-0001'
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))


def _pt(lat, lng):
    return {'type': 'Feature', 'geometry': {'type': 'Point',
                                            'coordinates': [lng, lat]},
            'properties': {}}


class _Base(unittest.TestCase):

    def setUp(self):
        app = Flask(__name__)
        app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite://'
        app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
        db.init_app(app)
        self.ctx = app.app_context()
        self.ctx.push()
        db.create_all()
        raw = db.engine.raw_connection()
        try:
            DDL.apply_binding(raw)
            raw.commit()
        finally:
            raw.close()
        GeoMap(unique_id=MAP, name='map').save()
        Camera(unique_id=CAM, name='cam', library='x').save()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()


class TestKindRegistration(_Base):

    def test_vocabulary(self):
        self.assertEqual(DDL.VALID_DEVICE_KINDS[-1], 'camera')
        self.assertEqual(len(DDL.VALID_DEVICE_KINDS), 8)
        self.assertEqual(DDL.BINDABLE_DEVICE_TABLES[-1], 'camera')
        # camera has no map_overlay_id: it must stay out of the overlay list
        self.assertNotIn('camera', DDL.DEVICE_LINK_TABLES)
        models = B.device_kind_models()
        self.assertEqual([k for k, _m in models], list(DDL.VALID_DEVICE_KINDS))
        self.assertIs(dict(models)['camera'], Camera)
        self.assertIs(K.models_for(('camera',))['camera'], Camera)

    def test_resolve_and_bind(self):
        self.assertEqual(B.resolve_device_kind(CAM), 'camera')
        GeoShape(unique_id='mk', geo_id=MAP, type=MARKER_TYPE,
                 feature=_pt(37.0, 127.0)).save()
        b = B.bind('shape', 'mk', 'marker', 'camera', CAM)
        self.assertEqual(b.device_kind, 'camera')

    def test_delete_camera_ends_binding(self):
        GeoShape(unique_id='mk', geo_id=MAP, type=MARKER_TYPE,
                 feature=_pt(37.0, 127.0)).save()
        B.bind('shape', 'mk', 'marker', 'camera', CAM)
        Camera.query.filter_by(unique_id=CAM).delete()
        db.session.commit()
        row = GeoBinding.query.filter_by(device_id=CAM).one()
        self.assertEqual(row.ended_reason, 'device_deleted')
        self.assertIsNotNone(row.valid_to)

    def test_camera_delete_paths_use_gateway(self):
        for path, fn in (('aot/aot_flask/utils/utils_camera.py', 'camera_delete'),
                         ('aot/services/tab_service.py', '_delete_camera_entry')):
            tree = ast.parse(open(os.path.join(ROOT, path), encoding='utf-8').read())
            names = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == fn:
                    names |= {n.func.id for n in ast.walk(node)
                              if isinstance(n, ast.Call)
                              and isinstance(n.func, ast.Name)}
            self.assertIn('end_all_for_device', names, path)

    def test_hfov_column(self):
        c = Camera.query.filter_by(unique_id=CAM).one()
        self.assertIsNone(c.hfov_deg)
        c.hfov_deg = 98.5
        db.session.commit()
        self.assertEqual(Camera.query.filter_by(unique_id=CAM).one().hfov_deg, 98.5)


class TestAimValidation(unittest.TestCase):

    def test_ok_and_normalization(self):
        self.assertEqual(A.validate_aim({'heading_deg': 360}),
                         {'heading_deg': 0.0})
        self.assertEqual(
            A.validate_aim({'heading_deg': '90', 'tilt_deg': -30,
                            'mount_height_m': 2.5}),
            {'heading_deg': 90.0, 'tilt_deg': -30.0, 'mount_height_m': 2.5})

    def test_rejects(self):
        for bad in ({}, {'tilt_deg': 0}, {'heading_deg': -1},
                    {'heading_deg': 361}, {'heading_deg': 0, 'tilt_deg': 31},
                    {'heading_deg': 0, 'tilt_deg': -91},
                    {'heading_deg': 0, 'mount_height_m': -0.1},
                    {'heading_deg': 'x'}, {'heading_deg': True},
                    {'heading_deg': float('nan')},
                    {'heading_deg': 0, 'zoom': 1}, 'north', None):
            with self.assertRaises(A.AimError, msg=repr(bad)):
                A.validate_aim(bad)

    def test_heading_optional_for_fittings(self):
        self.assertEqual(A.validate_aim({'tilt_deg': -10}, require_heading=False),
                         {'tilt_deg': -10.0})


class TestRoundingAndGuard(unittest.TestCase):

    def test_north_never_360(self):
        self.assertEqual(A.validate_aim({'heading_deg': 359.96})['heading_deg'], 0.0)
        self.assertEqual(A.validate_aim({'heading_deg': 359.94})['heading_deg'], 359.9)
        import math
        eps = math.radians(0.02)       # normal 0.02 deg west of north
        h = A.heading_from_local_normal([-math.sin(eps), 0, -math.cos(eps)], 0)
        self.assertEqual(h, 0.0)

    def test_aim_needs_marker(self):
        f = A.aim_needs_marker_error
        self.assertIsNone(f(None, None, None, None))        # no aim: nothing to refuse
        self.assertIsNone(f({'heading_deg': 1}, 'm', 37.0, 127.0))
        self.assertIsNone(f({'heading_deg': 1}, 'm', 0, 0))
        for args in (('m', None, 127.0), ('m', 37.0, ''), (None, 37.0, 127.0)):
            self.assertIn('placed marker', f({'heading_deg': 1}, *args))


class TestNormalToHeading(unittest.TestCase):
    # +X east, +Z south at orientation 0; orientation is clockwise compass.

    def test_orientation_zero(self):
        h = A.heading_from_local_normal
        self.assertEqual(h([0, 0, -1], 0), 0.0)     # -Z = north
        self.assertEqual(h([1, 0, 0], 0), 90.0)     # +X = east
        self.assertEqual(h([0, 0, 1], 0), 180.0)    # +Z = south
        self.assertEqual(h([-1, 0, 0], 0), 270.0)

    def test_orientation_90_and_270(self):
        h = A.heading_from_local_normal
        # facility_layout.local_to_lnglat turns the model by orientation_deg
        # in the direction shown here (east axis -> north at 90).
        self.assertEqual(h([0, 0, -1], 90), 270.0)
        self.assertEqual(h([1, 0, 0], 90), 0.0)
        self.assertEqual(h([0, 0, -1], 270), 90.0)
        self.assertEqual(h([1, 0, 0], 270), 180.0)

    def test_matches_map_transform(self):
        import math
        from aot.space.facility_layout import local_to_lnglat
        for orient in (0, 33, 90, 180, 270, 301):
            for nx, nz in ((1, 0), (0, -1), (-1, 1), (2, 3)):
                lng, lat = local_to_lnglat(nx, nz, 0, 0, 0.0, 0.0, orient)
                want = round(math.degrees(math.atan2(lng, lat)) % 360.0, 1)
                got = A.heading_from_local_normal([nx, 0, nz], orient)
                self.assertAlmostEqual(got, want, delta=0.11,
                                       msg=(orient, nx, nz))

    def test_degenerate(self):
        self.assertIsNone(A.heading_from_local_normal([0, 1, 0], 0))
        self.assertIsNone(A.heading_from_local_normal(None, 0))


class TestPlacementAim(_Base):

    def test_default_none(self):
        GeoShape(unique_id='mk', geo_id=MAP, type=MARKER_TYPE,
                 feature=_pt(37.0, 127.0)).save()
        B.bind('shape', 'mk', 'marker', 'camera', CAM)
        p = L.locate('camera', CAM)
        self.assertEqual(p.source, 'marker')
        self.assertIsNone(p.aim)
        self.assertIsNone(p.aim_source)
        # old 6-field construction still works
        self.assertEqual(L.Placement(None, (), None, 'none', None, 'none').aim, None)

    def test_marker_aim(self):
        place_device(CAM, MAP, 37.0, 127.0, aim={'heading_deg': 135,
                                                 'tilt_deg': -20})
        db.session.commit()
        p = L.locate('camera', CAM)
        self.assertEqual(p.aim, {'heading_deg': 135.0, 'tilt_deg': -20.0})
        self.assertEqual(p.aim_source, 'marker')

    def test_place_device_aim_untouched_and_cleared(self):
        place_device(CAM, MAP, 37.0, 127.0, aim={'heading_deg': 10})
        place_device(CAM, MAP, 37.1, 127.1)          # aim omitted: kept
        db.session.commit()
        self.assertEqual(L.locate('camera', CAM).aim, {'heading_deg': 10.0})
        place_device(CAM, MAP, 37.1, 127.1, aim=None)  # cleared
        db.session.commit()
        self.assertIsNone(L.locate('camera', CAM).aim)

    def test_place_device_rejects_bad_aim(self):
        with self.assertRaises(A.AimError):
            place_device(CAM, MAP, 37.0, 127.0, aim={'heading_deg': 400})
        self.assertEqual(GeoShape.query.filter_by(type=MARKER_TYPE).count(), 0)

    def _facility(self, fittings, orientation=0):
        GeoShape(unique_id='fs', geo_id=MAP, type='facility', feature={
            'type': 'Feature', 'properties': {}, 'geometry': {
                'type': 'Polygon', 'coordinates': [[[127.0, 37.0], [127.01, 37.0],
                                                    [127.01, 37.01], [127.0, 37.0]]]}}).save()
        GeoFacility(unique_id='fac', shape_uuid='fs', geo_id=MAP, name='f',
                    geometry_3d={'orientation_deg': orientation,
                                 'center_lat': 37.005, 'center_lng': 127.005},
                    fittings=fittings).save()

    def _bind_fitting(self, item='fit-1'):
        GeoBinding(spatial_kind='fitting', spatial_id='fac:%s' % item,
                   role='sensor', device_kind='camera', device_id=CAM,
                   channel_id='0',
                   valid_from=utc_now() - timedelta(days=1)).save()

    def test_fitting_normal_with_orientation(self):
        for orient, expect in ((0, 90.0), (90, 0.0), (270, 180.0)):
            db.session.rollback()
            GeoBinding.query.delete()
            GeoFacility.query.delete()
            GeoShape.query.delete()
            db.session.commit()
            self._facility([{'id': 'fit-1', 'kind': 'camera',
                             'surface_normal': [1, 0, 0]}], orient)
            self._bind_fitting()
            p = L.locate('camera', CAM)
            self.assertEqual(p.source, 'fitting')
            self.assertEqual(p.aim_source, 'fitting_normal')
            self.assertEqual(p.aim['heading_deg'], expect, orient)

    def test_fitting_explicit_override(self):
        self._facility([{'id': 'fit-1', 'surface_normal': [1, 0, 0],
                         'aim': {'tilt_deg': -15, 'mount_height_m': 3}}], 0)
        self._bind_fitting()
        p = L.locate('camera', CAM)
        self.assertEqual(p.aim_source, 'fitting_normal')
        self.assertEqual(p.aim, {'heading_deg': 90.0, 'tilt_deg': -15.0,
                                 'mount_height_m': 3.0})
        GeoFacility.query.one().fittings = [
            {'id': 'fit-1', 'surface_normal': [1, 0, 0],
             'aim': {'heading_deg': 200}}]
        db.session.commit()
        p = L.locate('camera', CAM)
        self.assertEqual((p.aim_source, p.aim['heading_deg']), ('fitting', 200.0))

    def test_fitting_without_normal_has_no_aim(self):
        self._facility([{'id': 'fit-1'}])
        self._bind_fitting()
        p = L.locate('camera', CAM)
        self.assertEqual(p.source, 'fitting')
        self.assertIsNone(p.aim)

    def test_validate_fittings_aim(self):
        self.assertIsNone(A.validate_fittings_aim([{'id': 'a'}]))
        self.assertIn('tilt_deg', A.validate_fittings_aim(
            [{'id': 'a', 'aim': {'tilt_deg': 99}}]))


if __name__ == '__main__':
    unittest.main()
