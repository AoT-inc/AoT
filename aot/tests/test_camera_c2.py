# coding=utf-8
"""Camera C2: CSI live stream, rpicam/libcamera command names, USB/picamera streamer fixes (D1 D2 D4 D5 D6).

Everything is mocked: no camera, subprocess or cv2 is needed.
"""
import io
import sys
import threading
import time
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from aot.tests.camera_record_support import _RecordHarness
from aot.utils import camera_platform as cp


def _jpeg(n):
    return b'\xff\xd8' + bytes([n]) * 10 + b'\xff\xd9'


# ------------------------------------------------------------- D2 binary resolution

class ResolveBinaryTest(unittest.TestCase):
    def test_prefers_rpicam(self):
        with patch.object(cp.shutil, 'which', side_effect=lambda n, path=None: '/x/' + n):
            self.assertEqual(cp.resolve_camera_binary('still'), '/x/rpicam-still')
            self.assertEqual(cp.resolve_camera_binary('vid'), '/x/rpicam-vid')
            self.assertEqual(cp.resolve_camera_binary('hello'), '/x/rpicam-hello')

    def test_falls_back_to_libcamera_names(self):
        only = {'libcamera-still': '/usr/bin/libcamera-still'}
        with patch.object(cp.shutil, 'which', side_effect=lambda n, path=None: only.get(n)):
            self.assertEqual(cp.resolve_camera_binary('still'), '/usr/bin/libcamera-still')
            self.assertIsNone(cp.resolve_camera_binary('vid'))

    def test_missing_raises_readable_error(self):
        with patch.object(cp.shutil, 'which', return_value=None):
            with self.assertRaises(cp.CameraBinaryMissing) as ctx:
                cp.require_camera_binary('vid')
        self.assertIn('rpicam-vid', str(ctx.exception))

    def test_awb_mapping(self):
        self.assertEqual(cp.rpicam_awb('sun'), 'daylight')
        self.assertEqual(cp.rpicam_awb('cloud'), 'cloudy')
        self.assertEqual(cp.rpicam_awb('tungsten'), 'tungsten')
        self.assertIsNone(cp.rpicam_awb('horizon'))

    def test_apply_capture_props_skips_none(self):
        cap = MagicMock()
        cp.apply_capture_props(cap, ((1, 5), (2, None), (3, 0)))
        self.assertEqual([c.args for c in cap.set.call_args_list], [(1, 5), (3, 0)])


class RecordCommandTest(unittest.TestCase, _RecordHarness):
    def test_libcamera_still_uses_resolved_binary(self):
        with patch.object(cp.shutil, 'which',
                          side_effect=lambda n, path=None: '/opt/' + n if n == 'rpicam-still' else None):
            self.record('photo', library='libcamera', picamera_awb='sun')
        cmd, kw = self.calls[0]
        self.assertEqual(cmd[0], '/opt/rpicam-still')
        self.assertIs(kw.get('shell'), False)
        self.assertEqual(cmd[cmd.index('--awb') + 1], 'daylight')

    def test_libcamera_no_binary_no_command(self):
        with patch.object(cp.shutil, 'which', return_value=None):
            result = self.record('photo', library='libcamera')
        self.assertEqual(self.calls, [])
        self.assertEqual(result, (None, None))


# ------------------------------------------------------------- D1 CSI streamer

class SplitterTest(unittest.TestCase):
    def test_split_across_chunks_and_garbage(self):
        from aot.aot_flask.camera.camera_libcamera import MjpegSplitter
        s = MjpegSplitter()
        data = b'junk' + _jpeg(1) + _jpeg(2) + _jpeg(3)[:6]
        out = s.feed(data)
        self.assertEqual(out, [_jpeg(1), _jpeg(2)])
        self.assertEqual(s.feed(_jpeg(3)[6:]), [_jpeg(3)])


class StreamCommandTest(unittest.TestCase):
    def test_capacity_clamps_fps_and_edge(self):
        from aot.aot_flask.camera.camera_libcamera import build_stream_command
        lim = {'fps': 2, 'edge': 640, 'reencode': True}
        s = SimpleNamespace(resolution_stream_width=1920, resolution_stream_height=1080,
                            stream_fps=15, hflip=True, vflip=False, rotation=180)
        cmd = build_stream_command('/usr/bin/rpicam-vid', s, lim=lim)
        self.assertEqual(cmd[:3], ['/usr/bin/rpicam-vid', '--codec', 'mjpeg'])
        self.assertEqual(cmd[cmd.index('--width') + 1], '640')
        self.assertEqual(cmd[cmd.index('--height') + 1], '360')
        self.assertEqual(cmd[cmd.index('--framerate') + 1], '2')
        self.assertEqual(cmd[cmd.index('-o') + 1], '-')
        self.assertIn('--hflip', cmd)
        self.assertNotIn('--vflip', cmd)
        self.assertEqual(cmd[cmd.index('--rotation') + 1], '180')

    def test_odd_rotation_not_passed(self):
        from aot.aot_flask.camera.camera_libcamera import build_stream_command
        s = SimpleNamespace(resolution_stream_width=640, resolution_stream_height=480,
                            stream_fps=5, rotation=90)
        self.assertNotIn('--rotation', build_stream_command('x', s))


