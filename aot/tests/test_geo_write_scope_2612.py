# coding=utf-8
"""지도 쓰기 라우트 전부가 그룹 스코프를 본다(2026-12-21).

같은 구멍이 #907·#912·#920 으로 세 번 나왔다 — 라우트를 하나씩 찾아서다.
여기서는 두 가지를 한다.

1. 남아 있던 역할만 보던 라우트마다 거부(그룹 밖)·허용(그룹 안)·그룹 없는
   대상(전원 허용) 세 가지를 본다(`TestRemainingGeoWritesScope`).
2. 앱의 URL 지도에서 지도 쓰기 라우트를 전부 뽑아, 판정이 있는 목록
   (`COVERED`)이나 이유를 적은 제외 목록(`EXEMPT`)에 없으면 깬다
   (`TestEveryGeoWriteRouteIsClassified`). 새 지도 쓰기 라우트를 만들면 여기서
   걸린다 — 네 번째를 막는 것이 이 시험이다.

규칙 자체는 바꾸지 않는다: 그룹이 없는 지도·시설은 전원에게 열려 있고,
구역·도형은 담은 시설, 없으면 지도로 판정한다(`scope.shape_resources`).
"""
import datetime as _dt
import inspect
import re
import unittest
from unittest import mock

from aot.aot_flask.extensions import db
from aot.tests.test_permission_audit_2612 import _PREFIX, _RING, _ScopeFixture, _uuid


def _feature():
    return {'type': 'Feature', 'properties': {},
            'geometry': {'type': 'Polygon', 'coordinates': [_RING]}}


class _GeoFixture(_ScopeFixture):
    """그룹에 부여된 지도·시설·탭 위의 자원 한 벌(`self.s`)과 부여 없는 한 벌(`self.f`)."""

    def setUp(self):
        super().setUp()
        from aot.databases.models.user_group import (RESOURCE_GEO_FACILITY,
                                                     RESOURCE_GEO_MAP, RESOURCE_TAB)
        self.s = self._seed()
        self.f = self._seed()
        self._grant_to_other_group(RESOURCE_GEO_MAP, self.s['map'])
        self._grant_to_other_group(RESOURCE_GEO_FACILITY, self.s['fac'])
        self._grant_to_other_group(RESOURCE_TAB, self.s['tab'])

    def _seed(self):
        from aot.databases.models import (CustomController, GeoFacility, GeoMap,
                                          GeoShape)
        from aot.databases.models.geo_journal import GeoJournal
        from aot.databases.models.geo_plot import GeoPlot
        r = {k: _uuid() for k in ('map', 'zone', 'fac', 'fac_shape', 'tab', 'fn',
                                  'plot', 'journal')}
        db.session.add(GeoMap(unique_id=r['map'], name=_PREFIX + 'Map'))
        db.session.add(GeoShape(unique_id=r['zone'], geo_id=r['map'], type='zone',
                                feature=_feature()))
        db.session.add(GeoShape(unique_id=r['fac_shape'], geo_id=r['map'], type='facility',
                                feature=_feature()))
        db.session.add(GeoFacility(unique_id=r['fac'], name=_PREFIX + 'Fac',
                                   shape_uuid=r['fac_shape'], geo_id=r['map']))
        db.session.add(CustomController(unique_id=r['fn'], name=_PREFIX + 'Coord',
                                        device='env_coordinator', tab_id=r['tab'],
                                        custom_options='{}'))
        db.session.add(GeoPlot(unique_id=r['plot'], geo_id=r['map'], subject='x',
                               name=_PREFIX + 'Plot', started_on=_dt.date(2026, 12, 1),
                               feature=_feature()))
        db.session.add(GeoJournal(unique_id=r['journal'], target_type='plot',
                                  target_id=r['plot'], period_start=_dt.date(2026, 12, 1),
                                  period_end=_dt.date(2026, 12, 2), title='',
                                  status='done'))
        db.session.commit()
        return r

    def _wipe(self):
        super()._wipe()
        from aot.databases.models import GeoFacility, GeoMap, GeoShape
        from aot.databases.models.geo_journal import GeoJournal
        from aot.databases.models.geo_plot import GeoPlot
        maps = [m.unique_id for m in GeoMap.query.filter(GeoMap.name.like(_PREFIX + '%'))]
        plots = [p.unique_id for p in GeoPlot.query.filter(GeoPlot.name.like(_PREFIX + '%'))]
        if plots:
            GeoJournal.query.filter(GeoJournal.target_id.in_(plots)).delete(
                synchronize_session=False)
        GeoPlot.query.filter(GeoPlot.name.like(_PREFIX + '%')).delete(synchronize_session=False)
        GeoFacility.query.filter(GeoFacility.name.like(_PREFIX + '%')).delete(
            synchronize_session=False)
        if maps:
            GeoShape.query.filter(GeoShape.geo_id.in_(maps)).delete(synchronize_session=False)
        GeoMap.query.filter(GeoMap.name.like(_PREFIX + '%')).delete(synchronize_session=False)
        db.session.commit()

    def _join_group(self, role='Editor'):
        from aot.databases.models import UserGroup, UserGroupMember, User
        group = UserGroup.query.filter_by(name=_PREFIX + 'Group').first()
        user = db.session.get(User, self.users[role][0])
        db.session.add(UserGroupMember(group_uuid=group.unique_id, user_uuid=user.unique_id))
        db.session.commit()


