# coding=utf-8
"""KMA requests run on KMA's own clock (KST), whatever the device's site clock is.

KMA announces short-term forecasts at 02/05/.../23 KST and answers `tm1`/`tm2` and every
timestamp in KST (aot/utils/kma_clock.py). The site clock is only for what people see.
Before 2026-12-21 both KMA drivers read and wrote those KST walls on the device clock, so a
device whose place is not in Korea asked for a stale announcement (New York) or one not yet
published (Auckland), and stored KMA timestamps hours off.

The instant used throughout: 2026-12-21T03:00Z = 12:00 KST (latest announcement 1100, out at
11:10), 22:00 EST on 12-20 in New York, 16:00 NZDT in Auckland. No network calls.
"""
import datetime
import json
import logging
from types import SimpleNamespace

import pytest

from aot.inputs import kma_weather_500 as K500
from aot.inputs import kma_weather_forecast as KF
from aot.utils.kma_clock import kma_wall
from aot.utils.timekit import parse_utc, to_tz

NOW = '2026-12-21T03:00:00Z'
SITES = ['America/New_York', 'Pacific/Auckland']


def _forecast(where, offset=4):
    m = object.__new__(KF.InputModule)
    m.logger = logging.getLogger('test.kma.kst')
    m.forecast_offset = offset
    m.return_dict = {}
    m.api_key, m.nx, m.ny = 'k', 60, 127
    m.input_dev = where
    m.last_tm_processed = None
    return m


def _item(cat, value, fdate, ftime, bdate='20261221', btime='1100'):
    return {'baseDate': bdate, 'baseTime': btime, 'category': cat,
            'fcstDate': fdate, 'fcstTime': ftime, 'fcstValue': value, 'nx': 60, 'ny': 127}


class TestForecastRequest:
    @pytest.mark.parametrize('where', SITES + ['Asia/Seoul'])
    def test_first_request_is_the_latest_published_announcement(self, monkeypatch, where):
        # New York wall 22:00 on 12-20 used to pick 20261220 2000 (15 h stale);
        # Auckland wall 16:00 used to pick 20261221 1400 (published at 05:10Z, two hours ahead).
        m = _forecast(where)
        asked = []
        monkeypatch.setattr(KF, 'utc_now', lambda: parse_utc(NOW))
        monkeypatch.setattr(m, '_fetch_api_data', lambda d, t: asked.append((d, t)) or [], raising=False)
        monkeypatch.setattr(m, 'generate_forecast_json', lambda: None, raising=False)
        m.get_measurement()
        assert asked[0] == ('20261221', '1100')

    @pytest.mark.parametrize('where', SITES + ['Asia/Seoul'])
    def test_forecast_value_is_stored_at_its_kma_instant(self, monkeypatch, where):
        # offset 4: announcement 1100 KST + 4 h = 15:00 KST = 06:00Z, wherever the device is.
        m = _forecast(where, offset=4)
        items = [_item('TMP', '7', '20261221', '1500')]
        monkeypatch.setattr(KF, 'utc_now', lambda: parse_utc(NOW))
        monkeypatch.setattr(m, '_fetch_api_data', lambda d, t: items, raising=False)
        monkeypatch.setattr(m, 'generate_forecast_json', lambda: None, raising=False)
        out = m.get_measurement()
        assert out['TMP']['value'] == 7.0
        assert out['TMP']['timestamp_utc'] == parse_utc('2026-12-21T06:00:00Z')


class TestForecastJson:
    @pytest.mark.parametrize('where', SITES + ['Asia/Seoul'])
    def test_offset_zero_is_the_kma_hour_of_now_and_the_file_speaks_the_site_clock(
            self, monkeypatch, tmp_path, where):
        kma_dir, json_dir = tmp_path / 'kma', tmp_path / 'json'
        kma_dir.mkdir()
        # TMP equals the KST hour, so the hour picked is readable from the value.
        items = [_item('TMP', str(h), '20261221', f'{h:02d}00') for h in range(11, 18)]
        page = {'response': {'body': {'items': {'item': items}}}}
        (kma_dir / 'u1_20261221_1100.json').write_text(json.dumps([page]), encoding='utf-8')
        monkeypatch.setattr(KF, 'KMA_PATH', str(kma_dir))
        monkeypatch.setattr(KF, 'PATH_JSON', str(json_dir))
        monkeypatch.setattr(KF, 'utc_now', lambda: parse_utc(NOW))
        m = _forecast(SimpleNamespace(unique_id='u1', timezone=where))
        monkeypatch.setattr(KF, 'tz_of', lambda _w: to_tz(parse_utc(NOW), where).tzinfo)
        data = m.generate_forecast_json()
        assert data['forecasts']['0']['TMP'] == 12.0       # 03:00Z is 12:00 KST
        assert data['forecasts']['3']['TMP'] == 15.0
        # Shown on the site clock: `now` is the site wall of the same instant, `pub_dt` too.
        site_now = to_tz(parse_utc(NOW), where).replace(tzinfo=None)
        assert data['now'] == site_now.strftime('%Y%m%d%H%M')
        pub_site = to_tz(parse_utc('2026-12-21T02:00:00Z'), where).replace(tzinfo=None)
        assert data['pub_dt'] == pub_site.strftime('%Y%m%d%H%M')
        assert to_tz(parse_utc(NOW), where).tzinfo is not None


