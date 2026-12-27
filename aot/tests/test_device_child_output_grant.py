# coding=utf-8
"""장치가 그룹을 가지면 그 장치가 **소유한** 출력(primary 부모)도 같은 그룹을 따른다.

출력 자신의 탭 판정에 **더해** 좁히기만 한다. 입력은 그대로, secondary 연결은 물려받지 않는다.
"""
import uuid

import pytest

from aot.tests.test_device_group_grant import (  # noqa: F401
    _grant, _group, _post, _get, _ACTING, MODULE, World, app, client, world)


def _output(world, name, parent=None, tab=None, otype='on_off_gpio'):
    from aot.databases.models import Output
    row = Output(unique_id=str(uuid.uuid4()), name=name, output_type=otype,
                 parent_device_id=parent, tab_id=tab)
    world.db.session.add(row)
    world.db.session.commit()
    return row


def _can(world, who, row):
    from aot.aot_flask.access import scope
    return scope.can_operate_device(row.unique_id, user=world.users[who])


@pytest.mark.parametrize('who, expected', [('inside', True), ('outside', False), ('root', True)])
def test_child_output_follows_the_parent_device_grant(world, who, expected):
    child = _output(world, 'child', parent=world.hidden.unique_id)
    assert _can(world, who, child) is True                    # 부여 전: 모두
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    assert _can(world, who, child) is expected
    other = _output(world, 'free')                            # 부모 없는 출력은 그대로
    assert _can(world, who, other) is True


def test_device_action_output_is_covered_too(world):
    child = _output(world, 'act', parent=world.hidden.unique_id, otype='device_action')
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    assert _can(world, 'outside', child) is False and _can(world, 'inside', child) is True


@pytest.mark.parametrize('tab_members, dev_members, expected', [
    (['inside', 'outside'], ['inside'], {'inside': True, 'outside': False}),
    (['inside'], ['inside', 'outside'], {'inside': True, 'outside': False}),
    (['outside'], ['inside'], {'inside': False, 'outside': False}),
    (['inside'], ['inside'], {'inside': True, 'outside': False}),
])
def test_output_tab_and_parent_grant_must_both_pass(world, tab_members, dev_members, expected):
    child = _output(world, 'c', parent=world.hidden.unique_id, tab=world.tab_b.unique_id)
    _grant(world, _group(world, 'gt', tab_members), 'tab', world.tab_b.unique_id)
    _grant(world, _group(world, 'gd', dev_members), 'device', world.hidden.unique_id)
    for who, ok in expected.items():
        assert _can(world, who, child) is ok
    assert _can(world, 'root', child) is True


def test_secondary_link_does_not_inherit(world):
    from aot.databases.models import DeviceMember
    mine = _output(world, 'mine')
    world.db.session.add(DeviceMember(device_id=world.hidden.unique_id, member_type='output',
                                      member_id=mine.unique_id))
    world.db.session.commit()
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    assert _can(world, 'outside', mine) is True               # 남의 출력을 내 장치에 연결해도 안 빼앗긴다


def test_grandparent_chain_and_loop_guard(world):
    from aot.databases.models import CustomController
    inner = CustomController(unique_id=str(uuid.uuid4()), name='inner', device=MODULE,
                             parent_device_id=world.hidden.unique_id)
    world.db.session.add(inner)
    world.db.session.commit()
    child = _output(world, 'c', parent=inner.unique_id)
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    assert _can(world, 'outside', child) is False             # 사슬을 따라 올라간다
    world.hidden.parent_device_id = inner.unique_id           # 순환
    world.db.session.commit()
    assert _can(world, 'inside', child) is True               # 멈춘다(무한 반복 없음)


def test_inputs_keep_their_own_tab_rule(world):
    from aot.databases.models import Input
    inp = Input(unique_id=str(uuid.uuid4()), name='in', parent_device_id=world.hidden.unique_id)
    world.db.session.add(inp)
    world.db.session.commit()
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    assert _can(world, 'outside', inp) is True


def test_is_scoped_even_without_a_tab(world):
    from aot.aot_flask.access import scope
    child = _output(world, 'c', parent=world.hidden.unique_id, tab=None)
    assert scope.is_scoped_device(child.unique_id)


def test_ai_paths_by_uuid_and_by_name(world):
    from aot.aot_flask.access import scope
    child = _output(world, 'Pump North', parent=world.hidden.unique_id)
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    out = world.users['outside']
    allowed, denied = scope.can_operate_tool_call(
        't', {'device_id': child.unique_id}, user=out, write_tools=frozenset({'t'}))
    assert (allowed, denied) == (False, child.unique_id)
    assert scope.resolve_device_token('Pump North') == child.unique_id
    assert scope.can_operate_device(scope.resolve_device_token('Pump North'), user=out) is False
    assert scope.can_operate_device(child.unique_id + '::1', user=out) is False


