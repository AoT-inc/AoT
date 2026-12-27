# coding=utf-8
#
#  app.py - Flask web server for AoT
#
import base64
import logging
import os
import sys
import threading
import time

import flask_login
from flask import Flask, flash, has_request_context, jsonify, redirect, request, url_for
from werkzeug.middleware.proxy_fix import ProxyFix
from sqlalchemy import event
from flask_babel import Babel, gettext
from flask_compress import Compress
from flask_limiter import Limiter
from flask_login import current_user
from flask_session import Session
from flask_talisman import Talisman

from aot.config import INSTALL_DIRECTORY, LANGUAGES, ProdConfig
from aot.databases.models import Misc, User, Widget, populate_db
from aot.databases.utils import session_scope
from aot.aot_flask import (routes_admin, routes_authentication,
                                 routes_dashboard, routes_device, routes_device_panel, routes_function,
                                 routes_general, routes_input, routes_geo,
                                 routes_method, routes_output, routes_page,
                                 routes_password_reset, routes_remote_admin,
                                 routes_settings, routes_static, routes_notes_api,
                                 routes_ai_agent, routes_tab, routes_access, routes_camera, routes_camera_driver, routes_orch_api, routes_mcp_api,
                                 routes_ai_monitoring)
from aot.aot_flask.api import api_blueprint, init_api
from aot.aot_flask.extensions import db
from aot.aot_flask.utils.utils_general import get_ip_address
from aot.aot_flask.utils import utils_geo
from aot.utils import google_oauth
from aot.utils.layouts import update_layout
from aot.utils.widgets import parse_widget_information

logger = logging.getLogger(__name__)


def _resolve_mcp_python():
    """Return the python interpreter to launch the AoT MCP server subprocess.

    The subprocess must share the Flask app's installed dependencies, so we use
    the running interpreter (sys.executable) — it is the venv python on a normal
    install. A candidate venv is only honored if it actually has site-packages;
    a bare/stale venv whose bin/python3 exists but lacks dependencies (seen in
    Docker dev where /app/env is an empty venv) would otherwise be chosen and the
    subprocess would fail with ModuleNotFoundError.
    """
    def _has_site_packages(py):
        try:
            import subprocess
            out = subprocess.run(
                [py, '-c', 'import flask_login'],
                capture_output=True, timeout=10)
            return out.returncode == 0
        except Exception:
            return False

    candidates = []
    aot_local_dir = os.environ.get('AOT_LOCAL_DIR')
    if aot_local_dir:
        candidates.append(os.path.join(aot_local_dir, 'env', 'bin', 'python3'))
    candidates.append(os.path.join(INSTALL_DIRECTORY, 'env', 'bin', 'python3'))
    for py in candidates:
        if os.path.exists(py) and _has_site_packages(py):
            return py
    return sys.executable  # same interpreter running Flask — always has the deps


def warm_start_mcp_servers(app):
    """Warm-start activated MCP server subprocesses so their tools are available
    to the AI from the very first query.

    Without this the AoT MCP server sits 'stopped' after boot; the manifest path
    deliberately refuses to start a stopped server on a request thread, so the AI
    silently gets ZERO device tools (search_devices / get_device_list /
    operate_device) until a manual restart.

    Call ONLY from the web entry (start_flask_ui) — NOT from create_app, because
    the daemon also builds an app via create_app and must not spawn these heavy
    (~186MB measured) subprocesses. **The built-in AoT server is skipped entirely**
    — its tools come from the in-process execution layer, so there is nothing to
    warm and spawning it would undo that. Runs in a daemon thread so it never blocks boot. One
    retry covers the transient 'started but not ready yet' 0-tools race."""
    import threading
    import time as _t

    def _warm():
        try:
            with app.app_context():
                from aot.databases.models.mcp_server import MCPServer
                from aot.ai.services.mcp_bridge_service import MCPBridgeService
                for srv in MCPServer.query.filter_by(is_activated=True).all():
                    # 내장 서버(AoT 자기 자신)는 예열할 프로세스가 없다. 도구
                    # 실행층이 이 프로세스 안에 있고(tool_execution) 내부 AI 는
                    # 그것을 직접 부른다 — 여기서 띄우면 없앤 subprocess(실측
                    # 186MB)가 기동 때마다 그대로 돌아온다.
                    if 'aot_mcp_server' in (srv.command or ''):
                        logger.info(
                            "[Startup] MCP '%s' 는 내장 실행층이라 예열하지 않습니다.",
                            srv.name)
                        continue
                    n = 0
                    for attempt in (1, 2):
                        try:
                            n = len(MCPBridgeService.get_tools(srv.unique_id, force_refresh=True))
                        except Exception as e:
                            logger.warning(f"[Startup] MCP warm-start error for '{srv.name}' (try {attempt}): {e}")
                            n = 0
                        if n > 0:
                            break
                        _t.sleep(2)  # let the subprocess finish its initialize handshake
                    logger.info(f"[Startup] Warm-started MCP '{srv.name}' — {n} tool(s) available to the AI.")
        except Exception as e:
            logger.warning(f"[Startup] MCP warm-start pass failed: {e}")

    threading.Thread(target=_warm, name='mcp-warmup', daemon=True).start()


