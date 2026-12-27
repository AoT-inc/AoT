# coding=utf-8
"""stats.py / stats_usage.py 보강 시험 — 개인정보 어휘 제한, 파일 입출력 경계."""
import builtins
import json
import logging
import os
import re
import time

import pytest

from aot import config
from aot.utils import stats, stats_usage


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'ID_FILE', str(tmp_path / 'id'))
    monkeypatch.setattr(stats, 'ID_FILE', str(tmp_path / 'id'))
    monkeypatch.setattr(config, 'STATS_USAGE_DIR', str(tmp_path / 'usage'))
    monkeypatch.setattr(config, 'STATS_STATE_FILE', str(tmp_path / 'state.json'))
    monkeypatch.setattr(config, 'STATS_URL', 'https://example.invalid/s')
    monkeypatch.setattr(stats_usage, '_pages', {})
    monkeypatch.setattr(stats_usage, '_errors', {})
    monkeypatch.setattr(stats_usage, '_dirty', False)
    monkeypatch.setattr(stats_usage, '_enabled_checked', None)
    monkeypatch.setattr(stats_usage, '_enabled', False)
    monkeypatch.setattr(stats_usage, '_token', stats_usage._UNSET)
    monkeypatch.setattr(stats_usage, '_last_flush', 0.0)
    monkeypatch.setattr(stats_usage, '_consent_reader', lambda: True)
    return tmp_path


# ------------------------------------------------------------ stats.py
def test_install_id_is_regenerated_when_file_content_is_not_a_uuid(env):
    (env / 'id').write_text('not-a-uuid')
    assert stats.read_install_id() is None
    new = stats.get_install_id()
    assert re.fullmatch(r'[0-9a-f]{32}', new)
    assert (env / 'id').read_text() == new


def test_install_id_creates_missing_directory_and_survives_unwritable_location(env, monkeypatch):
    nested = env / 'a' / 'b' / 'id'
    monkeypatch.setattr(stats, 'ID_FILE', str(nested))
    first = stats.get_install_id()
    assert nested.read_text() == first
    # 파일을 만들 수 없는 곳 (디렉터리가 파일로 막힘) -> 예외 없이 임시 id 를 돌려준다
    blocker = env / 'blocker'
    blocker.write_text('x')
    monkeypatch.setattr(stats, 'ID_FILE', str(blocker / 'id'))
    value = stats.get_install_id()
    assert re.fullmatch(r'[0-9a-f]{32}', value)


def test_read_install_id_returns_none_when_file_missing(env):
    assert stats.read_install_id() is None


def _fake_open_for(path_suffix, content, real_open=builtins.open):
    def _open(file, *a, **k):
        if str(file).endswith(path_suffix):
            import io
            return io.BytesIO(content)
        return real_open(file, *a, **k)
    return _open


def test_platform_kind_is_docker_in_container(monkeypatch):
    monkeypatch.setattr(config, 'DOCKER_CONTAINER', True)
    assert stats._platform_kind() == 'docker'


def test_platform_kind_detects_raspberry_pi_from_device_tree(monkeypatch):
    monkeypatch.setattr(config, 'DOCKER_CONTAINER', False)
    monkeypatch.setattr(builtins, 'open',
                        _fake_open_for('/proc/device-tree/model', b'Raspberry Pi 4 Model B\x00'))
    assert stats._platform_kind() == 'pi'


def test_platform_kind_other_when_device_tree_is_not_a_pi_or_absent(monkeypatch):
    monkeypatch.setattr(config, 'DOCKER_CONTAINER', False)
    monkeypatch.setattr(builtins, 'open', _fake_open_for('/proc/device-tree/model', b'Some Board'))
    assert stats._platform_kind() == 'other'

    def missing(file, *a, **k):
        raise FileNotFoundError(file)
    monkeypatch.setattr(builtins, 'open', missing)
    assert stats._platform_kind() == 'other'


