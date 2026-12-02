# coding=utf-8
import io
import logging
import os
import traceback
import uuid

import flask_login
from flask import send_file
from flask_accept import accept
from flask_restx import Resource, abort

from aot.config import PATH_CAMERAS
from aot.databases.models import Camera
from aot.devices.camera import camera_record
from aot.aot_flask.access import camera_share, scope
from aot.aot_flask.api import api, default_responses
from aot.aot_flask.utils import utils_general
from aot.utils.system_pi import assure_path_exists

logger = logging.getLogger(__name__)

def _is_inside(path_file, base):
    """`path_file` 가 `base` 폴더 안인가 — 해석된 경로를 구분자까지 맞춰 비교한다."""
    base_real = os.path.realpath(base)
    file_real = os.path.realpath(path_file)
    return file_real == base_real or file_real.startswith(base_real + os.sep)


ns_camera = api.namespace(
    'cameras', description='Camera operations')


@ns_camera.route('/capture_image/<string:unique_id>')
@ns_camera.doc(
    security='apikey',
    responses=default_responses,
    params={
        'unique_id': 'The unique ID of the camera'
    }
)
class CameraCaptureImage(Resource):
    """Returns the last image acquired by a camera"""

    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def get(self, unique_id):
        """get last camera image."""
        if not utils_general.user_has_permission('view_camera'):
            abort(403)

        camera = Camera.query.filter(Camera.unique_id == unique_id).first()

        if camera_share.is_device_link_request():
            abort(404)      # a device-link key captures through /api/camera/shared only
        if not camera:
            abort(422, custom='No camera with ID found')
        if not scope.can_operate_device(camera.unique_id):
            abort(403)

        # 호출마다 고유한 임시 파일 — 동시 호출이 서로의 사진을 덮어쓰지 않는다.
        tmp_filename = f'{camera.unique_id}_{uuid.uuid4().hex}_tmp.jpg'

        path, filename = camera_record('photo', camera.unique_id, tmp_filename=tmp_filename)
        if not path and not filename:
            abort(422, custom="Could not acquire image.")
        image_path = os.path.join(path, filename)
        try:
            with open(image_path, 'rb') as fh:
                data = fh.read()
        except Exception:
            abort(500,
                  message='An exception occurred',
                  error=traceback.format_exc())
        finally:
            try:
                os.remove(image_path)
            except OSError:
                pass
        return send_file(io.BytesIO(data), mimetype='image/jpeg')


@ns_camera.route('/last_image/<string:unique_id>/<string:img_type>')
@ns_camera.doc(
    security='apikey',
    responses=default_responses,
    params={
        'unique_id': 'The unique ID of the camera',
        'img_type': 'The type of image to return, either "still" or "timelapse"'
    }
)
class CameraGetLastImage(Resource):
    """Returns the last image acquired by a camera"""

    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def get(self, unique_id, img_type):
        """get last camera image."""
        if not utils_general.user_has_permission('view_camera'):
            abort(403)

        camera = Camera.query.filter(Camera.unique_id == unique_id).first()

        if camera_share.is_device_link_request() and (
                not camera or camera_share.device_link_denies(camera, 'view')):
            abort(404)
        if not camera:
            abort(422, custom='No camera with ID found')
        if not scope.can_operate_device(camera.unique_id):
            abort(403)
        if img_type not in ["still", "timelapse"]:
            abort(422, custom='Type not "still" or "timelapse"')

        (latest_img_still_ts,
         latest_img_still_size,
         latest_img_still,
         latest_img_tl_ts,
         latest_img_tl_size,
         latest_img_tl,
         time_lapse_imgs) = utils_general.get_camera_image_info()

        camera_path = assure_path_exists(
            os.path.join(PATH_CAMERAS, unique_id))

        path = ""
        filename = ""
        if img_type == 'still':
            filename = latest_img_still[unique_id]
            if camera.path_still:
                path = camera.path_still
            else:
                path = os.path.join(camera_path, img_type)
        elif img_type == 'timelapse':
            filename = latest_img_tl[unique_id]
            if camera.path_timelapse:
                path = camera.path_timelapse
            else:
                path = os.path.join(camera_path, img_type)
        else:
            abort(422, custom=f'Unknown image type: {img_type}')

        if path and os.path.isdir(path):
            files = (files for files in os.listdir(path)
                     if os.path.isfile(os.path.join(path, files)))
        else:
            files = []

        try:
            if filename and filename in files:
                path_file = os.path.join(path, filename)
                if _is_inside(path_file, path):
                    return send_file(path_file, mimetype='image/jpeg')

            return abort(500)
        except Exception:
            abort(500,
                  message='An exception occurred',
                  error=traceback.format_exc())


