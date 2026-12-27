# coding=utf-8
"""solar.py 보강 시험 — 기준값과 경계. 좌표는 전부 명시(DB 없음)."""
from datetime import date, datetime, timedelta

import pytest
import pytz

from aot.utils import solar
from aot.utils.timekit import parse_utc, wall_to_utc

NY = pytz.timezone('America/New_York')
KST = pytz.timezone('Asia/Seoul')
SEOUL = (37.5665, 126.978)
NYC = (40.7128, -74.006)
TROMSO = (69.65, 18.96)


@pytest.fixture(autouse=True)
def _fresh_cache():
    solar.clear_cache()
    yield
    solar.clear_cache()


def _utc(y, m, d, h=0, mi=0):
    return parse_utc(datetime(y, m, d, h, mi, tzinfo=pytz.utc))


def test_equinox_day_length_at_equator_is_about_twelve_hours():
    # 춘분(2026-03-20) 적도: 12 h + 대기굴절·태양 반지름 보정(약 7 min) — astral 은 -0.833 deg 사용
    st = solar.sun_times(latitude=0.0, longitude=0.0, date=date(2026, 3, 20))
    hours = st.day_length_seconds / 3600
    assert hours == pytest.approx(12.1, abs=0.15)


def test_seoul_summer_solstice_times_match_published_almanac():
    # 한국천문연구원 서울 2026-06-21: 일출 05:11, 일몰 19:57 KST (+-2 min)
    st = solar.sun_times(latitude=SEOUL[0], longitude=SEOUL[1], date=date(2026, 6, 21))
    rise = st.sunrise.astimezone(KST)
    sset = st.sunset.astimezone(KST)
    assert abs((rise.hour * 60 + rise.minute) - (5 * 60 + 11)) <= 2
    assert abs((sset.hour * 60 + sset.minute) - (19 * 60 + 57)) <= 2


def test_day_length_peaks_at_summer_solstice_in_northern_hemisphere():
    lens = {d: solar.sun_times(latitude=SEOUL[0], longitude=SEOUL[1], date=d).day_length_seconds
            for d in (date(2026, 3, 20), date(2026, 6, 21), date(2026, 9, 23), date(2026, 12, 21))}
    assert max(lens, key=lens.get) == date(2026, 6, 21)
    assert min(lens, key=lens.get) == date(2026, 12, 21)


def test_new_york_dst_start_day_uses_local_tz_and_shortens_nothing_in_daylight():
    # 2026-03-08 은 뉴욕 서머타임 시작일. 일출은 EDT(-4)로 07시대, 낮 길이는 약 11.6 h.
    st = solar.sun_times(latitude=NYC[0], longitude=NYC[1], date=date(2026, 3, 8))
    assert st.tz_name == 'America/New_York'
    rise = st.sunrise.astimezone(NY)
    assert rise.utcoffset() == timedelta(hours=-4)
    assert rise.hour == 7
    assert st.day_length_seconds / 3600 == pytest.approx(11.6, abs=0.1)


def test_night_band_across_dst_start_spans_real_elapsed_time():
    start = wall_to_utc(datetime(2026, 3, 7, 12), NY)
    end = wall_to_utc(datetime(2026, 3, 9, 12), NY)
    bands = solar.night_bands(start, end, latitude=NYC[0], longitude=NYC[1])
    assert len(bands) == 2
    first = bands[0]
    # 3/7 일몰(EST) ~ 3/8 일출(EDT): 벽시계로는 13.4 h 이지만 실제 경과는 12.4 h
    assert (first[1] - first[0]).total_seconds() / 3600 == pytest.approx(12.4, abs=0.2)
    assert first[0].astimezone(NY).utcoffset() == timedelta(hours=-5)
    assert first[1].astimezone(NY).utcoffset() == timedelta(hours=-4)


def test_sun_times_accepts_datetime_as_date_argument():
    a = solar.sun_times(latitude=SEOUL[0], longitude=SEOUL[1], date=date(2026, 6, 21))
    solar.clear_cache()
    b = solar.sun_times(latitude=SEOUL[0], longitude=SEOUL[1],
                        date=datetime(2026, 6, 21, 23, 59))
    assert a.sunrise == b.sunrise and a.local_date == b.local_date


def test_sun_times_defaults_to_local_today_of_the_location(monkeypatch):
    monkeypatch.setattr(solar, 'utc_now', lambda: _utc(2026, 6, 20, 16, 0))  # KST 6/21 01:00
    st = solar.sun_times(latitude=SEOUL[0], longitude=SEOUL[1])
    assert st.local_date == date(2026, 6, 21)