def test_os_family_buckets_unknown_systems(monkeypatch):
    import platform
    for raw, want in (('Linux', 'linux'), ('Darwin', 'darwin'), ('Windows', 'windows'),
                      ('FreeBSD', 'other')):
        monkeypatch.setattr(platform, 'system', lambda raw=raw: raw)
        assert stats._os_family() == want


def test_country_of_maps_zone_to_country_without_network():
    assert stats._country_of('Asia/Seoul') == 'KR'
    assert stats._country_of('America/New_York') == 'US'
    assert stats._country_of('Mars/Olympus') is None
    assert stats._country_of(None) is None


def test_safe_id_rejects_free_text():
    assert stats._safe_id('DHT22') == 'DHT22'
    assert stats._safe_id('my farm') is None
    assert stats._safe_id('a' * 65) is None
    assert stats._safe_id(5) is None


def test_catalog_ids_are_builtin_driver_ids_only():
    for kind, sample in (('input', 'DHT22'), ('output', None), ('function', None)):
        ids = stats._catalog_ids.__wrapped__(kind)
        assert isinstance(ids, frozenset) and ids
        assert 'custom' not in ids
        if sample:
            assert sample in ids


def test_catalog_ids_empty_when_catalog_cannot_load(monkeypatch):
    import aot.utils.inputs as inputs_mod

    def boom(**k):
        raise RuntimeError('broken catalog')
    monkeypatch.setattr(inputs_mod, 'parse_input_information', boom)
    assert stats._catalog_ids.__wrapped__('input') == frozenset()


def test_type_counts_buckets_unknown_and_skips_non_strings(monkeypatch):
    monkeypatch.setattr(stats, '_catalog_ids', lambda kind: frozenset({'DHT22'}))
    got = stats._type_counts(['DHT22', 'DHT22', 'secret-farm-sensor', None, '', 5], 'input')
    assert got == {'DHT22': 2, 'custom': 1}


def test_known_tool_recognises_registered_tools_and_rejects_unknown():
    assert stats._known_tool('overview') is True
    assert stats._known_tool('definitely_not_a_tool') is False


def test_known_tool_false_when_registry_import_fails(monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, 'aot.tools.domain.registry', None)
    assert stats._known_tool('overview') is False


def test_tool_counts_group_unknown_and_unsafe_names_as_other(monkeypatch):
    monkeypatch.setattr(stats, '_known_tool', lambda n: n == 'overview')
    got = stats._tool_counts({'overview': 3, 'find': 2, 'bad name!': 4})
    assert got == {'overview': 3, 'other': 6}


def test_state_file_round_trip_and_corruption_tolerance(env):
    assert stats._read_state() == {}
    stats._write_state({'last_sent': 5})
    assert stats._read_state() == {'last_sent': 5}
    (env / 'state.json').write_text('{broken')
    assert stats._read_state() == {}


def test_write_state_swallows_os_errors(env, monkeypatch):
    monkeypatch.setattr(config, 'STATS_STATE_FILE', str(env / 'nodir' / 'state.json'))
    stats._write_state({'x': 1})  # 예외 없이 끝난다


def test_areas_empty_outside_app_context():
    assert stats._areas() == []


def test_areas_use_loader_inside_app_context(monkeypatch):
    from flask import Flask
    import aot.utils.stats_areas as sa
    monkeypatch.setattr(sa, 'load_areas', lambda: ['water'])
    with Flask('t').app_context():
        assert stats._areas() == ['water']


def test_areas_empty_when_loader_raises(monkeypatch):
    from flask import Flask
    import aot.utils.stats_areas as sa

    def boom():
        raise RuntimeError('x')
    monkeypatch.setattr(sa, 'load_areas', boom)
    with Flask('t').app_context():
        assert stats._areas() == []


