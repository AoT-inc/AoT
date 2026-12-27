# coding=utf-8
"""
ncpms_ref_client.py — NCPMS disease/pest reference text (EXT-KR-08).

Source: 국가농작물병해충관리시스템 (NCPMS) Open API, listed on data.go.kr as
15058504 (작물 병해충 검색 서비스) and 15002034 (국가농작물병해충도감정보), both LINK
entries pointing at https://ncpms.rda.go.kr/npms/OpenApiInfo.np. The key is issued
by NCPMS itself (apiKey), not by data.go.kr.

Licence: 공공누리 제2유형 — attribution, NO commercial use (15002034 also flags
third-party rights). User decision 2026-12-20: AoT is open source, each operator
applies for and enters their own key, and whether their use is non-commercial is
theirs to judge. So: off by default, no key shipped, the condition is written in
the preset description and in the attribution line of every response, and photos
are not passed on (third-party rights).

Operations (documented on ncpms.rda.go.kr/npms/apiDtlPopupN.np, read 2026-12-20):
  disease_search  SVC01  cropName / sickNameKor          → sickKey
  pest_search     SVC03  cropName / insectKorName        → insectKey
  disease_detail  SVC05  sickKey   → symptoms, infection route, development
                                     condition, prevention, biological and
                                     chemical control
  pest_detail     SVC07  insectKey → damage, ecology, distribution, prevention,
                                     biological and chemical control

UNVERIFIED against the live API (no NCPMS key yet): the field names come from the
provider's documentation; the JSON envelope (`service` → `list`) and the error
shape are assumed, so parsing is deliberately tolerant. Check with a real key
before relying on it (report .local/reports/rda-pest-api-20261220.md §9).

Chemical-control text is safety-relevant: it is returned as the provider's text
with the retrieval time, never summarised or ranked here.
"""
import hashlib
import logging
import threading
from datetime import timedelta

import requests

from aot.utils.timekit import iso_utc, utc_now

logger = logging.getLogger(__name__)

_API_URL = 'https://ncpms.rda.go.kr/npmsAPI/service'
_REQUEST_TIMEOUT = 5          # seconds — fail fast
_TTL = timedelta(days=7)      # reference text changes rarely
_MAX_SEARCH_ROWS = 25
_CACHE_MAX = 256
_JSON = 'AA003'

OPERATIONS = {
    'disease_search': {
        'service': 'SVC01', 'kind': 'disease',
        'label_ko': 'Find diseases by crop or disease name (Korean) → detail_key',
        'params': [], 'optional': {'crop': 'crop name (Korean)', 'disease': 'disease name (Korean)'},
        'max_limit': _MAX_SEARCH_ROWS,
    },
    'pest_search': {
        'service': 'SVC03', 'kind': 'pest',
        'label_ko': 'Find pests by crop or pest name (Korean) → detail_key',
        'params': [], 'optional': {'crop': 'crop name (Korean)', 'pest': 'pest name (Korean)'},
        'max_limit': _MAX_SEARCH_ROWS,
    },
    'disease_detail': {
        'service': 'SVC05', 'kind': 'disease', 'detail': True,
        'label_ko': 'Disease symptoms, cause, conditions and control text',
        'params': ['detail_key'],
        'max_limit': 1, 'max_cell': 2000,
    },
    'pest_detail': {
        'service': 'SVC07', 'kind': 'pest', 'detail': True,
        'label_ko': 'Pest damage, ecology and control text',
        'params': ['detail_key'],
        'max_limit': 1, 'max_cell': 2000,
    },
}

DEFAULT_COLUMNS = (
    'crop', 'disease', 'disease_en', 'pest', 'pest_scientific', 'detail_key',
    'symptoms', 'infection_route', 'development_condition', 'damage', 'ecology', 'distribution',
    'prevention', 'biological_control', 'chemical_control', 'other', 'pathogen',
    'source_page', 'retrieved_at',
)

_cache = {}
_cache_lock = threading.Lock()


def operations_for_preset(preset_key=None):
    return OPERATIONS


def clear_cache():
    with _cache_lock:
        _cache.clear()


def _cache_get(key):
    with _cache_lock:
        hit = _cache.get(key)
        if not hit:
            return None
        if hit[0] <= utc_now():
            _cache.pop(key, None)
            return None
        return hit[1]


def _cache_put(key, value):
    with _cache_lock:
        if len(_cache) >= _CACHE_MAX:
            _cache.pop(min(_cache, key=lambda k: _cache[k][0]), None)
        _cache[key] = (utc_now() + _TTL, value)


def _key_tag(api_key):
    return hashlib.sha256(api_key.encode('utf-8')).hexdigest()[:12]


def _clean(v):
    if isinstance(v, list):
        v = ', '.join(_clean(x) for x in v if _clean(x))
    if isinstance(v, dict):
        v = v.get('virusName') or v.get('name') or ''
    s = '' if v is None else str(v)
    s = s.replace('<br>', '\n').replace('<br/>', '\n').replace('<br />', '\n').strip()
    return '' if s in ('-', 'null', 'None') else s


def _envelope(payload):
    """The dict that holds the result fields. Assumed `service`, tolerated elsewhere."""
    if not isinstance(payload, dict):
        return {}
    for k in ('service', 'body', 'response'):
        if isinstance(payload.get(k), dict):
            return payload[k]
    return payload


def _error_of(env):
    for k in ('errorCode', 'errCode', 'resultCode'):
        code = str(env.get(k) or '').strip()
        if code.startswith('ERR'):
            return '%s %s' % (code, env.get('errorMsg') or env.get('errMsg') or '')
    return None


