# coding=utf-8
"""
rda_pest_ref_client.py — RDA crop disease/pest reference images (EXT-KR-07).

Source: 농촌진흥청_농작물 병해충 이미지 및 AI 학습데이터, data.go.kr id 15179310
(https://www.data.go.kr/data/15179310/openapi.do), REST, JSON. Licence: 공공누리
제1유형 (attribution; commercial use allowed) marked "(인공지능 학습용)" — what that
qualifier adds is still being asked of the provider (2026-12-20), so the image-URL
part can be switched off on its own (IMAGE_URLS_ENABLED / source config
``image_urls``) while names and codes keep working.

What it is: expert-labelled REFERENCE examples (names, English/scientific names,
affected part, pest stage, a photo link). It is NOT a diagnosis of the user's
plant and carries no symptom / control-method text.

Shape decisions (verified with a dev key on 2026-12-20, see
.local/reports/rda-pest-api-20261220.md §8):
  * Image URLs are signed, key-free and expire 3 h after issue. The token payload
    is base64url "KIND|id|issued_epoch|expires_epoch". We decode it and never
    hand out a URL that expires within _URL_MARGIN; undecodable URLs are dropped
    (we cannot promise they are still valid).
  * Image URLs must not be stored: the image cache lives _IMAGE_TTL (well under
    3 h) in process memory only, and the probe used by library "sync" is a code
    operation, so no URL ever reaches AIContextSource/AIContextRecord.
  * The API takes Korean crop names only. ``crop`` may be given in English — it
    is resolved through the (cached) code tables, which carry English names.
  * Every call has a short timeout and fails fast; this client is only reached
    from query_data_source, never from an always-called path.

Contract (same as smartfarmkorea_client / openmeteo_client):
  operations_for_preset(preset_key) -> dict
  fetch_operation(op_key, params, operations=None, source_config=None, limit=5)
      -> (records, error); never raises. records[0] is a meta row
      {'_meta': True, 'total_count': N} when the provider reports a total.
"""
import base64
import hashlib
import logging
import threading
import urllib.parse
from datetime import timedelta

import requests

from aot.utils.timekit import iso_utc, parse_utc, utc_now

logger = logging.getLogger(__name__)

_API_BASE = 'https://apis.data.go.kr/1390000/pestapi'
_REQUEST_TIMEOUT = 5          # seconds — fail fast (a hung provider must not stall the answer)
_CODE_TTL = timedelta(days=7)
_IMAGE_TTL = timedelta(minutes=60)
_URL_MARGIN = timedelta(minutes=15)   # never return a URL with less life left than this
_CODE_PAGE = 1000             # code tables are ~150 rows each; one page holds all
_MAX_IMAGE_ROWS = 10          # response-size cap for photo rows
_CACHE_MAX = 256

#: One switch for the photo links. Per-source config ``image_urls`` (false/off/0)
#: overrides it. Names/codes are unaffected either way.
IMAGE_URLS_ENABLED = True

# English part names the model may use → the provider's standard part names.
_PART_ALIASES = {
    'leaf': '잎', 'leaves': '잎',
    'root': '뿌리', 'roots': '뿌리',
    'stem': '줄기/가지', 'branch': '줄기/가지', 'stems': '줄기/가지',
    'fruit': '열매/과총/이삭', 'ear': '열매/과총/이삭', 'cluster': '열매/과총/이삭',
}
_PART_EN = {'잎': 'leaf', '뿌리': 'root', '줄기/가지': 'stem/branch', '열매/과총/이삭': 'fruit/cluster/ear'}