def test_sun_times_cache_evicts_least_recently_used_entry(monkeypatch):
    monkeypatch.setattr(solar, '_CACHE_MAX', 2)
    d1, d2, d3 = date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 3)
    for d in (d1, d2):
        solar.sun_times(latitude=SEOUL[0], longitude=SEOUL[1], date=d)
    solar.sun_times(latitude=SEOUL[0], longitude=SEOUL[1], date=d1)  # d1 갱신
    solar.sun_times(latitude=SEOUL[0], longitude=SEOUL[1], date=d3)  # d2 가 밀려난다
    dates = {k[3] for k in solar._cache}
    assert dates == {d1, d3}


def test_explicit_coordinates_that_are_not_numbers_fall_back_to_entity_chain(monkeypatch):
    monkeypatch.setattr(solar, 'resolve_coords', lambda *a, **k: (SEOUL[0], SEOUL[1], 'x'))
    st = solar.sun_times(latitude='abc', longitude='def', date=date(2026, 6, 21))
    assert st.latitude == SEOUL[0]


def test_tz_for_falls_back_to_farm_timezone_when_coords_cannot_be_resolved(monkeypatch):
    import aot.utils.device_tz as dtz
    monkeypatch.setattr(dtz, 'resolve_tz_from_coords', lambda *a: None)
    monkeypatch.setattr(solar, 'tz_of', lambda name: pytz.timezone('Asia/Seoul'))
    assert str(solar._tz_for(1.0, 2.0)) == 'Asia/Seoul'


def test_tz_for_falls_back_when_resolver_raises(monkeypatch):
    import aot.utils.device_tz as dtz

    def boom(*a):
        raise RuntimeError('no tz db')
    monkeypatch.setattr(dtz, 'resolve_tz_from_coords', boom)
    monkeypatch.setattr(solar, 'tz_of', lambda name: pytz.timezone('America/New_York'))
    assert str(solar._tz_for(1.0, 2.0)) == 'America/New_York'


def test_compute_keeps_partial_result_when_one_event_calculation_fails(monkeypatch):
    import astral.sun as asun

    def boom(*a, **k):
        raise RuntimeError('astral bug')
    monkeypatch.setattr(asun, 'noon', boom)
    st = solar.sun_times(latitude=SEOUL[0], longitude=SEOUL[1], date=date(2026, 6, 21))
    assert st.solar_noon is None
    assert st.sunrise is not None and st.sunset is not None
    assert st.status == solar.STATUS_NORMAL


def test_compute_marks_unknown_status_when_astral_raises_unrecognised_value_error(monkeypatch):
    import astral.sun as asun

    def boom(*a, **k):
        raise ValueError('something else')
    monkeypatch.setattr(asun, 'sunrise', boom)
    st = solar.sun_times(latitude=SEOUL[0], longitude=SEOUL[1], date=date(2026, 6, 21))
    assert st.status == solar.STATUS_UNKNOWN
    assert st.sunrise is None
    assert st.day_length_seconds is None


def test_sun_times_event_lookup_ignores_unknown_names():
    st = solar.sun_times(latitude=SEOUL[0], longitude=SEOUL[1], date=date(2026, 6, 21))
    assert st.event('sunrise') == st.sunrise
    assert st.event('local_date') is None
    assert st.event('nonsense') is None


def test_next_sun_event_none_when_polar_night_has_no_sunrise_in_search_window():
    # 트롬쇠 극야 한가운데: 4일 안에 일출 없음
    res = solar.next_sun_event('sunrise', latitude=TROMSO[0], longitude=TROMSO[1],
                               now=_utc(2026, 12, 20, 12))
    assert res is None


def test_next_sun_event_none_without_coordinates(monkeypatch):
    monkeypatch.setattr(solar, 'resolve_coords', lambda *a, **k: (None, None, 'none'))
    assert solar.next_sun_event('sunset', now=_utc(2026, 6, 21)) is None


def test_next_sun_event_negative_offset_can_move_event_before_now():
    now = _utc(2026, 6, 21, 3)  # 정오 KST
    base = solar.next_sun_event('sunset', latitude=SEOUL[0], longitude=SEOUL[1], now=now)
    shifted = solar.next_sun_event('sunset', latitude=SEOUL[0], longitude=SEOUL[1], now=now,
                                   time_offset_minutes=-30)
    assert base - shifted == timedelta(minutes=30)


def test_is_daytime_false_when_sunrise_missing(monkeypatch):
    import astral.sun as asun

    def boom(*a, **k):
        raise ValueError('other')
    monkeypatch.setattr(asun, 'sunrise', boom)
    assert solar.is_daytime(latitude=SEOUL[0], longitude=SEOUL[1], at=_utc(2026, 6, 21, 3)) is None


