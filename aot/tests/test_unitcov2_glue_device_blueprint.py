# coding=utf-8
"""device_blueprint — 소속(primary/secondary) 연결·해제, 순환 방지, 옵션 상속 전파.

임시 SQLite 앱의 실제 Input/Output/CustomController/DeviceMember 행으로 확인한다.
청사진이 드라이버를 스캔해 새 항목을 만드는 경로(create_blueprint_members 의 하위 생성)는
input_add/output_add 와 데몬을 끌고 들어오므로 여기서는 다루지 않는다.
"""
import json

import pytest

from aot.config import ProdConfig
from aot.utils import device_blueprint as DB


@pytest.fixture
def app(tmp_path):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = 'sqlite:///%s' % (tmp_path / 'bp.db')
        TESTING = True
        WTF_CSRF_ENABLED = False

    application = create_app(config=_Config)
    with application.app_context():
        db.create_all()
        yield application
        db.session.remove()


def _db():
    from aot.aot_flask.extensions import db
    return db


def _input(name='in', device='DRV_IN', parent=None, options='{}'):
    from aot.databases.models import Input
    row = Input()
    row.name, row.device, row.parent_device_id, row.custom_options = name, device, parent, options
    row.save()
    return row


def _output(name='out', output_type='DRV_OUT', parent=None, options='{}'):
    from aot.databases.models import Output
    row = Output()
    row.name, row.output_type, row.parent_device_id, row.custom_options = name, output_type, parent, options
    row.save()
    return row


def _device(name='dev', module='dev_module', parent=None, options=''):
    from aot.databases.models.controller import CustomController
    row = CustomController()
    row.name, row.device, row.parent_device_id, row.custom_options = name, module, parent, options
    row.save()
    return row


@pytest.fixture
def dev_modules(monkeypatch):
    import aot.utils.functions as fn
    monkeypatch.setattr(fn, 'device_module_names', lambda *a, **k: {'dev_module'})


def _members(device_id):
    from aot.databases.models.device_member import DeviceMember
    return sorted((m.member_type, m.member_id) for m in DeviceMember.query.filter_by(device_id=device_id).all())


# ------------------------------------------------------------ 순수 도우미
def test_module_interface_takes_first_declared_interface_or_empty():
    d = {'MODBUS': {'interfaces': ['TCP', 'RTU']}, 'VIRTUAL': {}, 'ODD': {'interfaces': None}}
    assert DB._module_interface(d, 'MODBUS') == 'TCP'
    assert DB._module_interface(d, 'VIRTUAL') == ''
    assert DB._module_interface(d, 'ODD') == ''
    assert DB._module_interface(d, 'UNKNOWN') == ''


def test_apply_inherited_options_overwrites_only_listed_keys_and_keeps_the_rest():
    child = json.dumps({'ip': '0.0.0.0', 'register': 40001, 'unit': 1})
    out = json.loads(DB._apply_inherited_options(child, {'ip': '10.0.0.5', 'unit': 9, 'other': 1}, ['ip', 'missing']))
    assert out == {'ip': '10.0.0.5', 'register': 40001, 'unit': 1}      # unit 은 목록에 없어 그대로


@pytest.mark.parametrize('bad', [None, '', 'not json', '[1, 2]', '"str"'])
def test_apply_inherited_options_recovers_from_unusable_child_json(bad):
    out = json.loads(DB._apply_inherited_options(bad, {'ip': '1.2.3.4'}, ['ip']))
    assert out == {'ip': '1.2.3.4'}


def test_apply_inherited_options_with_no_keys_returns_existing_options_unchanged():
    assert json.loads(DB._apply_inherited_options('{"a": 1}', {'a': 2}, None)) == {'a': 1}
    assert json.loads(DB._apply_inherited_options('{"a": 1}', {'a': 2}, [])) == {'a': 1}


def test_form_adapter_exposes_only_what_input_add_reads():
    f = DB._FormAdapter('input_type', 'DHT22')
    assert f.input_type.data == 'DHT22' and f.validate() is True and f.errors == {}


def test_default_tab_id_returns_none_when_lookup_fails(monkeypatch):
    def boom(page):
        raise RuntimeError('db')
    monkeypatch.setattr(DB.TabService, 'get_default_tab', staticmethod(boom))
    assert DB._default_tab_id('input') is None
    monkeypatch.setattr(DB.TabService, 'get_default_tab', staticmethod(lambda page: None))
    assert DB._default_tab_id('input') is None
    monkeypatch.setattr(DB.TabService, 'get_default_tab',
                        staticmethod(lambda page: type('T', (), {'unique_id': 'tab-1'})()))
    assert DB._default_tab_id('input') == 'tab-1'


