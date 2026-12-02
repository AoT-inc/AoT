# coding=utf-8
"""Anonymous usage statistics: collection and sending.

Two tiers
    basic    - sent unless ``misc.stats_opt_out`` is True
    detailed - sent only when ``misc.stats_detail_opt_in`` is True

Privacy rule: nothing the user typed is ever included - no farm/site/device/user
names, emails, coordinates, measurement values or free text. Strings in the
payload come from fixed vocabularies only (versions, catalog/driver ids, Flask
endpoint names, logger names, exception class names, MCP tool names).

``build_payload`` is process-agnostic (daemon or Flask); counters that live in
other processes are read from files written by ``aot.utils.stats_usage``.
"""
import json
import logging
import os
import platform
import re
import threading
import time
import uuid
from collections import Counter
from functools import lru_cache
from datetime import timedelta

import pytz
import requests

from aot import config
from aot.config import AOT_VERSION, ID_FILE
from aot.utils import stats_usage
from aot.utils.timekit import naive_utc, utc_now

logger = logging.getLogger("aot.stats")

SCHEMA_VERSION = 2
_ID_RE = re.compile(r'^[A-Za-z0-9_.\-]{1,64}$')
_UUID_RE = re.compile(r'^[0-9a-f]{32}$')


#
# Install id
#

def read_install_id():
    """Existing install id or None. Never creates the file (use for display)."""
    try:
        with open(ID_FILE) as f:
            value = f.read().strip()
        return value if _UUID_RE.match(value) else None
    except OSError:
        return None


def get_install_id():
    """Random id, created once and persisted in ID_FILE. Not derived from hardware."""
    try:
        with open(ID_FILE) as f:
            value = f.read().strip()
        if _UUID_RE.match(value):
            return value
    except OSError:
        pass
    value = uuid.uuid4().hex
    try:
        os.makedirs(os.path.dirname(ID_FILE) or '.', exist_ok=True)
        with open(ID_FILE, 'w') as f:
            f.write(value)
        try:
            os.chmod(ID_FILE, 0o664)
        except OSError:
            pass
    except OSError:
        logger.debug("Could not persist statistics id", exc_info=True)
    return value


#
# Small helpers
#

def _platform_kind():
    if config.DOCKER_CONTAINER:
        return 'docker'
    try:
        with open('/proc/device-tree/model', 'rb') as f:
            if b'Raspberry Pi' in f.read():
                return 'pi'
    except OSError:
        pass
    return 'other'


def _os_family():
    name = platform.system().lower()
    return name if name in ('linux', 'darwin', 'windows') else 'other'


def _country_of(tz_name):
    """Country code of an IANA zone via pytz's zone table (no network lookup)."""
    for cc, zones in pytz.country_timezones.items():
        if tz_name in zones:
            return cc
    return None


def _safe_id(value):
    return value if isinstance(value, str) and _ID_RE.match(value) else None


@lru_cache(maxsize=None)
def _catalog_ids(kind):
    """Built-in module ids (user-uploaded custom modules excluded)."""
    if kind == 'input':
        from aot.utils.inputs import parse_input_information as parse
    elif kind == 'output':
        from aot.utils.outputs import parse_output_information as parse
    else:
        from aot.utils.functions import parse_function_information as parse
    try:
        return frozenset(parse(exclude_custom=True))
    except Exception:
        logger.debug("Could not load %s catalog", kind, exc_info=True)
        return frozenset()


def _type_counts(values, kind):
    """Catalog ids with counts; anything not in the built-in catalog -> 'custom'."""
    allowed = _catalog_ids(kind)
    out = Counter()
    for v in values:
        if not isinstance(v, str) or not v:
            continue
        out[v if v in allowed else 'custom'] += 1
    return dict(out)