OPERATIONS = {
    'disease_codes': {
        'path': 'disease_codes', 'kind': 'disease', 'images': False,
        'label_ko': 'Disease names per crop (Korean + English)',
        'params': [], 'optional': {'crop': 'crop name (Korean or English)', 'disease': 'disease name'},
    },
    'pest_codes': {
        'path': 'pest_codes', 'kind': 'pest', 'images': False,
        'label_ko': 'Pest names per crop (Korean + English/scientific)',
        'params': [], 'optional': {'crop': 'crop name (Korean or English)', 'pest': 'pest name'},
    },
    'disease_images': {
        'path': 'disease_images', 'kind': 'disease', 'images': True,
        'label_ko': 'Labelled disease reference photos',
        'params': [], 'optional': {'crop': 'crop name', 'disease': 'disease name',
                                   'part': 'leaf / root / stem / fruit', 'page': '1'},
        'max_limit': _MAX_IMAGE_ROWS,
    },
    'pest_images': {
        'path': 'pest_images', 'kind': 'pest', 'images': True,
        'label_ko': 'Labelled pest reference photos',
        'params': [], 'optional': {'crop': 'crop name', 'pest': 'pest name',
                                   'part': 'leaf / root / stem / fruit', 'page': '1'},
        'max_limit': _MAX_IMAGE_ROWS,
    },
}

#: Columns returned when the caller does not ask for specific ones — names and
#: labels only; raw provider codes appear with columns='*' or by naming them.
DEFAULT_COLUMNS = ('crop', 'crop_en', 'disease', 'disease_en', 'pest', 'pest_en',
                   'part', 'stage', 'photo_date', 'image_url', 'image_expires_at')

_cache = {}
_cache_lock = threading.Lock()


def operations_for_preset(preset_key=None):
    return OPERATIONS


def _cache_get(key):
    with _cache_lock:
        hit = _cache.get(key)
        if not hit:
            return None
        expires, value = hit
        if expires <= utc_now():
            _cache.pop(key, None)
            return None
        return value


def _cache_put(key, value, ttl):
    with _cache_lock:
        if len(_cache) >= _CACHE_MAX:
            # drop the entry closest to expiry — simple bound, no LRU bookkeeping
            oldest = min(_cache, key=lambda k: _cache[k][0])
            _cache.pop(oldest, None)
        _cache[key] = (utc_now() + ttl, value)


def clear_cache():
    with _cache_lock:
        _cache.clear()


def _normalize_key(api_key):
    """data.go.kr shows an 'Encoding' and a 'Decoding' key; accept either."""
    key = (api_key or '').strip()
    return urllib.parse.unquote(key) if '%' in key else key


def _key_tag(api_key):
    return hashlib.sha256(api_key.encode('utf-8')).hexdigest()[:12]


def url_expiry(url):
    """Expiry (aware UTC datetime) decoded from a signed image URL, or None."""
    try:
        token = str(url).rsplit('/', 1)[-1]
        parts = token.split('.')
        if len(parts) < 3:
            return None
        payload = parts[1]
        raw = base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)).decode('utf-8')
        fields = raw.split('|')
        return parse_utc(int(fields[3]))
    except Exception:
        return None


def _error_from(payload, status):
    """Gateway / provider error text, or None when the call succeeded."""
    if isinstance(payload, dict):
        gw = (payload.get('OpenAPI_ServiceResponse') or {}).get('cmmMsgHeader') or {}
        if gw:
            return '%s (%s)' % (gw.get('errMsg') or 'gateway error', gw.get('returnReasonCode') or status)
        header = (payload.get('response') or {}).get('header') or {}
        code = str(header.get('resultCode') or '')
        if code and code not in ('00', '0'):
            return '%s (%s)' % (header.get('resultMsg') or 'provider error', code)
        if not header and status >= 400:
            return 'HTTP %s' % status
        return None
    return 'HTTP %s' % status if status >= 400 else 'unexpected response'


