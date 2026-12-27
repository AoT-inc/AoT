# -*- coding: utf-8 -*-
import copy
import json
import logging
from aot.aot_flask.extensions import db
from aot.databases.models import (
    GeoSetting, GeoLayer, GeoMap,
    Input, Output, Misc, DeviceMeasurements, CustomController, GeoShape,
    Measurement, Unit, OutputChannel, Trigger, Conditional, PID, Conversion
)
from aot.utils.inputs import parse_input_information
from aot.databases import set_uuid
from flask_babel import gettext, get_locale
from aot.aot_flask.utils.utils_general import custom_options_return_json
from aot.aot_client import DaemonControl
from aot.utils.modules import load_module_from_file
from sqlalchemy.orm import load_only
from sqlalchemy import or_
from aot.utils.runtime import get_started_at, get_last_duration


# Helper wrapper for instantiating Inputs without full DB object — 정본은
# `aot/inputs_gis/layer_instance.py`(아키텍처 4c-1). 같은 클래스를 다시 내보낸다.
from aot.inputs_gis.layer_instance import MockInputDev  # noqa: E402

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------------------
# Global Config
# ------------------------------------------------------------------------------
import time
import threading

# Locale-aware cache for Geo configuration
# Format: { locale_str: (timestamp, config_dict) }
#
# These caches are read-through under gthread (multiple worker threads share the
# module globals). A naive "read DB → store in cache" is racy: a reader that
# snapshots the OLD DB value can write it back into the cache *after* a concurrent
# save has committed the NEW value and cleared the cache — re-poisoning the cache
# with stale data for the full TTL. To defeat this, every invalidate bumps a
# generation counter; a reader captures the generation before reading the DB and
# only stores its result if the generation is unchanged at store time (i.e. no
# invalidation happened while it was reading). Access is guarded by a lock.
_GEO_CONFIG_CACHE_MAP = {}
_CACHE_TTL = 300
_GEO_CACHE_LOCK = threading.Lock()
_GEO_CACHE_GEN = 0

# Serializes the read-modify-write of GeoSetting.theme_config/providers (JSON
# blobs patched one key at a time in api_geo_settings). Without this, two
# saves arriving close together (e.g. dragging the site color then the zone
# color within the panel's 400ms debounce) each read the same pre-save
# snapshot, patch their own key, and write the whole blob back — the second
# commit silently clobbers the first save's key with its stale copy (lost
# update). Reproduced live: two concurrent POSTs both return ok:true but only
# the later commit's key persists. gthread workers share this process, so a
# plain lock around read+commit is sufficient (SQLite serializes writes
# anyway; the race is in the Python-level read-before-either-commits window).
GEO_SETTINGS_SAVE_LOCK = threading.Lock()

# Cache for get_available_config_options (device/measurement dropdown lists)
_CONFIG_OPTIONS_CACHE = None
_CONFIG_OPTIONS_CACHE_TS = 0.0
_CONFIG_OPTIONS_TTL = 60

# Cache for Misc global settings
_MISC_CACHE = None
_MISC_CACHE_TS = 0.0
_MISC_CACHE_TTL = 300
_MISC_CACHE_LOCK = threading.Lock()
_MISC_CACHE_GEN = 0

# [3-way Actuator] Output module types that expose Open/Stop/Close + position control.
# Frontend renders a 3-button + slider popup instead of an on/off toggle.
from aot.outputs.paired_actuator_common import (PAIRED_ACTUATOR_OUTPUT_TYPES,
                                                  is_self_positioning_output)

THREE_WAY_OUTPUT_TYPES = set(PAIRED_ACTUATOR_OUTPUT_TYPES)


def invalidate_geo_config_cache():
    global _GEO_CONFIG_CACHE_MAP, _GEO_CACHE_GEN
    with _GEO_CACHE_LOCK:
        _GEO_CONFIG_CACHE_MAP = {}
        _GEO_CACHE_GEN += 1
    try:                    # 활성 DEM 이 바뀌었으면 물 회로 지형 선계산을 예약한다(요청은 기다리지 않는다)
        from aot.utils import water_terrain
        water_terrain.on_geo_config_changed()
    except Exception:       # noqa: BLE001
        pass


def invalidate_config_options_cache():
    global _CONFIG_OPTIONS_CACHE, _CONFIG_OPTIONS_CACHE_TS
    _CONFIG_OPTIONS_CACHE = None
    _CONFIG_OPTIONS_CACHE_TS = 0.0


def invalidate_misc_cache():
    global _MISC_CACHE, _MISC_CACHE_TS, _MISC_CACHE_GEN
    with _MISC_CACHE_LOCK:
        _MISC_CACHE = None
        _MISC_CACHE_TS = 0.0
        _MISC_CACHE_GEN += 1


def get_misc_cached():
    global _MISC_CACHE, _MISC_CACHE_TS
    now = time.time()
    with _MISC_CACHE_LOCK:
        if _MISC_CACHE is not None and (now - _MISC_CACHE_TS) < _MISC_CACHE_TTL:
            return _MISC_CACHE
        gen_at_read = _MISC_CACHE_GEN
    from aot.databases.models import Misc
    # populate_existing(): force a fresh DB read, bypassing a possibly-stale
    # identity-map object (same session-staleness class as get_geo_config — this
    # feeds custom_theme_json/custom UI colors, which otherwise revert intermittently).
    result = Misc.query.populate_existing().first()
    # 요청 간에 살아남는 캐시이므로 세션에서 떼어 둔다. 붙은 채로 두면 같은 요청의
    # 뒤 commit 이 속성을 만료시키고, 다음 요청이 캐시를 읽을 때 DetachedInstanceError 가
    # 난다(GeoSetting 기본 좌표가 없을 때 지도 위젯이 misc.map_latitude 로 내려오는 경로).
    if result is not None:
        try:
            db.session.expunge(result)
        except Exception:
            pass
    # Only cache if no invalidation happened during the DB read (see note above).
    with _MISC_CACHE_LOCK:
        if _MISC_CACHE_GEN == gen_at_read:
            _MISC_CACHE = result
            _MISC_CACHE_TS = now
    return result

def _geo_setting_fingerprint(settings):
    """GeoSetting 행 내용의 지문 — 행이 없으면 None."""
    if settings is None:
        return None
    try:
        return json.dumps(settings.state_dict(), sort_keys=True, default=str)
    except Exception:
        return None


def _geo_layer_fingerprint():
    """GeoLayer 표의 지문 — 쿼리 하나(집계). 다른 워커가 레이어를 저장·삭제·켜고 끈 것을 알아챈다.

    GeoSetting 지문은 `config['layers']` 의 재료인 GeoLayer 를 보지 못해, 다른 워커가
    저장한 레이어 옵션이 TTL(300 s) 동안 안 보였다. (개수, 최신 updated_at, 켜진 수) 로
    추가·삭제·수정·토글을 잡는다. updated_at 은 ORM 갱신에서만 바뀐다 — 원시 SQL 갱신은
    못 잡는다(그때는 TTL 이 받친다). 실패하면 빈 문자열(= 지문 없음, TTL 만 믿는다).
    """
    try:
        row = db.session.query(
            db.func.count(GeoLayer.id),
            db.func.max(GeoLayer.updated_at),
            db.func.sum(db.case((GeoLayer.is_activated.is_(True), 1), else_=0)),
        ).one()
        return '|layers:%s:%s:%s' % tuple(row)
    except Exception:
        return ''


def get_geo_config(with_secrets=False):
    """
    Returns the consolidated Geo configuration for the frontend.
    Includes:
    1. Global Settings (GeoSetting)
    2. Active Layers (GeoLayer)

    ⚠ **기본값은 키가 빠진 사본이다.** 이 함수의 결과는 `layout.html` 이
    `window.AOT_GEO_CONFIG` 로 **모든 페이지**에 심는 값이라, 여기에 키가 들어
    있으면 지도를 쓰지도 않는 화면까지 저장된 지도 키 전량이 평문으로 나간다
    (2026-09-08 실측: 대시보드 HTML 에 google_maps·kma·maptiler·owm·vworld
    다섯 종이, 지도 위젯 수만큼 네 벌). 같은 컨텍스트의 `api_keys` 픽커는 이미
    `edit_settings` 로 막혀 있는데 이쪽만 열려 있었다.

    `with_secrets=True` 는 **서버 안에서 키가 실제로 필요한 호출자 전용**이다
    (레이어를 실제로 켜 주는 위젯 렌더, `/api/geo/layer_secrets`). 브라우저로
    내려가는 값에는 쓰지 않는다.
    """
    global _GEO_CONFIG_CACHE_MAP

    # [Fix] Locale-aware caching to support dynamic legends in different languages
    try:
        current_locale = str(get_locale())
    except Exception:
        current_locale = 'en'

    now = time.time()

    # 캐시 축이 로케일 + 비밀 포함 여부 둘이다. 한 축으로만 캐시하면 먼저 온
    # 요청의 성격이 그대로 굳어 다음 요청에 새어 나간다.
    cache_key = (current_locale, bool(with_secrets))

    # populate_existing(): bypass the SQLAlchemy identity-map cache and re-read
    # the row from the DB. A worker thread's scoped session can hold a STALE
    # GeoSetting object (theme_config from before another session committed a
    # change); returning that stale object here would cache it (TTL) and serve
    # old device/theme colors intermittently for a long time.
    #
    # 이 읽기는 캐시 적중 여부와 무관하게 매번 한다(행 하나, 가볍다). 캐시된
    # 설정이 이 지문과 다르면 — 앱 밖에서 DB 를 고쳤거나 다른 프로세스가
    # 저장한 경우 — invalidate 가 불리지 않았어도 버린다. TTL 만 믿으면 그
    # 변경이 웹 프로세스를 재시작할 때까지(최대 TTL) 안 보인다.
    # 세대는 DB 를 읽기 **전에** 잡는다 — 읽은 뒤 저장+invalidate 가 끼어들면
    # 옛 스냅샷이 새 캐시로 되살아난다(아래 기록 조건이 이를 막는다).
    with _GEO_CACHE_LOCK:
        gen_at_read = _GEO_CACHE_GEN

    settings = GeoSetting.query.populate_existing().first()
    fingerprint = (_geo_setting_fingerprint(settings), _geo_layer_fingerprint())

    with _GEO_CACHE_LOCK:
        if cache_key in _GEO_CONFIG_CACHE_MAP:
            ts, cached_config, cached_fp = _GEO_CONFIG_CACHE_MAP[cache_key]
            if (now - ts) < _CACHE_TTL and cached_fp == fingerprint:
                return cached_config

    if settings:
        logger.debug(f"[Geo Config Debug] Loaded Theme Config from DB (Locale: {current_locale}): {settings.theme_config}")

    if not settings:
        settings = GeoSetting()
        settings.save()

    config = settings.state_dict()

    # [New] Expose Search Provider
    config['search_provider'] = config.get('providers', {}).get('search_provider')

    # Add Active Layers — 비밀 포함 판을 **한 번만** 계산하고, 키 없는 판은 거기서 파생한다.
    # (예전에는 (locale, with_secrets) 키 두 벌이 활성 레이어 목록을 각각 계산해 InputModule 을
    # 두 번씩 만들었다.) 파생은 깊은 복사본에 기존 마스킹 두 단계를 그대로 적용한다 —
    # 키가 빠지는 길은 하나(`proxy_overlay_tile_urls` → `strip_geo_config_secrets`)다.
    config['layers'], config['terrain'] = split_terrain_layer(
        get_active_geo_layers(config.get('keys', {})))
    secret_config = config

    public_config = copy.deepcopy(secret_config)
    # 순서가 중요하다 — 키가 붙은 오버레이를 먼저 프록시 URL 로 바꾸고,
    # 그다음 남은 키를 지운다.
    public_config['layers'] = proxy_overlay_tile_urls(public_config.get('layers'))
    public_config = strip_geo_config_secrets(public_config, keep=first_vector_base_keeper())

    # Update cache for current locale — but only if no invalidation happened
    # while we were reading the DB. Otherwise this snapshot may be stale (a save
    # committed + cleared the cache mid-read) and must not be written back.
    with _GEO_CACHE_LOCK:
        if _GEO_CACHE_GEN == gen_at_read:
            _GEO_CONFIG_CACHE_MAP[(current_locale, True)] = (now, secret_config, fingerprint)
            _GEO_CONFIG_CACHE_MAP[(current_locale, False)] = (now, public_config, fingerprint)

    config = secret_config if with_secrets else public_config
    return config