def _known_tool(name):
    """Registered MCP/AI tool name (domain tools included), else False."""
    try:
        from aot.tools import tool_registry as reg
        from aot.tools.domain.registry import DOMAIN_TOOLS
        return (name in DOMAIN_TOOLS or reg.is_declared_tool(name)
                or reg.mcp_profile_of(name) is not None)
    except Exception:
        return False


def _tool_counts(calls):
    out = Counter()
    for name, n in calls.items():
        out[name if _safe_id(name) and _known_tool(name) else 'other'] += n
    return dict(out)


def _read_state():
    try:
        with open(config.STATS_STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _write_state(state):
    try:
        tmp = config.STATS_STATE_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(state, f)
        os.replace(tmp, config.STATS_STATE_FILE)
    except OSError:
        logger.debug("Could not write statistics state", exc_info=True)


#
# Database reads (single place so tests can replace it)
#

def _read_db(include_detailed):
    """Return raw aggregates from the database. Never returns names or ids."""
    from sqlalchemy import func
    from aot.config import AOT_DB_PATH
    from aot.databases.models import (
        AlembicVersion, Conditional, CustomController, Input, Misc, Output,
        PID, Trigger)
    from aot.databases.utils import session_scope

    out = {}
    with session_scope(AOT_DB_PATH) as s:
        misc = s.query(Misc).first()
        out['stats_opt_out'] = bool(getattr(misc, 'stats_opt_out', False))
        out['stats_detail_opt_in'] = bool(getattr(misc, 'stats_detail_opt_in', False))
        out['timezone'] = getattr(misc, 'timezone', None)
        # Area switch: own column, default ON (also when the column is missing/NULL).
        out['stats_areas'] = getattr(misc, 'stats_areas', None) is not False
        av = s.query(AlembicVersion).first()
        out['alembic'] = av.version_num if av else None

        def counts(model):
            total = s.query(model).count()
            active = s.query(model).filter(model.is_activated.is_(True)).count()
            return {'total': total, 'active': active}

        out['counts'] = {
            'inputs': counts(Input),
            'outputs': {'total': s.query(Output).count()},
            'pids': counts(PID),
            'conditionals': counts(Conditional),
            'triggers': counts(Trigger),
            'functions': counts(CustomController),
        }
        if not include_detailed:
            return out

        out['input_types'] = [r[0] for r in s.query(Input.device).all()]
        out['output_types'] = [r[0] for r in s.query(Output.output_type).all()]
        out['function_types'] = [r[0] for r in s.query(CustomController.device).all()]

        try:
            from aot.databases.models.mcp_audit import MCPAuditLog
            cutoff = naive_utc(utc_now() - timedelta(hours=24))
            out['mcp_calls'] = {
                r[0]: r[1] for r in s.query(MCPAuditLog.tool_name, func.count())
                .filter(MCPAuditLog.timestamp >= cutoff)
                .group_by(MCPAuditLog.tool_name).all()}
        except Exception:
            out['mcp_calls'] = {}
        try:
            from aot.databases.models.scheduler import SchedulerJobMeta
            out['failed_jobs'] = s.query(SchedulerJobMeta).filter(
                SchedulerJobMeta.state == 'FAILED').count()
        except Exception:
            out['failed_jobs'] = None
    return out


#
# Payload
#

def detail_enabled():
    """Detailed tier effectively on: not opted out, opted in, URL configured."""
    raw = _read_db(False)
    return bool(config.STATS_URL and not raw.get('stats_opt_out')
                and raw.get('stats_detail_opt_in'))


def _areas():
    """``basic.areas`` (needs an app context; empty list without one)."""
    try:
        from flask import has_app_context
        if not has_app_context():
            return []
        from aot.utils.stats_areas import load_areas
        return load_areas()
    except Exception:
        logger.debug("Could not compute statistics areas", exc_info=True)
        return []


def build_payload(include_detailed, start_time=None, persist_id=False):
    """Return exactly what would be sent. Safe to call from Flask or the daemon.

    Detailed data is never included when the install is opted out. The install
    id file is only created when ``persist_id`` is True (the send path), so
    merely viewing the payload has no side effect.
    """
    raw = _read_db(include_detailed)
    if raw.get('stats_opt_out'):
        include_detailed = False
    tz_name = raw.get('timezone')
    tz_ok = tz_name in pytz.all_timezones_set and tz_name != 'UTC'
    uptime_days = None
    if start_time:
        uptime_days = round((time.time() - start_time) / 86400.0, 3)

    basic = {
        'id': get_install_id() if persist_id else read_install_id(),
        'aot_version': AOT_VERSION,
        'alembic_version': _safe_id(raw.get('alembic')),
        'platform': _platform_kind(),
        'os_family': _os_family(),
        'uptime_days': uptime_days,
        'country': _country_of(tz_name) if tz_ok else None,
        'timezone': tz_name if tz_ok else None,
        'counts': raw.get('counts', {}),
    }
    if raw.get('stats_areas', True):
        areas = _areas()
        if areas:
            basic['areas'] = areas
    payload = {'v': SCHEMA_VERSION, 'basic': basic}

    if include_detailed:
        usage = stats_usage.read_usage()
        errors = {}
        for k, n in usage['errors'].items():
            lg, ex = k.split('|')
            errors.setdefault(lg, {})[ex] = n
        payload['detailed'] = {
            'input_types': _type_counts(raw.get('input_types', []), 'input'),
            'output_types': _type_counts(raw.get('output_types', []), 'output'),
            'function_types': _type_counts(raw.get('function_types', []), 'function'),
            'pages': usage['pages'],
            'mcp_calls_24h': _tool_counts(raw.get('mcp_calls', {})),
            'errors': errors,
            'failed_scheduler_jobs': raw.get('failed_jobs'),
        }
    return payload


#
# Sending
#

def send_anonymous_stats(start_time=None, now=None):
    """Send one payload if enabled and due. Never raises. Returns True if sent."""
    try:
        url = config.STATS_URL
        if not url:
            logger.debug("Anonymous statistics URL not set; sending disabled")
            return False
        now = now if now is not None else time.time()
        state = _read_state()
        last = state.get('last_attempt')
        if last is not None and now - float(last) < config.STATS_INTERVAL:
            return False
        raw = _read_db(False)
        if raw.get('stats_opt_out'):
            return False
        state['last_attempt'] = now
        _write_state(state)
        payload = build_payload(bool(raw.get('stats_detail_opt_in')), start_time,
                                 persist_id=True)
        resp = requests.post(url, json=payload, timeout=(config.STATS_TIMEOUT, config.STATS_TIMEOUT))
        if not 200 <= resp.status_code < 300:
            raise RuntimeError('HTTP {}'.format(resp.status_code))
        state = _read_state()
        state['last_sent'] = now
        state['window'] = uuid.uuid4().hex
        state['failing'] = False
        _write_state(state)
        stats_usage.reset_window()
        logger.debug("Sent anonymous usage statistics")
        return True
    except Exception as exc:
        try:
            state = _read_state()
            if not state.get('failing'):
                logger.warning("Could not send anonymous usage statistics: %s",
                               type(exc).__name__)
                state['failing'] = True
                _write_state(state)
            else:
                logger.debug("Statistics send failed again: %s", type(exc).__name__)
        except Exception:
            pass
        return False


_send_guard = threading.Lock()


def send_anonymous_stats_async(start_time=None, app=None):
    """Run the send in a daemon thread; skip if one is already running."""
    if not config.STATS_URL:
        return False
    if not _send_guard.acquire(blocking=False):
        return False

    def _run():
        try:
            stats_usage.flush()
            if app is not None:
                with app.app_context():
                    send_anonymous_stats(start_time)
            else:
                send_anonymous_stats(start_time)
        finally:
            _send_guard.release()
    try:
        threading.Thread(target=_run, name='stats-send', daemon=True).start()
    except Exception:
        _send_guard.release()
        return False
    return True
