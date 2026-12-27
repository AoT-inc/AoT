# coding=utf-8
"""`aot/functions/lorawan_class_scheduler.py` — 현장 LoRa 클래스(ACTIVE=C / REST=A) 판정.

환경 점수·수동 창·겨울 판정·밸브 열림 인터록·배터리 등급이 이 스케줄러의 결정이다. 밸브가 열린 채 REST 로
내려가면 닫힘 명령이 늦게 닿고, 배터리 등급을 잘못 읽으면 납축전지를 방전시킨다. ChirpStack 은 가짜 상태를
돌려주는 클라이언트로 대신하고 시각은 주입한다.
"""
import datetime
import logging

import pytest

from aot.functions import lorawan_class_scheduler as LS


def _sched(**attrs):
    s = object.__new__(LS.CustomModule)             # __init__ 은 함수 행·ChirpStack 설정을 읽는다
    s.logger = logging.getLogger('unitcov.lcs')
    s._state_cache = {}
    for k, v in attrs.items():
        setattr(s, k, v)
    return s


class _Client:
    def __init__(self, states):
        self.states = states
        self.calls = []

    def fetch_device_state(self, eui, max_age=4000):
        self.calls.append(eui)
        st = self.states[eui]
        if isinstance(st, Exception):
            raise st
        return st


def _with_client(s, states):
    c = _Client(states)
    s._client = lambda: c
    return c


def _slot(value, enter, exit_, polarity='high_active', weight=1.0, idx='x'):
    return {'value': value, 'enter': enter, 'exit': exit_, 'polarity': polarity,
            'weight': weight, 'idx': idx}


class TestSlotVote:
    @pytest.mark.parametrize('value,expected', [(50, 0.0), (80, 0.0), (115, 0.5), (150, 1.0), (900, 1.0)])
    def test_high_active_ramp_between_exit_and_enter(self, value, expected):
        assert LS.CustomModule._slot_vote(_slot(value, 150.0, 80.0)) == pytest.approx(expected)

    def test_high_rest_is_inverted(self):
        assert LS.CustomModule._slot_vote(_slot(45.0, 45.0, 30.0, 'high_rest')) == 0.0
        assert LS.CustomModule._slot_vote(_slot(30.0, 45.0, 30.0, 'high_rest')) == 1.0

    def test_equal_thresholds_are_a_step(self):
        assert LS.CustomModule._slot_vote(_slot(1.0, 1.0, 1.0)) == 1.0
        assert LS.CustomModule._slot_vote(_slot(0.99, 1.0, 1.0)) == 0.0


class TestDecision:
    def test_weighted_score_and_hysteresis(self):
        s = _sched()
        slots = [_slot(150.0, 150.0, 80.0, weight=1.5, idx='radiation'),
                 _slot(45.0, 45.0, 30.0, 'high_rest', weight=1.0, idx='soil')]
        desired, score, judged = s._compute_decision(slots, 'REST')
        assert score == pytest.approx(0.6) and desired == 'ACTIVE'
        assert judged == 'radiation=150.0 soil=45.0'
        mid = [_slot(115.0, 150.0, 80.0)]                    # 0.5: 들어가기엔 모자라고 나오기엔 넉넉
        assert s._compute_decision(mid, 'REST')[0] == 'REST'
        assert s._compute_decision(mid, 'ACTIVE')[0] == 'ACTIVE'

    def test_custom_thresholds_and_no_inputs(self):
        s = _sched(score_enter_active='0.3', score_exit_active='bad')
        assert s._compute_decision([_slot(115.0, 150.0, 80.0)], 'REST')[0] == 'ACTIVE'
        assert s._compute_decision([_slot(100.0, 150.0, 80.0)], 'ACTIVE')[0] == 'REST'   # 기본 0.40
        assert s._compute_decision([], 'REST') == (None, None, 'no env inputs')

    def test_zero_weights_do_not_divide_by_zero(self):
        s = _sched()
        assert s._compute_decision([_slot(150.0, 150.0, 80.0, weight=0.0)], 'REST')[1] == 0.0


