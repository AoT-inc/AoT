# -*- coding: utf-8 -*-
# From https://github.com/miguelgrinberg/flask-video-streaming
import logging
import time

import cv2

from aot.aot_flask.camera.base_camera import BaseCamera
from aot.utils.camera_platform import apply_capture_props

logger = logging.getLogger(__name__)


class Camera(BaseCamera):
    # 카메라(unique_id)마다 따로 둔다 — USB 카메라 둘을 동시에 볼 때 설정이 섞이지 않게.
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

        camera = cv2.VideoCapture(settings.opencv_device)
        try:
            # 값이 None 인 항목(노출·게인·색조 기본값)은 건너뛴다
            apply_capture_props(camera, (
                (cv2.CAP_PROP_FRAME_WIDTH, settings.resolution_stream_width),
                (cv2.CAP_PROP_FRAME_HEIGHT, settings.resolution_stream_height),
                (cv2.CAP_PROP_EXPOSURE, settings.exposure),
                (cv2.CAP_PROP_GAIN, settings.gain),
                (cv2.CAP_PROP_BRIGHTNESS, settings.brightness),
                (cv2.CAP_PROP_CONTRAST, settings.contrast),
                (cv2.CAP_PROP_HUE, settings.hue),
                (cv2.CAP_PROP_SATURATION, settings.saturation)))

            if not camera.isOpened():
                raise RuntimeError('Could not start camera.')

            while True:
                if Camera.should_stop(unique_id):
                    return
                ok, img = camera.read()
                if not ok or img is None:
                    raise RuntimeError('Could not read a frame from the camera.')
                wait_period = Camera.stream_interval(settings.stream_fps)
                img = Camera.fit_frame(img, settings.resolution_stream_width,
                                       settings.resolution_stream_height)

                # encode as a jpeg image and return it
                time.sleep(wait_period)
                yield cv2.imencode('.jpg', img)[1].tobytes()
        finally:
            camera.release()