def test_web_on_off_is_refused_for_outsiders(app, client, world):
    child = _output(world, 'c', parent=world.hidden.unique_id)
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    url = '/output_mod/%s/0/on/sec/0' % child.unique_id
    from aot.aot_flask.access import scope
    resp = _get(app, client, world.users['outside'], url)
    assert scope.deny_message() in resp.get_data(as_text=True)


def test_unlink_needs_rights_on_the_current_parent(app, client, world):
    from aot.databases.models import Output
    child = _output(world, 'c', parent=world.hidden.unique_id)
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    resp = _post(app, client, world.users['outside'], '/device/%s/unlink' % world.open.unique_id,
                 {'type': 'output', 'id': child.unique_id})
    assert resp.status_code == 403
    assert Output.query.filter_by(unique_id=child.unique_id).first().parent_device_id == world.hidden.unique_id


def test_duplicate_keeps_the_restriction(world):
    from aot.services.duplication import clone_output_entry
    child = _output(world, 'c', parent=world.hidden.unique_id)
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    copy = clone_output_entry(child, name='c copy')
    assert copy.parent_device_id == world.hidden.unique_id    # 사본도 같은 부모 — 제한이 풀리지 않는다
    assert _can(world, 'outside', copy) is False


def test_automation_without_a_person_and_estop_stay_exempt(world):
    import inspect
    from aot.aot_flask.access import scope
    from aot.aot_flask import routes_geo_iec
    child = _output(world, 'c', parent=world.hidden.unique_id)
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    # 요청 밖(데몬·Function·조건문) = SYSTEM 은 면제.
    assert scope.can_operate_device(child.unique_id) is True
    # 시설 비상정지는 스코프를 보지 않는다.
    assert 'can_operate' not in inspect.getsource(routes_geo_iec.api_facility_estop)


def test_grant_impact_count_is_still_exact(world):
    from aot.aot_flask.access import scope
    _output(world, 'c', parent=world.hidden.unique_id)
    g1 = _group(world, 'g1', ['inside'])
    out = scope.grant_impact('device', world.hidden.unique_id, [g1.unique_id])
    assert (out['before'], out['after'], out['losing']) == (3, 2, 1)


def test_parent_lookup_is_cached_per_request(app, world):
    from sqlalchemy import event
    from aot.aot_flask.access import scope
    from aot.aot_flask.extensions import db
    child = _output(world, 'c', parent=world.hidden.unique_id)
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    n = []
    event.listen(db.engine, 'before_cursor_execute', lambda *a: n.append(1))
    with app.test_request_context():
        scope.can_operate_device(child.unique_id, user=world.users['inside'])
        first = len(n)
        for _ in range(5):
            scope.can_operate_device(child.unique_id, user=world.users['inside'])
        assert len(n) == first                                # 같은 요청 안에서는 추가 조회 없음


# ── 시설 단위 제어 · 전체 실행 ────────────────────────────────────────────────
class _Daemon(object):
    calls = []

    def __getattr__(self, name):
        def _call(*a, **k):
            _Daemon.calls.append((name, a))
            return (0, 'ok') if name == 'module_function' else None
        return _call


def _facility(world):
    from aot.databases.models import GeoFacility, GeoMap
    gm = GeoMap(unique_id=str(uuid.uuid4()), name='m')
    world.db.session.add(gm)
    world.db.session.flush()
    fac = GeoFacility(unique_id=str(uuid.uuid4()), geo_id=gm.unique_id,
                      shape_uuid=str(uuid.uuid4()), name='f')
    world.db.session.add(fac)
    world.db.session.commit()
    return fac


@pytest.fixture
def facility_env(app, client, world, monkeypatch):
    import aot.aot_client as aot_client
    import aot.space.facility_integration as fi
    import aot.space.device_binding as db_mod
    _Daemon.calls = []
    monkeypatch.setattr(aot_client, 'DaemonControl', _Daemon)
    fac = _facility(world)
    restricted = _output(world, 'restricted', parent=world.hidden.unique_id)
    open_out = _output(world, 'open')
    monkeypatch.setattr(fi, 'get_facility_integration', lambda f: ({
        'actuators_resolved': [
            {'slot_key': 'r', 'output_uuid': restricted.unique_id, 'kind': 'heater', 'output_type': 'on_off_gpio'},
            {'slot_key': 'o', 'output_uuid': open_out.unique_id, 'kind': 'cooler', 'output_type': 'on_off_gpio'}],
        'actuators_slot_map': {'r': restricted.unique_id, 'o': open_out.unique_id},
        'sensors_outdoor': [], 'sensors_resolved': []}, None))
    monkeypatch.setattr(db_mod, 'resolved_refs', lambda f: (None, [
        {'kind': 'heater', 'device_uuid': restricted.unique_id},
        {'kind': 'cooler', 'device_uuid': open_out.unique_id}]))
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    return fac, restricted, open_out


