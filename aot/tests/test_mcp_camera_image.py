# coding=utf-8
"""MCP 가 카메라 사진을 본다(2026-11-28 설계, records.camera_image).

  - 카메라마다 'AI가 봐도 됨'(기본 꺼짐)과 역할 view_camera 둘 다 있어야 연다.
  - 기간이 없으면 at 이전의 가장 가까운 한 장, 있으면 최대 9장을 한 장으로 묶는다.
  - detail device 가 카메라를 찾는다(전에는 '없는 장치').

라이브 DB 를 쓰지 않는다(임시 sqlite, 임시 사진 폴더).
"""
import os
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock


T0 = datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc)   # 첫 사진의 순간


def _frame(folder, name, when):
    from PIL import Image
    path = os.path.join(folder, name)
    Image.new('RGB', (640, 480), (20, 90, 160)).save(path, format='JPEG')
    ts = when.timestamp()
    os.utime(path, (ts, ts))
    return path


def setUpModule():
    from flask import Flask
    from flask_babel import Babel
    from aot.aot_flask.extensions import db
    import aot.databases.models  # noqa: F401
    from aot.databases.models import Camera, Role

    global _tmp, _ctx
    _tmp = tempfile.TemporaryDirectory()
    still = os.path.join(_tmp.name, 'still')
    tl = os.path.join(_tmp.name, 'tl')
    os.makedirs(still)
    os.makedirs(tl)
    _frame(still, 'Still-a.jpg', T0)
    _frame(still, 'Still-b.jpg', T0 + timedelta(hours=5))
    for i in range(20):                      # 타임랩스 20장, 30분 간격
        _frame(tl, 'Timelapse-%05d.jpg' % i, T0 + timedelta(hours=1, minutes=30 * i))
    with open(os.path.join(still, 'notes.txt'), 'w') as f:
        f.write('not a photo')

    app = Flask(__name__)
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + os.path.join(_tmp.name, 'c.db')
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    db.init_app(app)
    Babel(app)
    _ctx = app.app_context()
    _ctx.push()
    db.create_all()
    db.session.add(Role(id=1, name='viewer', view_camera=True))
    db.session.add(Role(id=2, name='nocam', view_camera=False))
    db.session.add(Camera(unique_id='cam-on', name='앞마당', library='opencv',
                          camera_type='usb', path_still=still, path_timelapse=tl,
                          is_ai_view_enabled=True))
    db.session.add(Camera(unique_id='cam-off', name='뒷마당', library='opencv',
                          camera_type='usb', path_still=still, path_timelapse=tl))
    db.session.add(Camera(unique_id='cam-empty', name='빈카메라', library='opencv',
                          camera_type='usb', path_still=os.path.join(_tmp.name, 'none'),
                          path_timelapse=os.path.join(_tmp.name, 'none'),
                          is_ai_view_enabled=True))
    db.session.commit()


def tearDownModule():
    from aot.aot_flask.extensions import db
    db.session.remove()
    _ctx.pop()
    _tmp.cleanup()


def _S():
    from aot.tools.aot_data_tool_service import AoTDataToolService
    return AoTDataToolService


def _now(dt):
    """camera_media 의 '지금' 을 고정한다(시험이 날짜에 묶이지 않게)."""
    return mock.patch('aot.tools.data_tools.camera_media.utc_now', return_value=dt)


class GateTest(unittest.TestCase):

    def test_switch_off_by_default_refuses(self):
        from aot.databases.models import Camera
        self.assertFalse(Camera.query.filter_by(unique_id='cam-off').first().is_ai_view_enabled)
        out = _S().get_camera_image_tool(device_id='cam-off')
        self.assertEqual(out['reason_code'], 'camera_ai_view_off')
        self.assertNotIn('_content_blocks', out)

    def test_role_is_checked_by_the_gate_not_the_tool(self):
        """읽기 도구는 호출자를 묶지 않는다 — 역할은 게이트의 읽기 판정표가 본다
        (2026-11-28 맥미니 MCP 실측: 도구 안 검사는 늘 거절했다)."""
        from aot.databases.models import Role
        from aot.tools import mcp_safety_gate as gate
        self.assertEqual(gate.required_read_permission('get_camera_image'), 'view_camera')
        nocam = Role.query.filter_by(id=2).first()
        viewer = Role.query.filter_by(id=1).first()
        with mock.patch('aot.tools.mcp_auth.role_can_use_mcp', return_value=True):
            self.assertEqual(gate.role_refusal('get_camera_image', nocam)['reason_code'],
                             'insufficient_role')
            self.assertIsNone(gate.role_refusal('get_camera_image', viewer))
        self.assertIn('get_camera_image', gate.read_restricted_tools(nocam))

    def test_tool_runs_without_a_bound_caller(self):
        out = _S().get_camera_image_tool(device_id='cam-on')
        self.assertEqual(out['status'], 'success')

    def test_unknown_camera(self):
        out = _S().get_camera_image_tool(device_id='없는카메라')
        self.assertEqual(out['reason_code'], 'unknown_target')