#: (이름, 요청을 만드는 함수 r -> (method, url, kwargs)). 허용 쪽에서 처리기가
#: 진짜 일을 하는 라우트(함수 켜기·시운전)는 아래에서 그 일만 가짜로 둔다.
_CASES = (
    ('zone_hidden_rows', lambda r: ('post', '/api/geo/zone/%s/hidden_rows' % r['zone'],
                                    {'json': {'hidden_rows': []}})),
    ('zone_rep_key', lambda r: ('post', '/api/geo/zone/%s/rep_key' % r['zone'],
                                {'json': {'key': None}})),
    ('zone_photo', lambda r: ('post', '/api/geo/zone/%s/photo' % r['zone'], {})),
    ('zone_output_order', lambda r: ('post', '/api/geo/zone/%s/output_order' % r['zone'],
                                     {'json': {'order': []}})),
    ('shape_description', lambda r: ('post', '/api/geo/shape/%s/description' % r['zone'],
                                     {'json': {'description': 'd'}})),
    ('facility_hidden_rows', lambda r: ('post', '/api/aot/facility/%s/hidden_rows' % r['fac'],
                                        {'json': {'hidden_rows': []}})),
    ('facility_rep_key', lambda r: ('post', '/api/aot/facility/%s/rep_key' % r['fac'],
                                    {'json': {'key': None}})),
    ('facility_info', lambda r: ('post', '/api/aot/facility/%s/info' % r['fac'],
                                 {'json': {'description': 'd'}})),
    ('facility_photo', lambda r: ('post', '/api/aot/facility/%s/photo' % r['fac'], {})),
    ('commissioning_start', lambda r: ('post',
                                       '/api/geo/facility/%s/commissioning/start' % r['fac'],
                                       {'json': {'actuator_ids': []}})),
    ('commissioning_verdict', lambda r: ('post',
                                         '/api/geo/facility/%s/commissioning/x/verdict' % r['fac'],
                                         {'json': {'actuator_id': 'a', 'verdict': 'ok'}})),
    ('function_activate', lambda r: ('post', '/api/geo/function/custom/%s/activate' % r['fn'],
                                     {'json': {'active': False}})),
    ('coordinator_reference_plot', lambda r: (
        'post', '/api/geo/coordinator/%s/reference-plot' % r['fn'], {'json': {'plot_uuid': ''}})),
    ('journal_create', lambda r: ('post', '/geo/journal', {'json': {
        'target_type': 'plot', 'target_id': r['plot'], 'start': '2026-12-01',
        'end': '2026-12-02'}})),
    ('journal_delete', lambda r: ('delete', '/geo/journal/%s' % r['journal'], {})),
)