# ------------------------------------------------------------------------------
# API key masking
#
# 지도 레이어의 키는 세 자리에 동시에 들어간다 — `api_key` 필드, 완성된 `url`,
# 그리고 `options` 안의 사용자 지정 값(`api_key` · `key` · MapTiler `style` 등,
# 실측 32건). 한 자리만 지우면 나머지로 그대로 새 나가므로 세 곳을 함께 지운다.
#
# 지운 자리에는 `{api_key}` 플레이스홀더를 남긴다. 클라이언트(`aot-map-loader`,
# `aot-vector-layer-manager`)가 이미 이 토큰을 치환하는 코드를 갖고 있어서,
# 나중에 값만 채워 주면 그대로 동작한다 — 그 값을 필요할 때만 받아오는 통로가
# `/api/geo/layer_secrets` 다.
# ------------------------------------------------------------------------------
KEY_PLACEHOLDER = '{api_key}'


def is_vector_base_layer(layer):
    """벡터 베이스 레이어인가."""
    return isinstance(layer, dict) and layer.get('type') == 'vector'


def first_vector_base_keeper():
    """**첫 벡터 레이어 하나만** 키를 남기는 판정기(상태를 가진다).

    지도를 그리는 화면들이 예외 없이 `filter(type === 'vector')` 의 **첫 항목**을
    베이스 스타일로 쓴다 — 지도 위젯 · geo/design · 일지 지도 · 지도 모달 ·
    입력 미리보기가 전부 같은 한 줄이다. 그 URL 이 비면 지도가 아예 뜨지 않으니
    그 하나만 남기고, 나머지 벡터 채널과 래스터·오버레이는 켜는 순간
    `/api/geo/layer_secrets` 로 받아 간다.

    벡터 레이어 전부를 남겼더니 같은 MapTiler 키가 페이지에 수백 번 실렸다
    (레이어 6종 × 위젯 4개 × 필드 여러 개). 쓰는 것은 언제나 하나다.
    """
    state = {'used': False}

    def keep(layer):
        if state['used'] or not is_vector_base_layer(layer):
            return False
        state['used'] = True
        return True

    return keep


def _secret_values(layer, api_keys):
    """이 레이어에서 지워야 할 실제 키 문자열들."""
    vals = set()
    for v in (api_keys or {}).values():
        if isinstance(v, str) and len(v) >= 8:
            vals.add(v)
    lk = layer.get('api_key')
    if isinstance(lk, str) and len(lk) >= 8:
        vals.add(lk)
    return vals


def _scrub(text, secrets):
    """키를 `{api_key}` 로 바꾼다 — 나중에 값만 채우면 되는 자리로 남긴다."""
    for s in secrets:
        if s and s in text:
            text = text.replace(s, KEY_PLACEHOLDER)
    return text


def _erase(text, secrets):
    """키를 흔적 없이 지운다 — 다시 채울 필요가 없는 자리(프록시 경유)."""
    for s in secrets:
        if s and s in text:
            text = text.replace(s, '')
    return text


def mask_layer_secrets(layers, api_keys=None, keep=None):
    """레이어 목록의 사본을 돌려준다 — `keep` 이 참을 주는 레이어만 키를 남긴다.

    @param layers    get_active_geo_layers() 결과
    @param api_keys  전역 키 맵(GeoSetting.keys). 레이어에 직접 박히지 않고
                     URL 에만 남은 값까지 지우기 위해 함께 받는다.
    @param keep      layer dict -> bool. 생략하면 전부 마스킹.
    """
    masked = []
    for layer in (layers or []):
        if keep is not None and keep(layer):
            masked.append(layer)
            continue

        secrets = _secret_values(layer, api_keys)
        item = dict(layer)
        if item.get('api_key'):
            item['api_key'] = ''
        if secrets:
            if isinstance(item.get('url'), str):
                item['url'] = _scrub(item['url'], secrets)
            opts = item.get('options')
            if isinstance(opts, dict):
                new_opts = {}
                for k, v in opts.items():
                    new_opts[k] = _scrub(v, secrets) if isinstance(v, str) else v
                item['options'] = new_opts
        masked.append(item)
    return masked


def strip_geo_config_secrets(config, keep=None):
    """`keys` 를 떼고 레이어를 마스킹한 geo_config 사본."""
    if not isinstance(config, dict):
        return config
    api_keys = config.get('keys') or {}
    public = dict(config)
    public['keys'] = {}
    public['layers'] = mask_layer_secrets(config.get('layers'), api_keys, keep=keep)
    if config.get('terrain'):
        public['terrain'] = mask_layer_secrets([config['terrain']], api_keys)[0]
    return public


def split_terrain_layer(layers):
    """레이어 목록에서 DEM 입력을 떼어 `(나머지, 쓸 DEM)` 으로 돌려준다.

    DEM 은 보이는 지도가 아니라 지형의 재료라서 레이어 패널·바탕 후보에 끼면 안 된다.
    여럿이 켜져 있으면 레이어 페이지 순서(`position_y`, 같으면 목록 순서)의 첫 항목을 쓴다.
    """
    rest, dems = [], []
    for layer in (layers or []):
        (dems if layer.get('type') == 'raster-dem' else rest).append(layer)
    if not dems:
        return rest, None

    def _order(layer):
        pos = (layer.get('options') or {}).get('position_y')
        return pos if isinstance(pos, (int, float)) and not isinstance(pos, bool) else float('inf')

    return rest, min(dems, key=_order)


def proxy_overlay_tile_urls(layers):
    """키가 필요한 **오버레이** XYZ 레이어의 타일 URL 을 서버 프록시로 바꾼다.

    이런 오버레이(OpenWeatherMap 등)는 타일 URL 자체에 키를 붙여야 해서, 켜는
    순간 키가 브라우저 URL 에 실린다. `/api/geo/tile/<id>/{z}/{x}/{y}` 를 거치면
    브라우저는 키를 모른 채 타일만 받는다.

    **베이스맵은 건드리지 않는다.** 화면 하나를 채우는 데 수십 장이 오가는데
    그것을 전부 앱 서버로 돌리면 워커가 타일에 묶여 대시보드의 다른 요청이
    밀린다(사용자 결정, 2026-09-08). 베이스는 브라우저가 그대로 직접 받는다.
    """
    out = []
    for layer in (layers or []):
        url = layer.get('url') or ''
        is_base = (layer.get('is_base') is True) or (layer.get('role') == 'base')
        needs_proxy = (
            not is_base
            and layer.get('type') in ('xyz', None, '')
            and layer.get('api_key')
            and '{z}' in url and '{x}' in url
        )
        if not needs_proxy:
            out.append(layer)
            continue
        item = dict(layer)
        item['url'] = '/api/geo/tile/{}/{{z}}/{{x}}/{{y}}'.format(layer.get('id'))
        item['api_key'] = ''
        opts = item.get('options')
        if isinstance(opts, dict):
            # 여기서는 `{api_key}` 자리표시자를 **남기지 않는다**. 남기면
            # AoTGeoSecrets.needs() 가 "아직 키를 못 받았다"고 보고 원본 URL 을
            # 받아와 방금 만든 프록시 URL 을 덮어쓴다(실측: OWM 타일이 다시
            # 키를 달고 상류로 나갔다). 프록시 경유 레이어는 키가 필요 없다.
            secrets = _secret_values(layer, None)
            item['options'] = {
                k: (_erase(v, secrets) if isinstance(v, str) else v)
                for k, v in opts.items()
            }
        out.append(item)
    return out


