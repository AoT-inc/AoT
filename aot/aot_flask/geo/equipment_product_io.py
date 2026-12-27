# coding=utf-8
"""Equipment product library manager (EquipmentProduct CRUD, photos, packs).

A product belongs to an equipment ``kind``. A placed map feature references it
with ``feature.properties.product_id`` (= ``EquipmentProduct.unique_id``) and
``feature.properties.heading_deg``; GeoShape schema is unchanged.

Kind validation goes through :func:`is_valid_kind`. Today it accepts water-net
parts (``water_net.parts.is_part``) plus kinds added via
:func:`register_kind_source`; point it at the new kind registry later without
touching callers.

Built-in packs live in ``aot/data/equipment_library/*.json`` and are seeded
idempotently by ``unique_id`` (:func:`seed_builtin`).

@phase active
"""
import glob
import json
import logging
import os
import uuid as _uuid

from flask import current_app

from aot.aot_flask.extensions import db
from aot.databases.models import EquipmentProduct, GeoModelAsset
from aot.utils.timekit import naive_utc, utc_now, iso_utc

logger = logging.getLogger(__name__)

UPLOAD_SUBDIR = os.path.join('uploads', 'equipment_products')
PACK_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        '..', '..', 'data', 'equipment_library')
PACK_FORMAT = 'aot-equipment-pack'
PACK_FORMAT_VERSION = 1

ALLOWED_IMAGE_EXT = {'.jpg', '.jpeg', '.png', '.webp'}
MAX_PHOTO_BYTES = 5 * 1024 * 1024
MAX_PHOTOS = 8
MAX_LINKS = 10
MAX_EXTRA_ROWS = 30
SOURCES = ('builtin', 'user', 'imported')

# magic bytes per extension
_MAGIC = {
    '.jpg': (b'\xff\xd8\xff',), '.jpeg': (b'\xff\xd8\xff',),
    '.png': (b'\x89PNG\r\n\x1a\n',), '.webp': (b'RIFF',),
}

# ── kind adapter ───────────────────────────────────────────────────────────

_extra_kind_sources = []


def register_kind_source(fn):
    """Add a callable ``fn(kind) -> bool`` accepted as a valid kind source."""
    if fn not in _extra_kind_sources:
        _extra_kind_sources.append(fn)


def is_valid_kind(kind):
    if not isinstance(kind, str) or not kind:
        return False
    try:
        from aot.functions.utils import equipment_kinds
        if equipment_kinds.is_kind(kind):
            return True
    except Exception as e:  # registry import must never break the library
        logger.warning("equipment kinds unavailable: %s", e)
    return any(fn(kind) for fn in _extra_kind_sources)


def _rating_keys(kind):
    """Rating keys for kind, or None when the registry does not list them."""
    try:
        from aot.functions.utils import equipment_kinds
        if equipment_kinds.is_kind(kind):
            return {r.key for r in equipment_kinds.ratings_for(kind)}
    except Exception:
        pass
    return None


# ── validation ─────────────────────────────────────────────────────────────

def _num(v):
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float('inf') else None


def _str(v, limit):
    return str(v).strip()[:limit] if v is not None else ''


def clean_links(links):
    out = []
    if links and not isinstance(links, list):
        raise ValueError('links must be a list')
    for item in (links or [])[:MAX_LINKS]:
        if not isinstance(item, dict):
            raise ValueError('link must be an object')
        url = _str(item.get('url'), 500)
        if not (url.lower().startswith('http://') or url.lower().startswith('https://')):
            raise ValueError('link url must be http or https')
        out.append({'label': _str(item.get('label'), 120), 'url': url})
    return out


def clean_specs(kind, specs):
    specs = specs or {}
    if not isinstance(specs, dict):
        raise ValueError('specs must be an object')
    allowed = _rating_keys(kind)
    ratings = {}
    raw_ratings = specs.get('ratings') or {}
    if not isinstance(raw_ratings, dict):
        raise ValueError('ratings must be an object')
    raw_extra = specs.get('extra') or []
    if not isinstance(raw_extra, list):
        raise ValueError('extra must be a list')
    for k, v in raw_ratings.items():
        if allowed is not None and k not in allowed:
            raise ValueError("unknown rating key '%s' for kind '%s'" % (k, kind))
        n = _num(v)
        if n is None:
            raise ValueError("rating '%s' must be a number" % k)
        ratings[str(k)] = n
    extra = []
    for row in raw_extra[:MAX_EXTRA_ROWS]:
        if not isinstance(row, dict):
            raise ValueError('extra spec row must be an object')
        label = _str(row.get('label'), 80)
        if not label:
            raise ValueError('extra spec row needs a label')
        extra.append({'label': label, 'value': _str(row.get('value'), 120),
                      'unit': _str(row.get('unit'), 24)})
    return {'ratings': ratings, 'extra': extra}


