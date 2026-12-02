# coding=utf-8
"""Equipment product library: model, io, routes, photos, packs, seed."""
import io as _io
import json
import os
import tempfile
import unittest
from unittest import mock

PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 32


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from flask import Flask
        from aot.aot_flask.extensions import db
        import aot.databases.models  # noqa: F401
        cls._tmp = tempfile.TemporaryDirectory()
        app = Flask(__name__, static_folder=os.path.join(cls._tmp.name, 'static'))
        app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + os.path.join(cls._tmp.name, 'p.db')
        app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
        app.config['LOGIN_DISABLED'] = True
        db.init_app(app)
        from flask_babel import Babel
        Babel(app)
        cls.app = app
        cls._ctx = app.app_context()
        cls._ctx.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        from aot.aot_flask.extensions import db
        db.session.remove()
        cls._ctx.pop()
        cls._tmp.cleanup()

    def setUp(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import EquipmentProduct, GeoModelAsset
        EquipmentProduct.query.delete()
        GeoModelAsset.query.delete()
        db.session.commit()
        from aot.aot_flask.geo import equipment_product_io
        self.io = equipment_product_io


class IoTest(_Base):
    def _mk(self, **kw):
        d = {'kind': 'pump', 'manufacturer': 'X', 'model_name': 'M1',
             'specs': {'ratings': {'rated_lpm': 50}, 'extra': [{'label': 'a', 'value': '1', 'unit': 'u'}]},
             'links': [{'label': 'l', 'url': 'https://e.com'}], 'dims': {'w': 1, 'd': 1, 'h': 1}}
        d.update(kw)
        return self.io.create_product(d, owner_user_id=3)

    def test_create_and_validation(self):
        res, err = self._mk()
        self.assertIsNone(err)
        self.assertEqual(res['source'], 'user')
        self.assertEqual(res['owner_user_id'], 3)
        for bad in ({'kind': 'nope'}, {'links': [{'url': 'javascript:1'}]},
                    {'specs': {'ratings': {'zzz': 1}}}, {'dims': {'w': 0, 'd': 1, 'h': 1}},
                    {'model_name': ''}, {'model_asset_uuid': 'missing'}):
            _, err = self._mk(**bad)
            self.assertTrue(err, bad)

    def test_bad_types_are_value_errors_not_500s(self):
        for bad in ({'links': 'x'}, {'links': {'a': 1}}, {'specs': {'ratings': [1]}},
                    {'specs': {'extra': 'x'}}, {'specs': {'extra': {'a': 1}}}):
            res, err = self._mk(**bad)
            self.assertIsNone(res, bad)
            self.assertTrue(err, bad)

    def test_import_skips_bad_rows_and_keeps_good_ones(self):
        good = {'kind': 'pump', 'model_name': 'G', 'specs': {'ratings': {'rated_lpm': 1}}}
        pack = {'format': self.io.PACK_FORMAT, 'format_version': self.io.PACK_FORMAT_VERSION,
                'products': [{'kind': 'pump', 'model_name': 'B', 'links': 'oops'}, good,
                             {'kind': 'pump', 'model_name': 'C', 'specs': {'ratings': 5}}]}
        res, err = self.io.import_pack(pack, owner_user_id=1)
        self.assertIsNone(err)
        self.assertEqual(res['created'], 1)
        self.assertEqual([e['index'] for e in res['errors']], [0, 2])

    def test_import_does_not_overwrite_other_users_product(self):
        mine, _ = self._mk()                       # owner 3, source user
        pack = {'format': self.io.PACK_FORMAT, 'format_version': self.io.PACK_FORMAT_VERSION,
                'products': [{'unique_id': mine['unique_id'], 'kind': 'pump', 'model_name': 'HIJACK'}]}
        res, _ = self.io.import_pack(pack, owner_user_id=9)
        self.assertEqual((res['updated'], res['skipped']), (0, 1))
        self.assertEqual(self.io.get_product(mine['unique_id'])[0]['model_name'], 'M1')
        res, _ = self.io.import_pack(pack, owner_user_id=3)   # the owner may
        self.assertEqual(res['updated'], 1)

    def test_kind_change_keeps_shared_rating_keys(self):
        res, _ = self._mk(specs={'ratings': {'rated_lpm': 50, 'head_m': 10}})
        out, err = self.io.update_product(res['unique_id'], {'kind': 'pump'})
        self.assertIsNone(err)
        self.assertEqual(out['specs']['ratings'], {'rated_lpm': 50, 'head_m': 10})
        res2, _ = self._mk(kind='filter_disc', specs={'ratings': {'loss_kpa': 5}})
        out, err = self.io.update_product(res2['unique_id'], {'kind': 'filter_sand'})
        self.assertEqual(out['specs']['ratings'], {'loss_kpa': 5})
        out, err = self.io.update_product(res['unique_id'], {'kind': 'tank'})
        self.assertEqual(out['specs']['ratings'], {})           # keys the new kind lacks go away

    def test_timestamps_are_naive_utc(self):
        res, _ = self._mk()
        from aot.databases.models import EquipmentProduct
        row = EquipmentProduct.query.filter_by(unique_id=res['unique_id']).first()
        self.assertIsNone(row.created_at.tzinfo)

    def test_seed_failure_is_not_remembered(self):
        from aot.aot_flask import routes_geo_equipment as r
        r._seeded = False
        with mock.patch.object(r.io, 'seed_builtin', side_effect=RuntimeError('x')):
            r._ensure_seeded()
        self.assertFalse(r._seeded)
        with mock.patch.object(r.io, 'seed_builtin', return_value={'errors': [{'e': 1}]}):
            r._ensure_seeded()
        self.assertFalse(r._seeded)
        with mock.patch.object(r.io, 'seed_builtin', return_value={'errors': []}):
            r._ensure_seeded()
        self.assertTrue(r._seeded)
        r._seeded = False

    def test_kind_hook(self):
        _, err = self._mk(kind='fan_x')
        self.assertTrue(err)
        fn = lambda k: k == 'fan_x'  # noqa: E731
        self.io.register_kind_source(fn)
        try:
            res, err = self._mk(kind='fan_x', specs={'ratings': {'any_key': 2}})
            self.assertIsNone(err)
        finally:
            self.io._extra_kind_sources.remove(fn)

    def test_update_delete_duplicate_and_builtin_readonly(self):
        res, _ = self._mk()
        up, err = self.io.update_product(res['unique_id'], {'model_name': 'M2'})
        self.assertEqual(up['model_name'], 'M2')
        dup, _ = self.io.duplicate_product(res['unique_id'])
        self.assertNotEqual(dup['unique_id'], res['unique_id'])
        self.io.seed_builtin()
        b = self.io.list_products(source='builtin')[0][0]
        self.assertTrue(self.io.update_product(b['unique_id'], {'model_name': 'x'})[1])
        self.assertTrue(self.io.delete_product(b['unique_id'])[1])
        self.assertIsNone(self.io.delete_product(res['unique_id'])[1])

    def test_seed_idempotent(self):
        a = self.io.seed_builtin()
        self.assertGreater(a['created'], 5)
        self.assertEqual(a['errors'], [])
        n = len(self.io.list_products()[0])
        b = self.io.seed_builtin()
        self.assertEqual(b['created'], 0)
        self.assertEqual(len(self.io.list_products()[0]), n)

    def test_pack_round_trip(self):
        self._mk()
        pack = self.io.export_pack(source='user')
        self.assertEqual(len(pack['products']), 1)
        from aot.aot_flask.extensions import db
        from aot.databases.models import EquipmentProduct
        EquipmentProduct.query.delete()
        db.session.commit()
        res, err = self.io.import_pack(json.loads(json.dumps(pack)))
        self.assertIsNone(err)
        self.assertEqual(res['created'], 1)
        row = self.io.list_products()[0][0]
        self.assertEqual(row['source'], 'imported')
        self.assertEqual(row['model_name'], 'M1')
        res2, _ = self.io.import_pack(pack)
        self.assertEqual((res2['created'], res2['updated']), (0, 1))
        self.assertTrue(self.io.import_pack({'format': 'x'})[1])

    def test_import_cannot_overwrite_builtin(self):
        self.io.seed_builtin()
        pack = self.io.export_pack(source='builtin')
        pack['products'][0]['model_name'] = 'hacked'
        res, _ = self.io.import_pack(pack)
        self.assertEqual(res['updated'], 0)
        self.assertNotEqual(self.io.get_product(pack['products'][0]['unique_id'])[0]['model_name'], 'hacked')

    def test_photos(self):
        res, _ = self._mk()
        uid = res['unique_id']

        class F:
            def __init__(self, name, data):
                self.filename, self._d = name, _io.BytesIO(data)

            def read(self, n=-1):
                return self._d.read(n)
        out, err = self.io.add_photo(uid, F('a.png', PNG))
        self.assertIsNone(err)
        rel = out['photos'][0]
        path = os.path.join(self.app.static_folder, rel)
        self.assertTrue(os.path.isfile(path))
        self.assertTrue(self.io.add_photo(uid, F('a.gif', PNG))[1])
        self.assertTrue(self.io.add_photo(uid, F('a.png', b'notpng'))[1])
        self.assertTrue(self.io.add_photo(uid, F('../../x.png', b'notpng'))[1])
        with mock.patch.object(self.io, 'MAX_PHOTO_BYTES', 10):
            self.assertTrue(self.io.add_photo(uid, F('a.png', PNG))[1])
        # traversal in removal name is reduced to a basename and must not match
        self.assertTrue(self.io.remove_photo(uid, '../../etc/passwd')[1])
        self.assertIsNone(self.io.remove_photo(uid, os.path.basename(rel))[1])
        self.assertFalse(os.path.exists(path))

    def test_model_asset_without_facility_and_delete_guard(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import GeoModelAsset
        from aot.aot_flask.geo.model_asset_io import ModelAssetManager
        a = GeoModelAsset(name='a', kind='primitive')
        db.session.add(a)
        db.session.commit()
        res, err = self._mk(model_asset_uuid=a.unique_id)
        self.assertIsNone(err)
        _, err, refs = ModelAssetManager.delete_asset(a.unique_id)
        self.assertTrue(err)
        self.assertEqual(refs, ['M1'])

    def test_product_brief(self):
        res, _ = self._mk()
        cache = {}
        self.assertEqual(self.io.product_brief(res['unique_id'], cache),
                         {'product': 'M1', 'manufacturer': 'X'})
        self.assertEqual(self.io.product_brief('nope'), {})


class RouteTest(_Base):
    def setUp(self):
        super().setUp()
        from aot.aot_flask.routes_geo import blueprint
        if 'routes_geo' not in self.app.blueprints:
            self.app.register_blueprint(blueprint)
        self.c = self.app.test_client()
        self.can = True
        p = mock.patch('aot.aot_flask.utils.utils_general.user_has_permission',
                       lambda *a, **k: self.can)
        p.start()
        self.addCleanup(p.stop)

    def test_flow_and_permissions(self):
        r = self.c.post('/api/geo/equipment/products',
                        json={'kind': 'tank', 'model_name': 'T', 'specs': {'ratings': {'capacity_l': 100}}})
        self.assertEqual(r.status_code, 201, r.data)
        uid = r.get_json()['result']['unique_id']
        r = self.c.get('/api/geo/equipment/products?kind=tank')
        self.assertEqual([p['unique_id'] for p in r.get_json()['result'] if p['source'] == 'user'], [uid])
        r = self.c.post('/api/geo/equipment/products/%s/photos' % uid,
                        data={'photo': (_io.BytesIO(PNG), 'x.png')}, content_type='multipart/form-data')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(self.c.get('/api/geo/equipment/products/zzz').status_code, 404)
        r = self.c.get('/api/geo/equipment/packs/export?source=user')
        pack = r.get_json()
        self.assertEqual(len(pack['products']), 1)
        self.can = False
        self.assertEqual(self.c.post('/api/geo/equipment/products', json={}).status_code, 403)
        self.assertEqual(self.c.delete('/api/geo/equipment/products/' + uid).status_code, 403)
        self.assertEqual(self.c.get('/api/geo/equipment/products').status_code, 200)
        self.can = True
        r = self.c.post('/api/geo/equipment/packs/import', json={'format': 'bad'})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.c.delete('/api/geo/equipment/products/' + uid).status_code, 200)
