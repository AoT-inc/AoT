# -*- coding: utf-8 -*-
"""Record still images, timelapse, and video from various camera backends.

@phase active
@stability stable
@dependency Camera, OutputChannel, DaemonControl
"""
import json
import logging
import os
import re
import shlex
import time

from aot.aot_flask.camera.net_auth import (
    SnapshotError, build_stream_url, fetch_snapshot, redact_url)
from aot.config import AOT_DB_PATH
from aot.config import PATH_CAMERAS
from aot.databases.models import Camera
from aot.databases.models import OutputChannel
from aot.databases.utils import session_scope
from aot.aot_client import DaemonControl
from aot.camera_drivers.frames import still_warmup
from aot.utils.database import db_retrieve_table_daemon
from aot.utils.system_pi import assure_path_exists
from aot.utils.system_pi import cmd_output
from aot.utils.system_pi import set_user_grp
from aot.utils.timekit import FARM, to_tz, utc_now

logger = logging.getLogger(__name__)

_SHELL_META = set(';&|`$<>\n\r(){}\\')


def safe_name(name):
    """파일 이름에 넣을 카메라 이름 — 공백은 `_`, 글자·숫자·`.`·`-`·`_` 밖은 `_`.

    한글 같은 유니코드 글자는 그대로 둔다(`\\w`). 이미 안전한 이름은 예전 규칙(공백→`_`)과
    같은 결과라 `camera_retention`·`camera_media` 의 접두어 해석이 그대로 맞는다.
    """
    return re.sub(r'[^\w.\-]', '_', str(name or ''))


def split_custom_options(text):
    """`custom_options` 를 셸을 거치지 않는 인자 목록으로. 셸 메타문자가 있으면 거부(ValueError)."""
    if not text:
        return []
    if _SHELL_META & set(text):
        raise ValueError("custom_options contains shell metacharacters")
    return shlex.split(text)


#
# Camera record
#

def read_cv2_after_warmup(cap, warmup, read_attempts=5, monotonic=time.monotonic):
    """(ok, image) from an opened cv2 capture, read past its first `warmup` seconds.

    The first frames after connecting to a stream can be grey; they are read and dropped.
    No warm-up: one read, as before. A stream that stops during the warm-up gives (False, None).
    """
    if not warmup or warmup <= 0:
        return cap.read()
    start = monotonic()
    misses = 0
    while misses < read_attempts:
        ok, img = cap.read()
        if not ok or img is None:
            misses += 1
            continue
        if monotonic() - start >= warmup:
            return True, img
    return False, None


