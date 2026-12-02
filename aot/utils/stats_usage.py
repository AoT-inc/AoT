# coding=utf-8
"""In-memory usage/error counters for the anonymous statistics (detailed tier).

Each process (daemon, Flask workers) counts in memory and flushes a small JSON
file under STATS_USAGE_DIR at most once per FLUSH_SECONDS. No DB write, no
per-request I/O. ``read_usage()`` merges all process files, so any process can
build the payload.

Only fixed vocabularies are ever stored: Flask endpoint names, logger names and
exception class names. Never URLs, query strings, ids, messages or tracebacks.
"""
import atexit
import json
import logging
import os
import re
import threading
import time

from aot import config

FLUSH_SECONDS = 300
MAX_KEYS = 500  # hard cap per counter so a bug cannot grow the file unbounded

_ENDPOINT_RE = re.compile(r'^[A-Za-z0-9_.]{1,100}$')
_LOGGER_RE = re.compile(r'^[A-Za-z0-9_.]{1,100}$')
_CLASS_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,80}$')

_ID_SUFFIX_RE = re.compile(r'_[0-9a-f]{8}$')
_KNOWN_LIB_PREFIXES = (
    'requests', 'urllib3', 'sqlalchemy', 'sqlite3', 'json', 'socket', 'ssl',
    'serial', 'smbus2', 'Pyro5', 'flask', 'werkzeug', 'influxdb', 'pytz',
    'jinja2', 'marshmallow', 'alembic', 'gunicorn', 'http', 'asyncio',
    'concurrent', 'subprocess')
CONSENT_REFRESH_SECONDS = 300
STALE_FILE_SECONDS = 2 * 86400

_lock = threading.Lock()
_pages = {}
_errors = {}
_role = 'proc'
_last_flush = 0.0
_UNSET = object()
_token = _UNSET
_dirty = False


def _mono():
    return time.monotonic()


def normalize_logger(name):
    """First-party logger name without per-device id suffix; else 'other'.

    Device/action loggers are named ``<module>_<first 8 hex of uuid>``; the id
    suffix is dropped. Anything outside ``aot.*`` or from a user-supplied
    (custom) module is bucketed as 'other'.
    """
    if not isinstance(name, str):
        return None
    base = _ID_SUFFIX_RE.sub('', name)
    if not _LOGGER_RE.match(base) or not base.startswith('aot.') or 'custom' in base:
        return 'other'
    return base


def classify_exception(exc_type):
    """Class name only for builtins / aot / known libraries; else 'Other'."""
    try:
        mod = getattr(exc_type, '__module__', '') or ''
        name = exc_type.__name__
    except Exception:
        return 'Other'
    if not _CLASS_RE.match(name):
        return 'Other'
    if mod == 'builtins':
        return name
    if mod.startswith('aot.') and 'custom' not in mod:
        return name
    if mod.split('.')[0] in _KNOWN_LIB_PREFIXES:
        return name
    return 'Other'


_enabled = False
_enabled_checked = None


def _consent_reader():
    from aot.utils import stats
    return stats.detail_enabled()


def collection_enabled():
    """Cached 'detailed stats effectively enabled' flag (refreshed on a timer).

    Off unless: not opted out AND detail opted in AND STATS_URL set. When it
    turns off, memory is cleared and existing usage files are removed.
    """
    global _enabled, _enabled_checked, _pages, _errors, _dirty, _token
    now = _mono()
    if _enabled_checked is not None and now - _enabled_checked < CONSENT_REFRESH_SECONDS:
        return _enabled
    _enabled_checked = now
    try:
        new = bool(_consent_reader())
    except Exception:
        new = False
    if not new:
        with _lock:
            _pages, _errors, _dirty = {}, {}, False
        _remove_files()
    if new and _token is _UNSET:
        _token = _current_token()  # window as of the first counted event
    _enabled = new
    return _enabled


def _bump(table, key):
    global _dirty
    if key not in table and len(table) >= MAX_KEYS:
        return
    table[key] = table.get(key, 0) + 1
    _dirty = True


def record_page(endpoint):
    """Count one page open by Flask endpoint name (blueprint.view)."""
    if not collection_enabled():
        return
    if not endpoint or not _ENDPOINT_RE.match(endpoint):
        return
    if endpoint == 'static' or endpoint.endswith('.static'):
        return
    with _lock:
        _bump(_pages, endpoint)
    _maybe_flush()


def record_error(logger_name, exc_class):
    if not logger_name or not exc_class:
        return
    if not collection_enabled():
        return
    logger_name = normalize_logger(logger_name)
    if not logger_name or not _LOGGER_RE.match(logger_name) or not _CLASS_RE.match(exc_class):
        return
    with _lock:
        _bump(_errors, '{}|{}'.format(logger_name, exc_class))
    _maybe_flush()


