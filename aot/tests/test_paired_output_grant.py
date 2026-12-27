# coding=utf-8
"""짝 액추에이터 출력은 자기가 구동하는 릴레이의 **장치 부여**를 따른다.

조작: 밑단 릴레이(열기/닫기/선택) 중 하나라도 거부되면 합성 출력 전체가 거부된다.
설정: 새 값이 거부된 릴레이를 가리키면 아무것도 쓰기 전에 거절한다.
밑단의 탭 규칙은 적용하지 않는다(시설 제어와 같은 이유).
"""
import json
import uuid

import pytest

from aot.tests.test_device_group_grant import (  # noqa: F401
    _grant, _group, _post, _get, _ACTING, MODULE, World, app, client, world)
from aot.tests.test_device_child_output_grant import (  # noqa: F401
    _output, _can, _Daemon, _facility, _sent)


def _paired(world, name, otype='actuator_paired', refs=None, fmt='comma'):
    """합성 출력과 채널 하나. refs = {키: 릴레이 출력 행}."""
    from aot.databases.models import OutputChannel
    out = _output(world, name, otype=otype)
    opts = {}
    for key, relay in (refs or {}).items():
        if fmt == 'bare':
            opts[key] = relay.unique_id
        elif fmt == 'dict':
            opts[key] = {'device_id': relay.unique_id, 'channel_id': ''}
        else:
            opts[key] = '%s,%s' % (relay.unique_id, uuid.uuid4())
    world.db.session.add(OutputChannel(unique_id=str(uuid.uuid4()), output_id=out.unique_id,
                                       channel=0, custom_options=json.dumps(opts)))
    world.db.session.commit()
    return out


def _restricted_relay(world, name='relay'):
    relay = _output(world, name, parent=world.hidden.unique_id)
    _grant(world, _group(world, 'g_' + name, ['inside']), 'device', world.hidden.unique_id)
    return relay


@pytest.mark.parametrize('otype, key', [
    ('actuator_paired', 'output_open_id'), ('actuator_paired', 'output_close_id'),
    ('actuator_paired_bus', 'output_open_id'), ('actuator_paired_bus', 'output_close_id'),
    ('actuator_paired_bus', 'selector_output_id')])
@pytest.mark.parametrize('fmt', ['comma', 'bare', 'dict'])
def test_operate_denied_when_any_leg_is_denied(world, otype, key, fmt):
    free = _output(world, 'free')
    relay = _restricted_relay(world)
    refs = {'output_open_id': free, 'output_close_id': free, 'selector_output_id': free}
    refs[key] = relay
    comp = _paired(world, 'comp', otype=otype, refs=refs, fmt=fmt)
    assert _can(world, 'outside', comp) is False
    assert _can(world, 'inside', comp) is True
    assert _can(world, 'root', comp) is True


def test_all_open_legs_allow_everyone(world):
    a, b = _output(world, 'a'), _output(world, 'b')
    comp = _paired(world, 'comp', refs={'output_open_id': a, 'output_close_id': b})
    _grant(world, _group(world, 'g', ['inside']), 'device', world.hidden.unique_id)
    assert _can(world, 'outside', comp) is True


def test_tab_only_restriction_on_a_relay_does_not_deny(world):
    relay = _output(world, 'relay', tab=world.tab_b.unique_id)
    comp = _paired(world, 'comp', refs={'output_open_id': relay})
    _grant(world, _group(world, 'gt', ['inside']), 'tab', world.tab_b.unique_id)
    assert _can(world, 'outside', relay) is False             # 릴레이 자신은 탭으로 거부
    assert _can(world, 'outside', comp) is True               # 합성은 탭을 보지 않는다


def test_nested_composite_and_loop_guard(world):
    relay = _restricted_relay(world)
    inner = _paired(world, 'inner', refs={'output_open_id': relay})
    outer = _paired(world, 'outer', otype='actuator_paired_bus', refs={'selector_output_id': inner})
    assert _can(world, 'outside', outer) is False
    assert _can(world, 'inside', outer) is True
    # 순환: inner 가 outer 를 다시 가리킨다.
    from aot.databases.models import OutputChannel
    ch = OutputChannel.query.filter_by(output_id=inner.unique_id).first()
    ch.custom_options = json.dumps({'output_open_id': relay.unique_id,
                                    'output_close_id': outer.unique_id})
    world.db.session.commit()
    assert _can(world, 'outside', outer) is False             # 멈추고 판정한다
    assert _can(world, 'inside', outer) is True


