# -*- coding: utf-8 -*-
"""CSI(라즈베리 파이 카메라) 실시간 스트림 — rpicam-vid/libcamera-vid 의 MJPEG 파이프.

새 파이썬 의존성이 없다. `rpicam-vid --codec mjpeg -o -` 가 내는 연속 JPEG 를
SOI(FFD8)/EOI(FFD9) 표지로 잘라 프레임으로 낸다. 명령 이름은 camera_platform 이 정한다.
이 모듈의 정지 사진·녹화는 devices/camera.py 가 한다.
"""
import logging
import subprocess
import threading

from aot.aot_flask.camera.base_camera import BaseCamera
from aot.utils import camera_capacity
from aot.utils.camera_platform import CameraBinaryMissing, require_camera_binary

logger = logging.getLogger(__name__)

SOI = b'\xff\xd8'
EOI = b'\xff\xd9'
_MAX_BUFFER = 8 * 1024 * 1024    # 표지를 못 찾는 쓰레기 입력이 메모리를 먹지 않게


class MjpegSplitter(object):
    """바이트 덩어리를 받아 완성된 JPEG 프레임 목록을 돌려준다."""

    def __init__(self):
        self._buf = b''

    def feed(self, data):
        self._buf += data
        frames = []
        while True:
            start = self._buf.find(SOI)
            if start < 0:
                self._buf = b''
                break
            end = self._buf.find(EOI, start + 2)
            if end < 0:
                self._buf = self._buf[start:]
                if len(self._buf) > _MAX_BUFFER:
                    self._buf = b''
                break
            frames.append(self._buf[start:end + 2])
            self._buf = self._buf[end + 2:]
        return frames


def build_stream_command(binary, settings, lim=None):
    """rpicam-vid 의 MJPEG 스트림 인자 목록(셸을 거치지 않는다). 용량 정책의 fps·긴 변 상한을 적용한다."""
    width = int(getattr(settings, 'resolution_stream_width', None) or 640)
    height = int(getattr(settings, 'resolution_stream_height', None) or 480)
    edge = camera_capacity.stream_edge(width, height, lim=lim)
    width, height = camera_capacity.target_size(width, height, edge)
    fps = camera_capacity.stream_fps(getattr(settings, 'stream_fps', None), lim=lim)
    cmd = [binary, '--codec', 'mjpeg', '-t', '0', '-n',
           '--width', str(width), '--height', str(height),
           '--framerate', '{:g}'.format(round(fps, 2)), '-o', '-']
    if getattr(settings, 'hflip', False):
        cmd.append('--hflip')
    if getattr(settings, 'vflip', False):
        cmd.append('--vflip')
    if getattr(settings, 'rotation', 0) in (180, '180'):    # rpicam 은 0·180 만 받는다
        cmd += ['--rotation', '180']
    return cmd


def _reader(proc, holder, wake, done):
    splitter = MjpegSplitter()
    try:
        while True:
            chunk = proc.stdout.read1(65536) if hasattr(proc.stdout, 'read1') else proc.stdout.read(65536)
            if not chunk:
                break
            for frame in splitter.feed(chunk):
                holder['jpeg'] = frame
                wake.set()
    except Exception:                                       # noqa: BLE001
        logger.debug('rpicam reader ended', exc_info=True)
    finally:
        done.set()
        wake.set()


def _release(proc):
    """자식 프로세스를 끝낸다(정상 종료 → 안 되면 kill)."""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
    except Exception:                                       # noqa: BLE001
        logger.debug('rpicam release failed', exc_info=True)
    try:
        if proc.stdout:
            proc.stdout.close()
    except Exception:                                       # noqa: BLE001
        pass


class Camera(BaseCamera):
    # 카메라(unique_id)마다 따로 둔다(camera_ip_camera 와 같은 규칙).
    camera_options = {}

    @staticmethod
    def set_camera_options(camera_options):
        logger.info("Setting camera options")
        Camera.camera_options[camera_options.unique_id] = camera_options

    @staticmethod
    def frames(unique_id):
        settings = Camera.camera_options.get(unique_id)
        if settings is None:
            logger.error("[%s] Camera settings not found", unique_id)
            return
        try:
            binary = require_camera_binary('vid')
        except CameraBinaryMissing as err:
            logger.error("[%s] %s", unique_id, err)
            return

        cmd = build_stream_command(binary, settings)
        holder = {}
        wake = threading.Event()
        done = threading.Event()
        proc = None
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, shell=False)
            threading.Thread(target=_reader, args=(proc, holder, wake, done),
                             daemon=True).start()
            while True:
                if Camera.should_stop(unique_id):
                    return
                if not wake.wait(timeout=1.0):
                    yield None          # 살아 있음 신호 — BaseCamera 가 종료 조건을 검사한다
                    continue
                wake.clear()
                jpeg = holder.pop('jpeg', None)
                if jpeg:
                    yield jpeg
                elif done.is_set():
                    logger.error("[%s] %s ended (exit %s)", unique_id, binary, proc.poll())
                    return
        finally:
            _release(proc)
