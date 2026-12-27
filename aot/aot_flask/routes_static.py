# coding=utf-8
import hashlib
import logging
import os
import subprocess
import traceback
import time
from io import BytesIO

import flask_login
from flask import (current_app, redirect, render_template, request,
                   send_from_directory, url_for)
from flask import send_file
from flask.blueprints import Blueprint

from aot.config import (ALEMBIC_VERSION, INSTALL_DIRECTORY, LANGUAGES,
                           AOT_VERSION, THEMES, THEMES_DARK,
                           GRAPH_SERIES_PALETTE, GRAPH_SERIES_PALETTE_DARK)


def _graph_palette(dark):
    """차트 시리즈 팔레트 — custom_ui 사용자 오버레이 적용, 실패 시 기본 상수."""
    try:
        from aot.aot_flask.utils.utils_theme import get_graph_series_palette
        return get_graph_series_palette(dark=dark)
    except Exception:
        return GRAPH_SERIES_PALETTE_DARK if dark else GRAPH_SERIES_PALETTE
from aot.config import PATH_STATIC
from aot.config_translations import TRANSLATIONS
from aot.databases.models import Dashboard, Misc
from aot.aot_client import DaemonControl
from aot.aot_flask.forms import forms_dashboard
from aot.aot_flask.routes_authentication import _display_host
from aot.aot_flask.routes_authentication import admin_exists
from aot.aot_flask.utils.utils_general import is_hex_color_light, user_has_permission
from aot.aot_flask.extensions import db, cache

blueprint = Blueprint('routes_static',
                      __name__,
                      static_folder='../static',
                      template_folder='../templates')

logger = logging.getLogger(__name__)

_daemon_status_cache = {'value': '0', 'ts': 0.0}
_DAEMON_STATUS_TTL = 30.0

_INJECT_CACHE_TTL = 10.0
_misc_cache = {'obj': None, 'ts': 0.0, 'gen': None}
_dashboards_cache = {'objs': None, 'ts': 0.0, 'gen': None}
_api_keys_cache = {'objs': None, 'ts': 0.0, 'gen': None}
_ai_settings_cache = {'obj': None, 'ts': 0.0, 'gen': None}

# gunicorn 워커마다 프로세스가 갈라져 위 dict 들은 워커 하나의 메모리에만 산다.
# 설정을 저장한 요청을 받은 워커가 자기 dict 를 비워도(invalidate_misc_cache)
# 다른 워커는 그 사실을 모른 채 최대 _INJECT_CACHE_TTL(10초) 동안 옛 값을 계속
# 그린다 — 실측(2026-09-18, 8091 2워커 E2E 스택): 커넥션마다 워커를 바꿔 가며
# 저장 직후 연타하면 새/옛 테마 색이 섞여 나온다(워커별 pid 로그로 확인).
#
# 고치는 값은 이 작은 "세대값" 하나뿐이다 — flask_caching.cache(FileSystemCache,
# /tmp/aot_flask_cache)는 디스크 파일이라 워커 전원이 같은 것을 본다. Misc·
# APIKey 행 자체(chirpstack_api_token 등 비밀 컬럼 포함)는 여전히 DB 에서만
# 읽어 각 워커 메모리에만 둔다 — 행 전체를 공유 캐시에 넣으면 그 비밀이
# /tmp 에 그대로 pickle 된다. 저장 경로가 세대값을 찍으면(_bump_generation)
# 모든 워커가 **다음 요청부터** "내가 든 사본이 낡았다"를 싸게(파일 하나 읽기)
# 알아채고 그때만 실제 행을 다시 읽는다.
_MISC_GEN_KEY = 'inject_vars_gen:misc'
_DASHBOARDS_GEN_KEY = 'inject_vars_gen:dashboards'
_API_KEYS_GEN_KEY = 'inject_vars_gen:api_keys'
_AI_SETTINGS_GEN_KEY = 'inject_vars_gen:ai_settings'


def _generation(gen_key):
    """공유 세대값 — 아직 아무도 안 찍었으면 0(항상 첫 캐시를 채운다)."""
    return cache.get(gen_key) or 0


