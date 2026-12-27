# coding=utf-8
"""장치마다 그룹 지정(`device` 부여) — 탭 판정을 **좁히기만** 한다.

네 경우(그룹 안·밖·면제·부여 없음)와 장치 부여 × 탭 부여 조합, 그리고 장치를 판정하는
모든 입구(페이지·화면·연결·AI 도구·레코드)가 같은 답을 내는지 본다.
"""
import uuid

import pytest

from aot.tests.test_device_page_group_hide import (  # noqa: F401  (픽스처 재사용)
    MODULE, World, _ACTING, _get, _post, app, client, logged_in)


def _grant(w, group, rtype, ruuid):
    from aot.databases.models.user_group import GroupGrant, LEVEL_OPERATE
    w.db.session.add(GroupGrant(group_uuid=group.unique_id, resource_type=rtype,
                                resource_uuid=ruuid, level=LEVEL_OPERATE))
    w.db.session.commit()


def _group(w, name, members=()):
    from aot.databases.models.user_group import UserGroup, UserGroupMember
    g = UserGroup(name=name)
    w.db.session.add(g)
    w.db.session.flush()
    for m in members:
        w.db.session.add(UserGroupMember(group_uuid=g.unique_id,
                                         user_uuid=w.users[m].unique_id))
    w.db.session.commit()
    return g


def _can(w, who, device):
    from aot.aot_flask.access import scope
    return scope.can_operate_device(device.unique_id, user=w.users[who])


@pytest.fixture
def world(app):
    """탭 둘(부여 없음) + 장치 둘. 부여는 테스트가 붙인다."""
    return World(with_grants=False)


# ── scope 판정 ───────────────────────────────────────────────────────────
@pytest.mark.parametrize('who, expected', [('inside', True), ('outside', False), ('root', True)])
def test_device_grant_alone(world, who, expected):
    g = _group(world, 'g1', ['inside'])
    _grant(world, g, 'device', world.hidden.unique_id)
    assert _can(world, who, world.hidden) is expected
    # 다른 장치는 그대로 열려 있다.
    assert _can(world, who, world.open) is True


def test_no_grants_anywhere_is_open(world):
    for who in ('inside', 'outside', 'root'):
        assert _can(world, who, world.hidden)


@pytest.mark.parametrize('tab_members, dev_members, expected', [
    (['inside', 'outside'], ['inside'], {'inside': True, 'outside': False}),
    (['inside'], ['inside', 'outside'], {'inside': True, 'outside': False}),   # 장치 부여가 탭을 못 연다
    (['inside'], ['inside'], {'inside': True, 'outside': False}),
    (['outside'], ['inside'], {'inside': False, 'outside': False}),            # 서로 겹치지 않으면 둘 다 못 한다
])
def test_device_grant_and_tab_grant_must_both_pass(world, tab_members, dev_members, expected):
    _grant(world, _group(world, 'gt', tab_members), 'tab', world.tab_a.unique_id)
    _grant(world, _group(world, 'gd', dev_members), 'device', world.hidden.unique_id)
    for who, ok in expected.items():
        assert _can(world, who, world.hidden) is ok
    assert _can(world, 'root', world.hidden) is True


def test_tabless_device_with_a_device_grant_is_judged(world):
    from aot.aot_flask.access import scope
    world.hidden.tab_id = None
    world.db.session.commit()
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    assert scope.is_scoped_device(world.hidden.unique_id)
    assert _can(world, 'outside', world.hidden) is False
    assert _can(world, 'inside', world.hidden) is True
    assert scope.can_operate_uuid(world.hidden.unique_id, user=world.users['outside']) is False


def test_every_judging_entrance_agrees(world):
    from aot.aot_flask.access import scope
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    uid = world.hidden.unique_id
    for who, ok in (('inside', True), ('outside', False), ('root', True)):
        u = world.users[who]
        assert scope.can_operate_uuid(uid, user=u) is ok
        assert scope.can_operate_record('CustomController', uid, user=u) is ok
        assert scope.can_operate_record('Output', uid, user=u) is ok
        # 인자 깊숙이 든 장치 uuid 도 판정한다(읽기 도구는 보지 않는다).
        args = {'items': [{'nested': {'ref': uid}}]}
        allowed, denied = scope.can_operate_tool_call(
            't', args, user=u, write_tools=frozenset({'t'}))
        assert allowed is ok and (denied is None) is ok
        assert scope.can_operate_tool_call('t', args, user=u, write_tools=frozenset())[0] is True
    assert ('device', uid) in scope.resources_of_uuid(uid)