class TestRemainingGeoWritesScope(_GeoFixture):

    def _call(self, case, r):
        method, url, kwargs = case(r)
        # 허용 쪽에서 진짜로 장치를 움직이거나 일지를 짓는 부분만 가짜로 둔다 —
        # 이 시험은 그룹 판정을 보지 처리 결과를 보지 않는다.
        with mock.patch('aot.aot_flask.utils.utils_controller.controller_deactivate',
                        return_value=[{'success': True}]), \
                mock.patch('aot.functions.utils.env_control.commissioning.start_check',
                           return_value='chk'), \
                mock.patch('aot.aot_flask.geo.plot_journal.start_journal_build',
                           return_value=None):
            resp = getattr(self.client, method)(url, **kwargs)
        self._clear_cache()
        return resp

    def test_out_of_group_editor_is_refused(self):
        self._login('Editor')
        for name, case in _CASES:
            with self.subTest(route=name):
                resp = self._call(case, self.s)
                self.assertEqual(resp.status_code, 403, (name, resp.get_data(as_text=True)[:200]))
                body = resp.get_json(silent=True) or {}
                self.assertIn(body.get('reason_code', 'group_scope'), ('group_scope',), name)

    def test_in_group_editor_is_not_refused_by_scope(self):
        self._join_group()
        self._login('Editor')
        for name, case in _CASES:
            with self.subTest(route=name):
                resp = self._call(case, self.s)
                self.assertNotEqual(resp.status_code, 403,
                                    (name, resp.get_data(as_text=True)[:200]))

    def test_unscoped_targets_stay_open(self):
        self._login('Editor')
        for name, case in _CASES:
            with self.subTest(route=name):
                resp = self._call(case, self.f)
                self.assertNotEqual(resp.status_code, 403,
                                    (name, resp.get_data(as_text=True)[:200]))

    def test_refused_writes_change_nothing(self):
        from aot.databases.models import CustomController, GeoShape
        from aot.databases.models.geo_journal import GeoJournal
        self._login('Editor')
        self._call(dict(_CASES)['shape_description'], self.s)
        self._call(dict(_CASES)['journal_delete'], self.s)
        self._call(dict(_CASES)['coordinator_reference_plot'], self.s)
        db.session.remove()
        zone = GeoShape.query.filter_by(unique_id=self.s['zone']).first()
        self.assertNotIn('description', (zone.feature or {}).get('properties') or {})
        self.assertIsNotNone(GeoJournal.query.filter_by(unique_id=self.s['journal']).first())
        fn = CustomController.query.filter_by(unique_id=self.s['fn']).first()
        self.assertNotIn('source_plot_id', fn.custom_options or '')

    def test_reference_plot_on_another_groups_map_is_refused(self):
        """코디네이터는 열려 있어도, 남의 지도 구획을 기준으로 삼지 못한다."""
        self._login('Editor')
        resp = self.client.post('/api/geo/coordinator/%s/reference-plot' % self.f['fn'],
                                json={'plot_uuid': self.s['plot']})
        self.assertEqual(resp.status_code, 403, resp.get_json())

    def test_journal_ai_tool_is_refused_at_write_time(self):
        """AI·MCP 로 묶인 `create_plot_journal` 도 일지 행을 만들기 전에 막힌다."""
        from aot.aot_flask.access import write_scope
        from aot.databases.models.geo_journal import GeoJournal
        from aot.tools.aot_data_tool_service import AoTDataToolService
        before = GeoJournal.query.filter_by(target_id=self.s['plot']).count()
        with mock.patch('aot.aot_flask.geo.plot_journal.estimate_journal_cost',
                        return_value={'ok': True}), \
                mock.patch('aot.aot_flask.geo.plot_journal.start_journal_build',
                           return_value=None):
            with self.assertRaises(write_scope.WriteScopeDenied):
                with write_scope.acting_as(self._user_uuid('Editor'),
                                           tool='create_plot_journal'):
                    AoTDataToolService.create_plot_journal(
                        target_type='plot', target_id=self.s['plot'],
                        start='2026-12-01', end='2026-12-02')
        db.session.rollback()
        db.session.remove()
        self.assertEqual(GeoJournal.query.filter_by(target_id=self.s['plot']).count(), before)

    def _user_uuid(self, role):
        from aot.databases.models import User
        return db.session.get(User, self.users[role][0]).unique_id


class TestEstopStaysOpen(_GeoFixture):
    """비상정지는 그룹 밖 사용자도 누를 수 있다(사용자 결정 2026-12-21).

    멈추는 쪽은 안전하고 되돌릴 수 있지만, 비상시에 못 멈추는 것은 되돌릴 수 없다.
    다시 움직이는 길(`function_state`·`control`)은 따로 있고, 그쪽은 그룹 판정을
    그대로 받는다 — 정지 해제 전용 라우트는 없다(코디네이터 보류는 60초 뒤 스스로 풀린다).
    """

    def test_out_of_group_editor_can_estop_but_not_resume(self):
        self._login('Editor')
        daemon = mock.MagicMock()
        daemon.module_function.return_value = (1, 'not running')
        with mock.patch('aot.aot_client.DaemonControl', return_value=daemon):
            resp = self.client.post('/api/aot/facility/%s/estop' % self.s['fac'],
                                    json={'confirm': 'STOP'})
        self._clear_cache()
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:200])
        for url, body in (
                ('/api/aot/facility/%s/function_state' % self.s['fac'], {'action': 'activate'}),
                ('/api/aot/facility/%s/control' % self.s['fac'],
                 {'slot_key': 'x', 'action': 'on'}),
                ('/api/aot/facility/%s/setpoints' % self.s['fac'], {})):
            with self.subTest(url=url):
                r = self.client.post(url, json=body)
                self._clear_cache()
                self.assertEqual(r.status_code, 403, r.get_data(as_text=True)[:200])


