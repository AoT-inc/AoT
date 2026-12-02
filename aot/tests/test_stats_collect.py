# coding=utf-8
"""Anonymous statistics: id, tiers, opt-out, sender, privacy whitelist."""
import json
import logging
import re

import pytest

from aot import config
from aot.utils import stats, stats_usage

RAW = {
    'stats_opt_out': False, 'stats_detail_opt_in': True,
    'timezone': 'Asia/Seoul', 'alembic': 'p7_12',
    'counts': {'inputs': {'total': 2, 'active': 1}, 'outputs': {'total': 3}},
    'input_types': ['DHT22', 'DS18B20', 'DHT22', 'My Farm Sensor!'],
    'output_types': ['wired', 'command'],
    'function_types': ['pid_basic'],
    'mcp_calls': {'overview': 4, 'find': 1},
    'failed_jobs': 2,
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'ID_FILE', str(tmp_path / 'id'))
    monkeypatch.setattr(stats, 'ID_FILE', str(tmp_path / 'id'))
    monkeypatch.setattr(config, 'STATS_USAGE_DIR', str(tmp_path / 'usage'))
    monkeypatch.setattr(config, 'STATS_STATE_FILE', str(tmp_path / 'state.json'))
    monkeypatch.setattr(config, 'STATS_URL', 'https://example.invalid/s')
    raw = dict(RAW)
    monkeypatch.setattr(stats, '_read_db', lambda detailed: dict(raw))
    monkeypatch.setattr(stats, '_catalog_ids', lambda kind: frozenset(
        {'DHT22', 'DS18B20', 'wired', 'command', 'pid_basic'}))
    monkeypatch.setattr(stats, '_known_tool', lambda n: n in ('overview', 'find'))
    stats_usage._pages.clear()
    stats_usage._errors.clear()
    monkeypatch.setattr(stats_usage, '_enabled_checked', None)
    monkeypatch.setattr(stats_usage, '_enabled', False)
    monkeypatch.setattr(stats_usage, '_token', stats_usage._UNSET)
    return raw


def test_install_id_persists_and_is_random(env, tmp_path):
    a = stats.get_install_id()
    assert re.fullmatch(r'[0-9a-f]{32}', a)
    assert stats.get_install_id() == a
    assert (tmp_path / 'id').read_text() == a


def test_basic_tier_only(env):
    p = stats.build_payload(False)
    assert p['v'] == 2 and 'detailed' not in p
    b = p['basic']
    assert b['country'] == 'KR' and b['timezone'] == 'Asia/Seoul'
    assert b['counts']['inputs'] == {'total': 2, 'active': 1}


def test_utc_timezone_gives_no_country(env):
    env['timezone'] = 'UTC'
    b = stats.build_payload(False)['basic']
    assert b['country'] is None and b['timezone'] is None


def test_detailed_tier(env):
    stats_usage.record_page('routes_general.home')
    stats_usage.record_page('routes_general.home')
    stats_usage.record_error('aot.daemon', 'ValueError')
    d = stats.build_payload(True)['detailed']
    assert d['input_types'] == {'DHT22': 2, 'DS18B20': 1, 'custom': 1}
    assert d['pages'] == {'routes_general.home': 2}
    assert d['errors'] == {'aot.daemon': {'ValueError': 1}}
    assert d['mcp_calls_24h'] == {'overview': 4, 'find': 1}
    assert d['failed_scheduler_jobs'] == 2


def test_error_handler_never_reads_message(env):
    h = stats_usage.ErrorCountHandler()
    try:
        raise KeyError('secret farm name')
    except KeyError:
        import sys
        rec = logging.LogRecord('aot.x', logging.ERROR, 'p', 1,
                                'user bob@x.com failed', None, sys.exc_info())
    h.emit(rec)
    assert stats_usage._errors == {'aot.x|KeyError': 1}


def test_usage_merges_across_processes_and_resets(env, tmp_path):
    (tmp_path / 'usage').mkdir()
    (tmp_path / 'usage' / 'flask_1.json').write_text(
        json.dumps({'pages': {'a.b': 3}, 'errors': {}}))
    stats_usage.record_page('a.b')
    assert stats_usage.read_usage()['pages'] == {'a.b': 4}
    stats_usage.reset_window()
    assert stats_usage.read_usage()['pages'] == {}