def test_denied_resource_uuids_lists_device_grants(world):
    from aot.aot_flask.access import scope
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    assert scope.denied_resource_uuids('device', user=world.users['outside']) == {world.hidden.unique_id}
    assert scope.denied_resource_uuids('device', user=world.users['inside']) == frozenset()


# ── 화면 입구 ────────────────────────────────────────────────────────────
def test_page_and_routes_follow_the_device_grant(app, client, world):
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    text = _get(app, client, world.users['outside'], '/device').get_data(as_text=True)
    assert 'gs-id="%s"' % world.hidden.unique_id not in text
    assert 'gs-id="%s"' % world.open.unique_id in text
    assert _get(app, client, world.users['outside'],
                '/device/%s/summary' % world.hidden.unique_id).status_code == 404
    assert _get(app, client, world.users['inside'],
                '/device/%s/summary' % world.hidden.unique_id).status_code == 200
    # 장치 화면(패널) 읽기
    for path in ('panels', 'capabilities'):
        url = '/api/device/%s/%s' % (world.hidden.unique_id, path)
        assert _get(app, client, world.users['outside'], url).status_code == 404
        assert _get(app, client, world.users['inside'], url).status_code != 404
    # 연결·해제·접속정보
    assert _post(app, client, world.users['outside'],
                 '/device/%s/link' % world.hidden.unique_id,
                 {'type': 'device', 'id': world.open.unique_id}).status_code == 403
    assert _post(app, client, world.users['outside'],
                 '/device/%s/expose' % world.hidden.unique_id, {}).status_code == 403
    assert _post(app, client, world.users['outside'],
                 '/device/%s/convert/apply' % world.hidden.unique_id, {}).status_code == 403


# ── 부여 API ─────────────────────────────────────────────────────────────
def test_grant_api_accepts_only_real_devices(app, client, world, monkeypatch):
    from aot.aot_flask import routes_access as ra
    from aot.databases.models import CustomController, Input
    monkeypatch.setattr(ra, '_admin_only', lambda: True)
    g = _group(world, 'g1', ['inside'])
    plain = CustomController(unique_id=str(uuid.uuid4()), name='plain', device='not_a_device_module')
    inp = Input(unique_id=str(uuid.uuid4()), name='in')
    world.db.session.add_all([plain, inp])
    world.db.session.commit()
    assert ra.save_grants('device', world.hidden.unique_id, [g.unique_id]) is None
    for other in (plain.unique_id, inp.unique_id, str(uuid.uuid4())):
        assert ra.save_grants('device', other, [g.unique_id]) == 'Not found'
    # 비우면 전원 공개로 돌아간다.
    assert ra.save_grants('device', world.hidden.unique_id, []) is None
    assert _can(world, 'outside', world.hidden) is True


def test_non_admin_cannot_read_or_change_device_grants(app, client, world, monkeypatch):
    from aot.aot_flask import routes_access as ra
    monkeypatch.setattr(ra, '_admin_only', lambda: False)
    g = _group(world, 'g1', ['inside'])
    url = '/api/scope/grants/device/%s' % world.hidden.unique_id
    assert client.get(url).status_code == 403
    assert client.post(url, json={'groups': [g.unique_id]}).status_code == 403
    assert _can(world, 'outside', world.hidden) is True


def test_grant_impact_exact_counts(world):
    from aot.aot_flask.access import scope
    g1 = _group(world, 'g1', ['inside'])
    out = scope.grant_impact('device', world.hidden.unique_id, [g1.unique_id])
    # 조작 가능한 사람: inside, outside(편집자) + root(면제) = 3. g1 만 부여하면 inside + root = 2.
    assert (out['before'], out['after'], out['losing']) == (3, 2, 1)
    assert out['losing_names'] == ['outside']
    assert out['locks_out_everyone'] is False
    # 비우면 전원 공개로 돌아간다.
    out = scope.grant_impact('device', world.hidden.unique_id, [])
    assert (out['before'], out['after'], out['losing']) == (3, 3, 0)


