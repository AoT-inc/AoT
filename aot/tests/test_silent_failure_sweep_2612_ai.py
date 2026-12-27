# coding=utf-8
"""Silent-failure sweep (2026-12) — AI action / MCP tool / Function action layers.

Each test pins a place where a failure that already happened is reported to the
caller (or recorded) as success. They are strict xfails: they pass today only
because the defect is present, and will flip to XPASS (= fail) once fixed, so
the marker must be removed together with the fix.

No DB, daemon, network or MCP subprocess is touched — every failure is injected
with monkeypatch / fakes.
"""
import types

import pytest
from flask import Flask


# ---------------------------------------------------------------------------
# SF-AI-01: create_input/create_output that did NOT create the row
#           (missing dependencies) is judged call_state='executed'.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('status', ['needs_dependencies', 'installing'])
def test_sf_ai_01_dependency_block_is_not_executed(status):
    from aot.tools import mcp_safety_gate as gate
    from aot.ai.services.ai_scheduler_service import AISchedulerService

    assert gate.classify_permission('create_input') == 'write'
    # Exact shape returned by DefinitionTools._dependency_block (definition.py:92-110):
    # the input row is NOT created in either case (test_device_setup.py pins that).
    payload = {"status": status, "input_type": "NEEDS",
               "dependencies": ["adafruit-x"],
               "next": {"call": "configure(op='input_create') again"}}
    state = gate.call_state(None, payload, tool_name='create_input')

    # In-app path: execute_for_agent wraps any 'executed' as status=success, and
    # the scheduler judge then sees call_state=executed in the blob.
    wrapped = {"status": "success", "result": dict(payload, call_state=state)}
    sched_verdict = AISchedulerService._retval_indicates_not_executed(wrapped)

    assert state != 'executed' and sched_verdict is not None


def test_sf_ai_01_created_input_is_still_executed():
    from aot.tools import mcp_safety_gate as gate

    state = gate.call_state(None, {"status": "success", "input_id": "abc"},
                            tool_name='create_input')
    assert state == 'executed'


# ---------------------------------------------------------------------------
# SF-AI-02: a Function action that raises is swallowed and its error text is
#           dropped — the Function's message reads as if every action ran.
# ---------------------------------------------------------------------------

def test_sf_ai_02_raising_action_leaves_no_trace(monkeypatch):
    from aot.utils import actions as A

    class _Boom:
        def __init__(self, action):
            pass

        def run_action(self, dict_vars):
            raise RuntimeError("Got HTTP 500 response.")   # e.g. webhook.py:114

    class _Ok:
        def __init__(self, action):
            pass

        def run_action(self, dict_vars):
            dict_vars['message'] += " Second action ran."
            return dict_vars

    rows = {
        'a1': types.SimpleNamespace(unique_id='a1aaaaaa-0000', action_type='webhook'),
        'a2': types.SimpleNamespace(unique_id='a2aaaaaa-0000', action_type='create_note'),
    }

    class _Q:
        def filter(self, *a, **k):
            return self

        def all(self):
            return list(rows.values())

    def _db(table, unique_id=None, entry=None):
        if unique_id is None:
            return _Q()
        return next(r for r in rows.values() if r.unique_id == unique_id)

    modules = {'webhook': _Boom, 'create_note': _Ok}
    monkeypatch.setattr(A, 'db_retrieve_table_daemon', _db)
    monkeypatch.setattr(A, 'load_module_from_file',
                        lambda path, kind: (types.SimpleNamespace(ActionModule=modules[path]), 'ok'))
    dict_actions = {'webhook': {'name': 'Webhook', 'file_path': 'webhook'},
                    'create_note': {'name': 'Note', 'file_path': 'create_note'}}

    msg = A.trigger_controller_actions(dict_actions, 'fn-0000-0000',
                                       message='Conditional fired.')

    assert 'Second action ran.' in msg          # the run continued — fine
    assert ('Exception' in msg or 'Error' in msg or '500' in msg), msg
    assert 'Got HTTP 500 response.' in msg


