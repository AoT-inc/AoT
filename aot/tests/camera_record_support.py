# coding=utf-8
"""Shared record harness for the camera tests (C0, C2): fake settings + camera_record patches.
Kept in a support module so tests that must stay in the public tree can use it."""
import contextlib
import tempfile
from types import SimpleNamespace
from unittest.mock import patch


def _settings(**kw):
    base = dict(
        id=7, unique_id='cam-c0', name='my cam; $(touch x)', library='fswebcam',
        device='/dev/video0', width=640, height=480, brightness=50, contrast=None,
        saturation=None, gain=None, hflip=False, vflip=False, rotation=0,
        custom_options='', output_id=None, output_duration=0, output_format=None,
        show_preview=False, path_still='', path_timelapse='', path_video='',
        picamera_sharpness=None, picamera_iso=None, picamera_shutter_speed=None,
        picamera_awb=None, picamera_awb_gain_red=None, picamera_awb_gain_blue=None,
        timelapse_start_time=1700000000.0, timelapse_capture_number=3,
        capture_settings={})
    base.update(kw)
    return SimpleNamespace(**base)


class _FakeSession(object):
    def query(self, *a):
        return self

    def filter(self, *a):
        return self

    def first(self):
        return SimpleNamespace()

    def commit(self):
        pass


@contextlib.contextmanager
def _fake_scope(_path):
    yield _FakeSession()


class _RecordHarness(object):
    def record(self, record_type, **kw):
        from aot.devices import camera as cam_mod
        self.tmp = tempfile.TemporaryDirectory()
        self.calls = []

        def fake_cmd(cmd, **k):
            self.calls.append((cmd, k))
            return b'', b'', 0
        settings = _settings(**kw)
        patches = [
            patch.object(cam_mod, 'db_retrieve_table_daemon', return_value=settings),
            patch.object(cam_mod, 'PATH_CAMERAS', self.tmp.name),
            patch.object(cam_mod, 'cmd_output', side_effect=fake_cmd),
            patch.object(cam_mod, 'set_user_grp', lambda *a, **k: None),
            patch.object(cam_mod, 'session_scope', _fake_scope),
            patch.object(cam_mod.os.path, 'exists', lambda p: True),
            patch('aot.utils.camera_retention.capture_allowed', return_value=True),
        ]
        for p in patches:
            p.start()
        try:
            return cam_mod.camera_record(record_type, 'cam-c0')
        finally:
            for p in patches:
                p.stop()
            self.tmp.cleanup()
