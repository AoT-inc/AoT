# coding=utf-8
"""select_by_type picks one channel per measurement: a rate unit first, then the lowest channel.

2026-12-01 koat: a SenseCAP station reports rain twice — '강수량:시간' (mm_h, ch 13)
and a running total since power-on (mm, ch 28, 1619.76). The map kept whichever row
the DB returned last, so "the precipitation channel" was the 1,600 mm total.
"""
# device.py is a mixin; importing it directly hits an import cycle, so go through the service.
from aot.tools.aot_data_tool_service import AoTDataToolService as Svc


def _m(meas, unit, ch, mid):
    return {"measurement": meas, "unit": unit, "channel": ch,
            "measurement_id": mid, "select_value": "dev,%s" % mid}


def test_rain_rate_beats_running_total_in_any_order():
    rate = _m("precipitation", "mm_h", 13, "rate")
    total = _m("precipitation", "mm", 28, "total")
    for rows in ([rate, total], [total, rate]):
        assert Svc._select_by_type(rows) == {"precipitation": "dev,rate"}


def test_rate_wins_even_on_a_higher_channel():
    rows = [_m("precipitation", "mm", 2, "total"), _m("precipitation", "in_h", 9, "rate")]
    assert Svc._select_by_type(rows)["precipitation"] == "dev,rate"


def test_same_unit_takes_lowest_channel():
    # wind speed (ch 6) and gust (ch 9) are both m_s — wind, not gust, regardless of row order
    gust = _m("speed", "m_s", 9, "gust")
    wind = _m("speed", "m_s", 6, "wind")
    assert Svc._select_by_type([gust, wind]) == {"speed": "dev,wind"}


def test_single_channels_unchanged():
    rows = [_m("temperature", "C", 0, "t"), _m("humidity", "percent", 1, "h")]
    assert Svc._select_by_type(rows) == {
        "temperature": "dev,t", "humidity": "dev,h"}


def test_missing_channel_number_sorts_last():
    rows = [_m("temperature", "C", None, "none"), _m("temperature", "C", 3, "three")]
    assert Svc._select_by_type(rows)["temperature"] == "dev,three"
