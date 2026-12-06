# coding=utf-8
import uuid
from flask import flash
from flask_babel import gettext
from aot.databases.models import Camera
from aot.aot_flask.extensions import db
from aot.aot_flask.camera.net_auth import clear_auth_latch
from aot.aot_flask.access import scope

CAMERA_TYPE_TO_LIBRARY = {
    'usb': 'opencv',
    'csi': 'libcamera',
    'ip': 'ip_camera',
    'ip_snapshot': 'ip_snapshot',
    'vigi': 'vigi',
    'onvif': 'onvif',
}

# CameraAdd.camera_type choices ('usb'/'csi'/'ip') use shorter keys than
# aot.utils.camera_types.CAMERA_TYPES ('usb_webcam'/'rpi_csi'/'ip_camera')
CAMERA_TYPE_TO_CONFIG_KEY = {
    'usb': 'usb_webcam',
    'csi': 'rpi_csi',
    'ip': 'ip_camera',
    'ip_snapshot': 'ip_camera',
    'vigi': 'vigi',
    'onvif': 'onvif',
}

#: camera_driver 행을 쓰는 카메라 종류(= library)
DRIVER_LIBRARIES = ('vigi', 'onvif')


def _stop_stream(camera_id):
    """실행 중인 스트림 스레드에 종료를 알린다(없으면 아무 일 없음)."""
    try:
        from aot.aot_flask.camera.base_camera import BaseCamera
        if camera_id in BaseCamera.running:
            BaseCamera.stop(camera_id)
    except Exception:
        pass


def _denied(camera_id):
    """그룹 스코프(A1b): 이 카메라의 탭을 조작할 수 없으면 flash 하고 True. **부수 효과보다 먼저** 부른다."""
    if scope.can_operate_device(camera_id):
        return False
    flash(scope.deny_message(), 'error')
    return True


def _save_driver(camera, form, req_form):
    """VIGI·ONVIF 카메라의 연결 설정을 camera_driver 에 저장한다(설계 §5.2, §9.2).
    ONVIF 는 `openapi_port` 칸을 ONVIF 서비스 포트로 재사용한다(범위 D6a) — 폼의 onvif_port.

    - 비밀번호 칸이 비어 있으면 저장된 값을 유지한다(화면은 저장된 값을 보여 주지 않는다).
    - 주소·계정·비밀번호가 **바뀔 때만** 인증 상태를 unverified 로 되돌린다. 같은 값으로 다시
      저장해도 래치(failed/locked)는 풀리지 않는다 — 푸는 것은 사용자의 '다시 연결' 뿐이다.
    - 주소·계정이 바뀌면 검증 기록과 인증서 고정을 지운다(다른 장치일 수 있다).
    """
    from aot.camera_drivers import secrets as secrets_mod
    from aot.camera_drivers.auth_guard import credential_fp
    from aot.databases.models import CameraDriver
    drv = CameraDriver.query.filter_by(camera_id=camera.unique_id).first()
    if drv is None:
        drv = CameraDriver(camera_id=camera.unique_id, vendor=camera.library)
        db.session.add(drv)
        drv.host, drv.username = '', 'admin'
    host = (form.ip_address.data or '').strip()
    user = (form.username.data or '').strip() or 'admin'
    new_pw = form.password.data or ''
    target_changed = (host != (drv.host or '')) or (user != (drv.username or ''))
    if camera.library == 'onvif':
        from aot.camera_drivers.onvif.soap import DEFAULT_PORT
        port = form.onvif_port.data or DEFAULT_PORT
        if not 1 <= int(port) <= 65535:
            port = DEFAULT_PORT
        if int(port) != (drv.openapi_port or 0):
            target_changed = True
            drv.openapi_port = int(port)
    drv.host, drv.username = host, user
    if new_pw:
        drv.password_sealed = secrets_mod.seal_password(new_pw)
    plain = new_pw or secrets_mod.open_password(drv.password_sealed)[0]
    fp = credential_fp(user, plain, secrets_mod.fp_key()) if plain else None
    if new_pw or target_changed or fp != drv.credential_fp:
        drv.credential_fp = fp
        drv.auth_state = 'unverified'
        drv.attempt_lease_until = None
        drv.auth_iface = drv.auth_code = drv.auth_at = None
    if target_changed:
        drv.verified_fp = None
        drv.tls_pin_sha256 = None
    profile = req_form.get('vigi_live_profile')
    if profile in (('main', 'sub') if camera.library == 'onvif' else ('main', 'sub', 'mjpeg')):
        drv.live_profile = profile
    # camera.library 는 그대로 둔다(vigi/onvif)


