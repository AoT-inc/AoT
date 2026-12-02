# -*- coding: utf-8 -*-
# From https://github.com/miguelgrinberg/flask-video-streaming
# 옛 picamera(MMAL) 스트리머. 현재 파이 OS 에는 없다 — CSI 는 camera_libcamera.py.
import logging
import time

import io

from aot.aot_flask.camera.base_camera import BaseCamera

logger = logging.getLogger(__name__)


def _set_if_not_none(camera, name, value, cast=None):
    """값이 None 이면 건드리지 않는다(모델 기본값이 None 인 항목)."""
    if value is None:
        return
    setattr(camera, name, cast(value) if cast else value)


class Camera(BaseCamera):
    camera_options = {}   # 카메라(unique_id)마다 따로

    @staticmethod
    def set_camera_options(camera_options):
        logger.info("Setting camera options")
        Camera.camera_options[camera_options.unique_id] = camera_options

    @staticmethod
    def frames(unique_id):
        import picamera    # 이 모듈을 불러오는 것만으로 실패하지 않게 사용 시점에 부른다
        settings = Camera.camera_options.get(unique_id)
        if settings is None:
            logger.error("[%s] Camera settings not found", unique_id)
            return

        with picamera.PiCamera() as camera:    # 나갈 때 카메라를 닫는다
            camera.resolution = (settings.resolution_stream_width,
                                 settings.resolution_stream_height)
            _set_if_not_none(camera, 'hflip', settings.hflip)
            _set_if_not_none(camera, 'vflip', settings.vflip)
            _set_if_not_none(camera, 'rotation', settings.rotation)
            _set_if_not_none(camera, 'brightness', settings.brightness, int)
            _set_if_not_none(camera, 'contrast', settings.contrast, int)
            _set_if_not_none(camera, 'exposure_compensation', settings.exposure, int)
            _set_if_not_none(camera, 'saturation', settings.saturation, int)
            _set_if_not_none(camera, 'shutter_speed', settings.picamera_shutter_speed)
            _set_if_not_none(camera, 'sharpness', settings.picamera_sharpness)
            _set_if_not_none(camera, 'iso', settings.picamera_iso)
            _set_if_not_none(camera, 'awb_mode', settings.picamera_awb)
            if settings.picamera_awb == 'off' and None not in (
                    settings.picamera_awb_gain_red, settings.picamera_awb_gain_blue):
                camera.awb_gains = (settings.picamera_awb_gain_red,
                                    settings.picamera_awb_gain_blue)
            _set_if_not_none(camera, 'exposure_mode', settings.picamera_exposure_mode)
            _set_if_not_none(camera, 'meter_mode', settings.picamera_meter_mode)
            _set_if_not_none(camera, 'image_effect', settings.picamera_image_effect)

            # let camera warm up
            time.sleep(2)

            stream = io.BytesIO()

            for _ in camera.capture_continuous(
                    stream, 'jpeg', use_video_port=True):
                if Camera.should_stop(unique_id):
                    return
                # return current frame
                stream.seek(0)
                time.sleep(Camera.stream_interval(settings.stream_fps))
                yield stream.read()

                # reset stream for next frame
                stream.seek(0)
                stream.truncate()