def test_grant_impact_ignores_people_the_tab_already_blocks(world):
    from aot.aot_flask.access import scope
    gt = _group(world, 'gt', ['inside'])
    gd = _group(world, 'gd', ['inside', 'outside'])
    _grant(world, gt, 'tab', world.tab_a.unique_id)
    out = scope.grant_impact('device', world.hidden.unique_id, [gd.unique_id])
    # 탭이 이미 outside 를 막고 있다: 지금 조작 가능 = inside + root = 2, 부여 뒤에도 2.
    assert (out['before'], out['after'], out['losing']) == (2, 2, 0)


# ── 우회로 ────────────────────────────────────────────────────────────────
def test_id_suffix_cannot_skip_the_check(app, client, world):
    """`<uuid>::x` 꼴로 보내면 처리기는 접미사를 떼어 쓴다 — 판정도 같은 id 로 해야 한다."""
    from aot.aot_flask.access import scope
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    ref = world.hidden.unique_id + '::ch1'
    u = world.users['outside']
    assert scope.can_operate_device(ref, user=u) is False
    assert scope.can_operate_uuid(ref, user=u) is False
    assert scope.can_operate_record('Output', ref, user=u) is False
    assert scope.can_operate_device(ref, user=world.users['inside']) is True
    resp = _post(app, client, u, '/api/device/%s/connection' % ref, {'values': {}})
    assert resp.status_code == 403


def test_tab_delete_and_duplicate_refuse_when_a_member_is_restricted(client, world):
    from aot.databases.models import CustomController, Tab
    from aot.services.tab_service import TabService
    from aot.aot_flask.access import scope  # noqa: F401
    import aot.aot_flask.access.scope as sc
    g_in = _group(world, 'gin', ['outside'])            # 탭은 outside 에게 열림
    _grant(world, g_in, 'tab', world.tab_a.unique_id)
    _grant(world, _group(world, 'gdev', ['inside']), 'device', world.hidden.unique_id)
    before_devs = CustomController.query.count()
    before_tabs = Tab.query.count()
    _ACTING['user'] = world.users['outside']
    try:
        assert sc.can_operate('tab', world.tab_a.unique_id, user=world.users['outside']) is True
        assert TabService._first_denied_member(world.tab_a.unique_id) == world.hidden.unique_id
        res = TabService.delete_tab(world.tab_a.unique_id)
        assert res['success'] is False
        assert TabService.duplicate_tab(world.tab_a.unique_id) is None
    finally:
        _ACTING.pop('user', None)
    # 아무것도 지워지거나 복제되지 않았다.
    assert CustomController.query.count() == before_devs
    assert Tab.query.count() == before_tabs
    assert CustomController.query.filter_by(unique_id=world.hidden.unique_id).first() is not None


def test_custom_command_checks_scope_and_declared_buttons(client, world, monkeypatch):
    from werkzeug.datastructures import MultiDict
    from aot.aot_flask.utils import utils_general as ug
    sent = []

    class _Ctl:
        def module_function(self, *a, **k):
            sent.append(a)
            return 0, 'ok'

    monkeypatch.setattr(ug, 'DaemonControl', lambda *a, **k: _Ctl())
    world.hidden.is_activated = True
    world.db.session.commit()
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    info = {MODULE: {'custom_commands': [{'id': 'go', 'type': 'button'}]}}
    form = MultiDict([('custom_button_go', '1')])

    _ACTING['user'] = world.users['outside']
    try:
        msg = ug.custom_command('Function_Custom', info, world.hidden.unique_id, form)
        assert msg['error'] and not sent                       # 스코프 밖 — 데몬까지 가지 않는다
    finally:
        _ACTING['user'] = world.users['inside']
    try:
        bad = ug.custom_command('Function_Custom', info, world.hidden.unique_id,
                                MultiDict([('custom_button_undeclared', '1')]))
        assert bad['error'] and not sent                       # 선언하지 않은 버튼
        ok = ug.custom_command('Function_Custom', info, world.hidden.unique_id, form)
        assert ok['success'] and len(sent) == 1
    finally:
        _ACTING.pop('user', None)


