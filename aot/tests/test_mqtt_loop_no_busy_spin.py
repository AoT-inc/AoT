"""MQTT 네트워킹 스레드는 stop_input() 이 속성을 None 으로 지운 뒤에도 바쁜 루프를 돌지 않는다.

회귀: join(5) 시간 초과 후 mqtt_client/_stop_event 가 None 이 되면, 스레드가 속성을 다시 읽어
대기 없이 AttributeError 를 초당 수백 줄 로그로 남겼다.
"""
import threading
import time

import pytest

from aot.inputs.chirpstack_MQTT_jmespath import InputModule as JmesInput
from aot.inputs.chirpstack_rak3172_valve_hb import InputModule as ValveInput


class _BlockingClient:
    """connect() 가 풀릴 때까지 막히는 가짜 클라이언트."""

    def __init__(self):
        self.release = threading.Event()
        self.connects = 0

    def connect(self, *a, **k):
        self.connects += 1
        self.release.wait(5)
        raise OSError("Network is unreachable")

    def loop_forever(self):  # pragma: no cover
        pass


class _Log:
    def __init__(self):
        self.errors = []

    def error(self, msg, *a, **k):
        self.errors.append(msg)

    def __getattr__(self, name):
        return lambda *a, **k: None


@pytest.mark.parametrize("cls", [JmesInput, ValveInput])
def test_loop_does_not_spin_after_attrs_cleared(cls):
    obj = cls(None, testing=True)
    obj.logger = _Log()
    obj.mqtt_host, obj.mqtt_port = "127.0.0.1", 1883
    client, stop = _BlockingClient(), threading.Event()
    obj.mqtt_client, obj._stop_event = client, stop

    t = threading.Thread(target=obj._mqtt_loop, args=(client, stop), daemon=True)
    t.start()
    time.sleep(0.2)
    # stop_input() 의 join 시간 초과 경로: 속성을 지우고, 정지 신호는 아직 안 줬다고 가정
    obj.mqtt_client, obj._stop_event = None, None
    client.release.set()
    time.sleep(0.5)

    # 바쁜 루프라면 0.5초에 수천 번 돈다. 백오프(1초)로 대기해야 한다.
    assert client.connects <= 3
    assert len(obj.logger.errors) <= 3
    assert not any("NoneType" in e for e in obj.logger.errors)

    stop.set()
    t.join(3)
    assert not t.is_alive()


@pytest.mark.parametrize("cls", [JmesInput, ValveInput])
def test_loop_returns_when_client_missing(cls):
    obj = cls(None, testing=True)
    obj.mqtt_client, obj._stop_event = None, None
    obj._mqtt_loop()  # 즉시 반환해야 한다