def test_dangling_or_unreadable_refs_do_not_lock_anyone_out(world):
    from aot.databases.models import OutputChannel
    comp = _paired(world, 'comp')
    ch = OutputChannel.query.filter_by(output_id=comp.unique_id).first()
    for raw in ('{"output_open_id": "no-such-id,x"}', 'not json', '[1]', '{"output_open_id": 5}'):
        ch.custom_options = raw
        world.db.session.commit()
        from aot.aot_flask.access import scope
        scope._cache().clear()
        _grant(world, _group(world, 'g' + raw[:3], ['inside']), 'device', world.hidden.unique_id) \
            if raw == '{"output_open_id": "no-such-id,x"}' else None
        assert _can(world, 'outside', comp) is True


def test_non_paired_outputs_cost_no_extra_query(app, world):
    from sqlalchemy import event
    from aot.aot_flask.access import scope
    from aot.aot_flask.extensions import db
    plain = _output(world, 'plain')
    comp = _paired(world, 'comp', refs={'output_open_id': _output(world, 'r')})
    _grant(world, _group(world, 'g', ['inside']), 'device', world.hidden.unique_id)
    n = []
    event.listen(db.engine, 'before_cursor_execute', lambda *a: n.append(1))
    with app.test_request_context():
        scope.can_operate_device(plain.unique_id, user=world.users['inside'])
        plain_n = len(n)
        scope.can_operate_device(comp.unique_id, user=world.users['inside'])
        assert len(n) > plain_n                                # 짝은 채널을 읽는다
        again = len(n)
        scope.can_operate_device(comp.unique_id, user=world.users['inside'])
        assert len(n) == again                                 # 같은 요청 안에서는 캐시


def test_no_grants_means_no_lookup(app, world):
    from sqlalchemy import event
    from aot.aot_flask.access import scope
    from aot.aot_flask.extensions import db
    comp = _paired(world, 'comp', refs={'output_open_id': _output(world, 'r')})
    n = []
    event.listen(db.engine, 'before_cursor_execute', lambda *a: n.append(1))
    with app.test_request_context():
        assert scope.can_operate_device(comp.unique_id, user=world.users['outside']) is True
        scope.can_operate_device(comp.unique_id, user=world.users['outside'])
        assert len(n) <= 2                                     # grant 존재 확인 한 번뿐


def test_automation_without_a_person_stays_exempt(world):
    from aot.aot_flask.access import scope
    comp = _paired(world, 'comp', refs={'output_open_id': _restricted_relay(world)})
    assert scope.can_operate_device(comp.unique_id) is True


def test_device_action_output_is_covered_by_its_parent(world):
    from aot.aot_flask.access import scope
    act = _output(world, 'act', parent=world.hidden.unique_id, otype='device_action')
    _grant(world, _group(world, 'g', ['inside']), 'device', world.hidden.unique_id)
    assert scope.can_operate_device(act.unique_id, user=world.users['outside']) is False


def test_duplicate_is_judged_on_the_source(world):
    from aot.services.duplication import clone_output_entry
    relay = _restricted_relay(world)
    comp = _paired(world, 'comp', refs={'output_open_id': relay})
    assert _can(world, 'outside', comp) is False               # 원본을 못 만지면 복제도 못 한다
    assert _can(world, 'inside', comp) is True


# ── 설정 ─────────────────────────────────────────────────────────────────────
class _Field(object):
    def __init__(self, data):
        self.data = data


class _Form(object):
    def __init__(self, output_id):
        self.output_id = _Field(output_id)

    def __getattr__(self, name):          # output_mod 가 읽는 나머지 칸은 비어 있다
        return _Field(None)


def _mod(world, who, comp, key, relay):
    from aot.aot_flask.utils import utils_output
    _ACTING['user'] = world.users[who]
    try:
        form = {'%s_0_%s' % (comp.unique_id, key): '%s,%s' % (relay.unique_id, uuid.uuid4())}
        return utils_output.output_mod(_Form(comp.unique_id), form)
    finally:
        _ACTING['user'] = world.users['inside']


@pytest.mark.parametrize('key', ['output_open_id', 'output_close_id'])
def test_configure_refused_and_nothing_written(world, client, key):
    from aot.aot_flask.access import scope
    from aot.databases.models import OutputChannel
    comp = _paired(world, 'comp')
    relay = _restricted_relay(world)
    before = OutputChannel.query.filter_by(output_id=comp.unique_id).first().custom_options
    messages, _ = _mod(world, 'outside', comp, key, relay)
    assert scope.deny_message() in messages['error']
    world.db.session.expire_all()
    assert OutputChannel.query.filter_by(output_id=comp.unique_id).first().custom_options == before