def _bump_generation(gen_key):
    """저장 경로에서 부른다. timeout=0 은 cachelib 규약상 '만료 없음'."""
    cache.set(gen_key, time.time(), timeout=0)


def _refresh_if_stale(slot, gen_key, loader):
    """slot(dict: obj/objs·ts·gen) 이 최신이면 그대로, 아니면 loader() 로 채운다.

    "최신"의 조건은 둘 다: ① 이 프로세스가 그 세대값을 본 뒤로 로컬 TTL 이
    아직 안 지났고, ② 공유 세대값이 그때와 같다(다른 워커의 저장으로 바뀌지
    않았다). loader() 는 DB 를 읽고 세션에서 expunge 까지 마친 값을 돌려줘야
    한다.
    """
    now = time.time()
    gen = _generation(gen_key)
    key = 'objs' if 'objs' in slot else 'obj'
    if (slot[key] is not None and slot['gen'] == gen
            and now - slot['ts'] < _INJECT_CACHE_TTL):
        return slot[key]
    value = loader()
    slot[key] = value
    slot['ts'] = now
    slot['gen'] = gen
    return value


def _expunge_all(objs):
    for o in objs:
        try:
            db.session.expunge(o)
        except Exception:
            pass


def _cached_misc():
    def _load():
        obj = Misc.query.first()
        try:
            db.session.expunge(obj)
        except Exception:
            pass
        return obj
    return _refresh_if_stale(_misc_cache, _MISC_GEN_KEY, _load)


def invalidate_misc_cache():
    """settings 저장 직후 stale 값이 렌더링되지 않도록 inject_variables()의 Misc 캐시를 즉시 만료시킨다.

    이 프로세스(저장 요청을 받은 워커)의 사본은 바로 비우고, 다른 워커들에게는
    공유 세대값을 찍어 알린다 — 위 모듈 주석 참조.
    """
    _misc_cache['obj'] = None
    _misc_cache['ts'] = 0.0
    _bump_generation(_MISC_GEN_KEY)


def invalidate_dashboards_cache():
    """Expire the dashboards list cache right after a dashboard add/mod/del/copy/lock/sort.

    Same pattern as invalidate_misc_cache(): clear this worker's slot and bump the
    shared generation so other workers reload too. The cache keeps ALL dashboards;
    scope filtering stays outside of it.
    """
    _dashboards_cache['objs'] = None
    _dashboards_cache['ts'] = 0.0
    # Apps without the flask_caching extension (minimal test apps) have no shared
    # generation to bump; the local slot is already cleared, so just skip it.
    # Only the missing-extension case is tolerated, other errors propagate.
    from flask import current_app, has_app_context
    if has_app_context() and 'cache' not in current_app.extensions:
        return
    _bump_generation(_DASHBOARDS_GEN_KEY)


def _cached_dashboards():
    def _load():
        try:
            rows = db.session.execute(db.text(
                "SELECT unique_id FROM dashboard ORDER BY COALESCE(sort_order, 999999), id"
            ))
            ordered_uids = [r[0] for r in rows]
            if ordered_uids:
                dash_map = {d.unique_id: d for d in Dashboard.query.filter(Dashboard.unique_id.in_(ordered_uids)).all()}
                objs = [dash_map[uid] for uid in ordered_uids if uid in dash_map]
            else:
                objs = Dashboard.query.order_by(Dashboard.id.asc()).all()
        except Exception:
            objs = Dashboard.query.order_by(Dashboard.id.asc()).all()
        _expunge_all(objs)
        return objs
    return _refresh_if_stale(_dashboards_cache, _DASHBOARDS_GEN_KEY, _load)


def _cached_api_keys():
    def _load():
        from aot.databases.models import APIKey
        objs = APIKey.query.all()
        _expunge_all(objs)
        return objs
    return _refresh_if_stale(_api_keys_cache, _API_KEYS_GEN_KEY, _load)