def test_detail_enabled_requires_url_opt_in_and_no_opt_out(monkeypatch):
    monkeypatch.setattr(config, 'STATS_URL', 'https://example.invalid')
    cases = [
        ({'stats_opt_out': False, 'stats_detail_opt_in': True}, True),
        ({'stats_opt_out': True, 'stats_detail_opt_in': True}, False),
        ({'stats_opt_out': False, 'stats_detail_opt_in': False}, False),
    ]
    for raw, want in cases:
        monkeypatch.setattr(stats, '_read_db', lambda d, raw=raw: raw)
        assert stats.detail_enabled() is want
    monkeypatch.setattr(config, 'STATS_URL', '')
    monkeypatch.setattr(stats, '_read_db', lambda d: cases[0][0])
    assert stats.detail_enabled() is False


def test_build_payload_reports_uptime_days_and_hides_unknown_timezone(env, monkeypatch):
    monkeypatch.setattr(stats, '_read_db', lambda d: {
        'timezone': 'Not/AZone', 'alembic': 'bad value with spaces', 'counts': {}})
    t0 = time.time() - 86400 * 2
    b = stats.build_payload(False, start_time=t0)['basic']
    assert b['uptime_days'] == pytest.approx(2.0, abs=0.01)
    assert b['timezone'] is None and b['country'] is None
    assert b['alembic_version'] is None


def test_build_payload_includes_areas_only_when_switch_on(env, monkeypatch):
    monkeypatch.setattr(stats, '_areas', lambda: ['water'])
    monkeypatch.setattr(stats, '_read_db', lambda d: {'timezone': 'Asia/Seoul',
                                                       'stats_areas': True})
    assert stats.build_payload(False)['basic']['areas'] == ['water']
    monkeypatch.setattr(stats, '_read_db', lambda d: {'timezone': 'Asia/Seoul',
                                                       'stats_areas': False})
    assert 'areas' not in stats.build_payload(False)['basic']


def test_async_send_returns_false_when_url_unset(monkeypatch):
    monkeypatch.setattr(config, 'STATS_URL', '')
    assert stats.send_anonymous_stats_async() is False


def test_async_send_runs_once_flushes_usage_and_releases_guard(env, monkeypatch):
    import threading
    done = threading.Event()
    calls = []
    monkeypatch.setattr(stats_usage, 'flush', lambda: calls.append('flush'))
    monkeypatch.setattr(stats, 'send_anonymous_stats',
                        lambda st: (calls.append('send'), done.set()))
    assert stats.send_anonymous_stats_async() is True
    assert done.wait(5)
    # 가드가 풀릴 때까지 (스레드 finally) — 이벤트 대기만 쓰고 sleep 은 쓰지 않는다
    for _ in range(1000):
        if stats._send_guard.acquire(blocking=False):
            stats._send_guard.release()
            break
        threading.Event().wait(0.005)
    assert calls == ['flush', 'send']


def test_async_send_inside_app_context(env, monkeypatch):
    import threading
    from flask import Flask, has_app_context
    seen = {}
    done = threading.Event()
    monkeypatch.setattr(stats_usage, 'flush', lambda: None)

    def fake(st):
        seen['ctx'] = has_app_context()
        done.set()
    monkeypatch.setattr(stats, 'send_anonymous_stats', fake)
    assert stats.send_anonymous_stats_async(app=Flask('t')) is True
    assert done.wait(5)
    assert seen['ctx'] is True


def test_send_skipped_when_last_attempt_is_within_interval(env, monkeypatch):
    monkeypatch.setattr(config, 'STATS_INTERVAL', 1000)
    stats._write_state({'last_attempt': 5000})
    called = []
    monkeypatch.setattr(stats.requests, 'post', lambda *a, **k: called.append(1))
    assert stats.send_anonymous_stats(now=5500) is False
    assert not called


# ------------------------------------------------------------ stats_usage.py
def test_normalize_logger_strips_device_suffix_and_buckets_foreign_names():
    assert stats_usage.normalize_logger('aot.inputs.dht22_1a2b3c4d') == 'aot.inputs.dht22'
    assert stats_usage.normalize_logger('requests.packages') == 'other'
    assert stats_usage.normalize_logger('aot.custom_inputs.mine') == 'other'
    assert stats_usage.normalize_logger('aot.bad name!') == 'other'
    assert stats_usage.normalize_logger(None) is None