def resolve_layer_upstream_url(layer_id):
    """레이어의 **상류** 타일 URL(키 포함). 타일 프록시 라우트 전용.

    `resolve_layer_secrets` 는 프록시 대상 레이어에 프록시 URL 을 돌려주므로,
    프록시가 그것을 쓰면 자기 자신을 부르는 고리가 된다. 여기서는 마스킹도
    프록시 치환도 하지 않은 원본을 준다 — 응답에 실어 보내면 안 된다.
    """
    if not layer_id:
        return ''
    target = str(layer_id)
    for layer in get_geo_config(with_secrets=True).get('layers', []):
        if str(layer.get('id') or '') == target:
            return layer.get('url') or ''
    return ''


def global_map_key(name):
    """지도 키 하나를 찾는다 — **서버 안에서만 쓴다.**

    프록시 라우트가 상류로 보낼 키를 찾는 용도다. 이 값이 응답에 실려 나가면
    안 된다(그래서 get_geo_config 는 기본적으로 keys 를 비운다).

    `GeoSetting.keys` 만 보면 안 된다 — 실 운영 DB 에서 그 칸은 비어 있고
    키는 레이어별 `options` 에 들어 있는 경우가 많다(김제 로컬이 그렇다).
    `get_active_geo_layers` 가 레이어를 훑어 채워 놓은 합본을 쓴다.
    """
    settings = GeoSetting.query.first()
    if settings and settings.keys:
        try:
            found = (json.loads(settings.keys) or {}).get(name, '') or ''
            if found:
                return found
        except Exception:
            pass
    try:
        return (get_geo_config(with_secrets=True).get('keys') or {}).get(name, '') or ''
    except Exception:
        return ''


def resolve_layer_secrets(layer_ids):
    """`{layer_id: {url, api_key, options}}` — 요청한 레이어의 키를 채워 돌려준다.

    화면이 레이어를 **실제로 켤 때** 그 레이어의 것만 받아 가는 통로다. 호출자는
    권한을 반드시 확인한다(`/api/geo/layer_secrets`).
    """
    wanted = {str(i) for i in (layer_ids or []) if i}
    if not wanted:
        return {}
    out = {}
    # 프록시를 거치는 오버레이는 여기서도 프록시 URL 을 준다 — 이 통로로 원본을
    # 흘리면 프록시로 바꿔 둔 의미가 없어진다.
    config = get_geo_config(with_secrets=True)
    resolved = proxy_overlay_tile_urls(config.get('layers', []))
    if config.get('terrain'):
        resolved = resolved + [config['terrain']]
    for layer in resolved:
        lid = str(layer.get('id') or '')
        if lid in wanted:
            out[lid] = {
                'url': layer.get('url', ''),
                'api_key': layer.get('api_key', ''),
                'options': layer.get('options', {}),
            }
    return out