def _cached_ai_settings():
    def _load():
        from aot.databases.models import AIGlobalSettings
        obj = AIGlobalSettings.query.first()
        if obj is not None:
            try:
                db.session.expunge(obj)
            except Exception:
                pass
        return obj
    return _refresh_if_stale(_ai_settings_cache, _AI_SETTINGS_GEN_KEY, _load)



def before_request_admin_exist():
    """
    Ensure databases exist and at least one user is in the user database.
    """
    if not admin_exists():
        return redirect(url_for("routes_authentication.create_admin"))
blueprint.before_request(before_request_admin_exist)


def template_exists(path):
    path_start = "{}/aot/aot_flask/templates".format(INSTALL_DIRECTORY)
    path_full = "{}/{}".format(path_start, path)
    if os.path.exists(path_full) and os.path.abspath(path_full).startswith(path_start):
        return True


def _is_battery_channel(dm) -> bool:
    """DeviceMeasurements 행이 배터리 채널인가 — 서버 판정과 **같은 함수**를 쓴다.

    측정 설정 화면이 "배터리 종류" 선택기를 배터리 채널에만 띄우기 위해 필요하다.
    Jinja 에서 measurement/name 을 다시 비교하면 device_link_status 쪽 규칙과
    조용히 어긋난다(전압 채널 중 무엇이 배터리인지는 이름을 봐야 안다).
    """
    try:
        from aot.space.facility_sensors import channel_meta_for_dm
        return channel_meta_for_dm(dm).get('key') == 'battery'
    except Exception:
        return False


def _battery_type_choices():
    """[(값, 표시명)] — 빈 값(자동)이 첫 항목."""
    from flask_babel import gettext
    return [
        ('',            gettext('Auto (by voltage)')),
        ('liion_1s',    gettext('Lithium-ion 1S (3.0–3.9 V)')),
        ('lifepo4_4s',  gettext('LiFePO4 4S (12.0–13.4 V)')),
        ('lead_12v',    gettext('Lead-acid 12 V (11.4–12.7 V)')),
    ]


def upgrade_badge_is_light(custom_theme):
    """Is the nav-bar "Upgrade" badge's background light or dark?

    Drives which text color variant (aot-nav-upgrade-light/dark, aot-base.css)
    the template picks for readable contrast.

    bg_upgrade was folded into badge_upgrade in the 2026-07 field
    consolidation and dropped from stored custom_theme_json
    (LEGACY_THEME_FIELDS_DROP) -- reading it directly here always returned
    None, and the SettingsCustomUI().bg_upgrade attribute this used to fall
    back to no longer exists either, so this silently fell into the
    `except: True` fallback on every render. With the default badge_upgrade
    (#13261B, dark) and the default text-color-primary being that same
    #13261B, "light" text-on-text made the label unreadable (2026-08-13 user
    report).

    Reads THEME_DEFAULTS directly rather than instantiating SettingsCustomUI()
    for the fallback -- the form needs a request/session context to
    construct (CSRF setup), which this is not guaranteed to have every place
    it could reasonably be called from (a context processor is fine, a test
    or a future non-request caller is not).
    """
    try:
        from aot.aot_flask.forms.forms_settings import (
            THEME_DEFAULTS, migrate_theme_dict)
        migrated_theme = migrate_theme_dict(dict(custom_theme or {}))
        # 2026-09-08: badge_upgrade 필드를 없애고 btn_primary_bg 로 합쳤다.
        # 값도 쓰임도 "채워진 주 버튼 배경" 과 같은데 필드만 둘이라, 한쪽만
        # 바꾸면 배지와 버튼 색이 갈렸다.
        bg_value = (migrated_theme.get('btn_primary_bg')
                    or THEME_DEFAULTS.get('btn_primary_bg', '#13261B'))
        return is_hex_color_light(bg_value)
    except Exception:
        return True