class OneFrameTest(unittest.TestCase):

    def test_latest_is_the_newest_file(self):
        with _now(T0 + timedelta(days=3)):
            out = _S().get_camera_image_tool(device_id='cam-on')
        self.assertEqual(out['status'], 'success')
        self.assertEqual(out['source'], 'timelapse')          # 마지막 타임랩스(10:30 UTC)가 가장 늦다
        self.assertEqual(out['_content_blocks'][0]['mimeType'], 'image/jpeg')
        newest = T0 + timedelta(hours=1, minutes=30 * 19)
        self.assertEqual(datetime.fromisoformat(out['taken_at']), newest)

    def test_at_picks_the_nearest_before(self):
        # 오프셋이 붙은 시각은 그 순간 그대로다.
        at = (T0 + timedelta(minutes=30)).isoformat()
        out = _S().get_camera_image_tool(device_id='앞마당', time=at)
        self.assertEqual(datetime.fromisoformat(out['taken_at']), T0)
        self.assertEqual(out['source'], 'still')

    def test_before_first_frame_is_no_data(self):
        out = _S().get_camera_image_tool(device_id='cam-on',
                                         time=(T0 - timedelta(hours=1)).isoformat())
        self.assertEqual((out['status'], out['frames_found']), ('success', 0))
        self.assertEqual(out['frames_total'], 22)             # 사진이 아닌 파일은 세지 않는다

    def test_empty_camera_is_no_data(self):
        out = _S().get_camera_image_tool(device_id='cam-empty')
        self.assertEqual((out['status'], out['frames_found']), ('success', 0))

    def test_size_is_capped(self):
        out = _S().get_camera_image_tool(device_id='cam-on', max_dimension=99999)
        w, h = (int(v) for v in out['returned_dimensions'].split('x'))
        self.assertLessEqual(max(w, h), 2048)

    def test_bad_at(self):
        out = _S().get_camera_image_tool(device_id='cam-on', time='언젠가')
        self.assertEqual(out['reason_code'], 'bad_at')


class SheetTest(unittest.TestCase):

    def test_period_tiles_at_most_nine(self):
        with _now(T0 + timedelta(hours=12)):
            out = _S().get_camera_image_tool(device_id='cam-on', time_range='24h')
        self.assertEqual(out['status'], 'success')
        self.assertEqual(out['frames_in_period'], 22)
        self.assertEqual(len(out['frames_shown']), 9)
        self.assertEqual(len(out['_content_blocks']), 1)      # 호출당 이미지 한 장
        shown = [datetime.fromisoformat(t) for t in out['frames_shown']]
        self.assertEqual(shown, sorted(shown))
        self.assertEqual(shown[0], T0)                        # 처음과 끝을 넣는다

    def test_timed_range_and_empty_range(self):
        a = (T0 + timedelta(hours=4, minutes=59)).isoformat()
        b = (T0 + timedelta(hours=5, minutes=1)).isoformat()
        out = _S().get_camera_image_tool(device_id='cam-on', time_range='%s/%s' % (a, b))
        self.assertEqual(out['frames_in_period'], 2)          # 5시 정각: Still-b 와 타임랩스 8번
        a = (T0 - timedelta(days=2)).isoformat()
        b = (T0 - timedelta(days=1)).isoformat()
        out = _S().get_camera_image_tool(device_id='cam-on', time_range='%s/%s' % (a, b))
        self.assertEqual((out['status'], out['frames_found']), ('success', 0))

    def test_bad_period(self):
        out = _S().get_camera_image_tool(device_id='cam-on', time_range='언제나')
        self.assertEqual(out['reason_code'], 'bad_period')


