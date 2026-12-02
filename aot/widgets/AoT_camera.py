# coding=utf-8
"""
Modernized Camera Widget for AoT_ai.
Integrates with the new camera system and supports auto-dependency installation.
"""
import logging
import json
from flask import Blueprint, jsonify, request, Response
from flask_login import current_user
from flask_babel import lazy_gettext
logger = logging.getLogger(__name__)

# This widget follows the AoT_ai widget pattern
# It can define its own endpoints or reuse camera_api

def execute_at_creation(error, new_widget, dict_widget):
    """
    Called when a new camera widget is created.
    Dependencies are installed by the widget installer (dependencies_module).
    """
    return error, new_widget

def execute_at_modification(mod_widget, request_form, custom_options_json_presave, custom_options_json_postsave):
    return True, True, mod_widget, custom_options_json_postsave

# 영상 위 카메라 조작(PTZ) — 설계 §9.3. 그릴지 말지는 서버가 정한다:
#   VIGI 카메라이고, 연결이 확인됐고(능력을 읽음), PTZ 능력이 있고,
#   보는 사람이 조작할 수 있을 때(역할 edit_controllers + 그 카메라의 탭 스코프)만.
# 제어 경로(/camera/driver/<id>/control/*)가 같은 두 문을 다시 묻는다 — 여기서 숨기는 것은 화면 정리일 뿐이다.
_OVERLAY_FEATURES = ('ptz.pan_tilt', 'ptz.zoom', 'ptz.preset')


def ptz_overlay_features(camera_id, show_option=True):
    """위젯 겹침에 그릴 능력 목록. 그리지 않을 때는 빈 목록."""
    if not camera_id or not show_option:
        return []
    try:
        from aot.aot_flask.access import scope
        from aot.aot_flask.utils import utils_general
        from aot.camera_drivers.status import build_status
        from aot.databases.models import Camera, CameraDriver
        cam = Camera.query.filter_by(unique_id=camera_id).first()
        if cam is None or cam.library not in ('vigi', 'onvif', 'remote_aot'):
            return []
        if not utils_general.user_has_permission('edit_controllers', silent=True):
            return []
        if not scope.can_operate_device(camera_id):
            return []
        if cam.library == 'remote_aot':
            # A child AoT camera: buttons only when the child shares PTZ control (caps + control flag).
            from aot.aot_flask.camera import camera_remote_aot
            caps, control, missing = camera_remote_aot.link_info(cam)
            if not control or missing or 'ptz' not in caps:
                return []
            return [f for f in _OVERLAY_FEATURES
                    if f != 'ptz.preset' or 'presets' in caps]
        status = build_status(CameraDriver.query.filter_by(camera_id=camera_id).first())
        if status.get('auth_state') != 'ok':
            return []
        feats = (status.get('capabilities') or {}).get('features') or []
        return [f for f in _OVERLAY_FEATURES if f in feats]
    except Exception:
        logger.exception("camera widget: PTZ overlay check failed")
        return []


def no_records(camera_id):
    """True for a child AoT's camera: its files live on the child, so no Recordings button here."""
    if not camera_id:
        return False
    try:
        from aot.databases.models import Camera
        cam = Camera.query.filter_by(unique_id=camera_id).first()
        return cam is not None and cam.library == 'remote_aot'
    except Exception:
        return False


def widget_variables(widget_unique_id, widget_options):
    return {'no_records': no_records((widget_options or {}).get('camera_id')),
            'ptz_features': ptz_overlay_features(
        (widget_options or {}).get('camera_id'),
        (widget_options or {}).get('show_ptz', True) not in (False, 'false', 'False', 0, '0'))}