class _FakeProc(object):
    def __init__(self, chunks):
        self.stdout = io.BufferedReader(io.BytesIO(b''.join(chunks)))
        self.terminated = False
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


class CsiStreamerTest(unittest.TestCase):
    def setUp(self):
        from aot.aot_flask.camera import camera_libcamera as mod
        from aot.aot_flask.camera.base_camera import BaseCamera
        self.mod, self.base = mod, BaseCamera
        self.uid = 'csi-1'
        mod.Camera.set_camera_options(SimpleNamespace(
            unique_id=self.uid, resolution_stream_width=640, resolution_stream_height=480,
            stream_fps=5, hflip=False, vflip=False, rotation=0))
        BaseCamera.running[self.uid] = True
        BaseCamera.last_access[self.uid] = time.time()

    def tearDown(self):
        for d in (self.base.running, self.base.last_access, self.mod.Camera.camera_options):
            d.pop(self.uid, None)

    def test_frames_then_release_on_stop(self):
        proc = _FakeProc([_jpeg(1), _jpeg(2)])
        popen_calls = []

        def fake_popen(cmd, **kw):
            popen_calls.append((cmd, kw))
            return proc
        with patch.object(self.mod, 'require_camera_binary', return_value='/usr/bin/rpicam-vid'), \
                patch.object(self.mod.subprocess, 'Popen', side_effect=fake_popen):
            gen = self.mod.Camera.frames(self.uid)
            got = []
            deadline = time.time() + 5
            while len(got) < 1 and time.time() < deadline:
                f = next(gen)
                if f is not None:
                    got.append(f)
            self.assertTrue(got[0].startswith(b'\xff\xd8'))
            self.base.running[self.uid] = False        # the IDLE_TIMEOUT / stop() path
            with self.assertRaises(StopIteration):
                for _ in range(10):
                    next(gen)
        self.assertFalse(popen_calls[0][1].get('shell'))
        self.assertTrue(proc.terminated)

    def test_generator_close_releases_process(self):
        proc = _FakeProc([_jpeg(1)])
        with patch.object(self.mod, 'require_camera_binary', return_value='x'), \
                patch.object(self.mod.subprocess, 'Popen', return_value=proc):
            gen = self.mod.Camera.frames(self.uid)
            for _ in range(5):
                if next(gen) is not None:
                    break
            gen.close()
        self.assertTrue(proc.terminated)

    def test_missing_binary_ends_without_traceback(self):
        with patch.object(self.mod, 'require_camera_binary',
                          side_effect=cp.CameraBinaryMissing('nope')):
            self.assertEqual(list(self.mod.Camera.frames(self.uid)), [])

    def test_options_are_per_camera(self):
        self.mod.Camera.set_camera_options(SimpleNamespace(unique_id='csi-2'))
        self.assertIn('csi-1', self.mod.Camera.camera_options)
        self.assertIn('csi-2', self.mod.Camera.camera_options)


# ------------------------------------------------------------- D4 / D5 opencv, picamera

class _FakeCap(object):
    def __init__(self, *a):
        self.sets = []
        self.released = False
        self.reads = 0

    def set(self, p, v):
        if v is None:
            raise TypeError('None')
        self.sets.append((p, v))

    def isOpened(self):
        return True

    def read(self):
        self.reads += 1
        return True, MagicMock(shape=(480, 640, 3))

    def release(self):
        self.released = True


def _fake_cv2(cap):
    m = types.ModuleType('cv2')
    for i, n in enumerate(['CAP_PROP_FRAME_WIDTH', 'CAP_PROP_FRAME_HEIGHT', 'CAP_PROP_EXPOSURE',
                           'CAP_PROP_GAIN', 'CAP_PROP_BRIGHTNESS', 'CAP_PROP_CONTRAST',
                           'CAP_PROP_HUE', 'CAP_PROP_SATURATION']):
        setattr(m, n, i)
    m.VideoCapture = lambda *a: cap
    m.imencode = lambda ext, img: (True, MagicMock(tobytes=lambda: b'jpg'))
    return m


