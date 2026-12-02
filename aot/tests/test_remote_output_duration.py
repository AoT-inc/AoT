# coding=utf-8
"""원격 AoT 출력은 켜짐 시간을 원격에도 싣는다 (장치화 계획 D1).

## 왜 이 테스트가 있나

예전 `remote_output_on_off` 는 "10분 켜기" 를 받으면 원격에 `state=on` 만 보내고
10분 뒤 이 서버가 다시 `off` 를 보냈다. 그 사이 연결이 끊기면 **원격 출력은 켜진
채 남는다** — 끄는 책임이 끊긴 쪽에 있었기 때문이다. 원격 출력 API 는 이미
`duration` 을 받아 자기 타이머로 끄므로 그 값을 실어 보내기만 하면 된다.

## 함정 — 켤 때 한 번 보내는 것으로는 부족하다

이 서버의 출력층은 이미 켜진 출력의 연장·이어받기(`renew_session`)·"기한 없이
켜짐 → 기한 있음" 을 **장치 명령 없이** 타이머만 고쳐 처리한다. 원격이 자기
타이머를 들고 있으면 그 변경을 모르는 채 옛 끝 시각에 끄고, 이 서버는 켜져
있다고 믿는다(같은 함정: `test_sequence_same_output_handover.py`). 그래서
출력층은 그 세 경로에서 `on_timer_retargeted()` 를 부르고, 원격 출력은 새 길이를
원격에 다시 보낸다.
"""
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest

from aot.outputs.base_output import AbstractOutput
from aot.outputs import remote_output_on_off as mod
from aot.utils.remote_aot_client import RemoteAoTClient
from aot.utils.timekit import utc_now


# ---------------------------------------------------------------------------
# 클라이언트: 요청 본문
# ---------------------------------------------------------------------------

def _client_body(**kw):
    c = RemoteAoTClient(host='192.0.2.1:8084', api_key='k', scheme='http')
    c.post = MagicMock(return_value={'message': 'Success: ok'})
    c.set_output_state('OUT', 0, **kw)
    return c.post.call_args.kwargs['json_body']


def test_client_carries_duration_on_a_timed_on():
    assert _client_body(state=True, duration=600) == {
        'channel': 0, 'state': True, 'duration': 600.0}


def test_client_sends_no_duration_for_an_untimed_on_or_an_off():
    assert _client_body(state=True) == {'channel': 0, 'state': True}
    assert _client_body(state=False, duration=600) == {'channel': 0, 'state': False}


def test_client_renew_flag_only_travels_with_a_duration():
    assert _client_body(state=True, duration=60, renew_session=True)['renew_session'] is True
    assert 'renew_session' not in _client_body(state=True, renew_session=True)


# ---------------------------------------------------------------------------
# 원격 출력 드라이버
# ---------------------------------------------------------------------------

def _remote_output():
    o = object.__new__(mod.OutputModule)
    o.unique_id = 'remote'
    o.output_name = 'r'
    o.logger = MagicMock()
    o.output_states = {0: False}
    o.output_on_until = {0: None}
    o.output_on_duration = {0: False}
    o._cmd_duration = {}
    o._leased = set()
    o.state_query_period = 120
    o.options_channels = {'on_link_loss': {0: 'off_at_deadline'},
                          'remote_output': {0: 'OUT,CH'}}
    o.send_remote_output = MagicMock()
    o.begin_command = MagicMock()
    o.confirm_command = MagicMock()
    return o


def test_a_timed_on_sends_its_duration_to_the_remote():
    o = _remote_output()
    assert o.output_switch('on', output_type='sec', amount=600, output_channel=0) == (0, 'success')
    o.send_remote_output.assert_called_once_with(0, True, duration=600.0)


def test_an_untimed_on_sends_no_duration_when_the_channel_keeps_its_state():
    o = _remote_output()
    o.options_channels['on_link_loss'][0] = 'keep'
    o.output_switch('on', output_channel=0)
    o.send_remote_output.assert_called_once_with(0, True, duration=None)
    assert o._leased == set()


def test_off_is_unchanged():
    o = _remote_output()
    o._leased = {0}
    o.output_switch('off', output_channel=0)
    o.send_remote_output.assert_called_once_with(0, False)
    assert o._leased == set()


