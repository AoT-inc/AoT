"""In-app physical control must not guess a channel on a multi-channel output.

PhysicalControlResolver._delegate_to_mcp_bridge used to fill in the first
OutputChannel row when the call had no `channel`. Once operate_device started
honouring `channel` (#904), that silently switched an arbitrary relay on the
in-app chat paths (intent_resolver recent / map / location control) instead of
the `ambiguous` refusal from #883. Fill-in is now for single-channel outputs only.
"""
from types import SimpleNamespace

import pytest

from aot.tests.test_control_core_review_2612 import _operate_stub

UID8 = 'rrrrrrrr-0000-0000-0000-000000000008'
UID1 = 'ssssssss-0000-0000-0000-000000000001'


def _run_resolver(monkeypatch, arguments):
    """Run the resolver; the fake bridge forwards to the real operate_device_tool."""
    from aot.ai.services.resolvers.physical_control_resolver import PhysicalControlResolver
    from aot.tools.aot_data_tool_service import AoTDataToolService as S
    passed = {}

    def bridge(target_id, tool_name, args, agent_unique_id=None):
        passed.update(args)
        a = dict(args)
        return S.operate_device_tool(a.pop('device_id'), a.pop('state'), **a)

    monkeypatch.setattr('aot.ai.services.mcp_bridge_service.MCPBridgeService.call_tool',
                        staticmethod(bridge))
    monkeypatch.setattr('aot.aot_flask.access.write_scope.enforce', lambda *a, **k: None)
    monkeypatch.setattr('aot.aot_flask.access.scope.resolve_device_token', lambda t: t)
    r = PhysicalControlResolver.__new__(PhysicalControlResolver)
    res = r._delegate_to_mcp_bridge(
        'srv', {'tool_name': 'operate_device', 'arguments': arguments})
    return passed, res


@pytest.fixture
def board(monkeypatch):
    out = SimpleNamespace(unique_id=UID8, name='Relay board',
                          output_type='on_off_grove_multichannel_relay')
    return _operate_stub(monkeypatch, out, range(8))


def test_multi_channel_without_channel_passes_none_and_is_refused(monkeypatch, board):
    passed, res = _run_resolver(monkeypatch, {'device_id': UID8, 'state': 'on'})

    assert 'channel' not in passed
    assert board.sent == []
    assert res['reason_code'] == 'ambiguous' and res['dispatched'] is False
    assert "CH3 'Valve 3'" in res['error'] and 'rrrrrrrr' not in res['error']


def test_multi_channel_with_explicit_channel_is_honoured(monkeypatch, board):
    passed, res = _run_resolver(monkeypatch, {'device_id': UID8, 'state': 'on', 'channel': 5})

    assert passed['channel'] == 5
    assert res.get('status') == 'success', res
    assert board.sent == [(UID8, 'on', 5)]


def test_single_channel_output_is_still_filled_in(monkeypatch):
    out = SimpleNamespace(unique_id=UID1, name='Pump', output_type='wired')
    st = _operate_stub(monkeypatch, out, [0])
    passed, res = _run_resolver(monkeypatch, {'device_id': UID1, 'state': 'on'})

    assert passed['channel'] == 0
    assert res.get('status') == 'success', res
    assert st.sent == [(UID1, 'on', 0)]