def create_app(config=ProdConfig, run_scheduler=False):

    """
    Application factory:
        http://flask.pocoo.org/docs/0.11/patterns/appfactories/

    :param config: configuration object that holds config constants
    :param run_scheduler: 이 프로세스가 예약을 **실행**하는가. 기본은 False —
        데몬(aot_daemon.py)만 True 로 부른다. 이 팩토리는 웹·MCP·점검 스크립트·
        디버그 오버레이에서도 불리는데 잡스토어는 DB 하나를 공유하므로, 둘 이상이
        실행하면 같은 예약이 두 번 발화한다(장치 제어 포함). 기본을 False 로 두면
        새로 생기는 호출부가 이 인자를 몰라도 안전한 쪽으로 떨어진다.
    :returns: Flask
    """
    import aot.ai  # noqa: F401 — binds aot/tools/providers.py callbacks (tools-no-ai guard)

    app = Flask(__name__)
    app.config.from_object(config)

    # Give this process's 'aot' logger somewhere to go. Only aot_daemon.py
    # ever set this up (inline, at its own module import time) -- gunicorn
    # importing this module never does, so every logger.info()/warning()
    # anywhere under aot.* (this file included) was silently going nowhere
    # under gunicorn: with no handler anywhere in the logger's ancestry,
    # Python's handler of last resort only prints WARNING+ to stderr, so
    # even that was invisible for INFO calls specifically (2026-08-16, found
    # chasing a log line that never appeared). Idempotent, so re-entrant
    # create_app() calls (aot_mcp_server.py also calls this) are harmless.
    from aot.utils.logging_setup import configure_aot_file_logging
    configure_aot_file_logging()

    # Standardize JSON datetime serialization to UTC ISO 8601 with offset
    # (e.g. '2026-05-06T12:34:56+00:00'). Frontend converts to device/viewer TZ.
    try:
        from flask.json.provider import DefaultJSONProvider
        from datetime import datetime as _dt, date as _date, timezone as _tz

        class _AoTJSONProvider(DefaultJSONProvider):
            def default(self, obj):
                if isinstance(obj, _dt):
                    if obj.tzinfo is None:
                        obj = obj.replace(tzinfo=_tz.utc)
                    return obj.astimezone(_tz.utc).isoformat()
                if isinstance(obj, _date):
                    return obj.isoformat()
                return super().default(obj)

        app.json = _AoTJSONProvider(app)
    except Exception as _json_err:
        logger.warning("[json] AoT JSON provider init failed: %s", _json_err)

    # ProxyFix for Docker/Nginx environments
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1, x_prefix=1)
    # 도커처럼 웹 앞에 nginx 가 없을 때 `/mcp` 를 MCP 서버로 넘긴다(AOT_MCP_UPSTREAM 이 있을 때만).
    # ProxyFix 보다 바깥이라 받은 헤더를 고치지 않은 채 넘긴다 — nginx 와 같은 자리.
    from aot.aot_flask import mcp_forward
    mcp_forward.install(app)

    app.config['TEMPLATES_AUTO_RELOAD'] = app.debug
    # 1년 캐시 (버전 쿼리스트링으로 캐시 무효화)
    app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 31536000

    from sqlalchemy.pool import NullPool, QueuePool, StaticPool
    # gunicorn multi-worker: NullPool (fork 후 커넥션 공유 방지)
    # 단일 프로세스(dev/Docker): QueuePool (커넥션 재사용으로 SQLite 락 경합 해소)
    # 인메모리 SQLite: StaticPool — 커넥션마다 빈 DB 가 새로 생기므로 하나를
    #   공유해야 하고, 풀 크기 인자는 StaticPool 이 받지 않는다(pool_size 등을
    #   넘기면 create_engine 이 TypeError 로 죽는다).
    _db_uri = str(app.config.get('SQLALCHEMY_DATABASE_URI') or '')
    _is_memory_sqlite = _db_uri.startswith('sqlite') and (
        ':memory:' in _db_uri or _db_uri.rstrip('/') == 'sqlite:')
    _is_gunicorn = "gunicorn" in os.environ.get("SERVER_SOFTWARE", "") or \
                   any("gunicorn" in arg for arg in __import__("sys").argv)
    if _is_memory_sqlite:
        app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
            'connect_args': {'check_same_thread': False},
            'poolclass': StaticPool,
        }
    elif _is_gunicorn:
        app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
            'connect_args': {'timeout': 30, 'check_same_thread': False},
            'pool_pre_ping': True,
            'poolclass': NullPool,
        }
    else:
        app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
            'connect_args': {'timeout': 30, 'check_same_thread': False},
            'pool_pre_ping': True,
            'poolclass': QueuePool,
            'pool_size': 5,
            'max_overflow': 10,
            'pool_timeout': 30,
            'pool_recycle': 3600,
        }

    register_extensions(app, run_scheduler=run_scheduler)
    register_blueprints(app)
    register_widget_endpoints(app)

    from aot.aot_flask.cli_geo import register_geo_cli
    register_geo_cli(app)

    @app.after_request
    def _no_cache_html(response):
        """HTML 문서는 캐시하되 매 요청마다 서버 재검증(no-cache)하도록 강제.

        정적 자산(css/js)은 SEND_FILE_MAX_AGE_DEFAULT=1년 + ?v= 쿼리로 캐싱하지만,
        HTML 에 캐시 헤더가 없으면 브라우저가 휴리스틱으로 옛 HTML 을 보관해
        옛 ?v= 를 계속 참조 → CSS/JS 변경이 반영되지 않는 문제가 발생한다.
        HTML 에 no-cache 를 주면 항상 최신 ?v= 를 받아 정적 자산 캐시가 정확히 무효화된다.
        (no-store 가 아니라 no-cache: ETag 로 304 재검증되어 트래픽 부담은 적음.)
        """
        try:
            # 뷰가 스스로 no-store 를 건 응답은 그대로 둔다 — AI 카드 아티팩트(`/api/v1/ai-inbox/
            # <id>/artifact`)는 로그인한 사람의 비공개 HTML 이라 `private, no-store` 여야 한다.
            if response.mimetype == 'text/html' and \
                    'no-store' not in (response.headers.get('Cache-Control') or ''):
                response.headers['Cache-Control'] = 'no-cache, must-revalidate'
        except Exception:
            pass
        return response

    @app.after_request
    def _static_cache_policy(response):
        """정적 자산의 캐시 수명을 **버전 유무로** 가른다.

        `SEND_FILE_MAX_AGE_DEFAULT` 는 1년이다. 버전 쿼리가 붙은 URL 에는 그것이 맞다 —
        내용이 바뀌면 URL 이 바뀌므로 재검증이 무의미하다. 그러나 **버전이 없는 URL 은
        내용이 바뀌어도 URL 이 그대로**여서, 1년 캐시가 곧 "1년간 옛 코드 실행" 이 된다.

        2026-08-13 지도 삭제 사고가 그것이다. `geo_design.html` 이 `aot-map-data.js` 를
        버전 없이 불렀고, 08-03 에 그 파일이 바뀌었는데도(삭제 목록을 싣는 코드 추가)
        그 전에 방문한 브라우저는 서버에 묻지도 않고 옛 사본을 계속 실행했다. 같은 날
        서버가 "페이로드에 없음 = 삭제" 를 폐지한 터라, 목록을 못 싣는 옛 클라이언트의
        삭제는 **정상 응답을 받으며 아무것도 지우지 않았다.**

        버전이 없으면 오래 캐시하지 않는다. 실수를 없애지는 못하지만 **실패 반경을 1년에서
        5분으로 줄인다** — 이 한 층만 있었어도 그 사고는 나지 않았다.

        주의: Flask 는 after_request 를 **역순**으로 실행한다. 정적 응답의 Cache-Control 을
        건드리는 핸들러를 이보다 **앞서** 등록하면 이 정책을 덮어쓴다.
        """
        try:
            if request.endpoint == 'static':
                if request.args.get('v'):
                    response.headers['Cache-Control'] = \
                        'public, max-age=31536000, immutable'
                else:
                    response.headers['Cache-Control'] = \
                        'public, max-age=300, must-revalidate'
        except Exception:
            pass
        return response

    register_response_guards(app)
    register_web_presence(app)
    from aot.utils.stats_usage import register_flask_hook
    register_flask_hook(app)
    register_web_latency(app)
    register_poll_scale(app)
    register_heavy_guard(app)
    register_slow_request_log(app)

    @app.context_processor
    def inject_device_placement_summary():
        """옵션 모달 배치 요약 — 위치의 정본은 리졸버(device_location.locate)."""
        def device_placement_summary(device_id):
            try:
                from aot.space.device_location import placement_summary
                return placement_summary(device_id)
            except Exception:
                return None
        return {'device_placement_summary': device_placement_summary}

    @app.context_processor
    def inject_current_locale():
        """실제 Flask-Babel 로케일을 템플릿에 주입.

        <html lang> 표기를 session['language'] 가 아니라 get_locale() 결과
        (유저 DB → 세션 → .language → Accept-Language 순)와 일치시켜,
        선언된 lang 과 렌더링된 콘텐츠 언어 불일치로 인한 브라우저 자동번역
        팝업을 방지한다.
        """
        try:
            from flask_babel import get_locale
            locale = get_locale()
            current_locale = str(locale).replace('_', '-') if locale else 'en'
        except Exception:
            current_locale = 'en'
        return {'current_locale': current_locale}

    @app.context_processor
    def inject_system_timezone():
        """시스템 전역 기본 tz(Misc.timezone)를 템플릿에 주입 — AoTTz 의
        aot-fallback-tz meta 용. 개인 tz(current_user.timezone)가 우선이고
        이건 미로그인/미설정 + 브라우저 tz 불가일 때의 최후 폴백."""
        try:
            from aot.utils.timekit import FARM, tz_of
            return {'system_timezone': str(tz_of(FARM))}
        except Exception:
            return {'system_timezone': 'UTC'}

    @app.context_processor
    def inject_viewer_clock():
        """사람이 적고 읽는 시각의 시계 — 보는(쓰는) 사람의 시계.

        `viewer_tz_label()` 은 입력 칸 옆에 '어느 시계인지' 를 적는 데 쓴다
        ('Asia/Seoul (UTC+09:00)'). `utc_to_wall_str(dt)` 는 그 시계의 라벨 없는
        벽시계로 칸을 채운다 — 저장(utils_notes.datetime_time_to_utc)이 같은
        시계로 읽으므로 왕복이 맞는다. 둘 다 호출 때 계산한다(요청마다 사용자가
        다르다).
        """
        def viewer_tz_label():
            from aot.utils.timekit import tz_label, tz_of, VIEWER
            return tz_label(tz_of(VIEWER))

        from aot.aot_flask.utils.utils_notes import utc_to_wall_str
        return {'viewer_tz_label': viewer_tz_label,
                'utc_to_wall_str': utc_to_wall_str}

    @app.context_processor
    def inject_manual_url():
        """도움말 매뉴얼 URL을 현재 UI 언어에 맞춰 생성.

        매뉴얼(mkdocs-static-i18n)은 en=루트, ko=/ko, ja=/ja 로 발행된다.
        번역이 없는 UI 언어는 영어(루트)로 폴백한다.
        템플릿에서 manual_url('Data-Viewing/#dashboard') 형태로 사용.
        """
        MANUAL_LANGS = {'ko', 'ja'}  # en 및 그 외 = 루트(영어)
        def manual_url(path):
            try:
                from flask_babel import get_locale
                lang = str(get_locale() or 'en').split('_')[0].split('-')[0]
            except Exception:
                lang = 'en'
            prefix = '/' + lang if lang in MANUAL_LANGS else ''
            return 'https://aot-inc.github.io/AoT{}/{}'.format(prefix, path.lstrip('/'))
        return {'manual_url': manual_url}

    # ── 정적 자산 자동 버전 — url_for('static', …) 에 내용 해시를 붙인다 ──
    #
    # 손으로 ?v= 를 올리는 규약은 지킬 수 없다: 어긴 것이 화면에도 로그에도 테스트에도
    # 드러나지 않고(개발자는 늘 새 코드를 본다), 파일을 고치는 사람과 참조를 적은 사람이
    # 다르며, 한 번 놓치면 1년 캐시라 그 사용자는 1년간 옛 코드를 실행한다.
    # 2026-08-13 지도 삭제 사고가 그렇게 났다. 그래서 사람이 아니라 기계가 붙인다.
    #
    # 토큰은 **내용 해시**다. mtime 은 git pull 만 해도 바뀌어, 내용이 같은 파일까지
    # 전 사용자에게 재다운로드를 시킨다. 해시는 (mtime, size) 가 그대로면 재사용하므로
    # 파일당 프로세스 수명 동안 한 번만 계산된다(실측: 126종 3.7MB → 41.9ms, 이후
    # 페이지당 0.22ms).
    #
    # 이것이 덮는 것은 `url_for('static', …)` 뿐이다. 리터럴 "/static/…" 문자열은
    # 지나지 않으므로 `aot/scripts/check_static_cache_busting.py` 가 따로 막는다.
    _static_ver_cache = {}

    def _static_version(filename):
        path = os.path.join(app.static_folder, filename)
        try:
            st = os.stat(path)
        except OSError:
            return None          # 없는 파일은 버전 없이 — 404 는 별개 문제다
        key = (st.st_mtime, st.st_size)
        hit = _static_ver_cache.get(filename)
        if hit and hit[0] == key:
            return hit[1]
        import hashlib
        h = hashlib.md5()        # 무결성이 아니라 캐시 키다 — 속도 우선
        try:
            with open(path, 'rb') as fh:
                for chunk in iter(lambda: fh.read(65536), b''):
                    h.update(chunk)
        except OSError:
            return None
        token = h.hexdigest()[:10]
        _static_ver_cache[filename] = (key, token)
        return token

    @app.url_defaults
    def _static_cache_bust(endpoint, values):
        if endpoint != 'static':
            return
        filename = values.get('filename')
        if not filename or 'v' in values:   # 명시 지정은 존중한다
            return
        token = _static_version(filename)
        if token:
            values['v'] = token

    # JS 가 런타임에 <script>/<link> 를 만드는 자리(약 8곳)는 url_for 를 지나지 않는다.
    # 그쪽에 줄 단일 버전 값. 프로세스 시작마다 바뀌므로 배포하면 갱신된다 — 파일별
    # 해시가 아니어도 되는 이유는 이 경로가 소수이고 목적이 "배포 후 갱신" 이기 때문이다.
    from aot.config import AOT_VERSION as _AOT_VERSION
    _ASSET_BUILD_ID = '%s-%x' % (_AOT_VERSION, int(time.time()))

    @app.context_processor
    def inject_camera_event_choices():
        """trigger_camera_event 설정 줄이 쓰는 카메라·종류 선택지(필요할 때만 조회)."""
        def camera_event_choices():
            from aot.camera_drivers.trigger_camera_event import camera_choices
            return camera_choices()
        from aot.camera_drivers.capabilities import EVENT_KINDS
        return {'camera_event_choices': camera_event_choices,
                'camera_event_kinds': EVENT_KINDS}

    @app.context_processor
    def inject_user_i18n_fingerprint():
        """사용자 지정 이름 번역 사전의 캐시 지문.

        layout 이 user_strings.js 의 ?v= 에 붙인다. 번역이 하나라도 추가되면
        값이 바뀌어 브라우저가 새 사전을 받는다. 기능이 꺼져 있으면 조회조차
        하지 않는다 — 이건 모든 페이지 렌더에서 도는 경로다.

        docs/design/user-string-live-translation.md
        """
        try:
            from aot.ai.services import user_string_translator as ust
            if not ust.is_enabled():
                return {'user_i18n_fingerprint': 'off'}
            from flask_babel import get_locale
            return {'user_i18n_fingerprint':
                    ust.catalog_fingerprint(str(get_locale()))}
        except Exception:
            return {'user_i18n_fingerprint': 'off'}

    @app.context_processor
    def inject_static_build_id():
        return {'static_build_id': _ASSET_BUILD_ID}

    # 반입한 MapLibre 의 버전. layout 이 어느 파일을 싣는지와 브라우저가 무엇을
    # 할 수 있다고 믿는지가 **같은 값**이어야 하므로 한 곳에서만 답한다.
    # aot/utils/maplibre.py 참조(반입 디렉터리가 버전을 정한다).
    from aot.utils import maplibre as _maplibre

    @app.context_processor
    def inject_maplibre_version():
        return {'maplibre_version': _maplibre.bundled_version(),
                'maplibre_major': _maplibre.bundled_major(),
                'maplibre_vendor_dir': _maplibre.vendor_dir()}


    # ── Bundle asset() — content-hash cache-busting for built JS bundles ──
    # Reads static/js/dist/manifest.json (bundle name -> content hash, written by
    # tools/bundle.mjs) and returns "/static/js/dist/<name>.bundle.js?v=<hash>".
    # Eliminates manual ?v= bumping (stale-cache footgun). Usable in page
    # templates AND widget head strings (both rendered by this Jinja env).
    # 매니페스트 읽기는 aot.utils.bundle_manifest 가 한다 — /api/v1/screen/sync 가 같은 해시를
    # 화면(오래 열어 둔 탭)에 알려 주므로 출처를 하나로 둔다.
    @app.context_processor
    def inject_bundle_asset():
        from aot.utils import bundle_manifest as _bm

        def asset(name):
            base = '/static/js/dist/%s.bundle.js' % name
            h = _bm.hash_of(name)
            return ('%s?v=%s' % (base, h)) if h else base

        def bundle_manifest():
            """번들명 → 내용해시 전체. layout 이 window.AOT_BUNDLES 로 내보내,
            런타임에 <script> 를 만드는 JS(지연 로더들)도 같은 해시 URL 을 쓴다.
            그쪽은 url_for/asset 을 지나지 않아 예전엔 소스 경로를 직접 박고 있었다."""
            return dict(_bm.load())

        def twin_enabled():
            """디지털트윈(실험) 화면 게이트 — 설정 > 일반 플래그 AND 안 잠김. 꺼져 있으면 지도
            위젯이 트윈 탭·예측 레이어를 붙이지 않는다(코드는 번들에 있고 이 값이 막는다)."""
            try:
                from aot.utils.twin_config import ui_enabled
                return ui_enabled()
            except Exception:
                return False

        return {'asset': asset, 'bundle_manifest': bundle_manifest, 'twin_enabled': twin_enabled}

    # ── Google account status — used by the nav-bar "User Settings" modal
    # (Google sign-in / connect) and the login page's "Sign in with Google"
    # button. Global injection avoids threading these through every route
    # that renders layout_default.html.
    @app.context_processor
    def inject_google_account_status():
        from flask_login import current_user
        connection = None
        if current_user.is_authenticated:
            from aot.databases.models import UserCalendarConnection
            connection = (UserCalendarConnection.query
                          .filter_by(user_id=current_user.id, provider='google')
                          .first())
        return {
            'google_connection': connection,
            'google_login_configured': google_oauth.is_configured(),
        }

    @app.template_global('can_edit_human_tasks')
    def _can_edit_human_tasks():
        """사람 작업을 만들·고치·지울 수 있는가 — 화면이 그 버튼을 숨길 때만
        쓴다(서버 라우트가 따로 막는다). 편집자(`HUMAN_TASK_PERMISSION`) 아래
        역할은 보기만 한다."""
        from flask_login import current_user
        if not current_user.is_authenticated:
            return False
        try:
            from aot.ai.services.ai_scheduler_service import HUMAN_TASK_PERMISSION
            from aot.aot_flask.utils.utils_general import user_has_permission
            return bool(user_has_permission(HUMAN_TASK_PERMISSION, silent=True))
        except Exception:
            return False

    @app.template_global('user_can')
    def _user_can(permission):
        """Whether the current user's role has `permission` — for hiding a link to a
        page the role cannot open (the page's route still checks on its own)."""
        from flask_login import current_user
        if not current_user.is_authenticated:
            return False
        try:
            from aot.aot_flask.utils.utils_general import user_has_permission
            return bool(user_has_permission(permission, silent=True))
        except Exception:
            return False

    @app.template_global('disambiguated_name')
    def _disambiguated_name(row):
        """이름이 겹칠 때만 소속 탭을 덧붙인 표시용 이름.

        장치 픽커는 이름만 보여 줬다. 탭 복제가 사본 이름을 그대로 두던
        시절에 같은 이름이 여럿 생겼고, 화면에서는 구분할 방법이 전혀
        없었다(2026-08-28).
        """
        from aot.services.device_references import disambiguated_name
        return disambiguated_name(row)

    @app.template_filter('role_name')
    def role_name(name):
        """Display name of a role: built-in roles are translated, custom
        roles (named by the administrator) are shown exactly as typed."""
        from aot.config_translations import BUILTIN_ROLE_NAMES
        return BUILTIN_ROLE_NAMES.get(name, name)

    @app.template_filter('from_json_safe')
    def from_json_safe(value):
        import json
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return {}

    @app.template_filter('omit')
    def omit(value, *keys):
        """dict 에서 주어진 키를 뺀 사본. 접미사 `*` 로 접두사 매칭도 된다.

        위젯 변수를 통째로 `tojson` 하면 **설정 모달에서만 쓰는 목록**까지
        페이지 본문에 실린다 — 지도 위젯은 그렇게 실린 픽커 데이터가 위젯당
        66KB 였다(모달을 한 번도 열지 않아도). 실을 것만 남기는 대신 뺄 것을
        적는 쪽이 안전하다: 새 런타임 값이 생겨도 조용히 사라지지 않는다.
        """
        if not isinstance(value, dict):
            return value
        exact = {k for k in keys if not k.endswith('*')}
        prefixes = tuple(k[:-1] for k in keys if k.endswith('*'))
        return {k: v for k, v in value.items()
                if k not in exact and not (prefixes and k.startswith(prefixes))}

    return app


