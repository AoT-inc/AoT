# coding=utf-8
"""get_geo_config 캐시가 **다른 워커**의 GeoLayer 저장을 알아채는가.

캐시는 워커(프로세스)마다 따로다. invalidate 는 부른 워커만 비운다. 예전 지문은 GeoSetting
행만 봐서, 다른 워커가 레이어 옵션을 저장해도 TTL(300 s) 동안 옛 레이어가 나갔다.
"다른 워커" 는 invalidate 를 부르지 않고 DB 만 고치는 것으로 흉내 낸다.
"""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from flask import Flask

from aot.aot_flask.extensions import db
from aot.aot_flask.utils import utils_geo
from aot.databases.models import GeoLayer


def _layers_from_db(api_keys=None, layer_ids=None):
    """get_active_geo_layers 대역 — 무거운 입력 정의 대신 DB 의 켜진 레이어 옵션을 그대로 낸다."""
    return [{'id': l.unique_id, 'options': json.loads(l.options or '{}')}
            for l in GeoLayer.query.filter_by(is_activated=True).order_by(GeoLayer.id).all()]


class LayerFingerprintTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = Flask(__name__)
        self.app.config.update(
            SQLALCHEMY_DATABASE_URI='sqlite:///' + os.path.join(self.tmp.name, 't.db'),
            SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True, SECRET_KEY='x')
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.layer = GeoLayer(name='L', type='gis_osm', is_activated=True,
                              options=json.dumps({'opacity': 1}))
        db.session.add(self.layer)
        db.session.commit()
        utils_geo.invalidate_geo_config_cache()
        p = mock.patch.object(utils_geo, 'get_active_geo_layers', side_effect=_layers_from_db)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(utils_geo.invalidate_geo_config_cache)

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()
        self.tmp.cleanup()

    def _other_worker_edit(self, mutate):
        """다른 워커의 저장 — 같은 DB 를 고치되 이 프로세스의 캐시는 건드리지 않는다."""
        layer = GeoLayer.query.filter_by(unique_id=self.layer.unique_id).first()
        mutate(layer)
        db.session.commit()

    def _opacity(self):
        cfg = utils_geo.get_geo_config(with_secrets=True)
        return [l['options'].get('opacity') for l in cfg['layers']]

    def test_fingerprint_changes_on_each_kind_of_edit(self):
        seen = [utils_geo._geo_layer_fingerprint()]
        time.sleep(0.01)
        self._other_worker_edit(lambda l: setattr(l, 'options', json.dumps({'opacity': 0.5})))
        seen.append(utils_geo._geo_layer_fingerprint())
        self._other_worker_edit(lambda l: setattr(l, 'is_activated', False))
        seen.append(utils_geo._geo_layer_fingerprint())
        db.session.add(GeoLayer(name='N', type='gis_osm', is_activated=False))
        db.session.commit()
        seen.append(utils_geo._geo_layer_fingerprint())
        self.assertEqual(len(seen), len(set(seen)), seen)

    def test_stale_cache_is_dropped_when_another_worker_saves(self):
        self.assertEqual([1], self._opacity())
        self.assertEqual([1], self._opacity())                       # 적중
        time.sleep(0.01)
        self._other_worker_edit(lambda l: setattr(l, 'options', json.dumps({'opacity': 0.5})))
        self.assertEqual([0.5], self._opacity())                     # TTL 안인데도 새 값

    def test_toggle_by_another_worker_is_seen(self):
        self.assertEqual([1], self._opacity())
        self._other_worker_edit(lambda l: setattr(l, 'is_activated', False))
        self.assertEqual([], self._opacity())

    def test_unchanged_layers_still_hit_the_cache(self):
        self._opacity()
        self._opacity()      # 첫 호출은 GeoSetting 행을 만들어 지문이 한 번 바뀐다 — 두 번째가 데운 상태
        with mock.patch.object(utils_geo, 'get_active_geo_layers',
                               side_effect=AssertionError('cache miss')):
            self.assertEqual([1], self._opacity())


if __name__ == '__main__':
    unittest.main()


class RouteInvalidationTest(unittest.TestCase):
    """GeoLayer.options 를 commit 하는 세 길이 같은 워커의 캐시도 비우는가(소스 수준 고정).

    라우트를 실제로 태우려면 로그인·CSRF·파일 업로드가 따라붙어 무겁다. 빠뜨리기 쉬운 것은
    "commit 뒤 invalidate" 한 줄이라, commit 이후에 호출이 있는지를 함수별로 본다.
    """

    def test_layout_save(self):
        from aot.aot_flask import routes_geo_layer as R
        import inspect
        src = inspect.getsource(R.page_layer_save_layout)
        self.assertLess(src.index('db.session.commit()'), src.index('invalidate_geo_config_cache()'))

    def test_overlay_upload_and_save(self):
        from aot.aot_flask import routes_geo_layer as R
        import inspect
        for fn in (R.api_geo_overlay_image_upload, R.api_geo_overlay_image_save):
            src = inspect.getsource(fn)
            tail = src[src.rindex('layer.options = json.dumps(opts)'):]
            self.assertLess(tail.index('db.session.commit()'),
                            tail.index('invalidate_geo_config_cache()'), fn.__name__)