def _apply_tab(camera, req_form):
    """설정 모달의 '탭' 줄. 비우면 전원 공개. 넣을 탭도 조작할 수 있어야 한다."""
    if 'vigi_tab_id' not in req_form:       # VIGI·ONVIF 모달이 같은 이름을 쓴다
        return True
    tab_id = (req_form.get('vigi_tab_id') or '').strip() or None
    if tab_id and not scope.can_operate('tab', tab_id):
        flash(scope.deny_message(), 'error')
        return False
    camera.tab_id = tab_id
    return True


def camera_retention_defaults():
    from aot.utils.camera_retention import DEFAULTS
    return DEFAULTS


def camera_add(form, platform='unknown'):
    """새 카메라 추가"""
    from aot.utils.camera_types import CAMERA_TYPES
    try:
        camera_type = form.camera_type.data
        if camera_type == 'remote_aot':
            # Made only by saving the Remote AoT device (a child AoT's shared cameras).
            flash(gettext('Error adding camera'), 'error')
            return None
        library = CAMERA_TYPE_TO_LIBRARY.get(camera_type, 'opencv')
        config = CAMERA_TYPES.get(CAMERA_TYPE_TO_CONFIG_KEY.get(camera_type, camera_type), {})

        msg_new_camera = gettext('New Camera')
        max_pos = db.session.query(db.func.max(Camera.position_y)).scalar()
        new_camera = Camera(
            unique_id=str(uuid.uuid4()),
            name=f"{msg_new_camera} ({config.get('display_name', camera_type)})",
            camera_type=camera_type,
            library=library,
            is_activated=False,
            position_y=(max_pos or 0) + 1,  # 맨 뒤에 추가
            capture_mode='snapshot',
            # New cameras clean up by themselves; older cameras without this key keep everything.
            capture_settings={'retention': dict(camera_retention_defaults())}
        )
        db.session.add(new_camera)
        db.session.commit()
        if library in DRIVER_LIBRARIES:
            from aot.databases.models import CameraDriver
            db.session.add(CameraDriver(camera_id=new_camera.unique_id, vendor=library,
                                        **({'openapi_port': 80} if library == 'onvif' else {})))
            db.session.commit()
        flash(gettext('Camera added successfully.'), 'success')
        return new_camera
    except Exception as e:
        db.session.rollback()
        msg_error = gettext('Error adding camera')
        flash(f"{msg_error}: {str(e)}", 'error')
        return None