def _sent(names=('output_on', 'output_off', 'output_on_off')):
    return [c for c in _Daemon.calls if c[0] in names]


def test_facility_control_follows_owner_device_grant_but_not_tabs(app, client, world, facility_env):
    from aot.aot_flask.access import scope
    fac, restricted, open_out = facility_env
    url = '/api/aot/facility/%s/control' % fac.unique_id
    resp = _post(app, client, world.users['outside'], url, {'slot_key': 'r', 'action': 'off'})
    assert resp.status_code == 403 and resp.get_json()['message'] == scope.deny_message()
    assert not _sent()
    # 그룹 안·면제는 게이트를 지난다(403 거부 문구가 아니다).
    for who in ('inside', 'root'):
        r = _post(app, client, world.users[who], url, {'slot_key': 'r', 'action': 'off'})
        assert not (r.status_code == 403 and r.get_json().get('message') == scope.deny_message())
    # 제한 없는 출력은 누구나.
    r = _post(app, client, world.users['outside'], url, {'slot_key': 'o', 'action': 'off'})
    assert not (r.status_code == 403 and r.get_json().get('message') == scope.deny_message())


def test_facility_control_ignores_the_outputs_own_tab_group(app, client, world, facility_env):
    from aot.aot_flask.access import scope
    fac, restricted, open_out = facility_env
    open_out.tab_id = world.tab_b.unique_id
    world.db.session.commit()
    _grant(world, _group(world, 'gt', ['inside']), 'tab', world.tab_b.unique_id)   # outside 는 탭 밖
    r = _post(app, client, world.users['outside'],
              '/api/aot/facility/%s/control' % fac.unique_id, {'slot_key': 'o', 'action': 'off'})
    assert not (r.status_code == 403 and r.get_json().get('message') == scope.deny_message())


def test_facility_apply_sends_nothing_when_any_target_is_refused(app, client, world, facility_env):
    from aot.aot_flask.access import scope
    fac, restricted, open_out = facility_env
    url = '/api/geo/facility/%s/apply' % fac.unique_id
    body = {'commands': [{'kind': 'cooler', 'action': 'off'}, {'kind': 'heater', 'action': 'off'}]}
    resp = _post(app, client, world.users['outside'], url, body)
    assert resp.status_code == 403 and resp.get_json()['message'] == scope.deny_message()
    assert not _sent()                                   # 열린 출력(cooler)에도 아무것도 가지 않았다
    ok = _post(app, client, world.users['inside'], url, body)
    assert ok.status_code == 200 and len(_sent()) == 2


def test_emergency_stop_is_still_exempt(app, client, world, facility_env):
    fac, restricted, open_out = facility_env
    resp = _post(app, client, world.users['outside'],
                 '/api/aot/facility/%s/estop' % fac.unique_id, {'confirm': 'STOP'})
    assert resp.status_code != 403


def test_execute_all_needs_the_automation_itself_not_its_outputs(world, client, monkeypatch):
    from aot.aot_flask.access import scope
    from aot.aot_flask.utils import utils_function as uf
    from aot.databases.models import Conditional
    cond = Conditional(unique_id=str(uuid.uuid4()), name='c', tab_id=world.tab_b.unique_id)
    world.db.session.add(cond)
    world.db.session.commit()
    started = []

    class _T(object):
        def __init__(self, *a, **k):
            pass

        def start(self):
            started.append(1)

    monkeypatch.setattr(uf.threading, 'Thread', _T)
    monkeypatch.setattr(uf, 'DaemonControl', _Daemon)

    class _F:
        class function_type:
            data = 'conditional'

        class function_id:
            data = cond.unique_id

    _grant(world, _group(world, 'gt', ['inside']), 'tab', world.tab_b.unique_id)
    _ACTING['user'] = world.users['outside']
    try:
        msg = uf.action_execute_all(_F)
        assert msg['error'] == [scope.deny_message()] and not started
    finally:
        _ACTING['user'] = world.users['inside']
    try:
        msg = uf.action_execute_all(_F)
        assert msg['success'] and started == [1]
    finally:
        _ACTING.pop('user', None)
