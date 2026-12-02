# coding=utf-8
"""Photo captions (media_caption) — voice mode cannot see MCP image blocks (2026-11-29).

Covers: caption rides along in image results, stale caption after the file changes, AI in
text chat saving a caption through `record` note attach [{ref, caption}] (own photo = no copy),
caption carried over when a photo is copied into another note, cleanup on delete/rename.
"""
import os
import tempfile
import unittest
from unittest import mock


def setUpModule():
    from flask import Flask
    from flask_babel import Babel
    from PIL import Image
    from aot.aot_flask.extensions import db
    import aot.databases.models  # noqa: F401
    from aot.databases.models import Notes

    global _tmp, _ctx, _att
    _tmp = tempfile.TemporaryDirectory()
    _att = os.path.join(_tmp.name, 'att')
    os.makedirs(os.path.join(_att, '2026', '08'))
    for n in ('2026/08/side.jpg', '2026/08/tank.jpg', 'solo.png'):
        Image.new('RGB', (40, 30), (10, 120, 10)).save(
            os.path.join(_att, n), format='PNG' if n.endswith('png') else 'JPEG')
    app = Flask(__name__)
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + os.path.join(_tmp.name, 'cap.db')
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    db.init_app(app)
    Babel(app)
    _ctx = app.app_context()
    _ctx.push()
    db.create_all()
    db.session.add(Notes(unique_id='note-cap', name='측창', files='2026/08/side.jpg,2026/08/tank.jpg',
                         context_state='user_requested'))
    db.session.add(Notes(unique_id='note-dst', name='받는 노트', files='',
                         context_state='user_requested'))
    db.session.add(Notes(unique_id='note-solo', name='하나', files='solo.png'))
    db.session.commit()


def tearDownModule():
    from aot.aot_flask.extensions import db
    db.session.remove()
    _ctx.pop()
    _tmp.cleanup()


def _S():
    from aot.tools.aot_data_tool_service import AoTDataToolService
    return AoTDataToolService


def _paths():
    return mock.patch.multiple('aot.config', PATH_NOTE_ATTACHMENTS=_att), \
        mock.patch('aot.utils.ai_card_files.PATH_NOTE_ATTACHMENTS', _att)


def _get(note_id, filename=None):
    a, b = _paths()
    with a, b:
        return _S().get_note_attachment_tool(note_id=note_id, filename=filename)


def _modify(**kw):
    a, b = _paths()
    with a, b:
        return _S().modify_note(**kw)


def _clear():
    from aot.aot_flask.extensions import db
    from aot.databases.models import MediaCaption
    MediaCaption.query.delete()
    db.session.commit()


class ReadPathTest(unittest.TestCase):

    def setUp(self):
        _clear()

    def test_no_caption_teaches_how_to_save_one(self):
        out = _get('note-cap', 'side.jpg')
        self.assertEqual('success', out['status'], out)
        self.assertEqual('note:note-cap/2026/08/side.jpg', out['ref'])
        self.assertIsNone(out['caption'])
        self.assertIn('record op=note target=note-cap', out['caption_hint'])
        self.assertIn(out['ref'], out['caption_hint'])
        self.assertTrue(out['_content_blocks'])           # image still sent

    def test_saved_caption_rides_along(self):
        from aot.utils import media_caption
        media_caption.put('note:note-cap/2026/08/side.jpg', '  측창이   반쯤 열려 있다 ', 'human',
                          'aot', path=os.path.join(_att, '2026/08/side.jpg'))
        out = _get('note-cap', 'side.jpg')
        self.assertEqual('측창이 반쯤 열려 있다', out['caption']['text'])
        self.assertEqual('human', out['caption']['source'])
        self.assertTrue(out['caption']['written_at'].endswith('+00:00'))
        self.assertIn('not read from the image now', out['caption_reading'])
        self.assertNotIn('caption_hint', out)

    def test_replaced_photo_hides_the_old_caption(self):
        from PIL import Image
        from aot.utils import media_caption
        path = os.path.join(_att, 'solo.png')
        media_caption.put('note:note-solo/solo.png', '초록 화면', 'human', path=path)
        self.assertEqual('초록 화면', _get('note-solo')['caption']['text'])
        Image.new('RGB', (40, 30), (200, 0, 0)).save(path, format='PNG')
        self.assertIsNone(_get('note-solo')['caption'])

    def test_text_is_capped(self):
        from aot.utils import media_caption
        media_caption.put('note:note-cap/2026/08/tank.jpg', 'x' * 900)
        self.assertEqual(media_caption.MAX_LEN,
                         len(media_caption.get('note:note-cap/2026/08/tank.jpg').text))

    def test_sheets_and_unknown_refs_take_no_caption(self):
        from aot.utils import media_caption
        self.assertFalse(media_caption.is_captionable('camera:cam-1/sheet-1-2.jpg'))
        self.assertFalse(media_caption.is_captionable('card:abc'))
        self.assertTrue(media_caption.is_captionable('camera:cam-1/2026-11-29_0800.jpg'))
        with self.assertRaises(ValueError):
            media_caption.put('camera:cam-1/sheet-1-2.jpg', 'x')
        self.assertEqual({}, media_caption.for_result('camera:cam-1/sheet-1-2.jpg'))


