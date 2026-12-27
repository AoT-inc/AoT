# coding=utf-8
"""Silent-failure sweep (2026-12, web/import-export/camera side).

Each test injects a concrete failure (monkeypatch/fakes only: no DB, no
daemon, no network) and asserts the caller/user/record is told about it.
Today the code reports success instead, so every test is
xfail(strict=True): when a defect is fixed its test starts passing and
strict xfail turns that into a failure, forcing the marker to be removed.
"""
import contextlib
import os
import sys
import types
import zipfile

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))


@pytest.fixture
def babel_app():
    from flask import Flask
    from flask_babel import Babel
    app = Flask(__name__)
    app.config['SECRET_KEY'] = 'sfs-2612'
    app.config['TESTING'] = True
    Babel(app)
    with app.app_context():
        yield app


# --------------------------------------------------------------------- SFW-1
def test_sfw1_settings_export_without_database_is_not_success(monkeypatch, tmp_path):
    from aot.utils import tools

    monkeypatch.setattr(tools, 'SQL_DATABASE_AOT', str(tmp_path / 'missing' / 'aot.db'))
    monkeypatch.setattr(tools, 'UPLOAD_DIRECTORIES', [])
    for name in ('PATH_FUNCTIONS_CUSTOM', 'PATH_ACTIONS_CUSTOM', 'PATH_INPUTS_CUSTOM',
                 'PATH_OUTPUTS_CUSTOM', 'PATH_WIDGETS_CUSTOM', 'PATH_USER_SCRIPTS',
                 'PATH_TEMPLATE_USER', 'PATH_PYTHON_CODE_USER'):
        monkeypatch.setattr(tools, name, str(tmp_path / 'none' / name))

    status, data = tools.create_settings_export()

    names = zipfile.ZipFile(data).namelist() if status == 0 else []
    assert 'aot.db' not in names  # the failure really happened
    assert status != 0, "a backup without aot.db was reported as success"


# --------------------------------------------------------------------- SFW-2
def test_sfw2_import_thread_failure_not_logged_as_completed(monkeypatch, tmp_path):
    from aot.aot_flask.utils import utils_export

    log = []
    calls = []
    monkeypatch.setattr(utils_export, 'append_to_log', lambda _f, line: log.append(line))
    monkeypatch.setattr(utils_export, 'cmd_output', lambda *a, **k: ('', '', 0))

    def boom():
        raise RuntimeError('widget html generation failed')
    monkeypatch.setattr(utils_export, 'generate_widget_html', boom)
    monkeypatch.setattr(utils_export, 'restart_daemon', lambda **k: calls.append('restart'))
    monkeypatch.setattr(utils_export, 'reload_frontend', lambda **k: calls.append('reload'))

    utils_export.thread_import_settings(str(tmp_path / 'tmp'))

    assert 'restart' not in calls  # the failure really cut the import short
    text = ''.join(log)
    assert 'Import settings completed' not in text, \
        "import log says completed although the daemon was never restarted"
    assert 'Import settings FAILED: widget html generation failed' in text


def test_sfw2_import_thread_success_logs_completed(monkeypatch, tmp_path):
    from aot.aot_flask.utils import utils_export

    log = []
    calls = []
    monkeypatch.setattr(utils_export, 'append_to_log', lambda _f, line: log.append(line))
    monkeypatch.setattr(utils_export, 'cmd_output', lambda *a, **k: ('', '', 0))
    monkeypatch.setattr(utils_export, 'generate_widget_html', lambda: None)
    monkeypatch.setattr(utils_export, 'restart_daemon', lambda **k: calls.append('restart'))
    monkeypatch.setattr(utils_export, 'reload_frontend', lambda **k: calls.append('reload'))

    utils_export.thread_import_settings(str(tmp_path / 'tmp'))

    text = ''.join(log)
    assert calls == ['restart', 'reload']
    assert 'Import settings completed' in text and 'FAILED' not in text


# --------------------------------------------------------------------- SFW-3
def _sfw3_run(monkeypatch, tmp_path, ok):
    from aot.devices import camera as cam_mod
    from aot.aot_flask.camera.net_auth import SnapshotError
    from aot.utils import camera_retention, camera_liveness

    settings = types.SimpleNamespace(
        unique_id='cam-sfw3', id=1, name='cam', library='ip_snapshot',
        path_still='', path_timelapse='', path_video='',
        output_id='', output_duration=0, url_still='http://cam.invalid/snap.jpg',
        auth_username='', auth_password='', hflip=False, vflip=False, rotation=0,
        capture_settings={}, snapshot_verify=True)
    monkeypatch.setattr(cam_mod, 'db_retrieve_table_daemon', lambda *a, **k: settings)
    monkeypatch.setattr(cam_mod, 'PATH_CAMERAS', str(tmp_path))
    monkeypatch.setattr(camera_retention, 'capture_allowed', lambda: True)

    def snapshot(*a, **k):
        if not ok:
            raise SnapshotError('connection refused')
        return b'\xff\xd8jpeg'
    monkeypatch.setattr(cam_mod, 'fetch_snapshot', snapshot)
    monkeypatch.setattr(cam_mod, 'set_user_grp', lambda *a, **k: None)
    import aot.aot_flask.camera.camera_ip_snapshot as ips
    monkeypatch.setattr(ips, 'snapshot_headers', lambda s: {})
    monkeypatch.setattr(ips, 'snapshot_verify', lambda s: True)

    row = types.SimpleNamespace(still_last_file=None, still_last_ts=None,
                                is_activated=True, library='ip_snapshot',
                                capture_settings={'still': {'interval': 60}})

    class _Q:
        def filter(self, *a):
            return self

        def first(self):
            return row

    class _S:
        def query(self, *a):
            return _Q()

        def commit(self):
            pass

    @contextlib.contextmanager
    def fake_scope(_path):
        yield _S()
    monkeypatch.setattr(cam_mod, 'session_scope', fake_scope)

    return cam_mod.camera_record('photo', 'cam-sfw3'), row, camera_liveness


