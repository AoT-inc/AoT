"""한 번도 응답한 적 없는 LoRa 출력은 on/off 가 아니라 '알 수 없음'으로 보인다."""
import pytest

from aot.aot_flask.geo import device_link_status as dls
from aot.widgets import widget_indicator as wi

CHANS = {'rssi': {'measurement_id': 'm1'}, 'snr': {'measurement_id': 'm2'}}


@pytest.fixture(autouse=True)
def _clear_cache():
    dls._never_heard_cache.clear()
    yield
    dls._never_heard_cache.clear()


def _patch(monkeypatch, source, chans, values):
    monkeypatch.setattr(dls, 'resolve_link_source', lambda uid: (source, chans))
    monkeypatch.setattr(dls, '_read_channel',
                        lambda dev, mid, age: values.get(mid, (None, None, False)))


def test_no_history_means_never_heard(monkeypatch):
    _patch(monkeypatch, 'src', CHANS, {})
    assert dls.never_heard('o1') is True


def test_stale_history_is_not_never_heard(monkeypatch):
    # 오래됐어도 들린 적은 있다 — 연결 안 됨이 아니라 stale 이다.
    _patch(monkeypatch, 'src', CHANS, {'m1': (1.0, -90.0, True)})
    assert dls.never_heard('o1') is False


def test_fresh_history(monkeypatch):
    _patch(monkeypatch, 'src', CHANS, {'m2': (1.0, 7.0, False)})
    assert dls.never_heard('o1') is False


def test_wired_output_without_pair_unaffected(monkeypatch):
    _patch(monkeypatch, None, {}, {})
    assert dls.never_heard('o1') is False


def test_pair_without_link_channels_unaffected(monkeypatch):
    _patch(monkeypatch, 'src', {'battery': {'measurement_id': 'b'}}, {})
    assert dls.never_heard('o1') is False


def test_lookup_error_is_not_asserted_as_disconnected(monkeypatch):
    def boom(uid):
        raise RuntimeError('db')
    monkeypatch.setattr(dls, 'resolve_link_source', boom)
    assert dls.never_heard('o1') is False


def test_result_is_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(dls, 'resolve_link_source', lambda uid: (calls.append(1) or ('s', CHANS)))
    monkeypatch.setattr(dls, '_read_channel', lambda *a: (None, None, False))
    dls.never_heard('o1')
    dls.never_heard('o1')
    assert len(calls) == 1


def test_indicator_paints_null_as_not_connected():
    js = wi.WIDGET_INFORMATION['widget_dashboard_js']
    i = js.index("data === null")
    assert "Not connected" in js[i:i + 400]
    assert "button-yellow.png" in js[i:i + 400]