class ErrorCountHandler(logging.Handler):
    """Counts ERROR+ records by (logger name, exception class). Never reads text."""

    def __init__(self):
        super().__init__(level=logging.ERROR)

    def emit(self, record):
        try:
            if record.name == 'aot.stats':
                return  # do not count our own failures
            exc = 'NoException'
            if record.exc_info and record.exc_info[0] is not None:
                exc = classify_exception(record.exc_info[0])
            record_error(record.name, exc)
        except Exception:
            pass


_handler = None


def install(role):
    """Attach the error handler to the root logger (idempotent) and set role."""
    global _handler, _role
    _role = re.sub(r'[^a-z0-9_]', '', str(role).lower()) or 'proc'
    if _handler is None:
        _handler = ErrorCountHandler()
        logging.getLogger().addHandler(_handler)
        atexit.register(flush)


def _file_path():
    return os.path.join(config.STATS_USAGE_DIR, '{}_{}.json'.format(_role, os.getpid()))


def _current_token():
    try:
        with open(config.STATS_STATE_FILE) as f:
            return json.load(f).get('window')
    except Exception:
        return None


def _maybe_flush():
    global _last_flush
    now = _mono()
    if now - _last_flush < FLUSH_SECONDS:
        return
    _last_flush = now
    flush()


def flush():
    """Write counters to disk. Drops counters if the window was reset by a send."""
    global _token, _dirty, _pages, _errors
    try:
        if not collection_enabled():
            return
        _prune_stale()
        with _lock:
            tok = _current_token()
            if tok != _token:
                _pages, _errors = {}, {}
            _token = tok
            if not _dirty and not _pages and not _errors:
                return
            data = {'pages': dict(_pages), 'errors': dict(_errors)}
            _dirty = False
        os.makedirs(config.STATS_USAGE_DIR, exist_ok=True)
        tmp = _file_path() + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(data, f)
        os.replace(tmp, _file_path())
    except Exception:
        logging.getLogger('aot.stats').debug('usage flush failed', exc_info=True)


def read_usage():
    """Merge all process files (plus this process's live memory) -> dict."""
    pages, errors = {}, {}
    try:
        names = os.listdir(config.STATS_USAGE_DIR)
    except OSError:
        names = []
    own = os.path.basename(_file_path())
    for n in names:
        if not n.endswith('.json') or n == own:
            continue
        try:
            with open(os.path.join(config.STATS_USAGE_DIR, n)) as f:
                d = json.load(f)
        except Exception:
            continue
        for k, v in (d.get('pages') or {}).items():
            if isinstance(v, int) and _ENDPOINT_RE.match(k):
                pages[k] = pages.get(k, 0) + v
        for k, v in (d.get('errors') or {}).items():
            if isinstance(v, int) and k.count('|') == 1:
                lg, ex = k.split('|')
                if _LOGGER_RE.match(lg) and _CLASS_RE.match(ex):
                    errors[k] = errors.get(k, 0) + v
    with _lock:
        for k, v in _pages.items():
            pages[k] = pages.get(k, 0) + v
        for k, v in _errors.items():
            errors[k] = errors.get(k, 0) + v
    return {'pages': pages, 'errors': errors}


def _prune_stale():
    """Drop per-pid files of dead workers (untouched for > 2 days)."""
    try:
        limit = time.time() - STALE_FILE_SECONDS
        for n in os.listdir(config.STATS_USAGE_DIR):
            fp = os.path.join(config.STATS_USAGE_DIR, n)
            try:
                if os.path.getmtime(fp) < limit:
                    os.remove(fp)
            except OSError:
                pass
    except OSError:
        pass


def _remove_files():
    try:
        for n in os.listdir(config.STATS_USAGE_DIR):
            try:
                os.remove(os.path.join(config.STATS_USAGE_DIR, n))
            except OSError:
                pass
    except OSError:
        pass


def reset_window():
    """Called after a successful send: start a new counting window."""
    global _pages, _errors, _dirty
    with _lock:
        _pages, _errors, _dirty = {}, {}, False
    try:
        for n in os.listdir(config.STATS_USAGE_DIR):
            if n.endswith('.json'):
                try:
                    os.remove(os.path.join(config.STATS_USAGE_DIR, n))
                except OSError:
                    pass
    except OSError:
        pass


def register_flask_hook(app):
    """One cheap before_request hook: dict increment only, no I/O except a rare flush."""
    from flask import request

    install('flask')

    @app.before_request
    def _stats_count_page():
        try:
            if request.method == 'GET':
                record_page(request.endpoint)
        except Exception:
            pass
    return app