# ------------------------------------------------------------------------------
# Geo Data Helpers
# ------------------------------------------------------------------------------
def get_active_geo_layers(api_keys=None, layer_ids=None):
    """
    Returns a list of configured, active map layers.
    Merges:
    - Legacy Providers (MAP_PROVIDERS): If enabled in Settings
    - GeoLayer (DB): User settings (enabled, custom name/options)
    - GIS Input Definitions (Static): Default URLs, attributes
    - API Keys (GeoSetting): Global keys

    ``layer_ids`` 를 주면 켜짐 여부와 무관하게 그 레이어만 같은 방식으로 풀어 돌려준다(꺼진 DEM 입력을 켜기 전에
    미리 비교할 때 쓴다 — 물 회로 지형 바꾸기). 생략하면 켜진 레이어 전부(예전과 같다).
    """
    settings = GeoSetting.query.first()
    if not settings:
         settings = GeoSetting() # Should be saved?
    
    # Reload keys if not provided
    if api_keys is None:
         try:
             api_keys = json.loads(settings.keys) if settings.keys else {}
         except Exception:
             api_keys = {}

    # Load Enabled Providers (Legacy)
    try:
        enabled_providers = json.loads(settings.providers) if settings.providers else {}
    except Exception:
        enabled_providers = {}

    layers_data = []

    # Legacy Providers (Removed)
    
    # 2. Geo Layers (DB)
    if layer_ids is None:
        active_layers = GeoLayer.query.filter_by(is_activated=True).all()
    else:
        active_layers = GeoLayer.query.filter(GeoLayer.unique_id.in_(list(layer_ids))).all() if layer_ids else []
    dict_inputs = parse_input_information()
    
    # [New] Build a complete API Key map by scanning all layers
    # This allows layers with missing keys to inherit from those that have them.
    for each_layer in active_layers:
        layer_def_temp = dict_inputs.get(each_layer.type, {})
        if 'key_field' in layer_def_temp:
            kf_temp = layer_def_temp['key_field']
            gkf_temp = layer_def_temp.get('global_key_field', kf_temp)
            if gkf_temp not in api_keys:
                try:
                    c_opts_temp = json.loads(each_layer.options) if each_layer.options else {}
                    if c_opts_temp.get(kf_temp):
                        api_keys[gkf_temp] = c_opts_temp.get(kf_temp)
                except Exception:
                    pass
    
    # 호출 하나에 한 번 — 레이어 루프 안에서 만들면 매번 비어 적중하지 않는다.
    # 키가 `유형_레이어id` 라 레이어끼리 섞이지 않는다.
    _module_cache = {}
    for layer in active_layers:
        layer_def = dict_inputs.get(layer.type, {})
        
        # Merge custom options
        try:
            custom_opts = json.loads(layer.options) if layer.options else {}
        except Exception:
            custom_opts = {}

        # Determine Protocol Type (xyz vs wms)
        protocol_type = layer_def.get('layer_type', 'xyz')
        if 'layer_role' in custom_opts:
            layer_role = custom_opts['layer_role']
        else:
            layer_role = layer_def.get('layer_role', 'base')

        # Base info template
        base_layer_data = {
            'id': layer.unique_id,
            'name': layer.name,
            'type': protocol_type, # 'xyz', 'wms', 'geojson', 'vector', or 'none' (data-only)
            'z_index': 0,
            # [Fix] Overlays OFF by default, Base OFF by default (prevent auto-loading multiple).
            # Frontend Logic (AoTMapLoader) will fallback to first available or use 'visible' option.
            'is_active': False,
            'role': layer_role,
            'provider': layer.type,   # 입력 모듈 이름 — 프런트 분류기(ambient)의 제공자 기본값용
            'refresh_interval': 0,
        }
        # Populate Default Options if missing
        if 'custom_options' in layer_def:
            for opt_def in layer_def['custom_options']:
                opt_id = opt_def.get('id')
                if opt_id and opt_id not in custom_opts:
                    if 'default' in opt_def:
                        custom_opts[opt_id] = opt_def['default']
                        
        def _get_input_instance(l_type, l_obj, l_opts):
            cache_key = f"{l_type}_{l_obj.unique_id}"
            if cache_key in _module_cache:
                return _module_cache[cache_key]
            
            try:
                if 'file_path' in layer_def:
                    mod, status = load_module_from_file(layer_def['file_path'], 'inputs')
                    if mod and hasattr(mod, 'InputModule'):
                        mock_dev = MockInputDev(l_obj)
                        inst = mod.InputModule(mock_dev)
                        
                        # Inject options (Ensure API Key present)
                        l_inst_opts = l_opts.copy()
                        if 'key_field' in layer_def:
                            kf = layer_def['key_field']
                            gkf = layer_def.get('global_key_field', kf)
                            if kf not in l_inst_opts and api_keys.get(gkf):
                                l_inst_opts[kf] = api_keys.get(gkf)
                        
                        inst.custom_options = l_inst_opts
                        
                        # Monkey patch
                        def mock_get_option(opt, default=None):
                            return inst.custom_options.get(opt, default)
                        inst.get_custom_option = mock_get_option
                        
                        _module_cache[cache_key] = inst
                        return inst
            except Exception:
                pass
            return None

        # URL Logic
        layer_url = layer_def.get('default_url', '')
        
        # [Fix] Dynamic URL Resolution via InputModule
        inst = _get_input_instance(layer.type, layer, custom_opts)
        if inst:
            layer_url = inst.get_url()
            # If get_url returns None or empty, fallback? 
            # Usually it returns default_url if logic falls through.

        # User Override takes precedence (if explicitly set in form, which saves to 'url' option?)
        # Actually 'url' in custom_options usually comes from Generic WMS overrides.
        if 'url' in custom_opts and custom_opts['url']:
            layer_url = custom_opts['url']
            
        base_layer_data['url'] = layer_url

        # DEM 입력: raster-dem 소스 사양을 함께 싣는다(base_input_dem.py).
        if inst and hasattr(inst, 'get_terrain_config'):
            base_layer_data['terrain'] = inst.get_terrain_config()

        # Merge Leaflet Options (Technical Overrides like maxNativeZoom)
        if 'leaflet_options' in layer_def:
            l_opts_def = layer_def['leaflet_options']
            for k, v in l_opts_def.items():
                # Only set if not overridden by user custom options
                if k not in custom_opts:
                    custom_opts[k] = v
            
        # Attribution
        if 'attribution' in layer_def:
            base_layer_data['attribution'] = layer_def['attribution']
        elif base_layer_data.get('terrain', {}).get('attribution'):
            base_layer_data['attribution'] = base_layer_data['terrain']['attribution']
            
        # Keys
        if 'key_field' in layer_def:
            kf = layer_def['key_field']
            gkf = layer_def.get('global_key_field', kf)
            key_val = api_keys.get(gkf, '')
            base_layer_data['api_key'] = key_val

        # refresh_interval from InputModule instance (e.g. gis_openweather sets 600s)
        if inst and hasattr(inst, 'refresh_interval') and inst.refresh_interval:
            base_layer_data['refresh_interval'] = int(inst.refresh_interval)

        # 시간을 지원하는 레이어(과거·예보 프레임) — 지도 위젯 시간 슬라이더와 기상 분류기가 읽는다.
        # 프레임 목록 자체는 /api/geo/layer_time/<id> 가 모듈의 표준 메서드로 내보낸다.
        te = getattr(inst, 'time_enabled', None) if inst else None
        base_layer_data['time_enabled'] = bool(layer_def.get('time_enabled') if te is None else te)

        # [New] Legend Support (Dynamic)
        # Attempt to load dynamic legend from InputModule first
        if inst:
            try:
                dynamic_legend = inst.get_legend()
                if dynamic_legend:
                    base_layer_data['legend'] = dynamic_legend
            except Exception as e:
                logger.error(f"Error loading dynamic legend for {layer.type}: {e}")

        # Fallback to static legend config if dynamic failed or returned None
        if 'legend' not in base_layer_data and 'legend' in layer_def:
            base_layer_data['legend'] = layer_def['legend']

        # Logic for Channel Architecture (Multi-Layer)
        variations = []
        is_exploded = False
        
        if 'custom_options' in layer_def:
            for opt_def in layer_def['custom_options']:
                # New Channel Logic
                if opt_def.get('type') == 'channel_selector':
                    is_exploded = True
                    opt_id = opt_def['id']
                    
                    # 1. Get Active Channels (List of IDs)
                    raw_val = custom_opts.get(opt_id)
                    
                    # Normalized active IDs list
                    active_ids = []
                    
                    if raw_val is None:
                        # Use default if not saved yet
                        active_ids = opt_def.get('default', [])
                    elif isinstance(raw_val, list):
                        active_ids = raw_val
                    else:
                        # Handle single value edge case
                        active_ids = [raw_val]
                        
                    # Normalize comparison (backend keys are ints usually, json is strs)
                    active_ids_str = [str(x) for x in active_ids]
                    
                    # 2. Iterate Channel Definition
                    channel_def = opt_def.get('channel_def', {})
                    
                    for ch_id, ch_info in channel_def.items():
                        if str(ch_id) in active_ids_str:
                             # Check for Custom Channel Name
                             ch_name_key = f"channel_name_{ch_id}"
                             ch_display_name = custom_opts.get(ch_name_key) or ch_info['name']
                             
                             variations.append({
                                'opt_id': opt_id, 
                                'channel_id': ch_id,
                                'suffix_id': f"_{ch_id}",
                                'suffix_name': f" {ch_display_name}",
                                'suffix_id': f"_{ch_id}",
                                'suffix_name': f" {ch_display_name}",
                                'extra_options': ch_info.get('options', {}),
                                'visible': custom_opts.get(f'channel_visible_{ch_id}', False)
                             })
                    break # Support only one channel selector per Input (primary)
                
                # Legacy Explosion Fallback (if kept for backward compat? No, removing)
                elif opt_def.get('multiple'):
                    # (Removed previous logic to enforce Channel architecture)
                    pass
        
        if not is_exploded:
            # Single Layer Case
            l_data = base_layer_data.copy()
            l_data['base_id'] = base_layer_data['id'] # [Fix] Propagate DB ID
            l_opts = custom_opts.copy() # Use a copy to avoid mutation issues
            
            # [Fix] Recalculate Dynamic Options for Single Layer (e.g. dynamic date)
            if inst and hasattr(inst, 'get_leaflet_options'):
                try:
                    dyn_l_opts = inst.get_leaflet_options()
                    l_opts.update(dyn_l_opts)
                except Exception as e:
                    logger.error(f"Error resolving dynamic options for single layer {layer.name}: {e}")

            l_data['options'] = l_opts
            # Replace {time} placeholder in URL with the backend-computed date value
            # so MapLibre receives a fully-resolved URL (it does not understand {time}).
            if '{time}' in l_data.get('url', ''):
                time_val = l_opts.get('time', 'default')
                if time_val and time_val != 'default':
                    l_data['url'] = l_data['url'].replace('{time}', str(time_val))
            l_data['visible'] = custom_opts.get('layer_visible')
            l_data['channel_visible'] = custom_opts.get('layer_visible') # Single layer uses layer_visible
            layers_data.append(l_data)
        else:
            # Exploded Case
            for var in variations:
                l_data = base_layer_data.copy()
                l_opts = custom_opts.copy() # Shallow copy is fine for dict of strings
                
                # Merge Channel options (e.g. style='light_all')
                if 'extra_options' in var:
                    l_opts.update(var['extra_options'])
                    
                # Support Legacy Value Override if existing
                if 'value' in var:
                    l_opts[var['opt_id']] = var['value']
                    
                l_data['options'] = l_opts
                
                # [Fix] Recalculate Dynamic URL & Options for this specific Variation (Channel)
                # Re-instantiating with channel options is necessary if logic depends on channel
                # But we can still optimize load_module_from_file via a module level cache or by re-using mod.
                try:
                    # For channels, we need a fresh instance with the channel-specific options
                    inst_v = _get_input_instance(layer.type, layer, l_opts)
                    if inst_v:
                        # Ensure the channel selection is set in the instance
                        inst_v.custom_options[var['opt_id']] = [var['channel_id']]
                        
                        # 1. Dynamic URL
                        specific_url = inst_v.get_url()
                        if specific_url:
                            l_data['url'] = specific_url
                            
                        # 2. Dynamic Leaflet Options
                        if hasattr(inst_v, 'get_leaflet_options'):
                            dyn_l_opts = inst_v.get_leaflet_options()
                            l_opts.update(dyn_l_opts)
                except Exception as e:
                     logger.error(f"Error resolving exploded URL/Options for {layer.name} Ch {var['channel_id']}: {e}")

                # [Fix] Role Override from Channel Definition
                if 'extra_options' in var and 'role' in var['extra_options']:
                    l_data['role'] = var['extra_options']['role']

                # [Fix] Type/Protocol Override from Channel Definition (Critical for Unified Modules)
                if 'extra_options' in var and 'type' in var['extra_options']:
                    l_data['type'] = var['extra_options']['type']
                
                # [Fix] Reload Dynamic Legend for Specific Channel
                # OpenWeatherMap (and others) need 'active_channels' to contain only the specific channel ID
                # to return the correct legend for this exploded layer.
                try:
                    if 'file_path' in layer_def: # Always check for dynamic legend if module path exists
                        mod, status = load_module_from_file(layer_def['file_path'], 'inputs')
                        if mod and hasattr(mod, 'InputModule'):
                            mock_dev = MockInputDev(layer)
                            inst = mod.InputModule(mock_dev)
                            
                            # Inject specific channel config (Ensure API Key present)
                            l_var_leg_opts = l_opts.copy() # l_opts already includes channel-specific overrides
                            if 'key_field' in layer_def:
                                kf = layer_def['key_field']
                                gkf = layer_def.get('global_key_field', kf)
                                if kf not in l_var_leg_opts and api_keys.get(gkf):
                                    l_var_leg_opts[kf] = api_keys.get(gkf)

                            # Force the active channel to be the single one for this variation
                            # 'opt_id' is usually 'active_channels'
                            l_var_leg_opts[var['opt_id']] = [var['channel_id']]
                            
                            inst.custom_options = l_var_leg_opts
                            
                            # [Fix] Monkey-patch get_custom_option to read from injected dict instead of DB
                            # The default behavior queries the DB using unique_id, ignoring our per-channel overrides.
                            def mock_get_option(opt, default=None):
                                return inst.custom_options.get(opt, default)
                            inst.get_custom_option = mock_get_option

                            specific_legend = inst.get_legend()
                            logger.debug(f"[LegendDebug] {l_data['name']} (Ch:{var['channel_id']}) Legend: {specific_legend}")

                            if specific_legend:
                                l_data['legend'] = specific_legend
                except Exception as e:
                    logger.error(f"Error loading exploded legend: {e}")
                    pass
                
                # Replace {time} placeholder with backend-computed date (MapLibre can't substitute it)
                if '{time}' in l_data.get('url', ''):
                    time_val = l_opts.get('time', 'default')
                    if time_val and time_val != 'default':
                        l_data['url'] = l_data['url'].replace('{time}', str(time_val))

                # Modify ID and Name
                l_data['id'] = f"{l_data['id']}{var['suffix_id']}"
                l_data['name'] = f"{l_data['name']}{var['suffix_name']}"
                # [Fix] Propagate DB ID and Channel ID
                l_data['base_id'] = base_layer_data['id']
                l_data['channel_id'] = var['channel_id']
                
                # Visibility (User Preference)
                # Default to False for Overlays as requested, True for Base?
                # Actually, pass the Raw value. If None, we handle default in Frontend.
                l_data['visible'] = var.get('visible') 
                l_data['channel_visible'] = var.get('visible') 
                
                layers_data.append(l_data)
        
    return layers_data
        
    # Also add "Default" OpenStreetMap if no layers?
    # Or if 'osm' is in providers?
    # For now, rely on GeoLayer.
    
    return config

# ------------------------------------------------------------------------------
# Geo Layer CRUD
# ------------------------------------------------------------------------------
# @manual geo/layers#how-to-register-a-layer
def geo_layer_add(form):
    messages = { "success": [], "info": [], "warning": [], "error": [] }
    
    try:
        layer_type = form.input_type.data
        dict_inputs = parse_input_information()
        
        if layer_type not in dict_inputs:
             messages["error"].append(f"Geo Layer type not found: {layer_type}")
             return messages
             
        new_layer = GeoLayer()
        new_layer.type = layer_type
        new_layer.unique_id = set_uuid()
        
        # Name
        if 'input_name' in dict_inputs[layer_type]:
            new_layer.name = str(dict_inputs[layer_type]['input_name'])
        else:
            new_layer.name = layer_type
            
        # Default to Deactivated (As per user request)
        new_layer.is_activated = False
            
        # Options
        messages["error"], options = custom_options_return_json(
            messages["error"], dict_inputs, device=layer_type, use_defaults=True)
            
        # [New] Auto-Calc Position Y (Append to Bottom)
        try:
            # 1. Get all existing layers to find max y
            existing_layers = GeoLayer.query.all()
            max_y = -1
            
            for l in existing_layers:
                try:
                    l_opts = json.loads(l.options) if l.options else {}
                    # GridStack y is int
                    y = int(l_opts.get('position_y', 0))
                    if y > max_y:
                        max_y = y
                except Exception:
                    pass
            
            # 2. Update new options with max_y + 1
            # We need to load the just-generated options string back to dict
            opts_dict = json.loads(options) if options else {}
            opts_dict['position_y'] = max_y + 1
            options = json.dumps(opts_dict)
            
        except Exception as e:
            logger.error(f"Error calculating auto-position for new layer: {e}")
            # Fallback will rely on default (0 or undefined)
            pass

        new_layer.options = options
        
        if not messages["error"]:
            new_layer.save()
            invalidate_geo_config_cache()
            messages["success"].append(f"Added Map Layer: {new_layer.name}")
            
    except Exception as e:
        logger.exception("geo_layer_add")
        messages["error"].append(str(e))
        
    return messages