def test_is_daytime_boundaries_sunrise_inclusive_sunset_exclusive():
    st = solar.sun_times(latitude=SEOUL[0], longitude=SEOUL[1], date=date(2026, 6, 21))
    kw = dict(latitude=SEOUL[0], longitude=SEOUL[1])
    assert solar.is_daytime(at=st.sunrise, **kw) is True
    assert solar.is_daytime(at=st.sunrise - timedelta(seconds=1), **kw) is False
    assert solar.is_daytime(at=st.sunset, **kw) is False
    assert solar.is_daytime(at=st.sunset - timedelta(seconds=1), **kw) is True


def test_sun_position_noon_elevation_matches_declination_formula():
    # 서울 하지 남중고도 = 90 - lat + 23.44 = 76.9 deg (+-1)
    st = solar.sun_times(latitude=SEOUL[0], longitude=SEOUL[1], date=date(2026, 6, 21))
    elev, azim = solar.sun_position(latitude=SEOUL[0], longitude=SEOUL[1], at=st.solar_noon)
    assert elev == pytest.approx(90 - SEOUL[0] + 23.44, abs=1.0)
    assert azim == pytest.approx(180.0, abs=3.0)  # 북반구 남중이므로 정남


def test_sun_position_returns_none_pair_when_astral_fails(monkeypatch):
    import astral.sun as asun

    def boom(*a, **k):
        raise RuntimeError('x')
    monkeypatch.setattr(asun, 'elevation', boom)
    assert solar.sun_position(latitude=1.0, longitude=2.0, at=_utc(2026, 6, 21)) == (None, None)


def test_clear_sky_irradiance_equals_peak_times_sine_of_elevation():
    import math
    at = solar.sun_times(latitude=SEOUL[0], longitude=SEOUL[1],
                         date=date(2026, 6, 21)).solar_noon
    elev, _ = solar.sun_position(latitude=SEOUL[0], longitude=SEOUL[1], at=at)
    got = solar.clear_sky_irradiance(latitude=SEOUL[0], longitude=SEOUL[1], at=at)
    assert got == pytest.approx(1000 * math.sin(math.radians(elev)))
    assert 900 < got <= 1000


def test_night_bands_return_empty_for_missing_bounds():
    assert solar.night_bands(None, _utc(2026, 6, 21), latitude=1.0, longitude=2.0) == []
    assert solar.night_bands(_utc(2026, 6, 21), None, latitude=1.0, longitude=2.0) == []
    assert solar.night_bands(_utc(2026, 6, 21), _utc(2026, 6, 21), latitude=1.0, longitude=2.0) == []


def test_night_bands_polar_night_ending_is_clipped_to_first_real_sunrise():
    # 트롬쇠: 1/15 극야, 1/20 부터 일출이 있다
    start, end = _utc(2026, 1, 10), _utc(2026, 1, 25)
    bands = solar.night_bands(start, end, latitude=TROMSO[0], longitude=TROMSO[1])
    assert bands[0][0] == start
    first_rise = None
    for d in range(10, 26):
        st = solar.sun_times(latitude=TROMSO[0], longitude=TROMSO[1], date=date(2026, 1, d))
        if st.status == solar.STATUS_NORMAL:
            first_rise = st.sunrise
            break
    assert bands[0][1] == first_rise
    for (a, b), (c, _d) in zip(bands, bands[1:]):
        assert a < b <= c
    assert all(start <= a and b <= end for a, b in bands)


def test_night_bands_midnight_sun_period_has_no_night_inside_window():
    bands = solar.night_bands(_utc(2026, 6, 1), _utc(2026, 6, 20),
                              latitude=TROMSO[0], longitude=TROMSO[1])
    assert bands == []


def test_night_bands_stop_when_midnight_sun_begins():
    # 트롬쇠 5/18 부터 백야: 마지막 밤은 백야 직전 마지막 일출에서 끝나고 그 뒤로 밤이 없다
    start, end = _utc(2026, 5, 14), _utc(2026, 5, 25)
    bands = solar.night_bands(start, end, latitude=TROMSO[0], longitude=TROMSO[1])
    assert bands
    first_day = next(date(2026, 5, d) for d in range(14, 26)
                     if solar.sun_times(latitude=TROMSO[0], longitude=TROMSO[1],
                                        date=date(2026, 5, d)).status == solar.STATUS_ALWAYS_DAY)
    tz = pytz.timezone('Europe/Oslo')
    assert bands[-1][1].astimezone(tz).date() < first_day
    assert all(b <= end for _a, b in bands)


def test_night_bands_returns_empty_when_sun_times_cannot_be_computed(monkeypatch):
    monkeypatch.setattr(solar, 'sun_times', lambda **k: None)
    assert solar.night_bands(_utc(2026, 6, 1), _utc(2026, 6, 3), latitude=1.0, longitude=2.0) == []


def test_next_sun_event_epoch_none_when_event_missing():
    assert solar.next_sun_event_epoch('bogus', latitude=1.0, longitude=2.0) is None
