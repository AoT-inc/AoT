# coding=utf-8
"""C3b S3b — parent runtime for cameras of a child AoT: relay, camera_record, daemon/recorder skips, proxies."""
import json
import os
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from aot.aot_flask.camera import camera_remote_aot as rem
from aot.aot_flask.camera.base_camera import BaseCamera
from aot.tests.camera_share_support import add_camera, hdr, make_world, share_app  # noqa: F401
from aot.utils.remote_aot_client import (
    RemoteAoTResponseError, RemoteAoTUnreachable)

from aot.tests.camera_remote_support import JPEG, FakeClient, _cam  # noqa: E402


@pytest.fixture(autouse=True)
def _clean():
    from aot.tests.camera_remote_support import stop_relay_threads
    rem.reset_state_for_tests()
    rem.Camera.camera_options.clear()
    yield
    stop_relay_threads(('live',))
    rem.Camera.camera_options.clear()
    rem.reset_state_for_tests()


@pytest.fixture
def client(monkeypatch):
    c = FakeClient()
    monkeypatch.setattr(rem, '_client', lambda camera: (c, 'c1'))
    return c


# ---- snapshot relay --------------------------------------------------------

def test_many_viewers_share_one_upstream_call_per_second(client):
    cam = _cam()
    results = [rem.snapshot(cam, now=100.0 + i * 0.01) for i in range(20)]
    assert client.snap_calls == 1
    assert all(r['data'] == JPEG for r in results)
    rem.snapshot(cam, now=101.5)                      # next second: asks again, with If-None-Match
    assert client.snap_calls == 2
    assert rem.snapshot_cached('rc1')['data'] == JPEG   # 304 keeps the cached bytes


def test_offline_keeps_last_frame_and_does_not_hammer_a_dead_child(client):
    cam = _cam()
    rem.snapshot(cam, now=10.0)
    client.snap_error = RemoteAoTUnreachable('down')
    first = rem.snapshot(cam, now=12.0)
    assert first['error'] == 'offline' and first['offline_since'] and first['data'] == JPEG
    calls = client.snap_calls
    for t in (12.5, 13.0, 15.0):
        rem.snapshot(cam, now=t)                      # inside the 5 s back-off
    assert client.snap_calls == calls
    client.snap_error = None
    back = rem.snapshot(cam, now=20.0)
    assert back['error'] is None and back['offline_since'] is None


def test_child_404_reads_as_no_longer_shared(client):
    from aot.utils.remote_aot_client import RemoteAoTNotFound
    err = RemoteAoTNotFound('gone'); err.status = 404; err.code = 'not_found'
    client.snap_error = err
    assert rem.snapshot(_cam(), now=1.0)['error'] == 'not_shared'


def test_child_429_is_rate_not_offline(client):
    err = RemoteAoTResponseError('slow'); err.status = 429; err.retry_after = 3.0
    client.snap_error = err
    out = rem.snapshot(_cam(), now=1.0)
    assert out['error'] == 'rate' and out['offline_since'] is None


# ---- MJPEG parser ----------------------------------------------------------

def test_iter_mjpeg_splits_by_content_length_across_chunks():
    f1, f2 = b'\xff\xd8a\xff\xd9', b'\xff\xd8bb\xff\xd9'
    body = (b'--frame\r\nContent-Length: %d\r\n\r\n' % len(f1) + f1 + b'\r\n'
            + b'--frame\r\nContent-Length: %d\r\n\r\n' % len(f2) + f2 + b'\r\n')
    chunks = [body[i:i + 7] for i in range(0, len(body), 7)]
    assert list(rem.iter_mjpeg(chunks)) == [f1, f2]


def test_iter_mjpeg_without_length_uses_jpeg_markers():
    body = b'--frame\r\n\r\n\xff\xd8x\xff\xd9\r\n--frame\r\n\r\n\xff\xd8y\xff\xd9'
    assert list(rem.iter_mjpeg([body])) == [b'\xff\xd8x\xff\xd9', b'\xff\xd8y\xff\xd9']