# @manual geo/layers#how-to-register-a-layer
def geo_layer_mod(form, request_form):
    messages = { "success": [], "info": [], "warning": [], "error": [] }
    
    try:
        layer_id = form.input_id.data
        layer = GeoLayer.query.filter_by(unique_id=layer_id).first()
        
        if not layer:
            messages["error"].append("Layer not found")
            return messages
            
        if form.name.data:
            layer.name = form.name.data
            
        # Options
        try:
            curr_opts = json.loads(layer.options)
        except Exception:
            curr_opts = {}
            
        dict_inputs = parse_input_information()
        messages["error"], new_opts = custom_options_return_json(
            messages["error"], 
            dict_inputs, 
            request_form=request_form,
            mod_dev=None, # Not passing Input model
            device=layer.type,
            custom_options=curr_opts
        )

        
        # [Fix] Manually save channel names (dynamic fields not in INPUT_INFORMATION)
        # Parse return string to dict first
        try:
             new_opts_dict = json.loads(new_opts)
        except Exception:
             new_opts_dict = {}

        for key in request_form:
            if key.startswith('channel_name_') or key.startswith('channel_visible_') or key == 'layer_visible':
                new_opts_dict[key] = request_form[key]
            # [Image overlay] These are 'hidden' custom_options that
            # custom_options_return_json does not parse, so the generic Save
            # would otherwise drop a freshly-dragged placement. Carry them over
            # from the form's hidden inputs (only when present/non-empty).
            elif key in ('image_url', 'coordinates', 'opacity', 'meta', 'lock_aspect'):
                val = request_form.get(key)
                if val not in (None, ''):
                    new_opts_dict[key] = val
            # [3D model] Same reason: the placement lives in hidden inputs.
            # Numbers are range-checked; an invalid one keeps the stored value.
            elif layer.type == 'gis_model_3d' and key in (
                    'model_url', 'origin_lat', 'origin_lon', 'heading', 'altitude', 'scale',
                    'hide_under_facility'):
                val = request_form.get(key)
                if val in (None, ''):
                    continue
                if key == 'hide_under_facility':
                    from aot.inputs_gis.gis_model_3d import parse_hide_under_facility
                    new_opts_dict[key] = 'true' if parse_hide_under_facility(val) else 'false'
                elif key == 'model_url':
                    # Only the upload route sets the file; never take a URL from the form.
                    if curr_opts.get('model_url'):
                        new_opts_dict[key] = curr_opts['model_url']
                else:
                    from aot.inputs_gis.gis_model_3d import parse_placement_value
                    num = parse_placement_value(key, val)
                    if num is not None:
                        new_opts_dict[key] = repr(num)
                    elif key in curr_opts:
                        new_opts_dict[key] = curr_opts[key]

        layer.options = json.dumps(new_opts_dict)
        
        if not messages["error"]:
            layer.save()
            invalidate_geo_config_cache()
            messages["success"].append(f"Modified Map Layer: {layer.name}")
            messages["name"] = layer.name

    except Exception as e:
        logger.exception("geo_layer_mod")
        messages["error"].append(str(e))
        
    return messages

def _discard_model_build(layer_id):
    """Photos and build files of a deleted 3D model layer."""
    try:
        from aot.utils.site_model import jobs, remote
        job = jobs.read_job(layer_id) if jobs.paths.valid_layer_id(layer_id) else None
        jobs.discard(layer_id)
        if job and job.get('state') in jobs.LIVE_STATES:
            remote.cancel_remote(job)
    except Exception:
        logger.exception("could not remove the model build files of %s", layer_id)


def _discard_model_file(model_url):
    """The model file (upload or photo build) of a deleted 3D model layer."""
    try:
        from aot.aot_flask.routes_geo_layer import model3d_remove_file
        model3d_remove_file(model_url)
    except Exception:
        logger.exception("could not remove the model file of a deleted layer")


def geo_layer_del(layer_id):
    messages = { "success": [], "info": [], "warning": [], "error": [] }
    try:
        layer = GeoLayer.query.filter_by(unique_id=layer_id).first()
        if layer:
            layer_type = layer.type
            model_url = None
            if layer_type == 'gis_model_3d':
                try:
                    model_url = (json.loads(layer.options or '{}') or {}).get('model_url')
                except ValueError:
                    pass
            db.session.delete(layer)
            db.session.commit()
            invalidate_geo_config_cache()
            if layer_type == 'gis_model_3d':
                _discard_model_build(layer_id)
                _discard_model_file(model_url)
            messages["success"].append("Deleted Map Layer")
    except Exception as e:
        logger.exception("geo_layer_del")
        messages["error"].append(str(e))
    return messages

# @manual geo/layers#how-to-register-a-layer, geo/layers#layer-order-and-visibility
def geo_layer_activate(layer_id, active=True):
    messages = { "success": [], "info": [], "warning": [], "error": [] }
    try:
        layer = GeoLayer.query.filter_by(unique_id=layer_id).first()
        if layer:
            layer.is_activated = active
            db.session.commit()
            invalidate_geo_config_cache()
            action = "Activated" if active else "Deactivated"
            messages["success"].append(f"{action} Map Layer: {layer.name}")
        else:
             messages["error"].append("Layer not found")
    except Exception as e:
        logger.exception("geo_layer_activate")
        messages["error"].append(str(e))
    return messages

