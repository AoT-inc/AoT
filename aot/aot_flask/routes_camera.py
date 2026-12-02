# coding=utf-8
import os
import threading

from flask import Blueprint, render_template, request, jsonify, flash, redirect, url_for, send_file
from flask_babel import gettext
from flask_login import login_required, current_user

from aot.aot_flask.access import camera_share, scope
from aot.aot_flask.extensions import db
from aot.aot_flask.forms import forms_camera
from aot.databases.models import Camera, Misc
from aot.aot_flask.utils import utils_general, utils_camera
from aot.config import PATH_CAMERAS
from aot.config_translations import TRANSLATIONS

blueprint = Blueprint(
    'routes_camera',
    __name__,
    static_folder='../static',
    template_folder='../templates'
)


#: 보기만 하는 엔드포인트 — 역할의 `view_camera`.
_VIEW_ENDPOINTS = frozenset({
    'routes_camera.camera_last_image',
    'routes_camera.camera_remote_status',
    'routes_camera.camera_liveness',
    'routes_camera.camera_grid',
    'routes_camera.camera_render_status',
})

#: 카메라를 바꾸거나 움직이는 엔드포인트 — `edit_controllers`(`/camera_submit`
#: 이 쓰던 기준). `/camera` 는 GET 이 보기, POST 가 추가·수정·삭제다.
_EDIT_ENDPOINTS = frozenset({
    'routes_camera.camera_detect',
    'routes_camera.camera_save_order',
    'routes_camera.camera_capture',
    'routes_camera.camera_timelapse',
    'routes_camera.camera_record_video',
    'routes_camera.camera_render_start',
})


@blueprint.before_request
def _require_camera_permission():
    """역할 검사 — 이 블루프린트는 로그인만 보고 있었다.

    2026-09-18 E2E 가 실측: 게스트(모든 권한 거짓)가 카메라 화면을 열고, 카메라를
    추가·수정(저장 경로 포함)·삭제하고, 촬영을 시킬 수 있었다. `view_camera` 는
    역할 설정 화면에서 켜고 끌 수 있었지만 **어디서도 검사되지 않았다.**
    """
    if not current_user.is_authenticated:
        return None   # login_required 가 로그인으로 돌려보낸다

    endpoint = request.endpoint
    if (endpoint in ('routes_camera.page_camera', 'routes_camera.camera_detect', 'routes_camera.camera_grid')
            and camera_share.is_device_link_request()):
        # The camera page lists every camera with its connection fields: not for a
        # device-link key (a parent reads shared cameras through the shared API only).
        return jsonify({'status': 'error', 'message': 'Forbidden'}), 403
    if endpoint == 'routes_camera.page_camera':
        permission = 'edit_controllers' if request.method == 'POST' else 'view_camera'
    elif endpoint in _VIEW_ENDPOINTS:
        permission = 'view_camera'
    elif endpoint in _EDIT_ENDPOINTS:
        permission = 'edit_controllers'
    else:
        return None

    if utils_general.user_has_permission(permission, silent=True):
        return None
    message = gettext("Insufficient permission: %(permission)s",
                      permission=permission)
    if endpoint == 'routes_camera.page_camera':
        flash(message, 'error')
        return redirect(url_for('routes_general.home'))
    return jsonify({'status': 'error', 'message': message}), 403


def _scope_denied(camera_id):
    """그 카메라의 탭 스코프에서 막히면 403 응답, 아니면 None.

    역할 검사(`_require_camera_permission`)에 이은 두 번째 문이다 — 드라이버 경로
    (`routes_camera_driver`)와 같은 `scope.can_operate_device` 를 쓴다. 스코프에는
    보기·조작을 가르는 단계가 없으므로 보기 경로도 같은 판정을 쓴다.
    """
    if scope.can_operate_device(camera_id):
        return None
    return jsonify({'status': 'error', 'message': scope.deny_message()}), 403


def _is_remote(camera):
    return getattr(camera, 'library', None) == 'remote_aot'


def _remote_error(err):
    """하위의 거절·오류를 사용자에게 그대로 — (json, http status). 자동 재시도하지 않는다."""
    status = getattr(err, 'status', None)
    message = str((getattr(err, 'payload', None) or {}).get('message') or err)
    if status in (409, 429):
        return (jsonify({'status': 'error', 'code': getattr(err, 'code', ''),
                         'message': message, 'retry_after': getattr(err, 'retry_after', None)}),
                status)
    if status:
        return jsonify({'status': 'error', 'message': message}), 502
    return jsonify({'status': 'error',
                    'message': gettext('The child AoT could not be reached')}), 502


