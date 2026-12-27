# -*- coding: utf-8 -*-
"""설정 모달 조각(/input·/output ?_type=options) 하나를 만드는 SQL 비용.

입력·출력 화면은 카드 설정 모달을 처음 열 때(그리고 마우스 올림·한가한 때
미리) 이 조각을 받는다(2f5a48e70). 조각 하나가 SQL 86~96문이던 것을 줄인
자리마다 시험을 하나씩 둔다 — 하나가 되돌아오면 여기서 드러난다.

  * 전역 컨텍스트(inject_variables)는 렌더마다 한 번 — 입력·출력 블루프린트가
    같은 것을 한 번 더 부르던 것을 뺐다(권한 확인 3회 → 6회가 되면 실패).
  * 장치 자리(locate)는 조각 하나에 한 번 계산 — 라우트의 지도 찾기와 템플릿의
    배치 요약·지도 찾기가 같은 장치를 세 번 풀던 것.
  * 변환 표는 측정 행 수와 무관하게 한 번 — 측정 행마다 읽던 것.
  * 위 기억은 GET 한 요청 안에서만, 쓰기(flush)가 있으면 버린다.
"""
import unittest
import uuid
from unittest import mock

import pytest


# --------------------------------------------------------------------------
# request_memo — GET 한 요청 안에서만, 쓰기가 있으면 버린다
# --------------------------------------------------------------------------

def _flask_app():
    from flask import Flask
    return Flask(__name__)


def test_memo_lives_for_one_get_only():
    from aot.space.device_location import request_memo
    app = _flask_app()
    with app.test_request_context('/', method='GET'):
        m = request_memo('_device_locate')
        m['k'] = 1
        assert request_memo('_device_locate') == {'k': 1}
    with app.test_request_context('/', method='GET'):
        assert request_memo('_device_locate') == {}
    for method in ('POST', 'PUT', 'DELETE', 'PATCH'):
        with app.test_request_context('/', method=method):
            assert request_memo('_device_locate') is None
    assert request_memo('_device_locate') is None          # 요청 밖(데몬)


def test_locate_computes_once_per_get_and_every_time_otherwise(monkeypatch):
    from aot.space import device_location as dl
    calls = []

    def fake_run(pairs, at, channel_id=None, single=False):
        calls.append((tuple(pairs), at, channel_id))
        return {pairs[0]: dl._NONE}
    monkeypatch.setattr(dl, '_run', fake_run)
    app = _flask_app()
    with app.test_request_context('/', method='GET'):
        for _ in range(3):
            dl.locate('output', 'o1')
        dl.locate('output', 'o1', channel_id='2')          # 다른 채널은 따로
        dl.locate('output', 'o2')
        dl.locate('output', 'o1', at=object())              # 과거 시점은 기억하지 않는다
    assert len(calls) == 4
    calls.clear()
    with app.test_request_context('/', method='POST'):
        for _ in range(3):
            dl.locate('output', 'o1')
    assert len(calls) == 3


def test_a_write_in_the_request_drops_the_memos():
    from aot.space import device_location as dl
    app = _flask_app()
    session = mock.Mock(new=[object()], dirty=[], deleted=[])
    with app.test_request_context('/', method='GET'):
        for name in dl._REQUEST_MEMOS:
            dl.request_memo(name)['x'] = 1
        dl._forget_request_memos(mock.Mock(new=[], dirty=[], deleted=[]), None, None)
        assert all(dl.request_memo(n) == {'x': 1} for n in dl._REQUEST_MEMOS)   # 바뀐 것 없는 flush
        dl._forget_request_memos(session, None, None)
        assert all(dl.request_memo(n) == {} for n in dl._REQUEST_MEMOS)


def test_requests_sharing_one_app_context_do_not_share_memos():
    from aot.space.device_location import request_memo
    app = _flask_app()
    with app.app_context():                       # e.g. a test holding the app context open
        with app.test_request_context('/', method='GET'):
            request_memo('_device_locate')['k'] = 1
        with app.test_request_context('/', method='GET'):
            assert request_memo('_device_locate') == {}


def test_memo_reset_is_hooked_to_every_session_flush():
    from sqlalchemy import event
    from sqlalchemy.orm import Session
    from aot.space import device_location as dl
    assert event.contains(Session, 'before_flush', dl._forget_request_memos)


