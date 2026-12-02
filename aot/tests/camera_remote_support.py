# coding=utf-8
"""Shared fakes for the remote-camera tests (C3b): a camera-row stand-in and a fake child client."""
import json
import time
from types import SimpleNamespace
from unittest import mock

JPEG = b'\xff\xd8remote-frame\xff\xd9'


def stop_relay_threads(prefixes=('live',), timeout=8.0):
    """Stop and join every BaseCamera thread whose id starts with a prefix, then drop its state,
    so no relay poller outlives its test (a leaked thread keeps touching module state)."""
    from aot.aot_flask.camera.base_camera import BaseCamera
    for uid in [u for u in list(BaseCamera.thread) if str(u).startswith(tuple(prefixes))]:
        BaseCamera.stop(uid)
        thread = BaseCamera.thread.get(uid)
        if thread is not None and thread.is_alive():
            thread.join(timeout)
    for d in (BaseCamera.thread, BaseCamera.running, BaseCamera.last_access,
              BaseCamera.frame, BaseCamera.event, BaseCamera.idle_grace):
        for uid in [u for u in list(d) if str(u).startswith(tuple(prefixes))]:
            d.pop(uid, None)


def _cam(uid='rc1', caps=('still', 'stream', 'ptz', 'timelapse', 'record'), control=True,
         state='ok', **kw):
    base = dict(unique_id=uid, name='Remote', library='remote_aot', is_activated=True,
                custom_options=json.dumps({'remote_device_id': 'dev', 'remote_camera_id': 'c1',
                                           'caps': list(caps), 'control': control,
                                           'remote_state': state}),
                capture_settings={}, timelapse_started=False)
    base.update(kw)
    return SimpleNamespace(**base)


class FakeClient(object):
    host = 'child'

    def __init__(self):
        self.snapshots = []
        self.snap_calls = 0
        self.stream_calls = 0
        self.snap_error = None
        self.stream_error = None
        self.etag = '"1-9"'

    def shared_snapshot(self, cid, etag=None, read_timeout=None):
        self.snap_calls += 1
        if self.snap_error:
            raise self.snap_error
        if etag == self.etag:
            return {'status': 304, 'data': None, 'etag': etag, 'age': 2.0, 'source': 'live'}
        return {'status': 200, 'data': JPEG, 'etag': self.etag, 'age': 1.0, 'source': 'live'}

    def shared_stream(self, cid, read_timeout=None):
        self.stream_calls += 1
        if self.stream_error:
            raise self.stream_error
        frame = b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n' % len(JPEG) + JPEG + b'\r\n'
        resp = mock.Mock()
        def endless(n):
            for _ in range(200):
                time.sleep(0.02)
                yield frame
        resp.iter_content = endless
        return resp
