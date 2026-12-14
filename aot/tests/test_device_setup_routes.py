# -*- coding: utf-8 -*-
"""장치 고르는 창의 설치 흐름 API (`routes_admin.admin_device_setup_*`).

  * 설치 시작(POST)은 edit_controllers 가 있어야 한다 — root 로 apt/pip 를 돌리고
    데몬·웹을 재시작한다. 없으면 403 이고 설치를 부르지 않는다.
  * 고르는 창이 내놓는 종류만 받는다(임의 문자열을 설치기로 넘기지 않는다).
  * 준비 상태는 준비 안 된 것만 싣고, 실패한 상태에는 설치 기록 끝을 붙인다.
  * input·output 고르는 창 데이터에 이 주소들이 실린다.
"""
import os
import tempfile
import unittest
from unittest import mock


class _Fixture(unittest.TestCase):
    """routes_admin 블루프린트만 등록한 임시 앱 (임시 sqlite, 라이브 DB 미사용)."""

    def setUp(self):
        from flask import Blueprint, Flask
        import flask_login
        from flask_babel import Babel

        from aot.aot_flask.extensions import db, csrf
        import aot.databases.models  # noqa: F401
        from aot.databases.models import Role, User
        from aot.aot_flask import routes_admin

        self._tmp = tempfile.TemporaryDirectory()
        app = Flask(__name__)
        app.config.update(
            SQLALCHEMY_DATABASE_URI='sqlite:///' + os.path.join(self._tmp.name, 't.db'),
            SQLALCHEMY_TRACK_MODIFICATIONS=False, SECRET_KEY='s', WTF_CSRF_ENABLED=False,
            TESTING=True, SESSION_PROTECTION=None)
        db.init_app(app)
        csrf.init_app(app)
        Babel(app)
        app.register_blueprint(routes_admin.blueprint)
        general = Blueprint('routes_general', __name__)

        @general.route('/')
        def home():
            return 'home'
        app.register_blueprint(general)

        lm = flask_login.LoginManager()
        lm.init_app(app)

        @lm.user_loader
        def load(user_id):
            uid, _sep, token = str(user_id or '').partition('|')
            user = User.query.filter(User.id == uid).first()
            return user if user and user.verify_session_auth_hash(token) else None

        self.app = app
        with app.app_context():
            db.create_all()
            editor = Role(); editor.name = 'Editor'; editor.edit_controllers = True
            guest = Role(); guest.name = 'Guest'; guest.edit_controllers = False
            db.session.add_all([editor, guest]); db.session.commit()
            self.ids = {}
            for name, role in (('editor', editor), ('guest', guest)):
                u = User(); u.name = name; u.email = name + '@example.com'
                u.is_enabled = True; u.is_approved = True; u.role_id = role.id
                u.set_password('correct horse battery staple')
                db.session.add(u); db.session.commit()
                self.ids[name] = u.get_id()
        self.client = app.test_client()
        p = mock.patch('aot.utils.device_setup.module_types', return_value=['NEEDS', 'OK'])
        p.start(); self.addCleanup(p.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def login(self, name):
        with self.client.session_transaction() as sess:
            sess['_user_id'] = self.ids[name]
            sess['_fresh'] = True


class TestInstall(_Fixture):

    def test_guest_is_refused_and_nothing_installs(self):
        self.login('guest')
        with mock.patch('aot.utils.device_setup.start_install') as start:
            resp = self.client.post('/admin/device_setup/install/input/NEEDS')
        self.assertEqual(resp.status_code, 403)
        start.assert_not_called()

    def test_not_logged_in_is_refused(self):
        with mock.patch('aot.utils.device_setup.start_install') as start:
            resp = self.client.post('/admin/device_setup/install/input/NEEDS')
        self.assertNotEqual(resp.status_code, 200)
        start.assert_not_called()

    def test_editor_starts_install(self):
        self.login('editor')
        with mock.patch('aot.utils.device_setup.start_install',
                        return_value={'started': True, 'dependencies': ['pkg']}) as start:
            resp = self.client.post('/admin/device_setup/install/input/NEEDS')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {'started': True, 'dependencies': ['pkg']})
        start.assert_called_once_with('NEEDS')

    def test_unknown_type_or_kind_is_refused(self):
        self.login('editor')
        with mock.patch('aot.utils.device_setup.start_install') as start:
            self.assertEqual(self.client.post(
                '/admin/device_setup/install/input/rm -rf').status_code, 400)
            self.assertEqual(self.client.post(
                '/admin/device_setup/install/function/NEEDS').status_code, 400)
        start.assert_not_called()

    def test_get_is_not_allowed(self):
        self.login('editor')
        self.assertEqual(self.client.get('/admin/device_setup/install/input/NEEDS').status_code, 405)


