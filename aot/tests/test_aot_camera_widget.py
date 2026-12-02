# coding=utf-8
"""모던 카메라 위젯(AoT_camera)이 실제로 동작하는 경로에 연결돼 있는지 고정한다.

- 카메라 목록: `select_device` + `Camera` 가 아니면 선택지가 비어 위젯에 카메라가
  하나도 안 나온다(에러 없이 빈 목록).
- 화면 소스: 서버에 등록돼 있지 않은 `/api/camera/...` 가 아니라 등록된
  `/video_feed`, `/camera/last_image` 여야 한다.
- 종속성: 검사는 `find_spec(두 번째 값)` 이라 PyPI 이름이 아니라 import 이름이어야 한다.
"""
from aot.widgets import AoT_camera


def _option(option_id):
    return next(o for o in AoT_camera.WIDGET_INFORMATION['custom_options']
                if o['id'] == option_id)


def test_camera_list_is_populated_from_camera_table():
    option = _option('camera_id')
    assert option['type'] == 'select_device'
    assert option['options_select'] == ['Camera']


def test_widget_uses_registered_routes():
    js = AoT_camera.WIDGET_INFORMATION['widget_dashboard_js']
    assert '/video_feed/' in js
    assert '/camera/last_image/' in js
    assert '/api/camera/' not in js


def test_dependency_names_are_import_names():
    deps = {(kind, name): spec
            for kind, name, spec in AoT_camera.WIDGET_INFORMATION['dependencies_module']}
    assert ('pip-pypi', 'cv2') in deps


def test_global_js_has_no_per_widget_variables():
    """`widget_dashboard_js` 는 위젯 종류당 한 번, 위젯 반복문 밖에서 그려진다.
    each_widget / widget_options 를 쓰면 대시보드 전체가 500 이 된다(2026-11-02)."""
    js = AoT_camera.WIDGET_INFORMATION['widget_dashboard_js']
    assert 'each_widget' not in js
    assert 'widget_options' not in js
    ready_end = AoT_camera.WIDGET_INFORMATION['widget_dashboard_js_ready_end']
    assert 'each_widget.id' in ready_end


def test_snapshot_revalidates_instead_of_busting_cache():
    """스냅숏을 `?t=시각` 으로 부르면 같은 사진을 매번 통째로 받는다(1초·100KB 면
    시간당 약 360MB). 같은 주소를 재검증하고, ETag 가 같으면 그림을 바꾸지 않는다."""
    js = AoT_camera.WIDGET_INFORMATION['widget_dashboard_js']
    assert "'/camera/last_image/' + cameraId + '?t='" not in js
    assert "cache: 'no-cache'" in js
    assert 'snapEtag' in js
    assert 'revokeObjectURL' in js


def test_live_stream_is_cut_while_tab_hidden():
    """A live stream keeps receiving frames in a hidden tab. Hiding aborts the fetch
    without counting a failure; showing the tab opens it again."""
    js = AoT_camera.WIDGET_INFORMATION['widget_dashboard_js']
    handler = js.split("addEventListener('visibilitychange'")[1].split('});')[0]
    assert 'aotCameraStopLive(st)' in handler and 'aotCameraLive(' in handler
    retry = js.split('function retry()')[1].split('st.fails += 1')[0]
    assert 'document.hidden' in retry


def test_live_view_reads_stream_with_fetch_and_backs_off():
    """An MJPEG <img> fires 'load' once and nothing when its stream ends or stalls,
    so the picture froze and never reconnected (2026-11-28). The widget reads the
    stream itself, notices end and stall, and backs off between reconnects."""
    js = AoT_camera.WIDGET_INFORMATION['widget_dashboard_js']
    live = js.split('function aotCameraLive(')[1].split('function aotCameraBindLive(')[0]
    assert "fetch('/video_feed/'" in live
    # Safari fails fetch() of multipart/x-mixed-replace; ?raw=1 gets a plain type (2026-11-30)
    assert "'?raw=1&t='" in live
    assert "img.src = '/video_feed/" not in js
    assert 'AOT_CAMERA_STALL_MS' in live and "'stream ended'" in live
    assert 'Math.pow(2' in live and '60000' in live
    assert 'revokeObjectURL' in js


_NODE = r"""
const js = require('fs').readFileSync(0, 'utf8');
eval(js.replace(/var aotCameraState/, 'global.aotCameraState'));
const enc = s => Buffer.from(s, 'latin1');
const part = jpg => Buffer.concat([enc('--frame\r\nContent-Type: image/jpeg\r\nContent-Length: '
  + jpg.length + '\r\n\r\n'), jpg, enc('\r\n')]);
const a = Buffer.from([0xff, 0xd8, 1, 2, 0xff, 0xd9]), b = Buffer.from([0xff, 0xd8, 13, 10, 13, 10, 0xff, 0xd9]);
let buf = new Uint8Array(Buffer.concat([part(a), part(b), part(a).subarray(0, 20)]));
const out = [];
let p;
while ((p = aotCameraTakePart(buf))) { out.push(Buffer.from(p.jpeg).toString('hex')); buf = p.rest; }
console.log(JSON.stringify({frames: out, left: buf.length}));
"""


def _run_node(script, stdin):
    import shutil
    import subprocess
    import pytest
    if not shutil.which('node'):
        pytest.skip('node required')
    res = subprocess.run(['node', '-e', script], input=stdin, capture_output=True,
                         text=True, timeout=20)
    assert res.returncode == 0, res.stderr
    return res.stdout


def test_multipart_parser_splits_parts_by_content_length():
    """Frames are cut by Content-Length, so CRLF bytes inside a JPEG do not split it,
    and a half-received part waits for the rest."""
    import json
    js = AoT_camera.WIDGET_INFORMATION['widget_dashboard_js']
    js = js.replace("{{_(", "(String(").replace(")}}", "))")
    got = json.loads(_run_node(_NODE, js))
    assert got['frames'] == ['ffd80102ffd9', 'ffd80d0a0d0affd9']
    assert got['left'] == 22   # the previous part's trailing CRLF + 20 bytes


def test_widget_does_not_require_onvif_zeep():
    # Nothing imports `onvif` (ONVIF uses our own SOAP client). Requiring it blocked
    # adding the widget wherever onvif-zeep was not installed.
    from aot.widgets.AoT_camera import WIDGET_INFORMATION
    names = [dep[1] for dep in WIDGET_INFORMATION['dependencies_module']]
    assert 'onvif' not in names and 'cv2' in names


def test_timelapse_display_mode_fetches_timelapse_frames():
    # The 'timelapse' display mode used to fall through and show nothing.
    js = AoT_camera.WIDGET_INFORMATION['widget_dashboard_js']
    assert "mode === 'timelapse'" in js
    assert "?type=timelapse" in js