def camera_mod(form, camera_id):
    """카메라 설정 수정"""
    camera = Camera.query.filter_by(unique_id=camera_id).first()
    if not camera:
        flash(gettext('Camera not found.'), 'error')
        return False
    if _denied(camera_id):
        return False

    if camera.library == 'remote_aot':
        return _remote_camera_mod(camera, form)

    try:
        camera.name = form.name.data
        camera.width = form.width.data
        camera.height = form.height.data
        camera.stream_fps = form.fps.data

        from flask import request as _req
        # Field of view (0 < x <= 180 degrees; empty = unknown). Checked before
        # anything else is applied so a bad value saves nothing.
        _hfov_raw = (_req.form.get('hfov_deg') or '').strip()
        if _hfov_raw == '':
            camera.hfov_deg = None
        else:
            try:
                _hfov = float(_hfov_raw)
            except ValueError:
                _hfov = float('nan')
            if not (0 < _hfov <= 180):
                db.session.rollback()
                flash(gettext('The field of view must be more than 0 and at most 180 degrees.'), 'error')
                return False
            camera.hfov_deg = _hfov

        # Photo / timelapse / recording cards (each: save on/off, interval, keep period)
        apply_capture_form(camera, _req.form)

        from aot.utils import camera_retention
        _retention = camera_retention.parse_form(_req.form)
        if _retention is not None:
            camera.capture_settings = dict(camera.capture_settings or {}, retention=_retention)
        if _req.form.get('storage_location') == 'default':
            # "Default folder" chosen: clear the custom paths the hidden inputs still carry.
            form.path_still.data = form.path_timelapse.data = form.path_video.data = ''

        if camera.library in DRIVER_LIBRARIES:
            from flask import request
            if not _apply_tab(camera, request.form):
                db.session.rollback()
                return False
            _save_driver(camera, form, request.form)
        elif camera.camera_type in ('usb', 'usb_webcam'):
            camera.opencv_device = form.device_id.data
        elif camera.camera_type in ('ip', 'ip_camera', 'stream_url'):
            camera.url_stream = form.ip_address.data
            camera.auth_username = form.username.data
            camera.auth_password = form.password.data
            camera.library = 'ip_camera'
        elif camera.camera_type == 'ip_snapshot':
            camera.url_still = form.ip_address.data
            camera.auth_username = form.username.data
            camera.auth_password = form.password.data
            camera.library = 'ip_snapshot'

        # 저장 경로
        camera.path_still = form.path_still.data or ''
        camera.path_timelapse = form.path_timelapse.data or ''
        camera.path_video = form.path_video.data or ''

        # 표시 옵션
        camera.hide_still = form.hide_still.data
        camera.hide_timelapse = form.hide_timelapse.data
        camera.show_preview = form.show_preview.data
        camera.output_format = form.output_format.data or None

        # Sharing with a parent AoT: control only makes sense with view on.
        camera.share_view = _req.form.get('share_view') == 'y'
        camera.share_control = camera.share_view and _req.form.get('share_control') == 'y'

        # 캡처 전후 명령어
        camera.cmd_pre_camera = form.cmd_pre_camera.data or ''
        camera.cmd_post_camera = form.cmd_post_camera.data or ''

        db.session.commit()
        clear_auth_latch(camera_id)  # 설정을 저장하면 인증 실패 래치를 푼다(다음 시청에 1회 시도)
        _stop_stream(camera_id)  # 다음 시청부터 새 설정으로 접속
        flash(gettext('Camera settings updated.'), 'success')
        return True
    except Exception as e:
        db.session.rollback()
        msg_error = gettext('Error updating camera')
        flash(f"{msg_error}: {str(e)}", 'error')
        return False

def _remote_camera_mod(camera, form):
    """Camera of a child AoT: only the name, the parent's own keep rules and the display flags can change.
    Hardware, capture-card and timelapse/record fields are not read at all (the child owns them)."""
    from flask import request as _req
    try:
        camera.name = form.name.data
        from aot.utils import camera_retention
        _retention = camera_retention.parse_form(_req.form)
        if _retention is not None:
            camera.capture_settings = dict(camera.capture_settings or {}, retention=_retention)
        camera.hide_still = form.hide_still.data
        camera.hide_timelapse = form.hide_timelapse.data
        db.session.commit()
        flash(gettext('Camera settings updated.'), 'success')
        return True
    except Exception as e:
        db.session.rollback()
        flash(f"{gettext('Error updating camera')}: {str(e)}", 'error')
        return False


def camera_activate(camera_id):
    """카메라 활성화"""
    camera = Camera.query.filter_by(unique_id=camera_id).first()
    if camera:
        if _denied(camera_id):
            return False
        camera.is_activated = True
        db.session.commit()
        clear_auth_latch(camera_id)
        flash(gettext('Camera activated.'), 'success')
        return True
    return False