#: 수동 촬영·녹화가 요청 스레드를 붙잡는 최대 시간(초). 넘으면 작업은 뒤에서 계속
#: 돌고 응답은 먼저 나간다(gunicorn 스레드가 8개뿐이라 길게 잡으면 앱이 멈춘다).
_CAPTURE_WAIT_S = 5.0
_CAPTURE_INFLIGHT = {}
_CAPTURE_LOCK = threading.Lock()


def _run_capture(kind, camera_id):
    """`camera_record(kind, camera_id)` 를 짧게 사는 작업 스레드에서 돌린다.

    반환: ('busy'|'done'|'pending', (path, filename)|None). 같은 카메라의 촬영이 아직
    돌고 있으면 'busy'. `_CAPTURE_WAIT_S` 안에 끝나면 'done'(결과 포함), 아니면 'pending'.
    """
    from aot.devices.camera import camera_record

    key = (camera_id, kind)
    with _CAPTURE_LOCK:
        running = _CAPTURE_INFLIGHT.get(key)
        if running is not None and running.is_alive():
            return 'busy', None
        result = {}

        def work():
            try:
                result['value'] = camera_record(kind, camera_id)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("manual %s failed", kind)
                result['value'] = (None, None)
            finally:
                with _CAPTURE_LOCK:
                    if _CAPTURE_INFLIGHT.get(key) is threading.current_thread():
                        _CAPTURE_INFLIGHT.pop(key, None)

        thread = threading.Thread(target=work, daemon=True)
        _CAPTURE_INFLIGHT[key] = thread
        thread.start()
    thread.join(_CAPTURE_WAIT_S)
    if thread.is_alive():
        return 'pending', None
    return 'done', result.get('value') or (None, None)


@blueprint.route('/camera', methods=('GET', 'POST'))
@login_required
def page_camera():
    """카메라 페이지"""
    from aot.utils.camera_platform import PlatformDetector
    from aot.utils.camera_types import CAMERA_TYPES
    
    form_add_camera = forms_camera.CameraAdd()
    form_mod_camera = forms_camera.CameraMod()

    platform = PlatformDetector.detect_platform()
    available_camera_types = PlatformDetector.get_camera_types_for_platform(platform)
    detected_cameras = PlatformDetector.detect_available_cameras()
    
    # 카메라 목록 조회
    cameras = Camera.query.order_by(Camera.position_y, Camera.id).all()

    # POST 요청 처리
    if request.method == 'POST':
        action = None
        # 삭제를 **저장보다 먼저** 본다. 설정 폼에는 Enter 로도 저장되도록
        # `camera_mod` 숨은 칸이 늘 들어 있어서, 삭제 단추가 `camera_delete` 를
        # 덧붙여 보내도 저장 분기가 먼저 잡았다 — 확인창까지 거친 삭제가 조용히
        # 저장으로 처리되고 카메라는 남았다(2026-09-18 E2E 실측).
        if 'camera_add' in request.form:
            utils_camera.camera_add(form_add_camera, platform)
        elif 'camera_delete' in request.form:
            utils_camera.camera_delete(request.form.get('camera_id'),
                                       delete_files=request.form.get('delete_files') == 'y')
        elif 'camera_orphans_delete' in request.form:
            from aot.utils import camera_retention
            n = camera_retention.delete_orphans()
            flash(gettext('Files of deleted cameras removed: %(n)d', n=n), 'success')
        elif 'camera_activate' in request.form:
            utils_camera.camera_activate(request.form.get('camera_id'))
        elif 'camera_deactivate' in request.form:
            utils_camera.camera_deactivate(request.form.get('camera_id'))
        elif 'camera_mod' in request.form:
            utils_camera.camera_mod(form_mod_camera, request.form.get('camera_id'))

        return redirect(url_for('routes_camera.page_camera'))

    misc = Misc.query.first()

    # VIGI 카메라의 드라이버 상태(비밀 없음)와 탭 목록 — 설정 모달이 쓴다
    from aot.camera_drivers.status import build_status, recent_events
    from aot.aot_flask.extensions import db
    from aot.databases.models import CameraDriver, Tab
    vigi_ids = [c.unique_id for c in cameras if c.library in ('vigi', 'onvif')]   # 상태 dict 이름은 템플릿 호환
    vigi_status = {}
    if vigi_ids:
        rows = {r.camera_id: r for r in CameraDriver.query.filter(
            CameraDriver.camera_id.in_(vigi_ids)).all()}
        vigi_status = {cid: build_status(rows.get(cid), recent_events(db.session, cid))
                       for cid in vigi_ids}

    # 카메라 조작 패널(PTZ·주야·경보)은 조작할 수 있는 사람에게만 그린다 —
    # 제어 경로(/camera/driver/<id>/control/*)와 같은 두 문: 역할 → 그 카메라의 탭 스코프.
    vigi_can_control = {}
    remote_info = {}
    for c in cameras:
        if _is_remote(c):
            from aot.aot_flask.camera import camera_remote_aot
            caps, control, missing = camera_remote_aot.link_info(c)
            remote_info[c.unique_id] = {'caps': sorted(caps), 'control': control and not missing,
                                        'missing': missing}
    if utils_general.user_has_permission('edit_controllers', silent=True):
        from aot.aot_flask.access import scope
        vigi_can_control = {cid: scope.can_operate_device(cid) for cid in vigi_ids}
        for cid, info in remote_info.items():
            vigi_can_control[cid] = (info['control'] and 'ptz' in info['caps']
                                     and scope.can_operate_device(cid))

    return render_template(
        'pages/camera.html',
        vigi_status=vigi_status,
        vigi_can_control=vigi_can_control,
        remote_info=remote_info,
        camera_storage=utils_camera.storage_views(cameras),
        tabs=Tab.query.order_by(Tab.name).all(),
        cameras=cameras,
        dict_cameras=CAMERA_TYPES,
        available_camera_types=available_camera_types,
        detected_cameras=detected_cameras,
        platform=platform,
        dict_translation=TRANSLATIONS,
        form_add_camera=form_add_camera,
        form_mod_camera=form_mod_camera,
        misc=misc
    )


