# coding=utf-8
"""Photo captions — read/write helpers for `MediaCaption`.

claude.ai voice mode drops MCP image blocks (2026-11-29): the model gets only the JSON text
of `records.note_attachment` / `records.camera_image`. A caption saved once rides along in that
text, so the voice model can say what the photo shows. Captions are written by a person (note
modal) or by an AI in text chat (`record` note attach [{ref, caption}]).

The tool *description* is not touched — the lite tools/list budget has ~170 tokens left
(measured 2026-11-29). How to save a caption is taught in the image *result* (`caption_hint`).

@phase active
@stability experimental
"""
import hashlib
import logging
import os

logger = logging.getLogger(__name__)

MAX_LEN = 300
SOURCES = ('human', 'ai_chat')

#: Shown when a photo has no caption yet. One line, read by both kinds of model:
#: one that sees the image (text chat) saves a caption, one that does not (voice) says so.
HINT_SAVE = ("No saved description for this photo. If you can see the image, save one short "
             "factual description (what is visible, no guesses): record op=note target=%s "
             "attach=[{ref: '%s', caption: '...'}]. If you cannot see the image, tell the user "
             "this photo has no saved description and that it can be viewed in text chat.")
HINT_SAVE_CAMERA = ("No saved description for this photo. If you cannot see the image, tell the "
                    "user this photo has no saved description and that it can be viewed in text chat.")
READING = ("caption.text was written earlier by %s, not read from the image now. If you cannot "
           "see the image, describe it only from caption.text.")


def note_ref(note_uid, filename):
    return 'note:%s/%s' % (note_uid, filename)


def is_captionable(ref):
    """Single files only: note files and camera frames. Period sheets are rebuilt on read."""
    ref = str(ref or '').strip()
    if ref.startswith('note:'):
        return '/' in ref[5:]
    if ref.startswith('camera:'):
        return '/' in ref[7:] and not os.path.basename(ref).startswith('sheet-')
    return False


def file_sha256(path):
    try:
        h = hashlib.sha256()
        with open(path, 'rb') as fh:
            for chunk in iter(lambda: fh.read(1 << 16), b''):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def clean_text(text):
    return ' '.join(str(text or '').split())[:MAX_LEN]


def get(ref, path=None):
    """→ MediaCaption row or None. With `path`, a caption whose stored hash no longer matches
    the file is stale and not returned (the photo was replaced)."""
    from aot.databases.models import MediaCaption
    try:
        row = MediaCaption.query.filter_by(ref=str(ref)).first()
    except Exception:
        logger.exception('[media_caption] read failed')
        return None
    if row is None:
        return None
    if path and row.image_sha256:
        now = file_sha256(path)
        if now and now != row.image_sha256:
            return None
    return row


def get_many(refs):
    """→ {ref: text} for the given refs (no staleness check — for list screens)."""
    from aot.databases.models import MediaCaption
    refs = [r for r in refs if r]
    if not refs:
        return {}
    try:
        rows = MediaCaption.query.filter(MediaCaption.ref.in_(refs)).all()
    except Exception:
        logger.exception('[media_caption] read failed')
        return {}
    return {r.ref: r.text for r in rows}


def put(ref, text, source='human', user_name=None, path=None):
    """Save (or with empty text, remove) the caption of one photo. → 'saved' | 'removed' | 'unchanged'.

    Raises ValueError for a ref that cannot carry a caption."""
    from aot.databases.models import MediaCaption
    from aot.databases.sqla import db
    from aot.utils.timekit import naive_utc, utc_now
    ref = str(ref or '').strip()
    if not is_captionable(ref):
        raise ValueError('This photo cannot carry a caption (only note photos and single '
                         'camera photos can).')
    if source not in SOURCES:
        source = 'human'
    text = clean_text(text)
    row = MediaCaption.query.filter_by(ref=ref).first()
    if not text:
        if row is None:
            return 'unchanged'
        db.session.delete(row)
        db.session.commit()
        return 'removed'
    sha = file_sha256(path) if path else None
    if row is not None and row.text == text and (sha is None or row.image_sha256 == sha):
        return 'unchanged'
    if row is None:
        row = MediaCaption(ref=ref)
        db.session.add(row)
    row.text = text
    row.source = source
    row.image_sha256 = sha
    row.written_by = (str(user_name)[:64] if user_name else None)
    row.written_at = naive_utc(utc_now())
    db.session.commit()
    return 'saved'


def copy(src_ref, dst_ref, path=None):
    """Carry a caption over when a photo is copied (camera photo → note file)."""
    row = get(src_ref)
    if row is None:
        return False
    try:
        put(dst_ref, row.text, row.source, row.written_by, path=path)
        return True
    except Exception:
        logger.exception('[media_caption] copy failed')
        return False


def for_result(ref, path=None, note_uid=None):
    """Fields to add to an image tool result: `caption` (or None) plus how to read / save it."""
    from aot.utils.timekit import iso_utc
    out = {}
    if not is_captionable(ref):
        return out
    row = get(ref, path)
    if row is None:
        out['caption'] = None
        out['caption_hint'] = (HINT_SAVE % (note_uid, ref)) if note_uid else HINT_SAVE_CAMERA
        return out
    who = 'a person' if row.source == 'human' else 'an AI that viewed the photo'
    out['caption'] = {'text': row.text, 'source': row.source,
                      'written_at': iso_utc(row.written_at)}
    out['caption_reading'] = READING % who
    return out


def forget(refs):
    """Remove captions of deleted photos. Never raises (a stale row is harmless, a failed delete is not)."""
    from aot.databases.models import MediaCaption
    from aot.databases.sqla import db
    refs = [r for r in refs if r]
    if not refs:
        return 0
    try:
        n = MediaCaption.query.filter(MediaCaption.ref.in_(refs)).delete(synchronize_session=False)
        db.session.commit()
        return n
    except Exception:
        db.session.rollback()
        logger.exception('[media_caption] forget failed')
        return 0


def forget_note(note_uid):
    """Remove every caption of a deleted note's photos."""
    from aot.databases.models import MediaCaption
    from aot.databases.sqla import db
    if not note_uid:
        return 0
    try:
        n = (MediaCaption.query.filter(MediaCaption.ref.like('note:%s/%%' % note_uid))
             .delete(synchronize_session=False))
        db.session.commit()
        return n
    except Exception:
        db.session.rollback()
        logger.exception('[media_caption] forget_note failed')
        return 0


def move(old_ref, new_ref):
    """Follow a renamed note file."""
    from aot.databases.models import MediaCaption
    from aot.databases.sqla import db
    try:
        row = MediaCaption.query.filter_by(ref=old_ref).first()
        if row is None or old_ref == new_ref:
            return False
        MediaCaption.query.filter_by(ref=new_ref).delete(synchronize_session=False)
        row.ref = new_ref
        db.session.commit()
        return True
    except Exception:
        db.session.rollback()
        logger.exception('[media_caption] move failed')
        return False