class WindowParseTest(unittest.TestCase):
    """기간·시각 해석 — 날짜는 농장 벽시계, 오프셋은 그 순간, DST 경계도."""

    def test_date_only_covers_the_whole_local_day(self):
        from aot.tools.data_tools import camera_media as cm
        with mock.patch.object(cm, 'FARM', 'America/New_York'):
            t0, t1 = cm.parse_window('2026-03-08/2026-03-08')     # 미국 DST 시작일 — 23시간
        self.assertEqual((t1 - t0), timedelta(hours=23))

    def test_lookback(self):
        from aot.tools.data_tools import camera_media as cm
        with _now(T0):
            t0, t1 = cm.parse_window('7d')
        self.assertEqual(t1 - t0, timedelta(days=7))

    def test_pick_even_keeps_ends(self):
        from aot.tools.data_tools import camera_media as cm
        picked = cm.pick_even(list(range(100)), 9)
        self.assertEqual((picked[0], picked[-1], len(picked)), (0, 99, 9))


class DetailAndSurfaceTest(unittest.TestCase):

    def test_detail_device_answers_for_a_camera(self):
        out = _S().get_device_detail(device_id='앞마당')
        self.assertEqual(out['kind'], 'camera')
        self.assertTrue(out['ai_view_enabled'])
        self.assertEqual(out['saved']['timelapse']['count'], 20)
        self.assertEqual(out['saved']['still']['count'], 2)
        self.assertNotIn('_content_blocks', out)

    def test_domain_op_plans_the_inner_call(self):
        from aot.tools.domain import dispatch
        v = dispatch.plan('records', {'op': 'camera_image', 'target': '앞마당', 'period': '24h'})
        self.assertEqual(v[0], 'call', v)
        self.assertEqual(v[1], 'get_camera_image')
        self.assertEqual(v[2]['device_id'], 'cam-on')
        self.assertEqual(v[2]['time_range'], '24h')

    def test_detail_op_resolves_camera_target(self):
        from aot.tools.domain import dispatch
        v = dispatch.plan('detail', {'op': 'device', 'target': '앞마당'})
        self.assertEqual(v[0], 'call', v)
        self.assertEqual(v[2]['device_id'], 'cam-on')


if __name__ == '__main__':
    unittest.main()