def camera_deactivate(camera_id):
    """카메라 비활성화"""
    camera = Camera.query.filter_by(unique_id=camera_id).first()
    if camera:
        if _denied(camera_id):
            return False
        camera.is_activated = False
        db.session.commit()
        _stop_stream(camera_id)
        flash(gettext('Camera deactivated.'), 'success')
        return True
    return False

def camera_delete(camera_id, delete_files=False):
    """카메라 삭제. delete_files: also remove the files this camera saved (only its own names)."""
    camera = Camera.query.filter_by(unique_id=camera_id).first()
    if camera:
        if _denied(camera_id):
            return False
        try:
            if delete_files:
                from aot.utils import camera_retention
                others = Camera.query.filter(Camera.unique_id != camera_id).all()
                camera_retention.delete_camera_files(camera, others)
            from aot.databases.models import CameraDriver, CameraEvent
            # SQLite 는 FK 연쇄 삭제가 꺼져 있을 수 있어 직접 지운다
            CameraEvent.query.filter_by(camera_id=camera_id).delete()
            CameraDriver.query.filter_by(camera_id=camera_id).delete()
            # 장치가 사라지면 바인딩을 끝낸다(위치 마커만 같이 지운다) — 다른 장치 종류와 같다.
            from aot.space.device_binding import end_all_for_device
            end_all_for_device(camera_id)
            db.session.delete(camera)
            db.session.commit()
            _stop_stream(camera_id)
            flash(gettext('Camera deleted successfully.'), 'success')
            return True
        except Exception as e:
            db.session.rollback()
            msg_error = gettext('Error deleting camera')
            flash(f"{msg_error}: {str(e)}", 'error')
            return False
    return False


# ---- Timelapse schedule ----
# The daemon (aot_daemon.check_all_timelapses) only captures when interval and
# next_capture are set, so starting must fill the whole schedule, not just the flag.
TIMELAPSE_DEFAULT_INTERVAL_SEC = 60.0
TIMELAPSE_MIN_INTERVAL_SEC = 1.0


def parse_timelapse_interval(value):
    """Return a valid interval in seconds, or None if value is empty/invalid."""
    try:
        sec = float(value)
    except (TypeError, ValueError):
        return None
    if sec != sec or sec < TIMELAPSE_MIN_INTERVAL_SEC:  # NaN or too small
        return None
    return sec


def saved_timelapse_interval(camera):
    settings = camera.capture_settings or {}
    return (parse_timelapse_interval(settings.get('timelapse_interval'))
            or TIMELAPSE_DEFAULT_INTERVAL_SEC)


def timelapse_start(camera, now, interval=None, duration=None):
    """Fill the schedule so the daemon starts capturing.

    duration (sec) is optional; without it the timelapse runs until stopped.
    The first frame is taken on the daemon's next pass.
    """
    interval = parse_timelapse_interval(interval) or saved_timelapse_interval(camera)
    try:
        duration = float(duration) if duration not in (None, '') else None
    except (TypeError, ValueError):
        duration = None
    camera.timelapse_started = True
    camera.timelapse_paused = False
    camera.timelapse_start_time = now
    camera.timelapse_interval = interval
    camera.timelapse_next_capture = now
    camera.timelapse_capture_number = 0
    camera.timelapse_end_time = now + duration if duration and duration > 0 else None
    return interval


def timelapse_clear(camera):
    camera.timelapse_started = False
    camera.timelapse_paused = False
    camera.timelapse_start_time = None
    camera.timelapse_end_time = None
    camera.timelapse_interval = None
    camera.timelapse_next_capture = None
    camera.timelapse_capture_number = None


# ── Capture cards: photo / timelapse / recording ─────────────────────────────

def _warmup_text(capture_settings):
    """Photo warm-up seconds for the settings form: '' when off, '3' not '3.0'."""
    from aot.camera_drivers.frames import still_warmup
    v = still_warmup(capture_settings)
    return '' if not v else ('%d' % v if v == int(v) else '%g' % v)


