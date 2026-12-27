# coding=utf-8
"""2026-12 time-rule sweep, second pass: dates the AI and note text read.

DB columns are naive UTC. Taking `.date()` of them (or of `utc_now()`) gives the
**UTC** date, which is a day off the place's date for part of every day — an
evening in Los Angeles is already "tomorrow" in UTC, a morning at UTC+14 is
still "yesterday". Each case pins the place clock with `tz_of` and checks the
place date, on both 2026 US DST days and across the date line.
"""
import datetime
import unittest
from unittest import mock

import pytz
from flask import Flask

from aot.aot_flask.extensions import db
from aot.utils import timekit

# (naive UTC instant, place zone, place date)
CASES = (
    (datetime.datetime(2026, 3, 8, 6, 30), 'America/Los_Angeles', datetime.date(2026, 3, 7)),   # 22:30 PST
    (datetime.datetime(2026, 3, 8, 10, 30), 'America/Los_Angeles', datetime.date(2026, 3, 8)),  # 03:30 PDT
    (datetime.datetime(2026, 11, 2, 7, 30), 'America/Los_Angeles', datetime.date(2026, 11, 1)),  # 23:30 PST
    (datetime.datetime(2026, 12, 31, 10, 30), 'Pacific/Kiritimati', datetime.date(2027, 1, 1)),  # 00:30 +14
    (datetime.datetime(2026, 12, 31, 23, 30), 'Asia/Seoul', datetime.date(2027, 1, 1)),
)


def pin_zone(name):
    tz = pytz.timezone(name)
    return mock.patch.object(timekit, 'tz_of', lambda where=None, cache=None: tz)


def pin_now(naive):
    aware = naive.replace(tzinfo=datetime.timezone.utc)
    return mock.patch.object(timekit, 'utc_now', lambda: aware)


def _app():
    from flask_babel import Babel
    app = Flask(__name__)
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['TESTING'] = True
    db.init_app(app)
    Babel(app)
    return app


class _DbCase(unittest.TestCase):
    def setUp(self):
        self.app = _app()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def _note(self, when, target_id='plot-1'):
        from aot.databases.models import Notes
        n = Notes(unique_id='n-%s' % when.isoformat(), name='결정', note='3동 관수는 아침에',
                  category='ai_semantic', is_archived=False, date_time=when, target_id=target_id)
        db.session.add(n)
        db.session.commit()
        return n


class TestSemanticNoteAttributionDate(_DbCase):
    """knowledge_search: 'note (date)' that the AI quotes back as its source."""

    def test_attribution_is_the_place_date(self):
        from aot.ai.services import knowledge_search
        for when, zone, want in CASES:
            with self.subTest(when=when.isoformat(), zone=zone):
                self._note(when)
                with pin_zone(zone):
                    secs = knowledge_search._load_semantic_note_sections()
                self.assertEqual(secs[-1]['attribution'], '노트 (%s)' % want)
                from aot.databases.models import Notes
                Notes.query.delete()
                db.session.commit()


class TestGlobalDecisionsCreated(_DbCase):
    """ai_context_service: 'created' of a confirmed decision in the AI prompt carried a
    bare naive ISO, which a model reads as local time."""

    def test_created_carries_the_place_offset(self):
        from aot.ai.services.ai_context_service import AIContextService
        for when, zone, want in CASES:
            with self.subTest(when=when.isoformat(), zone=zone):
                self._note(when)
                from aot.ai.services import ai_context_service as acs
                later = (when + datetime.timedelta(days=1)).replace(tzinfo=datetime.timezone.utc)
                with pin_zone(zone), mock.patch.object(acs, 'utc_now', lambda: later):
                    out = AIContextService.get_global_decisions()
                created = out['confirmed_knowledge'][-1]['created']
                parsed = datetime.datetime.fromisoformat(created)
                self.assertIsNotNone(parsed.tzinfo, created)
                self.assertEqual(parsed.date(), want)
                self.assertEqual(parsed.astimezone(datetime.timezone.utc).replace(tzinfo=None), when)
                from aot.databases.models import Notes
                Notes.query.delete()
                db.session.commit()


class TestShelveDefaultAttribution(_DbCase):
    """knowledge_shelve: the default 'AI 대화 비치 (date)' used the UTC date."""

    def test_default_attribution_is_the_place_date(self):
        from aot.tools.aot_data_tool_service import AoTDataToolService
        from aot.databases.models import AIKnowledgeChunk
        for i, (when, zone, want) in enumerate(CASES):
            with self.subTest(when=when.isoformat(), zone=zone):
                with pin_zone(zone), pin_now(when):
                    r = AoTDataToolService.knowledge_shelve(
                        content='총채벌레 발견 %d — 3동 남측' % i, tags='pest,zone-3')
                self.assertEqual(r['status'], 'created', r)
                chunk = AIKnowledgeChunk.query.filter_by(unique_id=r['chunk_id']).first()
                self.assertEqual(chunk.attribution, 'AI 대화 비치 (%s)' % want)


class TestCardNoteStampDate(unittest.TestCase):
    """ai_screen_cards: '— AI: source, date' appended to a saved note / notice draft.
    The stamp follows the note's clock (place, else the writer), like utils_notes._wall_tz."""

    def test_stamp_uses_the_note_clock(self):
        for when, zone, want in CASES:
            with self.subTest(when=when.isoformat(), zone=zone), pin_zone(zone):
                self.assertEqual(timekit.to_tz(when, 'plot-1').strftime('%Y-%m-%d'), str(want))

    def test_source_has_no_utc_date_stamp_left(self):
        import inspect
        from aot.utils import ai_screen_cards as m
        src = inspect.getsource(m.save_as_note) + inspect.getsource(m.publish_to_notice)
        self.assertNotIn("now.strftime('%Y-%m-%d')", src)
        self.assertIn("to_tz(now, target_id or VIEWER).strftime('%Y-%m-%d')", src)
        self.assertIn("to_tz(now, VIEWER).strftime('%Y-%m-%d')", src)


if __name__ == '__main__':
    unittest.main()