def test_sf_ai_02_all_ok_actions_message_unchanged(monkeypatch):
    from aot.utils import actions as A

    class _Ok:
        def __init__(self, action):
            pass

        def run_action(self, dict_vars):
            dict_vars['message'] += " ran."
            return dict_vars

    row = types.SimpleNamespace(unique_id='a1aaaaaa-0000', action_type='create_note')
    monkeypatch.setattr(A, 'db_retrieve_table_daemon', lambda *a, **k: row)
    monkeypatch.setattr(A, 'load_module_from_file',
                        lambda path, kind: (types.SimpleNamespace(ActionModule=_Ok), 'ok'))
    out = A.trigger_action({'create_note': {'name': 'Note', 'file_path': 'x'}},
                           'a1aaaaaa-0000', {'message': 'start'})
    assert out['message'] == 'start ran.'


# ---------------------------------------------------------------------------
# SF-AI-03: a third-party MCP tool that reports isError:true is returned from
#           execute_action('mcp_tool_call') as status=success.
# ---------------------------------------------------------------------------

def _sf_ai_03_run(monkeypatch_, payload):
    monkeypatch = monkeypatch_
    from aot.ai.services import mcp_bridge_service as mb
    from aot.ai.services.resolvers import mcp_tool_call_resolver as r

    proc = types.SimpleNamespace(poll=lambda: None)
    monkeypatch.setattr(r, '_is_builtin_server', lambda sid: False)
    monkeypatch.setattr(mb.MCPBridgeService, 'get_server_process',
                        classmethod(lambda cls, sid: proc))
    monkeypatch.setattr(mb.MCPBridgeService, '_initialized', {'srv-ext': True})
    monkeypatch.setattr(mb.MCPBridgeService, '_check_tool_access',
                        classmethod(lambda cls, *a: True))
    monkeypatch.setattr(mb.MCPBridgeService, '_validate_tool_result',
                        classmethod(lambda cls, *a: True))
    # MCP spec: tool execution errors come back as a normal result with isError.
    monkeypatch.setattr(mb.MCPBridgeService, '_send_request', classmethod(
        lambda cls, process, method, params=None, sent=None: {"result": payload}))

    res = r.MCPToolCallResolver().execute(
        'mcp_tool_call', 'srv-ext',
        {'tool_name': 'create_issue', 'arguments': {'title': 'x'}}, None, approved=True)

    return res



def test_sf_ai_03_mcp_is_error_returned_as_success(monkeypatch):
    res = _sf_ai_03_run(monkeypatch, {"isError": True,
                                      "content": [{"type": "text", "text": "permission denied"}]})
    assert res.get('status') == 'error', res
    assert res['message'] == 'permission denied'
    assert res['result']['isError'] is True


def test_sf_ai_03_mcp_normal_result_still_success(monkeypatch):
    payload = {"content": [{"type": "text", "text": "ok"}]}
    res = _sf_ai_03_run(monkeypatch, payload)
    assert res.get('status') == 'success'
    assert res['result'] == payload


# ---------------------------------------------------------------------------
# helpers for execute_action legacy branches (no DB: model/db are faked)
# ---------------------------------------------------------------------------

class _FakeSession:
    def __init__(self, fail_commit=False):
        self.fail_commit = fail_commit
        self.commits = 0

    def commit(self):
        if self.fail_commit:
            raise RuntimeError("database is locked")
        self.commits += 1

    def rollback(self):
        pass


def _bare_execute(monkeypatch, action_type, target_id, params, models, session):
    from aot.ai.services import ai_action_service as svc
    from aot.ai.services.resolvers.registry import ActionResolverRegistry

    monkeypatch.setattr(svc.AIActionService, '_resolve_target',
                        staticmethod(lambda t, a, p=None, context=None: (t, 'device')))
    monkeypatch.setattr(svc.AIActionService, '_requester_denial',
                        staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(ActionResolverRegistry, 'resolve',
                        classmethod(lambda cls, *a, **k: None))
    monkeypatch.setattr(svc, 'DaemonControl', lambda *a, **k: object())
    monkeypatch.setattr(svc, 'db', types.SimpleNamespace(session=session))
    import aot.space.device_kind as dk
    monkeypatch.setattr(dk, 'models_for', lambda names, **k: models)

    app = Flask('sf_ai_test')
    with app.app_context():
        return svc.AIActionService.execute_action(action_type, target_id, params)


def _model_with(record):
    q = types.SimpleNamespace(filter_by=lambda **k: types.SimpleNamespace(first=lambda: record))
    return type('FakeModel', (), {'query': q})


# ---------------------------------------------------------------------------
# SF-AI-04: edit_device "updates" latitude/longitude that were never applied.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('updates', [{'latitude': 37.5},
                                     {'latitude': 37.5, 'longitude': 127.0}])