def test_classify_exception_keeps_builtin_and_known_library_names_only():
    class MyErr(Exception):
        pass
    MyErr.__module__ = 'user_plugin'
    assert stats_usage.classify_exception(ValueError) == 'ValueError'
    import requests
    assert stats_usage.classify_exception(requests.ConnectionError) == 'ConnectionError'
    assert stats_usage.classify_exception(MyErr) == 'Other'

    class AotErr(Exception):
        pass
    AotErr.__module__ = 'aot.utils.thing'
    assert stats_usage.classify_exception(AotErr) == 'AotErr'
    AotErr.__module__ = 'aot.custom_functions.thing'
    assert stats_usage.classify_exception(AotErr) == 'Other'


def test_classify_exception_other_for_non_classes_and_odd_names():
    assert stats_usage.classify_exception(None) == 'Other'
    odd = type('bad-name', (Exception,), {})
    assert stats_usage.classify_exception(odd) == 'Other'


def test_record_page_ignores_static_and_unsafe_endpoints(env):
    for ep in ('static', 'bp.static', '', None, 'a b', '/x?y=1'):
        stats_usage.record_page(ep)
    assert stats_usage._pages == {}
    stats_usage.record_page('routes.home')
    assert stats_usage._pages == {'routes.home': 1}


def test_counter_cap_blocks_new_keys_but_keeps_counting_existing_ones(env, monkeypatch):
    monkeypatch.setattr(stats_usage, 'MAX_KEYS', 2)
    for ep in ('a.one', 'a.two', 'a.three', 'a.one'):
        stats_usage.record_page(ep)
    assert stats_usage._pages == {'a.one': 2, 'a.two': 1}


def test_record_error_requires_valid_logger_and_class(env):
    stats_usage.record_error('', 'ValueError')
    stats_usage.record_error('aot.x', '')
    stats_usage.record_error('aot.x', 'bad-class')
    assert stats_usage._errors == {}
    stats_usage.record_error('aot.x_1a2b3c4d', 'ValueError')
    assert stats_usage._errors == {'aot.x|ValueError': 1}


def test_error_handler_counts_exception_class_and_ignores_own_logger(env):
    h = stats_usage.ErrorCountHandler()
    try:
        raise ZeroDivisionError('secret')
    except ZeroDivisionError:
        import sys
        rec = logging.LogRecord('aot.daemon', logging.ERROR, 'f', 1, 'msg with secret', (),
                                sys.exc_info())
    h.emit(rec)
    h.emit(logging.LogRecord('aot.daemon', logging.ERROR, 'f', 1, 'plain', (), None))
    h.emit(logging.LogRecord('aot.stats', logging.ERROR, 'f', 1, 'own', (), None))
    assert stats_usage._errors == {'aot.daemon|ZeroDivisionError': 1,
                                   'aot.daemon|NoException': 1}


def test_flush_writes_counters_then_read_usage_merges_other_process_files(env):
    stats_usage.record_page('routes.home')
    stats_usage.flush()
    own = os.path.basename(stats_usage._file_path())
    assert json.loads((env / 'usage' / own).read_text())['pages'] == {'routes.home': 1}
    other = env / 'usage' / 'daemon_1.json'
    other.write_text(json.dumps({'pages': {'routes.home': 2, 'bad key!': 9, 'r.x': 'nan'},
                                 'errors': {'aot.d|ValueError': 3, 'only-one': 1,
                                            'a|b|c': 1, 'aot.d|bad-class': 4}}))
    (env / 'usage' / 'broken.json').write_text('{not json')
    (env / 'usage' / 'note.txt').write_text('ignored')
    usage = stats_usage.read_usage()
    # 자기 파일은 건너뛰고 메모리 값을 쓰므로 이중 계산되지 않는다
    assert usage['pages'] == {'routes.home': 3}
    assert usage['errors'] == {'aot.d|ValueError': 3}


def test_read_usage_empty_when_usage_directory_missing(env):
    assert stats_usage.read_usage() == {'pages': {}, 'errors': {}}