def _at(month, day, hour=12, minute=0):
    return datetime.datetime(2026, month, day, hour, minute)


class TestWindows:
    @pytest.mark.parametrize('when,expected', [((5, 0), True), ((4, 59), False), ((16, 59), True),
                                               ((17, 0), False)])
    def test_manual_window_default(self, when, expected):
        assert _sched()._in_manual_window(_at(6, 1, *when)) is expected

    @pytest.mark.parametrize('when,expected', [((22, 0), True), ((3, 0), True), ((6, 0), False),
                                               ((12, 0), False)])
    def test_manual_window_across_midnight(self, when, expected):
        s = _sched(manual_c_start='22:00', manual_c_expire='06:00')
        assert s._in_manual_window(_at(6, 1, *when)) is expected

    def test_bad_hhmm_falls_back_to_defaults(self):
        assert _sched(manual_c_start='x', manual_c_expire=None)._in_manual_window(_at(6, 1, 6)) is True

    @pytest.mark.parametrize('md,expected', [((12, 1), True), ((1, 15), True), ((2, 28), True),
                                             ((3, 1), False), ((11, 30), False)])
    def test_winter_wraps_new_year(self, md, expected):
        assert _sched()._is_winter(_at(*md)) is expected

    def test_winter_inside_one_year(self):
        s = _sched(winter_start='06-01', winter_end='08-31')
        assert s._is_winter(_at(7, 1)) is True and s._is_winter(_at(9, 1)) is False

    def test_int_and_float_helpers(self):
        s = _sched(a='7', b=None, c='x', d='2.5')
        assert (s._int('a', 1), s._int('b', 1), s._int('c', 1)) == (7, 1, 1)
        assert (s._float('d', 0.0), s._float('c', 0.4), s._float('missing', 0.4)) == (2.5, 0.4, 0.4)


DEVICES = [('eui1', 1, 'p'), ('eui2', 2, 'p')]


class TestValveInterlock:
    def test_any_open_valve_holds_and_reads_are_cached(self):
        s = _sched()
        c = _with_client(s, {'eui1': {'valves': 0}, 'eui2': {'valves': 0b000100}})
        assert s._any_valve_open(DEVICES) is True
        s._any_valve_open(DEVICES)
        assert c.calls == ['eui1', 'eui2']               # 한 바퀴 동안 장치마다 한 번만 읽는다

    def test_gps_bits_do_not_count_as_open(self):
        s = _sched()
        _with_client(s, {'eui1': {'valves': 0b1100_0000}, 'eui2': {'valves': 0}})
        assert s._any_valve_open(DEVICES) is False

    def test_no_reading_at_all_warns_once_and_does_not_hold(self, caplog):
        s = _sched()
        _with_client(s, {'eui1': {'valves': None}, 'eui2': RuntimeError('down')})
        with caplog.at_level(logging.WARNING, logger='unitcov.lcs'):
            assert s._any_valve_open(DEVICES) is False
            s._state_cache = {}
            assert s._any_valve_open(DEVICES) is False
        assert len([r for r in caplog.records if 'SC-2' in r.getMessage()]) == 1


class TestBattery:
    @pytest.mark.parametrize('volts,status', [((12.6, 12.5), 'ok'), ((12.6, 11.6), 'low'),
                                              ((11.3, 12.5), 'critical')])
    def test_lead_acid_grades_by_lowest_valid_voltage(self, volts, status):
        s = _sched(battery_type='lead_acid')
        _with_client(s, {'eui1': {'battery_V': volts[0]}, 'eui2': {'battery_V': volts[1]}})
        assert s._battery_status(DEVICES) == (status, min(volts))

    def test_sentinels_and_failures_are_skipped(self):
        s = _sched(battery_type='lifepo4')
        _with_client(s, {'eui1': {'battery_V': 65.535}, 'eui2': {'battery_V': 0.0}})
        assert s._battery_status(DEVICES) == ('unknown', None)

    @pytest.mark.parametrize('kind', ['none', None, 'nicad'])
    def test_disabled_types(self, kind):
        assert _sched(battery_type=kind)._battery_status(DEVICES) == ('disabled', None)
