# coding=utf-8
"""MQTT 입력의 통신 고장 판정 — 최근 메시지는 링크가 살아 있다는 증거다 (2026-11-13).

## 사고

소개영상 리허설(2026-11-13 00:12 KST)에서 `overview.brief` 의 comm_offline 목록에 "미러-온습도03" 이
있었는데, 같은 시각 `measure.freshness` 는 13초 전에 값을 받았다고 했다. 같은 브로커를 쓰는 미러 입력 8개가
한꺼번에 들어 있었고, 20:09 에는 모두 빠졌다. 판정이 "조회한 순간 브로커에 붙어 있는가" 하나뿐이라, 연결이
끊겼다 붙었다 하는 사이에 조회하면 값이 계속 들어오는데도 '응답 없음' 이 됐다.

## 고친 방식

`AbstractInput.mqtt_link_fault`: 끊겨 있어도 마지막 메시지가 keepalive×1.5(최소 60초) 안이면 고장이 아니다.
연결돼 있으면 메시지가 없어도 정상(조용한 발행자는 고장이 아니다)은 그대로다. 비정상 끊김이 10분에 3번
이상이면 ERROR 한 줄(입력 로거 기본 레벨이 ERROR 라 warning 은 남지 않는다).
"""
import importlib.util
import json
import pathlib
import time

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_INPUTS = _ROOT / 'aot' / 'inputs'
_MODULES = ('mqtt_paho_json', 'mqtt_paho', 'ecowitt_mqtt', 'chirpstack_MQTT_jmespath')


def _load(name):
    spec = importlib.util.spec_from_file_location(
        name + '_comm_fault_under_test', _INPUTS / (name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeDev:
    unique_id = 'test-input'
    log_level_debug = False
    custom_options = json.dumps({
        'ecowitt_device': 'weather_station', 'mqtt_hostname': 'localhost',
        'mqtt_port': 1883, 'mqtt_channel': 'gw/topic', 'mqtt_keepalive': 60,
        'mqtt_clientid': 'aot-mirror-th03', 'mqtt_login': False, 'mqtt_use_tls': False,
        'mqtt_use_websockets': False, 'mqtt_username': '', 'mqtt_password': ''})


def _build(name):
    inst = _load(name).InputModule(_FakeDev(), testing=True)
    inst.mqtt_keepalive = 60
    inst.mqtt_clientid = 'aot-mirror-th03'
    return inst


class _Log:
    def __init__(self):
        self.errors = []

    def error(self, msg, *a):
        self.errors.append(msg % a if a else msg)

    def debug(self, *a, **k):
        pass

    info = warning = debug


@pytest.mark.parametrize('name', _MODULES)
class TestCommFault:

    def test_connected_without_messages_is_not_a_fault(self, name):
        inst = _build(name)
        inst._comm_connected = True
        inst._comm_last_ts = None
        assert inst.comm_is_fault() is False

    def test_disconnected_and_never_heard_is_a_fault(self, name):
        inst = _build(name)
        inst._comm_connected = False
        inst._comm_last_ts = None
        assert inst.comm_is_fault() is True

    def test_disconnected_but_message_13s_ago_is_not_a_fault(self, name):
        """리허설의 그 상황 — 끊긴 틈에 조회했지만 13초 전에 값이 왔다."""
        inst = _build(name)
        inst._comm_connected = False
        inst._comm_last_ts = time.time() - 13
        assert inst.comm_is_fault() is False

    def test_disconnected_and_message_too_old_is_a_fault(self, name):
        inst = _build(name)
        inst._comm_connected = False
        inst._comm_last_ts = time.time() - 120          # keepalive 60 × 1.5 = 90 초를 넘었다
        assert inst.comm_is_fault() is True

    def test_on_disconnect_drops_the_link(self, name):
        inst = _build(name)
        inst._comm_connected = True
        handler = getattr(inst, 'on_disconnect', None) or inst._on_disconnect
        if name == 'chirpstack_MQTT_jmespath':
            inst._stop_event = None
        handler(None, None, 7)
        assert inst._comm_connected is False


def test_window_floor_and_keepalive():
    inst = _build('mqtt_paho_json')
    inst.mqtt_keepalive = 0                              # keepalive 끔 → 최소 60 초
    assert inst.mqtt_recent_window() == 60
    inst.mqtt_keepalive = 120
    assert inst.mqtt_recent_window() == 180
    inst.mqtt_keepalive = 'x'
    assert inst.mqtt_recent_window() == 60
    inst._comm_connected = False
    inst.mqtt_keepalive = 120
    inst._comm_last_ts = 1000.0
    assert inst.mqtt_link_fault(now=1000.0 + 170) is False
    assert inst.mqtt_link_fault(now=1000.0 + 181) is True


def test_flapping_logs_one_error_with_the_client_id():
    inst = _build('mqtt_paho_json')
    log = _Log()
    inst.logger = log
    inst.mqtt_note_disconnect(0, now=0.0)                # 우리가 끊은 것 — 세지 않는다
    inst.mqtt_note_disconnect(7, now=10.0)
    inst.mqtt_note_disconnect(7, now=20.0)
    assert log.errors == []                              # 단발·두 번은 DEBUG
    inst.mqtt_note_disconnect(7, now=30.0)
    assert len(log.errors) == 1
    assert 'aot-mirror-th03' in log.errors[0] and 'rc=7' in log.errors[0]
    inst.mqtt_note_disconnect(7, now=40.0)               # 같은 10 분 안 — 다시 찍지 않는다
    assert len(log.errors) == 1
    for t in (700.0, 710.0, 720.0):                      # 10 분 뒤 다시 잦아지면 한 번 더
        inst.mqtt_note_disconnect(7, now=t)
    assert len(log.errors) == 2
