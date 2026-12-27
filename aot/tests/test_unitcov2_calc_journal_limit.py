# coding=utf-8
"""journal_limit 보강 시험 — 경계값, 설정 파일 우선순위, 쓰기·적용 실패 경로.

/etc 와 journald 는 건드리지 않는다: 설정 경로는 tmp_path, subprocess 는 가짜.
"""
import os
import subprocess

import pytest

from aot.utils import journal_limit as jl


@pytest.fixture
def env(tmp_path, monkeypatch):
    conf_dir = tmp_path / 'journald.conf.d'
    monkeypatch.setattr(jl, 'CONF_DIR', str(conf_dir))
    monkeypatch.setattr(jl, 'MAIN_CONF', str(tmp_path / 'journald.conf'))
    monkeypatch.setattr(jl, 'CONF_PATH', str(conf_dir / 'aot.conf'))
    monkeypatch.setattr(jl, 'supported', lambda: True)
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
    monkeypatch.setattr(jl.subprocess, 'run', fake_run)
    return tmp_path, conf_dir, calls


def _write(path, text):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with open(str(path), 'w') as f:
        f.write(text)


# --------------------------------------------------------------- 크기 해석
@pytest.mark.parametrize('text,mb', [
    ('500M', 500), ('500MB', 500), ('500MiB', 500), ('500 m', 500),
    ('1G', 1024), ('2T', 2 * 1024 * 1024), ('1024K', 1), ('1536K', 1.5),
    ('  64M  ', 64), ('0', 0),
])
def test_parse_size_mb_understands_journald_units(text, mb):
    assert jl.parse_size_mb(text) == pytest.approx(mb)


@pytest.mark.parametrize('text', ['1.2.3M', 'M', '-5M', '5X', '5 M B', '--', '5MM'])
def test_parse_size_mb_returns_none_for_malformed_text(text):
    assert jl.parse_size_mb(text) is None


# --------------------------------------------------------------- 범위 검사
@pytest.mark.parametrize('value,want', [(50, 50), (10240, 10240), (' 100 ', 100), ('500', 500)])
def test_validate_mb_accepts_inclusive_bounds_and_numeric_strings(value, want):
    assert jl.validate_mb(value) == want


@pytest.mark.parametrize('value', [49, 10241, 0, -1, True, False, '1e3', '50.5', 'abc', ''])
def test_validate_mb_rejects_out_of_range_or_non_integers(value):
    with pytest.raises(ValueError):
        jl.validate_mb(value)


def test_validate_mb_rejects_none():
    with pytest.raises(ValueError):
        jl.validate_mb(None)


# --------------------------------------------------------------- 환경 판정
def test_supported_false_inside_docker(monkeypatch):
    monkeypatch.setattr(jl, 'is_docker', lambda: True)
    assert jl.supported() is False


def test_supported_requires_systemd_runtime_directory(monkeypatch):
    monkeypatch.setattr(jl, 'is_docker', lambda: False)
    seen = []
    monkeypatch.setattr(jl.os.path, 'isdir', lambda p: seen.append(p) or p == '/run/systemd/system')
    assert jl.supported() is True
    monkeypatch.setattr(jl.os.path, 'isdir', lambda p: False)
    assert jl.supported() is False
    assert seen == ['/run/systemd/system']


# --------------------------------------------------------------- 설정 파일 읽기
def test_setting_in_ignores_other_sections_comments_and_takes_last_value(env):
    tmp, _, _ = env
    f = tmp / 'x.conf'
    _write(f, "[Other]\nSystemMaxUse=9G\n[Journal]\n# SystemMaxUse=1G\n; SystemMaxUse=2G\n"
              "SystemMaxUse=100M\nSystemMaxUse = 200M \n[Else]\nSystemMaxUse=3G\n")
    assert jl._setting_in(str(f)) == '200M'


def test_setting_in_section_name_is_case_insensitive_and_key_is_exact(env):
    tmp, _, _ = env
    f = tmp / 'x.conf'
    _write(f, "[JOURNAL]\nsystemmaxuse=1G\nRuntimeMaxUse=5M\n")
    assert jl._setting_in(str(f)) is None  # 키 철자는 대소문자 구분