def test_flush_drops_counts_when_window_token_changed_by_a_send(env):
    stats_usage.record_page('routes.home')
    assert stats_usage._pages
    (env / 'state.json').write_text(json.dumps({'window': 'new-window'}))
    stats_usage.flush()
    assert stats_usage._pages == {}
    assert stats_usage._token == 'new-window'


def test_flush_does_nothing_when_nothing_changed(env):
    stats_usage.flush()
    assert not (env / 'usage').exists()


def test_flush_noop_when_collection_disabled(env, monkeypatch):
    monkeypatch.setattr(stats_usage, '_consent_reader', lambda: False)
    stats_usage.flush()
    assert not (env / 'usage').exists()


def test_collection_enabled_is_cached_for_refresh_period(env, monkeypatch):
    clock = {'t': 1000.0}
    monkeypatch.setattr(stats_usage, '_mono', lambda: clock['t'])
    answers = iter([True, False])
    monkeypatch.setattr(stats_usage, '_consent_reader', lambda: next(answers))
    assert stats_usage.collection_enabled() is True
    clock['t'] += stats_usage.CONSENT_REFRESH_SECONDS - 1
    assert stats_usage.collection_enabled() is True       # 캐시
    clock['t'] += 2
    assert stats_usage.collection_enabled() is False      # 갱신 -> 동의 철회


def test_collection_disabled_when_consent_reader_raises(env, monkeypatch):
    def boom():
        raise RuntimeError('db down')
    monkeypatch.setattr(stats_usage, '_consent_reader', boom)
    assert stats_usage.collection_enabled() is False


def test_maybe_flush_throttles_to_flush_interval(env, monkeypatch):
    clock = {'t': 10000.0}
    monkeypatch.setattr(stats_usage, '_mono', lambda: clock['t'])
    calls = []
    monkeypatch.setattr(stats_usage, 'flush', lambda: calls.append(1))
    stats_usage._maybe_flush()
    stats_usage._maybe_flush()
    assert len(calls) == 1
    clock['t'] += stats_usage.FLUSH_SECONDS
    stats_usage._maybe_flush()
    assert len(calls) == 2


def test_reset_window_clears_memory_and_json_files_only(env):
    stats_usage.record_page('routes.home')
    d = env / 'usage'
    d.mkdir(exist_ok=True)
    (d / 'a.json').write_text('{}')
    (d / 'keep.txt').write_text('x')
    stats_usage.reset_window()
    assert stats_usage._pages == {}
    assert not (d / 'a.json').exists() and (d / 'keep.txt').exists()


def test_reset_window_without_directory_does_not_raise(env):
    stats_usage.reset_window()


def test_install_sets_sanitised_role_and_is_idempotent(monkeypatch):
    root = logging.getLogger()
    before = list(root.handlers)
    monkeypatch.setattr(stats_usage, '_handler', None)
    monkeypatch.setattr(stats_usage, '_role', 'proc')
    import atexit
    monkeypatch.setattr(atexit, 'register', lambda f: None)
    try:
        stats_usage.install('Flask-Worker 1!')
        assert stats_usage._role == 'flaskworker1'
        h = stats_usage._handler
        stats_usage.install('')
        assert stats_usage._role == 'proc'
        assert stats_usage._handler is h
        assert root.handlers.count(h) == 1
    finally:
        for h in list(root.handlers):
            if h not in before:
                root.removeHandler(h)


def test_flask_hook_counts_only_get_requests(env, monkeypatch):
    from flask import Flask
    monkeypatch.setattr(stats_usage, '_handler', object())  # install 이 핸들러를 더 달지 않게
    app = Flask('t')

    @app.route('/home')
    def home():
        return 'ok'

    @app.route('/post', methods=['POST'])
    def post():
        return 'ok'
    stats_usage.register_flask_hook(app)
    c = app.test_client()
    c.get('/home')
    c.post('/post')
    assert stats_usage._pages == {'home': 1}