def _call(path, query):
    """One GET. Returns (items, total, error). Never raises."""
    try:
        resp = requests.get('%s/%s' % (_API_BASE, path), params=query, timeout=_REQUEST_TIMEOUT)
    except requests.Timeout:
        return None, 0, 'provider timed out after %ss — try again later' % _REQUEST_TIMEOUT
    except requests.RequestException as e:
        # never echo the URL: it carries the service key
        return None, 0, 'request failed (%s)' % type(e).__name__
    try:
        payload = resp.json()
    except ValueError:
        return None, 0, 'HTTP %s, non-JSON response' % resp.status_code
    err = _error_from(payload, resp.status_code)
    if err:
        return None, 0, err
    body = (payload.get('response') or {}).get('body') or {}
    items = (body.get('items') or {})
    items = items.get('item') if isinstance(items, dict) else items
    if items is None:
        items = []
    if isinstance(items, dict):
        items = [items]
    try:
        total = int(body.get('totalCount') or len(items))
    except (TypeError, ValueError):
        total = len(items)
    return list(items), total, None


def _code_table(kind, api_key):
    """Full crop↔disease or crop↔pest table (cached 7 days). (rows, error)."""
    ck = ('codes', kind, _key_tag(api_key))
    hit = _cache_get(ck)
    if hit is not None:
        return hit, None
    path = 'disease_codes' if kind == 'disease' else 'pest_codes'
    items, _, err = _call(path, {'serviceKey': api_key, 'pageNo': 1,
                                 'numOfRows': _CODE_PAGE, 'dataType': 'JSON'})
    if err:
        return None, err
    _cache_put(ck, items, _CODE_TTL)
    return items, None


def _name_key(kind):
    return ('CROP_DSS_NM', 'CROP_DSS_ENG_NM', 'CROP_DSS_CD') if kind == 'disease' else \
           ('CROP_PEST_NM', 'CROP_PEST_ENG_NM', 'CROP_PEST_CD')


def _resolve_crop(crop, table):
    """English or Korean crop name → Korean name the API accepts."""
    c = (crop or '').strip()
    if not c or not table:
        return c
    low = c.lower()
    for row in table:
        if (row.get('CROP_ENG_NM') or '').strip().lower() == low:
            return row.get('CROP_NM') or c
    return c


def _resolve_name(name, kind, table):
    """English/scientific disease or pest name → Korean name (exact match only)."""
    n = (name or '').strip()
    if not n or not table:
        return n
    ko, en, _ = _name_key(kind)
    low = n.lower()
    for row in table:
        if (row.get(en) or '').strip().lower() == low:
            return row.get(ko) or n
    return n


def _english_maps(table, kind):
    ko, en, _ = _name_key(kind)
    crops, names = {}, {}
    for row in table or []:
        if row.get('CROP_NM') and row.get('CROP_ENG_NM'):
            crops[row['CROP_NM']] = row['CROP_ENG_NM']
        if row.get(ko) and row.get(en):
            names[row[ko]] = row[en]
    return crops, names


def _clean(v):
    s = '' if v is None else str(v).strip()
    return '' if s in ('-', '') else s


def _code_row(item, kind):
    ko, en, cd = _name_key(kind)
    return {
        'crop': _clean(item.get('CROP_NM')),
        'crop_en': _clean(item.get('CROP_ENG_NM')),
        kind: _clean(item.get(ko)),
        kind + '_en': _clean(item.get(en)),
        'crop_code': _clean(item.get('CROP_CD')),
        kind + '_code': _clean(item.get(cd)),
    }