# ------------------------------------------------------------------------------
# Device Collection & Helpers (Shared between Widget and API)
# ------------------------------------------------------------------------------
# @manual geo/map-widget#device-markers, geo/map-widget#device-filter
def collect_devices(device_ids, include_all, default_color='blue', map_uuid=None):
    """Return a list of device dicts with coordinates and status info.

    [Behavior] `device_ids`, when non-empty, is an EXCLUDE list, not an include
    list: every device placed on the map is always fetched, and entries whose
    entry-level id (base unique_id, or 'unique_id::channel' for non-zero output
    channels) appears in `device_ids` are dropped from the result afterward.
    This matches the AoT_map widget's "Device Filter" — placing a device on the
    map IS showing it; the filter exists only to hide the rare few, so with 50
    devices placed you pick the 2 to hide instead of the other 48 to keep.
    `include_all` is accepted for call-site compatibility but no longer gates
    the fetch (every caller now always wants the full map-scoped set); it is
    effectively "no exclusions" when there is no `device_ids` list.
    """
    devices = []

    # Handle possible "dev_id::channel" format from per-channel exclusion.
    # exclude_entry_ids mirrors the 'unique_id'/'entry_uuid' each device dict
    # is keyed by below (base id for channel 0, 'base_id::N' otherwise) so
    # exclusion is channel-precise — excluding one Output channel must not
    # also hide that Output's other channels.
    raw_ids = device_ids or []
    exclude_entry_ids = set()
    for rid in raw_ids:
        if not rid:
            continue
        if isinstance(rid, str) and '::' in rid:
            d_id, _, ch_p = rid.partition('::')
            try:
                ch = int(ch_p) if (ch_p and ch_p != 'None') else 0
            except (TypeError, ValueError):
                ch = 0
        else:
            d_id, ch = rid, 0
        exclude_entry_ids.add(d_id if ch == 0 else f"{d_id}::{ch}")

    # [Moved Up] Fetch Map-Specific Device Locations (Overlays) BEFORE Querying
    # This ensures we know which devices are ON the map even if their config is set elsewhere.
    # [Fix] Support per-channel coordinates using 'device_id::channel_id' key
    # [S3] 소속(group_id)은 저장 컬럼(map_overlay_id) 대신 마커 좌표에서
    # 일괄 파생한다 — device_membership.py 가 유일한 정본. 컬럼은 사망 상태.
    membership = {}
    if map_uuid:
        try:
            from aot.space.device_membership import membership_for_map
            membership = {dev_id: shp.id for dev_id, shp
                          in membership_for_map(map_uuid).items()}
        except Exception as exc:
            logger.warning('collect_devices: 소속 파생 실패(map=%s): %s',
                           map_uuid, exc)

    device_loc_map = {}
    if map_uuid:
        # 바인딩이 정본이다(L4) — 도형의 현재 바인딩에서 장치·채널을 읽는다.
        from aot.databases.models import GeoBinding
        device_shapes = db.session.query(
            GeoBinding.device_id,
            GeoBinding.channel_id,
            GeoShape.feature
        ).join(
            GeoShape, GeoShape.unique_id == GeoBinding.spatial_id
        ).filter(
            GeoShape.geo_id == map_uuid,
            GeoBinding.spatial_kind == 'shape',
            GeoBinding.valid_to.is_(None)
        ).all()

        for d_id, ch_id, feat in device_shapes:
            if not feat: continue
            # [Fix] Column-level JSON queries on SQLite may return raw JSON strings
            # instead of deserialized dicts. Normalize here before key access.
            if isinstance(feat, str):
                try:
                    feat = json.loads(feat)
                except Exception:
                    continue
            if not isinstance(feat, dict) or 'geometry' not in feat: continue
            geom = feat['geometry']
            if not isinstance(geom, dict) or 'coordinates' not in geom: continue

            coords = geom['coordinates']
            if geom.get('type') == 'Point' and isinstance(coords, list) and len(coords) >= 2:
                # Key formatted as 'uuid' (legacy) or 'uuid::ch'
                # [Fix] ID Unification: Channel 0 (Primary) uses base UUID, others use uuid::ch
                loc_key = f"{d_id}::{ch_id}" if ch_id and str(ch_id) != '0' else d_id
                device_loc_map[loc_key] = {
                    'lat': coords[1],
                    'lng': coords[0],
                    'is_overlay': True
                }

    # Helper to define columns to load (Common + Specific)
    def get_load_options(model_cls):
        # Common columns
        col_names = ['id', 'unique_id', 'name', 'latitude', 'longitude',
                'marker_color', 'marker_size', 'marker_icon',
                # map_overlay_id 는 사망 컬럼이지만,
                # 컬럼 목록에서 빼면 지연로딩이 걸려 N+1 이 된다.
                # (map_config_id 는 L3 에서 읽기를 걷어내 목록에서 뺐다.)
                'map_overlay_id', 'custom_options']

        # Specific Status Columns
        if hasattr(model_cls, 'is_activated'): col_names.append('is_activated')
        if hasattr(model_cls, 'is_on'): col_names.append('is_on')
        if hasattr(model_cls, 'last_update'): col_names.append('last_update')

        # Model specific fields that might be used
        if model_cls.__name__ == 'Input':
             col_names.extend(['label_color', 'font_size', 'label_style'])
        if model_cls.__name__ == 'Output':
             col_names.append('output_type')

        # Resolve strings to attributes
        attrs = [getattr(model_cls, name) for name in col_names if hasattr(model_cls, name)]
        return load_only(*attrs)

    # 1. Fetch Records (Optimized)
    inputs = []
    outputs = []
    ctrls = []

    pids = []
    triggers = []
    conditionals = []

    # Always fetch the full map-scoped set — device_ids is an exclude filter
    # applied after process_records() builds the per-channel entries below, not
    # a query-level include filter (see docstring). `include_all`/target_ids
    # branching used to choose between "everything" vs "only the selected
    # ids" here; now there is only "everything", scoped to this map when one
    # is given.
    if map_uuid: # Filter by Map Scope (Current Map OR Unassigned OR Exists as Overlay on Map)
         overlay_ids = list(device_loc_map.keys())

         # [원칙 3] 배치하지 않은 장치는 어느 지도에도 없다.
         #
         # 과거에는 `map_config_id == None` 을 "아직 배정 안 됨 → 모든 지도에
         # 표시"로 해석했다. 당시엔 모든 장치가 자동으로 지도를 배정받아
         # NULL 이 사실상 없었기에 드러나지 않았지만, P1 이 자동 생성을
         # 없애면서 NULL 이 정상값이 됐고 **새 장치가 모든 지도에 나타나는**
         # 상태가 됐다(2026-08-04 실측 재현). 미배치는 미배치다.
         #
         # 스코프의 정본은 배치(overlay_ids = 이 지도에 마커가 있는 장치)다.
         # map_config_id 컬럼은 조건에 쓰지 않는다.
         inputs = Input.query.filter(Input.unique_id.in_(overlay_ids)).options(get_load_options(Input)).all()
         outputs = Output.query.filter(Output.unique_id.in_(overlay_ids)).options(get_load_options(Output)).all()

         # 함수류도 동일 규칙. 과거에는 "아직 배정 안 됨"을 이유로 전량
         # 반환해서, 배치한 적 없는 Function/PID/Trigger/Conditional 이
         # 모든 지도에 나타났다.
         ctrls = CustomController.query.filter(CustomController.unique_id.in_(overlay_ids)).options(get_load_options(CustomController)).all()
         pids = PID.query.filter(PID.unique_id.in_(overlay_ids)).options(get_load_options(PID)).all()
         triggers = Trigger.query.filter(Trigger.unique_id.in_(overlay_ids)).options(get_load_options(Trigger)).all()
         conditionals = Conditional.query.filter(Conditional.unique_id.in_(overlay_ids)).options(get_load_options(Conditional)).all()
    else:
         inputs = Input.query.options(get_load_options(Input)).all()
         outputs = Output.query.options(get_load_options(Output)).all()
         ctrls = CustomController.query.options(get_load_options(CustomController)).all()
         pids = PID.query.options(get_load_options(PID)).all()
         triggers = Trigger.query.options(get_load_options(Trigger)).all()
         conditionals = Conditional.query.options(get_load_options(Conditional)).all()

    # 2. [Optimization] Batch Fetch Output Channels (Eliminate N+1)
    # [New] Fetch Channel Names for Map Labels
    output_channel_map = {} # { output_id: { channel_num: { 'uuid': ..., 'name': ... } } }
    if outputs:
        o_ids = [o.unique_id for o in outputs]
        all_channels = OutputChannel.query.filter(OutputChannel.output_id.in_(o_ids)).options(
            load_only(OutputChannel.unique_id, OutputChannel.output_id, OutputChannel.channel, OutputChannel.name)
        ).all()
        
        for ch in all_channels:
            if ch.output_id not in output_channel_map:
                output_channel_map[ch.output_id] = {}
            
            output_channel_map[ch.output_id][ch.channel or 0] = {
                'unique_id': ch.unique_id,
                'name': ch.name
            }

    # [New] Batch Fetch Measurement Names for Map Labels
    # Covers every device actually fetched above (always the full map-scoped
    # set now — see collect_devices docstring), not just an exclude list.
    selected_measurement_names_map = {}
    all_fetched_ids = [r.unique_id for r in inputs] + [r.unique_id for r in outputs] \
        + [r.unique_id for r in ctrls] + [r.unique_id for r in pids]
    if all_fetched_ids:
        meas_records = db.session.query(
            DeviceMeasurements.device_id,
            DeviceMeasurements.channel,
            DeviceMeasurements.name
        ).filter(
            DeviceMeasurements.device_id.in_(all_fetched_ids)
        ).all()
        
        for r in meas_records:
            k = (r.device_id, r.channel or 0)
            if r.name:
                selected_measurement_names_map[k] = r.name



    # 3a. Fetch runtime output states once (daemon controller, not DB)
    output_runtime_states = {}
    try:
        output_runtime_states = DaemonControl().output_states_all()
    except Exception:
        pass

    # 3b. Coordinates of devices without a map-specific position, in one batch
    # (was one `resolve_coords` → `locate` per device: ~1,100 SQL for 169 devices).
    from aot.utils.timekit import resolve_coords_many
    _need = [r for r in (*inputs, *outputs, *ctrls, *pids, *triggers, *conditionals)
             if r and r.unique_id not in device_loc_map]
    coords_by_row = {id(r): c for r, c in zip(_need, resolve_coords_many(_need))}

    # 3. Processing Helper
    def process_records(records, dev_type, model_cls):
        for record in records:
            if not record: continue
            
            try:
                # [Fix] Prioitize Map-Specific Overlay Location
                lat = None
                lng = None
                
                if record.unique_id in device_loc_map:
                    lat = device_loc_map[record.unique_id]['lat']
                    lng = device_loc_map[record.unique_id]['lng']
                else:
                    # Fallback to Global Device Config
                    _c = coords_by_row.get(id(record))
                    if _c is None:
                        from aot.utils.timekit import resolve_coords
                        _c = resolve_coords(record)
                    _la, _lo, _s = _c[:3]
                    if _la is not None and _lo is not None:
                         lat = float(_la)
                         lng = float(_lo)

                # [Fix] Allow devices without location (Palette Mode)
                # Frontend will handle missing lat/lng (won't render marker, but will show in list)
                # if lat is None or lng is None:
                #    continue
            except (ValueError, TypeError):
                continue

            status_active = False
            if dev_type != 'output':
                if hasattr(record, 'is_activated'): status_active = bool(record.is_activated)
                elif hasattr(record, 'is_on'): status_active = bool(record.is_on)
            # output status_active is computed per-channel inside the loop below

            status = 'active' if status_active else 'idle'
            glyph = 'I' if dev_type == 'input' else 'O'
            
            color = (getattr(record, 'marker_color', None) or '').strip() or default_color
            size = getattr(record, 'marker_size', 3) or 3
            try: size = int(size)
            except Exception: size = 3
            size = max(1, min(size, 5))

            # Always emit every known channel for an output device — the full
            # map-scoped set is always fetched now (see collect_devices
            # docstring), so there is no "only the selected channels" case
            # left to special-case.
            channels_to_emit = {0}
            if dev_type == 'output':
                dev_chans = output_channel_map.get(record.unique_id, {})
                channels_to_emit = set(dev_chans.keys()) or {0}
            
            # [3-way Actuator] Detect output_type-based control kind once per device
            control_kind = 'on_off'
            if dev_type == 'output':
                ot = getattr(record, 'output_type', None)
                if ot in THREE_WAY_OUTPUT_TYPES or is_self_positioning_output(ot):
                    control_kind = 'value_3way'

            for ch_num in sorted(list(channels_to_emit)):
                # [Fix] ID Unification: Channel 0 uses base UUID, others use uuid::ch
                entry_uuid = f"{record.unique_id}::{ch_num}" if ch_num != 0 else record.unique_id

                # Per-channel runtime state for output devices
                position_pct = None
                if dev_type == 'output':
                    ch_runtime = output_runtime_states.get(record.unique_id, {}).get(ch_num)
                    if ch_runtime is not None:
                        status_active = ch_runtime == 'on' or (isinstance(ch_runtime, (int, float)) and ch_runtime > 0)
                        if isinstance(ch_runtime, (int, float)) and not isinstance(ch_runtime, bool):
                            position_pct = float(ch_runtime)
                    else:
                        status_active = False
                    if control_kind == 'value_3way' and position_pct is None:
                        position_pct = 0.0
                    status = 'active' if status_active else 'idle'
                meas_name = selected_measurement_names_map.get((record.unique_id, ch_num))
                
                # Check for Output Channel Name override
                ch_info = output_channel_map.get(record.unique_id, {}).get(ch_num, {})
                output_ch_name = ch_info.get('name')

                # [Fix] Coordinate Resolution (Per-Channel Priority)
                ch_lat, ch_lng = lat, lng
                loc_key_ch = entry_uuid 
                if loc_key_ch in device_loc_map:
                    ch_lat = device_loc_map[loc_key_ch]['lat']
                    ch_lng = device_loc_map[loc_key_ch]['lng']

                import re
                is_ch_name_generic = output_ch_name and re.match(r'^CH\d+$', output_ch_name.strip())
                ch_total_count = len(output_channel_map.get(record.unique_id, {}))

                # Single-channel output: Output.name is the device label.
                # Multi-channel output: OutputChannel.name distinguishes channels.
                if ch_total_count > 1 and output_ch_name and not is_ch_name_generic:
                    entry_name = re.sub(r'\s*[\(\[]CH\d+[\)\]]\s*', '', output_ch_name).strip()
                    if not entry_name: entry_name = output_ch_name
                elif record.name:
                    entry_name = record.name
                elif meas_name:
                    entry_name = f"{record.name} {meas_name}"
                else:
                    entry_name = record.name

                if dev_type == 'output':
                    output_type_str = getattr(record, 'output_type', None)
                else:
                    output_type_str = None

                dev_data = {
                  'id': entry_uuid,
                  'unique_id': entry_uuid, # [Fix] Required by frontend (aot-geo-devices-v3.js)
                  'output_type': output_type_str, # [3-way] raw output module identifier
                  'control_kind': control_kind if dev_type == 'output' else None,
                  'position_pct': position_pct,
                  'int_id': record.id,
                  'device_unique_id': record.unique_id, # [New] Base UUID
                  'channel_id': ch_num,
                  'name': entry_name,
                  'device_name': entry_name, # [Fix] Use channel-aware name for marker labels
                  'type': dev_type,
                  'device_type': dev_type, # [Fix] Explicitly expose device_type for frontend Color Logic
                  'lat': ch_lat,
                  'lng': ch_lng,
                  'status': status,
                  'is_activated': status_active, # [New] Expose raw activation state
                  'opacity': 0.8 if status == 'active' else 0.2,
                  'color': color,
                  'glyph': glyph,
                  'marker_icon': getattr(record, 'marker_icon', None),
                  'marker_size': size,
                  'marker_color': color,
                  'group_id': membership.get(record.unique_id),  # [S3] 파생값
                  # [P2] 배치된 지도는 마커에서 파생. 이 스코프는 이미
                  # map_uuid 로 한정돼 있으므로 그 값이 곧 정답이다.
                  'map_config_id': map_uuid,
                  'is_on_map': (entry_uuid in device_loc_map), # [Fix] Use Unified ID (loc_key_ch/entry_uuid)
                  # [Runtime Service] Use centralized backend logic for accurate started_at
                  # [Optimization] Disabled for performance (N+1 InfluxDB Queries causing 1.5s delay)
                  'last_status_change': None, # get_started_at(record.unique_id, ch_num) if status == 'active' else None,
                  'last_duration': None, # get_last_duration(record.unique_id, ch_num),
                }
                
                if dev_type == 'input':
                    dev_data['label_color'] = getattr(record, 'label_color', None)
                    dev_data['font_size'] = getattr(record, 'font_size', None)
                    dev_data['label_style'] = getattr(record, 'label_style', None)

                    if record.custom_options:
                        try:
                            import json
                            opts = json.loads(record.custom_options)
                            if not dev_data.get('label_color'): dev_data['label_color'] = opts.get('label_color')
                            if not dev_data.get('font_size'): dev_data['font_size'] = opts.get('font_size')
                            if not dev_data.get('label_style'): dev_data['label_style'] = opts.get('label_style')
                        except Exception: pass
                
                devices.append(dev_data)

    # 복합장치(Device)와 Custom Function 은 같은 custom_controller 테이블을
    # 쓰지만 사용자에게는 서로 다른 것이다 — /device 페이지가 별도로 있고,
    # 지도에서도 따로 배치한다. 가르는 기준은 행이 아니라 그 행의 device 컬럼이
    # 가리키는 모듈이 is_device 를 선언했는지다(device_module_names 가 유일한
    # 판정처). 예전에는 둘 다 'function' 으로 나가서 지도에서 구분이 안 됐다.
    from aot.utils.functions import device_module_names
    device_names = device_module_names()
    ctrl_devices = [c for c in ctrls if getattr(c, 'device', None) in device_names]
    ctrl_functions = [c for c in ctrls if getattr(c, 'device', None) not in device_names]

    process_records(inputs, 'input', Input)
    process_records(outputs, 'output', Output)
    process_records(ctrl_devices, 'device', CustomController)
    process_records(ctrl_functions, 'function', CustomController)
    process_records(pids, 'function', PID)
    process_records(triggers, 'function', Trigger)
    process_records(conditionals, 'function', Conditional)

    try:
        devices.extend(_camera_entries(map_uuid, device_loc_map, membership, default_color))
    except Exception as exc:
        logger.warning('collect_devices: 카메라 항목 실패: %s', exc)

    if exclude_entry_ids:
        devices = [d for d in devices if d.get('unique_id') not in exclude_entry_ids]

    return devices