def test_setting_in_returns_none_for_missing_file_and_for_binary_garbage(env):
    tmp, _, _ = env
    assert jl._setting_in(str(tmp / 'nope.conf')) is None
    f = tmp / 'bin.conf'
    f.write_bytes(b'\xff\xfe\x00\x01\n[Journal]\nSystemMaxUse=7M\n')
    assert jl._setting_in(str(f)) == '7M'


def test_conf_files_are_ordered_main_first_then_dropins_by_name(env):
    tmp, conf_dir, _ = env
    for name in ('90-b.conf', '10-a.conf', 'ignored.txt'):
        _write(conf_dir / name, '')
    files = jl._conf_files()
    assert [os.path.basename(p) for p in files] == ['journald.conf', '10-a.conf', '90-b.conf']


def test_effective_setting_later_file_overrides_earlier(env):
    tmp, conf_dir, _ = env
    _write(tmp / 'journald.conf', '[Journal]\nSystemMaxUse=1G\n')
    _write(conf_dir / '10-a.conf', '[Journal]\nSystemMaxUse=300M\n')
    _write(conf_dir / '20-b.conf', '[Journal]\nRuntimeMaxUse=1M\n')
    mb, path = jl.effective_setting()
    assert mb == 300 and path.endswith('10-a.conf')


def test_effective_setting_is_none_when_nothing_configured(env):
    assert jl.effective_setting() == (None, None)


def test_effective_setting_reports_source_even_when_value_unparsable(env):
    tmp, conf_dir, _ = env
    _write(conf_dir / 'aot.conf', '[Journal]\nSystemMaxUse=lots\n')
    mb, path = jl.effective_setting()
    assert mb is None and path.endswith('aot.conf')


def test_foreign_setting_skips_our_own_file(env):
    tmp, conf_dir, _ = env
    _write(conf_dir / 'aot.conf', '[Journal]\nSystemMaxUse=500M\n')
    assert jl._foreign_setting() is None
    _write(conf_dir / '50-site.conf', '[Journal]\nSystemMaxUse=2G\n')
    assert jl._foreign_setting().endswith('50-site.conf')


# --------------------------------------------------------------- 디스크 사용량
def test_disk_usage_mb_parses_journalctl_summary(monkeypatch):
    out = 'Archived and active journals take up 3.9G in the file system.\n'
    monkeypatch.setattr(jl.subprocess, 'run',
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=out, stderr=''))
    assert jl.disk_usage_mb() == pytest.approx(3.9 * 1024)


def test_disk_usage_mb_none_when_output_unrecognised(monkeypatch):
    monkeypatch.setattr(jl.subprocess, 'run',
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout='???', stderr=''))
    assert jl.disk_usage_mb() is None
    monkeypatch.setattr(jl.subprocess, 'run',
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=None, stderr=''))
    assert jl.disk_usage_mb() is None


@pytest.mark.parametrize('exc', [FileNotFoundError('journalctl'),
                                 subprocess.TimeoutExpired('journalctl', 10)])
def test_disk_usage_mb_none_when_command_cannot_run(monkeypatch, exc):
    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(jl.subprocess, 'run', boom)
    assert jl.disk_usage_mb() is None


# --------------------------------------------------------------- 상태
def test_read_state_unsupported_has_only_the_flag(monkeypatch):
    monkeypatch.setattr(jl, 'supported', lambda: False)
    assert jl.read_state() == {'supported': False}


def test_read_state_without_any_limit_reports_defaults_and_not_managed_elsewhere(env, monkeypatch):
    monkeypatch.setattr(jl, 'disk_usage_mb', lambda: 12.5)
    st = jl.read_state()
    assert st['limit_mb'] is None and st['limit_source'] is None
    assert st['managed_elsewhere'] is False
    assert st['usage_mb'] == 12.5
    assert (st['default_mb'], st['min_mb'], st['max_mb']) == (500, 50, 10240)