class TestDesignDeltaStaysOnItsMap(_GeoFixture):
    """설계 화면 일괄 저장(`/api/geo/overlays/delta`)의 지우기는 그 지도 도형만 —
    남의 지도 시설 도형 id 를 보내도 그 시설이 지워지지 않는다."""

    def test_delete_ids_from_another_map_do_not_cascade(self):
        from aot.databases.models import GeoFacility, GeoShape
        other_shape = GeoShape.query.filter_by(unique_id=self.s['fac_shape']).first()
        self._login('Editor')
        resp = self.client.post('/api/geo/overlays/delta',
                                json={'map_uuid': self.f['map'], 'upserts': [],
                                      'deletes': [other_shape.id]})
        self.assertNotEqual(resp.status_code, 403, resp.get_json())
        db.session.remove()
        self.assertIsNotNone(GeoFacility.query.filter_by(unique_id=self.s['fac']).first())
        self.assertIsNotNone(GeoShape.query.filter_by(unique_id=self.s['fac_shape']).first())


# --------------------------------------------------------------------------
# 가드 — 지도 쓰기 라우트는 판정 목록이나 제외 목록에 있어야 한다
# --------------------------------------------------------------------------
_WRITE_METHODS = {'POST', 'PUT', 'PATCH', 'DELETE'}

#: 쓰기 전에 그룹 스코프를 보는 라우트(엔드포인트 이름). 소스에 판정 호출이
#: 실제로 있는지도 아래에서 확인한다.
COVERED = frozenset({
    # 시설
    'routes_geo.api_facility_save', 'routes_geo.api_facility_save_section',
    'routes_geo.api_facility_delete', 'routes_geo.api_facility_apply',
    'routes_geo.api_facility_clone', 'routes_geo.api_facility_actuator_order',
    'routes_geo.api_facility_bay_capacity', 'routes_geo.api_facility_control',
    'routes_geo.api_facility_function_state', 'routes_geo.api_facility_setpoints',
    'routes_geo.api_facility_hidden_rows', 'routes_geo.api_facility_info',
    'routes_geo.api_facility_photo', 'routes_geo.api_facility_rep_key',
    'routes_geo.api_commissioning_start', 'routes_geo.api_commissioning_verdict',
    'routes_general.api_geo_facility_attach_model',
    'routes_general.api_geo_facility_detach_model',
    # 지도·도형
    'api.geo_geo_designs', 'api.geo_geo_design_detail', 'api.geo_geo_map_restore_original',
    'api.geo_geo_overlays', 'routes_geo.api_geo_overlays_delta',
    'api.geo_geo_binding_resource', 'api.geo_geo_binding_detail',
    'api.geo_geo_device_location', 'routes_geo.api_device_split_apply',
    'routes_geo.api_geo_import_gg_parks', 'routes_geo.api_geo_map_site_order_save',
    'routes_geo.api_geo_parcel_save_as_site',
    'routes_geo.api_geo_water_net_terrain_switch_activate',
    'routes_geo.api_geo_water_net_terrain_switch_preview',
    'routes_geo.api_geo_water_net_terrain_switch_revert',
    'routes_geo.api_geo_zone_hidden_rows', 'routes_geo.api_geo_zone_rep_key',
    'routes_geo.api_geo_zone_photo', 'routes_geo.api_geo_zone_output_order',
    'routes_geo.api_geo_shape_description', 'routes_geo.api_geo_site_weather',
    # 장치·함수
    'routes_geo.api_geo_output_state', 'routes_geo.api_geo_function_activate',
    'routes_geo.api_coordinator_set_reference_plot', 'routes_geo.api_schedule_create',
    # 구획(경로의 <plot_uuid> 로 `_require_edit` 가 판정)
    'routes_geo.api_plot_save', 'routes_geo.api_plot_split_apply',
    'routes_geo.api_plot_delete', 'routes_geo.api_plot_copy', 'routes_geo.api_plot_end',
    'routes_geo.api_plot_layout_preview', 'routes_geo.api_plot_resources_apply',
    'routes_geo.api_plot_save_as_program', 'routes_geo.api_plot_schedule',
    'routes_geo.api_plot_schedule_shift', 'routes_geo.api_plot_stage_accept',
    'routes_geo.api_plot_stage_undo', 'routes_geo.api_plot_stage_guidance',
    'routes_geo.api_plot_stage_name', 'routes_geo.api_plot_stage_target',
    'routes_geo.api_plot_stage_add', 'routes_geo.api_plot_stage_remove',
    'routes_geo.api_plot_succeed', 'routes_geo.api_plot_work_path',
    'routes_geo.api_plot_work_path_export', 'routes_geo.api_plot_work_path_save',
    'routes_geo.api_work_path_delete', 'routes_geo.api_work_path_upload',
    # 일지(붙은 자리로 판정)
    'routes_geo.geo_journal_create', 'routes_geo.geo_journal_delete',
})

