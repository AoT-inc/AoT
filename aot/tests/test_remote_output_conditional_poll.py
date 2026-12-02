# coding=utf-8
"""원격 출력 상태 폴링은 조건부 요청이다 (장치화 계획 D5).

상위 AoT 의 원격 출력은 하위의 `GET /api/outputs/` 를 주기적으로 부른다. 응답에는
출력 설정과 **상태**(`output states`)가 함께 실리므로, 304 는 "설정도 상태도 그대로"
라는 뜻이고 직전 본문을 그대로 써도 된다(ops-archive 「304 로 건너뛸 것은 그 응답에
실린 것뿐이다」). 그래서 조회 주기를 30초로 줄여도(원격 AoT 장치가 만드는 출력)
바뀐 것이 없는 조회는 본문 없이 끝난다.

고정하는 것:
- 서버: 같은 상태 + 검증자 → 304, 상태가 바뀌면 새 ETag. Flask-Compress 의 `:gzip`
  접미사가 붙은 검증자도 맞아야 한다(맞지 않으면 아무것도 아껴지지 않은 채 조용히 돈다).
- 클라이언트: 304 면 보관본을 돌려주고, ETag 를 주지 않는 옛 하위 서버에는 조건을 싣지 않는다.
- PWM 원격 출력: 하위에 닿지 않으면 "모름"(fault) — 예전에는 마지막 듀티가 그대로 보였다.
- 원격 AoT 장치: 만드는 출력에 조회 주기(기본 30초)를 넘긴다. 수집 Input 에는 넘기지 않는다.
"""
from unittest.mock import MagicMock, patch

import pytest

from aot.utils.remote_aot_client import RemoteAoTClient, RemoteAoTUnreachable


# ---------------------------------------------------------------------------
# 서버: GET /api/outputs/
# ---------------------------------------------------------------------------

@pytest.fixture()
def api_client():
    from flask import Flask
    from aot.aot_flask.api import api_blueprint
    import aot.aot_flask.api.output  # noqa: F401  (네임스페이스 등록)

    app = Flask(__name__)
    app.config['TESTING'] = True
    app.config['LOGIN_DISABLED'] = True
    app.register_blueprint(api_blueprint)

    state = {'states': {'OUT': {0: 'off'}}}
    devices = [{'unique_id': 'OUT', 'name': 'pump', 'interface': 'GPIO'}]
    channels = [{'unique_id': 'CH', 'output_id': 'OUT', 'channel': 0, 'name': ''}]

    def fake_get_from_db(schema, model, **kw):
        return devices if model.__name__ == 'Output' else channels

    with patch('aot.aot_flask.api.output.get_from_db', fake_get_from_db), \
            patch('aot.aot_flask.api.output.get_all_output_states',
                  lambda: state['states']), \
            patch('aot.aot_flask.api.output.utils_general.user_has_permission',
                  lambda *_a, **_k: True):
        yield app.test_client(), state


def _get(client, etag=None):
    headers = {'Accept': 'application/vnd.aot.v1+json'}
    if etag:
        headers['If-None-Match'] = etag
    return client.get('/api/outputs/', headers=headers)


def test_same_list_and_validator_give_304_without_a_body(api_client):
    client, _ = api_client
    first = _get(client)
    assert first.status_code == 200
    body = first.get_json()
    assert body['output states'] == {'OUT': {'0': 'off'}}
    assert body['output devices'][0]['unique_id'] == 'OUT'
    etag = first.headers['ETag']
    again = _get(client, etag=etag)
    assert again.status_code == 304
    assert again.get_data() == b''


def test_a_state_change_changes_the_etag(api_client):
    client, state = api_client
    etag = _get(client).headers['ETag']
    state['states'] = {'OUT': {0: 'on'}}
    changed = _get(client, etag=etag)
    assert changed.status_code == 200
    assert changed.headers['ETag'] != etag
    assert changed.get_json()['output states'] == {'OUT': {'0': 'on'}}


def test_a_compressed_validator_still_matches(api_client):
    """Flask-Compress 는 ETag 를 `"<hash>:gzip"` 로 고쳐 내보낸다 — 그대로 돌아와도 304."""
    client, _ = api_client
    etag = _get(client).headers['ETag'].strip('"')
    assert _get(client, etag='"{}:gzip"'.format(etag)).status_code == 304


# ---------------------------------------------------------------------------
# 클라이언트: 조건부 GET 보관함
# ---------------------------------------------------------------------------

def _resp(status, text='', etag=None):
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.headers = {'ETag': etag} if etag else {}
    return r


def _client():
    return RemoteAoTClient(host='192.0.2.1:8084', api_key='k', scheme='http')