def clean_dims(dims):
    if not dims:
        return None
    if not isinstance(dims, dict):
        raise ValueError('dims must be an object')
    out = {}
    for k in ('w', 'd', 'h'):
        n = _num(dims.get(k))
        if n is None or not (0 < n <= 100):
            raise ValueError("dims.%s must be a number in (0, 100] metres" % k)
        out[k] = n
    return out


def _clean(data, existing_kind=None, existing_specs=None):
    """Validate input dict -> column values. Raises ValueError."""
    out = {}
    kind = data.get('kind', existing_kind)
    if 'kind' in data or existing_kind is None:
        if not is_valid_kind(kind):
            raise ValueError("unknown kind '%s'" % (kind,))
        out['kind'] = kind
    for f, lim in (('manufacturer', 128), ('model_name', 128)):
        if f in data:
            out[f] = _str(data[f], lim)
    if existing_kind is None and not out.get('model_name'):
        raise ValueError('model_name is required')
    for f in ('features', 'use_cases'):
        if f in data:
            out[f] = _str(data[f], 4000)
    if 'specs' in data:
        out['specs'] = clean_specs(kind, data.get('specs'))
    elif 'kind' in data:
        # 종류만 바꾸면 새 종류에도 있는 정격 키는 그대로 둔다(없는 키만 뗀다).
        keep = _rating_keys(kind)
        old = existing_specs if isinstance(existing_specs, dict) else {}
        kept = {k: v for k, v in (old.get('ratings') or {}).items()
                if keep is None or k in keep}
        out['specs'] = {'ratings': kept, 'extra': list(old.get('extra') or [])}
    if 'links' in data:
        out['links'] = clean_links(data['links'])
    if 'dims' in data:
        out['dims'] = clean_dims(data['dims'])
    if 'model_asset_uuid' in data:
        mid = data['model_asset_uuid'] or None
        if mid and not GeoModelAsset.query.filter_by(unique_id=mid).first():
            raise ValueError('model asset not found')
        out['model_asset_uuid'] = mid
    return out


def to_dict(row):
    return {
        'unique_id': row.unique_id, 'kind': row.kind,
        'manufacturer': row.manufacturer or '', 'model_name': row.model_name or '',
        'specs': row.specs or {'ratings': {}, 'extra': []},
        'features': row.features or '', 'use_cases': row.use_cases or '',
        'links': row.links or [], 'photos': row.photos or [],
        'dims': row.dims, 'model_asset_uuid': row.model_asset_uuid,
        'source': row.source, 'pack_version': row.pack_version,
        'owner_user_id': row.owner_user_id,
        'created_at': iso_utc(row.created_at) if row.created_at else None,
        'updated_at': iso_utc(row.updated_at) if row.updated_at else None,
    }


# ── CRUD ───────────────────────────────────────────────────────────────────
# All functions return (result, error_str).

def list_products(kind=None, source=None, q=None):
    query = EquipmentProduct.query
    if kind:
        query = query.filter_by(kind=kind)
    if source:
        query = query.filter_by(source=source)
    rows = query.order_by(EquipmentProduct.kind, EquipmentProduct.manufacturer,
                          EquipmentProduct.model_name).all()
    if q:
        needle = q.strip().lower()
        rows = [r for r in rows
                if needle in ' '.join((r.manufacturer or '', r.model_name or '',
                                       r.features or '', r.use_cases or '')).lower()]
    return [to_dict(r) for r in rows], None


def get_product(uid):
    row = EquipmentProduct.query.filter_by(unique_id=uid).first()
    return (to_dict(row), None) if row else (None, 'Product not found')


def create_product(data, owner_user_id=None):
    try:
        vals = _clean(data or {})
    except ValueError as e:
        return None, str(e)
    try:
        row = EquipmentProduct(owner_user_id=owner_user_id, source='user', **vals)
        db.session.add(row)
        db.session.commit()
        return to_dict(row), None
    except Exception as e:
        db.session.rollback()
        logger.error("create_product error: %s", e)
        return None, str(e)