#: 그룹 판정을 하지 않는 지도 쓰기 라우트와 그 이유. 이유 없이 넣지 말 것.
EXEMPT = {
    'routes_geo.api_facility_estop': 'user decision 2026-12-21: stays open to out-of-group '
                                     'users; stopping is the safe, reversible direction, being '
                                     'unable to stop in an emergency is not '
                                     '(TestEstopStaysOpen)',
    'routes_geo.api_facility_compute': 'preview only, writes nothing',
    'routes_geo.api_plot_zone_options': 'computes options, writes nothing',
    'routes_geo.api_plots_history': 'read via POST (geometry in body)',
    'routes_geo.api_geo_link_status': 'read via POST (id list)',
    'routes_geo.api_geo_output_states': 'read via POST (id list)',
    'routes_geo.api_geo_output_runtimes': 'read via POST (id list)',
    'routes_geo.api_geo_parcel_from_address': 'lookup, writes nothing',
    'routes_geo.api_geo_parcel_from_csv': 'parses an upload, writes nothing',
    'routes_geo.api_geo_generate_pipes': 'computes pipe geometry, writes nothing',
    'routes_geo.api_tools_kma_lookup': 'grid lookup, writes nothing',
    'api.geo_geo_search': 'address search, writes nothing',
    'api.geo_geo_route': 'route calculation, writes nothing',
    'api.geo_geo_favorites': "user's own favourites, not on a map",
    'api.geo_geo_favorite_item': "user's own favourites, not on a map",
    'api.geo_geo_favorite_move': "user's own favourites, not on a map",
    'api.geo_geo_saved_routes': "user's own saved routes, not on a map",
    'api.geo_geo_saved_route_item': "user's own saved routes, not on a map",
    'routes_geo.api_geo_settings': 'install-wide map settings (admin role check)',
    'routes_geo.page_settings': 'install-wide map settings page',
    'routes_general.api_geo_length_unit': 'install-wide display unit',
    'routes_geo.page_layer_submit': 'GeoLayer is install-wide, not on a map',
    'routes_geo.page_layer_save_layout': 'GeoLayer is install-wide, not on a map',
    'routes_geo.api_geo_overlay_image_upload': 'GeoLayer is install-wide, not on a map',
    'routes_geo.api_geo_overlay_image_save': 'GeoLayer is install-wide, not on a map',
    'routes_geo.api_geo_model3d_upload': 'GeoLayer is install-wide, not on a map',
    'routes_geo.api_geo_model3d_save': 'GeoLayer is install-wide, not on a map',
    'routes_geo.api_geo_model3d_build_start': 'GeoLayer is install-wide, not on a map',
    'routes_geo.api_geo_model3d_build_align': 'GeoLayer is install-wide, not on a map',
    'routes_geo.api_geo_model3d_build_cancel': 'GeoLayer is install-wide, not on a map',
    'routes_geo.api_geo_model3d_build_engine': 'GeoLayer is install-wide, not on a map',
    'routes_geo.api_geo_model3d_build_server': 'GeoLayer is install-wide, not on a map',
    'routes_geo.api_geo_model3d_build_source': 'GeoLayer is install-wide, not on a map',
    'routes_geo.api_geo_model3d_build_source_clear': 'GeoLayer is install-wide, not on a map',
    'routes_general.api_geo_model_assets_create': 'install-wide 3D asset library',
    'routes_general.api_geo_model_asset_update': 'install-wide 3D asset library',
    'routes_general.api_geo_model_asset_delete': 'install-wide 3D asset library',
    'routes_general.api_geo_model_asset_preview': 'install-wide 3D asset library',
    'routes_geo.equipment_pack_import': 'install-wide equipment catalogue',
    'routes_geo.equipment_products_create': 'install-wide equipment catalogue',
    'routes_geo.equipment_product_update': 'install-wide equipment catalogue',
    'routes_geo.equipment_product_delete': 'install-wide equipment catalogue',
    'routes_geo.equipment_product_duplicate': 'install-wide equipment catalogue',
    'routes_geo.equipment_product_photo_add': 'install-wide equipment catalogue',
    'routes_geo.equipment_product_photo_remove': 'install-wide equipment catalogue',
    'routes_geo.api_program_create': 'crop programs are templates, not on a map',
    'routes_geo.api_program_update': 'crop programs are templates, not on a map',
    'routes_geo.api_program_delete': 'crop programs are templates, not on a map',
    'routes_geo.api_program_clone': 'crop programs are templates, not on a map',
}