def test_a_retarget_is_sent_to_the_remote_with_the_renew_flag():
    o = _remote_output()
    o.on_timer_retargeted(0, 1800, renew=True)
    o.send_remote_output.assert_called_once_with(0, True, duration=1800, renew_session=True)


def test_a_resend_of_on_carries_the_remaining_time():
    o = _remote_output()
    o.output_on_duration = {0: True}
    o.output_on_until = {0: utc_now() + timedelta(seconds=300)}
    assert o._resend_command(0, 'on') is True
    sent = o.send_remote_output.call_args.kwargs['duration']
    assert 290 < sent <= 300


def test_a_resend_while_awaiting_confirmation_uses_the_pending_duration():
    o = _remote_output()
    o._cmd_duration = {0: 120}
    o._resend_command(0, 'on')
    assert o.send_remote_output.call_args.kwargs['duration'] == 120


# ---------------------------------------------------------------------------
# 출력층: 장치 명령 없이 타이머만 바뀌는 세 경로가 알린다
# ---------------------------------------------------------------------------

def _running_output(total=3600, remaining=5, session_max=None):
    o = object.__new__(AbstractOutput)
    o.unique_id = 'out'
    o.output_name = 'v'
    o.logger = MagicMock()
    o.OUTPUT_INFORMATION = {}
    o.output_type = 'x'
    o.output_types = {'on_off': ['x']}
    o.output_states = {0: True}
    o.is_setup = lambda: True
    o.is_on = lambda ch=0: True
    o._command_dispatched = {}
    now = utc_now()
    o.output_off_until = {0: None}
    o.output_on_duration = {0: True}
    o.output_last_duration = {0: total}
    o.output_on_until = {0: now + timedelta(seconds=remaining)}
    o.output_session_start = {0: now - timedelta(seconds=total - remaining)}
    o.output_session_max = {0: session_max if session_max is not None else total}
    o.output_switch = MagicMock(return_value=(0, 'ok'))
    o.on_timer_retargeted = MagicMock()
    return o


def _on(o, amount, **kw):
    with patch('aot.outputs.base_output.threading.Thread'):
        return o.output_on_off('on', output_channel=0, output_type='sec', amount=amount, **kw)


def test_a_renewal_notifies_with_the_new_length():
    o = _running_output()
    _on(o, 3600, additional_options={'renew_session': True})
    (ch, seconds), kw = o.on_timer_retargeted.call_args
    assert ch == 0 and 3590 < seconds <= 3600 and kw == {'renew': True}
    o.output_switch.assert_not_called()


def test_a_capped_repeat_on_does_not_notify():
    """PID 가 매 주기 ON 을 보내도 상한에 닿아 끝이 그대로면 원격에 요청하지 않는다."""
    o = _running_output()
    _on(o, 3600)
    o.on_timer_retargeted.assert_not_called()


def test_an_extension_within_the_cap_notifies():
    o = _running_output(total=60, remaining=5, session_max=7200)
    _on(o, 600)
    (_, seconds), kw = o.on_timer_retargeted.call_args
    assert 590 < seconds <= 600 and kw == {'renew': False}


def test_turning_an_untimed_on_into_a_timed_one_notifies():
    o = _running_output()
    o.output_on_duration = {0: False}
    _on(o, 900)
    o.on_timer_retargeted.assert_called_once_with(0, 900, renew=False)


def test_a_renewal_while_awaiting_confirmation_notifies():
    o = _running_output()
    o.output_on_until[0] = None
    o._cmd_duration = {0: 1800}
    _on(o, 3600, additional_options={'renew_session': True})
    o.on_timer_retargeted.assert_called_once_with(0, 3600, renew=True)


def test_a_failing_notification_does_not_change_the_result():
    o = _running_output()
    o.on_timer_retargeted = MagicMock(side_effect=RuntimeError('link down'))
    ret = _on(o, 3600, additional_options={'renew_session': True})
    assert ret[0] == 0
    assert (o.output_on_until[0] - utc_now()).total_seconds() > 3590
    o.logger.error.assert_called()


def test_the_default_hook_does_nothing():
    o = object.__new__(AbstractOutput)
    assert AbstractOutput.on_timer_retargeted(o, 0, 10) is None