# ---- live relay: one upstream connection for N viewers ----------------------

def test_three_viewers_open_one_upstream_stream(client, monkeypatch):
    settings = _cam('live1')
    monkeypatch.setattr(rem, 'load_camera_settings', lambda uid, fallback=None: settings)
    rem.Camera.set_camera_options(settings)
    BaseCamera.thread.pop('live1', None)
    viewers = []

    def view():
        viewers.append(rem.Camera(unique_id='live1'))

    threads = [threading.Thread(target=view) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    try:
        assert len(viewers) == 3
        assert client.stream_calls == 1
        assert viewers[0].get_frame(timeout=3) == JPEG
    finally:
        BaseCamera.stop('live1')


def test_stream_429_falls_back_to_snapshots(client, monkeypatch):
    err = RemoteAoTResponseError('full'); err.status = 429; err.retry_after = 10.0
    client.stream_error = err
    settings = _cam('live2')
    monkeypatch.setattr(rem, 'load_camera_settings', lambda uid, fallback=None: settings)
    rem.Camera.set_camera_options(settings)
    BaseCamera.thread.pop('live2', None)
    viewer = rem.Camera(unique_id='live2')
    try:
        assert viewer.get_frame(timeout=3) == JPEG
        assert client.stream_calls == 1 and client.snap_calls >= 1
    finally:
        BaseCamera.stop('live2')


def test_relay_thread_stops_when_idle(client, monkeypatch):
    settings = _cam('live3')
    monkeypatch.setattr(rem, 'load_camera_settings', lambda uid, fallback=None: settings)
    BaseCamera.running['live3'] = True
    BaseCamera.last_access['live3'] = time.time() - 60
    assert rem.Camera.should_stop('live3')
    assert list(rem.Camera.frames('live3')) == []


# ---- camera_record ---------------------------------------------------------

def _record(tmp_path, monkeypatch, settings, kind='photo'):
    from aot.devices import camera as dev
    monkeypatch.setattr(dev, 'PATH_CAMERAS', str(tmp_path))
    monkeypatch.setattr(dev, 'db_retrieve_table_daemon', lambda *a, **k: settings)
    monkeypatch.setattr(dev, 'set_user_grp', lambda *a, **k: None)
    monkeypatch.setattr(dev, 'session_scope', mock.MagicMock())
    monkeypatch.setattr('aot.utils.camera_retention.capture_allowed', lambda: True)
    return dev.camera_record(kind, settings.unique_id)


def _rec_settings(tmp_path, **kw):
    return _cam(id=5, path_still=str(tmp_path), output_id=None, output_duration=3.0,
                path_timelapse='', path_video='', timelapse_start_time=None,
                timelapse_capture_number=None, **kw)


class CapClient(FakeClient):
    def __init__(self, result=None, error=None):
        super().__init__()
        self.result, self.error, self.captured = result or {'ref': 'camera:c1/x.jpg'}, error, 0

    def shared_capture(self, cid, read_timeout=None):
        self.captured += 1
        if self.error:
            raise self.error
        return self.result

    def shared_media_get(self, cid, ref, max_bytes=None, read_timeout=None):
        return JPEG


def test_camera_record_photo_writes_the_parent_file(tmp_path, monkeypatch):
    c = CapClient()
    monkeypatch.setattr(rem, '_client', lambda camera: (c, 'c1'))
    start = time.time()
    path, name = _record(tmp_path, monkeypatch, _rec_settings(tmp_path))
    assert open(os.path.join(path, name), 'rb').read() == JPEG
    assert c.captured == 1 and time.time() - start < 2      # no output_duration sleep for remote rows


def test_camera_record_refuses_timelapse_and_video(tmp_path, monkeypatch):
    c = CapClient()
    monkeypatch.setattr(rem, '_client', lambda camera: (c, 'c1'))
    for kind in ('timelapse', 'video'):
        assert _record(tmp_path, monkeypatch, _rec_settings(tmp_path), kind) == (None, None)
    assert c.captured == 0


def test_capture_refusal_is_kept_and_not_retried(tmp_path, monkeypatch):
    err = RemoteAoTResponseError('busy'); err.status = 409; err.code = 'busy'
    err.payload = {'error': 'busy', 'message': 'Capture already in progress'}
    c = CapClient(error=err)
    monkeypatch.setattr(rem, '_client', lambda camera: (c, 'c1'))
    assert _record(tmp_path, monkeypatch, _rec_settings(tmp_path)) == (None, None)
    assert c.captured == 1
    assert rem.refusal('rc1')['status'] == 409 and rem.refusal('rc1')['code'] == 'busy'


def test_capture_without_control_never_calls_the_child(tmp_path, monkeypatch):
    c = CapClient()
    monkeypatch.setattr(rem, '_client', lambda camera: (c, 'c1'))
    assert _record(tmp_path, monkeypatch, _rec_settings(tmp_path, control=False)) == (None, None)
    assert c.captured == 0 and rem.refusal('rc1')['status'] == 403


def test_pending_capture_waits_for_the_new_still(tmp_path, monkeypatch):
    class Pending(CapClient):
        def shared_media(self, cid, kind=None, limit=None, read_timeout=None, **kw):
            from aot.utils.timekit import iso_utc, utc_now
            return {'media': [{'ref': 'camera:c1/new.jpg', 'ts': iso_utc(utc_now()), 'kind': 'still'}]}
    c = Pending(result={'pending': True})
    monkeypatch.setattr(rem, '_client', lambda camera: (c, 'c1'))
    monkeypatch.setattr(time, 'sleep', lambda s: None)
    path, name = _record(tmp_path, monkeypatch, _rec_settings(tmp_path))
    assert os.path.exists(os.path.join(path, name))


# ---- skips: daemon timelapse + still schedule, recorder ---------------------

def test_recorder_never_runs_a_remote_camera():
    from aot.utils import camera_recorder as rc
    cam = _cam(capture_settings={'record': {'on': True}})
    assert rc.desired(cam, True, True) == (False, 'type')


def test_daemon_timelapse_loop_skips_remote_rows(share_app, monkeypatch):
    from aot import aot_daemon
    add_camera(share_app, 'r-tl', library='remote_aot', camera_type='remote_aot',
               timelapse_started=True, timelapse_interval=30, timelapse_next_capture=1.0)
    started = []
    import contextlib

    @contextlib.contextmanager
    def scope(_p):
        from aot.aot_flask.extensions import db
        yield db.session
    monkeypatch.setattr(aot_daemon, 'session_scope', scope)
    fake = SimpleNamespace(logger=mock.Mock(), _start_capture=lambda k, u: started.append((k, u)))
    with share_app.app_context():
        aot_daemon.DaemonController.check_all_timelapses(fake, time.time())
    assert started == []


def test_daemon_still_schedule_skips_remote_rows(share_app, monkeypatch):
    from aot import aot_daemon
    add_camera(share_app, 'r-st', library='remote_aot', camera_type='remote_aot',
               is_activated=True, capture_settings={'still': {'interval': 60}})
    import contextlib

    @contextlib.contextmanager
    def scope(_p):
        from aot.aot_flask.extensions import db
        yield db.session
    monkeypatch.setattr(aot_daemon, 'session_scope', scope)
    started = []
    fake = SimpleNamespace(logger=mock.Mock(), still_slots={},
                           _start_capture=lambda k, u: started.append((k, u)))
    with share_app.app_context():
        aot_daemon.DaemonController.check_still_schedule(fake, 1000.0)
        aot_daemon.DaemonController.check_still_schedule(fake, 5000.0)
    assert started == [] and fake.still_slots == {}


# ---- routes: proxies, permissions, no secrets -------------------------------

def _login_world(app):
    keys = make_world(app, scopes=('full',))
    return keys['full']


def test_last_image_is_served_from_the_relay_with_304(share_app, client):
    key = _login_world(share_app)
    add_camera(share_app, 'rr', library='remote_aot', camera_type='remote_aot', is_activated=True,
               custom_options=_cam().custom_options)
    http = share_app.test_client()
    r = http.get('/camera/last_image/rr', headers=hdr(key))
    assert r.status_code == 200 and r.data == JPEG and r.headers['ETag'] == client.etag
    r2 = http.get('/camera/last_image/rr', headers=dict(hdr(key), **{'If-None-Match': client.etag}))
    assert r2.status_code == 304
    assert b'api_key' not in r.data


def test_timelapse_toggle_is_proxied_and_refusal_is_shown(share_app, monkeypatch):
    key = _login_world(share_app)
    add_camera(share_app, 'rt', library='remote_aot', camera_type='remote_aot', is_activated=True,
               custom_options=_cam().custom_options)
    sent = []
    c = FakeClient()
    c.shared_timelapse = lambda cid, body, read_timeout=None: sent.append(body) or {'interval': 30.0}
    monkeypatch.setattr(rem, '_client', lambda camera: (c, 'c1'))
    http = share_app.test_client()
    r = http.post('/camera/timelapse/rt', json={'action': 'start'}, headers=hdr(key))
    assert r.status_code == 200 and sent == [{'on': True}]
    err = RemoteAoTResponseError('x'); err.status = 409; err.code = 'busy'
    err.payload = {'message': 'child says no'}
    c.shared_timelapse = mock.Mock(side_effect=err)
    r = http.post('/camera/timelapse/rt', json={'action': 'start'}, headers=hdr(key))
    assert r.status_code == 409 and r.get_json()['message'] == 'child says no'
    assert c.shared_timelapse.call_count == 1                 # no automatic retry
    with share_app.app_context():
        from aot.databases.models import Camera
        cam = Camera.query.filter_by(unique_id='rt').first()
        assert not cam.timelapse_started and not cam.timelapse_interval   # parent state untouched


def test_view_only_remote_camera_refuses_control(share_app, monkeypatch):
    key = _login_world(share_app)
    add_camera(share_app, 'rv', library='remote_aot', camera_type='remote_aot', is_activated=True,
               custom_options=_cam(control=False).custom_options)
    c = FakeClient()
    c.shared_timelapse = mock.Mock()
    monkeypatch.setattr(rem, '_client', lambda camera: (c, 'c1'))
    r = share_app.test_client().post('/camera/timelapse/rv', json={'action': 'start'}, headers=hdr(key))
    assert r.status_code == 403 and c.shared_timelapse.call_count == 0


def test_camera_record_route_toggles_child_recording(share_app, monkeypatch):
    key = _login_world(share_app)
    add_camera(share_app, 'rrec', library='remote_aot', camera_type='remote_aot', is_activated=True,
               custom_options=_cam().custom_options)
    c = FakeClient()
    c.shared_record = mock.Mock(return_value={'on': True})
    monkeypatch.setattr(rem, '_client', lambda camera: (c, 'c1'))
    r = share_app.test_client().post('/camera/record/rrec', json={'action': 'stop'}, headers=hdr(key))
    assert r.status_code == 200
    c.shared_record.assert_called_once_with('c1', False, read_timeout=rem.CALL_READ_TIMEOUT_S)


def test_hardware_form_fields_are_not_applied_to_a_remote_row(share_app):
    key = _login_world(share_app)
    add_camera(share_app, 'rm', library='remote_aot', camera_type='remote_aot', is_activated=True,
               custom_options=_cam().custom_options, url_still='')
    http = share_app.test_client()
    # A forged hardware field must not land on the row.
    from aot.aot_flask.utils import utils_camera
    from aot.aot_flask.forms import forms_camera
    with share_app.test_request_context(
            '/camera', method='POST',
            data={'camera_mod': '1', 'camera_id': 'rm', 'name': 'Renamed', 'ip_address': 'http://x',
                  'username': 'u', 'password': 'p', 'record_on': 'y', 'share_view': 'y'}):
        form = forms_camera.CameraMod()
        with mock.patch.object(utils_camera.scope, 'can_operate_device', return_value=True):
            utils_camera.camera_mod(form, 'rm')
        from aot.databases.models import Camera
        cam = Camera.query.filter_by(unique_id='rm').first()
        assert cam.name == 'Renamed' and cam.library == 'remote_aot'
        assert not cam.url_stream and not cam.auth_password and not cam.share_view
        assert not (cam.capture_settings or {}).get('record')


def test_remote_type_cannot_be_added_by_hand(share_app):
    from aot.aot_flask.utils import utils_camera
    with share_app.test_request_context('/camera', method='POST'):
        form = SimpleNamespace(camera_type=SimpleNamespace(data='remote_aot'))
        assert utils_camera.camera_add(form) is None
        from aot.databases.models import Camera
        assert Camera.query.count() == 0


def test_status_marks_unshared_camera_missing_in_the_row(share_app, monkeypatch):
    key = _login_world(share_app)
    add_camera(share_app, 'rs', library='remote_aot', camera_type='remote_aot', is_activated=True,
               custom_options=_cam().custom_options)
    from aot.utils.remote_aot_client import RemoteAoTNotFound
    c = FakeClient()
    err = RemoteAoTNotFound('gone'); err.status = 404
    c.shared_status = mock.Mock(side_effect=err)
    monkeypatch.setattr(rem, '_client', lambda camera: (c, 'c1'))
    r = share_app.test_client().get('/camera/remote/rs/status', headers=hdr(key))
    assert r.get_json()['remote']['state'] == 'missing'
    with share_app.app_context():
        from aot.databases.models import Camera
        row = Camera.query.filter_by(unique_id='rs').first()
        assert json.loads(row.custom_options)['remote_state'] == 'missing'


def test_status_offline_when_child_unreachable(share_app, monkeypatch):
    key = _login_world(share_app)
    add_camera(share_app, 'ro', library='remote_aot', camera_type='remote_aot', is_activated=True,
               custom_options=_cam().custom_options)
    c = FakeClient()
    c.shared_status = mock.Mock(side_effect=RemoteAoTUnreachable('down'))
    monkeypatch.setattr(rem, '_client', lambda camera: (c, 'c1'))
    out = share_app.test_client().get('/camera/remote/ro/status', headers=hdr(key)).get_json()['remote']
    assert out['state'] == 'offline' and out['offline_since']


# ---- widget overlay --------------------------------------------------------

def test_widget_overlay_only_when_ptz_and_control(share_app):
    from aot.widgets import AoT_camera
    from aot.aot_flask.extensions import db
    from aot.databases.models import Camera
    add_camera(share_app, 'w1', library='remote_aot', camera_type='remote_aot',
               custom_options=_cam(caps=('still', 'ptz'), control=True).custom_options)
    add_camera(share_app, 'w2', library='remote_aot', camera_type='remote_aot',
               custom_options=_cam(caps=('still', 'ptz'), control=False).custom_options)
    with share_app.test_request_context('/'):
        with mock.patch('aot.aot_flask.utils.utils_general.user_has_permission', return_value=True), \
                mock.patch('aot.aot_flask.access.scope.can_operate_device', return_value=True):
            assert AoT_camera.ptz_overlay_features('w1') == ['ptz.pan_tilt', 'ptz.zoom']
            assert AoT_camera.ptz_overlay_features('w2') == []