class RefTest(unittest.TestCase):
    """조회 결과의 ref 로 카드·노트에 사진을 붙인다(2026-11-28 음성 시험: 붙일 길이 없었다)."""

    VIEWER = types.SimpleNamespace(id=7, role_id=1, unique_id='u-7', name='viewer')
    NOCAM = types.SimpleNamespace(id=8, role_id=2, unique_id='u-8', name='nocam')

    def setUp(self):
        self._att = tempfile.TemporaryDirectory()
        self.addCleanup(self._att.cleanup)
        p = mock.patch('aot.config.PATH_NOTE_ATTACHMENTS', self._att.name)
        p.start()
        self.addCleanup(p.stop)

    def _as(self, user):
        return mock.patch.object(_S(), '_acting_user', return_value=user)

    def test_results_carry_refs(self):
        out = _S().get_camera_image_tool(device_id='cam-on')
        self.assertTrue(out['ref'].startswith('camera:cam-on/'))
        with _now(T0 + timedelta(hours=12)):
            out = _S().get_camera_image_tool(device_id='cam-on', time_range='24h')
        self.assertRegex(out['ref'], r'^camera:cam-on/sheet-\d+-\d+\.jpg$')

    def test_read_ref_frame_and_sheet(self):
        from aot.tools.data_tools import camera_media as cm
        ref = _S().get_camera_image_tool(device_id='cam-on')['ref']
        name, data = cm.read_ref(ref[len('camera:'):], self.VIEWER)
        self.assertTrue(name.endswith('.jpg'))
        self.assertEqual(data[:2], b'\xff\xd8')
        with _now(T0 + timedelta(hours=12)):
            sheet = _S().get_camera_image_tool(device_id='cam-on', time_range='24h')['ref']
        name, data = cm.read_ref(sheet[len('camera:'):], self.VIEWER)
        self.assertEqual(data[:2], b'\xff\xd8')

    def test_read_ref_refuses(self):
        from aot.tools.data_tools import camera_media as cm
        ok = _S().get_camera_image_tool(device_id='cam-on')['ref'][len('camera:'):]
        name = ok.split('/', 1)[1]
        for rest, user in ((ok, self.NOCAM),                     # 역할에 view_camera 없음
                           ('cam-off/' + name, self.VIEWER),     # 스위치 꺼짐
                           ('cam-on/../c.db', self.VIEWER),      # 경로 탈출
                           ('cam-on/notes.txt', self.VIEWER),    # 사진 아님
                           ('cam-on/nope.jpg', self.VIEWER),
                           (ok, None)):
            with self.assertRaises(LookupError, msg=rest):
                cm.read_ref(rest, user)

    def test_card_attach_reads_camera_ref(self):
        from aot.utils import ai_card_files as files
        ref = _S().get_camera_image_tool(device_id='cam-on')['ref']
        name, data = files.read_ref(self.VIEWER, ref, 'u-7')
        self.assertEqual(data[:2], b'\xff\xd8')
        with self.assertRaises(files.FileError):
            files.read_ref(self.NOCAM, ref, 'u-8')

    def test_create_note_copies_the_photo(self):
        from aot.databases.models import Notes
        ref = _S().get_camera_image_tool(device_id='cam-on')['ref']
        with self._as(self.VIEWER):
            out = _S().create_note(name='앞마당 사진', note='오늘 모습',
                                   attach=[{'ref': ref}, {'ref': 'camera:cam-off/x.jpg'},
                                           {'url': 'https://example.com/a', 'name': '링크'}])
        self.assertEqual(out['status'], 'created')
        self.assertEqual(len(out['files']), 1)
        self.assertEqual(out['files_not_attached'], ['camera:cam-off/x.jpg'])
        n = Notes.query.filter_by(unique_id=out['note_id']).first()
        self.assertEqual(n.files, out['files'][0])
        self.assertTrue(n.files.startswith(n.unique_id + '_'))
        self.assertTrue(os.path.isfile(os.path.join(self._att.name, n.files)))
        self.assertIn('https://example.com/a', n.note)          # 링크는 예전처럼 본문 줄
        # 붙인 사진은 노트 사진 조회로 다시 볼 수 있다.
        seen = _S().get_note_attachment_tool(note_id=n.unique_id)
        self.assertEqual(seen['status'], 'success')

    def test_modify_note_adds_photo_and_reports_failure(self):
        from aot.databases.models import Notes
        with self._as(self.VIEWER):
            nid = _S().create_note(name='빈 노트', note='본문')['note_id']
            with _now(T0 + timedelta(hours=12)):
                sheet = _S().get_camera_image_tool(device_id='cam-on', time_range='24h')['ref']
            out = _S().modify_note(note_id=nid, attach=[{'ref': sheet, 'name': '하루.jpg'}])
            self.assertIn('files', out['changed'])
            again = _S().modify_note(note_id=nid, attach=[{'ref': sheet}])
            bad = _S().modify_note(note_id=nid, attach=[{'ref': 'camera:cam-off/x.jpg'}])
        files = Notes.query.filter_by(unique_id=nid).first().files.split(',')
        self.assertEqual(len(files), 2)
        self.assertEqual(len(set(files)), 2)                     # 같은 이름은 번호를 붙인다
        self.assertEqual(len(again['files']), 2)
        self.assertEqual(bad['error'], 'attach_failed')

    def test_domain_note_op_passes_attach_to_modify(self):
        from aot.tools.domain import dispatch
        with self._as(self.VIEWER):
            nid = _S().create_note(name='경로 노트', note='본문')['note_id']
        v = dispatch.plan('record', {'op': 'note', 'target': nid,
                                     'attach': [{'ref': 'camera:cam-on/x.jpg'}]})
        self.assertEqual(v[0], 'call', v)
        self.assertEqual(v[1], 'modify_note')
        self.assertEqual(v[2]['attach'], [{'ref': 'camera:cam-on/x.jpg'}])