def _image_row(item, kind, crops_en, names_en, with_urls, now):
    ko, _, cd = _name_key(kind)
    part_key = 'CROP_DSS_OCRN_REGN_NM' if kind == 'disease' else 'CROP_PEST_OCRN_REGN_NM'
    part = _clean(item.get(part_key))
    row = {
        'crop': _clean(item.get('CROP_NM')),
        'crop_en': crops_en.get(item.get('CROP_NM') or '', ''),
        kind: _clean(item.get(ko)),
        kind + '_en': names_en.get(item.get(ko) or '', ''),
        'part': ('%s (%s)' % (part, _PART_EN[part])) if part in _PART_EN else part,
        'stage': _clean(item.get('CROP_PEST_STTS_GROUP_NM')) if kind == 'pest' else '',
        'photo_date': _clean(item.get('IMG_SHT_DT'))[:10],
        'crop_code': _clean(item.get('CROP_CD')),
        kind + '_code': _clean(item.get(cd)),
        'file_name': _clean(item.get('SOU_IMG_FILE_NM')),
    }
    if with_urls:
        url = _clean(item.get('IMG_FILE_URL_ADDR'))
        exp = url_expiry(url) if url else None
        if url and exp is not None and exp - now > _URL_MARGIN:
            row['image_url'] = url
            row['image_expires_at'] = iso_utc(exp)
    return row


def _urls_enabled(source_config):
    v = (source_config or {}).get('image_urls')
    if v is None or str(v).strip() == '':
        return IMAGE_URLS_ENABLED
    return str(v).strip().lower() not in ('0', 'false', 'off', 'no')


def _rows_still_valid(rows, now):
    for r in rows:
        exp = r.get('image_expires_at')
        if exp and parse_utc(exp) - now <= _URL_MARGIN:
            return False
    return True


def fetch_operation(op_key, params, operations=None, source_config=None, limit=5):
    """Run one operation. (records, error); never raises."""
    operations = operations if operations is not None else OPERATIONS
    op = operations.get(op_key)
    if not op:
        return None, 'unknown operation %r' % op_key
    params = dict(params or {})
    api_key = _normalize_key(params.pop('serviceKey', '') or (source_config or {}).get('api_key'))
    if not api_key:
        return None, 'this source has no API key configured'
    kind = op['kind']
    try:
        limit = max(1, int(limit))
    except (TypeError, ValueError):
        limit = 5

    table, table_err = _code_table(kind, api_key)
    if table_err and not op['images']:
        return None, table_err
    # Image rows can still be served without the code table (English names just
    # go missing), so a code-table failure is not fatal there.

    crop = _resolve_crop(params.get('crop'), table)
    name = _resolve_name(params.get(kind), kind, table)

    if not op['images']:
        rows = []
        for item in table or []:
            if crop and (item.get('CROP_NM') or '') != crop:
                continue
            ko, en, _ = _name_key(kind)
            if name and name not in (item.get(ko) or '') and \
                    name.lower() not in (item.get(en) or '').lower():
                continue
            rows.append(_code_row(item, kind))
        return [{'_meta': True, 'total_count': len(rows)}] + rows, None

    part = (params.get('part') or '').strip()
    part = _PART_ALIASES.get(part.lower(), part)
    try:
        page = max(1, int(params.get('page') or 1))
    except (TypeError, ValueError):
        page = 1
    limit = min(limit, op.get('max_limit', _MAX_IMAGE_ROWS))
    with_urls = _urls_enabled(source_config)
    now = utc_now()

    ck = ('img', op_key, _key_tag(api_key), crop, name, part, page, limit, with_urls)
    hit = _cache_get(ck)
    if hit is not None and _rows_still_valid(hit[1], now):
        return [{'_meta': True, 'total_count': hit[0]}] + [dict(r) for r in hit[1]], None

    query = {'serviceKey': api_key, 'pageNo': page, 'numOfRows': limit, 'dataType': 'JSON'}
    ko_param = 'DIS_NM' if kind == 'disease' else 'PEST_NM'
    if crop:
        query['CROP_NM'] = crop
    if name:
        query[ko_param] = name
    if part:
        query['REGN_NM'] = part
    items, total, err = _call(op['path'], query)
    if err:
        return None, err
    crops_en, names_en = _english_maps(table, kind)
    rows = [_image_row(i, kind, crops_en, names_en, with_urls, now) for i in items]
    _cache_put(ck, (total, rows), _IMAGE_TTL)
    return [{'_meta': True, 'total_count': total}] + [dict(r) for r in rows], None