@blueprint.route('/camera/detect', methods=['GET'])
@login_required
def camera_detect():
    """카메라 자동 감지 API"""
    from aot.utils.camera_platform import PlatformDetector
    try:
        platform = PlatformDetector.detect_platform()
        detected = PlatformDetector.detect_available_cameras()
        return jsonify({'status': 'success', 'platform': platform, 'cameras': detected})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


@blueprint.route('/camera/save_order', methods=['POST'])
@login_required
def camera_save_order():
    """카메라 순서 저장"""
    positions = request.get_json()
    
    if not positions:
        return jsonify({'status': 'error', 'message': 'No data received'}), 400

    for camera_id, position_y in positions.items():
        camera = Camera.query.filter_by(unique_id=camera_id).first()
        if camera:
            camera.position_y = position_y
    
    db.session.commit()

    return jsonify({'status': 'success'})


@blueprint.route('/camera/capture/<camera_id>', methods=['POST'])
@login_required
def camera_capture(camera_id):
    """스냅샷 촬영 API"""
    camera = Camera.query.filter_by(unique_id=camera_id).first()
    if not camera:
        return jsonify({'status': 'error', 'message': gettext('Camera not found')}), 404
    denied = _scope_denied(camera_id)
    if denied:
        return denied

    from aot.utils.timekit import utc_now
    from aot.utils.timekit import iso_at, FARM
    state, result = _run_capture('photo', camera_id)
    if state == 'busy':
        return jsonify({'status': 'error',
                        'message': gettext('Capture already in progress')}), 409
    if state == 'pending':
        # 아직 찍는 중 — 페이지는 status 만 본다. 파일 이름은 아직 없다.
        return jsonify({'status': 'success', 'pending': True,
                        'timestamp': iso_at(utc_now(), FARM)})
    path, filename = result
    if path and filename:
        return jsonify({
            'status': 'success',
            'filename': filename,
            'timestamp': iso_at(utc_now(), FARM)
        })
    if _is_remote(camera):
        from aot.aot_flask.camera import camera_remote_aot
        why = camera_remote_aot.refusal(camera_id)
        if why and why.get('status') in (403, 409, 429):
            return jsonify({'status': 'error', 'code': why.get('code'),
                            'message': why.get('message'),
                            'retry_after': why.get('retry_after')}), why['status']
    return jsonify({'status': 'error', 'message': gettext('Capture failed')}), 500