def camera_record(record_type, unique_id, duration_sec=None, tmp_filename=None):
    """Record still image, timelapse frame, or video from a configured camera.

    @phase active
    @stability stable
    @dependency Camera, OutputChannel, DaemonControl
    """
    daemon_control = None
    settings = db_retrieve_table_daemon(Camera, unique_id=unique_id)
    timestamp_date = to_tz(utc_now(), FARM)
    timestamp = timestamp_date.strftime('%Y-%m-%d_%H-%M-%S')
    assure_path_exists(PATH_CAMERAS)
    camera_path = assure_path_exists(
        os.path.join(PATH_CAMERAS, settings.unique_id))

    is_remote = settings.library == 'remote_aot'
    if is_remote and record_type != 'photo':
        # A camera of a child AoT: the child runs timelapse and recording. Nothing is captured here.
        logger.error("Camera %s is a camera of a child AoT: %s is not taken from this server.",
                     settings.name, record_type)
        return None, None

    if record_type == 'photo':
        if tmp_filename:
            save_path = "/tmp"
        elif settings.path_still:
            save_path = settings.path_still
        else:
            save_path = assure_path_exists(os.path.join(camera_path, 'still'))
        # TODO: next major version, remove cam id (unique_id is already in path)
        filename = f'Still-{settings.id}-{safe_name(settings.name)}-{timestamp}.jpg'

    elif record_type == 'timelapse':
        if tmp_filename:
            save_path = "/tmp"
        elif settings.path_timelapse:
            save_path = settings.path_timelapse
        else:
            save_path = assure_path_exists(os.path.join(camera_path, 'timelapse'))
        start = to_tz(settings.timelapse_start_time, FARM).strftime("%Y-%m-%d_%H-%M-%S")
        # TODO: next major version, remove cam id (unique_id is already in path)
        filename = f'Timelapse-{settings.id}-{safe_name(settings.name)}-{start}-img-{settings.timelapse_capture_number:05d}.jpg'

    elif record_type == 'video':
        if tmp_filename:
            save_path = "/tmp"
        elif settings.path_video:
            save_path = settings.path_video
        else:
            save_path = assure_path_exists(os.path.join(camera_path, 'video'))
        filename = f'Video-{safe_name(settings.name)}-{timestamp}.h264'

    else:
        return None, None

    # Disk guard: a nearly full disk takes no new pictures (camera_retention). Nothing is deleted here.
    from aot.utils import camera_retention
    if not camera_retention.capture_allowed():
        logger.error("Camera %s: disk nearly full, not taking a %s. Shorten the keep period "
                     "or free space.", settings.name, record_type)
        return None, None

    assure_path_exists(save_path)

    if tmp_filename:
        filename = tmp_filename

    path_file = os.path.join(save_path, filename)

    # Turn on output, if configured
    output_already_on = False
    output_id = None
    output_channel_id = None
    output_channel = None
    if settings.output_id and ',' in settings.output_id and not is_remote:
        output_id = settings.output_id.split(",")[0]
        output_channel_id = settings.output_id.split(",")[1]
        output_channel = db_retrieve_table_daemon(OutputChannel, unique_id=output_channel_id)

    if output_id and output_channel:
        daemon_control = DaemonControl()
        if daemon_control.output_state(output_id, output_channel=output_channel.channel) == "on":
            output_already_on = True
        else:
            daemon_control.output_on(output_id, output_channel=output_channel.channel)

    # Pause while the output remains on for the specified duration.
    # Used for instance to allow fluorescent lights to fully turn on before
    # capturing an image.
    if settings.output_duration and not is_remote:
        time.sleep(settings.output_duration)

    if is_remote:
        # Child AoT camera: ask the child to capture, then store the file here (parent retention applies).
        try:
            from aot.aot_flask.camera.camera_remote_aot import capture_into
            capture_into(settings, record_type, path_file)
        except Exception:
            logger.exception("remote_aot capture")

    elif settings.library == 'picamera':
        try:
            import picamera

            # Try 5 times to access the pi camera (in case another process is accessing it)
            for _ in range(5):
                try:
                    with picamera.PiCamera() as camera:
                        camera.resolution = (settings.width, settings.height)
                        camera.hflip = settings.hflip
                        camera.vflip = settings.vflip
                        camera.rotation = settings.rotation
                        camera.brightness = int(settings.brightness)
                        camera.contrast = int(settings.contrast)
                        camera.exposure_compensation = int(settings.exposure)
                        camera.saturation = int(settings.saturation)
                        camera.shutter_speed = settings.picamera_shutter_speed
                        camera.sharpness = settings.picamera_sharpness
                        camera.iso = settings.picamera_iso
                        camera.awb_mode = settings.picamera_awb
                        if settings.picamera_awb == 'off':
                            camera.awb_gains = (settings.picamera_awb_gain_red,
                                                settings.picamera_awb_gain_blue)
                        camera.exposure_mode = settings.picamera_exposure_mode
                        camera.meter_mode = settings.picamera_meter_mode
                        camera.image_effect = settings.picamera_image_effect

                        camera.start_preview()
                        time.sleep(2)  # Camera warm-up time

                        if record_type in ['photo', 'timelapse']:
                            camera.capture(path_file, use_video_port=False)
                        elif record_type == 'video':
                            camera.start_recording(path_file, format='h264', quality=20)
                            camera.wait_recording(duration_sec)
                            camera.stop_recording()
                        else:
                            return None, None
                        break
                except picamera.exc.PiCameraMMALError:
                    logger.error("The camera is already open by picamera. Retrying 4 times.")
                time.sleep(1)
        except:
            logger.exception("picamera")

    elif settings.library == 'fswebcam':
        if not os.path.exists("/usr/bin/fswebcam"):
            logger.error("/usr/bin/fswebcam not found")
            return None, None

        try:
            cmd = ["/usr/bin/fswebcam",
                   "--device", f"{settings.device}",
                   "--resolution", f"{settings.width}x{settings.height}",
                   "--set", f"brightness={settings.brightness}%",
                   "--no-banner"]

            cmd += split_custom_options(settings.custom_options)

            if settings.hflip and settings.vflip:
                cmd += ["--flip", "h,v"]
            elif settings.hflip:
                cmd += ["--flip", "h"]
            elif settings.vflip:
                cmd += ["--flip", "v"]

            if settings.rotation:
                cmd += ["--rotate", f"{settings.rotation}"]

            cmd += ["--save", path_file]

            out, err, status = cmd_output(cmd, stdout_pipe=False, shell=False, user='root')
            logger.debug(
                "Camera debug message: "
                f"cmd: {cmd}; out: {out}; error: {err}; status: {status}")
        except:
            logger.exception("fswebcam")

    elif settings.library == 'raspistill':
        if not os.path.exists("/usr/bin/raspistill"):
            logger.error("/usr/bin/raspistill not found")
            return None, None

        try:
            cmd = ["/usr/bin/raspistill",
                   "-w", f"{settings.width}",
                   "-h", f"{settings.height}",
                   "--brightness", f"{settings.brightness}",
                   "-o", path_file]

            if settings.contrast is not None:
                cmd += ["--contrast", f"{int(settings.contrast)}"]
            if settings.saturation is not None:
                cmd += ["--saturation", f"{int(settings.saturation)}"]
            if settings.picamera_sharpness is not None:
                cmd += ["--sharpness", f"{int(settings.picamera_sharpness)}"]
            if settings.picamera_iso not in [0, None]:
                cmd += ["--ISO", f"{int(settings.picamera_iso)}"]
            if settings.picamera_shutter_speed is not None:
                cmd += ["--shutter", f"{int(settings.picamera_shutter_speed)}"]
            if settings.picamera_awb not in ["off", None]:
                cmd += ["--awb", f"{settings.picamera_awb}"]
            elif (settings.picamera_awb == "off" and
                  settings.picamera_awb_gain_blue is not None and
                  settings.picamera_awb_gain_red is not None):
                cmd += ["--awb", f"{settings.picamera_awb}"]
                cmd += ["--awbgains", f"{settings.picamera_awb_gain_red:.1f},{settings.picamera_awb_gain_blue:.1f}"]
            if settings.hflip:
                cmd += ["--hflip"]
            if settings.vflip:
                cmd += ["--vflip"]
            if settings.rotation:
                cmd += ["--rotation", f"{settings.rotation}"]
            cmd += split_custom_options(settings.custom_options)

            out, err, status = cmd_output(cmd, stdout_pipe=False, shell=False, user='root')
            logger.debug(
                "Camera debug message: "
                f"cmd: {cmd}; out: {out}; error: {err}; status: {status}")
        except:
            logger.exception("raspistill")

    elif settings.library == 'libcamera':
        from aot.utils.camera_platform import CameraBinaryMissing, require_camera_binary
        try:
            still_bin = require_camera_binary('still')
        except CameraBinaryMissing as err:
            logger.error("%s", err)
            return None, None

        try:
            if settings.output_format:
                # replace extension
                filename = filename.rsplit('.', 1)[0]
                filename = f"{filename}.{settings.output_format.lower()}"
                path_file = os.path.join(save_path, filename)

            cmd = [still_bin,
                   "--width", f"{settings.width}",
                   "--height", f"{settings.height}",
                   "--brightness", f"{settings.brightness}",
                   "-o", path_file]

            if settings.output_format:
                cmd += ["--encoding", f"{settings.output_format}"]
            if not settings.show_preview:
                cmd += ["--nopreview"]
            if settings.contrast is not None:
                cmd += ["--contrast", f"{int(settings.contrast)}"]
            if settings.saturation is not None:
                cmd += ["--saturation", f"{int(settings.saturation)}"]
            if settings.picamera_sharpness is not None:
                cmd += ["--sharpness", f"{int(settings.picamera_sharpness)}"]
            if settings.picamera_shutter_speed is not None:
                cmd += ["--shutter", f"{int(settings.picamera_shutter_speed)}"]
            if settings.gain is not None:
                cmd += ["--gain", f"{settings.gain}"]
            if settings.picamera_awb not in ["off", None]:
                from aot.utils.camera_platform import rpicam_awb
                if rpicam_awb(settings.picamera_awb):
                    cmd += ["--awb", rpicam_awb(settings.picamera_awb)]
            elif (settings.picamera_awb == "off" and
                  settings.picamera_awb_gain_blue is not None and
                  settings.picamera_awb_gain_red is not None):
                cmd += ["--awb", "custom"]
                cmd += ["--awbgains", f"{settings.picamera_awb_gain_red:.1f},{settings.picamera_awb_gain_blue:.1f}"]
            if settings.hflip:
                cmd += ["--hflip"]
            if settings.vflip:
                cmd += ["--vflip"]
            if settings.rotation:
                cmd += ["--rotation", f"{settings.rotation}"]
            cmd += split_custom_options(settings.custom_options)

            out, err, status = cmd_output(cmd, stdout_pipe=False, shell=False, user='root')
            logger.debug(
                "Camera debug message: "
                f"cmd: {cmd}; out: {out}; error: {err}; status: {status}")
        except:
            logger.exception("libcamera")

    elif settings.library == 'opencv':
        try:
            import cv2
            import imutils

            cap = cv2.VideoCapture(settings.opencv_device)
            from aot.utils.camera_platform import apply_capture_props
            apply_capture_props(cap, (
                (cv2.CAP_PROP_FRAME_WIDTH, settings.width),
                (cv2.CAP_PROP_FRAME_HEIGHT, settings.height),
                (cv2.CAP_PROP_EXPOSURE, settings.exposure),
                (cv2.CAP_PROP_GAIN, settings.gain),
                (cv2.CAP_PROP_BRIGHTNESS, settings.brightness),
                (cv2.CAP_PROP_CONTRAST, settings.contrast),
                (cv2.CAP_PROP_HUE, settings.hue),
                (cv2.CAP_PROP_SATURATION, settings.saturation)))

            # Check if image can be read
            status, _ = cap.read()
            if not status:
                cap.release()
                logger.error(
                    f"Cannot detect USB camera with device '{settings.custom_options}'")
                return None, None

            # Discard a few frames to allow camera to adjust to settings
            for _ in range(2):
                cap.read()

            if record_type in ['photo', 'timelapse']:
                edited = False
                status, img_orig = cap.read()
                cap.release()

                if not status:
                    logger.error("Could not acquire image")
                    return None, None

                img_edited = img_orig.copy()

                if any((settings.hflip, settings.vflip, settings.rotation)):
                    edited = True

                if settings.hflip and settings.vflip:
                    img_edited = cv2.flip(img_orig, -1)
                elif settings.hflip:
                    img_edited = cv2.flip(img_orig, 1)
                elif settings.vflip:
                    img_edited = cv2.flip(img_orig, 0)

                if settings.rotation:
                    img_edited = imutils.rotate_bound(img_orig, settings.rotation)

                if edited:
                    cv2.imwrite(path_file, img_edited)
                else:
                    cv2.imwrite(path_file, img_orig)

            elif record_type == 'video':
                # 예전 CV_FOURCC 는 OpenCV 4 에 없어 항상 실패했다 → VideoWriter_fourcc (C2 D6).
                try:
                    cap.release()    # 위에서 연 것을 닫고 녹화용으로 다시 연다
                    cap = cv2.VideoCapture(settings.opencv_device)
                    fourcc = cv2.VideoWriter_fourcc(*'XVID')
                    resolution = (settings.width, settings.height)
                    out = cv2.VideoWriter(path_file, fourcc, 20.0, resolution)

                    time_end = time.time() + duration_sec
                    while cap.isOpened() and time.time() < time_end:
                        ret, frame = cap.read()
                        if ret:
                            # write the frame
                            out.write(frame)
                            if cv2.waitKey(1) & 0xFF == ord('q'):
                                break
                        else:
                            break
                    cap.release()
                    out.release()
                    cv2.destroyAllWindows()
                except Exception as err:
                    logger.exception(
                        f"Exception raised while recording video: {err}")
            else:
                return None, None
        except:
            logger.exception("opencv")

    elif settings.library == 'http_address':
        try:
            import cv2
            import imutils
            from urllib.error import HTTPError
            from urllib.parse import urlparse, urlunparse
            from urllib.request import urlretrieve, HTTPPasswordMgrWithDefaultRealm, HTTPBasicAuthHandler, build_opener, install_opener

            # Inject auth credentials into URL if configured
            _url_still = settings.url_still
            _username = getattr(settings, 'auth_username', '') or ''
            _password = getattr(settings, 'auth_password', '') or ''
            _url_still = build_stream_url(_url_still, _username, _password)

            if record_type in ['photo', 'timelapse']:
                path_tmp = "/tmp/tmpimg.jpg"

                # Get filename and extension, if available
                a = urlparse(_url_still)
                url_filename = os.path.basename(a.path)
                if url_filename:
                    path_tmp = f"/tmp/{url_filename}"

                try:
                    os.remove(path_tmp)
                except FileNotFoundError:
                    pass

                try:
                    urlretrieve(_url_still, path_tmp)
                except HTTPError as err:
                    logger.error(err)
                except Exception as err:
                    logger.exception(err)

                try:
                    img_orig = cv2.imread(path_tmp)

                    if img_orig is not None and img_orig.shape is not None:
                        if any((settings.hflip, settings.vflip, settings.rotation)):
                            img_edited = None
                            if settings.hflip and settings.vflip:
                                img_edited = cv2.flip(img_orig, -1)
                            elif settings.hflip:
                                img_edited = cv2.flip(img_orig, 1)
                            elif settings.vflip:
                                img_edited = cv2.flip(img_orig, 0)

                            if settings.rotation:
                                img_edited = imutils.rotate_bound(img_orig, settings.rotation)

                            if img_edited:
                                cv2.imwrite(path_file, img_edited)
                        else:
                            cv2.imwrite(path_file, img_orig)
                    else:
                        os.rename(path_tmp, path_file)
                except Exception as err:
                    logger.error(f"Could not convert, rotate, or invert image: {err}")
                    try:
                        os.rename(path_tmp, path_file)
                    except FileNotFoundError:
                        logger.error("Camera image not found")

            elif record_type == 'video':
                pass  # No video (yet)
        except:
            logger.exception("http_address")

    elif settings.library == 'http_address_requests':
        try:
            import cv2
            import imutils
            import requests

            try:
                headers = json.loads(settings.json_headers)
            except Exception:
                headers = {}

            # Build auth tuple if credentials are configured
            _username = getattr(settings, 'auth_username', '') or ''
            _password = getattr(settings, 'auth_password', '') or ''
            _auth = (_username, _password) if _username else None

            if record_type in ['photo', 'timelapse']:
                path_tmp = "/tmp/tmpimg.jpg"
                try:
                    os.remove(path_tmp)
                except FileNotFoundError:
                    pass

                try:
                    r = requests.get(settings.url_still, headers=headers, auth=_auth, verify=False)
                    if r.status_code == 200:
                        open(path_tmp, 'wb').write(r.content)

                        img_orig = cv2.imread(path_tmp)

                        if img_orig is not None and img_orig.shape is not None:
                            if any((settings.hflip, settings.vflip, settings.rotation)):
                                if settings.hflip and settings.vflip:
                                    img_edited = cv2.flip(img_orig, -1)
                                elif settings.hflip:
                                    img_edited = cv2.flip(img_orig, 1)
                                elif settings.vflip:
                                    img_edited = cv2.flip(img_orig, 0)

                                if settings.rotation:
                                    img_edited = imutils.rotate_bound(img_orig, settings.rotation)

                                cv2.imwrite(path_file, img_edited)
                            else:
                                cv2.imwrite(path_file, img_orig)

                        os.rename(path_tmp, path_file)
                    else:
                        logger.error(f"Could not download image. Status code: {r.status_code}, content: {r.content}")
                except requests.HTTPError as err:
                    logger.error(f"HTTPError: {err}")
                except Exception as err:
                    logger.exception(err)

            elif record_type == 'video':
                pass  # No video (yet)
        except:
            logger.exception("http_address_requests")

    elif settings.library == 'ip_snapshot':
        # 가벼운 방식: HTTP 로 JPEG 한 장을 받아 그대로 저장한다(디코딩 없음).
        # 회전·반전이 설정된 경우에만 OpenCV 로 다시 쓴다.
        try:
            from aot.aot_flask.camera.camera_ip_snapshot import (
                snapshot_headers, snapshot_verify)
            if record_type in ['photo', 'timelapse']:
                data = fetch_snapshot(
                    settings.url_still,
                    getattr(settings, 'auth_username', '') or '',
                    getattr(settings, 'auth_password', '') or '',
                    verify=snapshot_verify(settings),
                    headers=snapshot_headers(settings))
                if any((settings.hflip, settings.vflip, settings.rotation)):
                    import cv2
                    import imutils
                    import numpy as np
                    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
                    if settings.hflip and settings.vflip:
                        img = cv2.flip(img, -1)
                    elif settings.hflip:
                        img = cv2.flip(img, 1)
                    elif settings.vflip:
                        img = cv2.flip(img, 0)
                    if settings.rotation:
                        img = imutils.rotate_bound(img, settings.rotation)
                    cv2.imwrite(path_file, img)
                else:
                    with open(path_file, 'wb') as out:
                        out.write(data)
        except SnapshotError as err:
            logger.error("ip_snapshot: %s (%s)", err, redact_url(settings.url_still))
        except Exception:
            logger.exception("ip_snapshot capture")

    elif settings.library in ('vigi', 'onvif'):
        # 설계 §7 제안 A: 최신 프레임 파일 → 없으면 /stream6 한 번. 래치가 걸려 있으면 시도하지 않는다.
        try:
            from aot.camera_drivers import runtime as vigi_runtime
            if record_type in ['photo', 'timelapse']:
                data = vigi_runtime.snapshot_jpeg(
                    unique_id, warmup=still_warmup(settings.capture_settings))
                if any((settings.hflip, settings.vflip, settings.rotation)):
                    import cv2
                    import imutils
                    import numpy as np
                    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
                    if settings.hflip and settings.vflip:
                        img = cv2.flip(img, -1)
                    elif settings.hflip:
                        img = cv2.flip(img, 1)
                    elif settings.vflip:
                        img = cv2.flip(img, 0)
                    if settings.rotation:
                        img = imutils.rotate_bound(img, settings.rotation)
                    cv2.imwrite(path_file, img)
                else:
                    with open(path_file, 'wb') as out:
                        out.write(data)
        except vigi_runtime.snapshot_errors() as err:
            logger.error("camera driver snapshot: %s", err)
        except Exception:
            logger.exception("vigi capture")

    elif settings.library in ('opencv-python', 'opencv-python-headless', 'ip_camera'):
        # New-style library name: RTSP/HTTP streaming URL camera
        try:
            import cv2
            from urllib.parse import urlparse, urlunparse

            stream_url = getattr(settings, 'url_stream', '') or getattr(settings, 'url_still', '')
            if not stream_url:
                logger.error("opencv-python: No stream URL configured for camera %s", unique_id)
            else:
                # Inject credentials into URL for RTSP/HTTP streams
                _username = getattr(settings, 'auth_username', '') or ''
                _password = getattr(settings, 'auth_password', '') or ''
                stream_url = build_stream_url(stream_url, _username, _password)

                if record_type in ['photo', 'timelapse']:
                    cap = cv2.VideoCapture(stream_url)
                    if cap.isOpened():
                        ret, frame = read_cv2_after_warmup(
                            cap, still_warmup(settings.capture_settings))
                        cap.release()
                        if ret and frame is not None:
                            cv2.imwrite(path_file, frame)
                        else:
                            logger.error("opencv-python: Failed to read frame from stream")
                    else:
                        logger.error("opencv-python: Could not open stream")
        except Exception:
            logger.exception("opencv-python capture")

    elif settings.library == 'python-onvif-zeep':
        # ONVIF IP camera: RTSP snapshot via OpenCV with auth injection
        try:
            import cv2
            from urllib.parse import urlparse, urlunparse

            stream_url = getattr(settings, 'url_stream', '') or getattr(settings, 'url_still', '')
            if not stream_url:
                logger.error("python-onvif-zeep: No stream URL configured for camera %s", unique_id)
            else:
                _username = getattr(settings, 'auth_username', '') or ''
                _password = getattr(settings, 'auth_password', '') or ''
                stream_url = build_stream_url(stream_url, _username, _password)

                if record_type in ['photo', 'timelapse']:
                    cap = cv2.VideoCapture(stream_url)
                    if cap.isOpened():
                        ret, frame = read_cv2_after_warmup(
                            cap, still_warmup(settings.capture_settings))
                        cap.release()
                        if ret and frame is not None:
                            cv2.imwrite(path_file, frame)
                        else:
                            logger.error("python-onvif-zeep: Failed to read frame from stream")
                    else:
                        logger.error("python-onvif-zeep: Could not open stream")
        except Exception:
            logger.exception("python-onvif-zeep capture")

    try:
        set_user_grp(path_file, 'aot', 'aot')
    except Exception as err:
        logger.exception(
            f"Exception raised in 'camera_record' when setting user grp: {err}")

    # Turn off output, if configured
    if output_id and output_channel and daemon_control and not output_already_on:
        daemon_control.output_off(output_id, output_channel=output_channel.channel)

    if record_type in ['photo', 'timelapse'] and not tmp_filename and os.path.exists(path_file):
        # 파일이 실제로 생겼을 때만 마지막 촬영으로 기록한다(실패한 촬영이 '살아 있음'으로 보이지 않게).
        # Store the filename and timestamp in the database for photos and timestamps
        with session_scope(AOT_DB_PATH) as new_session:
            mod_camera = new_session.query(Camera).filter(Camera.unique_id == unique_id).first()
            if record_type == 'photo':
                mod_camera.still_last_file = filename
                mod_camera.still_last_ts = timestamp_date.timestamp()
            elif record_type == 'timelapse':
                mod_camera.timelapse_last_file = filename
                mod_camera.timelapse_last_ts = timestamp_date.timestamp()
            new_session.commit()

    if not os.path.exists(path_file):
        logger.error("No image was created. Check your settings and hardware for any issues.")
    else:
        try:
            set_user_grp(path_file, 'aot', 'aot')
            if record_type == 'photo' and not tmp_filename and \
                    ((getattr(settings, 'capture_settings', None) or {}).get('still') or {}).get('save') is False:
                # 'Save photos' off: keep only this newest photo (the widget and AI read it).
                try:
                    camera_retention.keep_only_latest(settings, 'still', filename)
                except Exception:
                    logger.exception("Could not remove older photos")
            return save_path, filename
        except Exception as err:
            logger.exception(
                f"Exception raised in 'camera_record' when setting user grp: {err}")

    return None, None