class OpencvStreamerTest(unittest.TestCase):
    def setUp(self):
        # _load re-imports camera_opencv against a fake cv2. Popping sys.modules alone leaves the
        # package attribute aot.aot_flask.camera.camera_opencv pointing at that fake-cv2 module, so a
        # later mock.patch('aot.aot_flask.camera.camera_opencv.Camera') patches the stale module while
        # import_module() hands out a fresh one (test_camera_remote_c3c failed with 504 when run after
        # this file in one process). Put both back exactly as they were.
        import aot.aot_flask.camera as pkg
        name = 'aot.aot_flask.camera.camera_opencv'
        saved_mod, saved_attr = sys.modules.get(name), pkg.__dict__.get('camera_opencv')

        def restore():
            if saved_mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved_mod
            if saved_attr is None:
                pkg.__dict__.pop('camera_opencv', None)
            else:
                pkg.camera_opencv = saved_attr
        self.addCleanup(restore)

    def _load(self, cap):
        sys.modules.pop('aot.aot_flask.camera.camera_opencv', None)
        with patch.dict(sys.modules, {'cv2': _fake_cv2(cap)}):
            import aot.aot_flask.camera.camera_opencv as mod
        return mod

    def test_none_values_skipped_and_released(self):
        from aot.aot_flask.camera.base_camera import BaseCamera
        cap = _FakeCap()
        mod = self._load(cap)
        try:
            opts = SimpleNamespace(unique_id='usb-1', opencv_device=0, resolution_stream_width=640,
                                   resolution_stream_height=480, exposure=None, gain=None, hue=None,
                                   brightness=50, contrast=None, saturation=None, stream_fps=50)
            mod.Camera.set_camera_options(opts)
            BaseCamera.running['usb-1'] = True
            BaseCamera.last_access['usb-1'] = time.time()
            with patch.object(mod.Camera, 'fit_frame', side_effect=lambda img, *a: img), \
                    patch.object(mod.time, 'sleep'):
                gen = mod.Camera.frames('usb-1')
                self.assertEqual(next(gen), b'jpg')
                gen.close()
            self.assertEqual([p for p, _ in cap.sets], [0, 1, 4])    # width, height, brightness
            self.assertTrue(cap.released)
        finally:
            BaseCamera.running.pop('usb-1', None)
            BaseCamera.last_access.pop('usb-1', None)
            sys.modules.pop('aot.aot_flask.camera.camera_opencv', None)

    def test_two_cameras_do_not_share_options(self):
        mod = self._load(_FakeCap())
        try:
            mod.Camera.set_camera_options(SimpleNamespace(unique_id='a', opencv_device=0))
            mod.Camera.set_camera_options(SimpleNamespace(unique_id='b', opencv_device=2))
            self.assertEqual(mod.Camera.camera_options['a'].opencv_device, 0)
            self.assertEqual(mod.Camera.camera_options['b'].opencv_device, 2)
        finally:
            sys.modules.pop('aot.aot_flask.camera.camera_opencv', None)


class PicameraStreamerTest(unittest.TestCase):
    def test_per_id_options_and_none_skipped_and_closed(self):
        from aot.aot_flask.camera import camera_picamera as mod
        from aot.aot_flask.camera.base_camera import BaseCamera

        class FakeCam(object):
            exited = False

            def __enter__(self):
                return self

            def __exit__(self, *a):
                FakeCam.exited = True

            def capture_continuous(self, stream, fmt, use_video_port=True):
                while True:
                    stream.write(b'img')
                    yield None

        fake_mod = types.ModuleType('picamera')
        fake_mod.PiCamera = FakeCam
        opts = SimpleNamespace(
            unique_id='pi-1', resolution_stream_width=320, resolution_stream_height=240,
            hflip=None, vflip=False, rotation=0, brightness=50, contrast=None, exposure=None,
            saturation=None, picamera_shutter_speed=None, picamera_sharpness=None,
            picamera_iso=None, picamera_awb=None, picamera_awb_gain_red=None,
            picamera_awb_gain_blue=None, picamera_exposure_mode=None, picamera_meter_mode=None,
            picamera_image_effect=None, stream_fps=50)
        mod.Camera.set_camera_options(opts)
        BaseCamera.running['pi-1'] = True
        BaseCamera.last_access['pi-1'] = time.time()
        try:
            with patch.dict(sys.modules, {'picamera': fake_mod}), patch.object(mod.time, 'sleep'):
                gen = mod.Camera.frames('pi-1')
                self.assertEqual(next(gen), b'img')
                gen.close()
            self.assertTrue(FakeCam.exited)
        finally:
            BaseCamera.running.pop('pi-1', None)
            BaseCamera.last_access.pop('pi-1', None)


# ------------------------------------------------------------- D6 fourcc

class FourccTest(unittest.TestCase):
    def test_no_removed_cv_fourcc(self):
        import inspect
        from aot.devices import camera as cam_mod
        src = inspect.getsource(cam_mod)
        self.assertNotIn('cv2.CV_FOURCC', src)
        self.assertIn('VideoWriter_fourcc', src)


if __name__ == '__main__':
    unittest.main()