@blueprint.route('/camera/remote/<camera_id>/status')
@login_required
def camera_remote_status(camera_id):
    """원격 카메라 상태(ok·offline·missing)와 나이 — 화면의 상태 줄이 읽는다."""
    camera = Camera.query.filter_by(unique_id=camera_id).first()
    if not camera or not _is_remote(camera):
        return jsonify({'status': 'error', 'message': gettext('Camera not found')}), 404
    denied = _scope_denied(camera_id)
    if denied:
        return denied
    from aot.aot_flask.camera import camera_remote_aot
    info = camera_remote_aot.status(camera)
    snap = camera_remote_aot.snapshot_cached(camera_id) or {}
    info['age'] = snap.get('age')
    return jsonify({'status': 'success', 'remote': info})


@blueprint.route('/camera/grid')
@login_required
def camera_grid():
    """All cameras the user may see, as one grid of small pictures."""
    cameras = [c for c in Camera.query.filter_by(is_activated=True).order_by(Camera.position_y, Camera.id).all()
               if scope.can_operate_device(c.unique_id)]
    return render_template('pages/camera_grid.html', cameras=[
        {'unique_id': c.unique_id, 'name': c.name} for c in cameras],
        dict_translation=TRANSLATIONS)


@blueprint.route('/camera/<camera_id>/liveness')
@login_required
def camera_liveness(camera_id):
    """Online / offline / unknown / inactive of any camera, plus the age of the newest frame."""
    camera = Camera.query.filter_by(unique_id=camera_id).first()
    if not camera or camera_share.device_link_denies(camera, 'view'):
        return jsonify({'status': 'error', 'message': gettext('Camera not found')}), 404
    denied = _scope_denied(camera_id)
    if denied:
        return denied
    from aot.utils import camera_liveness
    if _is_remote(camera):
        from aot.aot_flask.camera import camera_remote_aot
        info = camera_remote_aot.status(camera)
        snap = camera_remote_aot.snapshot_cached(camera_id) or {}
        state = 'online' if info.get('state') == 'ok' else 'offline'
        return jsonify({'status': 'success', 'liveness': {
            'state': state, 'age': snap.get('age'), 'source': 'remote'}})
    auth_state = None
    if camera.library in ('vigi', 'onvif'):
        from aot.databases.models import CameraDriver
        row = CameraDriver.query.filter_by(camera_id=camera_id).first()
        auth_state = row.auth_state if row else None
    return jsonify({'status': 'success', 'liveness': camera_liveness.evaluate(camera, auth_state=auth_state)})


@blueprint.route('/camera/<camera_id>/render', methods=['GET'])
@login_required
def camera_render_status(camera_id):
    """State of the timelapse-to-video render of this camera."""
    camera = Camera.query.filter_by(unique_id=camera_id).first()
    if not camera or _is_remote(camera) or camera_share.device_link_denies(camera, 'view'):
        return jsonify({'status': 'error', 'message': gettext('Camera not found')}), 404
    denied = _scope_denied(camera_id)
    if denied:
        return denied
    from aot.utils import camera_render
    info = camera_render.status(camera_id)
    return jsonify({'status': 'success', 'render': {k: info.get(k) for k in ('state', 'day', 'frames', 'name', 'reason')}})


@blueprint.route('/camera/<camera_id>/render', methods=['POST'])
@login_required
def camera_render_start(camera_id):
    """Start rendering one day of timelapse frames into a video. Local cameras only: a camera of a
    child AoT keeps its files on the child."""
    camera = Camera.query.filter_by(unique_id=camera_id).first()
    if not camera or camera_share.device_link_denies(camera, 'control'):
        return jsonify({'status': 'error', 'message': gettext('Camera not found')}), 404
    denied = _scope_denied(camera_id)
    if denied:
        return denied
    if _is_remote(camera):
        return jsonify({'status': 'error', 'reason': 'remote',
                        'message': gettext('The files of this camera are on the child AoT.')}), 400
    import re
    day = ((request.get_json(silent=True) or {}).get('day') or '')
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', str(day)):
        return jsonify({'status': 'error', 'reason': 'day', 'message': gettext('Pick a day.')}), 400
    from aot.utils import camera_render
    result = camera_render.start(camera, day)
    if not result['ok']:
        return jsonify({'status': 'error', 'reason': result['reason']}), 409
    return jsonify({'status': 'success', 'frames': result['frames'], 'name': result['name']})