def remote_camera_ptz(camera, op, arg):
    """PTZ on a child AoT's camera (`library == 'remote_aot'`), for daemon-side callers.

    Function actions run in the daemon and must not import the web layer directly
    (check_import_layers `daemon-no-flask`). This module is already the bridge to the remote
    camera relay for captures (see `camera_record`), so the PTZ proxy goes through here too.
    Returns the same result dict as the local driver call: `ok`, `state`, `reason`.
    """
    from aot.aot_flask.camera import camera_remote_aot
    return camera_remote_aot.ptz(camera, op, arg)


def camera_ptz(camera, op, arg=None):
    """One PTZ call for daemon-side callers (Function actions), whatever the camera type.

    A child AoT's camera goes to the child; a driver camera (VIGI, ONVIF) goes through the daemon's
    control gate. Returns the driver result dict (`ok`, `state`, `reason`, sometimes `data`); never raises.
    """
    try:
        if camera.library == 'remote_aot':
            return remote_camera_ptz(camera, op, arg or {})
        return DaemonControl().camera_control_call(op, camera.unique_id, arg or {})
    except Exception as err:                                    # noqa: BLE001 — must not stop the Function
        return {'ok': False, 'state': 'error', 'reason': str(err)}


def camera_wait_arrival(camera, max_wait_s, poll_s=0.5, sleep=time.sleep, clock=time.monotonic, still_s=2.0):
    """Wait for a PTZ camera to finish moving after a preset call; at most `max_wait_s` seconds.

    Returns 'arrived' when the camera reported moving and then idle, 'still' when it reported idle for
    the first `still_s` seconds without ever moving (it was already at the preset), else 'waited'
    (the whole time passed). A camera that does not report its state gets the full wait.
    """
    try:
        limit = max(0.0, float(max_wait_s or 0))
    except (TypeError, ValueError):
        limit = 0.0
    start = clock()
    end = start + limit
    saw_moving = False
    can_ask = camera.library != 'remote_aot'          # the child relay has no status call
    while True:
        left = end - clock()
        if left <= 0:
            return 'waited'
        if not can_ask:
            sleep(left)
            return 'waited'
        sleep(min(poll_s, left))
        result = camera_ptz(camera, 'ptz_status')
        moving = (result.get('data') or {}).get('moving') if result.get('ok') else None
        if moving is None:
            can_ask = False
        elif moving:
            saw_moving = True
        elif saw_moving:
            return 'arrived'
        elif clock() - start >= still_s:              # idle since the call: nothing to wait for
            return 'still'


def count_cameras_opencv():
    """Return list of camera device IDs detected by OpenCV.

    @phase active
    @stability stable
    @dependency none
    """
    import cv2
    camera_ids = []
    max_tested = 10
    for i in range(max_tested):
        temp_camera = cv2.VideoCapture(i)
        if temp_camera.isOpened():
            temp_camera.release()
            camera_ids.append(i)
    return camera_ids