class TestObservations:
    def _obs(self, where):
        m = object.__new__(K500.InputModule)
        m.logger = logging.getLogger('test.kma500.kst')
        m._backfill_retry_windows = []
        m.input_dev = where
        return m

    @pytest.mark.parametrize('where', SITES + ['Asia/Seoul'])
    def test_observation_stamp_is_read_as_kst(self, where):
        ts = self._obs(where)._observation_datetime('202612011200')
        assert ts == datetime.datetime(2026, 12, 1, 3, 0)          # naive UTC

    @pytest.mark.parametrize('where', SITES + ['Asia/Seoul'])
    def test_backfill_window_ends_at_kst_now(self, monkeypatch, where):
        m = self._obs(where)
        m.lon, m.lat = 127.0, 37.5
        seen = {}
        monkeypatch.setattr(K500, '_AOT_BACKFILL_AVAILABLE', True)
        monkeypatch.setattr(m, '_plan_backfill_windows',
                            lambda now, minutes, zone: seen.update(now=now) or [], raising=False)
        m.get_new_data(60)
        drift = abs((seen['now'] - kma_wall(K500._tk_utc_now())).total_seconds())
        assert drift < 120


class TestSeoulUnchanged:
    """A Seoul device behaves exactly as before: its site clock *is* KMA's clock.

    The old code picked the announcement from the device wall (to_tz(now, device)) and stored
    KMA walls on the device clock. For Asia/Seoul both readings are the same wall, so the
    request, the stored instant and the forecast file must not change by a byte.
    """
    # Every announcement boundary (h:09 → previous, h:10 → this one) and the after-midnight
    # window from #906 (00:10–02:09 → previous day's 2300).
    TABLE = [
        ('202612210009', ('20261220', '2300')), ('202612210010', ('20261220', '2300')),
        ('202612210130', ('20261220', '2300')), ('202612210209', ('20261220', '2300')),
        ('202612210210', ('20261221', '0200')), ('202612210509', ('20261221', '0200')),
        ('202612210510', ('20261221', '0500')), ('202612210809', ('20261221', '0500')),
        ('202612210810', ('20261221', '0800')), ('202612211109', ('20261221', '0800')),
        ('202612211110', ('20261221', '1100')), ('202612211409', ('20261221', '1100')),
        ('202612211410', ('20261221', '1400')), ('202612211709', ('20261221', '1400')),
        ('202612211710', ('20261221', '1700')), ('202612212009', ('20261221', '1700')),
        ('202612212010', ('20261221', '2000')), ('202612212309', ('20261221', '2000')),
        ('202612212310', ('20261221', '2300')), ('202612212359', ('20261221', '2300')),
    ]

    @staticmethod
    def _instant(kst_wall):
        from aot.utils.kma_clock import kma_wall_to_utc
        return kma_wall_to_utc(datetime.datetime.strptime(kst_wall, '%Y%m%d%H%M'))

    def _ask(self, monkeypatch, instant):
        m = _forecast('Asia/Seoul')
        asked = []
        monkeypatch.setattr(KF, 'utc_now', lambda: instant)
        monkeypatch.setattr(m, '_fetch_api_data', lambda d, t: asked.append((d, t)) or [], raising=False)
        monkeypatch.setattr(m, 'generate_forecast_json', lambda: None, raising=False)
        m.get_measurement()
        return asked[0]

    @pytest.mark.parametrize('kst,expected', TABLE)
    def test_boundary_table(self, monkeypatch, kst, expected):
        assert self._ask(monkeypatch, self._instant(kst)) == expected

    def test_every_five_minutes_of_a_day_matches_the_old_device_clock_choice(self, monkeypatch):
        start = self._instant('202612210000')
        for step in range(288):
            instant = start + datetime.timedelta(minutes=5 * step)
            old = _forecast('Asia/Seoul').get_valid_base_time(
                to_tz(instant, 'Asia/Seoul').replace(tzinfo=None))   # the pre-change path
            assert self._ask(monkeypatch, instant) == old, instant

    def test_stored_instant_is_the_old_seoul_wall_conversion(self, monkeypatch):
        from aot.utils.timekit import wall_to_utc
        m = _forecast('Asia/Seoul', offset=4)
        monkeypatch.setattr(KF, 'utc_now', lambda: parse_utc(NOW))
        monkeypatch.setattr(m, '_fetch_api_data',
                            lambda d, t: [_item('TMP', '7', '20261221', '1500')], raising=False)
        monkeypatch.setattr(m, 'generate_forecast_json', lambda: None, raising=False)
        out = m.get_measurement()
        assert out['TMP']['timestamp_utc'] == wall_to_utc(
            datetime.datetime(2026, 12, 21, 15, 0), 'Asia/Seoul')
        assert out['TMP']['pub_time'] == '202612211100'
        assert out['TMP']['forecast_time'] == '202612211500'