def _camera_entries(map_uuid, device_loc_map, membership, default_color):
    """카메라 항목 — 다른 종류와 같은 모양에 aim·footprint·hfov_assumed 를 더한다.

    지도가 주어지면 그 지도에 마커가 있는 카메라만(다른 종류와 같은 규칙), 없으면 전부.
    위치의 정본은 locate(): 마커가 있으면 마커 점. 묶음(탭) 범위는 can_operate_device.
    """
    from aot.aot_flask.access import scope
    from aot.databases.models import Camera
    from aot.space import camera_coverage as cc
    from aot.space import device_location as L
    q = Camera.query
    if map_uuid:
        q = q.filter(Camera.unique_id.in_(list(device_loc_map.keys())))
    cams = [c for c in q.all() if scope.can_operate_device(c.unique_id)]
    if not cams:
        return []
    places = L.locate_many([('camera', c.unique_id) for c in cams])
    out = []
    for c in cams:
        pl = places.get(('camera', c.unique_id))
        view = cc.aim_view(pl, c.hfov_deg) if pl is not None else \
            {'aim': None, 'aim_source': None, 'footprint': None,
             'hfov_assumed': not c.hfov_deg}
        pt = pl.point if pl is not None else None
        on_map = c.unique_id in device_loc_map or \
            (pl is not None and pl.source == 'marker' and pt is not None)
        active = bool(c.is_activated)
        color = (getattr(c, 'marker_color', None) or '').strip() or default_color
        out.append({
            'id': c.unique_id, 'unique_id': c.unique_id,
            'output_type': None, 'control_kind': None, 'position_pct': None,
            'int_id': c.id, 'device_unique_id': c.unique_id, 'channel_id': 0,
            'name': c.name, 'device_name': c.name,
            'type': 'camera', 'device_type': 'camera',
            'lat': (device_loc_map.get(c.unique_id) or {}).get('lat', pt[0] if pt else None),
            'lng': (device_loc_map.get(c.unique_id) or {}).get('lng', pt[1] if pt else None),
            'status': 'active' if active else 'idle', 'is_activated': active,
            'opacity': 0.8 if active else 0.2,
            'color': color, 'glyph': 'C', 'marker_icon': None,
            'marker_size': 3, 'marker_color': color,
            'group_id': membership.get(c.unique_id), 'map_config_id': map_uuid,
            'is_on_map': bool(on_map),
            'last_status_change': None, 'last_duration': None,
            'aim': view['aim'], 'aim_source': view['aim_source'],
            'footprint': view['footprint'], 'hfov_assumed': view['hfov_assumed'],
        })
    return out