def test_sf_ai_04_edit_device_location_not_applied(monkeypatch, updates):
    import aot.aot_flask.geo.device_placement as dp
    import aot.aot_flask.access.write_scope as ws
    moved = []
    # Real move_device_markers returns 0 when lng is None (device_placement.py:237);
    # for the second case the device simply has no marker on any map.
    monkeypatch.setattr(dp, 'move_device_markers',
                        lambda d, lat, lng, commit=False: moved.append((lat, lng)) or 0)
    monkeypatch.setattr(ws, 'enforce', lambda *a, **k: None)

    device = types.SimpleNamespace(name='T1')
    res = _bare_execute(monkeypatch, 'edit_device', 'dev-1234-5678',
                        {'category': 'input', 'updates': updates},
                        {'input': _model_with(device)}, _FakeSession())

    assert moved, "marker move was attempted"
    assert res.get('status') != 'success', res


def test_sf_ai_04_mixed_update_lists_location_as_not_applied(monkeypatch):
    import aot.aot_flask.geo.device_placement as dp
    import aot.aot_flask.access.write_scope as ws
    monkeypatch.setattr(dp, 'move_device_markers', lambda d, lat, lng, commit=False: 0)
    monkeypatch.setattr(ws, 'enforce', lambda *a, **k: None)
    device = types.SimpleNamespace(name='T1')
    res = _bare_execute(monkeypatch, 'edit_device', 'dev-1234-5678',
                        {'category': 'input', 'updates': {'name': 'N2', 'latitude': 37.5, 'longitude': 127.0}},
                        {'input': _model_with(device)}, _FakeSession())
    assert res['status'] == 'success' and device.name == 'N2'
    assert 'updated (name)' in res['result']
    assert 'Not applied' in res['result'] and 'latitude' in res['result'].split('Not applied')[1]


def test_sf_ai_04_marker_moved_reports_location_applied(monkeypatch):
    import aot.aot_flask.geo.device_placement as dp
    import aot.aot_flask.access.write_scope as ws
    monkeypatch.setattr(dp, 'move_device_markers', lambda d, lat, lng, commit=False: 1)
    monkeypatch.setattr(ws, 'enforce', lambda *a, **k: None)
    device = types.SimpleNamespace(name='T1')
    res = _bare_execute(monkeypatch, 'edit_device', 'dev-1234-5678',
                        {'category': 'input', 'updates': {'latitude': 37.5, 'longitude': 127.0}},
                        {'input': _model_with(device)}, _FakeSession())
    assert res['status'] == 'success'
    assert 'latitude, longitude' in res['result'] and 'Not applied' not in res['result']


# ---------------------------------------------------------------------------
# SF-AI-05: register_device returns success after the settings it was asked to
#           apply (and the map placement) failed to save.
# ---------------------------------------------------------------------------

def test_sf_ai_05_register_device_partial_failure_is_success(monkeypatch):
    from aot.ai.services import ai_action_service as svc

    record = types.SimpleNamespace(period=None, custom_options='{}')
    monkeypatch.setattr(svc.utils_input, 'input_add',
                        lambda form: ({}, None, None, None, 'new-input-0001'))
    session = _FakeSession(fail_commit=True)
    res = _bare_execute(monkeypatch, 'register_device', 'input',
                        {'type_id': 'MOD,AoT', 'name': 'probe', 'period': 30},
                        {'input': _model_with(record)}, session)

    assert session.commits == 0          # the injected period was never committed
    assert res.get('status') != 'success' or 'fail' in str(res).lower(), res
    assert res['new_id'] == 'new-input-0001'            # the created row is kept and reported
    assert 'NOT saved' in res['warning']


def test_sf_ai_05_register_device_clean_has_no_warning(monkeypatch):
    from aot.ai.services import ai_action_service as svc

    record = types.SimpleNamespace(period=None, custom_options='{}')
    monkeypatch.setattr(svc.utils_input, 'input_add',
                        lambda form: ({}, None, None, None, 'new-input-0001'))
    session = _FakeSession()
    res = _bare_execute(monkeypatch, 'register_device', 'input',
                        {'type_id': 'MOD,AoT', 'name': 'probe', 'period': 30},
                        {'input': _model_with(record)}, session)

    assert res['status'] == 'success' and 'warning' not in res
    assert session.commits == 1 and record.period == 30
