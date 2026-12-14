"""_sequence_detail 의 요일별 계획 경로가 NameError 로 조용히 비지 않는가.

`SequenceTriggerController` 를 import 하지 않아 weekly_plan 이 항상 [] 였다
(예외는 요일마다 warning 한 줄로 삼켜졌다).
"""
from types import SimpleNamespace
from unittest import mock

from aot.tools.data_tools.function import FunctionToolsMixin


def test_weekly_plan_is_filled_not_swallowed():
    trig = SimpleNamespace(unique_id='trig-1')
    status = {'steps': [], 'window_start': None, 'window_end': None}
    plan = {'runs': [1], 'day': 'x'}
    with mock.patch('aot.utils.sequence_status.static_status', return_value=status), \
         mock.patch('aot.controllers.controller_trigger_sequence.'
                    'SequenceTriggerController.plan_for_day',
                    return_value=plan) as pfd:
        out = FunctionToolsMixin._sequence_detail(trig)
    assert pfd.call_count == 7
    assert out['weekly_plan'] == [plan] * 7