def test_configure_to_an_open_relay_is_not_refused_by_scope(world, client):
    from aot.aot_flask.access import scope
    comp = _paired(world, 'comp')
    _restricted_relay(world)
    free = _output(world, 'free')
    messages, _ = _mod(world, 'outside', comp, 'output_open_id', free)
    assert scope.deny_message() not in messages['error']


def test_configure_allowed_for_group_member_and_exempt(world, client):
    from aot.aot_flask.access import scope
    comp = _paired(world, 'comp')
    relay = _restricted_relay(world)
    for who in ('inside', 'root'):
        messages, _ = _mod(world, who, comp, 'output_open_id', relay)
        assert scope.deny_message() not in messages['error']


def test_create_with_refs_is_refused_before_saving(world, client):
    from aot.aot_flask.access import scope
    from aot.aot_flask.utils import utils_output
    from aot.databases.models import Output
    relay = _restricted_relay(world)
    count = Output.query.count()
    seen = {}
    real = scope.paired_refs_deny

    def spy(*a, **k):
        seen['r'] = real(*a, **k)
        return seen['r']

    # 만들기 판정은 같은 함수가 맡는다 — 같은 새 옵션으로 직접 확인한다.
    _ACTING['user'] = world.users['outside']
    try:
        assert scope.paired_refs_deny('actuator_paired', [{'output_open_id': relay.unique_id}],
                                      user=world.users['outside']) is True
        assert scope.paired_refs_deny('on_off_gpio', [{'output_open_id': relay.unique_id}],
                                      user=world.users['outside']) is False   # 짝이 아니면 보지 않는다
        assert scope.paired_refs_deny('actuator_paired', [{'output_open_id': 'gone'}],
                                      user=world.users['outside']) is False
        assert scope.paired_refs_deny('actuator_paired', [{'output_open_id': relay.unique_id}],
                                      user=world.users['root']) is False
    finally:
        _ACTING['user'] = world.users['inside']
    assert Output.query.count() == count


def test_ai_output_level_options_never_hold_leg_keys():
    """AI/MCP `modify_output` 은 출력 수준 `custom_options` 만 쓴다(검증도 그 정의 기준).
    밑단 키가 거기 없으면 그 길로는 릴레이를 가리킬 수 없다."""
    from aot.outputs.paired_actuator_common import PAIRED_LEG_KEYS
    from aot.utils.outputs import parse_output_information
    info = parse_output_information()
    for otype in ('actuator_paired', 'actuator_paired_bus'):
        ids = {o.get('id') for o in info[otype].get('custom_options', [])}
        assert not ids & set(PAIRED_LEG_KEYS)


# ── 시설 ────────────────────────────────────────────────────────────────────
@pytest.fixture
def paired_facility(app, client, world, monkeypatch):
    import aot.aot_client as aot_client
    import aot.space.facility_integration as fi
    import aot.space.device_binding as db_mod
    _Daemon.calls = []
    monkeypatch.setattr(aot_client, 'DaemonControl', _Daemon)
    fac = _facility(world)
    relay = _restricted_relay(world)
    comp = _paired(world, 'comp', refs={'output_open_id': relay})
    free = _output(world, 'free')
    monkeypatch.setattr(fi, 'get_facility_integration', lambda f: ({
        'actuators_resolved': [
            {'slot_key': 'c', 'output_uuid': comp.unique_id, 'kind': 'heater', 'output_type': 'actuator_paired'},
            {'slot_key': 'o', 'output_uuid': free.unique_id, 'kind': 'cooler', 'output_type': 'on_off_gpio'}],
        'actuators_slot_map': {'c': comp.unique_id, 'o': free.unique_id},
        'sensors_outdoor': [], 'sensors_resolved': []}, None))
    monkeypatch.setattr(db_mod, 'resolved_refs', lambda f: (None, [
        {'kind': 'heater', 'device_uuid': comp.unique_id},
        {'kind': 'cooler', 'device_uuid': free.unique_id}]))
    return fac, comp


def test_facility_control_refuses_a_composite_over_a_denied_relay(app, client, world, paired_facility):
    from aot.aot_flask.access import scope
    fac, comp = paired_facility
    url = '/api/aot/facility/%s/control' % fac.unique_id
    resp = _post(app, client, world.users['outside'], url, {'slot_key': 'c', 'action': 'off'})
    assert resp.status_code == 403 and resp.get_json()['message'] == scope.deny_message()
    assert not _sent()
    r = _post(app, client, world.users['inside'], url, {'slot_key': 'c', 'action': 'off'})
    assert not (r.status_code == 403 and r.get_json().get('message') == scope.deny_message())