#: 판정 호출로 인정하는 이름들. 맨 `_require_edit()` 는 역할만 보므로 경로에
#: `<plot_uuid>` 가 있을 때만 인정한다.
_SCOPE_CALL = re.compile(
    r'scope\.(can_operate\w*|refusal_response|deny_message)|write_scope\.|'
    r'_facility_scope_denied|_facility_map_scope_denied|_facility_write_scope_denied|'
    r'_binding_scope_denied|_terrain_switch_guard|human_task_write_denied|'
    r'_scope_target_guard|_require_edit\(\w')


def _is_geo_route(rule, module):
    return (rule.rule.startswith(('/api/geo', '/geo', '/api/aot/facility'))
            or 'geo' in module.rsplit('.', 1)[-1])


def _src(obj):
    """감싼 것(데코레이터·partial)을 벗겨 소스를 읽는다. 없으면 ''."""
    while hasattr(obj, '__wrapped__') or hasattr(obj, 'func'):
        obj = getattr(obj, '__wrapped__', None) or obj.func
    try:
        return inspect.getsource(obj)
    except (TypeError, OSError):
        return ''


def _source_of(app, rule):
    view = app.view_functions[rule.endpoint]
    view_class = getattr(view, 'view_class', None)
    if view_class is not None:
        methods = set(rule.methods) & _WRITE_METHODS
        return view_class.__module__, ''.join(
            _src(getattr(view_class, m.lower()))
            for m in methods if hasattr(view_class, m.lower()))
    inner = view
    while hasattr(inner, '__wrapped__') or hasattr(inner, 'func'):
        inner = getattr(inner, '__wrapped__', None) or inner.func
    return getattr(inner, '__module__', '') or '', _src(view)


class TestEveryGeoWriteRouteIsClassified(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from aot.aot_flask.app import create_app
        from aot.tests._live_db_guard import refuse_live_db
        refuse_live_db()
        cls.app = create_app()

    def _geo_write_routes(self):
        out = {}
        for rule in self.app.url_map.iter_rules():
            if not set(rule.methods) & _WRITE_METHODS:
                continue
            module, src = _source_of(self.app, rule)
            if _is_geo_route(rule, module):
                out.setdefault(rule.endpoint, (rule, src))
        return out

    def test_every_geo_write_route_is_covered_or_exempt(self):
        routes = self._geo_write_routes()
        unknown = sorted(e for e in routes if e not in COVERED and e not in EXEMPT)
        self.assertEqual(unknown, [], 'new geo write route: add a group-scope check and list '
                                      'it in COVERED, or list it in EXEMPT with a reason')
        stale = sorted((COVERED | set(EXEMPT)) - set(routes))
        self.assertEqual(stale, [], 'listed routes that no longer exist')
        self.assertEqual(COVERED & set(EXEMPT), set())

    def test_covered_routes_really_call_a_scope_check(self):
        missing = []
        for endpoint, (rule, src) in self._geo_write_routes().items():
            if endpoint not in COVERED:
                continue
            by_path_plot = '<string:plot_uuid>' in rule.rule and '_require_edit()' in src
            if not (_SCOPE_CALL.search(src) or by_path_plot):
                missing.append(endpoint)
        self.assertEqual(sorted(missing), [])

    def test_every_exemption_has_a_reason(self):
        self.assertEqual([e for e, why in EXEMPT.items() if not (why or '').strip()], [])