def update_product(uid, data):
    row = EquipmentProduct.query.filter_by(unique_id=uid).first()
    if not row:
        return None, 'Product not found'
    if row.source == 'builtin':
        return None, 'Built-in products are read-only; duplicate it instead'
    try:
        vals = _clean(data or {}, existing_kind=row.kind, existing_specs=row.specs)
        for k, v in vals.items():
            setattr(row, k, v)
        row.updated_at = naive_utc(utc_now())
        db.session.commit()
        return to_dict(row), None
    except ValueError as e:
        db.session.rollback()
        return None, str(e)
    except Exception as e:
        db.session.rollback()
        logger.error("update_product error: %s", e)
        return None, str(e)


def duplicate_product(uid, owner_user_id=None):
    src = EquipmentProduct.query.filter_by(unique_id=uid).first()
    if not src:
        return None, 'Product not found'
    row = EquipmentProduct(
        kind=src.kind, manufacturer=src.manufacturer,
        model_name=(src.model_name or '') + ' (copy)', specs=src.specs,
        features=src.features, use_cases=src.use_cases, links=src.links,
        photos=[], dims=src.dims, model_asset_uuid=src.model_asset_uuid,
        source='user', owner_user_id=owner_user_id)
    db.session.add(row)
    db.session.commit()
    return to_dict(row), None


def delete_product(uid):
    row = EquipmentProduct.query.filter_by(unique_id=uid).first()
    if not row:
        return None, 'Product not found'
    if row.source == 'builtin':
        return None, 'Built-in products cannot be deleted'
    try:
        for rel in list(row.photos or []):
            _remove_file(rel)
        db.session.delete(row)
        db.session.commit()
        return {'deleted': uid}, None
    except Exception as e:
        db.session.rollback()
        logger.error("delete_product error: %s", e)
        return None, str(e)


# ── photos ─────────────────────────────────────────────────────────────────

def _upload_dir():
    return os.path.join(current_app.static_folder, UPLOAD_SUBDIR)


def _remove_file(rel):
    """Delete a stored photo; only bare file names inside the upload dir."""
    name = os.path.basename(str(rel))
    if not name or name != os.path.basename(name):
        return
    path = os.path.join(_upload_dir(), name)
    if os.path.isfile(path):
        try:
            os.remove(path)
        except OSError as e:
            logger.warning("photo remove failed: %s", e)