def test_sfw3_failed_capture_does_not_refresh_last_photo(monkeypatch, tmp_path):
    (path, filename), row, camera_liveness = _sfw3_run(monkeypatch, tmp_path, ok=False)

    assert (path, filename) == (None, None)  # the capture really failed
    state = camera_liveness.evaluate(row, frame_ts=0)['state']
    assert row.still_last_ts is None, (
        "failed capture stored as last photo; liveness=%s" % state)


def test_sfw3_successful_capture_records_last_photo(monkeypatch, tmp_path):
    (path, filename), row, _ = _sfw3_run(monkeypatch, tmp_path, ok=True)

    assert filename and os.path.exists(path)
    assert row.still_last_file == filename
    assert row.still_last_ts is not None


# --------------------------------------------------------------------- SFW-4
class _FakeController:
    unique_id = 'ctl-sfw4'
    is_activated = False


class _FakeModel:
    unique_id = 'ctl-sfw4'

    class query:  # noqa: N801 — mimics Model.query
        @staticmethod
        def filter(*a, **k):
            return types.SimpleNamespace(first=lambda: _FakeController)


@pytest.mark.xfail(strict=True, reason=(
    "SFW-4: controller_activate_deactivate(flash_message=False) drops the "
    "daemon's (1, msg) return; input_activate/pid_activate/trigger/"
    "conditional/function callers then report 'activated' as success"))
def test_sfw4_activate_failure_from_daemon_reaches_caller(monkeypatch, babel_app):
    from aot.aot_flask.utils import utils_general, utils_input
    from aot.aot_flask.access import scope

    monkeypatch.setattr(utils_general, 'user_has_permission', lambda *a, **k: True)
    monkeypatch.setattr(scope, 'can_operate_device', lambda *a, **k: True)
    monkeypatch.setattr(utils_general, 'Input', _FakeModel)
    monkeypatch.setattr(utils_general, 'check_for_valid_unit_and_conversion',
                        lambda _id, err: err)
    monkeypatch.setattr(utils_general, 'db',
                        types.SimpleNamespace(session=types.SimpleNamespace(commit=lambda: None)))

    class _Daemon:
        def controller_activate(self, _id):
            return 1, 'Input controller failed to start: driver import error'
    monkeypatch.setattr(utils_general, 'DaemonControl', _Daemon)
    monkeypatch.setattr(utils_input, 'input_activation_checks',
                        lambda _id: {"success": [], "info": [], "warning": [], "error": []})

    form = types.SimpleNamespace(input_id=types.SimpleNamespace(data='ctl-sfw4'))
    messages = utils_input.input_activate(form)

    assert messages['error'], (
        "daemon refused activation but the user got: %s" % messages['success'])


# --------------------------------------------------------------------- SFW-5
def _sfw5_apply(monkeypatch, babel_app, ret_off):
    import aot.databases.models as models
    import aot.aot_client as aot_client
    import aot.space.device_binding as device_binding
    from aot.aot_flask import routes_geo_facility as rgf

    monkeypatch.setattr(rgf.utils_general, 'user_has_permission', lambda *a, **k: True)
    monkeypatch.setattr(rgf.scope, 'can_operate', lambda *a, **k: True)

    facility = types.SimpleNamespace(unique_id='fac-sfw5')

    class _Facility:
        class query:  # noqa: N801
            @staticmethod
            def filter_by(**k):
                return types.SimpleNamespace(first=lambda: facility)
    monkeypatch.setattr(models, 'GeoFacility', _Facility)
    monkeypatch.setattr(device_binding, 'resolved_refs',
                        lambda f: (None, [{'kind': 'heater', 'device_uuid': 'out-1'}]))

    class _Daemon:
        def output_off(self, *a, **k):
            return ret_off

        def output_on(self, *a, **k):
            return 1, 'Output ON communication error: daemon not running'
    monkeypatch.setattr(aot_client, 'DaemonControl', _Daemon)

    view = rgf.api_facility_apply
    view = getattr(view, '__wrapped__', view)
    with babel_app.test_request_context(
            json={'horizon': 'now', 'commands': [{'kind': 'heater', 'action': 'off'}]}):
        resp = view('fac-sfw5')
    body = resp.get_json()

    return body


def test_sfw5_facility_apply_daemon_error_not_ok(monkeypatch, babel_app):
    body = _sfw5_apply(monkeypatch, babel_app,
                       (1, 'Output OFF communication error: daemon not running'))
    assert body['ok'] is False and body['applied'] == 0, \
        "daemon refused every command but response was %s" % body
    assert body['failed'][0]['reason'].startswith('Output OFF communication error')


@pytest.mark.parametrize('ret', [None, (0, 'ok'), 0])
def test_sfw5_facility_apply_success_unchanged(monkeypatch, babel_app, ret):
    body = _sfw5_apply(monkeypatch, babel_app, ret)
    assert body['ok'] is True and body['applied'] == 1 and body['failed'] == []
