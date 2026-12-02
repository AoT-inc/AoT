# coding=utf-8
"""MQTT 입력 — 최소 저장 간격(mqtt_min_interval) 옵션.

0(기본)이면 예전처럼 메시지마다 저장하고, 양수면 그 초 안에 온 메시지는 건너뛴다.
"""
import time

import pytest

from aot.tests.test_mqtt_input_retained import _CASES, _build, _msg


@pytest.mark.parametrize('name', ['mqtt_paho', 'mqtt_paho_json', 'ecowitt_mqtt'])
class TestMinStoreInterval:

    def test_기본_0이면_전부_저장한다(self, name, monkeypatch):
        inst, stored = _build(name, monkeypatch=monkeypatch)
        inst.mqtt_min_interval = 0
        for _ in range(3):
            inst.on_message(None, None, _msg(_CASES[name][0], retain=0))
        assert len(stored) == 3

    def test_간격_안의_메시지는_건너뛴다(self, name, monkeypatch):
        inst, stored = _build(name, monkeypatch=monkeypatch)
        inst.mqtt_min_interval = 60
        for _ in range(3):
            inst.on_message(None, None, _msg(_CASES[name][0], retain=0))
        assert len(stored) == 1

    def test_간격이_지나면_다시_저장한다(self, name, monkeypatch):
        inst, stored = _build(name, monkeypatch=monkeypatch)
        inst.mqtt_min_interval = 60
        inst.on_message(None, None, _msg(_CASES[name][0], retain=0))
        key = next(iter(inst._last_store))
        inst._last_store[key] = time.monotonic() - 61
        inst.on_message(None, None, _msg(_CASES[name][0], retain=0))
        assert len(stored) == 2