@blueprint.route('/camera/last_image/<camera_id>')
@login_required
def camera_last_image(camera_id):
    """마지막 촬영 이미지 반환"""
    camera = Camera.query.filter_by(unique_id=camera_id).first()
    if not camera or camera_share.device_link_denies(camera, 'view'):
        return jsonify({'status': 'error', 'message': gettext('Camera not found')}), 404
    denied = _scope_denied(camera_id)
    if denied:
        return denied

    if _is_remote(camera) and request.args.get('type') != 'timelapse':
        return _remote_last_image(camera)

    # ?type=timelapse returns the newest timelapse frame instead of the newest still.
    if request.args.get('type') == 'timelapse':
        image_dir = (getattr(camera, 'path_timelapse', '')
                     or os.path.join(PATH_CAMERAS, camera_id, 'timelapse'))
    elif camera.path_still:
        image_dir = camera.path_still
    else:
        image_dir = os.path.join(PATH_CAMERAS, camera_id, 'still')

    if not os.path.isdir(image_dir):
        return jsonify({'status': 'error', 'message': gettext('No images')}), 404

    image_path = _latest_still(image_dir)
    if not image_path:
        return jsonify({'status': 'error', 'message': gettext('No images')}), 404

    # 경로 탈출 방지
    base_real = os.path.realpath(image_dir)
    file_real = os.path.realpath(image_path)
    if not file_real.startswith(base_real + os.sep):
        return jsonify({'status': 'error', 'message': gettext('Invalid path')}), 403

    # 대시보드 카메라 위젯이 이 주소를 몇 초마다 다시 부른다. 앱 기본값
    # (SEND_FILE_MAX_AGE_DEFAULT = 1년, public)을 그대로 쓰면 브라우저가 서버에 묻지도
    # 않으므로 위젯이 `?t=` 로 캐시를 깨야 했고, 그 결과 같은 사진을 매번 통째로 받았다.
    # max_age=0 이면 `no-cache`(매번 재검증) + ETag 라, 사진이 그대로일 때는 304 한 줄로
    # 끝난다. 로그인한 사람만 보는 사진이므로 공유 캐시에는 남기지 않는다(private).
    mimetype = 'image/png' if image_path.lower().endswith('.png') else 'image/jpeg'
    response = send_file(image_path, mimetype=mimetype, max_age=0)
    response.cache_control.private = True
    response.cache_control.public = False
    return response


def _remote_last_image(camera):
    """하위의 최신 사진을 시청자 모두가 나눠 쓴다(하위에는 초당 1회 이하로만 묻는다). 하위가 죽어
    있으면 마지막으로 받은 한 장과 나이(`X-Frame-Age`)·오프라인 시각을 헤더로 낸다."""
    from flask import Response
    from aot.aot_flask.camera import camera_remote_aot
    snap = camera_remote_aot.snapshot(camera)
    if not snap.get('data'):
        code = 410 if snap.get('error') == 'not_shared' else 404
        return jsonify({'status': 'error', 'message': gettext('No images'),
                        'reason': snap.get('error')}), code
    etag = snap.get('etag') or ''
    if etag and request.headers.get('If-None-Match') == etag:
        response = Response(status=304)
    else:
        response = Response(snap['data'], mimetype='image/jpeg')
    if etag:
        response.headers['ETag'] = etag
    response.headers['Cache-Control'] = 'private, no-cache'
    if snap.get('age') is not None:
        response.headers['X-Frame-Age'] = '%.0f' % snap['age']
    if snap.get('offline_since'):
        response.headers['X-Offline-Since'] = '%.0f' % snap['offline_since']
    return response


#: 사진 폴더 → (폴더 mtime_ns, 가장 최근 파일 이름).
#: 폴더의 mtime 은 파일이 추가·삭제·이름 변경될 때 바뀐다. 그대로면 "가장 최근 파일"도
#: 그대로라, 폴링마다 폴더 전체를 훑고 정렬하지 않아도 된다(사진이 쌓일수록 그 비용이
#: SD 카드에서 선형으로 커진다). 같은 이름에 덮어쓰는 카메라는 이름이 같으므로 맞다.
#: 워커마다 따로 들고 있어도 무해하다 — 어긋나면 한 번 다시 훑을 뿐이다.
_LATEST_STILL_CACHE = {}
_STILL_SUFFIXES = ('.jpg', '.jpeg', '.png')