def test_function_options_hides_a_restricted_device_module(app, client, world):
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    url = '/function?function_type=options&function_id=%s' % world.hidden.unique_id
    resp = _get(app, client, world.users['outside'], url)
    assert resp.status_code == 302                              # 없는 항목과 같은 답
    assert resp.headers['Location'].endswith('/function')
    # 그룹 안 사람은 게이트를 지나 페이지 렌더까지 간다(이 시험 환경은 모듈 정보가 없어 렌더에서
    # 예외가 나므로, 예외 또는 비리다이렉트면 게이트를 통과한 것이다).
    try:
        inside = _get(app, client, world.users['inside'], url)
        passed = inside.status_code != 302
    except AttributeError:
        passed = True
    assert passed


# ── 삭제·복제 ────────────────────────────────────────────────────────────
def test_delete_removes_device_grants(world):
    from aot.aot_flask.utils import utils_general
    from aot.databases.models import CustomController
    from aot.databases.models.user_group import GroupGrant
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    _grant(world, _group(world, 'g2', ['inside']), 'tab', world.tab_a.unique_id)
    assert utils_general.delete_entry_with_id(CustomController, world.hidden.unique_id,
                                              flash_message=False) in (0, 1)
    # 스코프 밖 사용자 요청이 아니므로(요청 컨텍스트 없음 = 시스템) 지워진다.
    assert GroupGrant.query.filter_by(resource_type='device').count() == 0
    assert GroupGrant.query.filter_by(resource_type='tab').count() == 1


def test_duplicate_copies_device_grants(world):
    from aot.databases.models.user_group import GroupGrant
    from aot.services.duplication import clone_function_entry
    g = _group(world, 'g1', ['inside'])
    _grant(world, g, 'device', world.hidden.unique_id)
    clone, _maps = clone_function_entry(world.hidden, name='copy')
    assert clone is not None and clone.unique_id != world.hidden.unique_id
    rows = GroupGrant.query.filter_by(resource_type='device',
                                      resource_uuid=clone.unique_id).all()
    assert [r.group_uuid for r in rows] == [g.unique_id]
    assert _can(world, 'outside', clone) is False


def test_device_page_renders_the_group_section(app, client, world):
    text = _get(app, client, world.users['root'], '/device').get_data(as_text=True)
    assert 'id="device_settings_modal_scope"' in text
    assert 'id="deviceScopeGroups"' in text


def test_duplicate_failure_leaves_no_open_copy(world, monkeypatch):
    """부여 복사가 실패하면 사본 행도 남지 않는다(열린 채 남는 사본이 없다)."""
    from aot.databases.models import CustomController
    from aot.services import duplication
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    before = CustomController.query.count()

    def boom(old_id, new_id):
        raise RuntimeError('grant copy failed')

    monkeypatch.setattr(duplication, '_copy_device_grants', boom)
    with pytest.raises(RuntimeError):
        duplication.clone_function_entry(world.hidden, name='copy')
    assert CustomController.query.count() == before


def test_duplicate_row_and_grants_share_one_commit(world, monkeypatch):
    """사본 행이 커밋되는 시점에 부여 행이 이미 같은 트랜잭션에 있다."""
    from aot.aot_flask.extensions import db
    from aot.databases.models.user_group import GroupGrant
    from aot.services import duplication
    _grant(world, _group(world, 'g1', ['inside']), 'device', world.hidden.unique_id)
    seen = []
    real_commit = db.session.commit

    def spy():
        seen.append(sorted((o.resource_type, o.resource_uuid) for o in db.session.new
                           if isinstance(o, GroupGrant)))
        return real_commit()

    monkeypatch.setattr(db.session, 'commit', spy)
    clone, _ = duplication.clone_function_entry(world.hidden, name='copy')
    assert seen[0] == [('device', clone.unique_id)]