@ns_camera.route('/info/<string:unique_id>')
@ns_camera.doc(
    security='apikey',
    responses=default_responses,
    params={
        'unique_id': 'The unique ID of the camera'
    }
)
class CameraGetInfo(Resource):
    """Returns information about a specific camera"""

    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def get(self, unique_id):
        """get camera information."""
        if not utils_general.user_has_permission('view_camera'):
            abort(403)

        camera = Camera.query.filter(Camera.unique_id == unique_id).first()

        if camera_share.is_device_link_request() and (
                not camera or camera_share.device_link_denies(camera, 'view')):
            abort(404)
        if not camera:
            abort(422, custom='No camera with ID found')
        if not scope.can_operate_device(camera.unique_id):
            abort(403)

        info = {
            'unique_id': camera.unique_id,
            'name': camera.name,
            'width': camera.width,
            'height': camera.height,
            'library': camera.library
        }
        if camera_share.is_device_link_request():
            return info          # a parent reads shared cameras through /shared; never URLs
        if utils_general.user_has_permission('edit_controllers', silent=True):
            info.update(url_stream=camera.url_stream, url_still=camera.url_still,
                        auth_username=camera.auth_username)
        else:
            # `rtsp://user:pass@host` must not reach someone who cannot edit the camera
            info.update(url_stream=camera_share.mask_userinfo(camera.url_stream),
                        url_still=camera_share.mask_userinfo(camera.url_still))
        return info


# ---------------------------------------------------------------------------
# Shared cameras: what a parent AoT (device-link key) sees and controls.
#
# Every route checks, in this order: role permission -> camera exists -> share flag
# (device keys only; an unshared, out-of-scope or missing camera is the same 404) ->
# group scope -> capacity. See aot/aot_flask/access/camera_share.py.
# ---------------------------------------------------------------------------
import json  # noqa: E402
import time  # noqa: E402

from flask import Response, request  # noqa: E402


_VIEW_KINDS = ('still', 'timelapse', 'video')
_PTZ_OPS = {'move': 'ptz_move', 'keepalive': 'ptz_keepalive', 'stop': 'ptz_stop',
            'goto': 'ptz_goto'}          # preset set / remove are never exposed here
_PTZ_ARGS = ('vector', 'speed', 'preset')
_MEDIA_LIMIT_DEFAULT, _MEDIA_LIMIT_MAX = 100, 500


def _err(code, error, message='', **headers):
    body = {'error': error}
    if message:
        body['message'] = message
    return body, code, headers


def _shared_camera(unique_id, need='view'):
    """(camera, None) or (None, error response). Order: role, existence, share flag, scope."""
    permission = 'edit_controllers' if need == 'control' else 'view_camera'
    if not utils_general.user_has_permission(permission, silent=True):
        return None, _err(403, 'forbidden', 'Insufficient permission: ' + permission)
    camera = Camera.query.filter(Camera.unique_id == unique_id).first()
    device = camera_share.is_device_link_request()
    if camera is None or not camera_share.shareable(camera):
        return None, _err(404, 'not_found')
    if device and not camera_share.share_allows(camera, need):
        return None, _err(404, 'not_found')          # same answer as a camera that is not there
    if not scope.can_operate_device(camera.unique_id):
        return None, (_err(404, 'not_found') if device else _err(403, 'forbidden', scope.deny_message()))
    return camera, None


def _read_limited(camera, what):
    """429 response when this key polls `what` for this camera faster than 4 times a second."""
    wait = camera_share.read_rate_wait(camera.unique_id, what)
    if wait:
        return _err(429, 'rate_limited', '%s rate limit' % what,
                    **{'Retry-After': str(max(1, int(wait + 0.999)))})
    return None


def _audit(op, camera, result='success', **extra):
    """Every state-changing call is audited with its origin (a header-bearing device key is `parent`)."""
    try:
        from aot.utils import audit
        from aot.utils.command_origin import resolve_origin
        detail = dict(extra, via='shared_api', origin=resolve_origin())
        audit.audit_log(action='camera_' + op, target_type='Camera',
                        target_id=camera.unique_id, target_name=camera.name,
                        result=result, detail=json.dumps(detail, default=str))
    except Exception:
        logger.exception('shared camera audit failed')