# --------------------------------------------------------------- 쓰기·적용
def test_apply_writes_exact_config_with_mode_644_and_leaves_no_temp_files(env):
    _, conf_dir, calls = env
    ok, msg = jl.apply('750')
    assert (ok, msg) == (True, 'ok')
    text = (conf_dir / 'aot.conf').read_text()
    assert text.endswith('[Journal]\nSystemMaxUse=750M\n')
    assert oct((conf_dir / 'aot.conf').stat().st_mode & 0o777) == '0o644'
    assert os.listdir(str(conf_dir)) == ['aot.conf']
    assert calls == [['systemctl', 'restart', 'systemd-journald'],
                     ['journalctl', '--vacuum-size=750M']]


def test_apply_replaces_previous_value_of_our_own_file(env):
    _, conf_dir, _ = env
    jl.apply(100)
    jl.apply(200)
    assert 'SystemMaxUse=200M' in (conf_dir / 'aot.conf').read_text()
    assert 'SystemMaxUse=100M' not in (conf_dir / 'aot.conf').read_text()


def test_apply_reports_unwritable_directory_without_raising(env):
    tmp, conf_dir, calls = env
    conf_dir.parent.mkdir(exist_ok=True)
    conf_dir.write_text('i am a file, not a directory')
    ok, msg = jl.apply(500)
    assert ok is False and msg.startswith('cannot write config')
    assert calls == []


def test_apply_removes_temp_file_when_final_rename_fails(env, monkeypatch):
    _, conf_dir, calls = env

    def boom(src, dst):
        raise PermissionError('read-only fs')
    monkeypatch.setattr(jl.os, 'replace', boom)
    ok, msg = jl.apply(500)
    assert ok is False and 'cannot write config' in msg
    assert os.listdir(str(conf_dir)) == []
    assert calls == []


def test_apply_reports_nonzero_exit_and_missing_binary_but_keeps_saved_file(env, monkeypatch):
    _, conf_dir, _ = env

    def run(cmd, **kw):
        if cmd[0] == 'systemctl':
            return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=' denied \n')
        raise FileNotFoundError('journalctl')
    monkeypatch.setattr(jl.subprocess, 'run', run)
    ok, msg = jl.apply(500)
    assert ok is False
    assert msg.startswith('saved, but apply failed')
    assert 'systemctl: denied' in msg and 'journalctl:' in msg
    assert (conf_dir / 'aot.conf').exists()


def test_apply_rejects_invalid_and_unsupported_before_touching_disk(env, monkeypatch):
    _, conf_dir, calls = env
    assert jl.apply('abc') == (False, 'invalid value')
    assert jl.apply(None) == (False, 'invalid value')
    assert jl.apply(49) == (False, 'invalid value')
    monkeypatch.setattr(jl, 'supported', lambda: False)
    assert jl.apply(500) == (False, 'unsupported environment')
    assert not conf_dir.exists() and calls == []


def test_apply_refuses_to_override_a_person_made_setting(env):
    tmp, conf_dir, calls = env
    _write(conf_dir / '50-site.conf', '[Journal]\nSystemMaxUse=2G\n')
    ok, msg = jl.apply(500)
    assert ok is False and msg.startswith('managed elsewhere')
    assert not (conf_dir / 'aot.conf').exists() and calls == []


# --------------------------------------------------------------- 기본값 적용
def test_ensure_default_applies_500m_when_nothing_configured(env):
    _, conf_dir, _ = env
    assert jl.ensure_default() is True
    assert 'SystemMaxUse=500M' in (conf_dir / 'aot.conf').read_text()


def test_ensure_default_is_false_and_silent_when_apply_step_fails(env, monkeypatch):
    def run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='x')
    monkeypatch.setattr(jl.subprocess, 'run', run)
    assert jl.ensure_default() is False


def test_ensure_default_never_raises(env, monkeypatch):
    def boom():
        raise RuntimeError('disk gone')
    monkeypatch.setattr(jl, 'effective_setting', boom)
    assert jl.ensure_default() is False


def test_ensure_default_noop_when_unsupported(env, monkeypatch):
    _, conf_dir, calls = env
    monkeypatch.setattr(jl, 'supported', lambda: False)
    assert jl.ensure_default() is False
    assert calls == [] and not conf_dir.exists()
