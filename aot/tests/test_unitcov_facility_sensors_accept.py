# coding=utf-8
"""`aot/space/facility_sensors.py` — 판독 하나를 받아들이는 규칙과 단위 맞추기.

시설 제어가 쓰는 광량 키는 W/m² 로 약속돼 있다. 조도계(lux) 값을 그대로 실으면 50,000 lux 가 50,000 W/m² 로
읽혀 차광막이 늘 닫힌다. 범위 밖·멈춘 판독은 싣지 않아야 평균이 오염되지 않는다. DB 는 쓰지 않는다
(변환이 걸리지 않은 채널 행을 흉내 낸다).
"""
from types import SimpleNamespace

import pytest

from aot.space import facility_sensors as FS
from aot.utils import sensor_status as ss

T0 = 1_800_000_000.0


def _dm(unit, measurement='light', conversion_id=''):
    return SimpleNamespace(unit=unit, measurement=measurement, conversion_id=conversion_id,
                           device_id=None, name='')


class TestAcceptReading:
    def test_valid_value_is_stored_and_marked(self):
        result, probe = {}, {}
        FS._accept_reading(result, 'T', '21.5', probe)
        assert result == {'T': 21.5} and probe == {'T': ss.VALID}

    def test_out_of_range_is_not_stored(self):
        result, probe = {}, {}
        FS._accept_reading(result, 'RH', 130, probe)
        assert result == {} and probe == {'RH': ss.OUT_OF_RANGE}

    def test_small_rh_overshoot_is_clamped(self):
        result = {}
        FS._accept_reading(result, 'RH', 101.2, None)
        assert result == {'RH': 100.0}

    def test_keys_without_physical_range_pass_through(self):
        result = {}
        FS._accept_reading(result, 'wind_dir', 'NW', None)
        assert result == {'wind_dir': 'NW'}

    def test_frozen_sensor_is_dropped_and_its_device_vpd_too(self):
        tr = ss.FrozenTracker()
        ident = ('dev-1', 'ch-T')
        stored = []
        for i in range(7):
            tr.begin(T0 + i * 600, ss.LEVEL_DAY)
            result, probe = {}, {}
            FS._accept_reading(result, 'T', 21.37, probe, frozen=tr, ident=ident, ts=T0 + i * 600)
            stored.append(('T' in result, probe['T']))
        assert stored[:6] == [(True, ss.VALID)] * 6
        assert stored[6] == (False, ss.FROZEN)
        result, probe = {}, {}
        FS._accept_reading(result, 'VPD', 0.8, probe, frozen=tr, ident=('dev-1', 'ch-VPD'))
        assert result == {} and probe == {'VPD': ss.FROZEN}
        result = {}
        FS._accept_reading(result, 'VPD', 0.8, None, frozen=tr, ident=('dev-2', 'ch-VPD'))
        assert result == {'VPD': 0.8}

    def test_without_tracker_frozen_check_is_skipped(self):
        result = {}
        FS._accept_reading(result, 'T', 21.0, None, frozen=None, ident=('d', 'c'))
        assert result == {'T': 21.0}


class TestNormaliseLight:
    def test_lux_is_converted_to_watts(self):
        out = FS._normalise_light(50_000.0, _dm('lux'))
        assert 100.0 < out < 1000.0

    def test_wm2_is_unchanged(self):
        assert FS._normalise_light(512.0, _dm('W_m2')) == 512.0

    @pytest.mark.parametrize('dm', [None, _dm(''), _dm('furlongs')])
    def test_unknown_unit_or_row_is_not_guessed(self, dm):
        assert FS._normalise_light(42.0, dm) == 42.0

    def test_none_value(self):
        assert FS._normalise_light(None, _dm('lux')) is None


class TestNormaliseRain:
    def test_rate_units_and_switch(self):
        assert FS._normalise_rain(0.1, _dm('in_h', 'precipitation')) == pytest.approx(2.54)
        assert FS._normalise_rain(1.5, _dm('mm_h', 'precipitation')) == 1.5

    def test_unknown_unit_is_left_alone(self):
        assert FS._normalise_rain(3.0, _dm('', 'precipitation')) == 3.0
        assert FS._normalise_rain(None, _dm('mm_h')) is None
        assert FS._normalise_rain(3.0, None) == 3.0

    def test_effective_unit_without_conversion_is_raw_unit(self):
        assert FS._effective_raw_unit(_dm(' lux ')) == 'lux'
        assert FS._effective_raw_unit(SimpleNamespace()) == ''