class TestAdminDependencyInstall(_Fixture):
    """The older admin-page installer runs as root too: same permission."""

    def _post(self):
        with mock.patch('aot.aot_flask.routes_admin.threading.Thread') as thread, \
                mock.patch('aot.aot_flask.routes_admin.utils_general.return_dependencies',
                           return_value=([('pkg', 'pkg', 'pip-pypi')], [], {})), \
                mock.patch('aot.aot_flask.routes_admin.DEPENDENCY_INIT_FILE',
                           os.path.join(self._tmp.name, '.dependency')):
            resp = self.client.post('/admin/dependency_install/NEEDS')
        return resp, thread

    def test_guest_is_refused_and_nothing_installs(self):
        self.login('guest')
        resp, thread = self._post()
        self.assertEqual(resp.status_code, 403)
        thread.assert_not_called()

    def test_editor_starts_install(self):
        self.login('editor')
        resp, thread = self._post()
        self.assertEqual(resp.status_code, 200)
        thread.assert_called_once()

    def test_get_is_not_allowed(self):
        self.login('editor')
        self.assertEqual(self.client.get('/admin/dependency_install/NEEDS').status_code, 405)


class TestDockerDependencyPath(unittest.TestCase):
    """In Docker, installed driver packages live on the shared aot_local volume."""

    def _sys_path(self, env):
        import subprocess
        import sys
        out = subprocess.run(
            [sys.executable, '-c', 'import aot.config as c, sys, json;'
             'print(json.dumps([c.DEPENDENCY_PYTHON_USERBASE, sys.path]))'],
            env=env, capture_output=True, text=True, check=True,
            cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        import json
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_docker_adds_user_site_after_image_site(self):
        import sys
        with tempfile.TemporaryDirectory() as local:
            env = dict(os.environ, DOCKER_CONTAINER='TRUE', AOT_LOCAL_DIR=local)
            base, path = self._sys_path(env)
        self.assertEqual(base, os.path.join(local, 'python'))
        site_dir = os.path.join(local, 'python', 'lib',
                                'python{}.{}'.format(*sys.version_info[:2]), 'site-packages')
        self.assertIn(site_dir, path)
        image_site = [p for p in path if p.endswith('site-packages') and p != site_dir]
        self.assertTrue(image_site)
        self.assertGreater(path.index(site_dir), path.index(image_site[0]))

    def test_bare_metal_is_unchanged(self):
        env = {k: v for k, v in os.environ.items() if k not in ('DOCKER_CONTAINER',)}
        base, _ = self._sys_path(env)
        self.assertIsNone(base)


class TestReadinessAndStatus(_Fixture):

    def _status(self, module, sections=None):
        return ({'ready': False, 'missing': ['pkg'], 'installing': False} if module == 'NEEDS'
                else {'ready': True, 'missing': [], 'installing': False})

    def test_readiness_lists_only_missing(self):
        self.login('guest')
        with mock.patch('aot.utils.device_setup.dependency_status', side_effect=self._status), \
                mock.patch('aot.aot_flask.utils.utils_general.dependency_sections', return_value=[]), \
                mock.patch('aot.utils.dependency_install.install_in_progress', return_value=False):
            body = self.client.get('/admin/device_setup/readiness/input').get_json()
        self.assertEqual(body, {'missing': {'NEEDS': ['pkg']}, 'installing': False,
                                'can_install': False})

    def test_failed_status_carries_log(self):
        self.login('editor')
        with mock.patch('aot.utils.device_setup.dependency_status', side_effect=self._status), \
                mock.patch('aot.utils.device_setup.dependency_log_tail', return_value=['boom']):
            body = self.client.get('/admin/device_setup/status/input/NEEDS').get_json()
            ok = self.client.get('/admin/device_setup/status/input/OK').get_json()
        self.assertEqual(body['log'], ['boom'])
        self.assertNotIn('log', ok)

    def test_picker_data_carries_setup_urls(self):
        from aot.aot_flask.utils import utils_device_catalog as cat
        with self.app.test_request_context('/'):
            setup = cat._setup_data('output')
        self.assertEqual(setup['install'], '/admin/device_setup/install/output/__M__')
        self.assertEqual(setup['page'], '/admin/dependencies/__M__')
        self.assertTrue(setup['l']['install_add'])


if __name__ == '__main__':
    unittest.main()
