# coding=utf-8
"""
The uploaded photos of one layer: ``<layer dir>/sources/<kind>/<file>``.

@phase active
@stability experimental
"""
import io
import os
import shutil
import threading
import unicodedata

from aot.utils.site_model import capability, paths

KINDS = ('walk', 'pano', 'drone')
# MPO is a JPEG with a second picture appended; many cameras and phones write it.
_decoding = threading.Lock()      # one large decode at a time per web worker
_EXT = {'JPEG': ('.jpg', '.jpeg'), 'MPO': ('.jpg', '.jpeg'), 'PNG': ('.png',)}


class SourceError(Exception):
    def __init__(self, code, file_name=None):
        super().__init__(code)
        self.code = code
        self.file_name = file_name


def _kind_dir(layer_id, kind):
    return os.path.join(paths.layer_dir(layer_id), 'sources', kind)


def files(layer_id, kind):
    """[(name, path, bytes)] of one kind, by name."""
    folder = _kind_dir(layer_id, kind)
    if not os.path.isdir(folder):
        return []
    return [(e.name, e.path, e.stat().st_size)
            for e in sorted(os.scandir(folder), key=lambda e: e.name)
            if e.is_file() and not e.name.startswith('.')]


def summary(layer_id):
    out = {}
    for kind in KINDS:
        found = files(layer_id, kind)
        out[kind] = {'count': len(found), 'bytes': sum(f[2] for f in found)}
    return out


def clean_name(raw):
    """A bare, safe file name. Non-Latin letters are kept: the name is how the
    user recognises the photo when aligning the model on the map."""
    name = unicodedata.normalize('NFC', str(raw or '')).replace('\\', '/').split('/')[-1]
    name = ''.join(c for c in name if c.isprintable() and c not in '<>:"|?*').strip().lstrip('.')
    stem, ext = os.path.splitext(name)
    while len((stem + ext).encode('utf-8')) > 150 and stem:
        stem = stem[:-1]
    return (stem or 'photo') + ext.lower()


def _inspect(stream, name):
    """Check the content (not only the extension); True for a 2:1 panorama."""
    from PIL import Image
    try:
        stream.seek(0)
        with Image.open(stream) as im:
            fmt, (width, height) = im.format, im.size
            too_large = width * height > capability.MAX_PIXELS
            if not too_large:
                # verify() must come straight after open(): PNG refuses it once
                # getexif() has run, and it invalidates the image afterwards,
                # so the orientation is read from a second open.
                im.verify()
        orientation = 1
        if not too_large:
            stream.seek(0)
            with Image.open(stream) as again:
                orientation = again.getexif().get(274, 1)
    except Image.DecompressionBombError:
        raise SourceError('image_too_large', name)
    except Exception:
        raise SourceError('unsupported_type', name)
    if too_large:
        raise SourceError('image_too_large', name)
    if os.path.splitext(name)[1] not in _EXT.get(fmt, ()):
        raise SourceError('unsupported_type', name)
    if orientation in (5, 6, 7, 8):
        width, height = height, width
    return width >= 2000 and abs(width - 2 * height) <= 0.01 * width


def _stored_bytes():
    total = 0
    for folder, _dirs, names in os.walk(paths.root()):
        for name in names:
            try:
                total += os.path.getsize(os.path.join(folder, name))
            except OSError:
                pass
    return total


def _check_quota(layer_id, incoming):
    """Callers hold the start lock, so two uploads cannot both pass."""
    if paths.is_external(layer_id) and not os.path.isdir(paths.layer_dir(layer_id)):
        base = os.path.join(paths.root(), 'layers')
        names = os.listdir(base) if os.path.isdir(base) else []
        if sum(map(paths.is_external, names)) >= capability.MAX_EXTERNAL:
            raise SourceError('too_many_builds')
    if _stored_bytes() + incoming > capability.MAX_STORE_BYTES:
        raise SourceError('storage_full')


def add(layer_id, kind, uploads):
    """Store ``uploads`` (werkzeug FileStorage). All are checked before any is
    kept, so a refused request leaves the layer as it was."""
    if kind not in KINDS:
        raise SourceError('invalid_kind')
    uploads = [f for f in uploads if f and f.filename]
    if not uploads:
        raise SourceError('file_required')
    present = {}
    for k in KINDS:
        for name, path, size in files(layer_id, k):
            present[name.lower()] = (k, path, size)
    total = len(present)
    panos = len(files(layer_id, 'pano'))
    limit = capability.MAX_FILE_MB * 1024 * 1024

    accepted = []
    for item in uploads:
        name = clean_name(item.filename)
        item.stream.seek(0, os.SEEK_END)
        size = item.stream.tell()
        if size > limit:
            raise SourceError('file_too_large', name)
        is_pano = _inspect(item.stream, name)
        if kind == 'pano' and not is_pano:
            raise SourceError('not_panorama', name)
        if kind != 'pano' and is_pano:
            raise SourceError('is_panorama', name)  # would slip past the panorama cap
        item.stream.seek(0)
        data_head = item.stream.read(65536)
        item.stream.seek(0)
        # The same photo sent twice is kept once.
        old = present.get(name.lower())
        if old and old[0] == kind and old[1] and old[2] == size:
            with open(old[1], 'rb') as fh:
                if fh.read(65536) == data_head:
                    continue
        stem, ext = os.path.splitext(name)
        n = 2
        while name.lower() in present:     # names are unique across kinds
            name = '%s_%d%s' % (stem, n, ext)
            n += 1
        present[name.lower()] = (kind, None, size)
        total += 1
        panos += kind == 'pano'
        accepted.append((name, item))
    if total > capability.MAX_FILES:
        raise SourceError('too_many_files')
    if panos > capability.MAX_PANO:
        raise SourceError('too_many_pano')

    _check_quota(layer_id, sum(present[name.lower()][2] for name, _item in accepted))

    folder = _kind_dir(layer_id, kind)
    paths.layer_dir(layer_id, create=True)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    for name, item in accepted:
        part = os.path.join(folder, '.' + name + '.part')
        item.save(part)
        os.replace(part, os.path.join(folder, name))
    return len(accepted)


def find(layer_id, name):
    """Path of the stored photo called ``name`` (unique across kinds), or None."""
    if not name or clean_name(name) != name:
        return None
    for kind in KINDS:
        for stored, path, _size in files(layer_id, kind):
            if stored == name:
                return path
    return None


def thumbnail(path, side=320):
    """A small JPEG of a stored photo, upright, long side ``side`` px."""
    from PIL import Image, ImageOps
    with _decoding, Image.open(path) as im:
        if im.size[0] * im.size[1] > capability.MAX_PIXELS:
            raise SourceError('image_too_large')
        im.draft('RGB', (side, side))      # decode a large JPEG at reduced size
        small = ImageOps.exif_transpose(im).convert('RGB')
    small.thumbnail((side, side))
    out = io.BytesIO()
    small.save(out, 'JPEG', quality=80)
    out.seek(0)
    return out


def clear(layer_id, kind):
    if kind not in KINDS:
        raise SourceError('invalid_kind')
    shutil.rmtree(_kind_dir(layer_id, kind), ignore_errors=True)
