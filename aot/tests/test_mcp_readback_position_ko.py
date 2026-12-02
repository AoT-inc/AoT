# coding=utf-8
"""물리 제어 승인 되읽기 — 여닫는 구동기는 열기·닫기·정지, 인자는 한국어 (2026-11-13 소개영상 리허설).

## 리허설에서 나온 것

1. 측창(`actuator_paired_bus`)에 `control.device_set state=on` → "육묘장3-측창 좌 켜기 — 맞으면 승인해 주세요."
   실제 동작은 100 % 열기다(`command_forms.plan_output_command`). off 는 끄기가 아니라 정지다.
2. `control.device_schedule` → "SIM 관수밸브 3-1 켜기 예약 (scheduled time 2026-11-14T06:00, duration seconds 900)
   — if this is right, please approve." 인자가 영어로 붙고, 끝맺음 언어를 마지막 글자로 정해 영어가 됐다.
"""
import types
import unittest
from unittest import mock

from aot.tools import mcp_safety_gate as gate
from aot.tools.domain import act_say


def _names(name):
    return mock.patch.object(gate, '_resolve_device_display_name', lambda _i: name)


def _position(flag):
    return mock.patch.object(gate, '_is_position_output', lambda _i: flag)


class PositionVerb(unittest.TestCase):

    def test_paired_actuator_on_reads_as_open(self):
        with _names('육묘장3-측창 좌'), _position(True):
            text = gate.read_back_text('operate_device', {'device_id': 'd', 'state': 'on'})
        self.assertEqual('육묘장3-측창 좌 열기', text)
        self.assertEqual('육묘장3-측창 좌 열기 — 맞으면 승인해 주세요.', act_say.ask_line(text))

    def test_open_close_off(self):
        with _names('측창'), _position(True):
            self.assertEqual('측창 열기', gate.read_back_text('operate_device', {'device_id': 'd', 'state': 'open'}))
            self.assertEqual('측창 닫기', gate.read_back_text('operate_device', {'device_id': 'd', 'state': 'close'}))
            # off 는 구동기를 그 자리에 세운다 — 끄기라고 하면 닫히는 줄 안다.
            self.assertEqual('측창 정지', gate.read_back_text('operate_device', {'device_id': 'd', 'state': 'off'}))

    def test_switch_still_reads_on_off(self):
        with _names('관수밸브'), _position(False):
            self.assertEqual('관수밸브 켜기', gate.read_back_text('operate_device', {'device_id': 'd', 'state': 'on'}))
            self.assertEqual('관수밸브 끄기', gate.read_back_text('operate_device', {'device_id': 'd', 'state': 'off'}))

    def test_actuator_does_not_promise_a_run_time(self):
        """구동기는 켜는 시간을 쓰지 않는다(끝까지 연다) — '30초 동안' 을 붙이면 틀린 약속이다."""
        with _names('측창'), _position(True):
            text = gate.read_back_text('operate_device',
                                       {'device_id': 'd', 'state': 'on', 'duration_seconds': 30})
            title = gate.synthesize_title('operate_device',
                                          {'device_id': 'd', 'state': 'on', 'duration_seconds': 30})
        self.assertEqual('측창 열기', text)
        self.assertEqual('측창 열기', title)

    def test_switch_keeps_its_timed_sentence(self):
        with _names('TEST-SEL-1'), _position(False):
            text = gate.read_back_text('operate_device',
                                       {'device_id': 'd', 'state': 'on', 'duration_seconds': 30})
        self.assertEqual('TEST-SEL-1 을 30초 동안 켜기', text)

    def test_position_value_reads_as_opening(self):
        with _names('측창'), _position(True):
            self.assertEqual('측창 장치 제어 (개도 40%)', gate.read_back_text(
                'operate_device', {'device_id': 'd', 'state': 'set_value', 'value': 40}))
            self.assertEqual('측창 장치 제어 (개도 0%)', gate.read_back_text(
                'operate_device', {'device_id': 'd', 'state': 'set_value', 'value': 0}))

    def test_schedule_on_actuator_reads_open_schedule(self):
        with _names('육묘장3-측창 좌'), _position(True):
            text = gate.read_back_text('schedule_device_control', {
                'device_id': 'd', 'state': 'on', 'scheduled_time': '2026-11-14T06:00'})
        self.assertEqual('육묘장3-측창 좌 열기 예약 (예약 시각 2026-11-14 06:00)', text)