def test_facility_apply_and_estop(app, client, world, paired_facility):
    from aot.aot_flask.access import scope
    fac, comp = paired_facility
    body = {'commands': [{'kind': 'cooler', 'action': 'off'}, {'kind': 'heater', 'action': 'off'}]}
    resp = _post(app, client, world.users['outside'], '/api/geo/facility/%s/apply' % fac.unique_id, body)
    assert resp.status_code == 403 and not _sent()
    stop = _post(app, client, world.users['outside'],
                 '/api/aot/facility/%s/estop' % fac.unique_id, {'confirm': 'STOP'})
    assert stop.status_code != 403


# ── 리뷰 보강: 접미사 순환 · 실제 생성 · 실제 복제 ───────────────────────────
def _set_opts(world, out, opts):
    from aot.databases.models import OutputChannel
    from aot.aot_flask.access import scope
    ch = OutputChannel.query.filter_by(output_id=out.unique_id).first()
    ch.custom_options = json.dumps(opts)
    world.db.session.commit()
    scope._cache().clear()


def test_self_reference_with_suffix_returns_a_normal_verdict(world):
    comp = _paired(world, 'comp')
    _set_opts(world, comp, {'output_open_id': comp.unique_id + '::0,x'})
    assert _can(world, 'outside', comp) is True               # 자기 자신만 가리키면 거부할 릴레이가 없다
    relay = _restricted_relay(world)
    _set_opts(world, comp, {'output_open_id': comp.unique_id + '::0,x',
                            'output_close_id': relay.unique_id})
    assert _can(world, 'outside', comp) is False
    assert _can(world, 'inside', comp) is True


def test_a_b_loop_with_suffix_returns_a_normal_verdict(world):
    relay = _restricted_relay(world)
    a, b = _paired(world, 'a'), _paired(world, 'b', otype='actuator_paired_bus')
    _set_opts(world, a, {'output_open_id': b.unique_id + '::0,x', 'output_close_id': relay.unique_id})
    _set_opts(world, b, {'selector_output_id': {'device_id': a.unique_id + '::1', 'channel_id': ''}})
    for row in (a, b):
        assert _can(world, 'outside', row) is False
        assert _can(world, 'inside', row) is True
        assert _can(world, 'root', row) is True


def test_create_through_output_add_refuses_a_denied_relay_and_leaves_no_rows(world, client, monkeypatch):
    """폼 키는 `<새 출력 uuid>_<채널>_<옵션 id>` 라 새 uuid 를 미리 알 수 없다 — 지금 호출자들은 생성 때 이 참조를
    실을 수 없다(기본값만 본다). 가장 가까운 실제 수준으로, uuid 를 고정해 폼이 참조를 싣는 경우를 시험한다."""
    from aot.aot_flask.access import scope
    from aot.aot_flask.utils import utils_output
    from aot.databases.models import Output, OutputChannel
    relay = _restricted_relay(world)
    new_id = str(uuid.uuid4())
    monkeypatch.setattr(utils_output, 'set_uuid', lambda: new_id)
    form = {'%s_0_output_open_id' % new_id: '%s,%s' % (relay.unique_id, uuid.uuid4())}
    outputs, channels = Output.query.count(), OutputChannel.query.count()

    class _AddForm(object):
        output_type = _Field('actuator_paired,')

    _ACTING['user'] = world.users['outside']
    try:
        messages = utils_output.output_add(_AddForm, form)[0]
    finally:
        _ACTING['user'] = world.users['inside']
    assert scope.deny_message() in messages['error']
    world.db.session.expire_all()
    assert Output.query.count() == outputs and OutputChannel.query.count() == channels
    assert Output.query.filter_by(unique_id=new_id).first() is None


def test_duplicate_of_a_composite_over_a_denied_relay_is_refused_with_no_rows(world, client):
    from aot.aot_flask.access import scope
    from aot.aot_flask.utils import utils_output
    from aot.databases.models import Output, OutputChannel
    comp = _paired(world, 'comp', refs={'output_open_id': _restricted_relay(world)})
    outputs, channels = Output.query.count(), OutputChannel.query.count()
    _ACTING['user'] = world.users['outside']
    try:
        messages, new = utils_output.output_duplicate(_Form(comp.unique_id))
    finally:
        _ACTING['user'] = world.users['inside']
    assert scope.deny_message() in messages['error'] and new is None
    world.db.session.expire_all()
    assert Output.query.count() == outputs and OutputChannel.query.count() == channels