def test_invalid_endpoint_rejected(env):
    stats_usage.record_page('/users/1?x=2')
    stats_usage.record_page('static')
    assert stats_usage._pages == {}


class _Resp:
    status_code = 200


def test_sender_posts_json_without_credentials(env, monkeypatch):
    calls = []
    monkeypatch.setattr(stats.requests, 'post',
                        lambda url, **kw: calls.append((url, kw)) or _Resp())
    assert stats.send_anonymous_stats(now=1000.0) is True
    url, kw = calls[0]
    assert url == 'https://example.invalid/s' and kw['timeout'] == (5, 5)
    assert set(kw) == {'json', 'timeout'}  # no auth, headers or cookies
    assert 'detailed' in kw['json']
    # not due again within the interval
    assert stats.send_anonymous_stats(now=1001.0) is False
    assert len(calls) == 1


def test_detailed_not_sent_without_opt_in(env, monkeypatch):
    env['stats_detail_opt_in'] = False
    calls = []
    monkeypatch.setattr(stats.requests, 'post',
                        lambda url, **kw: calls.append(kw) or _Resp())
    stats.send_anonymous_stats(now=1.0)
    assert 'detailed' not in calls[0]['json']


def test_opt_out_sends_nothing(env, monkeypatch):
    env['stats_opt_out'] = True
    monkeypatch.setattr(stats.requests, 'post',
                        lambda *a, **k: pytest.fail('must not send'))
    assert stats.send_anonymous_stats(now=1.0) is False


def test_empty_url_disabled(env, monkeypatch):
    monkeypatch.setattr(config, 'STATS_URL', '')
    monkeypatch.setattr(stats.requests, 'post',
                        lambda *a, **k: pytest.fail('must not send'))
    assert stats.send_anonymous_stats(now=1.0) is False


def test_sender_failure_logged_once_and_never_raises(env, monkeypatch, caplog):
    def boom(*a, **k):
        raise ConnectionError('down')
    monkeypatch.setattr(stats.requests, 'post', boom)
    with caplog.at_level(logging.DEBUG, logger='aot.stats'):
        assert stats.send_anonymous_stats(now=1.0) is False
        assert stats.send_anonymous_stats(now=1.0 + config.STATS_INTERVAL + 1) is False
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1 and not warns[0].exc_info


def test_http_error_is_failure(env, monkeypatch):
    class Bad:
        status_code = 500
    monkeypatch.setattr(stats.requests, 'post', lambda *a, **k: Bad())
    assert stats.send_anonymous_stats(now=1.0) is False


# ---- privacy whitelist -------------------------------------------------

BASIC_KEYS = {'id', 'aot_version', 'alembic_version', 'platform', 'os_family',
              'uptime_days', 'country', 'timezone', 'counts'}
DETAILED_KEYS = {'input_types', 'output_types', 'function_types', 'pages',
                 'mcp_calls_24h', 'errors', 'failed_scheduler_jobs'}
VOCAB = re.compile(r'^[A-Za-z0-9_.\-/]{1,100}$')


def _strings(obj, keys_too=True):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if keys_too:
                yield k
            yield from _strings(v)
    elif isinstance(obj, str):
        yield obj


def test_payload_whitelist_and_vocabulary(env):
    env['input_types'] = ['DHT22', 'Bob_farm_1', 'a@b.com']
    env['mcp_calls'] = {'overview': 1, 'bobs_secret_tool': 2}
    stats_usage.record_page('routes_general.home')
    p = stats.build_payload(True, start_time=1.0)
    assert set(p) == {'v', 'basic', 'detailed'}
    assert set(p['basic']) == BASIC_KEYS
    assert set(p['detailed']) == DETAILED_KEYS
    for s in _strings(p):
        assert VOCAB.match(s), s
    assert 'Bob' not in json.dumps(p) and '@' not in json.dumps(p)


# ---- leaks found in review ---------------------------------------------