def _iso_epoch(epoch):
    from datetime import datetime, timezone
    from aot.utils.timekit import iso_utc
    if not epoch:
        return None
    return iso_utc(datetime.fromtimestamp(float(epoch), tz=timezone.utc))


_SHARED = {'security': 'apikey', 'responses': default_responses}


@ns_camera.route('/shared')
@ns_camera.doc(**_SHARED)
class SharedCameraList(Resource):
    """Cameras shared with the caller (same items as the manifest `cameras` block)."""

    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def get(self):
        if not utils_general.user_has_permission('view_camera', silent=True):
            return _err(403, 'forbidden', 'Insufficient permission: view_camera')
        return {'cameras': camera_share.shared_items(scope.can_operate_device)}


@ns_camera.route('/shared/<string:unique_id>/status')
@ns_camera.doc(**_SHARED)
class SharedCameraStatus(Resource):
    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def get(self, unique_id):
        camera, error = _shared_camera(unique_id)
        if error:
            return error
        limited = _read_limited(camera, 'status')
        if limited:
            return limited
        from aot.utils import camera_recorder
        caps = camera_share.capabilities(camera)
        src = camera_share.snapshot_source(camera)
        item = camera_share.item_for(camera, scope.can_operate_device)
        return {
            'id': item['id'], 'name': item['name'], 'type': item['type'],
            'control': item['control'], 'caps': caps, 'limits': item['limits'],
            'last_ts': _iso_epoch(src[2] / 1e9) if src else None,
            'timelapse': {'on': bool(camera.timelapse_started),
                          'paused': bool(camera.timelapse_paused),
                          'interval': camera.timelapse_interval,
                          'last_ts': _iso_epoch(camera.timelapse_last_ts)},
            'record': {'on': bool(camera_recorder.settings_of(camera)['on']),
                       'supported': 'record' in caps},
            'stream': {'available': 'stream' in caps,
                       'viewers_left': item['limits']['viewers_left']},
        }


@ns_camera.route('/shared/<string:unique_id>/snapshot')
@ns_camera.doc(**_SHARED)
class SharedCameraSnapshot(Resource):
    """Newest picture. Never starts a capture. ETag + 304; `X-Frame-Age` is the picture's age in seconds."""

    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def get(self, unique_id):
        camera, error = _shared_camera(unique_id)
        if error:
            return error
        wait = camera_share.rate_allows(camera.unique_id, camera_share.snapshot_interval())
        if wait:
            return _err(429, 'rate_limited', 'snapshot rate limit',
                        **{'Retry-After': str(max(1, int(wait + 0.999)))})
        src = camera_share.snapshot_source(camera)
        if src is None:
            return _err(404, 'no_image')
        from aot.utils.timekit import utc_now
        path, kind, mtime_ns, size = src
        etag = camera_share.etag_of(mtime_ns, size)
        headers = {'ETag': etag, 'Cache-Control': 'no-cache',
                   'X-Frame-Age': str(max(0, int(utc_now().timestamp() - mtime_ns / 1e9))),
                   'X-Frame-Source': kind}
        if camera_share.etag_matches(request.headers.get('If-None-Match'), etag):
            return Response(status=304, headers=headers)
        try:
            with open(path, 'rb') as fh:
                data = fh.read()
        except OSError:
            return _err(404, 'no_image')
        return Response(data, mimetype='image/jpeg', headers=headers)


@ns_camera.route('/shared/<string:unique_id>/stream')
@ns_camera.doc(**_SHARED)
class SharedCameraStream(Resource):
    """MJPEG relay source. One parent connection is one viewer, whatever it fans out to."""

    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def get(self, unique_id):
        camera, error = _shared_camera(unique_id)
        if error:
            return error
        from importlib import import_module
        from aot.utils import camera_capacity
        # Pressure lowers the frame rate (down to snapshot rate); it never refuses a viewer. A
        # refusal sent the parent to a snapshot poll that nothing refreshed (experiment 2026-11-29).
        lim = camera_capacity.limits()
        fps = lim['fps'] if lim['reencode'] else camera_capacity.SNAPSHOT_FPS
        if 'stream' not in camera_share.capabilities(camera):
            return _err(404, 'no_stream')
        stream_cls = import_module('aot.aot_flask.camera.camera_' + camera.library).Camera
        stream_cls.set_camera_options(camera)
        try:
            viewer = stream_cls(unique_id=camera.unique_id)
        except camera_capacity.ViewerLimitExceeded as exc:
            return _err(429, 'capacity', str(exc), **{'Retry-After': '10'})
        except TimeoutError as exc:
            return _err(504, 'no_frame', str(exc))
        from aot.aot_flask.routes_general import gen
        return Response(camera_share.cap_parts(gen(viewer), fps),
                        mimetype='multipart/x-mixed-replace; boundary=frame')