def _call(query):
    """One GET. (envelope, error). Never raises, never echoes the URL (it carries the key)."""
    try:
        resp = requests.get(_API_URL, params=query, timeout=_REQUEST_TIMEOUT)
    except requests.Timeout:
        return None, 'provider timed out after %ss — try again later' % _REQUEST_TIMEOUT
    except requests.RequestException as e:
        return None, 'request failed (%s)' % type(e).__name__
    try:
        payload = resp.json()
    except ValueError:
        return None, 'HTTP %s, non-JSON response (unverified response format)' % resp.status_code
    env = _envelope(payload)
    err = _error_of(env)
    if err:
        return None, err.strip()
    if resp.status_code >= 400:
        return None, 'HTTP %s' % resp.status_code
    return env, None


def _items(env):
    items = env.get('list')
    if isinstance(items, dict):
        items = items.get('item') if 'item' in items else [items]
    if items is None:
        items = []
    if isinstance(items, dict):
        items = [items]
    return [i for i in items if isinstance(i, dict)]


def _search_row(item, kind):
    if kind == 'disease':
        return {'crop': _clean(item.get('cropName')),
                'disease': _clean(item.get('sickNameKor')),
                'disease_en': _clean(item.get('sickNameEng')),
                'detail_key': _clean(item.get('sickKey'))}
    return {'crop': _clean(item.get('cropName')),
            'pest': _clean(item.get('insectKorName')),
            'pest_scientific': _clean(item.get('speciesName')),
            'detail_key': _clean(item.get('insectKey'))}


def _detail_row(env, kind, retrieved_at):
    if kind == 'disease':
        row = {'crop': _clean(env.get('cropName')),
               'disease': _clean(env.get('sickNameKor')),
               'disease_en': _clean(env.get('sickNameEng')),
               'symptoms': _clean(env.get('symptoms')),
               'infection_route': _clean(env.get('infectionRoute')),
               'development_condition': _clean(env.get('developmentCondition')),
               'prevention': _clean(env.get('preventionMethod')),
               'biological_control': _clean(env.get('biologyPrvnbeMth')),
               'chemical_control': _clean(env.get('chemicalPrvnbeMth')),
               'other': _clean(env.get('etc')),
               'pathogen': _clean(env.get('virusName'))}
    else:
        row = {'crop': _clean(env.get('cropName')),
               'pest': _clean(env.get('insectSpeciesKor')),
               'pest_scientific': _clean(env.get('insectSpecies')),
               'damage': _clean(env.get('damageInfo')),
               'ecology': _clean(env.get('ecologyInfo')),
               'distribution': _clean(env.get('distrbInfo')),
               'prevention': _clean(env.get('preventMethod')),
               'biological_control': _clean(env.get('biologyPrvnbeMth')),
               'chemical_control': _clean(env.get('chemicalPrvnbeMth')),
               'source_page': _clean(env.get('insectLink'))}
    row['retrieved_at'] = retrieved_at
    return row


def fetch_operation(op_key, params, operations=None, source_config=None, limit=5):
    """Run one operation. (records, error); never raises.

    records[0] is {'_meta': True, 'total_count': N}."""
    operations = operations if operations is not None else OPERATIONS
    op = operations.get(op_key)
    if not op:
        return None, 'unknown operation %r' % op_key
    params = dict(params or {})
    api_key = (params.pop('apiKey', '') or (source_config or {}).get('api_key') or '').strip()
    if not api_key:
        return None, 'this source has no API key configured'
    kind = op['kind']
    query = {'apiKey': api_key, 'serviceCode': op['service'], 'serviceType': _JSON}

    if op.get('detail'):
        key = str(params.get('detail_key') or '').strip()
        if not key.isdigit():
            return None, 'detail_key must be the number a *_search row returned'
        query['sickKey' if kind == 'disease' else 'insectKey'] = key
        ck = ('detail', op_key, _key_tag(api_key), key)
    else:
        crop = str(params.get('crop') or '').strip()
        name = str(params.get(kind) or '').strip()
        if not (crop or name):
            return None, 'give crop or %s (Korean names)' % kind
        try:
            limit = max(1, min(int(limit), op.get('max_limit', _MAX_SEARCH_ROWS)))
        except (TypeError, ValueError):
            limit = 5
        if crop:
            query['cropName'] = crop
        if name:
            query['sickNameKor' if kind == 'disease' else 'insectKorName'] = name
        query.update({'displayCount': limit, 'startPoint': 1})
        ck = ('search', op_key, _key_tag(api_key), crop, name, limit)

    hit = _cache_get(ck)
    if hit is not None:
        total, rows = hit
        return [{'_meta': True, 'total_count': total}] + [dict(r) for r in rows], None

    env, err = _call(query)
    if err:
        return None, err
    retrieved_at = iso_utc(utc_now())
    if op.get('detail'):
        row = _detail_row(env, kind, retrieved_at)
        if not any(v for k, v in row.items() if k not in ('retrieved_at',)):
            return None, 'no detail for that detail_key (or unexpected response format — unverified)'
        rows, total = [row], 1
    else:
        rows = [_search_row(i, kind) for i in _items(env)]
        try:
            total = int(env.get('totalCount') or len(rows))
        except (TypeError, ValueError):
            total = len(rows)
    _cache_put(ck, (total, rows))
    return [{'_meta': True, 'total_count': total}] + [dict(r) for r in rows], None