WIDGET_INFORMATION = {
    'widget_name_unique': 'AoT_camera',
    'widget_name': lazy_gettext('Modern Camera'),
    'widget_library': 'aot.camera_drivers',
    'no_class': True,
    'message': lazy_gettext('Advanced camera widget with auto-dependency installation and profile support.'),
    
    # Auto-installation of core dependencies via the system's widget installer
    'dependencies_module': [
        # ONVIF talks SOAP itself (aot/camera_drivers/onvif/soap.py); onvif-zeep is not used.
        ('pip-pypi', 'cv2', 'opencv-python-headless==4.10.0.84'),
    ],
    
    'execute_at_creation': execute_at_creation,
    'execute_at_modification': execute_at_modification,
    'generate_page_variables': widget_variables,
    
    'widget_width': 6,
    'widget_height': 12,
    
    'custom_options': [
        {
            'id': 'camera_id',
            'type': 'select_device',
            'default_value': '',
            'options_select': [
                'Camera'
            ],
            'name': lazy_gettext('Camera ID'),
            'phrase': lazy_gettext('Select the camera instance to display')
        },
        {
            'id': 'display_mode',
            'type': 'select',
            'default_value': 'live',
            'options_select': [
                ('live', 'Live Streaming (MJPEG)'),
                ('snapshot', 'Recent Snapshot'),
                ('timelapse', 'Latest Timelapse Frame')
            ],
            'name': lazy_gettext('Display Mode')
        },
        {
            'id': 'refresh_rate',
            'type': 'integer',
            'default_value': 1,
            'name': lazy_gettext('Refresh Rate (sec)')
        },
        {
            'id': 'show_ptz',
            'type': 'bool',
            'default_value': True,
            'name': lazy_gettext('Show camera controls'),
            'phrase': lazy_gettext(
                'Show direction, zoom and preset controls over the video when the camera supports them '
                'and you are allowed to operate it.')
        }
    ],
    
    'widget_dashboard_body': """<style>
  /* 영상 뒤 바탕 — 앱 다른 곳의 카메라 미리보기와 같은 색을 쓴다
     (모달의 카메라 미리보기가 이미 이 토큰을 쓴다). */
  .aot-camw-stage {
    width: 100%; height: 100%; position: relative;
    overflow: hidden;
    background: var(--camera-preview-bg, #1a1a1a);
  }
  .aot-camw-video { width: 100%; height: 100%; object-fit: contain; display: block; }
  /* HUD 오버레이: **임의의 영상 위**에 얹히므로 테마 토큰을 따르지 않는다 —
     밝은 장면에서도 읽히도록 흰 글자 + 그림자로 고정한다. 크기만 사다리에서 고른다. */
  .aot-camw-hud {
    position: absolute; top: var(--aot-space-2); left: var(--aot-space-2);
    color: #fff;
    font-size: var(--aot-fs-caption);
    text-shadow: 1px 1px 2px #000;
  }
  /* The overlay's top-left row (presets, 녹화) starts below the status text above. */
  .aot-camw-stage .aot-ptz--overlay .aot-ptz-top { margin-top: var(--aot-space-6); }
</style>
    <div id="{{each_widget.id}}-container" class="camera-container aot-camw-stage aot-ptz-stage">
        <img id="{{each_widget.id}}-video" src="" class="aot-camw-video">
        <div id="{{each_widget.id}}-overlay" class="aot-camw-hud">
            <span id="{{each_widget.id}}-status">{{_('Connecting...')}}</span>
        </div>
        {#- Overlay (components/aot-ptz.css, shown on hover or the first tap): top left = PTZ presets
            then the 녹화 chip, bottom right = pad and zoom. Without PTZ the chip sits alone top left. -#}
        {%- set show_rec = widget_options['camera_id'] and not (widget_variables and widget_variables.no_records) %}
        {%- if widget_variables and widget_variables.ptz_features %}
        {%- from 'macros/aot_ptz.html' import ptz_controller %}
        {% call ptz_controller(widget_options['camera_id'], 'overlay', widget_variables.ptz_features) -%}
        {%- if show_rec %}<button type="button" class="aot-ptz-chip aot-ptz-chip--text"
                data-cam-records-open="{{ widget_options['camera_id'] }}">{{_('Recordings')}}</button>{% endif -%}
        {%- endcall %}
        {%- elif show_rec %}
        <div class="aot-ptz aot-ptz--overlay">
            <div class="aot-ptz-top">
                <button type="button" class="aot-ptz-chip aot-ptz-chip--text"
                        data-cam-records-open="{{ widget_options['camera_id'] }}">{{_('Recordings')}}</button>
            </div>
        </div>
        {%- endif %}
    </div>
    {%- if widget_options['camera_id'] and not (widget_variables and widget_variables.no_records) %}
    {%- from 'macros/aot_camera_records.html' import camera_records_modal %}
    {{ camera_records_modal(widget_options['camera_id']) }}
    {%- endif %}
    """,
    
    # widget_dashboard_js 는 위젯 종류당 한 번 그려지는 전역 영역이라 each_widget /
    # widget_options 가 없다 — 위젯마다 다른 값은 widget_dashboard_js_ready_end 에서 넘긴다.
    #
    # Live view: fetch() reads the MJPEG stream (see aotCameraLive). Snapshot and
    # timelapse modes poll /camera/last_image with revalidation.
    'widget_dashboard_js': """
    var aotCameraState = {};
    function aotCameraWidgetUpdate(widgetId, cameraId, mode) {
        const img = document.getElementById(widgetId + '-video');
        const status = document.getElementById(widgetId + '-status');
        if (!img) { return; }
        if (!cameraId) {
            status.innerText = '{{_("No camera selected")}}';
            return;
        }
        if (mode === 'snapshot' || mode === 'timelapse') {
            aotCameraSnapshot(widgetId, cameraId, img, status, mode);
        }
    }

    // 스냅숏은 같은 주소를 "매번 재검증"으로 다시 묻는다. 서버는 ETag 를 주고 사진이
    // 그대로면 304 를 돌려준다 — 본문은 오지 않는다. fetch 는 304 를 캐시본 200 으로
    // 돌려주므로 ETag 가 직전과 같으면 그림을 바꾸지 않는다(디코딩도 건너뜀).
    // 예전에는 `?t=시각` 으로 캐시를 깨 같은 사진을 1초마다 통째로 받았다.
    function aotCameraSnapshot(widgetId, cameraId, img, status, mode) {
        const tl = mode === 'timelapse';
        const st = aotCameraState[widgetId] = aotCameraState[widgetId] || {fails: 0, timer: null};
        if (st.snapBusy) { return; }
        st.snapBusy = true;
        fetch('/camera/last_image/' + cameraId + (tl ? '?type=timelapse' : ''),
              {credentials: 'same-origin', cache: 'no-cache'})
            .then(function(r) {
                if (!r.ok) { throw new Error('HTTP ' + r.status); }
                const etag = r.headers.get('ETag') || '';
                if (etag && etag === st.snapEtag) { return null; }
                return r.blob().then(function(blob) { return {etag: etag, blob: blob}; });
            })
            .then(function(got) {
                status.innerText = tl ? '{{_("Timelapse")}}' : '{{_("SNAPSHOT")}}';
                if (!got) { return; }
                const url = URL.createObjectURL(got.blob);
                const old = st.snapUrl;
                st.snapUrl = url;
                st.snapEtag = got.etag;
                img.src = url;
                if (old) { URL.revokeObjectURL(old); }
            })
            .catch(function() {
                status.innerText = '{{_("Reconnecting...")}}';
            })
            .then(function() { st.snapBusy = false; });
    }

    // Live view reads the MJPEG stream with fetch() instead of <img src>. An <img>
    // fires 'load' once on the first frame and nothing when the stream ends or stalls
    // (server ended it, camera reconnect, network drop), so the picture froze with no
    // way to notice. Here every frame is seen: if none arrives for AOT_CAMERA_STALL_MS
    // or the stream ends, reconnect with a growing delay (a camera may lock out a
    // client that keeps failing to connect).
    var AOT_CAMERA_STALL_MS = 20000;

    function aotCameraFind(buf, pat, from) {
        outer: for (let i = from || 0; i <= buf.length - pat.length; i++) {
            for (let j = 0; j < pat.length; j++) {
                if (buf[i + j] !== pat[j]) { continue outer; }
            }
            return i;
        }
        return -1;
    }

    // One multipart part from the front of buf: {jpeg, rest}, or null if incomplete.
    // The server sends Content-Length on each part (routes_general.gen).
    function aotCameraTakePart(buf) {
        const end = aotCameraFind(buf, [13, 10, 13, 10], 0);
        if (end < 0) { return null; }
        const head = new TextDecoder().decode(buf.subarray(0, end));
        const m = /content-length:\\s*(\\d+)/i.exec(head);
        if (!m) { throw new Error('part without Content-Length'); }
        const start = end + 4, len = parseInt(m[1], 10);
        if (buf.length < start + len) { return null; }
        return {jpeg: buf.slice(start, start + len), rest: buf.subarray(start + len)};
    }

    function aotCameraStopLive(st) {
        clearTimeout(st.timer);
        clearInterval(st.watch);
        if (st.ctrl) { st.ctrl.abort(); st.ctrl = null; }
    }

    // Show the newest frame only: while one is decoding, later ones replace each other.
    function aotCameraShow(st, img, jpeg) {
        if (st.decoding) { st.pending = jpeg; return; }
        st.decoding = true;
        st.prevUrl = st.liveUrl;
        st.liveUrl = URL.createObjectURL(new Blob([jpeg], {type: 'image/jpeg'}));
        img.src = st.liveUrl;
    }

    function aotCameraLive(widgetId, cameraId) {
        const img = document.getElementById(widgetId + '-video');
        const status = document.getElementById(widgetId + '-status');
        if (!img || !cameraId) { return; }
        const st = aotCameraState[widgetId] = aotCameraState[widgetId] || {fails: 0, timer: null};
        aotCameraStopLive(st);
        status.innerText = '{{_("Connecting...")}}';
        const ctrl = st.ctrl = new AbortController();
        let lastFrame = Date.now();
        function retry() {
            if (st.ctrl !== ctrl) { return; }   // replaced or stopped on purpose
            aotCameraStopLive(st);
            if (document.hidden) { return; }
            st.fails += 1;
            status.innerText = '{{_("Reconnecting...")}}';
            const wait = Math.min(5000 * Math.pow(2, st.fails - 1), 60000);
            st.timer = setTimeout(function() { aotCameraLive(widgetId, cameraId); }, wait);
        }
        st.watch = setInterval(function() {
            if (Date.now() - lastFrame > AOT_CAMERA_STALL_MS) { retry(); }
        }, 2000);
        // raw=1: Safari rejects fetch() of multipart/x-mixed-replace, so ask for a plain type.
        fetch('/video_feed/' + cameraId + '?raw=1&t=' + Date.now(),
              {credentials: 'same-origin', cache: 'no-store', signal: ctrl.signal})
            .then(function(r) {
                if (!r.ok || !r.body) { throw new Error('HTTP ' + r.status); }
                const reader = r.body.getReader();
                let buf = new Uint8Array(0);
                function pump() {
                    return reader.read().then(function(res) {
                        if (res.done) { throw new Error('stream ended'); }
                        const joined = new Uint8Array(buf.length + res.value.length);
                        joined.set(buf);
                        joined.set(res.value, buf.length);
                        buf = joined;
                        let part;
                        while ((part = aotCameraTakePart(buf))) {
                            buf = part.rest;
                            lastFrame = Date.now();
                            st.fails = 0;
                            aotCameraShow(st, img, part.jpeg);
                        }
                        return pump();
                    });
                }
                return pump();
            })
            .catch(retry);
    }

    function aotCameraBindLive(widgetId, cameraId) {
        const img = document.getElementById(widgetId + '-video');
        const status = document.getElementById(widgetId + '-status');
        if (!img || !cameraId) { return; }
        const st = aotCameraState[widgetId] = aotCameraState[widgetId] || {fails: 0, timer: null};
        function decoded() {
            if (st.prevUrl) { URL.revokeObjectURL(st.prevUrl); st.prevUrl = null; }
            st.decoding = false;
            if (st.pending) {
                const next = st.pending;
                st.pending = null;
                aotCameraShow(st, img, next);
            }
        }
        img.addEventListener('load', function() {
            status.innerText = '{{_("LIVE")}}';
            decoded();
        });
        img.addEventListener('error', decoded);   // a corrupt frame: skip it
        // A hidden tab keeps receiving frames, and global poll pausing
        // (aot-poll-visibility) does not reach a stream. Cut it while hidden, without
        // counting that as a failure, and open it again on return.
        document.addEventListener('visibilitychange', function() {
            if (document.hidden) {
                aotCameraStopLive(st);
            } else {
                st.fails = 0;
                aotCameraLive(widgetId, cameraId);
            }
        });
        aotCameraLive(widgetId, cameraId);
    }
    """,

    'widget_dashboard_js_ready_end': """
    $(function() {
        const widgetId = '{{each_widget.id}}';
        const cameraId = '{{widget_options["camera_id"]}}';
        let mode = '{{widget_options["display_mode"]}}';
        // 사진(스냅숏·타임랩스)은 5초보다 자주 묻지 않는다. 사진은 분 단위로 바뀌는데
        // "바뀌었나" 확인 한 번이 약 1.6KB(요청+304 머리글)라, 1초 간격이면 켜 둔 화면
        // 하나가 하루 약 140MB 를 쓴다(2026-11-29 실측) — LTE 회선에는 부담이다.
        const refresh = Math.max({{widget_options["refresh_rate"] or 1}} * 1000, 5000);
        // 경량 모드(templates/_lite_mode.html)에서는 실시간 영상(끊임없는 MJPEG) 대신
        // 최근 사진으로 — 같은 사진이면 304 라 본문도 오지 않는다.
        if (document.documentElement.classList.contains('aot-lite')) {
            if (mode === 'live') { mode = 'snapshot'; }
        }
        if (mode === 'live') {
            aotCameraBindLive(widgetId, cameraId);
        } else {
            aotCameraWidgetUpdate(widgetId, cameraId, mode);
            setInterval(function() { aotCameraWidgetUpdate(widgetId, cameraId, mode); }, refresh);
        }
    });
    """
}