def _latest_still(image_dir):
    """`image_dir` 에서 가장 최근 사진의 전체 경로. 없으면 None."""
    try:
        dir_mtime = os.stat(image_dir).st_mtime_ns
    except OSError:
        return None
    hit = _LATEST_STILL_CACHE.get(image_dir)
    if hit and hit[0] == dir_mtime:
        cached = os.path.join(image_dir, hit[1])
        if os.path.isfile(cached):
            return cached

    newest = None  # (mtime_ns, name)
    try:
        with os.scandir(image_dir) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(_STILL_SUFFIXES):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    mtime = entry.stat().st_mtime_ns
                except OSError:
                    continue
                if newest is None or mtime > newest[0]:
                    newest = (mtime, entry.name)
    except OSError:
        return None
    if newest is None:
        _LATEST_STILL_CACHE.pop(image_dir, None)
        return None
    _LATEST_STILL_CACHE[image_dir] = (dir_mtime, newest[1])
    return os.path.join(image_dir, newest[1])


def _remote_switch(kind, camera, action, data):
    """타임랩스·녹화 켜기/끄기를 하위로 넘긴다(상위는 아무것도 직접 하지 않는다)."""
    from aot.aot_flask.camera import camera_remote_aot
    from aot.utils.remote_aot_client import RemoteAoTError
    if action not in ('start', 'stop'):
        return jsonify({'status': 'error', 'message': gettext('Invalid action')}), 400
    try:
        if kind == 'timelapse':
            result = camera_remote_aot.timelapse(
                camera, action == 'start', interval=data.get('interval'),
                duration=data.get('duration'))
        else:
            result = camera_remote_aot.record(camera, action == 'start')
    except PermissionError:
        return jsonify({'status': 'error',
                        'message': gettext('Not allowed to control this camera')}), 403
    except (TypeError, ValueError):
        return jsonify({'status': 'error', 'message': gettext('Invalid action')}), 400
    except RemoteAoTError as err:
        return _remote_error(err)
    out = {'status': 'success', 'action': action}
    if kind == 'timelapse':
        out['interval'] = result.get('interval')
    return jsonify(out)


@blueprint.route('/camera/timelapse/<camera_id>', methods=['POST'])
@login_required
def camera_timelapse(camera_id):
    """타임랩스 시작/중지 API"""
    camera = Camera.query.filter_by(unique_id=camera_id).first()
    if not camera:
        return jsonify({'status': 'error', 'message': gettext('Camera not found')}), 404
    denied = _scope_denied(camera_id)
    if denied:
        return denied

    data = request.get_json()
    action = data.get('action') if data else None

    if _is_remote(camera):
        return _remote_switch('timelapse', camera, action, data or {})

    if action == 'start':
        import time
        interval = utils_camera.timelapse_start(
            camera, time.time(), interval=data.get('interval'), duration=data.get('duration'))
        db.session.commit()
        return jsonify({'status': 'success', 'action': 'start', 'interval': interval})
    elif action == 'stop':
        utils_camera.timelapse_clear(camera)
        db.session.commit()
        return jsonify({'status': 'success', 'action': 'stop'})

    return jsonify({'status': 'error', 'message': gettext('Invalid action')}), 400


@blueprint.route('/camera/record/<camera_id>', methods=['POST'])
@login_required
def camera_record_video(camera_id):
    """비디오 녹화 시작/중지 API"""
    camera = Camera.query.filter_by(unique_id=camera_id).first()
    if not camera:
        return jsonify({'status': 'error', 'message': gettext('Camera not found')}), 404
    denied = _scope_denied(camera_id)
    if denied:
        return denied

    data = request.get_json()
    action = data.get('action') if data else None

    if _is_remote(camera):
        return _remote_switch('record', camera, action, data or {})

    if action == 'start':
        state, result = _run_capture('video', camera_id)
        if state == 'busy':
            return jsonify({'status': 'error',
                            'message': gettext('Capture already in progress')}), 409
        if state == 'pending':
            return jsonify({'status': 'success', 'action': 'start', 'pending': True})
        path, filename = result
        if path and filename:
            return jsonify({'status': 'success', 'action': 'start', 'filename': filename})
        return jsonify({'status': 'error', 'message': gettext('Record start failed')}), 500
    elif action == 'stop':
        camera.stream_started = False
        db.session.commit()
        return jsonify({'status': 'success', 'action': 'stop'})

    return jsonify({'status': 'error', 'message': gettext('Invalid action')}), 400