def apply_capture_form(camera, req_form):
    """Save the three capture cards of the settings modal. Missing fields leave values as they are.

    - Photo: ``still_save`` (off = keep only the newest photo), ``still_interval_value/unit``
      (empty = no automatic photos).
    - Timelapse: ``timelapse_on`` starts/stops it, ``timelapse_interval_value/unit``.
      The old ``timelapse_interval`` field (seconds) is still accepted.
    - Recording: ``record_on``, ``record_segment_value`` (minutes), ``record_profile``.
    """
    from aot.utils.camera_retention import duration_s
    from aot.utils.camera_recorder import PROFILES, SEGMENT_BOUNDS
    from aot.utils.timekit import utc_now
    cs = dict(camera.capture_settings or {})        # reassign at the end so SQLAlchemy sees it

    if 'still_interval_value' in req_form:
        still = dict(cs.get('still') or {})
        still['save'] = req_form.get('still_save') == 'y'
        sec = duration_s(req_form.get('still_interval_value'), req_form.get('still_interval_unit') or 'min')
        still['interval'] = sec if sec and sec >= TIMELAPSE_MIN_INTERVAL_SEC else None
        cs['still'] = still

    if 'still_warmup_value' in req_form:
        # Seconds to wait after connecting before the picture (first frames can be grey). 0 = at once.
        from aot.camera_drivers.frames import WARMUP_MAX_S
        still = dict(cs.get('still') or {})
        try:
            wait = float(duration_s(req_form.get('still_warmup_value'),
                                    req_form.get('still_warmup_unit') or 's') or 0)
        except (TypeError, ValueError):
            wait = 0.0
        wait = max(0.0, min(float(WARMUP_MAX_S), wait)) if wait == wait else 0.0
        if wait:
            still['warmup'] = wait
        else:
            still.pop('warmup', None)
        cs['still'] = still

    interval = None
    if 'timelapse_interval_value' in req_form:
        interval = parse_timelapse_interval(duration_s(req_form.get('timelapse_interval_value'),
                                                       req_form.get('timelapse_interval_unit') or 's'))
    elif 'timelapse_interval' in req_form:
        interval = parse_timelapse_interval(req_form.get('timelapse_interval'))
    if interval is not None:
        cs['timelapse_interval'] = interval

    if 'record_segment_value' in req_form:
        rec = dict(cs.get('record') or {})
        rec['on'] = req_form.get('record_on') == 'y'
        seg = duration_s(req_form.get('record_segment_value'), 'min')
        if seg:
            rec['segment'] = int(max(SEGMENT_BOUNDS[0], min(SEGMENT_BOUNDS[1], seg)))
        if req_form.get('record_profile') in PROFILES:
            rec['profile'] = req_form.get('record_profile')
        cs['record'] = rec

    camera.capture_settings = cs

    if 'timelapse_interval_value' in req_form:
        want = req_form.get('timelapse_on') == 'y'
        if want and not camera.timelapse_started:
            timelapse_start(camera, utc_now().timestamp(), interval)
        elif not want and camera.timelapse_started:
            timelapse_clear(camera)
        elif want and interval is not None:
            camera.timelapse_interval = interval        # running: the next frames use the new interval


# ── Storage view for the settings modal (camera_retention summary → plain values) ──

def human_bytes(n):
    """'0 B', '30 KB', '1.1 MB', '5 GB' — one decimal under 10."""
    if n is None:
        return None
    n = float(n)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            if unit == 'B':
                return f'{int(n)} B'
            return f'{n:.1f} {unit}' if n < 10 else f'{n:.0f} {unit}'
        n /= 1024


def _local_date(epoch):
    from aot.utils.timekit import FARM, to_tz
    if not epoch:
        return None
    return to_tz(float(epoch), FARM).strftime('%Y-%m-%d %H:%M')


def _rec_state(rstate, uid):
    st = dict((rstate.get('cameras') or {}).get(uid) or {})
    if st.get('since'):
        st['since_text'] = _local_date(st['since'])
    return st