def add_photo(uid, file_storage):
    row = EquipmentProduct.query.filter_by(unique_id=uid).first()
    if not row:
        return None, 'Product not found'
    if row.source == 'builtin':
        return None, 'Built-in products are read-only'
    if not file_storage or not file_storage.filename:
        return None, 'photo file required'
    ext = os.path.splitext(file_storage.filename.lower())[1]
    if ext not in ALLOWED_IMAGE_EXT:
        return None, 'Invalid file type. Allowed: jpg, png, webp'
    photos = list(row.photos or [])
    if len(photos) >= MAX_PHOTOS:
        return None, 'Photo limit reached (%d)' % MAX_PHOTOS
    content = file_storage.read(MAX_PHOTO_BYTES + 1)
    if len(content) > MAX_PHOTO_BYTES:
        return None, 'File exceeds %d MB limit' % (MAX_PHOTO_BYTES // (1024 * 1024))
    if not content.startswith(_MAGIC[ext]) or (
            ext == '.webp' and content[8:12] != b'WEBP'):
        return None, 'File content does not match its type'
    os.makedirs(_upload_dir(), exist_ok=True)
    fname = '%s%s' % (_uuid.uuid4(), '.jpg' if ext == '.jpeg' else ext)
    with open(os.path.join(_upload_dir(), fname), 'wb') as f:
        f.write(content)
    photos.append('%s/%s' % (UPLOAD_SUBDIR.replace(os.sep, '/'), fname))
    row.photos = photos
    row.updated_at = naive_utc(utc_now())
    db.session.commit()
    return to_dict(row), None


def remove_photo(uid, filename):
    row = EquipmentProduct.query.filter_by(unique_id=uid).first()
    if not row:
        return None, 'Product not found'
    if row.source == 'builtin':
        return None, 'Built-in products are read-only'
    name = os.path.basename(str(filename))
    photos = list(row.photos or [])
    match = [p for p in photos if os.path.basename(p) == name]
    if not match:
        return None, 'Photo not found'
    row.photos = [p for p in photos if p not in match]
    row.updated_at = naive_utc(utc_now())
    db.session.commit()
    _remove_file(name)
    return to_dict(row), None


# ── packs ──────────────────────────────────────────────────────────────────

_PACK_FIELDS = ('kind', 'manufacturer', 'model_name', 'specs', 'features',
                'use_cases', 'links', 'dims')


def export_pack(kind=None, source=None, uids=None):
    rows, _ = list_products(kind=kind, source=source)
    if uids:
        rows = [r for r in rows if r['unique_id'] in set(uids)]
    products = []
    for r in rows:
        p = {k: r[k] for k in _PACK_FIELDS}
        p['unique_id'] = r['unique_id']
        # photos / model_asset_uuid are local files, not portable
        products.append(p)
    return {'format': PACK_FORMAT, 'format_version': PACK_FORMAT_VERSION,
            'pack_version': None, 'products': products}


def _upsert_pack(pack, source, owner_user_id=None):
    """Upsert products by unique_id. Returns (summary, error)."""
    if not isinstance(pack, dict) or pack.get('format') != PACK_FORMAT:
        return None, 'Not an equipment pack'
    if pack.get('format_version') != PACK_FORMAT_VERSION:
        return None, 'Unsupported pack format version'
    products = pack.get('products')
    if not isinstance(products, list):
        return None, 'Pack has no products list'
    pack_version = _str(pack.get('pack_version'), 32) or None
    created = updated = skipped = 0
    errors = []
    for i, p in enumerate(products):
        try:
            if not isinstance(p, dict):
                raise ValueError('product must be an object')
            data = {k: p[k] for k in _PACK_FIELDS if k in p}
            data['specs'] = p.get('specs')
            vals = _clean(data)
            uid = _str(p.get('unique_id'), 36)
            try:
                uid = str(_uuid.UUID(uid)) if uid else ''
            except ValueError:
                raise ValueError('unique_id must be a UUID')
            row = EquipmentProduct.query.filter_by(unique_id=uid).first() if uid else None
            # 다른 사용자가 만든 제품(또는 가져오기 아닌 직접 만든 제품)은 덮어쓰지 않는다.
            if (row is not None and source == 'imported' and row.source in ('user', 'imported')
                    and row.owner_user_id is not None and row.owner_user_id != owner_user_id):
                skipped += 1
                errors.append({'index': i, 'error': 'conflict: product belongs to another user'})
                continue
            if row is not None and source == 'imported' and row.source == 'user' \
                    and row.owner_user_id is None:
                skipped += 1
                errors.append({'index': i, 'error': 'conflict: product was created locally'})
                continue
            if row is None:
                row = EquipmentProduct(unique_id=uid or str(_uuid.uuid4()),
                                       source=source, pack_version=pack_version,
                                       owner_user_id=owner_user_id, **vals)
                db.session.add(row)
                created += 1
            elif row.source == 'builtin' and source != 'builtin':
                skipped += 1
            elif source == 'builtin' and row.pack_version == pack_version \
                    and row.source == 'builtin':
                skipped += 1
            else:
                for k, v in vals.items():
                    setattr(row, k, v)
                row.source = source
                row.pack_version = pack_version
                row.updated_at = naive_utc(utc_now())
                updated += 1
        except (ValueError, TypeError, AttributeError) as e:
            errors.append({'index': i, 'error': str(e)})
    db.session.commit()
    return {'created': created, 'updated': updated, 'skipped': skipped,
            'errors': errors}, None


def import_pack(pack, owner_user_id=None):
    try:
        return _upsert_pack(pack, 'imported', owner_user_id)
    except Exception as e:
        db.session.rollback()
        logger.error("import_pack error: %s", e)
        return None, str(e)


def seed_builtin():
    """Seed ``aot/data/equipment_library/*.json`` (idempotent by unique_id)."""
    totals = {'created': 0, 'updated': 0, 'skipped': 0, 'errors': []}
    for path in sorted(glob.glob(os.path.join(PACK_DIR, '*.json'))):
        try:
            with open(path, encoding='utf-8') as f:
                pack = json.load(f)
            res, err = _upsert_pack(pack, 'builtin')
        except Exception as e:
            db.session.rollback()
            res, err = None, str(e)
        if err:
            totals['errors'].append({'file': os.path.basename(path), 'error': err})
            continue
        for k in ('created', 'updated', 'skipped'):
            totals[k] += res[k]
        totals['errors'].extend(res['errors'])
    return totals


# ── MCP / map helpers ──────────────────────────────────────────────────────

def product_brief(product_id, cache=None):
    """``{'product': 'model', 'manufacturer': 'x'}`` for a placed feature, or {}."""
    if not product_id:
        return {}
    if cache is not None and product_id in cache:
        return cache[product_id]
    out = {}
    try:
        row = EquipmentProduct.query.filter_by(unique_id=str(product_id)).first()
        if row:
            out = {'product': row.model_name or '', 'manufacturer': row.manufacturer or ''}
    except Exception as e:
        logger.warning("product_brief failed: %s", e)
    if cache is not None:
        cache[product_id] = out
    return out