def get_available_config_options():
    """
    Deeply queries and returns all available devices and measurement channels.
    """
    global _CONFIG_OPTIONS_CACHE, _CONFIG_OPTIONS_CACHE_TS
    now = time.time()
    if _CONFIG_OPTIONS_CACHE is not None and (now - _CONFIG_OPTIONS_CACHE_TS) < _CONFIG_OPTIONS_TTL:
        return _CONFIG_OPTIONS_CACHE

    available_inputs = []
    available_outputs = []
    available_functions = []
    device_info_map = {}
    # has_coords 의 정본은 배치다(locate) — 장치 행 lat/lng 컬럼을 직접 묻지 않는다.
    # 마지막에 한 번에 locate_many 로 채운다(N+1 없음).
    _coord_targets = []   # [(device_kind, device_id, entry_dict)]

    # 1. Inputs
    results_input = db.session.query(
        DeviceMeasurements.unique_id.label('meas_uuid'),
        Input.unique_id.label('device_id'),
        DeviceMeasurements.channel,
        DeviceMeasurements.name.label('meas_name'),
        Input.name.label('dev_name')
    ).outerjoin(
        DeviceMeasurements,
        (DeviceMeasurements.device_id == Input.unique_id)
    ).order_by(
        Input.name, DeviceMeasurements.channel
    ).all()

    seen_input_ids = set()
    for row in results_input:
        d_id = row.device_id
        d_name = row.dev_name
        # [Refactor] Group by Device ID (User Request)
        # We only list the device once. Selecting it effectively selects the device (defaulting to CH0 in logic).
        
        if d_id not in seen_input_ids:
            # ID is just the UUID, not uuid::ch
            entry = {
                'id': d_id,
                'name': d_name, # Just Device Name
                'has_coords': False
            }
            available_inputs.append(entry)
            _coord_targets.append(('input', d_id, entry))
            seen_input_ids.add(d_id)
            
        device_info_map[d_id] = {'name': d_name, 'type': 'input'}

    # 2. Outputs
    results_output = db.session.query(
        Output.unique_id,
        Output.name.label('dev_name'),
        OutputChannel.channel,
        OutputChannel.name.label('ch_name')
    ).join(
        OutputChannel,
        (OutputChannel.output_id == Output.unique_id)
    ).order_by(
        Output.name, OutputChannel.channel
    ).all()

    for row in results_output:
        d_id = row.unique_id
        d_name = row.dev_name
        ch = row.channel if row.channel is not None else 0
        ch_name = row.ch_name
        
        if ch_name:
            import re
            full_name = re.sub(r'\s*[\(\[]CH\d+[\)\]]\s*', '', ch_name).strip()
            if not full_name: full_name = ch_name
        else:
            full_name = d_name
            
        comp_id = f"{d_id}::{ch}"

        out_entry = {
            'id': comp_id,
            'name': full_name,
            'has_coords': False
        }
        available_outputs.append(out_entry)
        _coord_targets.append(('output', d_id, out_entry))
        device_info_map[d_id] = {'name': d_name, 'type': 'output'}

    # 3. Functions
    def process_func_channel_list(model_cls, device_type_str, target_list, device_kind):
        from sqlalchemy import literal
        
        results = db.session.query(
            model_cls.unique_id,
            model_cls.name,
            DeviceMeasurements.channel,
            DeviceMeasurements.name.label('meas_name')
        ).outerjoin(
            DeviceMeasurements,
            (DeviceMeasurements.device_id == model_cls.unique_id) & 
            ((DeviceMeasurements.device_type == 'function') | 
             (DeviceMeasurements.device_type == 'pid') |
             (DeviceMeasurements.device_type == 'trigger') |
             (DeviceMeasurements.device_type == 'conditional') |
             (DeviceMeasurements.device_type == 'trigger_sequence')) 
        ).all()
        
        results.sort(key=lambda x: (x.name, x.channel or 0))

        for row in results:
            d_id = row.unique_id
            d_name = row.name
            ch = row.channel if row.channel is not None else 0
            m_name = row.meas_name
            
            type_prefix = f"[{device_type_str}]"
            
            if m_name:
                full_name = f"{type_prefix} {d_name} {m_name}"
            else:
                full_name = f"{type_prefix} {d_name} (CH{ch})"

            comp_id = f"{d_id}::{ch}"

            fn_entry = {
                'id': comp_id,
                'name': full_name,
                'has_coords': False
            }
            target_list.append(fn_entry)
            _coord_targets.append((device_kind, d_id, fn_entry))
            device_info_map[d_id] = {'name': d_name, 'type': 'function'}

    process_func_channel_list(CustomController, 'Function', available_functions, 'device')
    process_func_channel_list(PID, 'PID', available_functions, 'pid')
    process_func_channel_list(Conditional, 'Conditional', available_functions, 'conditional')
    process_func_channel_list(Trigger, 'Trigger', available_functions, 'trigger')

    try:
        from aot.space.device_location import locate_many
        _placed = locate_many({(k, d) for k, d, _e in _coord_targets})
    except Exception:
        logger.warning("available config options: 위치 일괄 조회 실패", exc_info=True)
        _placed = {}
    for _k, _d, _e in _coord_targets:
        _pl = _placed.get((_k, str(_d)))
        _e['has_coords'] = bool(_pl is not None and _pl.point is not None)
    
    available_functions.sort(key=lambda x: x['name'])

    # 4. Measurement Collection
    available_measurements_input = []
    available_measurements_output = []
    available_measurements_function = []
    
    meas_cols = [DeviceMeasurements.device_id, DeviceMeasurements.unique_id, DeviceMeasurements.name, DeviceMeasurements.measurement, DeviceMeasurements.channel, DeviceMeasurements.device_type]
    for m in DeviceMeasurements.query.with_entities(*meas_cols).all():
        dev_info = device_info_map.get(m.device_id)
        dev_name = dev_info['name'] if dev_info else m.device_id
        m_suffix = f" - {m.name or m.measurement}" if (m.name or m.measurement) else ""
        m_label = f"{dev_name} [CH{m.channel or 0}]{m_suffix}"
        m_val = f"{m.device_id}::{m.unique_id}"
        
        m_type_lower = (m.device_type or (dev_info['type'] if dev_info else '')).lower()
        
        target_list = None
        if m_type_lower == 'input': target_list = available_measurements_input
        elif m_type_lower == 'output': target_list = available_measurements_output
        elif m_type_lower in ['function', 'pid', 'trigger', 'conditional', 'trigger_sequence']: target_list = available_measurements_function
        
        if target_list is not None:
            target_list.append({
                'id': m_val, 
                'name': m_label,
                'dev_name': dev_name, 
                'channel': m.channel or 0
            })

    available_measurements_input.sort(key=lambda x: (x['dev_name'], x['channel']))
    available_measurements_output.sort(key=lambda x: (x['dev_name'], x['channel']))
    available_measurements_function.sort(key=lambda x: (x['dev_name'], x['channel']))

    # 5. Available Maps
    available_maps = []
    try:
        from sqlalchemy import or_
        # [P3] 모든 지도가 동등하다 — category 분기 폐기.
        maps = GeoMap.query.order_by(GeoMap.updated_at.desc()).all()
        available_maps = [{
            'id': m.unique_id,
            'name': m.name,
            'latitude': m.latitude,
            'longitude': m.longitude,
            'zoom': m.zoom
        } for m in maps]
    except Exception as e:
        logger.error(f"Error fetching maps for config: {e}")
        available_maps = []

    result = {
        'available_measurements_input': available_measurements_input,
        'available_measurements_output': available_measurements_output,
        'available_measurements_function': available_measurements_function,
        'available_inputs': available_inputs,
        'available_outputs': available_outputs,
        'available_functions': available_functions,
        'available_maps': available_maps
    }
    _CONFIG_OPTIONS_CACHE = result
    _CONFIG_OPTIONS_CACHE_TS = now
    return result

def get_all_measurements_for_map(devices):
    """
    Fetch all measurements for the given list of device dicts.
    Returns a dict mapping device_unique_id to a list of measurement dicts.
    """
    all_measurements_map = {}
    if not devices:
        return all_measurements_map

    # Extract unique device IDs (base UUIDs)
    map_device_ids = set()
    device_name_lookup = {}
    
    for d in devices:
        d_uid = d.get('device_unique_id')
        if not d_uid and 'id' in d:
            d_uid = d['id'].split('::')[0]
            
        if d_uid:
            map_device_ids.add(d_uid)
            device_name_lookup[d_uid] = d.get('device_name', d.get('name'))

    if map_device_ids:
        all_meas_query = DeviceMeasurements.query.filter(
            DeviceMeasurements.device_id.in_(list(map_device_ids))
        ).options(load_only(
            DeviceMeasurements.unique_id,
            DeviceMeasurements.name,
            DeviceMeasurements.measurement,
            DeviceMeasurements.measurement_type,
            DeviceMeasurements.channel,
            DeviceMeasurements.unit,
            DeviceMeasurements.rescaled_unit,
            DeviceMeasurements.conversion_id,
            DeviceMeasurements.device_id,
            DeviceMeasurements.device_type
        )).all()

        # conversion_id → convert_unit_to 일괄 조회 (변환 단위 우선)
        conv_ids = {m.conversion_id for m in all_meas_query if m.conversion_id}
        conv_unit_lookup = {}
        if conv_ids:
            convs = Conversion.query.filter(Conversion.unique_id.in_(conv_ids)).all()
            conv_unit_lookup = {c.unique_id: (c.convert_unit_to or '') for c in convs}

        # 장치 샘플링 주기 — 클라이언트가 "이 값이 늦었는가"를 판정하는 근거다.
        # 주기는 15초~86400초로 제각각이라 전역 상수(max_measure_age 등)로는
        # 판정할 수 없다: 300초 장치는 290초 값이 정상인데, 하루 1회 장치는
        # 20시간 된 값도 정상이다. 이게 없으면 라벨은 둘을 구분하지 못해
        # 장주기 센서를 상시 "오래됨"으로 흐리게 그리거나(오경보) 아예 표시를
        # 포기하게 된다. Input 만 대상 — Output/Function 의 주기는 의미가 다르다.
        # 종류는 `DeviceMeasurements.device_type` 으로 가릴 수 없다 — 그 컬럼은
        # 실제로 안 채워져 있다(로컬 실측 196행 전부 NULL). 그래서 Input 테이블
        # 조회 자체를 권위로 쓴다: device_id 가 Input 이면 주기가 나오고,
        # Output/Function 이면 아무 행도 안 나와 자연히 None 이 된다.
        # 값은 (주기, 장치 명시 max_age) 튜플이다. 조회의 정본은
        # `measurement_freshness` — 같은 질문을 하는 자리가 다섯이라 여기서
        # 다시 쓰면 갈라진다.
        from aot.utils.measurement_freshness import freshness_by_device
        period_by_device = freshness_by_device(map_device_ids)

        from aot.space.facility_sensors import channel_label_meta

        for m in all_meas_query:
            d_id = m.device_id
            if d_id not in all_measurements_map:
                all_measurements_map[d_id] = []
            
            chan = m.channel if m.channel is not None else 0
            raw_name = (m.name or m.measurement or '')
            eff_unit = (conv_unit_lookup.get(m.conversion_id) if m.conversion_id else None) \
                or m.rescaled_unit or m.unit or ''
            # 시설 fitting 센서와 **같은** 규칙으로 밴드 key / 표시 단위를 붙인다.
            # 이 key 가 없으면 시설 밖(구역·지도)에 배치된 Input 라벨은 측정 밴드
            # 색상을 고를 수 없다 — meas_name 은 번역돼 나가므로 key 대용이 안 된다.
            band_key, disp_unit = channel_label_meta(
                m.measurement_type, raw_name, eff_unit, m.measurement or '')
            all_measurements_map[d_id].append({
                'id': m.unique_id,
                'device_unique_id': d_id,
                'channel': chan,
                'name': f"[CH{chan}] {raw_name}".strip(),
                'meas_name': raw_name,
                'measurement_type': m.measurement_type,
                'key': band_key,
                'device_type': m.device_type,
                'device_name': device_name_lookup.get(d_id),
                'unit': eff_unit,
                'display_unit': disp_unit,
                # 이 측정을 내는 장치의 샘플링 주기(초). Input 이 아니거나
                # 주기를 모르면 None — 그때는 클라이언트가 신선도 판정을
                # 하지 않는다(모르면서 "오래됨"이라 그리지 않는다).
                'sample_period': period_by_device.get(d_id, (None, None))[0],
                # 그 장치가 직접 정한 유효 수명(초, `Input.max_age_s`, p6_55).
                # 있으면 클라이언트는 주기×배수 대신 이 값으로 판정한다 —
                # 40분마다 깨는 LoRaWAN 노드를 주기 배수로 재면 정상인데도
                # 매번 흐리게 그려진다. 미설정이면 None 이라 종전과 같다.
                'max_age_s': period_by_device.get(d_id, (None, None))[1],
            })
        
        # Sort by channel
        for k in all_measurements_map:
            all_measurements_map[k].sort(key=lambda x: x['channel'])

    return all_measurements_map