# ---------------------------------------------------------------------------
# 원격(받는 쪽) API: renew_session 을 출력층까지 넘긴다
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('payload, expected', [
    ({'channel': 0, 'state': True, 'duration': 60, 'renew_session': True},
     {'renew_session': True}),
    ({'channel': 0, 'state': True, 'duration': 60}, None),
])
def test_api_passes_renew_session_to_the_output_layer(payload, expected):
    from flask import Flask
    from aot.aot_flask.api import output as api_out
    cls = next(r.resource for r in api_out.ns_output.resources
               if r.urls == ('/<string:unique_id>',))
    app = Flask('remote-duration-test')
    app.config['LOGIN_DISABLED'] = True
    control = MagicMock()
    control.output_on_off.return_value = (0, 'ok')
    with patch.object(api_out, 'ns_output', MagicMock(payload=payload)), \
            patch.object(api_out.utils_general, 'user_has_permission', return_value=True), \
            patch('aot.aot_flask.access.scope.can_operate_device', return_value=True), \
            patch.object(api_out, 'DaemonControl', return_value=control), \
            app.test_request_context(
                '/api/outputs/OUT', method='POST',
                headers={'Accept': 'application/vnd.aot.v1+json'}):
        body, code = object.__new__(cls).post('OUT')
    assert code == 200
    assert control.output_on_off.call_args.kwargs['additional_options'] == expected
    assert control.output_on_off.call_args.kwargs['amount'] == 60.0


# ---------------------------------------------------------------------------
# D4b: 기한 없는 켜짐도 기한(lease)을 붙여 보내고 연장한다
#
# 사용자 결정(26-11-14): 상위 연결이 끊겼을 때 하위 출력의 기본 동작은
# "기한이 끝나면 끈다", 출력마다 "유지" 를 고를 수 있다.
# ---------------------------------------------------------------------------

def test_an_untimed_on_gets_a_lease_of_three_poll_periods():
    o = _remote_output()
    o.output_switch('on', output_channel=0)
    o.send_remote_output.assert_called_once_with(0, True, duration=360.0)
    assert o._leased == {0}


def test_lease_has_a_floor_and_survives_a_disabled_poll():
    o = _remote_output()
    o.state_query_period = 5
    assert o._lease_seconds() == mod.LEASE_MIN_S
    o.state_query_period = 0
    assert o._lease_seconds() == 3 * mod.LEASE_FALLBACK_PERIOD_S


def test_missing_option_defaults_to_turning_off():
    o = _remote_output()
    o.options_channels = {'remote_output': {0: 'OUT,CH'}}
    o.output_switch('on', output_channel=0)
    assert o.send_remote_output.call_args.kwargs['duration'] == 360.0


def test_a_timed_on_is_not_leased():
    o = _remote_output()
    o._leased = {0}
    o.output_switch('on', output_type='sec', amount=30, output_channel=0)
    assert o._leased == set()


def test_a_resend_of_an_untimed_on_carries_a_lease():
    o = _remote_output()
    o._resend_command(0, 'on')
    assert o.send_remote_output.call_args.kwargs['duration'] == 360.0


def test_a_retarget_ends_the_lease():
    o = _remote_output()
    o._leased = {0}
    o.on_timer_retargeted(0, 600)
    assert o._leased == set()


def _leased_output(remote_state):
    o = _remote_output()
    o._leased = {0}
    o.output_states = {0: True}
    o.api_output = {'output states': {'OUT': {'0': remote_state}},
                    'output channels': [{'unique_id': 'CH', 'channel': 0}]}
    return o


def test_lease_is_renewed_while_the_remote_reports_on():
    o = _leased_output('on')
    o._renew_leases()
    o.send_remote_output.assert_called_once_with(0, True, duration=360.0, renew_session=True)


def test_lease_is_not_renewed_once_the_remote_turned_it_off():
    """하위의 안전 규칙·다른 명령이 끈 것을 연장 요청이 다시 켜면 안 된다."""
    o = _leased_output('off')
    o._renew_leases()
    o.send_remote_output.assert_not_called()


def test_lease_is_dropped_when_this_server_turned_it_off():
    o = _leased_output('on')
    o.output_states = {0: False}
    o._renew_leases()
    o.send_remote_output.assert_not_called()
    assert o._leased == set()


def test_a_failed_renewal_does_not_raise():
    o = _leased_output('on')
    o.send_remote_output.side_effect = RuntimeError('down')
    o._renew_leases()
    assert o._leased == {0}