def test_create_blueprint_members_with_empty_blueprint_creates_nothing_and_keeps_error_list(app):
    dev = _device(options='not json')
    err = ['earlier']
    out_err, created = DB.create_blueprint_members(err, dev, None)
    assert out_err is err and err == ['earlier']
    assert created == {'inputs': [], 'outputs': []}
    assert DB.create_blueprint_members([], dev, {'inputs': [], 'outputs': []})[1] == {'inputs': [], 'outputs': []}


# ------------------------------------------------------------ 연결
def test_link_unowned_input_becomes_primary_owned_by_the_device(app):
    dev, inp = _device(), _input()
    assert DB.link_member(dev.unique_id, 'input', inp.unique_id) is None
    assert DB._member_row('input', inp.unique_id).parent_device_id == dev.unique_id
    assert _members(dev.unique_id) == []                               # 참조 행은 만들지 않는다


def test_link_already_owned_input_becomes_secondary_reference(app):
    owner, other, inp = _device('owner'), _device('other'), _input()
    DB.link_member(owner.unique_id, 'input', inp.unique_id)
    assert DB.link_member(other.unique_id, 'input', inp.unique_id) is None
    assert DB._member_row('input', inp.unique_id).parent_device_id == owner.unique_id
    assert _members(other.unique_id) == [('input', inp.unique_id)]
    assert DB.member_devices('input', inp.unique_id) == [owner.unique_id, other.unique_id]   # 소유자 먼저


def test_link_output_follows_the_same_rules_as_input(app):
    a, b, out = _device('a'), _device('b'), _output()
    assert DB.link_member(a.unique_id, 'output', out.unique_id) is None
    assert DB.link_member(b.unique_id, 'output', out.unique_id) is None
    assert _members(b.unique_id) == [('output', out.unique_id)]


def test_link_twice_is_rejected_for_both_primary_and_secondary(app):
    a, b, inp = _device('a'), _device('b'), _input('sensor-x')
    DB.link_member(a.unique_id, 'input', inp.unique_id)
    assert 'already linked' in DB.link_member(a.unique_id, 'input', inp.unique_id)
    DB.link_member(b.unique_id, 'input', inp.unique_id)
    assert 'already linked' in DB.link_member(b.unique_id, 'input', inp.unique_id)
    assert _members(b.unique_id) == [('input', inp.unique_id)]        # 중복 행 없음


def test_link_unknown_member_or_type_is_reported(app):
    dev = _device()
    assert DB.link_member(dev.unique_id, 'input', 'nope').startswith('input not found')
    assert DB.link_member(dev.unique_id, 'camera', 'x').startswith('camera not found')


def test_link_device_is_always_secondary_and_cannot_link_itself(app):
    a, b = _device('a'), _device('b')
    assert DB.link_member(a.unique_id, 'device', a.unique_id) == 'a device cannot be linked to itself'
    assert DB.link_member(a.unique_id, 'device', b.unique_id) is None
    assert DB._member_row('device', b.unique_id).parent_device_id is None   # 소유권은 옮기지 않는다
    assert _members(a.unique_id) == [('device', b.unique_id)]
    assert 'already linked' in DB.link_member(a.unique_id, 'device', b.unique_id)


def test_link_device_rejects_direct_and_indirect_cycles(app):
    a, b, c = _device('a'), _device('b'), _device('c')
    assert DB.link_member(a.unique_id, 'device', b.unique_id) is None      # a ⊃ b
    assert DB.link_member(b.unique_id, 'device', c.unique_id) is None      # b ⊃ c
    assert 'loop' in DB.link_member(b.unique_id, 'device', a.unique_id)    # b ⊃ a 는 고리
    assert 'loop' in DB.link_member(c.unique_id, 'device', a.unique_id)    # c ⊃ a 도 고리 (간접)
    assert DB.link_member(a.unique_id, 'device', c.unique_id) is None      # 다이아몬드(a ⊃ b ⊃ c, a ⊃ c)는 허용


def test_descendants_include_root_primary_children_and_secondary_members_and_survive_cycles(app):
    from aot.databases.models.device_member import DeviceMember
    a, b, c, d = _device('a'), _device('b', parent=None), _device('c'), _device('d')
    b.parent_device_id = a.unique_id
    b.save()
    m = DeviceMember()
    m.device_id, m.member_type, m.member_id = b.unique_id, 'device', c.unique_id
    m.save()
    assert DB._device_descendants(a.unique_id) == {a.unique_id, b.unique_id, c.unique_id}
    assert DB._device_descendants(d.unique_id) == {d.unique_id}
    # 데이터가 이미 고리를 이루고 있어도 무한 재귀하지 않는다
    loop = DeviceMember()
    loop.device_id, loop.member_type, loop.member_id = c.unique_id, 'device', a.unique_id
    loop.save()
    assert DB._device_descendants(a.unique_id) == {a.unique_id, b.unique_id, c.unique_id}