def _int_arg(name, default, low, high):
    try:
        value = int(request.args.get(name, default))
    except (TypeError, ValueError):
        raise ValueError(name)
    return max(low, min(high, value))


@ns_camera.route('/shared/<string:unique_id>/media')
@ns_camera.doc(**_SHARED)
class SharedCameraMedia(Resource):
    """List files: `?kind=still|timelapse|video[,...]` (default all), `from`, `to`, `limit`. Newest first."""

    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def get(self, unique_id):
        camera, error = _shared_camera(unique_id)
        if error:
            return error
        limited = _read_limited(camera, 'media')
        if limited:
            return limited
        # `kind` may list several kinds ("still,timelapse") — one request instead of one per kind.
        kinds = tuple(k for k in (request.args.get('kind') or '').replace(' ', '').split(',') if k)
        if any(k not in _VIEW_KINDS for k in kinds):
            return _err(400, 'bad_request', 'kind must be still, timelapse or video')
        try:
            limit = _int_arg('limit', _MEDIA_LIMIT_DEFAULT, 1, _MEDIA_LIMIT_MAX)
            start, end = camera_share.parse_media_window(request.args.get('from'),
                                                         request.args.get('to'))
        except ValueError as exc:
            return _err(400, 'bad_request', 'could not read %s' % exc)
        items = camera_share.media_listing(camera, kinds or _VIEW_KINDS,
                                           start, end, limit)
        return {'media': items}


@ns_camera.route('/shared/<string:unique_id>/media/<path:ref>')
@ns_camera.doc(**_SHARED)
class SharedCameraMediaFile(Resource):
    """One file by ref (`camera:<id>/<name>` or just `<name>`). Range requests work."""

    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def get(self, unique_id, ref):
        camera, error = _shared_camera(unique_id)
        if error:
            return error
        name = ref
        if '/' in ref:
            head, _sep, name = ref.partition('/')
            if head != 'camera:' + camera.unique_id:
                return _err(404, 'not_found')
        from aot.tools.data_tools import camera_media
        hit = camera_media.resolve_file(camera, name)
        if hit is None:
            return _err(404, 'not_found')
        path, _kind = hit
        sem, taken = camera_share.media_slot_acquire()
        if not taken:
            return _err(429, 'rate_limited', 'one media download at a time',
                        **{'Retry-After': '2'})
        try:
            import mimetypes
            response = send_file(path, mimetype=mimetypes.guess_type(path)[0]
                                 or 'application/octet-stream',
                                 conditional=True, max_age=0)
        except Exception:
            sem.release()
            raise
        # Release when the body is closed. Wrapping the iterable (not call_on_close) survives
        # the layers above that rebuild the response object.
        from werkzeug.wsgi import ClosingIterator
        response.direct_passthrough = False
        released = []

        def release_once():
            if not released:
                released.append(True)
                sem.release()
        response.response = ClosingIterator(response.response, release_once)
        return response


@ns_camera.route('/shared/<string:unique_id>/events')
@ns_camera.doc(**_SHARED)
class SharedCameraEvents(Resource):
    """Camera events with id > `after` (oldest first). `next` is the cursor for the following call."""

    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def get(self, unique_id):
        camera, error = _shared_camera(unique_id)
        if error:
            return error
        limited = _read_limited(camera, 'events')
        if limited:
            return limited
        try:
            after = _int_arg('after', 0, 0, 2 ** 62)
            limit = _int_arg('limit', _MEDIA_LIMIT_DEFAULT, 1, _MEDIA_LIMIT_MAX)
        except ValueError as exc:
            return _err(400, 'bad_request', 'could not read %s' % exc)
        if camera.library not in ('vigi', 'onvif'):
            return {'events': [], 'next': after}
        items, cursor = camera_share.events_after(camera, after, limit)
        return {'events': items, 'next': cursor}