class WritePathTest(unittest.TestCase):

    def setUp(self):
        _clear()

    def test_ai_captions_its_own_note_photo_without_copying(self):
        from aot.databases.models import MediaCaption, Notes
        ref = 'note:note-cap/2026/08/side.jpg'
        out = _modify(note_id='note-cap', attach=[{'ref': ref, 'caption': '측창 열림, 작물 없음'}])
        self.assertEqual(['2026/08/side.jpg'], out.get('captioned'), out)
        self.assertNotIn('files', out)
        self.assertEqual('2026/08/side.jpg,2026/08/tank.jpg',
                         Notes.query.filter_by(unique_id='note-cap').first().files)
        row = MediaCaption.query.filter_by(ref=ref).first()
        self.assertEqual(('측창 열림, 작물 없음', 'ai_chat'), (row.text, row.source))
        self.assertIsNotNone(row.image_sha256)

    def test_same_caption_twice_changes_nothing(self):
        ref = 'note:note-cap/2026/08/side.jpg'
        _modify(note_id='note-cap', attach=[{'ref': ref, 'caption': '같다'}])
        out = _modify(note_id='note-cap', attach=[{'ref': ref, 'caption': '같다'}])
        self.assertEqual([], out.get('changed'), out)

    def test_file_not_in_the_note_is_reported(self):
        out = _modify(note_id='note-cap',
                      attach=[{'ref': 'note:note-cap/2026/08/none.jpg', 'caption': 'x'}])
        self.assertEqual('attach_failed', out.get('error'), out)
        self.assertEqual(['note:note-cap/2026/08/none.jpg'], out['files_not_attached'])

    def test_copied_photo_gets_the_given_caption(self):
        from aot.utils import media_caption
        out = _modify(note_id='note-dst',
                      attach=[{'ref': 'note:note-cap/2026/08/tank.jpg', 'caption': '저수조 물 가득'}])
        self.assertEqual(1, len(out.get('files') or []), out)
        new_ref = media_caption.note_ref('note-dst', out['files'][0])
        self.assertEqual('저수조 물 가득', media_caption.get(new_ref).text)

    def test_copied_photo_inherits_the_source_caption(self):
        from aot.utils import media_caption
        media_caption.put('note:note-cap/2026/08/tank.jpg', '원본 설명', 'human')
        out = _modify(note_id='note-dst', attach=[{'ref': 'note:note-cap/2026/08/tank.jpg'}])
        new_ref = media_caption.note_ref('note-dst', out['files'][-1])
        self.assertEqual('원본 설명', media_caption.get(new_ref).text)

    def test_empty_caption_removes_it(self):
        from aot.utils import media_caption
        ref = 'note:note-cap/2026/08/side.jpg'
        media_caption.put(ref, '지울 설명')
        self.assertEqual('removed', media_caption.put(ref, '   '))
        self.assertIsNone(media_caption.get(ref))


class CleanupTest(unittest.TestCase):

    def setUp(self):
        _clear()

    def test_forget_move_and_forget_note(self):
        from aot.utils import media_caption
        media_caption.put('note:n1/a.jpg', 'a')
        media_caption.put('note:n1/b.jpg', 'b')
        media_caption.put('note:n2/c.jpg', 'c')
        self.assertTrue(media_caption.move('note:n1/a.jpg', 'note:n1/z.jpg'))
        self.assertEqual('a', media_caption.get('note:n1/z.jpg').text)
        self.assertEqual(1, media_caption.forget(['note:n1/b.jpg']))
        self.assertEqual(1, media_caption.forget_note('n1'))
        self.assertIsNone(media_caption.get('note:n1/z.jpg'))
        self.assertEqual('c', media_caption.get('note:n2/c.jpg').text)


class CameraResultTest(unittest.TestCase):

    def setUp(self):
        _clear()

    def test_camera_result_without_caption_has_no_write_hint(self):
        from aot.utils import media_caption
        out = media_caption.for_result('camera:cam-1/2026-11-29_0800.jpg')
        self.assertIsNone(out['caption'])
        self.assertNotIn('record op=note', out['caption_hint'])
        media_caption.put('camera:cam-1/2026-11-29_0800.jpg', '측창 닫힘', 'ai_chat')
        out = media_caption.for_result('camera:cam-1/2026-11-29_0800.jpg')
        self.assertEqual('ai_chat', out['caption']['source'])
        self.assertIn('an AI that viewed the photo', out['caption_reading'])


if __name__ == '__main__':
    unittest.main()