# ------------------------------------------------------------ 해제
def test_unlink_primary_clears_owner_but_keeps_the_row(app):
    dev, inp = _device(), _input()
    DB.link_member(dev.unique_id, 'input', inp.unique_id)
    assert DB.unlink_member(dev.unique_id, 'input', inp.unique_id) is None
    assert DB._member_row('input', inp.unique_id).parent_device_id is None


def test_unlink_secondary_removes_reference_only(app):
    a, b, inp = _device('a'), _device('b'), _input()
    DB.link_member(a.unique_id, 'input', inp.unique_id)
    DB.link_member(b.unique_id, 'input', inp.unique_id)
    assert DB.unlink_member(b.unique_id, 'input', inp.unique_id) is None
    assert _members(b.unique_id) == []
    assert DB._member_row('input', inp.unique_id).parent_device_id == a.unique_id


def test_unlink_from_wrong_device_is_an_error_and_changes_nothing(app):
    a, b, inp = _device('a'), _device('b'), _input('sensor-y')
    DB.link_member(a.unique_id, 'input', inp.unique_id)
    assert DB.unlink_member(b.unique_id, 'input', inp.unique_id) == 'sensor-y is not linked to this device'
    assert DB._member_row('input', inp.unique_id).parent_device_id == a.unique_id
    assert DB.unlink_member(a.unique_id, 'input', 'nope').startswith('input not found')


def test_unlink_device_reference(app):
    a, b = _device('a'), _device('b')
    DB.link_member(a.unique_id, 'device', b.unique_id)
    assert DB.unlink_member(a.unique_id, 'device', b.unique_id) is None
    assert _members(a.unique_id) == []


# ------------------------------------------------------------ 조회
def test_linked_ids_merge_primary_and_secondary(app):
    a, b = _device('a'), _device('b')
    i1, i2, i3 = _input('1'), _input('2'), _input('3')
    DB.link_member(a.unique_id, 'input', i1.unique_id)            # primary
    DB.link_member(b.unique_id, 'input', i2.unique_id)
    DB.link_member(a.unique_id, 'input', i2.unique_id)            # secondary
    assert DB._linked_ids(a.unique_id, 'input') == {i1.unique_id, i2.unique_id}
    assert i3.unique_id not in DB._linked_ids(a.unique_id, 'input')


def test_member_devices_empty_for_unknown_or_unowned_item(app):
    inp = _input()
    assert DB.member_devices('input', inp.unique_id) == []
    assert DB.member_devices('input', 'nope') == []


def test_member_device_map_lists_every_owner_per_item(app):
    a, b = _device('a'), _device('b')
    i1, i2, i3 = _input('1'), _input('2'), _input('3')
    DB.link_member(a.unique_id, 'input', i1.unique_id)
    DB.link_member(b.unique_id, 'input', i1.unique_id)
    DB.link_member(b.unique_id, 'input', i2.unique_id)
    out = _output()
    DB.link_member(a.unique_id, 'output', out.unique_id)
    got = DB.member_device_map('input')
    assert got == {i1.unique_id: [a.unique_id, b.unique_id], i2.unique_id: [b.unique_id]}
    assert i3.unique_id not in got
    assert DB.member_device_map('output') == {out.unique_id: [a.unique_id]}


def test_parent_device_names_only_for_declared_device_modules(app, dev_modules):
    a = _device('온실 A')
    _device('일반 함수', module='plain_function')
    assert DB.parent_device_names() == {a.unique_id: '온실 A'}
    assert DB.parent_device_names(device_names=['plain_function']) != {}
    assert DB.parent_device_names(device_names=[]) == {}


def test_parent_device_names_empty_when_no_device_modules_exist(app, monkeypatch):
    import aot.utils.functions as fn
    monkeypatch.setattr(fn, 'device_module_names', lambda *a, **k: set())
    _device('x')
    assert DB.parent_device_names() == {}


def test_linkable_members_excludes_already_linked_spacers_self_and_cycles(app, dev_modules):
    a, b, c = _device('a'), _device('b'), _device('c')
    DB.link_member(a.unique_id, 'device', b.unique_id)                  # a ⊃ b
    free, linked, spacer = _input('free'), _input('linked'), _input('sp', device='input_spacer')
    DB.link_member(a.unique_id, 'input', linked.unique_id)
    out_free, out_spacer = _output('of'), _output('os', output_type='output_spacer')
    inputs, outputs, devices = DB.linkable_members(a.unique_id)
    assert [i.name for i in inputs] == ['free']
    assert [o.name for o in outputs] == ['of']
    assert [d.name for d in devices] == ['c']                           # b 는 이미 연결, a 는 자기 자신
    # b 쪽에서 보면 a 는 이미 b 를 포함하므로 후보가 아니다(순환)
    _i, _o, devs_for_b = DB.linkable_members(b.unique_id)
    assert [d.name for d in devs_for_b] == ['c']