def visible_dashboards(dashboards):
    """조작할 수 없는 대시보드는 목록에서 뺀다 (그룹 스코프).

    정본 설계: `docs/design/access-scope-groups.md`

    ⚠ **`_cached_dashboards()` 안에서 거르지 말 것.** 그것은 프로세스 공유
    캐시(TTL)라, 거기서 거르면 **한 사람의 목록이 그 뒤 모든 사람에게 나간다.**
    설계 원칙 5 가 말하는 그 실패이고, 이 저장소는 캐시로 신원이 섞이는 사고를
    이미 겪었다(2026-08-12 `Set-Cookie` 가 실린 응답이 공유 캐시에 들어가 한
    사람의 세션이 전원에게 배포됐다).

    캐시에는 전량을 담고, 거르는 일은 **캐시 밖**에서 한다.
    """
    try:
        from aot.aot_flask.access import scope
        denied = scope.denied_resource_uuids('dashboard')
    except Exception as exc:
        # 판정이 깨져도 화면이 비면 안 된다 — 그때는 전부 보인다.
        logger.error("[scope] 대시보드 필터 실패, 전체를 보입니다: %s", exc)
        return dashboards
    if not denied:
        return dashboards
    return [d for d in dashboards if d.unique_id not in denied]


@blueprint.app_context_processor
def inject_variables():
    """Variables to send with every page request."""
    form_dashboard = forms_dashboard.DashboardConfig()
    dashboards = visible_dashboards(_cached_dashboards())
    misc = _cached_misc()

    try:
        if not current_app.config['TESTING']:
            now = time.time()
            if now - _daemon_status_cache['ts'] > _DAEMON_STATUS_TTL:
                # Stamp the attempt BEFORE the RPC, not after it. This runs on
                # every single page render (app_context_processor), and with the
                # stamp after the call a failing daemon never advanced 'ts' --
                # so the TTL stopped working at exactly the moment it mattered
                # and every render paid the full RPC timeout again. With one
                # gunicorn worker that saturates the thread pool and takes down
                # pages that have nothing to do with the daemon.
                _daemon_status_cache['ts'] = now
                # Short timeout: rendering a page must not wait as long as an
                # actual control command is allowed to.
                control = DaemonControl(pyro_timeout=2)
                _daemon_status_cache['value'] = control.daemon_status()
            daemon_status = _daemon_status_cache['value']
        else:
            daemon_status = '0'
    except Exception as e:
        logger.debug("URL for 'inject_variables' raised and error: "
                     "{err}".format(err=e))
        # 'ts' is already stamped above, so the next render is served from
        # cache instead of blocking on the daemon again.
        _daemon_status_cache['value'] = '0'
        daemon_status = '0'

    languages_sorted = sorted(LANGUAGES.items(), key=lambda item: (item[0] != 'ko', item[1]))

    import json
    try:
        custom_theme = json.loads(misc.custom_theme_json or '{}')
    except Exception:
        custom_theme = {}

    # /custom.css 링크에 붙일 캐시 버스팅 토큰. 앱은 이 응답에 no-store 를
    # 붙이지만, 앞단 프록시가 그것을 자기 규칙으로 갈아끼우면(ai.aotinc.co.kr
    # 엣지 openresty 가 max-age=38960 으로 덮어쓴다) 브라우저는 몇 시간 동안
    # 옛 CSS 를 재사용한다. 테마를 바꿔도 화면이 그대로인 이유가 이것이었다.
    # 내용이 바뀌면 URL 자체가 바뀌므로 어떤 캐시도 옛것을 내줄 수 없다.
    try:
        _css_src = (misc.custom_theme_json or '') + (misc.custom_css or '')
        custom_css_version = hashlib.md5(
            _css_src.encode('utf-8')).hexdigest()[:8]
    except Exception:
        custom_css_version = '0'

    # nav-bar 관리 메뉴의 "업그레이드" 항목: settings/custom_ui 의 badge_upgrade
    # 배경색 밝기에 따라 텍스트를 기본/3차 색 중 무엇으로 할지 서버에서 미리 판정.
    upgrade_bg_is_light = upgrade_badge_is_light(custom_theme)

    # 키가 빠진 사본이다(get_geo_config 기본값). 이 값은 layout.html 이
    # `window.AOT_GEO_CONFIG` 로 **모든 페이지**에 심으므로, 여기에 키가 있으면
    # 아래 api_keys 픽커에 걸어 둔 권한 게이트가 무의미해진다 — 같은 함수 안에서
    # 한쪽만 막혀 있던 자리다(2026-09-08).
    from aot.aot_flask.utils.utils_geo import get_geo_config
    geo_config = get_geo_config()
    map_global_providers = geo_config.get('providers', {}) if geo_config else {}
    map_global_keys = {}

    # Each user_has_permission() call costs a User+Role query and this runs on
    # every page render, so resolve each permission once and reuse it below.
    perm_view_settings = user_has_permission('view_settings', silent=True)
    perm_edit_settings = user_has_permission('edit_settings', silent=True)
    # AI 카드의 직접 조작(켜기·끄기·값)을 그릴지 정하는 보는 사람의 권한 — 고정 페이지와 같은 `edit_controllers`. 막는 것은 서버다(이 값은 단추를 그릴지만 정한다).
    perm_edit_controllers = user_has_permission('edit_controllers', silent=True)

    # Raw API key values must never reach a page unless the viewer is allowed to
    # manage credentials — this context is injected into every template app-wide,
    # so any custom-option field named like "api_key"/"token" would otherwise leak
    # every stored key's plaintext to any logged-in user, regardless of that page's
    # own permission gate. Gated on edit rather than view permission: the picker
    # only exists to fill in a field being edited, so a read-only role (Monitor
    # has view_settings but no edit rights) has no reason to receive credentials.
    api_keys = _cached_api_keys() if (
        perm_edit_settings or perm_edit_controllers
    ) else []
    ai_settings = _cached_ai_settings()
    # 2단계("LLM 모델 작동") 여부 — "AI에게 물어보기" 류 호출 버튼(플로팅 챗,
    # 각 설정 모달의 AI Utilization 섹션, 로그뷰 AI 진단바)은 전부 이 값으로
    # 노출을 결정한다. 1단계(ai_settings.ai_enabled)만으로는 메뉴/AI 페이지
    # 접근만 열리고, 실제로 호출 가능한 버튼은 여기 안 걸리면 눌러도 서버가
    # 거부한다 — 그 불일치를 막기 위해 버튼 노출도 같은 판정을 쓴다.
    try:
        from aot.ai.services import ai_runtime_state
        ai_operational = ai_runtime_state.ai_autonomy_enabled(ai_settings)
    except Exception:
        ai_operational = False

    # MapLibre(~775KB) 전역 스택은 head 에서 동기 로드되어 렌더를 차단한다. 지도가
    # 전혀 없는 텍스트 페이지에서는 불필요하므로 끈다. 기본은 로드(True)로 두어
    # 지도 페이지/위젯의 무회귀를 보장하고(미식별 시에도 안전), 지도 템플릿이
    # 전혀 없음이 확인된 순수 텍스트 블루프린트에서만 끈다.
    # 지도 보유 블루프린트(유지): routes_geo / routes_input / routes_output /
    #   routes_function, 위젯 호스트 routes_dashboard / routes_page / routes_general.
    map_free_blueprints = {'routes_settings', 'routes_method', 'routes_scheduler'}
    try:
        needs_map = request.blueprint not in map_free_blueprints
    except Exception:
        needs_map = True

    return dict(current_user=flask_login.current_user,
                # 배터리 채널 판별/종류 목록 — 측정 설정 화면이 "배터리 종류"
                # 선택기를 **배터리 채널에만** 띄우기 위해 쓴다. 판별 규칙을
                # Jinja 에서 다시 쓰면 서버(device_link_status)와 어긋나므로
                # 같은 함수를 그대로 노출한다.
                is_battery_channel=_is_battery_channel,
                battery_type_choices=_battery_type_choices,
                needs_map=needs_map,
                geo_config=geo_config,
                custom_css=(bool(misc.custom_css) or (misc.custom_theme_json and misc.custom_theme_json != '{}')),
                custom_theme=custom_theme,
                custom_css_version=custom_css_version,
                dark_themes=THEMES_DARK,
                graph_series_palette=_graph_palette(dark=False),
                graph_series_palette_dark=_graph_palette(dark=True),
                daemon_status=daemon_status,
                dashboards=dashboards,
                form_dashboard=form_dashboard,
                hide_alert_info=misc.hide_alert_info,
                hide_alert_success=misc.hide_alert_success,
                hide_alert_warning=misc.hide_alert_warning,
                hide_ai_messages=bool(misc.hide_ai_messages),
                hide_tooltips=misc.hide_tooltips,
                host=_display_host(),
                languages=languages_sorted,
                aot_version=AOT_VERSION,
                permission_view_settings=perm_view_settings,
                permission_edit_settings=perm_edit_settings,
                permission_edit_controllers=perm_edit_controllers,
                dict_translation=TRANSLATIONS,
                settings=misc,
                template_exists=template_exists,
                themes=THEMES,
                upgrade_available=misc.aot_upgrade_available,
                upgrade_bg_is_light=upgrade_bg_is_light,
                map_global_providers=map_global_providers,
                map_global_keys=map_global_keys,
                api_keys=api_keys,
                ai_settings=ai_settings,
                ai_operational=ai_operational,
                now_timestamp=int(time.time()))