def test_custom_module_and_unknown_tool_are_bucketed(env):
    env['input_types'] = ['DHT22', 'bobs_greenhouse_sensor']
    env['output_types'] = ['wired', 'my_relay']
    env['mcp_calls'] = {'overview': 2, 'bobs_tool': 1, 'other_tool': 3}
    d = stats.build_payload(True)['detailed']
    assert d['input_types'] == {'DHT22': 1, 'custom': 1}
    assert d['output_types'] == {'wired': 1, 'custom': 1}
    assert d['mcp_calls_24h'] == {'overview': 2, 'other': 4}


def test_user_defined_exception_class_is_other(env):
    class BobsSecretError(Exception):
        pass
    BobsSecretError.__module__ = 'custom_inputs.bobs_module'
    assert stats_usage.classify_exception(BobsSecretError) == 'Other'
    assert stats_usage.classify_exception(ValueError) == 'ValueError'
    import requests
    assert stats_usage.classify_exception(requests.ConnectionError) == 'ConnectionError'


def test_logger_id_suffix_and_custom_loggers(env):
    assert stats_usage.normalize_logger('aot.trigger_action_1a2b3c4d') == 'aot.trigger_action'
    assert stats_usage.normalize_logger('aot.inputs.dht22_deadbeef') == 'aot.inputs.dht22'
    assert stats_usage.normalize_logger('bobs_greenhouse_1a2b3c4d') == 'other'
    assert stats_usage.normalize_logger('aot.inputs.custom_inputs.mine') == 'other'
    stats_usage.record_error('aot.trigger_action_1a2b3c4d', 'ValueError')
    assert stats_usage._errors == {'aot.trigger_action|ValueError': 1}


def test_opt_out_forces_basic_in_build_payload(env):
    env['stats_opt_out'] = True
    assert 'detailed' not in stats.build_payload(True)


def test_nothing_written_when_consent_off(env, tmp_path):
    for opt in ({'stats_detail_opt_in': False}, {'stats_opt_out': True}):
        env.update({'stats_detail_opt_in': True, 'stats_opt_out': False})
        env.update(opt)
        stats_usage._enabled_checked = None
        stats_usage.record_page('routes_general.home')
        stats_usage.record_error('aot.x', 'ValueError')
        stats_usage.flush()
        assert stats_usage._pages == {} and stats_usage._errors == {}
        assert not (tmp_path / 'usage').exists() or not list((tmp_path / 'usage').iterdir())


def test_nothing_written_when_url_empty(env, monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'STATS_URL', '')
    stats_usage.record_page('routes_general.home')
    stats_usage.flush()
    assert not (tmp_path / 'usage').exists()


def test_consent_withdrawal_removes_existing_files(env, tmp_path):
    stats_usage.record_page('routes_general.home')
    stats_usage.flush()
    assert list((tmp_path / 'usage').iterdir())
    env['stats_detail_opt_in'] = False
    stats_usage._enabled_checked = None
    stats_usage.record_page('routes_general.home')
    assert not list((tmp_path / 'usage').iterdir())


def test_stale_pid_files_pruned(env, tmp_path):
    import os
    import time
    d = tmp_path / 'usage'
    d.mkdir()
    old = d / 'flask_999.json'
    old.write_text('{}')
    t = time.time() - 3 * 86400
    os.utime(old, (t, t))
    stats_usage.record_page('routes_general.home')
    stats_usage.flush()
    assert not old.exists()


def test_view_does_not_create_id_file(env, tmp_path):
    assert stats.build_payload(False)['basic']['id'] is None
    assert not (tmp_path / 'id').exists()
    stats.build_payload(False, persist_id=True)
    assert (tmp_path / 'id').exists()


def test_async_send_skips_overlap(env, monkeypatch):
    import threading
    gate = threading.Event()
    started = []
    monkeypatch.setattr(stats, 'send_anonymous_stats',
                        lambda st=None: (started.append(1), gate.wait(2)))
    assert stats.send_anonymous_stats_async() is True
    assert stats.send_anonymous_stats_async() is False
    gate.set()
    for _ in range(50):
        if stats._send_guard.acquire(blocking=False):
            stats._send_guard.release()
            break
        threading.Event().wait(0.05)
    assert len(started) == 1