@ns_camera.route('/shared/<string:unique_id>/capture')
@ns_camera.doc(**_SHARED)
class SharedCameraCapture(Resource):
    """Take one picture (same busy / pending rules as the camera page)."""

    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def post(self, unique_id):
        camera, error = _shared_camera(unique_id, 'control')
        if error:
            return error
        from aot.aot_flask.routes_camera import _run_capture
        from aot.utils.timekit import iso_utc, utc_now
        state, result = _run_capture('photo', camera.unique_id)
        if state == 'busy':
            _audit('capture', camera, 'failure', reason='busy')
            return _err(409, 'busy', 'Capture already in progress')
        if state == 'pending':
            _audit('capture', camera, pending=True)
            return {'status': 'success', 'pending': True, 'ts': iso_utc(utc_now())}
        path, filename = result
        if not (path and filename):
            _audit('capture', camera, 'failure', reason='capture_failed')
            return _err(500, 'capture_failed')
        from aot.tools.data_tools import camera_media
        _audit('capture', camera)
        return {'status': 'success', 'pending': False, 'ts': iso_utc(utc_now()),
                'ref': camera_media.frame_ref(camera, filename)}


@ns_camera.route('/shared/<string:unique_id>/ptz/<string:op>')
@ns_camera.doc(**_SHARED)
class SharedCameraPtz(Resource):
    """PTZ: move, keepalive, stop, goto. The camera's own dead-man stop is the lease."""

    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def post(self, unique_id, op):
        if op not in _PTZ_OPS:
            return _err(404, 'not_found')
        camera, error = _shared_camera(unique_id, 'control')
        if error:
            return error
        if 'ptz' not in camera_share.capabilities(camera):
            return _err(404, 'not_found')
        if not scope.can_operate_device(camera.unique_id):     # already asked in _shared_camera; kept here so the control call is gated in place
            return _err(404, 'not_found')
        body = request.get_json(silent=True) or {}
        arg = {k: body[k] for k in _PTZ_ARGS if k in body}
        from aot.aot_client import DaemonControl
        result = DaemonControl().camera_control_call(_PTZ_OPS[op], camera.unique_id, arg)
        ok = bool(result.get('ok'))
        if op != 'keepalive':                       # a keepalive every few seconds would flood the log
            _audit('ptz_' + op, camera, 'success' if ok else 'failure',
                   state=result.get('state'))
        if ok:
            return {'status': 'success', 'result': result}
        code = 503 if result.get('state') == 'daemon_unreachable' else 409
        return {'status': 'error', 'result': result}, code


@ns_camera.route('/shared/<string:unique_id>/timelapse')
@ns_camera.doc(**_SHARED)
class SharedCameraTimelapse(Resource):
    """Start or stop the timelapse: `{on, interval?, duration?}` (seconds). No lease: a link drop keeps collecting."""

    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def post(self, unique_id):
        camera, error = _shared_camera(unique_id, 'control')
        if error:
            return error
        body = request.get_json(silent=True) or {}
        if not isinstance(body.get('on'), bool):
            return _err(400, 'bad_request', '"on" must be true or false')
        from aot.aot_flask.extensions import db
        from aot.aot_flask.utils import utils_camera
        from aot.utils.timekit import utc_now
        if body['on']:
            interval = utils_camera.timelapse_start(
                camera, utc_now().timestamp(), interval=body.get('interval'),
                duration=body.get('duration'))
        else:
            utils_camera.timelapse_clear(camera)
            interval = None
        db.session.commit()
        _audit('timelapse', camera, on=body['on'], interval=interval)
        return {'status': 'success', 'on': body['on'], 'interval': interval}


@ns_camera.route('/shared/<string:unique_id>/record')
@ns_camera.doc(**_SHARED)
class SharedCameraRecord(Resource):
    """Continuous recording on or off (`{on}`): the same switch as the camera settings. No lease."""

    @accept('application/vnd.aot.v1+json')
    @flask_login.login_required
    def post(self, unique_id):
        camera, error = _shared_camera(unique_id, 'control')
        if error:
            return error
        body = request.get_json(silent=True) or {}
        if not isinstance(body.get('on'), bool):
            return _err(400, 'bad_request', '"on" must be true or false')
        from aot.aot_flask.extensions import db
        from aot.utils import camera_recorder
        reason = camera_recorder.supported(camera)
        if reason is not None:
            return _err(409, 'record_unsupported', str(reason))
        cs = dict(camera.capture_settings or {})
        rec = dict(cs.get('record') or {})
        rec['on'] = body['on']
        cs['record'] = rec
        camera.capture_settings = cs
        db.session.commit()
        _audit('record', camera, on=body['on'])
        return {'status': 'success', 'on': body['on']}