def storage_views(cameras):
    """{camera uid: dict} the storage group of the settings modal reads, plus '_page' for the page.

    Uses the hourly summary file; a camera missing from it is measured now (once).
    """
    from aot.utils import camera_retention as cr
    data = cr.read_summary()
    cams = data.get('cameras') or {}
    from aot.utils import camera_recorder as rc
    rstate = rc.read_state()
    have_ffmpeg = rstate.get('ffmpeg', bool(rc.ffmpeg_path()))   # the daemon runs ffmpeg
    free, total = cr.disk_usage()
    out = {}
    for cam in cameras:
        still = (cam.capture_settings or {}).get('still') or {}
        rec = rc.settings_of(cam)
        s = cams.get(cam.unique_id)
        if s is None:
            try:
                s = cr.refresh_camera(cam)
            except Exception:                                   # noqa: BLE001
                s = {}
        rules = cr.retention_of(cam)
        dirs = cr.camera_dirs(cam)
        custom = any((cam.path_still, cam.path_timelapse, cam.path_video))
        tl = s.get('timelapse') or {}
        total_b = s.get('total_bytes')
        cap_b = rules['max_mb'] * 1024 * 1024 if rules['max_mb'] else None
        interval = saved_timelapse_interval(cam)
        oldest = [v for v in ((s.get(k) or {}).get('oldest') for k in cr.KINDS) if v]
        frame_b = tl.get('last_bytes') or (tl['bytes'] / tl['count'] if tl.get('count') else None)
        out[cam.unique_id] = {
            'rules': rules,
            'has_rules': 'retention' in (cam.capture_settings or {}),
            'dirs': dirs,
            'custom': custom,
            'counts': {k: (s.get(k) or {}).get('count', 0) for k in cr.KINDS},
            'bytes': {k: human_bytes((s.get(k) or {}).get('bytes', 0)) for k in cr.KINDS},
            'total': human_bytes(total_b or 0),
            'total_bytes': total_b or 0,
            'cap': human_bytes(cap_b) if cap_b else None,
            'cap_pct': min(100, round(100 * (total_b or 0) / cap_b, 1)) if cap_b else None,
            'max_gb': (round(rules['max_mb'] / 1024, 2) if rules['max_mb'] else ''),
            'oldest': _local_date(min(oldest) if oldest else None),
            'last_run': _local_date(s.get('last_run')),
            'last_deleted': s.get('last_deleted') or 0,
            'frame_bytes': int(frame_b) if frame_b else None,
            'interval': interval,
            'keep': {k: cr.split_duration((rules[f'{k}_days'] or 0) * cr.DAY_S, ('d', 'h'))
                     for k in cr.KINDS},
            'still': {'save': still.get('save') is not False,
                      'interval': cr.split_duration(still.get('interval'), ('h', 'min', 's')),
                      'warmup': _warmup_text(cam.capture_settings)},
            'tl': {'on': bool(cam.timelapse_started),
                   'interval': cr.split_duration(interval, ('h', 'min', 's'))},
            'rec': dict(rec, segment_min=(rec['segment'] // 60 if rec['segment'] % 60 == 0 else round(rec['segment'] / 60, 2)),
                        unsupported=rc.supported(cam), state=_rec_state(rstate, cam.unique_id),
                        driver=cam.library in DRIVER_LIBRARIES),
        }
    out['_page'] = {
        'free': human_bytes(free), 'total': human_bytes(total),
        'free_pct': round(100 * free / total) if free is not None and total else None,
        'low': cr.disk_low(free, total),
        'guard_free': human_bytes(cr.GUARD_FREE_BYTES),
        'orphans': data.get('orphans') or [],
        'orphan_total': human_bytes(sum(o.get('bytes', 0) for o in data.get('orphans') or [])),
        'orphan_files': sum(o.get('files', 0) for o in data.get('orphans') or []),
        'ffmpeg': have_ffmpeg,
        'capacity': _capacity(),
    }
    return out


def _capacity():
    """This machine's camera tier and the limits in force now (aot/utils/camera_capacity.py)."""
    from aot.utils import camera_capacity
    return camera_capacity.describe()
