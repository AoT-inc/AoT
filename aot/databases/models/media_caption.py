# coding=utf-8
"""Photo captions — one short text per photo, so a model that cannot see images can still speak about it.

Why: claude.ai voice mode drops MCP image blocks (confirmed 2026-11-29); text chat sees them.
A caption written once (by a person in the note modal, or by an AI in text chat via
`record` note attach [{ref, caption}]) rides along with every later image result.

- `ref` is the same pointer the image tools return: `note:<note id>/<file>` or
  `camera:<camera id>/<file>`. Period sheets (`sheet-…`) are not captioned.
- `image_sha256` is the file's hash when it was written. If the file changes the caption is
  treated as stale and not returned (`aot/utils/media_caption.py`).

@phase active
@stability experimental
"""
from aot.databases import CRUDMixin
from aot.databases.sqla import db
from aot.utils.timekit import utc_now


class MediaCaption(CRUDMixin, db.Model):
    __tablename__ = 'media_caption'
    __table_args__ = {'extend_existing': True}

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    ref = db.Column(db.String(400), nullable=False, unique=True)
    text = db.Column(db.Text, nullable=False)
    source = db.Column(db.String(40), nullable=False, default='human')   # human | ai_chat
    image_sha256 = db.Column(db.String(64), nullable=True)
    written_by = db.Column(db.String(64), nullable=True)                 # user name
    written_at = db.Column(db.DateTime, nullable=False, default=utc_now)
