# -*- coding: utf-8 -*-
"""앱 전역 템플릿 컨텍스트(`routes_static.inject_variables`)는 렌더마다 한 번.

`inject_variables` 는 routes_static 의 `app_context_processor` 로 모든 렌더에 실린다.
블루프린트마다 같은 함수를 자기 context_processor 에서 다시 부르면 권한·테마·지도
설정·대시보드 목록을 렌더마다 두 번 계산했다(페이지당 SQL 약 12문). 여기서는
블루프린트마다 그 블루프린트의 주소로 컨텍스트를 만들고 권한 확인 횟수를 센다 —
`inject_variables` 가 묻는 권한은 셋이므로 한 번이면 3, 두 번이면 6 이다.
"""
import unittest
import uuid
from unittest import mock

BLUEPRINTS = ('routes_access', 'routes_admin', 'routes_dashboard', 'routes_device',
              'routes_function', 'routes_geo', 'routes_input', 'routes_method',
              'routes_output', 'routes_page', 'routes_remote_admin', 'routes_settings',
              'routes_tab')


class TestTemplateContextOnce(unittest.TestCase):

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
        from aot.databases.models import Misc, Role, User
        self.tag = 'zz_ctx_' + uuid.uuid4().hex[:6]
        role = Role(name=self.tag, edit_settings=True, edit_controllers=True,
                    view_settings=True, view_stats=True, view_logs=True, edit_users=False)
        db.session.add(role)
        db.session.commit()
        self.user = User(name=self.tag, role_id=role.id, is_enabled=True)
        db.session.add(self.user)
        self.made_misc = None
        if Misc.query.first() is None:          # the context reads it; the test DB may lack it
            self.made_misc = Misc()
            db.session.add(self.made_misc)
        db.session.commit()

    def tearDown(self):
        from aot.aot_flask.extensions import db
        from aot.databases.models import Misc, Role, User
        db.session.rollback()
        User.query.filter(User.name == self.tag).delete()
        Role.query.filter(Role.name == self.tag).delete()
        if self.made_misc is not None:
            Misc.query.filter(Misc.id == self.made_misc.id).delete()
        db.session.commit()
        db.session.remove()

    def _url_of(self, blueprint):
        """A GET URL of that blueprint (only the request's blueprint matters here)."""
        rules = [r for r in self.app.url_map.iter_rules()
                 if r.endpoint.startswith(blueprint + '.') and 'GET' in r.methods
                 and not r.endpoint.endswith('.static')]
        rules.sort(key=lambda r: len(r.arguments))
        if not rules:
            self.fail('no GET route for ' + blueprint)
        adapter = self.app.url_map.bind('localhost')
        return adapter.build(rules[0].endpoint, {a: 'x' for a in rules[0].arguments})

    def test_each_blueprint_builds_the_global_context_once(self):
        import flask_login
        from aot.aot_flask import routes_static
        for bp in BLUEPRINTS:
            url = self._url_of(bp)
            with self.app.test_request_context(url):
                from flask import request
                self.assertEqual(request.blueprint, bp, url)
                flask_login.login_user(self.user)
                ctx = {}
                with mock.patch.object(routes_static, 'user_has_permission',
                                       wraps=routes_static.user_has_permission) as perm:
                    self.app.update_template_context(ctx)
                self.assertEqual(perm.call_count, 3, (bp, url))
                self.assertIn('dashboards', ctx, bp)          # the global context is still there
                self.assertIn('geo_config', ctx, bp)

    def test_equipment_and_model_asset_pages_do_not_rebuild_it(self):
        from aot.aot_flask import routes_general, routes_static
        for view, url in ((routes_general.geo_equipment_library_page, '/geo/equipment_library'),
                          (routes_general.geo_model_assets_page, '/geo/model_assets')):
            with self.app.test_request_context(url), \
                    mock.patch.object(routes_static, 'inject_variables') as built, \
                    mock.patch.object(routes_general, 'render_template', return_value='') as render, \
                    mock.patch('flask_login.utils._get_user', return_value=self.user):
                view.__wrapped__() if hasattr(view, '__wrapped__') else view()
            built.assert_not_called()
            self.assertTrue(render.called, url)
