# coding=utf-8
"""utils/tools.py — 내보내기 압축, 보고서 예약 시각, 에너지·출력 사용량 계산.

Influx·데몬 DB·셸 명령은 경계로 보고 가짜로 바꾼다. 시계는 tools.datetime/tools.time 을 대신하는
고정 시계로 바꾸고, 지역 시간대는 TZ 환경변수로 정한다(서머타임 시험은 America/New_York).
"""
import csv
import datetime as real_dt
import io
import os
import time as real_time
import types
import zipfile
from types import SimpleNamespace

import pytest

from aot.utils import tools as T


# ------------------------------------------------------------ 고정 시계
@pytest.fixture
def local_tz(monkeypatch):
    def set_tz(name):
        monkeypatch.setenv('TZ', name)
        real_time.tzset()
    yield set_tz
    monkeypatch.undo()
    real_time.tzset()


@pytest.fixture
def clock(monkeypatch, local_tz):
    """`clock(local_tz_name, naive_local_now)` — tools 가 보는 지금을 고정한다."""
    def set_clock(tz_name, now_local):
        local_tz(tz_name)

        class FDateTime(real_dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(now_local.year, now_local.month, now_local.day, now_local.hour,
                           now_local.minute, now_local.second, now_local.microsecond)
            today = now

        class FDate(real_dt.date):
            @classmethod
            def today(cls):
                return cls(now_local.year, now_local.month, now_local.day)
        fake_dt = types.SimpleNamespace(datetime=FDateTime, date=FDate, timedelta=real_dt.timedelta,
                                        timezone=real_dt.timezone)
        epoch = real_time.mktime(now_local.timetuple())
        fake_time = types.SimpleNamespace(time=lambda: epoch, mktime=real_time.mktime,
                                          strftime=real_time.strftime)
        monkeypatch.setattr(T, 'datetime', fake_dt)
        monkeypatch.setattr(T, 'time', fake_time)
        return epoch
    return set_clock


def _local_epoch(tz, y, m, d, h=0, mi=0):
    import pytz
    from aot.utils.timekit import wall_to_utc
    return wall_to_utc(real_dt.datetime(y, m, d, h, mi), pytz.timezone(tz)).timestamp()


# ------------------------------------------------------------ next_schedule
def test_daily_schedule_is_today_when_the_hour_has_not_passed(clock):
    clock('Asia/Seoul', real_dt.datetime(2026, 6, 10, 8, 0))
    assert T.next_schedule('daily', set_hour=9) == _local_epoch('Asia/Seoul', 2026, 6, 10, 9)


def test_daily_schedule_moves_to_tomorrow_once_the_hour_has_passed(clock):
    clock('Asia/Seoul', real_dt.datetime(2026, 6, 10, 9, 0, 1))
    assert T.next_schedule('daily', set_hour=9) == _local_epoch('Asia/Seoul', 2026, 6, 11, 9)


def test_daily_schedule_rolls_over_month_and_year_ends(clock):
    clock('Asia/Seoul', real_dt.datetime(2026, 12, 31, 23, 0))
    assert T.next_schedule('daily', set_hour=3) == _local_epoch('Asia/Seoul', 2027, 1, 1, 3)


def test_monthly_schedule_this_month_or_next(clock):
    clock('Asia/Seoul', real_dt.datetime(2026, 6, 10, 12, 0))
    assert T.next_schedule('monthly', set_day=15, set_hour=6) == _local_epoch('Asia/Seoul', 2026, 6, 15, 6)
    assert T.next_schedule('monthly', set_day=5, set_hour=6) == _local_epoch('Asia/Seoul', 2026, 7, 5, 6)


def test_monthly_schedule_in_december_rolls_into_january_of_next_year(clock):
    clock('Asia/Seoul', real_dt.datetime(2026, 12, 20, 0, 0))
    assert T.next_schedule('monthly', set_day=5, set_hour=0) == _local_epoch('Asia/Seoul', 2027, 1, 5, 0)


def test_monthly_schedule_same_day_before_and_after_the_hour(clock):
    clock('Asia/Seoul', real_dt.datetime(2026, 6, 15, 5, 59))
    assert T.next_schedule('monthly', set_day=15, set_hour=6) == _local_epoch('Asia/Seoul', 2026, 6, 15, 6)
    clock('Asia/Seoul', real_dt.datetime(2026, 6, 15, 6, 1))
    assert T.next_schedule('monthly', set_day=15, set_hour=6) == _local_epoch('Asia/Seoul', 2026, 7, 15, 6)


def test_weekly_schedule_targets_a_later_weekday_in_the_same_week(clock):
    clock('Asia/Seoul', real_dt.datetime(2026, 6, 10, 12, 0))          # 수요일
    got = T.next_schedule('weekly', set_day=5, set_hour=6)             # 1=월 ... 5=금
    assert got == _local_epoch('Asia/Seoul', 2026, 6, 12, 6)


def test_weekly_schedule_for_an_earlier_weekday_goes_to_next_week(clock):
    clock('Asia/Seoul', real_dt.datetime(2026, 6, 10, 12, 0))          # 수요일
    assert T.next_schedule('weekly', set_day=1, set_hour=6) == _local_epoch('Asia/Seoul', 2026, 6, 15, 6)   # 다음 월요일
    assert T.next_schedule('weekly', set_day=7, set_hour=0) == _local_epoch('Asia/Seoul', 2026, 6, 14, 0)   # 이번 일요일


def test_weekly_schedule_on_the_target_weekday_itself_is_seven_days_later(clock):
    clock('Asia/Seoul', real_dt.datetime(2026, 6, 10, 1, 0))           # 수요일 새벽
    assert T.next_schedule('weekly', set_day=3, set_hour=6) == _local_epoch('Asia/Seoul', 2026, 6, 17, 6)


def test_unknown_time_span_returns_none(clock):
    clock('Asia/Seoul', real_dt.datetime(2026, 6, 10, 1, 0))
    assert T.next_schedule('hourly', set_hour=1) is None


@pytest.mark.xfail(strict=True, reason=(
    "defect: aot/utils/tools.py:225-227 next_schedule('daily') for tomorrow = local midnight epoch + 3600*set_hour; "
    "on the NY spring-forward day (2026-03-08) set_hour=9 -> 10:00 EDT, expected 09:00 EDT (report lands 1 h late); "
    "fall-back day lands 1 h early"))
def test_daily_schedule_keeps_wall_clock_hour_on_dst_start_day(clock):
    clock('America/New_York', real_dt.datetime(2026, 3, 7, 12, 0))
    assert T.next_schedule('daily', set_hour=9) == _local_epoch('America/New_York', 2026, 3, 8, 9)


@pytest.mark.xfail(strict=True, reason=(
    "defect: aot/utils/tools.py:213-215 next_schedule('weekly') = target-day local midnight epoch + 3600*set_hour; "
    "target Sunday 2026-03-08 (NY spring-forward), set_hour=9 -> 10:00 EDT, expected 09:00 local wall clock"))
def test_weekly_schedule_keeps_wall_clock_hour_when_target_day_is_a_dst_change_day(clock):
    clock('America/New_York', real_dt.datetime(2026, 3, 5, 12, 0))     # 목요일 -> 일요일 3/8 09:00
    assert T.next_schedule('weekly', set_day=7, set_hour=9) == _local_epoch('America/New_York', 2026, 3, 8, 9)


def test_weekly_schedule_across_dst_end_is_exact_when_target_midnight_is_after_the_change(clock):
    clock('America/New_York', real_dt.datetime(2026, 10, 29, 12, 0))   # 목요일 -> 월요일 11/2 06:00 (전환은 11/1)
    assert T.next_schedule('weekly', set_day=1, set_hour=6) == _local_epoch('America/New_York', 2026, 11, 2, 6)


def test_daily_schedule_without_dst_in_between_is_exact_in_new_york(clock):
    clock('America/New_York', real_dt.datetime(2026, 6, 10, 12, 0))
    assert T.next_schedule('daily', set_hour=9) == _local_epoch('America/New_York', 2026, 6, 11, 9)


# ------------------------------------------------------------ 압축 도우미
def _tree(root):
    (root / 'a').mkdir(parents=True)
    (root / 'a' / 'b').mkdir()
    (root / 'top.txt').write_text('1')
    (root / 'a' / 'nested.txt').write_text('2')
    (root / 'a' / 'b' / 'deep.txt').write_text('3')
    (root / '__init__.py').write_text('')
    (root / 'a' / 'mod.pyc').write_bytes(b'\x00')
    (root / 'a' / 'keep.py').write_text('x')


def _names(buf_or_path):
    with zipfile.ZipFile(buf_or_path) as z:
        return sorted(z.namelist())


def test_zip_write_dir_preserves_relative_paths_and_skips_pyc_and_named_files(tmp_path):
    src = tmp_path / 'src'
    _tree(src)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        T._zip_write_dir(z, str(src), 'pfx', skip_names={'__init__.py'})
    assert _names(buf) == ['pfx/a/b/deep.txt', 'pfx/a/keep.py', 'pfx/a/nested.txt', 'pfx/top.txt']


def test_zip_write_dir_missing_directory_is_a_noop(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        T._zip_write_dir(z, str(tmp_path / 'nope'), 'pfx')
    assert _names(buf) == []


def test_upload_directories_registry_names_are_unique():
    names = [n for _p, n in T.UPLOAD_DIRECTORIES]
    assert len(names) == len(set(names)) and 'uploads_notes' in names


# ------------------------------------------------------------ 설정 내보내기
@pytest.fixture
def export_env(tmp_path, monkeypatch):
    db = tmp_path / 'aot.db'
    db.write_bytes(b'SQLITE')
    dirs = {}
    for attr, prefix in (('PATH_FUNCTIONS_CUSTOM', 'custom_functions'), ('PATH_ACTIONS_CUSTOM', 'custom_actions'),
                         ('PATH_INPUTS_CUSTOM', 'custom_inputs'), ('PATH_OUTPUTS_CUSTOM', 'custom_outputs'),
                         ('PATH_WIDGETS_CUSTOM', 'custom_widgets'), ('PATH_USER_SCRIPTS', 'user_scripts'),
                         ('PATH_TEMPLATE_USER', 'user_html'), ('PATH_PYTHON_CODE_USER', 'user_python_code')):
        d = tmp_path / prefix
        d.mkdir()
        monkeypatch.setattr(T, attr, str(d))
        dirs[prefix] = d
    uploads = []
    for i, (_p, name) in enumerate(T.UPLOAD_DIRECTORIES):
        d = tmp_path / ('up_%s' % name)
        d.mkdir()
        uploads.append((str(d), name))
        dirs[name] = d
    monkeypatch.setattr(T, 'UPLOAD_DIRECTORIES', uploads)
    monkeypatch.setattr(T, 'SQL_DATABASE_AOT', str(db))
    monkeypatch.setattr(T, 'set_user_grp', lambda *a, **k: None)
    return dirs


def test_settings_export_contains_database_custom_code_and_nested_uploads(export_env):
    (export_env['custom_inputs'] / 'my_input.py').write_text('x')
    (export_env['custom_inputs'] / '__init__.py').write_text('')
    (export_env['uploads_notes'] / '2026' / '06').mkdir(parents=True)
    (export_env['uploads_notes'] / '2026' / '06' / 'pic.jpg').write_bytes(b'jpg')
    status, data = T.create_settings_export()
    assert status == 0
    names = _names(data)
    assert 'aot.db' in names
    assert 'custom_inputs/my_input.py' in names and 'custom_inputs/__init__.py' not in names
    assert 'uploads_notes/2026/06/pic.jpg' in names                 # YYYY/MM 하위 경로 보존


def test_settings_export_fails_with_a_reason_when_database_file_is_missing(export_env, monkeypatch):
    # A backup without aot.db must not be reported as success (#900 SFW-1).
    monkeypatch.setattr(T, 'SQL_DATABASE_AOT', '/nonexistent/aot.db')
    status, msg = T.create_settings_export()
    assert status == 1
    assert isinstance(msg, str) and '/nonexistent/aot.db' in msg


def test_settings_export_writes_to_save_path_and_returns_it(export_env, tmp_path, monkeypatch):
    chown = []
    monkeypatch.setattr(T, 'set_user_grp', lambda p, u, g: chown.append((p, u, g)))
    target = tmp_path / 'out.zip'
    status, path = T.create_settings_export(save_path=str(target))
    assert (status, path) == (0, str(target))
    assert 'aot.db' in _names(str(target)) and chown == [(str(target), 'aot', 'aot')]


def test_settings_export_failure_returns_status_one_with_the_error(export_env, tmp_path):
    status, err = T.create_settings_export(save_path=str(tmp_path / 'no_such_dir' / 'x.zip'))
    assert status == 1 and isinstance(err, Exception)


# ------------------------------------------------------------ 측정값 내보내기
@pytest.fixture
def influx_env(tmp_path, monkeypatch):
    monkeypatch.setattr(T, 'INSTALL_DIRECTORY', str(tmp_path))
    monkeypatch.setattr(T, 'db_retrieve_table_daemon',
                        lambda model, entry=None: SimpleNamespace(measurement_db_dbname="my db; rm -rf /"))
    monkeypatch.setattr(T, 'set_user_grp', lambda *a, **k: None)
    seen = {}

    def run(cmd, user=None):
        seen['cmd'], seen['user'] = cmd, user
        backup = tmp_path / 'influx_backup'
        (backup / 'ignored_subdir').mkdir(exist_ok=True)
        (backup / 'meta.json').write_text('{}')
        (backup / 'data.tar').write_bytes(b'tar')
        return 'ok', '', seen.get('status', 0)
    monkeypatch.setattr(T, 'cmd_output', run)
    return seen, tmp_path


def test_measurements_export_v1_quotes_the_database_name_and_zips_flat_files(influx_env):
    seen, tmp = influx_env
    status, data = T.create_measurements_export('1.8.10')
    assert status == 0
    assert seen['cmd'].startswith('/usr/bin/influxd backup -database ')
    assert "'my db; rm -rf /'" in seen['cmd']                          # 셸 인용: 명령 주입 방지
    assert seen['user'] == 'root'
    assert _names(data) == ['data.tar', 'meta.json']
    assert not (tmp / 'influx_backup').exists()                       # 임시 디렉터리 정리


def test_measurements_export_v2_uses_influx_cli_and_replaces_a_stale_backup_dir(influx_env):
    seen, tmp = influx_env
    stale = tmp / 'influx_backup'
    stale.mkdir()
    (stale / 'old.bin').write_bytes(b'old')
    status, data = T.create_measurements_export('2.7.1')
    assert status == 0 and seen['cmd'].startswith('/usr/bin/influx backup --org aot ')
    assert 'old.bin' not in _names(data)


def test_measurements_export_unknown_version_is_an_error_without_running_anything(influx_env):
    seen, _tmp = influx_env
    status, msg = T.create_measurements_export('3.0')
    assert status == 1 and 'Could not determine influxdb version: 3.0' in msg and 'cmd' not in seen


def test_measurements_export_reports_failed_backup_command(influx_env):
    seen, _tmp = influx_env
    seen['status'] = 2
    status, msg = T.create_measurements_export('2.0')
    assert status == 1 and 'status=2' in msg


def test_measurements_export_saves_to_path(influx_env, tmp_path):
    out = tmp_path / 'm.zip'
    status, path = T.create_measurements_export('1.8', save_path=str(out))
    assert (status, path) == (0, str(out)) and _names(str(out)) == ['data.tar', 'meta.json']


def test_measurements_export_returns_error_tuple_when_settings_cannot_be_read(influx_env, monkeypatch):
    def boom(model, entry=None):
        raise RuntimeError('db locked')
    monkeypatch.setattr(T, 'db_retrieve_table_daemon', boom)
    status, err = T.create_measurements_export('1.8')
    assert status == 1 and isinstance(err, RuntimeError)


# ------------------------------------------------------------ 전류 → 에너지
class FakeQuery:
    def __init__(self, items):
        self.items = list(items)

    def filter(self, *a, **k):
        return self

    def first(self):
        return self.items[0] if self.items else None

    def all(self):
        return list(self.items)


def test_return_energy_usage_averages_current_for_each_window_only_for_amp_channels(monkeypatch):
    asked = []

    def avg(device_id, unit, channel, seconds, measure=None):
        asked.append((device_id, unit, channel, seconds, measure))
        return {3600: 1.0, 86400: 2.0, 604800: 0.0, 2629800: None}[seconds]
    monkeypatch.setattr(T, 'average_past_seconds', avg)
    monkeypatch.setattr(T, 'return_measurement_info', lambda dm, conv: (1, 'A', 'electrical_current'))
    eu = SimpleNamespace(unique_id='e1', device_id='dev1', measurement_id='m1')
    stats, graph = T.return_energy_usage([eu], FakeQuery([SimpleNamespace(conversion_id=None)]), FakeQuery([]))
    assert stats['e1'] == {'hour': 1.0, 'day': 2.0, 'week': 0, 'month': 0}     # 0/None 은 0 으로 둔다
    assert [a[3] for a in asked] == [3600, 86400, 604800, 2629800]
    assert graph['e1']['main']['unit'] == 'A' and graph['e1']['main']['device_id'] == 'dev1'


def test_return_energy_usage_skips_non_amp_units_and_missing_measurements(monkeypatch):
    monkeypatch.setattr(T, 'average_past_seconds', lambda *a, **k: pytest.fail('should not query'))
    monkeypatch.setattr(T, 'return_measurement_info', lambda dm, conv: (0, 'C', 'temperature'))
    eu = SimpleNamespace(unique_id='e1', device_id='dev1', measurement_id='m1')
    stats, _g = T.return_energy_usage([eu], FakeQuery([]), FakeQuery([]))
    assert stats['e1'] == {'hour': 0, 'day': 0, 'week': 0, 'month': 0}


@pytest.fixture
def farm_ny(monkeypatch):
    import aot.utils.timekit as tk
    monkeypatch.setattr(tk, '_system_tz_name', lambda: 'America/New_York')


def _calc(monkeypatch, avg, start, end, volts=230):
    monkeypatch.setattr(T, 'return_measurement_info', lambda dm, conv: (2, 'A', 'electrical_current'))
    got = {}

    def average(device_id, unit, channel, s, e, measure=None):
        got.update(device_id=device_id, unit=unit, channel=channel, start=s, end=e, measure=measure)
        return avg
    monkeypatch.setattr(T, 'average_start_end_seconds', average)
    eu = SimpleNamespace(unique_id='e1', device_id='dev1', measurement_id='m1')
    out = T.calc_energy_usage('e1', {}, start, end, FakeQuery([eu]),
                              FakeQuery([SimpleNamespace(conversion_id=None)]), FakeQuery([]), volts)
    return out, got


def test_calc_energy_usage_kwh_is_volts_times_amps_times_hours(monkeypatch, farm_ny):
    (usage, graph, ps, pe), got = _calc(monkeypatch, 2.0, '06/10/2026 00:00', '06/10/2026 12:00')
    assert usage['e1']['average_amps'] == 2.0 and usage['e1']['hours'] == 12
    assert usage['e1']['kwh'] == pytest.approx(230 * 2.0 / 1000 * 12)           # 5.52 kWh
    assert got['start'] == '2026-06-10T04:00:00.000000Z'                         # EDT = UTC-4
    assert got['end'] == '2026-06-10T16:00:00.000000Z'
    assert ps == {'e1': '06/10/2026 00:00'} and pe == {'e1': '06/10/2026 12:00'}
    assert graph['e1']['calculate']['start_time_epoch'] == _local_epoch('America/New_York', 2026, 6, 10, 0)


def test_calc_energy_usage_hours_use_real_elapsed_time_across_dst_start(monkeypatch, farm_ny):
    # 뉴욕 2026-03-08 은 23 시간짜리 하루
    (usage, _g, _ps, _pe), got = _calc(monkeypatch, 1.0, '03/08/2026 00:00', '03/09/2026 00:00', volts=100)
    assert usage['e1']['hours'] == 23
    assert usage['e1']['kwh'] == pytest.approx(100 * 1.0 / 1000 * 23)
    assert got['start'] == '2026-03-08T05:00:00.000000Z' and got['end'] == '2026-03-09T04:00:00.000000Z'


def test_calc_energy_usage_short_spans_are_billed_as_at_least_one_hour(monkeypatch, farm_ny):
    (usage, *_), _ = _calc(monkeypatch, 1.0, '06/10/2026 00:00', '06/10/2026 00:10', volts=1000)
    assert usage['e1']['hours'] == 1 and usage['e1']['kwh'] == pytest.approx(1.0)


def test_calc_energy_usage_without_data_reports_zeroes(monkeypatch, farm_ny):
    (usage, *_), _ = _calc(monkeypatch, None, '06/10/2026 00:00', '06/10/2026 12:00')
    assert usage['e1'] == {'average_amps': 0, 'kwh': 0, 'hours': 0}


def test_calc_energy_usage_rejects_malformed_dates(monkeypatch, farm_ny):
    with pytest.raises(ValueError):
        _calc(monkeypatch, 1.0, '2026-06-10', '06/10/2026 12:00')


def test_calc_energy_usage_tolerates_surrounding_whitespace(monkeypatch, farm_ny):
    (usage, *_), _ = _calc(monkeypatch, 1.0, ' 06/10/2026 00:00 ', '06/10/2026 02:00\n', volts=1000)
    assert usage['e1']['hours'] == 2


# ------------------------------------------------------------ 출력 사용량·비용
def _usage_env(monkeypatch, clock, today, dayofmonth, amps=2.0, volts=230.0, cost=0.1, channels=(0,),
               channels_dict=None, on_fraction=0.5):
    clock('Asia/Seoul', today)
    calls = []

    def sec_on(output_id, seconds, output_channel=None):
        calls.append((output_id, seconds, output_channel))
        return seconds * on_fraction
    monkeypatch.setattr(T, 'output_sec_on', sec_on)
    out = SimpleNamespace(unique_id='o1', output_type='relay')
    table_channels = SimpleNamespace(
        query=FakeQuery([SimpleNamespace(unique_id='c%d' % c, channel=c, output_id='o1') for c in channels]))
    # filter 의 컬럼 비교식은 가짜 모델에서 만들 수 없으므로 속성만 흉내 낸다
    table_channels.output_id = None
    misc = SimpleNamespace(output_usage_dayofmonth=dayofmonth, output_usage_volts=volts, output_usage_cost=cost)
    options = {'o1': {c: {'amps': amps} for c in channels}}
    dict_outputs = {'relay': {'channels_dict': channels_dict or {0: {'types': ['on_off']}, 1: {'types': ['on_off']}}}}
    return calls, (dict_outputs, misc, [out], table_channels, options)


def test_output_usage_energy_and_cost_follow_volts_amps_hours(monkeypatch, clock):
    calls, args = _usage_env(monkeypatch, clock, real_dt.datetime(2026, 6, 20, 12, 0), 15)
    stats = T.return_output_usage(*args)
    ch = stats['o1']['c0']
    # on 비율 50 %: 하루 12 시간. kWh = 230 V * 2 A * 12 h / 1000
    assert ch['1d']['hours_on'] == pytest.approx(12.0)
    assert ch['1d']['kwh'] == pytest.approx(230 * 2.0 * 12 / 1000)
    assert ch['1d']['cost'] == pytest.approx(0.1 * ch['1d']['kwh'])
    assert stats['total_duration']['1w'] == pytest.approx(84.0)
    assert stats['total_kwh']['1y'] == pytest.approx(230 * 2.0 * (31556926 * 0.5 / 3600) / 1000)
    assert list(stats)[:3] == ['total_duration', 'total_kwh', 'total_cost']       # CSV 열 순서 보장


def test_output_usage_windows_use_documented_second_counts(monkeypatch, clock):
    calls, args = _usage_env(monkeypatch, clock, real_dt.datetime(2026, 6, 20, 12, 0), 15)
    T.return_output_usage(*args)
    assert [c[1] for c in calls[:3]] == [86400, 604800, 2629743]
    assert calls[4][1] == 31556926 and all(c[2] == 0 for c in calls)


@pytest.mark.parametrize('today,dayofmonth,expected_seconds', [
    (real_dt.datetime(2026, 6, 15, 6, 30), 15, 6 * 3600 + 30 * 60),     # 정산일 당일: 오늘 자정부터 지금까지
    (real_dt.datetime(2026, 6, 20, 12, 0), 15, 5 * 86400),               # 정산일이 이번 달 앞쪽
    (real_dt.datetime(2026, 6, 10, 12, 0), 15, 26 * 86400),              # 정산일이 아직 안 왔다 -> 지난달 15 일 (5/15)
    (real_dt.datetime(2026, 3, 1, 12, 0), 28, 1 * 86400),                # 지난달이 28 일뿐인 2 월 (2/28)
    (real_dt.datetime(2026, 1, 5, 12, 0), 20, 16 * 86400),               # 해를 넘는 지난달 (2025-12-20)
])
def test_output_usage_billing_period_seconds_for_each_calendar_case(monkeypatch, clock, today, dayofmonth, expected_seconds):
    calls, args = _usage_env(monkeypatch, clock, today, dayofmonth)
    T.return_output_usage(*args)
    assert calls[3][1] == expected_seconds


def test_output_usage_skips_channels_that_are_not_on_off_or_have_no_amps(monkeypatch, clock):
    calls, args = _usage_env(monkeypatch, clock, real_dt.datetime(2026, 6, 20, 12, 0), 15,
                             channels_dict={0: {'types': ['value']}})
    stats = T.return_output_usage(*args)
    assert calls == [] and 'o1' not in stats and stats['total_kwh']['1d'] == 0
    calls, args = _usage_env(monkeypatch, clock, real_dt.datetime(2026, 6, 20, 12, 0), 15)
    args[4]['o1'][0] = {'other': 1}
    stats = T.return_output_usage(*args)
    assert 'o1' not in stats


def test_output_usage_dynamic_channels_fall_back_to_the_channel_zero_template(monkeypatch, clock):
    calls, args = _usage_env(monkeypatch, clock, real_dt.datetime(2026, 6, 20, 12, 0), 15, channels=(0, 1, 2),
                             channels_dict={0: {'types': ['on_off']}})
    stats = T.return_output_usage(*args)
    assert set(stats['o1']) == {'c0', 'c1', 'c2'}
    assert stats['total_duration']['1d'] == pytest.approx(3 * 12.0)             # 채널 합산


def test_output_usage_with_no_outputs_has_zero_totals(monkeypatch, clock):
    _calls, args = _usage_env(monkeypatch, clock, real_dt.datetime(2026, 6, 20, 12, 0), 15)
    stats = T.return_output_usage(args[0], args[1], [], args[3], args[4])
    assert all(v == 0 for t in ('total_duration', 'total_kwh', 'total_cost') for v in stats[t].values())


# ------------------------------------------------------------ 보고서 CSV
@pytest.fixture
def report_env(tmp_path, monkeypatch):
    monkeypatch.setattr(T, 'USAGE_REPORTS_PATH', str(tmp_path / 'reports'))
    misc = SimpleNamespace(output_usage_dayofmonth=15)
    out = SimpleNamespace(unique_id='o1', name='관수 밸브')
    monkeypatch.setattr(T, 'db_retrieve_table_daemon',
                        lambda model, entry=None: misc if entry == 'first' else
                        SimpleNamespace(all=lambda: [out], query=SimpleNamespace(all=lambda: []),
                                        filter=lambda *a: SimpleNamespace(first=lambda: out)))
    monkeypatch.setattr(T, 'parse_output_information', lambda: {})
    monkeypatch.setattr(T, 'parse_custom_option_values_output_channels_json', lambda *a, **k: {})
    monkeypatch.setattr(T, 'set_user_grp', lambda *a, **k: None)
    stats = {'total_duration': dict.fromkeys(['1d', '1w', '1m', '1m_date', '1y'], 3),
             'total_kwh': dict.fromkeys(['1d', '1w', '1m', '1m_date', '1y'], 4),
             'total_cost': dict.fromkeys(['1d', '1w', '1m', '1m_date', '1y'], 5),
             'o1': {'c0': {}, '1d': {'hours_on': 1, 'kwh': 2, 'cost': 3}, '1w': {'hours_on': 1, 'kwh': 2, 'cost': 3},
                    '1m': {'hours_on': 1, 'kwh': 2, 'cost': 3}, '1m_date': {'hours_on': 1, 'kwh': 2, 'cost': 3},
                    '1y': {'hours_on': 1, 'kwh': 2, 'cost': 3}}}
    monkeypatch.setattr(T, 'return_output_usage', lambda *a: stats)
    return tmp_path / 'reports'


@pytest.mark.xfail(strict=True, reason=(
    "defect: aot/utils/tools.py:506 generate_output_usage_report opens the CSV with mode 'wb' and feeds it to "
    "csv.writer (text) -> TypeError on the first row, swallowed by the broad except, so only an EMPTY report file is ever "
    "left behind (also str(name).encode('utf-8') would put b'...' reprs in the cells). Expected a CSV with a header row"))
def test_output_usage_report_writes_a_csv_with_header_totals_and_per_output_rows(report_env):
    T.generate_output_usage_report()
    files = sorted(os.listdir(str(report_env)))
    assert len(files) == 1 and files[0].startswith('output_usage_report_') and files[0].endswith('.csv')
    rows = list(csv.reader(open(str(report_env / files[0]), encoding='utf-8')))
    assert rows[0][0] == 'Relay ID' and rows[0][7] == 'Past Month (from 15)'
    assert [r[3] for r in rows[1:4]] == ['total_duration', 'total_kwh', 'total_cost']
    assert [r[3] for r in rows[4:]] == ['hours_on', 'kwh', 'cost']
    assert rows[4][2] == '관수 밸브'


def test_output_usage_report_never_raises_even_when_generation_fails(report_env, monkeypatch):
    def boom(*a):
        raise RuntimeError('influx down')
    monkeypatch.setattr(T, 'return_output_usage', boom)
    assert T.generate_output_usage_report() is None
