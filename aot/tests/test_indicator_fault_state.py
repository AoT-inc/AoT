"""표시등 위젯은 'fault'·'pending' 을 켜짐으로 그리지 않는다.

output_state 는 'on'/'off' 외에 'fault'(장치 무응답)·'pending'(확인 대기)을 준다.
`data !== 'off'` 만 보면 응답 없는 꺼진 펌프가 켜짐으로 보인다.
"""
from aot.widgets import widget_indicator as wi


def test_fault_and_pending_handled_before_on_off():
    js = wi.WIDGET_INFORMATION['widget_dashboard_js']
    fault = js.index("data === 'fault'")
    on_off = js.index("data !== 'off'")
    assert fault < on_off
    assert "button-yellow.png" in js[fault:on_off]