def test_maps_for_device_hands_out_copies(monkeypatch):
    from aot.space import device_membership as dm
    from aot.space import device_binding as db_
    calls = []
    monkeypatch.setattr(dm, '_locate_device', lambda uid: calls.append(uid))
    monkeypatch.setattr(db_, 'shapes_for_device', lambda uid: [])
    app = _flask_app()
    with app.test_request_context('/', method='GET'):
        first = dm.maps_for_device('o1')
        first.append('mutated')
        assert dm.maps_for_device('o1') == []
    assert calls == ['o1']


# --------------------------------------------------------------------------
# 실제 조각 렌더 — 시험 DB 에 장치 세 종류를 만들어 SQL 을 센다
# --------------------------------------------------------------------------

class TestOptionFormCost(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from aot.tests._live_db_guard import refuse_live_db
        refuse_live_db()
        from aot.aot_flask.app import create_app
        cls.app = create_app()
        cls.app.config['TESTING'] = True
        cls.ctx = cls.app.app_context()
        cls.ctx.push()

    @classmethod
    def tearDownClass(cls):
        cls.ctx.pop()

    def setUp(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import (Conversion, DisplayOrder, Input, Output,
                                          OutputChannel, Role, User)
        self.tag = 'zz_of_' + uuid.uuid4().hex[:6]
        role = Role(name=self.tag, edit_settings=True, edit_controllers=True,
                    view_settings=True, view_stats=True, view_logs=True, edit_users=False)
        db.session.add(role)
        db.session.commit()
        user = User(name=self.tag, role_id=role.id, is_enabled=True)
        db.session.add(user)
        db.session.add(Conversion(unique_id=self.tag + '-cv', convert_unit_from='C',
                                  convert_unit_to='F', equation='x*1.8+32'))
        self.inputs = {}
        for dev in ('MQTT_PAHO_JSON', 'OPEN_METEO_FORECAST'):
            uid = f'{self.tag}-in-{dev}'
            db.session.add(Input(unique_id=uid, name=uid, device=dev, interface='IP'))
            self.inputs[dev] = uid
        self.outputs = {}
        for typ in ('virtual_on_off_single', 'chirpstack_downlink'):
            uid = f'{self.tag}-out-{typ}'
            db.session.add(Output(unique_id=uid, name=uid, output_type=typ, interface='IP'))
            db.session.add(OutputChannel(unique_id=uid + '-c0', output_id=uid, channel=0, name=''))
            self.outputs[typ] = uid
        from aot.databases.models import Misc
        self.made = []
        for model in (DisplayOrder, Misc):      # singletons the render reads; the test DB may lack them
            if model.query.first() is None:
                row = model()
                db.session.add(row)
                self.made.append(row)
        db.session.commit()
        self.user_id = user.get_id()
        self.client = self.app.test_client()

    def tearDown(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import (Conversion, DeviceMeasurements, DisplayOrder,
                                          Input, Output, OutputChannel, Role, User)
        db.session.rollback()
        like = self.tag + '%'
        DeviceMeasurements.query.filter(DeviceMeasurements.device_id.like(like)).delete(
            synchronize_session=False)
        OutputChannel.query.filter(OutputChannel.unique_id.like(like)).delete(synchronize_session=False)
        Output.query.filter(Output.unique_id.like(like)).delete(synchronize_session=False)
        Input.query.filter(Input.unique_id.like(like)).delete(synchronize_session=False)
        Conversion.query.filter(Conversion.unique_id == self.tag + '-cv').delete()
        User.query.filter(User.name == self.tag).delete()
        Role.query.filter(Role.name == self.tag).delete()
        for row in self.made:
            type(row).query.filter(type(row).id == row.id).delete()
        db.session.commit()
        db.session.remove()

    def _measurements(self, input_uid, n):
        from aot.aot_flask.extensions import db
        from aot.databases.models import DeviceMeasurements
        DeviceMeasurements.query.filter(DeviceMeasurements.device_id == input_uid).delete()
        for i in range(n):
            db.session.add(DeviceMeasurements(
                unique_id=f'{input_uid}-m{i}', device_id=input_uid, channel=i, unit='C',
                measurement='temperature', conversion_id=self.tag + '-cv' if i % 2 else ''))
        db.session.commit()

    def _form(self, kind, uid):
        """GET one options fragment; (SQL statements, response)."""
        from flask import g
        from sqlalchemy import event
        from aot.aot_flask.extensions import db
        from aot.aot_flask import routes_static
        for name in ('_aot_scope_cache', '_login_user'):
            if hasattr(g, name):
                delattr(g, name)
        # inject_variables keeps Misc, dashboards, API keys and AI settings for
        # 10 s of wall clock (and reloads early when another xdist worker bumps
        # the shared generation). Whether one render reloads them depended on how
        # long the earlier tests took: CI once counted 45 then 49 for the same
        # form (misc + 2 dashboard + api_key SELECTs). Expire them before every
        # measured render so each count includes that fixed cost exactly once.
        for slot in (routes_static._misc_cache, routes_static._dashboards_cache,
                     routes_static._api_keys_cache, routes_static._ai_settings_cache):
            slot['ts'] = 0.0
        # Same for utils_geo's process caches (geo settings/layers 300 s, misc 300 s,
        # config options 60 s): an earlier test in the worker decides whether they
        # are still warm. Cleared in place — invalidate_geo_config_cache() would
        # also schedule water-terrain work.
        from aot.aot_flask.utils import utils_geo
        utils_geo._GEO_CONFIG_CACHE_MAP.clear()
        utils_geo.invalidate_config_options_cache()
        utils_geo.invalidate_misc_cache()
        with self.client.session_transaction() as sess:
            sess['_user_id'] = self.user_id
            sess['_fresh'] = True
        seen = []

        def _hook(conn, cursor, statement, *a):
            seen.append(statement)
        event.listen(db.engine, 'before_cursor_execute', _hook)
        try:
            resp = self.client.get(f'/{kind}?{kind}_type=options&{kind}_id={uid}')
        finally:
            event.remove(db.engine, 'before_cursor_execute', _hook)
        self.assertEqual(resp.status_code, 200, uid)
        self.assertIn(uid, resp.get_data(as_text=True))
        return seen, resp

    def _all_forms(self):
        return ([('input', u) for u in self.inputs.values()] +
                [('output', u) for u in self.outputs.values()])

    def test_global_context_is_built_once_per_form(self):
        from aot.aot_flask import routes_static
        for kind, uid in self._all_forms():
            with mock.patch.object(routes_static, 'user_has_permission',
                                   wraps=routes_static.user_has_permission) as perm:
                self._form(kind, uid)
            # inject_variables asks three permissions; twice would be 6
            self.assertEqual(perm.call_count, 3, (kind, uid))

    def test_device_placement_is_computed_once_per_form(self):
        from aot.space import device_location as dl
        for kind, uid in self._all_forms():
            self._form(kind, uid)        # first render may create defaults (a write clears the memo)
            with mock.patch.object(dl, '_run', wraps=dl._run) as run:
                self._form(kind, uid)
            self.assertEqual(run.call_count, 1, (kind, uid, run.call_args_list))

    def test_input_form_cost_does_not_grow_with_measurement_rows(self):
        for dev, uid in self.inputs.items():
            self._measurements(uid, 2)
            few, _ = self._form('input', uid)
            self._measurements(uid, 6)
            many, resp = self._form('input', uid)
            self.assertEqual(len(many), len(few), dev)
            conv = [s for s in many if 'FROM conversion' in s]
            self.assertLessEqual(len(conv), 2, dev)   # one per template (Jinja set does not cross includes), not per row
            html = resp.get_data(as_text=True)
            self.assertEqual(html.count(f'value="{self.tag}-cv"'), 6, dev)   # every row still offers it

    def test_each_form_stays_under_its_budget(self):
        # dev data: input 96→60, output 86→53. The budget leaves room for the
        # test DB's own rows but not for one of the removed repeats coming back.
        for kind, uid in self._all_forms():
            seen, _ = self._form(kind, uid)
            self.assertLessEqual(len(seen), 65, (kind, uid, len(seen)))


if __name__ == '__main__':
    pytest.main([__file__, '-q'])