def test_client_returns_the_kept_body_on_304():
    c = _client()
    with patch('requests.request') as req:
        req.side_effect = [_resp(200, '{"output states": {"OUT": {"0": "on"}}}', etag='"abc"'),
                           _resp(304)]
        first = c.outputs()
        second = c.outputs()
    assert second == first == {'output states': {'OUT': {'0': 'on'}}}
    assert 'If-None-Match' not in req.call_args_list[0].kwargs['headers']
    assert req.call_args_list[1].kwargs['headers']['If-None-Match'] == '"abc"'


def test_client_sends_no_validator_to_a_server_without_etags():
    c = _client()
    with patch('requests.request') as req:
        req.side_effect = [_resp(200, '{"a": 1}'), _resp(200, '{"a": 2}')]
        c.outputs()
        assert c.outputs() == {'a': 2}
    assert 'If-None-Match' not in req.call_args_list[1].kwargs['headers']


def test_client_keeps_its_validator_across_a_failed_poll():
    """끊김 동안 보관본을 버리면 다시 닿은 첫 조회가 304 를 받아도 돌려줄 것이 없다."""
    c = _client()
    import requests
    with patch('requests.request') as req:
        req.side_effect = [_resp(200, '{"a": 1}', etag='"e1"'),
                           requests.exceptions.ConnectionError('down'),
                           _resp(304)]
        c.outputs()
        with pytest.raises(RemoteAoTUnreachable):
            c.outputs()
        assert c.outputs() == {'a': 1}


def test_a_304_without_a_kept_body_refetches_unconditionally():
    c = _client()
    with patch('requests.request') as req:
        req.side_effect = [_resp(304), _resp(200, '{"a": 3}', etag='"e3"')]
        assert c._request('GET', '/api/outputs/', conditional=True) == {'a': 3}
    assert 'If-None-Match' not in req.call_args_list[1].kwargs['headers']


def test_other_gets_stay_unconditional():
    c = _client()
    with patch('requests.request') as req:
        req.side_effect = [_resp(200, '{"a": 1}', etag='"x"'), _resp(200, '{"a": 1}', etag='"x"')]
        c.inputs()
        c.inputs()
    assert 'If-None-Match' not in req.call_args_list[1].kwargs['headers']


# ---------------------------------------------------------------------------
# PWM 원격 출력: 끊기면 "모름"
# ---------------------------------------------------------------------------

def _pwm(client):
    from aot.outputs import remote_output_pwm as pwm
    o = object.__new__(pwm.OutputModule)
    o.logger = MagicMock()
    o._client = client
    o._remote_missing = set()
    o._remote_reachable = None
    o.api_output = None
    return o


def test_pwm_reports_unknown_when_the_remote_is_unreachable():
    client = MagicMock()
    client.outputs.side_effect = RemoteAoTUnreachable('down')
    o = _pwm(client)
    with patch('aot.outputs.base_output.ConfirmableOutputMixin.comm_is_fault',
               return_value=False):
        assert o.comm_is_fault(0) is False          # 아직 조회 전 — 고장 아님
        o.api_output = {'output channels': []}
        o.get_remote_output_information(allow_clear=False)
        assert o.comm_is_fault(0) is True
        assert o.api_output == {'output channels': []}   # 채널 해석용 목록은 남긴다

        client.outputs.side_effect = None
        client.outputs.return_value = {'output states': {}}
        o.get_remote_output_information(allow_clear=False)
        assert o.comm_is_fault(0) is False


def test_pwm_poll_does_not_reparse_a_stale_list():
    client = MagicMock()
    client.outputs.side_effect = RemoteAoTUnreachable('down')
    o = _pwm(client)
    o.parse_output_state_info = MagicMock()
    o.state_query_period = 30
    o.query_timer = 0
    calls = {'n': 0}

    def stop_after_one(_s):
        calls['n'] += 1
        o.running = False
    o.running = True
    with patch('aot.outputs.remote_output_pwm.time.sleep', stop_after_one):
        o.remote_state_query()
    o.parse_output_state_info.assert_not_called()


# ---------------------------------------------------------------------------
# 원격 AoT 장치: 조회 주기 전파
# ---------------------------------------------------------------------------

def test_device_passes_a_30_second_poll_to_its_outputs_only():
    from aot.functions.custom_functions import device_remote_aot as dev
    info = dev.FUNCTION_INFORMATION
    opt = {o['id']: o for o in info['custom_options']}
    assert opt['state_query_period']['default_value'] == 30
    for spec in dev._SYNC_BLUEPRINT['outputs']:
        assert 'state_query_period' in spec['inherit_options']
    for spec in info['device_blueprint']['inputs']:
        assert 'state_query_period' not in spec['inherit_options']


def test_driver_defaults_stay_at_120_for_hand_made_remote_outputs():
    from aot.outputs import remote_output_on_off, remote_output_pwm
    for mod in (remote_output_on_off, remote_output_pwm):
        opt = {o['id']: o for o in mod.OUTPUT_INFORMATION['custom_options']}
        assert opt['state_query_period']['default_value'] == 120