def register_extensions(app, run_scheduler=False):
    """register extensions to the app.

    run_scheduler: 이 프로세스가 예약을 **실행**하는가. create_app() 이 그대로
    넘겨준다 — 기본은 False 이고 데몬만 True 다(아래 스케줄러 초기화 참조).
    """
    app.jinja_env.add_extension('jinja2.ext.do')  # Global values in jinja

    db.init_app(app)  # Influx db time-series database

    # Enable WAL mode for SQLite concurrent access (Flask + Daemon + APScheduler)
    with app.app_context():
        @event.listens_for(db.engine, "connect")
        def _set_sqlite_wal(dbapi_connection, connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()

    init_api(app)

    app = extension_babel(app)  # Language translations
    app = extension_compress(app)  # Compress app responses with gzip
    app = extension_limiter(app)  # Limit authentication blueprint requests to 200 per minute
    app = extension_login_manager(app)  # User login management
    app = register_api_key_scope_guard(app)  # readonly API 키의 쓰기 차단
    app = extension_session(app)  # Server side session
    app = extension_csrf(app) # CSRF Protection
    app = extension_cache(app)  # API response caching

    # Phase 5 EKG: register Notes post-commit signal listener (idempotent)
    try:
        from aot.ai.services.experience_knowledge_graph import EKGService
        EKGService.register_signal_listener()
    except Exception as _ekg_init_err:
        logger.warning("[EKG] Signal listener registration failed: %s", _ekg_init_err)

    # P3: invalidate the AI system-knowledge snapshot whenever the user adds/edits/
    # removes a device/function/zone, so answers reflect the change immediately
    # instead of a stale pre-change snapshot.
    try:
        from aot.databases.change_tracking import register_change_listeners
        from aot.ai.services import system_knowledge_service as _sk
        register_change_listeners(_sk.mark_dirty)
    except Exception as _ct_init_err:
        logger.warning("[change_tracking] Listener registration failed: %s", _ct_init_err)

    # Create and populate database if it doesn't exist
    with app.app_context():
        if os.environ.get("ALEMBIC_RUNNING") != "1":
            # db.create_all() 을 여기서 무조건 부르지 않는다 — 기존 DB 가 있는데
            # SQLAlchemy 모델 메타데이터로 먼저 테이블을 만들어 버리면, alembic 이
            # 같은 테이블을 자기 DDL(정확한 인덱스 이름 등)로 만들려 할 때
            # "table already exists" 로 실패하고 alembic_version 은 갱신되지 않는다
            # — 재시도해도 영원히 같은 이유로 막힌다(2026-08-18 koat 26.08.11 업그레이드
            # 실패 + 완전 신규 설치도 동일 증상으로 재현됨, p6_37/p6_38 두 신규 테이블).
            # db.create_all() 이 필요한 경우(완전 신규 설치)와 그렇지 않은 경우를
            # 가르는 판단은 alembic_upgrade_db() 하나에게만 맡긴다.
            # Database migration on startup
            from aot.databases.models import alembic_upgrade_db
            alembic_upgrade_db(app)

            populate_db()

            # Seed AI Domain Glossary (term_alias, control_intent) within app context
            try:
                from aot.ai.services.ai_agent_service import bootstrap_ai_glossary, _warm_semantic_cache
                bootstrap_ai_glossary()
                # Semantic cache warmup also needs an app context; the module-import
                # call in initialize_engine_registry() defers to here.
                _warm_semantic_cache()
            except Exception as _bg_err:
                logger.warning("[Startup] bootstrap_ai_glossary failed: %s", _bg_err)

            # 지워진 장치의 사용자 코드 파일을 걷어낸다. 배포된 서버가 스스로
            # 낫게 하는 것이 목적이다 — 고아를 남긴 것은 코드의 잘못이므로,
            # 그 뒷정리를 운영자나 사용자에게 시켜서는 안 된다.
            from aot.utils.code_verification import purge_orphan_user_code
            purge_orphan_user_code()

            # 책임자 없는 예약에 기록으로 알 수 있는 책임자를 채운다(몇 번
            # 돌아도 같다). 예약을 실행하는 데몬만 — 여러 프로세스가 같은
            # 행을 동시에 고치지 않게. 설계 §6-2a "책임자 없는 예약".
            if run_scheduler and os.environ.get("ALEMBIC_RUNNING") != "1":
                try:
                    from aot.ai.services.ai_scheduler_service import AISchedulerService
                    AISchedulerService.backfill_job_owners()
                except Exception:
                    logger.exception("[Startup] 예약 책임자 채우기 실패")

            # Ensure AoT system MCP server entry exists and is active on every startup
            try:
                from aot.databases.models.mcp_server import MCPServer
                _aot_mcp = (
                    MCPServer.query.filter(MCPServer.command.contains('aot_mcp_server')).first()
                    or MCPServer.query.filter(MCPServer.name.ilike('%aot%')).first()
                )
                if _aot_mcp:
                    if not _aot_mcp.is_activated:
                        _aot_mcp.is_activated = True
                        db.session.commit()
                        logger.info(f"[Startup] Re-activated AoT MCP server: '{_aot_mcp.name}'")
                    
                    # [TASK_40] v29.1: Resolve the interpreter for the MCP subprocess.
                    # Must be the SAME interpreter running Flask so the subprocess shares
                    # its installed dependencies (flask_login, etc.). sys.executable is the
                    # venv python on a normal install; resolving from INSTALL_DIRECTORY/env
                    # can pick a stale/empty venv whose bin/python3 exists but has no
                    # site-packages (observed in Docker dev), causing ModuleNotFoundError.
                    python_bin = _resolve_mcp_python()
                    script_path = os.path.join(INSTALL_DIRECTORY, 'aot', 'aot_mcp_server.py')
                    _aot_mcp.command = f"{python_bin} {script_path}"
                    
                    if not _aot_mcp.scope or _aot_mcp.scope != 'general':
                        _aot_mcp.scope = 'general'
                    
                    db.session.commit()
                    logger.info(f"[Startup] Synchronized AoT MCP server command: '{_aot_mcp.command}'")
                else:
                    python_bin = _resolve_mcp_python()
                    script_path = os.path.join(INSTALL_DIRECTORY, 'aot', 'aot_mcp_server.py')
                    _aot_mcp = MCPServer(
                        name='AoT System Expert Server',
                        command=f"{python_bin} {script_path}",
                        scope='general',
                        is_activated=True
                    )
                    db.session.add(_aot_mcp)
                    db.session.commit()
                    logger.info(f"[Startup] Auto-created AoT MCP server: '{_aot_mcp.unique_id}'")
                # NOTE: the MCP subprocess is warm-STARTED in start_flask_ui.py (the
                # gunicorn entry), NOT here. create_app() also runs in the daemon
                # process, which does not serve AI chat and must not spawn a heavy
                # (~400MB) MCP subprocess. Warming only in the web entry keeps it
                # web-only. See warm_start_mcp_servers() below.
            except Exception as e:
                logger.warning(f"[Startup] AoT MCP server auto-setup failed: {e}")

            # Auto-provision AOT_MCP_API_KEY for the AoT System Expert Server.
            # This is a stdio MCP subprocess the app spawns and talks to itself
            # (see mcp_bridge_service.py / mcp_auth.authenticate_stdio) — without
            # a key in its env, every initialize handshake fails auth and the AI
            # gets 0 tools.
            #
            # 키는 **전용 서비스 계정** 명의로 발급한다. 예전에는 "키가 없는 첫
            # Admin/Editor" 를 골라 그 사람 명의로 발급했는데, 그러면 감사 로그가
            # 내부 AI 의 행위를 그 사람의 행위로 기록해 "누가 지시했는가" 가
            # 무너지고, 그 사람이 자기 키를 재발급하는 순간(api_key_hash 는 컬럼
            # 하나라 덮어쓰기다) 내부 AI 가 아무 에러 없이 도구를 전부 잃었다.
            # 자세한 배경은 mcp_auth.ensure_service_account 의 docstring 참조.
            try:
                if _aot_mcp:
                    from aot.tools.mcp_auth import ensure_service_account
                    from aot.databases.models import User
                    from aot.utils.system_pi import base64_encode_bytes
                    import base64 as _b64

                    service_user = ensure_service_account()
                    if service_user is None:
                        logger.warning(
                            "[Startup] Could not auto-provision AOT_MCP_API_KEY — no role "
                            "with edit_controllers exists to attach the service account to.")
                    else:
                        env_vars = dict(_aot_mcp.env_vars or {})
                        existing = env_vars.get('AOT_MCP_API_KEY')
                        holder = None
                        if existing:
                            try:
                                raw = _b64.b64decode(existing, validate=False)
                            except Exception:
                                raw = b''
                            holder = User.find_by_api_key(raw) if raw else None

                        # 갈아 끼우는 경우는 둘이다: 설정된 키가 유효하지 않거나,
                        # 예전 방식으로 **사람 계정** 명의로 발급돼 있는 경우.
                        # 그 사람의 api_key_hash 는 건드리지 않는다 — 본인이 외부
                        # 접속(ChatGPT/Claude 등)에 쓰고 있을 수 있고, 여기서 지우면
                        # 그쪽이 조용히 죽는다.
                        if holder is None or holder.id != service_user.id:
                            # 서비스 계정의 옛 키는 폐기하고 새로 하나만 남긴다.
                            # 사람 계정과 달리 여러 개를 들고 있을 이유가 없고,
                            # 남겨 두면 어느 것이 실제로 쓰이는 키인지 모른다.
                            for old in service_user.active_api_keys():
                                old.revoke()
                            # 내부 경로가 도구를 잃지 않게 설정 묶음으로 발급한다.
                            raw_key = service_user.issue_api_key(
                                'AoT System Expert Server',
                                tool_profile='configuration')
                            env_vars['AOT_MCP_API_KEY'] = base64_encode_bytes(raw_key)
                            _aot_mcp.env_vars = env_vars
                            db.session.commit()
                            if holder is not None:
                                logger.info(
                                    f"[Startup] AOT_MCP_API_KEY was issued in the name of the "
                                    f"human account '{holder.name}'; switched to the service "
                                    f"account '{service_user.name}'. That user's own API key "
                                    f"was left intact.")
                            else:
                                logger.info(
                                    f"[Startup] Auto-provisioned AOT_MCP_API_KEY for AoT System "
                                    f"Expert Server (service account: '{service_user.name}')")
            except Exception as e:
                logger.warning(f"[Startup] AOT_MCP_API_KEY auto-provision failed: {e}")

            # API 키 도구 묶음 — 칸(p6_75)이 생기기 전에 발급된 키에 한 번 값을
            # 채운다. 최근 90일에 설정 도구를 쓴 사람의 키는 'configuration',
            # 나머지는 'operations'. 값이 있는 키는 건드리지 않아 매 기동 불러도
            # 같다(채울 것이 없으면 조회 한 번으로 끝난다).
            try:
                from aot.tools.mcp_auth import backfill_key_tool_profiles
                backfill_key_tool_profiles()
            except Exception as e:
                db.session.rollback()
                logger.warning(f"[Startup] API key tool profile backfill failed: {e}")

            # Auto-activate InfluxDB MCP Server if measurement_db_password is set.
            # This removes the need for users to manually visit InfluxDB web UI to configure.
            try:
                from aot.databases.models.mcp_server import MCPServer
                from aot.databases.models.misc import Misc
                _settings = Misc.query.first()
                if _settings and _settings.measurement_db_password:
                    _influx_mcp = MCPServer.query.filter(
                        MCPServer.command.contains('influxdb-mcp-server')
                    ).first()
                    if _influx_mcp and not _influx_mcp.is_activated:
                        _influx_mcp.is_activated = True
                        db.session.commit()
                        logger.info(f"[Startup] Auto-activated InfluxDB MCP server (token found in misc): '{_influx_mcp.name}'")
            except Exception as e:
                logger.warning(f"[Startup] InfluxDB MCP auto-activation failed: {e}")

            # Cleanup orphaned MCPServers (no agent mapped)
            # 'general' scope = shared system server, exempt from orphan cleanup
            try:
                from aot.databases.models.mcp_server import MCPServer, AgentMCPAccess
                from aot.databases.models.ai import AIAgent
                for mcp in MCPServer.query.filter_by(is_activated=True).all():
                    if mcp.scope == 'general':
                        continue  # 공유 서버는 에이전트 매핑 없어도 유지
                    has_agent = db.session.query(AgentMCPAccess).join(
                        AIAgent, AgentMCPAccess.agent_unique_id == AIAgent.unique_id
                    ).filter(AgentMCPAccess.mcp_unique_id == mcp.unique_id).first()
                    if not has_agent:
                        mcp.is_activated = False
                        logger.info(f"Startup cleanup: deactivated orphaned MCPServer '{mcp.name}'")
                db.session.commit()
            except Exception as e:
                logger.warning(f"Startup MCP cleanup failed: {e}")

    # 예약 스케줄러. **실행하는 프로세스는 데몬 하나뿐**이고(run_scheduler=True),
    # 웹·MCP·스크립트는 등록·해제만 되는 멈춘 상태로 붙는다. 두 곳이 실행하면
    # 같은 예약이 두 번 발화하고 그 안에는 장치 제어가 들어 있다 — 근거와 함정은
    # AISchedulerService.init_app 의 독스트링에 있다.
    #
    # AOT_SKIP_SCHEDULER 는 "여기서는 실행하지 말라" 는 기존 안전 스위치라 그대로
    # 존중한다. 다만 이제 기본값이 이미 '실행 안 함' 이라, 이 변수는 데몬에서
    # 일시적으로 실행을 끄고 싶을 때만 의미가 있다.
    if os.environ.get("ALEMBIC_RUNNING") != "1":
        from aot.ai.services.ai_scheduler_service import AISchedulerService
        _execute_schedules = (run_scheduler
                              and os.environ.get("AOT_SKIP_SCHEDULER") != "1")
        AISchedulerService.init_app(app, execute=_execute_schedules)
        

    # v17.0: Memory Profiler (Phase 0 - Baseline measurement)
    # Enable via environment variable: ENABLE_MEMORY_PROFILING=1
    if os.environ.get("ENABLE_MEMORY_PROFILING") == "1":
        try:
            from aot.utils.memory_profiler import MemoryProfiler
            MemoryProfiler.start_profiling()

            # Schedule hourly snapshots
            from apscheduler.schedulers.background import BackgroundScheduler
            profiler_scheduler = BackgroundScheduler()
            profiler_scheduler.add_job(
                func=MemoryProfiler.log_snapshot,
                trigger='interval',
                hours=1,
                id='memory_profiling'
            )
            profiler_scheduler.start()
            logger.info("[MemoryProfiler] Enabled with hourly snapshots")
        except Exception as e:
            logger.warning(f"[MemoryProfiler] Failed to initialize: {e}")

    # [Security] Initialize Talisman with robust defaults
    # CSP: Using 'self' as base, keeping '*' for legacy widget compatibility
    csp = {
        'default-src': ["'self'", '*', "'unsafe-inline'", "'unsafe-eval'"],
        'img-src': ["'self'", '*', 'data:', 'blob:', 'rtsp:', 'rtsps:'],
        # font-src must be explicit: CSP '*' does NOT match the 'data:' scheme, so
        # base64-embedded fonts (e.g. FullCalendar's IcoMoon icon font on /scheduler)
        # would fall back to default-src and be blocked without 'data:' here.
        'font-src': ["'self'", '*', 'data:'],
        'style-src': ["'self'", '*', "'unsafe-inline'"],
        'script-src': ["'self'", '*', "'unsafe-inline'", "'unsafe-eval'"],
        'connect-src': ["'self'", '*', 'rtsp:', 'rtsps:'],
        'media-src': ["'self'", '*', 'data:', 'blob:', 'rtsp:', 'rtsps:'],
        'worker-src': ["'self'", '*', 'blob:']
    }

    force_https = False
    # Skip reading Misc during Alembic runs (schema may be mid-upgrade)
    if os.environ.get("ALEMBIC_RUNNING") != "1":
        # Check user option to force all web connections to use SSL
        # Fail if the URI is empty (pytest is running)
        if app.config['SQLALCHEMY_DATABASE_URI'] != 'sqlite://':
            with session_scope(app.config['SQLALCHEMY_DATABASE_URI']) as new_session:
                misc = new_session.query(Misc).first()
                if misc:
                    update_layout(misc.custom_layout)
                    force_https = misc.force_https

    # CSRF 토큰 만료를 없애는 대신 넉넉히 늘리고(12시간), aot-csrf-refresh.js가
    # 20분마다 재서명된 토큰으로 갱신해 실제로 이 한계에 닿지 않게 한다.
    # (과거엔 기본값 3600s → 1시간 후 저장 시 오류가 나서 아예 None으로 없앴으나,
    # 무기한 토큰은 유출 시 영구히 유효하다는 문제가 있다.)
    app.config['WTF_CSRF_TIME_LIMIT'] = 12 * 60 * 60

    # Disable force_https and adjust cookies for Docker environment — unless
    # AOT_BEHIND_TLS=1 says otherwise.
    #
    # 이 컨테이너가 nginx proxy manager 같은 리버스 프록시 뒤에서 https 로만
    # 서비스되는 설치본(ai.aotinc.co.kr, NAS 데모 등)이면 AOT_BEHIND_TLS=1 을
    # 준다. 기본은 꺼짐 — Docker 설치본 중에는 LAN에서 http 로 직접 붙는 쪽
    # (lite 장비 등)이 더 많고, 그런 곳에서 켜면 브라우저가 Secure 쿠키를
    # http 로는 돌려보내지 않아 로그인이 그 자리에서 깨진다.
    #
    # 앞단 ProxyFix(x_proto=1, 위 참고)가 리버스 프록시의 X-Forwarded-Proto 를
    # request.is_secure 로 풀어 주므로, 프록시가 그 헤더를 보내는 한 아래
    # WTF_CSRF_SSL_STRICT(Referer 가 https 인지 검사)도 정상 동작한다. 프록시가
    # 그 헤더를 안 보내면 모든 요청이 "http로 온 것"처럼 보여 세션이 저장되지
    # 않거나 CSRF 검증이 계속 실패한다 — 배포 전 로그인·폼 제출로 반드시 확인.
    from aot.config import DOCKER_CONTAINER
    behind_tls = os.environ.get('AOT_BEHIND_TLS') == '1'
    if DOCKER_CONTAINER and not behind_tls:
        force_https = False
        app.config['SESSION_COOKIE_SECURE'] = False
        app.config['WTF_CSRF_SSL_STRICT'] = False
        app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    elif behind_tls:
        app.config['SESSION_COOKIE_SECURE'] = True
        app.config['WTF_CSRF_SSL_STRICT'] = True
        app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

    # "90일간 유지"(remember_token)에도 세션 쿠키와 같은 Secure 를 적용한다.
    #
    # Talisman 의 `session_cookie_secure` 는 이름 그대로 **세션 쿠키만** 건드린다.
    # 그래서 force_https 를 켠 HTTPS 서버에서 session 에는 Secure 가 붙는데
    # remember_token 에는 안 붙는 상태였다(2026-08-12 실측) — **가장 오래 사는
    # 자격증명이 가장 약하게 보호되던 셈**이다. 90일짜리 토큰이 평문 HTTP 요청
    # 한 번(주소창에 http:// 를 치거나, 혼합 콘텐츠, 다운그레이드 유도)에 그대로
    # 실려 나간다. 세션 쿠키는 Secure 라 안 나가는데 이쪽만 나간다.
    #
    # behind_tls 는 force_https(admin 의 "Force HTTPS" 설정)와 별개로도 켤 수
    # 있어야 한다 — 관리자가 그 체크박스를 안 켜 놨어도, https 전용 설치본이면
    # remember 쿠키는 항상 Secure 여야 한다.
    app.config['REMEMBER_COOKIE_SECURE'] = force_https or behind_tls

    # force_https above already accounts for the user's Misc.force_https
    # setting (General Settings → "Force HTTPS") and the Docker override —
    # previously this was computed and then discarded here, so the setting
    # had no effect regardless of what the admin chose in the UI.
    Talisman(app,
             content_security_policy=csp,
             force_https=force_https,
             strict_transport_security=force_https,
             session_cookie_secure=force_https,
             session_cookie_http_only=True,
             frame_options='SAMEORIGIN')

    # The policy above blocks nothing that matters (`*` + unsafe-inline/eval).
    # Send the strict target policy as report-only and log what it would block,
    # so it can be enforced later without breaking pages (aot_flask/csp_report.py).
    from aot.aot_flask import csp_report
    from aot.aot_flask.extensions import csrf
    csp_report.install(app, csrf=csrf)


def register_blueprints(app):
    """register blueprints to the app."""
    app.register_blueprint(routes_admin.blueprint)  # register admin views
    app.register_blueprint(routes_authentication.blueprint)  # register login/logout views
    app.register_blueprint(routes_password_reset.blueprint)  # register password reset views
    app.register_blueprint(routes_dashboard.blueprint)  # register dashboard views
    app.register_blueprint(routes_function.blueprint)  # register function views
    app.register_blueprint(routes_general.blueprint)  # register general routes
    app.register_blueprint(routes_device.blueprint)  # register device routes
    app.register_blueprint(routes_device_panel.blueprint)  # device panels (장치 화면)
    app.register_blueprint(routes_input.blueprint)  # register input routes
    app.register_blueprint(routes_method.blueprint)  # register method views
    app.register_blueprint(routes_output.blueprint)  # register output views
    app.register_blueprint(routes_page.blueprint)  # register page views
    app.register_blueprint(routes_remote_admin.blueprint)  # register remote admin views
    app.register_blueprint(routes_settings.blueprint)  # register settings views
    app.register_blueprint(routes_geo.blueprint)  # register geo views
    app.register_blueprint(routes_static.blueprint)  # register static routes
    app.register_blueprint(routes_notes_api.blueprint)  # register notes api routes
    app.register_blueprint(routes_ai_agent.blueprint)  # register ai agent routes
    app.register_blueprint(routes_tab.blueprint)  # register tab routes
    app.register_blueprint(routes_access.blueprint)  # 그룹 부여(자원 쪽 편집)
    app.register_blueprint(routes_camera.blueprint)  # register camera routes
    app.register_blueprint(routes_camera_driver.blueprint)  # camera driver (VIGI) routes
    app.register_blueprint(routes_orch_api.blueprint)  # register orch api routes
    app.register_blueprint(routes_mcp_api.blueprint)   # register mcp api routes
    app.register_blueprint(routes_ai_monitoring.ai_monitoring_bp)  # register ai monitoring routes
    from aot.aot_flask import routes_ai_api, routes_locale_api, routes_scheduler, routes_ai_context, routes_integrations
    app.register_blueprint(routes_ai_api.blueprint)  # register ai api routes
    app.register_blueprint(routes_ai_context.blueprint)  # register ai context routes
    app.register_blueprint(routes_locale_api.blueprint)  # register locale api routes
    app.register_blueprint(routes_scheduler.blueprint)  # register scheduler routes
    app.register_blueprint(routes_integrations.blueprint)  # register external integrations (Google Calendar OAuth)
    from aot.aot_flask import routes_mcp_auth
    app.register_blueprint(routes_mcp_auth.blueprint)  # 외부 MCP 인증 설정·계정 연결
    from aot.aot_flask import routes_oauth_embedded
    app.register_blueprint(routes_oauth_embedded.blueprint)  # 내장 OAuth 인가 서버(설정에서 켠 경우만 응답)
    from aot.aot_flask import routes_screen_api
    app.register_blueprint(routes_screen_api.blueprint)  # 외부 AI 화면 연동 동기화
    from aot.aot_flask import routes_ai_inbox_api
    app.register_blueprint(routes_ai_inbox_api.blueprint)  # AI 수신함(자막 카드) 목록·읽음·닫기
    from aot.aot_flask.routes_ai_library import ai_library_bp
    app.register_blueprint(ai_library_bp)  # register ai library routes
    from aot.aot_flask import routes_notice
    app.register_blueprint(routes_notice.blueprint)  # register notice board routes
    from aot.aot_flask import routes_legal
    app.register_blueprint(routes_legal.blueprint)  # register public legal pages (privacy/terms)


def register_widget_endpoints(app):
    if app.config['TESTING']:  # TODO: Add pytest endpoint test and remove this
        return

    try:
        dict_widgets = parse_widget_information()
    except Exception:
        logger.exception("register_widget_endpoints: parse_widget_information failed")
        return

    # Register endpoints for ALL widget types, not only those currently present in
    # the dashboard DB. Previously this was gated on the Widget table at startup, so
    # a widget added after the last restart would 404 on its endpoints until the next
    # restart. Each endpoint is added independently so one failure can't abort the rest.
    added = 0
    for each_widget_type, info in dict_widgets.items():
        if not isinstance(info, dict) or 'endpoints' not in info:
            continue
        for ep in info['endpoints']:
            try:
                rule, endpoint, view_func, methods = ep
            except Exception:
                logger.warning(
                    "register_widget_endpoints: malformed endpoint in %s: %r",
                    each_widget_type, ep)
                continue
            if endpoint in app.view_functions:
                continue
            try:
                app.add_url_rule(rule, endpoint, view_func, methods=methods)
                added += 1
            except Exception:
                logger.exception(
                    "register_widget_endpoints: failed to add %s (%s) for %s",
                    endpoint, rule, each_widget_type)
    logger.info("register_widget_endpoints: registered %d widget endpoint(s).", added)

    # 위젯이 "웹 앱이 뜬 뒤 할 일" 을 선언하면 **늦춰서, 배경에서** 부른다 — 기동을
    # 막지도 깨뜨리지도 않는다(예: 타이머 위젯이 재시작 전의 실행을 잇는 것).
    for each_widget_type, info in dict_widgets.items():
        hook = info.get('on_web_start') if isinstance(info, dict) else None
        if not callable(hook):
            continue
        try:
            timer = threading.Timer(15.0, hook)
            timer.daemon = True
            timer.start()
        except Exception:
            logger.exception(
                "register_widget_endpoints: on_web_start for %s failed", each_widget_type)


def extension_babel(app):
    def get_locale():
        # Check if a user is logged in and a language is set
        try:
            user = User.query.filter(
                User.id == flask_login.current_user.id).first()
            if user and user.language != '':
                for key in LANGUAGES:
                    if key == user.language:
                        return key
        except AttributeError:  # Bypass endpoint test error "'AnonymousUserMixin' object has no attribute 'id'"
            pass

        # Check the session for a language
        try:
            from flask import session
            if session.get("language") and session['language'] in LANGUAGES:
                return session['language']
        except Exception:
            pass

        # Check for the presence of AoT/.language with a language
        try:
            lang_path = os.path.join(INSTALL_DIRECTORY, ".language")
            if os.path.exists(lang_path):
                with open(lang_path) as f:
                    language = f.read().split(":")[0]
                    if language and language in LANGUAGES:
                        return language
        except Exception:
            pass

        # 요청 밖(트윈·데몬처럼 앱 문맥만 있는 곳)에는 Accept-Language 가 없다 — None 이면 Babel 이 기본 언어를 쓴다.
        if not has_request_context():
            return None
        return request.accept_languages.best_match(LANGUAGES.keys())

    def get_timezone():
        # Check if a timezone is set in the Misc database
        try:
            from aot.databases.models import Misc
            misc = Misc.query.first()
            if misc and misc.timezone:
                return misc.timezone
        except Exception:
            pass
        return 'UTC'

    babel = Babel(app, locale_selector=get_locale, timezone_selector=get_timezone)
    return app


def extension_compress(app):
    compress = Compress()
    compress.init_app(app)
    return app


def extension_limiter(app):
    def get_key_func():
        """Custom key_func for flask-limiter to handle both logged-in and logged-out requests."""
        if get_ip_address():
            str_return = get_ip_address()
        else:
            str_return = '0.0.0.0'
        if current_user and hasattr(current_user, 'name'):
            str_return += f'/{current_user.name}'
        return str_return

    limiter = Limiter(
        app=app,
        key_func=get_key_func,
        headers_enabled=True,
    )
    limiter.limit("300/hour")(routes_authentication.blueprint)
    # newremote() issues a new RemoteAccessToken per call (rare, sensitive —
    # an admin adding a remote host) — matches the password-reset endpoint's
    # own "rare and sensitive" limit below rather than the blueprint default.
    limiter.limit("20/hour")(routes_authentication.newremote)
    # remote_admin_login/remote_auth are called once per configured remote
    # host on every load of /remote/setup or /remote/input, so the blueprint
    # default is too tight for real multi-host use. The credential itself is
    # now a 256-bit issued token (see RemoteAccessToken), so this limit is
    # defense-in-depth against abuse/DoS, not brute-force protection — no
    # need for the old exempt()-then-3000/hour override.
    limiter.limit("1000/hour")(routes_authentication.remote_admin_login)
    limiter.limit("1000/hour")(routes_authentication.remote_auth)
    limiter.limit("20/hour")(routes_password_reset.blueprint)
    limiter.limit("200/minute")(api_blueprint)
    # 상담용 필지 조회는 호출 한 번이 외부(VWorld) 호출을 3~7번 부른다 — 블루프린트 기본보다 촘촘히.
    from aot.aot_flask.api.consult import limit_consult_parcel
    limit_consult_parcel(limiter, app)
    # 내장 인가 서버는 인터넷에 열리는 경로다. 서비스(claude.ai)가 대신 부르는 경로는 키가 서비스의 공유 주소라
    # 넉넉히, 등록은 한 번이면 되니 촘촘히 둔다. 로그인 시도 횟수는 위 routes_authentication 의 제한이 그대로 맡는다.
    from aot.aot_flask import routes_oauth_embedded
    limiter.limit("600/hour")(routes_oauth_embedded.blueprint)
    limiter.limit("30/hour")(routes_oauth_embedded.register)

    # Register a user-friendly handler for 429 responses so browsers receive
    # a redirect to the login page instead of a bare 429 body.
    @app.errorhandler(429)
    def too_many_requests(e):
        from flask import request as _req, redirect as _redir, url_for as _url_for, jsonify as _jsonify
        retry_after = getattr(e, 'retry_after', None)
        logger.warning("Rate limit exceeded: %s %s (retry_after=%s)", _req.method, _req.path, retry_after)
        if _req.path.startswith('/api/'):
            resp = _jsonify({'error': 'Too Many Requests', 'retry_after': str(retry_after)})
            resp.status_code = 429
            if retry_after:
                resp.headers['Retry-After'] = str(retry_after)
            return resp
        # For browser requests, redirect to login with a flash message
        from flask import flash as _flash
        _flash("서버 요청이 너무 많습니다. 잠시 후 다시 시도해주세요.", "error")
        return _redir(_url_for('routes_authentication.login_check'))

    return app


# Passing the API key in the query string (?api_key=…) is deprecated: it leaks
# the credential into web-server access logs, reverse-proxy logs and Referer
# headers — the same class of problem the Remote Admin rewrite removed. The
# header forms (X-API-KEY / Authorization: Basic) are unaffected.
#
# It stays supported for now because docs/API.md has advertised it, so removing
# it outright could break integrations we can't see. This records who is still
# using it so the removal can be made on evidence rather than a guess.
_API_KEY_URL_AUDIT_INTERVAL = 3600  # seconds, per (user, ip)
_api_key_url_last_audit = {}


def _warn_api_key_in_url(req, user):
    """Log (and periodically audit) a successful auth via ?api_key=…"""
    try:
        ip = (req.environ.get('HTTP_X_FORWARDED_FOR')
              or req.remote_addr or 'unknown')
        if ',' in ip:
            ip = ip.split(',')[0].strip()

        logger.warning(
            "DEPRECATED: API key supplied in the URL query string "
            "(user=%s ip=%s path=%s agent=%s). Use the X-API-KEY header "
            "instead — query strings end up in access logs and Referer headers.",
            user.name, ip, req.path, req.headers.get('User-Agent', '')[:120])

        # The logger line is per-request; the audit entry is throttled so a
        # polling integration can't fill the audit table with one row per poll.
        import time as _time
        key = (user.id, ip)
        now = _time.monotonic()
        last = _api_key_url_last_audit.get(key, 0)
        if now - last >= _API_KEY_URL_AUDIT_INTERVAL:
            _api_key_url_last_audit[key] = now
            from aot.utils import audit
            from aot.utils.audit import audit_log
            audit_log(audit.API_KEY_URL_AUTH, user_id=user.id,
                      username=user.name, ip_address=ip,
                      detail='deprecated URL query-string auth; path={} agent={}'.format(
                          req.path, req.headers.get('User-Agent', '')[:120]))
    except Exception:
        # Never let deprecation bookkeeping break authentication.
        logger.exception("Failed to record deprecated URL api_key usage")


#: 상태를 바꾸지 않는 HTTP 메서드.
_SAFE_METHODS = frozenset(('GET', 'HEAD', 'OPTIONS'))

#: 메서드는 POST 지만 읽기 전용인 경로. 여기 없는 POST/PUT/PATCH/DELETE 는
#: readonly 키에서 거부된다.
#:
#: `/data_batch` 는 대시보드가 여러 측정을 한 번에 조회하려고 만든 것이라 본문이
#: 필요해 POST 일 뿐, 아무것도 바꾸지 않는다(routes_general.py 참조). 원격 AoT
#: 수집도 이 경로로 값을 받아오므로 여기서 막으면 수집 전용 키가 성립하지 않는다.
#:
#: `/api/consult/parcel` 은 주소 하나로 필지 도형을 외부(VWorld)에서 받아 응답으로만
#: 돌려준다. 본문이 필요해 POST 일 뿐 DB 에 쓰지 않는다(api/consult.py).
#:
#: **경로를 추가할 때는 그 핸들러가 정말 아무것도 쓰지 않는지 본문을 읽고 확인할
#: 것.** 이 목록이 스코프의 유일한 구멍이다.
_READONLY_POST_PATHS = frozenset(('/data_batch', '/api/consult/parcel'))

#: 메서드는 GET 이지만 상태를 바꾸는 엔드포인트(`request.endpoint` 이름). 화면의
#: 링크·위젯이 세션 쿠키로 부르는 옛 경로들이다. API 키로 온 요청에서는 이것들을
#: **쓰기로 본다** — 메서드만 보면 readonly·device 키로 출력을 켜고 데몬을 재시작할
#: 수 있었다(2026-12-19 권한 감사 H-1, `test_permission_audit_2612.py`).
#:
#: 세션 로그인과 full 키는 영향이 없다(가드는 readonly·device 키에서만 거부한다).
#: **GET 으로 상태를 바꾸는 라우트를 새로 만들면 여기에 넣을 것** —
#: `test_permission_audit_2612.py::TestWriteGetRegistryIsComplete` 가 빠진 것을 잡는다.
_WRITES_ON_GET_ENDPOINTS = frozenset((
    'routes_general.output_mod',                 # 출력 켜기·끄기
    'routes_general.computer_command',           # /systemctl — 재부팅·종료·데몬 재시작
    'routes_general.widget_execute',             # 위젯 코드를 데몬에서 실행
    'routes_method.method_delete',               # Method 삭제
    'routes_function.sequence_activate_toggle',  # 시퀀스 켜기·끄기
    'pid_mod_unique_id',                         # PID 위젯 — 켜기·끄기·멈춤·재개
    'aot_controller_activate_deactivate',        # 컨트롤러 위젯 — 켜기·끄기
    'sequence_func_activate_toggle',             # 시퀀스 위젯 — 켜기·끄기
    'sequence_func_toggle_details',              # 시퀀스 위젯 — 표시 옵션 저장
    'camera_acquire_image',                      # 카메라 촬영(장비 동작 + 파일 쓰기)
))


def _raw_api_keys_from_request(req):
    """요청이 실어 온 API 키 후보(평문 bytes)를 순서대로 내놓는다.

    `load_user_from_request` 와 스코프 가드가 **같은 규칙**으로 키를 읽어야
    한다. 두 곳이 서로 다른 경로를 보면, 가드가 못 보는 경로로 들어온 키는
    스코프 없이 통과한다.
    """
    candidates = []

    raw = req.args.get('api_key')
    if raw:
        candidates.append(raw.replace(' ', '+'))

    auth = req.headers.get('Authorization') or ''
    if auth.startswith('Basic '):
        candidates.append(auth[len('Basic '):])
    elif auth.startswith('Bearer '):
        candidates.append(auth[len('Bearer '):])

    header = req.headers.get('X-API-KEY')
    if header:
        candidates.append(header)

    for value in candidates:
        try:
            yield base64.b64decode(value)
        except Exception:
            continue


def register_api_key_scope_guard(app):
    """readonly 키로 들어온 요청에서 상태 변경을 막는다.

    장치 연결 키(`device`)도 읽기 전용으로 시작하고, `device_scope_allows()` 가
    허락한 출력 조작 요청만 통과시킨다(user_api_key.SCOPE_DEVICE).

    **역할(role) 권한 검사보다 앞단에서 막는 이유**: `user_has_permission()` 은
    라우트가 스스로 불러야 효력이 있다. 부르지 않는 라우트가 하나라도 있으면
    그 경로로 스코프가 뚫린다. 게다가 API 키 인증은 `/api/` 뿐 아니라
    `@login_required` 가 붙은 **모든** 라우트에 통하므로 검사 대상이 앱 전체다.
    HTTP 메서드는 라우트가 무엇을 하든 요청 자체에 실려 오므로, 여기서 한 번
    거르는 편이 빠짐없이 막힌다.

    세션(쿠키)으로 로그인한 사용자는 영향을 받지 않는다 — 요청에 API 키가 없으면
    가드는 아무 일도 하지 않는다.

    GET 은 여기서 키 행을 찾지 않는다(측정값 폴링마다 쿼리 한 번이 늘기 때문).
    예외는 GET 으로 상태를 바꾸는 엔드포인트(`_WRITES_ON_GET_ENDPOINTS`)뿐이다.
    카메라 읽기 경로는 `access.camera_share` 가 필요할 때만 찾고 요청 안에서 한 번만
    조회한다.
    """
    @app.before_request
    def _enforce_api_key_scope():
        if (request.method in _SAFE_METHODS
                and request.endpoint not in _WRITES_ON_GET_ENDPOINTS):
            return None
        if request.path in _READONLY_POST_PATHS:
            return None

        try:
            from aot.databases.models.user_api_key import UserAPIKey, device_scope_allows
            for raw_key in _raw_api_keys_from_request(request):
                row = UserAPIKey.find_active(raw_key)
                if row is None:
                    continue
                # 라우트가 키 범위를 볼 수 있게 이 요청 한 번만 담는다(camera_share).
                from aot.aot_flask.access import camera_share
                camera_share.remember_key_row(row)
                if not row.is_readonly:
                    return None          # 정상 권한 키 — 통과
                if row.is_device_link and device_scope_allows(
                        request.method, request.path):
                    return None          # 장치 연결 키의 출력 조작 — 통과(역할·그룹 검사는 라우트가 한다)
                logger.warning(
                    "Read-only API key '%s' (user_id=%s) attempted %s %s",
                    row.name or row.unique_id[:8], row.user_id,
                    request.method, request.path)
                # 읽기 GET 은 통과한다 — 막는 것은 바꾸는 요청(POST 등)과 상태를
                # 바꾸는 GET 경로(_WRITES_ON_GET_ENDPOINTS)다. 문구도 그렇게 말한다.
                from flask_babel import gettext as _t
                message = _t('This API key is read-only. It can read data but '
                             'cannot make changes, including GET routes that '
                             'change something.')
                if request.path.startswith('/api/'):
                    return jsonify({'error': 'Forbidden', 'message': message}), 403
                return message, 403
        except Exception:
            # 가드가 죽어서 요청이 통과하면 스코프가 없는 것과 같다. 다만 여기서
            # 예외를 올리면 앱 전체가 500 이 되므로, 로그를 남기고 거부한다 —
            # 키를 못 읽었으면 애초에 이 요청은 세션 로그인일 가능성이 높지만,
            # 확신할 수 없을 때 통과시키는 쪽을 택하지 않는다.
            logger.exception("API key scope guard failed; denying the request")
            return jsonify({'error': 'Forbidden'}), 403

        return None

    return app


def _never_share_cache_a_response_that_sets_a_cookie(response):
    """`Set-Cookie` 가 실린 응답은 절대 공유 캐시에 들어가면 안 된다.

    들어가면 그 안에 박힌 **세션 ID 가 모든 클라이언트에게 배포된다.** 뒤에
    오는 사람은 앞사람의 세션을 그대로 물려받아 앞사람 계정으로 로그인된
    상태가 되고, 마지막으로 캐시에 들어간 사람이 전원의 신원이 된다.
    기기도 브라우저도 다른데 신원이 함께 바뀌는 증상이 이것이다.

    실제로 그 상태였다(2026-08-12):
      /favicon.png → `Cache-Control: public, max-age=31536000` + Set-Cookie
      /custom.css  → 앱은 no-store 를 붙였지만 엣지(openresty)의 `expires`
                     규칙이 `max-age=66131` 로 덮어써서 공개 캐시 가능해짐
    둘 다 `/static/` 밖의 Flask 라우트라 세션이 열리고, 렌더 도중 폼
    인스턴스화(CSRF 토큰 생성)로 세션이 수정돼 Set-Cookie 가 붙었다.

    개별 라우트를 하나씩 고치는 것으로는 부족하다 — 새 라우트가 하나만
    어긋나도 같은 사고가 재발하고, 증상이 "가끔 남의 계정으로 보인다" 라
    원인에 도달하기까지 오래 걸린다. 그래서 **출구에서 한 번에** 막는다.
    여기서 강제하는 것은 캐시 공유 금지뿐이고, 캐시 여부 자체는 각 라우트가
    정한 값을 존중한다(private 은 브라우저 개인 캐시는 계속 허용한다).

    **주의: 엣지/nginx 의 `expires` 지시자는 이 헤더를 통째로 덮어쓴다.**
    서버 쪽에서 `.css`/`.png` 에 일괄 `expires` 를 걸어 두면 여기서 무엇을
    붙이든 소용없다 — 그래서 자산 라우트는 애초에 Set-Cookie 를 내보내지
    않도록 `extension_session()` 에서 세션-생략/읽기전용으로 분류한다.
    """
    try:
        if 'Set-Cookie' not in response.headers:
            return response
        cc = response.cache_control
        if cc.public:
            cc.public = False
        if not (cc.private or cc.no_store):
            cc.private = True
    except Exception:
        pass
    return response


def register_response_guards(app):
    """응답 출구 가드 등록 (테스트에서 단독으로 붙일 수 있도록 분리)."""
    app.after_request(_never_share_cache_a_response_that_sets_a_cookie)
    return app


# 느린 요청 로그 기준(ms). 0 이하면 끈다. 환경변수 AOT_SLOW_REQUEST_MS 로 바꾼다.
_SLOW_REQUEST_DEFAULT_MS = 500


def register_slow_request_log(app):
    """느린 요청만 한 줄로 남긴다 (메서드·경로·상태·소요 ms).

    gunicorn 접근 로그를 켜면 모든 요청이 쌓여 양이 폭증하고, 정작 필요한 것은
    "어느 화면이 느린가" 하나다. 임계값(기본 500ms)을 넘은 요청만 남기므로 평소
    로그는 거의 늘지 않는다.

    **쿼리 문자열은 남기지 않는다** — 검색어·좌표·토큰이 URL 에 실리는 경로가
    있다. 경로(`request.path`)와 메서드·상태·시간만 기록한다. `/static/` 은
    nginx 가 직접 서빙하거나 정적 캐시 대상이라 제외한다.
    """
    try:
        threshold_ms = float(os.environ.get('AOT_SLOW_REQUEST_MS',
                                            _SLOW_REQUEST_DEFAULT_MS))
    except ValueError:
        threshold_ms = float(_SLOW_REQUEST_DEFAULT_MS)
    if threshold_ms <= 0:
        return app

    @app.before_request
    def _slow_request_start():
        request.environ['aot.request_t0'] = time.monotonic()

    @app.after_request
    def _slow_request_log(response):
        try:
            t0 = request.environ.get('aot.request_t0')
            if t0 is None or request.path.startswith(('/static/', '/video_feed')) or (
                    request.path.startswith('/api/cameras/shared/') and request.path.endswith('/stream')):
                return response
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            if elapsed_ms >= threshold_ms:
                logger.warning("[slow-request] %s %s -> %s %.0fms",
                               request.method, request.path,
                               response.status_code, elapsed_ms)
        except Exception:
            pass
        return response
    return app


def register_web_latency(app):
    """모든 요청의 소요 시간을 워커별로 모아 최근 1분 p50·p95 를 남긴다.

    자원 압박 판정(`utils.resource_pressure`)의 웹 쪽 신호다. 느린 요청 로그와 달리
    끌 수 없게 따로 건다(그 로그는 `AOT_SLOW_REQUEST_MS=0` 이면 등록조차 안 된다).
    요청마다 하는 일은 사전에 시작 시각을 넣고 빼는 것뿐이고, 파일은 워커의 배경
    스레드가 5초에 한 번 쓴다. 끝은 teardown 에서 잡는다 — 예외로 끝난 요청도 센다.

    재는 것은 폴링·API 처럼 "가벼워야 할" 요청뿐이다. 페이지(문서) 렌더와 로그인은
    원래 느려서(대시보드 렌더 수백 ms, 비밀번호 해시 0.5~1초) 넣으면 한 사람이 화면을
    열기만 해도 '주의' 가 된다(S2 실측, 26-11-08). 시작 때 요청 머리로 거르고
    (`web_latency.is_excluded`), 끝날 때 응답이 페이지 크기의 HTML 이면 마저 버린다
    (`web_latency.is_page_response` — 문자열을 돌려주는 폴링도 text/html 이라 크기로 가른다).
    """
    from aot.utils import web_latency

    @app.before_request
    def _web_latency_start():
        try:
            if not web_latency.is_excluded(request.path, request.headers):
                request.environ['aot.web_latency_token'] = web_latency.begin()
                request.environ['aot.web_latency_fetch'] = web_latency.is_fetch(request.headers)
        except Exception:
            pass

    @app.after_request
    def _web_latency_mark_page(response):
        try:
            if web_latency.is_page_response(request.environ.get('aot.web_latency_fetch'),
                                            response.mimetype, response.content_length):
                request.environ['aot.web_latency_page'] = True
        except Exception:
            pass
        return response

    @app.teardown_request
    def _web_latency_end(_exc):
        try:
            web_latency.end(request.environ.pop('aot.web_latency_token', None),
                            keep=not request.environ.get('aot.web_latency_page'))
        except Exception:
            pass
    return app


def register_poll_scale(app):
    """응답마다 서버의 압박 단계를 폴링 배율로 알린다(`X-AoT-Poll-Scale: 1|2|4`).

    화면의 전역 폴링 관리자(aot-poll-visibility.js)가 이 값을 반복 타이머 전부에 곱한다
    — 위젯을 고치지 않고 서버가 바쁠 때 요청 수 자체를 줄인다(R4a). 출력·PID 처럼
    조작 결과를 곧바로 보여야 하는 위젯은 화면 쪽에서 뺀다.

    요청 스레드에서는 판정을 **계산하지 않는다**(`resource_pressure.peek`) — 파이에서는
    vcgencmd 가 최대 2초 걸릴 수 있다. 판정은 워커마다 첫 요청 때 띄우는 표본 스레드가
    5초마다 이어 간다(gunicorn 은 fork 하므로 워커에서 띄워야 산다).
    """
    from aot.utils import resource_pressure

    @app.before_request
    def _poll_scale_sampler():
        try:
            resource_pressure.start_sampler()
        except Exception:
            pass

    @app.after_request
    def _poll_scale_header(response):
        try:
            if not request.path.startswith('/static/'):
                snap = resource_pressure.peek()
                if snap is not None:
                    response.headers[resource_pressure.POLL_SCALE_HEADER] = \
                        str(resource_pressure.poll_scale(snap))
        except Exception:
            pass
        return response
    return app


#: 과부하일 때 동시 처리 수를 제한하는 무거운 요청(자원 조절 R4b) — 엔드포인트 이름.
#: 사람이 누르는 긴 구간 조회·내보내기만 넣는다. 제어·출력·알람·인증·설정 저장·
#: `/data_batch`(거절하면 낱개 요청으로 되물어 부하가 는다 — 대신 병렬 수를 줄인다)·
#: 지도 타일(캐시 적중까지 막게 된다)·AI 채팅·로그 폴링(503 이 화면에 오류 문구로
#: 그대로 보인다)은 넣지 않는다.
HEAVY_ENDPOINTS = frozenset({
    'routes_general.export_data',
    'routes_general.async_data',
    'routes_general.async_usage_data',
    'routes_page.page_logview_download',
    'routes_page.page_audit_log_export',
})
#: `/past/...` 는 이 길이(초)를 넘을 때만 무겁다고 본다 — 지도 팝업 스파크라인(6시간)·
#: 센서 라벨(24시간 기본)보다 긴, 사람이 고른 긴 구간.
HEAVY_PAST_SECONDS = 86400
#: 과부하일 때 워커 하나가 동시에 받는 무거운 요청 수.
HEAVY_MAX_WHEN_OVERLOAD = 1
#: 거절할 때 알리는 재시도 시각(초).
HEAVY_RETRY_AFTER_S = 30


def _is_heavy_request(endpoint, view_args):
    if endpoint in HEAVY_ENDPOINTS:
        return True
    if endpoint == 'routes_general.past_data':
        try:
            return int((view_args or {}).get('past_seconds')) > HEAVY_PAST_SECONDS
        except (TypeError, ValueError):
            return False
    return False


def register_heavy_guard(app):
    """서버가 과부하일 때만 무거운 요청의 동시 처리 수를 워커당 제한한다(R4b).

    정상·주의에서는 아무것도 막지 않는다. 과부하에서 이미 무거운 요청이 돌고 있으면 새
    것은 503 + `Retry-After` 로 돌려보낸다 — 대기열에 쌓아 두면 스레드(파이 6개)를 다
    물고, 그 뒤에 선 폴링·조작까지 함께 느려진다. 화면은 Retry-After 동안 폴링도 늦춘다
    (aot-data-batch.js readServerHints).
    판정은 `resource_pressure.peek()`(계산하지 않음)이고, 판정이 없으면 막지 않는다.
    """
    import threading as _threading
    from aot.utils import resource_pressure

    state = {'inflight': 0}
    lock = _threading.Lock()

    @app.before_request
    def _heavy_guard_enter():
        try:
            if not _is_heavy_request(request.endpoint, request.view_args):
                return None
            # 로그인 전이면 뷰의 login_required 가 로그인 화면으로 보내게 둔다(503 이 아니라).
            from flask_login import current_user as _cu
            if not getattr(_cu, 'is_authenticated', False):
                return None
            snap = resource_pressure.peek()
            overloaded = (snap is not None and
                          snap.get('stage', 0) >= resource_pressure.STAGE_OVERLOAD)
            with lock:
                if overloaded and state['inflight'] >= HEAVY_MAX_WHEN_OVERLOAD:
                    reject = True
                else:
                    reject = False
                    state['inflight'] += 1
                    request.environ['aot.heavy_slot'] = True
        except Exception:
            return None
        if not reject:
            return None
        from flask import jsonify as _jsonify
        logger.info('[heavy-guard] 과부하 — %s 거절(Retry-After %ds)',
                    request.endpoint, HEAVY_RETRY_AFTER_S)
        try:
            from flask_babel import gettext as _gettext
            message = _gettext('Please try again in a moment.')
        except Exception:                   # 번역을 못 불러도 거절은 나가야 한다
            message = 'Please try again in a moment.'
        resp = _jsonify({'status': 'busy', 'retry_after': HEAVY_RETRY_AFTER_S,
                         'message': message})
        resp.status_code = 503
        resp.headers['Retry-After'] = str(HEAVY_RETRY_AFTER_S)
        return resp

    @app.teardown_request
    def _heavy_guard_leave(_exc):
        try:
            if request.environ.pop('aot.heavy_slot', False):
                with lock:
                    state['inflight'] = max(0, state['inflight'] - 1)
        except Exception:
            pass
    return app


def register_web_presence(app):
    """사용자가 어느 기기로 어느 화면을 보고 있는지 남긴다(MCP get_screen 용).

    로그인 쿠키로 들어온 사람의 요청만 본다 — API 키로 들어온 요청은 스크립트나
    외부 AI 라 "사람이 보는 화면" 이 아니다. 해석과 저장은 utils.web_presence.
    """
    @app.after_request
    def _web_presence(response):
        try:
            # 키 후보는 생성기라 참거짓으로 볼 수 없다 — 하나라도 나오는지 본다.
            if next(_raw_api_keys_from_request(request), None) is None:
                from flask_login import current_user
                from aot.utils import web_presence
                web_presence.record_flask_request(
                    request, response, current_user, _READONLY_POST_PATHS)
        except Exception:
            pass
        return response
    return app


def _is_document_navigation(req):
    """브라우저가 화면(문서)을 여는 요청인가 — fetch/XHR·스크립트·봇 폴링이 아닌가.

    `Sec-Fetch-Dest` 가 오면 그것이 정답이다(문서는 `document`). 안 오는 클라이언트는
    `Accept` 에 `text/html` 이 **명시**됐는지로 본다 — fetch 와 curl 은 `*/*` 만 보낸다.
    """
    dest = req.headers.get('Sec-Fetch-Dest')
    if dest:
        return dest in ('document', 'iframe', 'frame')
    if req.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return False
    return 'text/html' in req.headers.get('Accept', '')


def extension_login_manager(app):
    login_manager = flask_login.LoginManager()
    login_manager.init_app(app)

    @login_manager.user_loader
    def user_loader(user_id):
        # `User.get_id()` 가 만든 `<id>|<session_auth_hash>` 를 되푼다.
        raw = str(user_id or '')
        uid, sep, token = raw.partition('|')

        user = User.query.filter(User.id == uid).first()
        if not user:
            return
        # 계정이 꺼지면 이미 열려 있던 세션도 다음 요청에서 끊긴다. 로그인
        # 시점의 검사(routes_authentication.py)만으로는 이미 로그인해 둔
        # 사람이 그대로 남아, 끄는 행위가 즉시 효력을 갖지 못한다.
        if not user.is_enabled:
            return

        # 비밀번호에서 파생된 해시를 대조한다. 비밀번호가 바뀌면 값이 달라져
        # **다른 기기의 세션과 90일 remember 토큰이 그 자리에서 무효가 된다.**
        # (User.session_auth_hash 주석 참조)
        #
        # 해시가 아예 없는 옛 형식(`'1'`)은 **거부한다.** 받아 주면 이 방어가
        # 통째로 무의미해진다 — 무효화하려는 대상인 유출된 옛 remember 쿠키가
        # 정확히 그 옛 형식이기 때문이다. 대신 이 변경을 배포하는 순간
        # **모든 사용자가 한 번 로그아웃된다.**
        if not sep or not user.verify_session_auth_hash(token):
            return
        return user

    @login_manager.request_loader
    def load_user_from_request(req):
        try:  # first, try to login using the api_key url arg (DEPRECATED)
            api_key = req.args.get('api_key').replace(' ', '+')
            api_key = base64.b64decode(api_key)
            user = User.find_by_api_key(api_key)
            if user:
                _warn_api_key_in_url(req, user)
                return user
        except Exception:
            # Overwhelmingly "no api_key on this request at all" (AttributeError
            # on the .replace() above) — expected on almost every request, not
            # worth logging. A narrower except would also work for this reason,
            # but bare `except:` additionally swallows SystemExit/KeyboardInterrupt.
            pass

        try:  # next, try to login using Basic Auth
            api_key = req.headers.get('Authorization')
            api_key = api_key.replace('Basic ', '', 1)
            api_key = base64.b64decode(api_key)
            user = User.find_by_api_key(api_key)
            if user:
                return user
        except Exception:
            pass

        try:  # next, try to login using X-API-KEY
            api_key = req.headers.get('X-API-KEY')
            api_key = base64.b64decode(api_key)
            user = User.find_by_api_key(api_key)
            if user:
                return user
        except Exception:
            pass

        # User unable to be logged in
        return

    @login_manager.unauthorized_handler
    def unauthorized():
        if request.path.startswith('/api/'):
            # 상담용 경로는 성공·실패 모두 {ok, error:<코드>} 모양이다(api/consult.py).
            body = ({'ok': False, 'error': 'unauthorized'}
                    if request.path.startswith('/api/consult/') else {'error': 'Unauthorized'})
            response = jsonify(body)
            response.headers['Access-Control-Allow-Origin'] = '*'
            return response, 401
        # 안내 메시지는 사람이 보는 화면 이동(문서 탐색)일 때만 남긴다. 위젯 폴링
        # 같은 fetch/XHR 는 그 메시지를 보지 못하는데도 flash 가 세션 파일과
        # Set-Cookie 를 만들어, 로그아웃된 탭 하나가 폴링 주기마다 세션을 쌓았다.
        # 리다이렉트 자체는 그대로다.
        if _is_document_navigation(request):
            flash(gettext('Please log in to access this page'), "error")
        return redirect(url_for('routes_authentication.login_check'))

    return app


def extension_session(app):
    app.config['SESSION_TYPE'] = 'filesystem'

    if os.environ.get('DOCKER_CONTAINER'):
        # Under Docker, write sessions to /app/aot/databases/flask_session. On Windows
        # Docker this path is overlaid by a named volume (see docker-compose.yml) that
        # lives on the Linux VM filesystem — the NTFS bind mount's 9p/virtiofs layer does
        # not guarantee atomic rename, so concurrent workers corrupt session pickles,
        # producing empty sessions and "CSRF token missing / tokens do not match".
        session_dir = '/app/aot/databases/flask_session'
    else:
        # Partition session files by UID to prevent PermissionError when
        # running daemon (root) vs UI (normal user)
        uid = os.getuid() if hasattr(os, 'getuid') else os.getpid()
        session_dir = os.path.join(os.getcwd(), f'flask_session_{uid}')
    os.makedirs(session_dir, exist_ok=True)
    app.config['SESSION_FILE_DIR'] = session_dir

    # **threshold 는 0(무제한)이다 — 요청 경로에서 파일을 훑지 않게 하려는 것이다.**
    # cachelib 은 threshold 가 0 이 아니면, 파일 수가 그것을 넘는 순간 세션을 저장할
    # 때마다 `_remove_expired` + `_remove_older` 로 **디렉터리 전체를 두 번**
    # 읽는다. 2026-10-31 실측: 파일이 상한(1만 개)에 고정돼 쿠키 없는 요청이 건당
    # 약 165ms(쿠키 있으면 10~12ms), 동시 요청은 건당 약 0.6초였다. 게다가 정리
    # 순서가 "만료가 이른 것부터"라 익명 쓰레기가 소진되면 다음은 살아 있는 로그인
    # 세션이다 — 사용자는 예고 없이 로그아웃된다.
    #
    # 그래서 정리는 요청 밖으로 뺐다: 아래 `_start_session_sweeper` 가 주기적으로
    # 만료분과 오래된 **익명** 세션만 지운다(로그인 세션은 만료 전엔 건드리지 않는다).
    # 세션 파일은 100~300B 라 그 사이 쌓여도 디스크 부담은 작다.
    app.config.setdefault('SESSION_FILE_THRESHOLD', 0)

    Session(app)

    # Defense in depth: purge any session files that fail to unpickle on startup.
    # The named volume prevents new corruption; this clears pre-existing bad files
    # (e.g. left over from before the volume fix) that would otherwise yield empty
    # sessions with no CSRF token.
    _purge_corrupt_session_files(session_dir)
    _start_session_sweeper(app, session_dir)

    # Skip the session entirely for /static/ requests. Static assets never need a
    # session, but the filesystem session backend otherwise opens (reads) and
    # saves (writes) a session file — and emits a Set-Cookie — on every single
    # asset request, adding per-request disk I/O on the (single) worker.
    # On the deploy server nginx serves /static directly so these never reach
    # Flask; this also covers local/dev (no nginx) and any nginx fallback.
    from flask import request as _request
    from flask.sessions import SecureCookieSession

    _inner_interface = app.session_interface

    # sid -> 마지막으로 디스크에 쓴 시각(monotonic). 아래 save_session 이 "안 바뀐
    # 세션은 안 쓴다" 로 바뀌면서 파일의 TTL(31일)도 함께 갱신되지 않게 되므로,
    # 읽기만 하는 세션도 주기적으로 한 번은 다시 써 준다. 세션 내용을 건드리지
    # 않고 프로세스 메모리에만 두는 이유는, 갱신용 키를 세션에 심으면 그 쓰기
    # 자체가 아래에서 막으려는 경합에 다시 참여하기 때문이다. (workers=1 이라
    # 프로세스 메모리로 충분하고, 재시작 후 한 번 더 쓰는 것은 무해하다.)
    _session_touch = {}
    _SESSION_TOUCH_INTERVAL = 3600.0  # 1시간

    class _StaticSkippingSessionInterface:
        """Delegates to the real session interface, but treats /static/ requests
        as session-less (null session, no save, no Set-Cookie)."""

        def __getattr__(self, name):
            return getattr(_inner_interface, name)

        # `/static/` 밖에 있지만 세션이 전혀 필요 없는 자산 라우트들.
        #
        # 이들은 Flask 라우트라 세션이 열리고, 렌더 도중 폼 인스턴스화(CSRF 토큰
        # 생성) 같은 부수효과로 세션이 수정돼 **Set-Cookie 가 붙는다.** 그런데
        # 응답 자체는 오래 캐시되는 자산이라(favicon 은 `public, max-age=1년`),
        # 중간 캐시가 저장하는 순간 그 세션 ID 가 모든 사람에게 배포된다.
        # (출구의 `_never_share_cache_a_response_that_sets_a_cookie` 가 그 조합을
        # 막지만, 애초에 세션을 만들지 않는 편이 낫다 — 로그인도 안 한 방문자
        # 때문에 세션 파일이 쌓이는 것도 여기서 함께 줄어든다.)
        #
        # `/custom.css` 는 여기에 **넣지 않는다** — `current_user.theme` 를 읽어야
        # 해서 세션이 필요하다. 대신 그 응답은 `no-store` 로 나간다.
        _SESSIONLESS_PATHS = ('/favicon.png', '/favicon.ico')

        # 세션을 **읽어야 하지만 쓸 일은 없는** 자산 라우트.
        #
        # `/custom.css` 는 `current_user.theme` 로 다크/라이트를 가르므로 세션이
        # 필요하다. 그런데 렌더 중 `SettingsCustomUI()` 를 인스턴스화하면서 CSRF
        # 토큰이 생겨 세션이 수정되고, 그 결과 **CSS 응답에 Set-Cookie 가 붙는다.**
        # 이 응답이 캐시되면 그 세션 ID 가 모두에게 배포된다(2026-08-12 실제로
        # 엣지가 그 상태였다 — 몇 분 전 방문자의 세션 쿠키를 계속 재발행).
        #
        # 앱이 `no-store` 를 붙여도 소용없었다: nginx/openresty 의 `expires` 지시자가
        # Cache-Control 을 통째로 덮어쓴다. **헤더로는 막을 수 없으므로 쿠키를 아예
        # 내보내지 않는다.** 읽기는 그대로 되니 테마 판정은 계속 동작한다.
        _READONLY_SESSION_PATHS = ('/custom.css',)

        @staticmethod
        def _is_static():
            try:
                path = _request.path
                return (path.startswith('/static/') or
                        path in _StaticSkippingSessionInterface._SESSIONLESS_PATHS)
            except Exception:
                return False

        def open_session(self, app, request):
            if self._is_static():
                # A writable, throwaway session — NOT a null session. Missing
                # static files (e.g. the .js.map / .css.map sourcemaps browsers
                # request automatically) 404 into full HTML error-page rendering,
                # whose global context processor instantiates a Flask-WTF form and
                # generates a CSRF token — which writes to the session. A null
                # session raises "no secret key was set" on that write, turning
                # every missing sourcemap into a 500 (and the 500 handler renders
                # the same template, failing again). This session accepts the write
                # in-memory; save_session() below is still a no-op for /static/, so
                # there is no disk I/O and no Set-Cookie — the optimization stands.
                return SecureCookieSession()
            sess = _inner_interface.open_session(app, request)
            # 저장소에서 읽어 온 세션이 "의미 있는 내용"을 갖고 있었는지 표시해 둔다.
            # save_session 이 "아무것도 쓸 게 없는 새 세션은 저장하지 않는다" 를
            # 판정할 때, 이미 내용이 있던 세션(로그아웃·키 삭제로 비워지는 경우)은
            # 반드시 다시 써야 하기 때문이다.
            try:
                sess._aot_had_content = any(
                    k not in _SESSION_NOISE_KEYS for k in sess)
            except Exception:
                pass
            return sess

        def save_session(self, app, session, response):
            if self._is_static():
                return

            # 읽기 전용 자산 라우트 — 저장도 Set-Cookie 도 하지 않는다.
            # (위 _READONLY_SESSION_PATHS 주석 참조)
            try:
                if _request.path in self._READONLY_SESSION_PATHS:
                    return
            except Exception:
                pass

            # ── 안 바뀐 세션은 다시 쓰지 않는다 (lost update 방지) ──
            #
            # flask-session 0.5.0 의 save_session 은 session.modified 를 보지 않고
            # **매 요청마다** `dict(session)` 전체를 파일에 덮어쓴다. gunicorn 은
            # workers=1 · gthread 다중 스레드라 요청이 겹치는데, 겹친 두 요청은
            # 각자 시작 시점의 스냅샷을 들고 있다가 끝날 때 통째로 되쓴다 —
            # 늦게 끝난 쪽이 먼저 끝난 쪽의 변경을 지운다(전형적인 lost update).
            #
            # 지워지는 것이 CSRF 토큰이면 다음 POST 가 400 으로 떨어져
            # "세션이 만료되었습니다" 가 뜨고, _user_id 면 그 자리에서 로그아웃된다.
            # 새로고침하면 멀쩡한 이유도 여기 있다 — 경합이 없는 요청 하나가
            # 지나가면 세션이 다시 온전해진다.
            #
            # 실측(로컬 도커, /custom.css 10개 동시 + 언어 변경 1개): 3회 중 2회
            # 언어 변경이 유실. 동시 요청이 없으면 3회 3회 모두 저장.
            #
            # 겹치는 요청의 대부분은 세션을 **읽기만** 한다(/custom.css 는
            # current_user.theme 를 보므로 세션이 필요해 /static 처럼 건너뛸 수도
            # 없다). 그 요청들이 쓰지 않게 하면 경합 자체가 사라진다.
            if _session_not_worth_saving(session, response):
                return

            sid = getattr(session, 'sid', None)
            now = time.monotonic()
            if not getattr(session, 'modified', True):
                last = _session_touch.get(sid) if sid else None
                if last is not None and (now - last) < _SESSION_TOUCH_INTERVAL:
                    return  # 최근에 썼다 — 파일 TTL 도 아직 넉넉하다
            if sid:
                if len(_session_touch) > 20000:
                    _session_touch.clear()  # 무한 증가 방지 (재계산은 무해)
                _session_touch[sid] = now
            return _inner_interface.save_session(app, session, response)

    app.session_interface = _StaticSkippingSessionInterface()

    return app


def _purge_corrupt_session_files(session_dir):
    """Remove unreadable/corrupt session files on startup.

    Flask-Session's 'filesystem' backend stores each session via cachelib's
    FileSystemCache, whose on-disk format is a 4-byte little-endian expiry
    timestamp followed by the pickled value. A file is corrupt only if that
    pickle payload fails to load — so the 4-byte header MUST be skipped first.
    Reading from offset 0 mis-parses the expiry header as a pickle opcode and
    flags EVERY valid session as corrupt, deleting all live logins on each
    startup (observed: "invalid load key 'Y'/'\\x00'/..." on healthy files).

    이미 **만료된** 세션 파일도 함께 걷어낸다. 안 걷으면 파일 수가 계속 늘고,
    cachelib 은 threshold 를 넘는 순간 "만료가 이른 것부터" 지우기 시작하는데 그
    대상에는 살아 있는 로그인 세션도 섞인다(사용자 입장에서는 예고 없는 로그아웃).
    만료된 것은 어차피 아무도 못 쓰므로, 그 압력을 미리 없애 두는 편이 낫다.
    """
    import glob
    import pickle
    import struct
    now = time.time()
    removed = 0
    expired = 0
    for fpath in glob.glob(os.path.join(session_dir, '*')):
        try:
            with open(fpath, 'rb') as f:
                header = f.read(4)
                if len(header) < 4:
                    raise ValueError("truncated session file (missing expiry header)")
                pickle.load(f)  # validate the value payload after the 4-byte header
            # cachelib 포맷: 4바이트 리틀엔디언 만료시각(0 = 무기한)
            stamp = struct.unpack('<I', header)[0]
            if stamp and stamp <= now:
                os.remove(fpath)
                expired += 1
        except Exception:
            try:
                os.remove(fpath)
                removed += 1
            except Exception:
                pass
    if removed or expired:
        logger.info(
            f"Purged {removed} corrupt and {expired} expired session file(s) "
            f"from {session_dir}")


# 세션에 들어 있어도 "사용자가 남긴 내용"이 아닌 키.
#
# flask-session 0.5.0 은 새 세션을 만들 때 `permanent=True` 를 주는데, 그것이
# `_permanent` 키로 세션에 들어가 **세션이 늘 비어 있지 않게 된다.** 그래서
# `save_session` 의 `if not session:` 이 한 번도 참이 되지 않고, 요청마다 — 404 든
# API 401 이든 robots.txt 든 — 파일 하나와 Set-Cookie 가 생겼다(2026-10-31 실측:
# 하루 약 1만 개, 60초에 7개). `_fresh` 는 flask-login 이 익명 요청마다 False 로
# 적는다.
_SESSION_NOISE_KEYS = frozenset(('_permanent', '_fresh'))

# 정리 대상이 될 수 있는 "익명 쓰레기" 세션의 키 집합. 이 안에서만 구성된 세션은
# 로그인도, 진행 중인 로그인(TOTP·OAuth 대기)도, 언어 선택도 담고 있지 않다.
# 모르는 키가 하나라도 있으면 쓰레기로 보지 않는다 — 지워서 잃는 쪽이 더 비싸다.
_SESSION_DISPOSABLE_KEYS = frozenset(
    ('_permanent', '_fresh', 'csrf_token', '_flashes', '_id'))


def _session_not_worth_saving(session, response):
    """True 면 이 세션을 저장하지 않고 Set-Cookie 도 내보내지 않는다.

    대상은 **저장소에 내용이 없던 새 세션**뿐이다. 이미 내용이 있던 세션은 비워졌더라도
    (로그아웃) 반드시 다시 써야 하므로 여기서 걸러지지 않는다.

    - 노이즈 키(`_permanent`·`_fresh`)만 있다 → 쓸 내용이 없다.
    - `csrf_token` 하나뿐이고 응답이 404 → 전역 컨텍스트 프로세서가 폼을 만들면서
      토큰이 생겼을 뿐, 404 페이지의 어떤 폼도 그 토큰을 쓰지 않는다.
      (로그인 화면은 200 이라 이 예외에 걸리지 않는다 — CSRF 때문에 세션이 필요하다.)
    """
    try:
        if getattr(session, '_aot_had_content', True):
            return False
        meaningful = set(session.keys()) - _SESSION_NOISE_KEYS
        if not meaningful:
            return True
        if meaningful == {'csrf_token'} and response.status_code == 404:
            return True
    except Exception:
        pass
    return False


def _sweep_session_files(session_dir, anon_max=3000, now=None,
                         min_anon_age=3600.0):
    """세션 디렉터리를 정리한다 (요청 경로 밖에서 주기적으로 부른다).

    - **만료된** 파일은 로그인 세션이든 아니든 지운다(어차피 쓸 수 없다).
    - 만료 전인 **로그인 세션은 절대 지우지 않는다.**
    - 익명 쓰레기(`_SESSION_DISPOSABLE_KEYS` 안의 키만 가진 것)가 `anon_max` 를
      넘으면 가장 오래된 것부터 지운다. 막 만든 것(`min_anon_age` 초 이내)은 로그인
      직전의 세션일 수 있어 건드리지 않는다.
    - 읽다가 실패한 파일은 건드리지 않는다(깨진 파일 제거는 기동 시 한 번만).

    cachelib 은 임시 파일에 쓴 뒤 rename 하므로 읽는 도중 내용이 바뀌지 않는다.
    지우기 직전에 mtime 이 그대로인지 한 번 더 확인해, 읽은 뒤 로그인으로 바뀐 파일을
    지우지 않게 한다.

    반환: (만료로 지운 수, 익명 상한으로 지운 수, 남은 익명 수)
    """
    import pickle
    import struct
    now = time.time() if now is None else now
    expired = 0
    anon = []  # (mtime, path)
    try:
        entries = list(os.scandir(session_dir))
    except OSError:
        return 0, 0, 0
    for entry in entries:
        name = entry.name
        if name.endswith('.__wz_cache') or not entry.is_file(follow_symlinks=False):
            continue
        path = entry.path
        try:
            mtime = entry.stat().st_mtime
            with open(path, 'rb') as f:
                header = f.read(4)
                if len(header) < 4:
                    continue
                stamp = struct.unpack('<I', header)[0]
                if stamp and stamp <= now:
                    value = None
                else:
                    value = pickle.load(f)
        except Exception:
            continue
        if value is None:  # 만료
            try:
                os.remove(path)
                expired += 1
            except OSError:
                pass
            continue
        if (isinstance(value, dict) and '_user_id' not in value
                and set(value.keys()) <= _SESSION_DISPOSABLE_KEYS
                and now - mtime >= min_anon_age):
            anon.append((mtime, path))
    evicted = 0
    if anon_max is not None and len(anon) > anon_max:
        anon.sort()
        for mtime, path in anon[:len(anon) - anon_max]:
            try:
                if os.stat(path).st_mtime != mtime:
                    continue
                os.remove(path)
                evicted += 1
            except OSError:
                pass
    if expired or evicted:
        logger.info("Session sweep: %d expired, %d anonymous evicted "
                    "(%d anonymous kept) in %s",
                    expired, evicted, len(anon) - evicted, session_dir)
    return expired, evicted, len(anon) - evicted


def _start_session_sweeper(app, session_dir):
    """세션 파일 정리를 데몬 스레드에서 주기적으로 돌린다.

    `SESSION_FILE_THRESHOLD=0` 이라 cachelib 은 더 이상 요청 중에 정리하지 않는다.
    간격은 `SESSION_SWEEP_INTERVAL`(초, 기본 900; 0 이하면 끈다), 익명 상한은
    `SESSION_ANON_MAX`(기본 3000).
    """
    interval = app.config.get('SESSION_SWEEP_INTERVAL', 900)
    if not interval or interval <= 0 or app.config.get('TESTING'):
        return None
    anon_max = app.config.get('SESSION_ANON_MAX', 3000)

    def _loop():
        # 기동 직후의 요청 몰림을 피해 첫 실행을 조금 미룬다.
        time.sleep(30)
        while True:
            try:
                _sweep_session_files(session_dir, anon_max=anon_max)
            except Exception:
                logger.exception("Session sweep failed")
            time.sleep(interval)

    t = threading.Thread(target=_loop, name='session-sweeper', daemon=True)
    t.start()
    return t


def extension_csrf(app):
    """CSRF 보호를 켜고, 면제 대상을 **여기 한 곳에서만** 정한다.

    면제를 흩어 놓으면(뷰마다 데코레이터) 무엇이 보호 밖인지 세어 보려면 레포
    전체를 뒤져야 한다. 목록이 짧게 유지되는 한, 한자리에 모아 두는 편이 감사에
    유리하다.
    """
    from aot.aot_flask.extensions import csrf
    from aot.aot_flask.api import api_blueprint
    csrf.init_app(app)
    csrf.exempt(api_blueprint)

    # `/data_batch` — POST 지만 아무것도 쓰지 않는 조회 전용 엔드포인트다.
    #
    # 왜 면제하나: CSRF 는 브라우저가 **자동으로 딸려 보내는** 자격증명(세션
    # 쿠키)으로 상태가 바뀌는 것을 막는 장치다. 이 경로는 상태를 바꾸지 않고,
    # 교차 출처 공격자는 동일 출처 정책 때문에 응답을 읽을 수도 없다. 반면
    # API 키로 붙는 클라이언트(원격 AoT 수집 — utils/remote_aot_client.py 의
    # `data_batch()`)는 세션이 없어 CSRF 토큰을 만들 방법이 아예 없다.
    # 면제하지 않으면 스코프 가드가 이 경로를 읽기 전용 키에 열어 줘도
    # (app.py `_READONLY_POST_PATHS`) CSRF 가 그 앞에서 막아, "수집 전용 키" 가
    # 성립하지 않는다. 실제로 그 상태였다.
    #
    # **전제: 이 핸들러는 아무것도 쓰지 않는다.** 쓰기가 생기면 이 면제는 즉시
    # 잘못된 것이 된다. 그 전제는 aot/tests/test_data_batch_readonly.py 가
    # 정적으로 고정한다 — 쓰기 호출이 들어오면 테스트가 깨진다.
    from aot.aot_flask.routes_general import data_batch
    csrf.exempt(data_batch)

    # CSRF 검증 실패 시 400 대신 로그인 페이지로 리다이렉트.
    # 서버 재시작 후 세션이 만료/손상되면 브라우저의 기존 CSRF 토큰이 무효화되어
    # 로그인 폼 제출이 400으로 실패하는 문제를 방지한다.
    from flask_wtf.csrf import CSRFError
    @app.errorhandler(CSRFError)
    def handle_csrf_error(e):
        """CSRF 실패를 400 대신 사람이 읽을 수 있는 결과로 바꾼다.

        **로그인 여부로 갈라야 한다.** 예전에는 무조건 로그인 페이지로 보내면서
        "세션이 만료되었습니다" 를 띄웠는데, 로그인한 사람에게 그건 거짓말이다 —
        세션은 멀쩡하고 폼에 실려 온 토큰만 낡은 것이다(탭을 오래 열어 뒀거나,
        서버 재시작으로 토큰이 새로 발급됐거나). 그런데 화면은 "만료됐으니 다시
        로그인하라" 며 로그인 페이지를 보여 주고, 새로고침하면 멀쩡히 들어가진다.
        사용자에게는 로그인 상태가 오락가락하는 것으로 보인다.

        XHR 에는 리다이렉트를 주지 않는다. 302 를 받은 fetch/XHR 은 로그인 HTML
        을 200 으로 받아 성공으로 오해하거나 JSON 파싱에서 죽는다 — 위젯 저장이
        아무 말 없이 안 되는 증상이 이것이었다.
        """
        from flask import (request as _req, redirect as _redir,
                           url_for as _url_for, flash as _flash,
                           jsonify as _jsonify)
        authed = False
        try:
            authed = bool(current_user.is_authenticated)
        except Exception:
            pass

        logger.warning("CSRF validation failed: %s %s (authenticated=%s)",
                       _req.method, _req.path, authed)

        wants_json = (
            _req.accept_mimetypes.best == 'application/json' or
            _req.is_json or
            _req.headers.get('X-Requested-With') == 'XMLHttpRequest')

        if authed:
            msg = gettext(
                "The security token for this page had expired. Nothing was "
                "saved — please try again.")
            if wants_json:
                return _jsonify({'status': 'error', 'error': 'csrf', 'message': msg}), 400
            _flash(msg, "error")
            # 로그인 페이지로 보내지 않는다. 로그인은 유지되고 있다.
            return _redir(_req.referrer or _url_for('routes_general.home'))

        msg = gettext("Your session has expired. Please log in again.")
        if wants_json:
            return _jsonify({'status': 'error', 'error': 'csrf', 'message': msg}), 401
        _flash(msg, "error")
        return _redir(_url_for('routes_authentication.login_check'))

    return app


def extension_cache(app):
    from aot.aot_flask.extensions import cache
    cache.init_app(app)
    return app