class IsPositionOutput(unittest.TestCase):

    def _row(self, output_type):
        row = types.SimpleNamespace(output_type=output_type)
        q = mock.MagicMock()
        q.filter_by.return_value.first.return_value = row
        return mock.patch('aot.databases.models.Output', types.SimpleNamespace(query=q))

    def test_paired_bus_is_position(self):
        with self._row('actuator_paired_bus'):
            self.assertTrue(gate._is_position_output('d'))

    def test_plain_switch_is_not(self):
        with self._row('GPIO'), mock.patch(
                'aot.outputs.paired_actuator_common.is_self_positioning_output', lambda _t: False):
            self.assertFalse(gate._is_position_output('d'))

    def test_lookup_failure_falls_back_to_on_off(self):
        q = mock.MagicMock()
        q.filter_by.side_effect = RuntimeError('no app context')
        with mock.patch('aot.databases.models.Output', types.SimpleNamespace(query=q)):
            self.assertFalse(gate._is_position_output('d'))
        self.assertFalse(gate._is_position_output(None))


class ScheduleReadbackKorean(unittest.TestCase):

    def test_rehearsal_schedule_sentence(self):
        with _names('SIM 관수밸브 3-1'), _position(False):
            text = gate.read_back_text('schedule_device_control', {
                'device_id': 'd', 'state': 'on', 'scheduled_time': '2026-11-14T06:00',
                'duration_seconds': 900})
        self.assertEqual('SIM 관수밸브 3-1 켜기 예약 (예약 시각 2026-11-14 06:00, 15분 동안)', text)
        line = act_say.ask_line(text)
        self.assertTrue(line.endswith('— 맞으면 승인해 주세요.'), line)
        self.assertNotIn('please', line)
        self.assertNotIn('seconds', line)

    def test_minutes_delay_and_solar(self):
        with _names('밸브'), _position(False):
            self.assertEqual('밸브 켜기 예약 (2분 동안, 30초 뒤)', gate.read_back_text(
                'schedule_device_control',
                {'device_id': 'd', 'state': 'on', 'duration_minutes': 2, 'delay_seconds': 30}))
            self.assertEqual('밸브 켜기 예약 (해 뜰 때 30분 뒤)', gate.read_back_text(
                'schedule_device_control',
                {'device_id': 'd', 'state': 'on', 'solar_event': 'sunrise', 'solar_offset_minutes': 30}))
            self.assertEqual('밸브 켜기 예약 (해 질 때 15분 앞)', gate.read_back_text(
                'schedule_device_control',
                {'device_id': 'd', 'state': 'on', 'solar_event': 'sunset', 'solar_offset_minutes': -15}))

    def test_unknown_argument_is_kept(self):
        with _names('밸브'), _position(False):
            text = gate.read_back_text('set_output_state',
                                       {'device_id': 'd', 'state': 'on', 'output_channel': 0})
        self.assertEqual('밸브 켜기 (output_channel=0)', text)


class AskLineLanguage(unittest.TestCase):

    def test_tail_parenthesis_does_not_decide_the_language(self):
        self.assertEqual('밸브 켜기 예약 (scheduled time 06:00) — 맞으면 승인해 주세요.',
                         act_say.ask_line('밸브 켜기 예약 (scheduled time 06:00)'))

    def test_english_sentence_keeps_english_ending(self):
        self.assertEqual("Turn OFF input '토양수분 A' — if this is right, please approve.",
                         act_say.ask_line("Turn OFF input '토양수분 A'"))
        self.assertEqual('Valve on (at 06:00) — if this is right, please approve.',
                         act_say.ask_line('Valve on (at 06:00)'))


if __name__ == '__main__':
    unittest.main()