@blueprint.app_errorhandler(404)
def not_found(error):
    return render_template('404.html', error=error), 404


@blueprint.route('/favicon.png')
def favicon():
    """Return favicon image"""
    misc = Misc.query.first()

    if misc.favicon_display == 'default':
        return send_from_directory(os.path.join(PATH_STATIC, 'img'), "favicon.png")
    else:
        return send_file(
            BytesIO(misc.brand_favicon),
            mimetype='image/png'
        )


@blueprint.route('/robots.txt')
def static_from_root():
    """Return static robots.txt."""
    return send_from_directory(current_app.static_folder, request.path[1:])


@blueprint.route('/csrf-token')
def csrf_token():
    """Re-sign a fresh CSRF token for the current session.

    WTF_CSRF_TIME_LIMIT is bounded (not None) so a token embedded in a page
    left open for a long time eventually expires. generate_csrf() re-signs
    the *same* session-bound secret with a current timestamp — it doesn't
    rotate the secret or require login — so calling this periodically from
    aot-csrf-refresh.js keeps long-open pages valid without weakening
    anything. No permission check needed: refreshing a token grants nothing
    beyond what the session already had.
    """
    from flask_wtf.csrf import generate_csrf
    return {'csrf_token': generate_csrf()}


# @blueprint.route("/aot-manual_{}.pdf".format(AOT_VERSION))
# def download_pdf_manual():
#     """Return PDF Manual."""
#     path_manual = os.path.join(INSTALL_DIRECTORY, "docs")
#     return send_from_directory(path_manual, "aot-manual.pdf")


@blueprint.app_errorhandler(404)
def not_found(error):
    return render_template('404.html', error=error), 404


@blueprint.app_errorhandler(500)
def page_error(error):
    try:
        trace = traceback.format_exc()
    except Exception:
        trace = None

    try:
        lsb_release = subprocess.Popen(
            "lsb_release -irdc", stdout=subprocess.PIPE, shell=True)
        (lsb_release_output, _) = lsb_release.communicate()
        lsb_release.wait()
        if lsb_release_output:
            lsb_release_output = lsb_release_output.decode("latin1").replace("\n", "<br/>")
    except Exception:
        lsb_release_output = None

    try:
        model = subprocess.Popen(
            "cat /proc/device-tree/model && echo", stdout=subprocess.PIPE, shell=True)
        (model_output, _) = model.communicate()
        model.wait()
        if model_output:
            model_output = model_output.decode("latin1")
    except Exception:
        model_output = None

    dict_return = {
        "trace": trace,
        "version_aot": AOT_VERSION,
        "version_alembic":  ALEMBIC_VERSION,
        "lsb_release": lsb_release_output,
        "model": model_output
    }

    return render_template('500.html', dict_return=dict_return), 500