def test_linkable_members_includes_items_owned_by_other_devices(app, dev_modules):
    a, b = _device('a'), _device('b')
    inp = _input('shared')
    DB.link_member(b.unique_id, 'input', inp.unique_id)
    inputs, _o, _d = DB.linkable_members(a.unique_id)
    assert [i.name for i in inputs] == ['shared']                       # 다대다: 다른 장치 소속이어도 후보


def test_linkable_members_devices_empty_without_device_modules(app, monkeypatch):
    import aot.utils.functions as fn
    monkeypatch.setattr(fn, 'device_module_names', lambda *a, **k: set())
    a = _device('a')
    assert DB.linkable_members(a.unique_id)[2] == []


# ------------------------------------------------------------ 옵션 상속 전파
def test_sync_inherited_options_updates_only_declared_children_and_keys(app):
    parent = _device(options=json.dumps({'ip': '10.0.0.7', 'port': 502, 'secret': 'x'}))
    child_in = _input('c1', device='MODBUS_IN', parent=parent.unique_id,
                      options=json.dumps({'ip': '0.0.0.0', 'port': 1, 'register': 7}))
    other_in = _input('c2', device='OTHER_IN', parent=parent.unique_id, options=json.dumps({'ip': 'keep'}))
    child_out = _output('o1', output_type='MODBUS_OUT', parent=parent.unique_id, options=json.dumps({'ip': 'old'}))
    stranger = _input('c3', device='MODBUS_IN', parent=None, options=json.dumps({'ip': 'mine'}))
    blueprint = {'inputs': [{'device': 'MODBUS_IN', 'inherit_options': ['ip', 'port']},
                            {'device': 'OTHER_IN'}],                    # 상속 선언 없음
                 'outputs': [{'device': 'MODBUS_OUT', 'inherit_options': ['ip']}]}
    DB.sync_inherited_options(parent, blueprint)
    from aot.databases.models import Input, Output
    assert json.loads(_db().session.get(Input, child_in.id).custom_options) == {'ip': '10.0.0.7', 'port': 502, 'register': 7}
    assert json.loads(_db().session.get(Input, other_in.id).custom_options) == {'ip': 'keep'}
    assert json.loads(_db().session.get(Output, child_out.id).custom_options) == {'ip': '10.0.0.7'}
    assert json.loads(_db().session.get(Input, stranger.id).custom_options) == {'ip': 'mine'}


def test_sync_inherited_options_tolerates_bad_parent_options_and_empty_blueprint(app):
    parent = _device(options='broken json')
    child = _input('c', device='MODBUS_IN', parent=parent.unique_id, options=json.dumps({'ip': 'keep'}))
    DB.sync_inherited_options(parent, {'inputs': [{'device': 'MODBUS_IN', 'inherit_options': ['ip']}]})
    from aot.databases.models import Input
    assert json.loads(_db().session.get(Input, child.id).custom_options) == {'ip': 'keep'}     # 부모 값이 없으면 덮지 않는다
    DB.sync_inherited_options(parent, None)
    DB.sync_inherited_options(parent, {})


# ------------------------------------------------------------ 활성화 연동
def test_cascade_passes_each_owned_input_id_and_collects_warnings_only(app, monkeypatch):
    import aot.aot_flask.utils.utils_input as ui
    dev = _device()
    ok, bad = _input('ok', parent=dev.unique_id), _input('bad', parent=dev.unique_id)
    secondary = _input('ref')                                           # 소유가 아니면 대상 아님
    other = _device('other')
    DB.link_member(other.unique_id, 'input', secondary.unique_id)
    seen = []

    def fake_activate(form):
        seen.append(form.input_id.data)
        return {'error': ['no period set']} if form.input_id.data == bad.unique_id else {'error': []}
    monkeypatch.setattr(ui, 'input_activate', fake_activate)
    msgs = {'success': []}
    out = DB.cascade_activate_inputs(dev, msgs)
    assert out is msgs and sorted(seen) == sorted([ok.unique_id, bad.unique_id])
    assert msgs['warning'] == ['bad: no period set']
    assert 'error' not in msgs                                          # 장치 자신의 활성화를 막지 않는다


def test_cascade_deactivate_uses_the_deactivate_function_and_tolerates_none_result(app, monkeypatch):
    import aot.aot_flask.utils.utils_input as ui
    dev = _device()
    inp = _input('x', parent=dev.unique_id)
    seen = []
    monkeypatch.setattr(ui, 'input_deactivate', lambda form: seen.append(form.input_id.data))   # None 반환
    monkeypatch.setattr(ui, 'input_activate', lambda form: pytest.fail('wrong function'))
    msgs = DB.cascade_deactivate_inputs(dev, {})
    assert seen == [inp.unique_id] and msgs == {'warning': []}
