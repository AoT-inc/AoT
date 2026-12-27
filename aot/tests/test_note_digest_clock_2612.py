# coding=utf-8
"""A note's date in the AI note digest uses the clock of the place it is
attached to, like the 'created' field of the knowledge context and
knowledge_search (cross-check 2026-12-20 row 3). It used the farm clock, so a
note on a place in another time zone could show the day before/after."""
import datetime as dt

import pytest

from aot.config import ProdConfig


@pytest.fixture
def app(tmp_path):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'note_clock.db'}"
        TESTING = True

    application = create_app(config=_Config)
    with application.app_context():
        db.create_all()
    yield application
    with application.app_context():
        db.session.remove()


def test_digest_date_uses_the_notes_place_clock(app, monkeypatch):
    from aot.ai.services import ai_context_service as acs
    from aot.aot_flask.extensions import db
    from aot.databases.models import Notes
    from aot.utils.timekit import to_tz

    place = 'place-in-new-york'
    # 2026-12-21 03:00 UTC is still 2026-12-20 in New York, already 12-21 in Seoul.
    with app.app_context():
        db.session.add(Notes(name='n', note='check valve', target_id=place,
                             target_type='plot', category='general',
                             date_time=dt.datetime(2026, 12, 21, 3, 0)))
        db.session.commit()

        seen = []

        def _to_tz(value, where):
            seen.append(where)
            return to_tz(value, 'America/New_York' if where == place else 'Asia/Seoul')

        monkeypatch.setattr(acs, 'to_tz', _to_tz)
        digests = acs.AIContextService.get_note_digests()

    assert place in seen
    assert digests[0]['first']['t'] == '2026-12-20'
