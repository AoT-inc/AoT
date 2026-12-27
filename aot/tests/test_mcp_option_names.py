# coding=utf-8
"""MCP 쓰기 도구가 선택형 옵션에 온 **이름**을 설정 화면이 저장하는 값으로 바꾼다.

2026-12-25 가이드 시험: 통합환경제어의 연동 시설, 타이머 위젯의 출력에 이름을 주면 글자
그대로 저장하고 성공으로 답했다 — 화면은 연결이 없는 것으로, 실행은 멈춘 채였다.
모르는 이름·여럿인 이름은 아무것도 바꾸지 않고 거절한다.
"""
import json

import pytest

from aot.config import ProdConfig


@pytest.fixture(scope='module')
def app(tmp_path_factory):
    from aot.aot_flask.app import create_app

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path_factory.mktemp('names') / 'names.db'}"
        TESTING = True

    return create_app(config=_Config)


@pytest.fixture
def db(app, monkeypatch):
    import aot.aot_client as aot_client
    from aot.aot_flask.extensions import db as _db

    class _Rec:
        def __getattr__(self, name):
            return lambda *a, **kw: (0, 'ok')
    monkeypatch.setattr(aot_client, 'DaemonControl', lambda *a, **kw: _Rec())
    with app.test_request_context():
        _db.create_all()
        yield _db
        _db.session.rollback()
        for table in reversed(_db.metadata.sorted_tables):
            _db.session.execute(table.delete())
        _db.session.commit()
        _db.session.remove()


def _S():
    from aot.tools.aot_data_tool_service import AoTDataToolService
    return AoTDataToolService


def _add(db, *rows):
    db.session.add_all(rows)
    db.session.commit()


def _output(db, name, channels=('',), kind='virtual_on_off_single'):
    from aot.databases import set_uuid
    from aot.databases.models import DeviceMeasurements, Output, OutputChannel
    oid = set_uuid()
    chans = []
    _add(db, Output(unique_id=oid, name=name, output_type=kind))
    for n, label in enumerate(channels):
        cid, mid = set_uuid(), set_uuid()
        _add(db, OutputChannel(unique_id=cid, output_id=oid, channel=n, name=label),
             DeviceMeasurements(unique_id=mid, device_id=oid, channel=n,
                                measurement='duration_time', unit='s'))
        chans.append((cid, mid))
    return oid, chans


def _sensor(db, name, measures):
    from aot.databases import set_uuid
    from aot.databases.models import DeviceMeasurements, Input
    iid, out = set_uuid(), {}
    _add(db, Input(unique_id=iid, name=name, device='RPiCPULoad'))
    for n, (measurement, unit) in enumerate(measures):
        out[measurement] = set_uuid()
        _add(db, DeviceMeasurements(unique_id=out[measurement], device_id=iid, channel=n,
                                    measurement=measurement, unit=unit, is_enabled=True))
    return iid, out


def _facility(db, name, bays=1):
    from aot.databases import set_uuid
    from aot.databases.models import GeoFacility
    fid, shape = set_uuid(), set_uuid()
    _add(db, GeoFacility(unique_id=fid, shape_uuid=shape, geo_id='m', name=name, bay_count=bays,
                         geometry_3d={'span_width_m': 8, 'length_m': 20}))
    return fid, shape


def _function(db, device, name='제어', **options):
    from aot.databases import set_uuid
    from aot.databases.models import CustomController
    uid = set_uuid()
    _add(db, CustomController(unique_id=uid, name=name, device=device,
                              is_activated=False, custom_options=json.dumps(options)))
    return uid


def _dash(db):
    from aot.databases import set_uuid
    from aot.databases.models import Dashboard
    uid = set_uuid()
    _add(db, Dashboard(unique_id=uid, name='홈'))
    return uid


def _widget(db, graph_type, name='옛 이름', **options):
    from aot.databases import set_uuid
    from aot.databases.models import Widget
    uid = set_uuid()
    _add(db, Widget(unique_id=uid, tab_id=_dash(db), graph_type=graph_type, name=name,
                    width=6, height=6, position_x=0, position_y=0,
                    custom_options=json.dumps(options)))
    return uid


def _stored(db, model, uid):
    """커밋된 값만 읽는다 — 세션에 남은 변경은 다음 커밋이 저장하므로 그것까지 드러낸다."""
    import aot.databases.models as M
    db.session.commit()
    db.session.expire_all()
    row = getattr(M, model).query.filter_by(unique_id=uid).first()
    return row, json.loads(row.custom_options or '{}')


# ── 보고된 세 경우 ───────────────────────────────────────────────────────────

def test_연동_시설을_이름으로_주면_시설_id_를_저장한다(db):
    fid, _ = _facility(db, '1동 온실')
    fn = _function(db, 'env_coordinator')
    out = _S().modify_function_options(fn, {'geo_facility_id': '1동 온실'})
    assert out.get('status') == 'modified', out
    assert _stored(db, 'CustomController', fn)[1]['geo_facility_id'] == fid


def test_타이머_위젯의_출력을_이름으로_주면_장치와_채널_id_를_저장한다(db):
    oid, [(cid, _)] = _output(db, '연습용 펌프')
    made = _S().create_widget(tab_id=_dash(db), widget_type='AoT_timer',
                              options={'output': '연습용 펌프'})
    assert made.get('status') == 'success', made
    assert _stored(db, 'Widget', made['widget_id'])[1]['output'] == '%s,%s' % (oid, cid)

    oid2, [(cid2, _)] = _output(db, '새 펌프')
    out = _S().modify_widget(widget_id=made['widget_id'], options={'output': '새 펌프'})
    assert out.get('status') == 'success', out
    assert _stored(db, 'Widget', made['widget_id'])[1]['output'] == '%s,%s' % (oid2, cid2)


@pytest.mark.parametrize('bad', [
    {'options': {'no_such_option': 1}},
    {'options': {'output': '없는 펌프'}},
    {'height': 'tall'},
    {'tab_id': 'no-such-tab'},
])
def test_위젯_수정은_하나라도_거절되면_아무것도_바꾸지_않는다(db, bad):
    w = _widget(db, 'AoT_timer', output='')
    out = _S().modify_widget(widget_id=w, name='새 이름', width=9, **bad)
    assert out['status'] == 'error', out
    row, opts = _stored(db, 'Widget', w)
    assert (row.name, row.width, opts) == ('옛 이름', 6, {'output': ''})


# ── 거절: 모르는 이름·여럿인 이름 ────────────────────────────────────────────

def test_모르는_시설_이름은_거절하고_저장하지_않는다(db):
    _facility(db, '1동 온실')
    fn = _function(db, 'env_coordinator')
    out = _S().modify_function_options(fn, {'geo_facility_id': '9동 온실'})
    assert '9동 온실' in out['error'] and '1동 온실' in out['error'], out
    assert _stored(db, 'CustomController', fn)[1] == {}


def test_같은_이름이_둘이면_거절한다(db):
    _facility(db, '온실')
    _facility(db, '온실')
    fn = _function(db, 'env_coordinator')
    out = _S().modify_function_options(fn, {'geo_facility_id': '온실'})
    assert 'more than one' in out['error'], out
    assert _stored(db, 'CustomController', fn)[1] == {}


def test_채널이_여럿인_출력은_채널까지_말해야_한다(db):
    oid, chans = _output(db, '밸브', ('동쪽', '서쪽'))
    w = _widget(db, 'AoT_timer')
    out = _S().modify_widget(widget_id=w, options={'output': '밸브'})
    assert out['status'] == 'error' and '동쪽' in out['message'] and '서쪽' in out['message'], out
    for said in ('밸브 서쪽', '밸브 / 서쪽', '서쪽', '밸브 CH1', '%s,서쪽' % oid):
        out = _S().modify_widget(widget_id=w, options={'output': said})
        assert out['status'] == 'success', (said, out)
        assert _stored(db, 'Widget', w)[1]['output'] == '%s,%s' % (oid, chans[1][0]), said


def test_승인을_묻기_전에_거절한다(db):
    from aot.tools.tool_execution import _pre_gate_validation as check
    fn = _function(db, 'env_coordinator')
    w = _widget(db, 'AoT_timer')
    for tool, args in (
            ('modify_function_options', {'function_id': fn, 'params': {'geo_facility_id': '없음'}}),
            ('create_function', {'function_type': 'env_coordinator', 'name': 'x',
                                 'params': {'geo_facility_id': '없음'}}),
            ('modify_widget', {'widget_id': w, 'options': {'output': '없음'}}),
            ('create_widget', {'tab_id': 't', 'widget_type': 'AoT_timer',
                               'options': {'output': '없음'}})):
        out = check(tool, args)
        assert out and out['reason_code'] == 'invalid_arguments' and '없음' in out['message'], (tool, out)


# ── 저장된 값(id)은 그대로 받는다 ────────────────────────────────────────────

def test_id_로_준_값은_그대로_저장한다(db):
    fid, shape = _facility(db, '1동 온실')
    oid, [(cid, _)] = _output(db, '펌프')
    fn, w = _function(db, 'env_coordinator'), _widget(db, 'AoT_timer')
    for given in (fid, shape):          # 도형 id 는 폼이 저장하는 시설 id 로 바꾼다
        assert 'error' not in _S().modify_function_options(fn, {'geo_facility_id': given})
        assert _stored(db, 'CustomController', fn)[1]['geo_facility_id'] == fid
    pair = '%s,%s' % (oid, cid)
    assert _S().modify_widget(widget_id=w, options={'output': pair})['status'] == 'success'
    assert _stored(db, 'Widget', w)[1]['output'] == pair
    # 비우기도 된다
    assert 'error' not in _S().modify_function_options(fn, {'geo_facility_id': ''})
    assert _stored(db, 'CustomController', fn)[1]['geo_facility_id'] == ''


# ── 같은 구멍이 있던 다른 선택형 옵션 ────────────────────────────────────────

def test_측정값과_출력을_이름으로_준다(db):
    iid, m = _sensor(db, '온습도 7', [('temperature', 'C'), ('humidity', 'percent')])
    oid, [(cid, mid)] = _output(db, '환풍기')
    out = _S().create_function_tool(
        function_type='bang_bang_on_off', name='환기',
        params={'measurement': '온습도 7 temperature', 'output_raise': '환풍기'})
    assert out.get('status') == 'created', out
    opts = _stored(db, 'CustomController', out['function_id'])[1]
    assert opts['measurement'] == '%s,%s' % (iid, m['temperature'])
    assert opts['output_raise'] == '%s,%s,%s' % (oid, mid, cid)
    out = _S().modify_function_options(out['function_id'], {'measurement': '온습도 7'})
    assert 'more than one' in out['error'], out


def test_만들기는_모르는_이름이면_행을_남기지_않는다(db):
    from aot.databases.models import CustomController, Input, Output, Widget
    dash = _dash(db)
    assert 'error' in _S().create_function_tool(
        function_type='bang_bang_on_off', name='x', params={'measurement': '없는 센서'})
    assert _S().create_widget(tab_id=dash, widget_type='AoT_timer',
                              options={'output': '없는 펌프'})['status'] == 'error'
    assert 'error' in _S().create_output(output_type='virtual_on_off_single', name='x',
                                         params={'no_such': 1})
    assert 'error' in _S().create_input(input_type='RPiCPULoad', name='x', params={'no_such': 1})
    for model in (CustomController, Input, Output, Widget):
        assert model.query.count() == 0, model


def test_그래프_위젯의_여러_측정값(db):
    iid, m = _sensor(db, '온습도 7', [('temperature', 'C'), ('humidity', 'percent')])
    w = _widget(db, 'AoT_graph')
    out = _S().modify_widget(widget_id=w, options={
        'measurements_input': ['온습도 7 temperature', '%s,%s' % (iid, m['humidity'])]})
    assert out['status'] == 'success', out
    assert _stored(db, 'Widget', w)[1]['measurements_input'] == [
        '%s,%s' % (iid, m['temperature']), '%s,%s' % (iid, m['humidity'])]
    out = _S().modify_widget(widget_id=w, options={'measurements_input': ['없음']})
    assert out['status'] == 'error', out


def test_지도_위젯의_지도와_장치(db):
    from aot.databases import set_uuid
    from aot.databases.models import GeoMap
    gid = set_uuid()
    _add(db, GeoMap(unique_id=gid, name='김제'))
    oid, _ = _output(db, '밸브', ('동쪽', '서쪽'))
    w = _widget(db, 'AoT_map')
    out = _S().modify_widget(widget_id=w, options={
        'map_uuid': '김제', 'device_selection_output': ['밸브 동쪽', '밸브 서쪽']})
    assert out['status'] == 'success', out
    opts = _stored(db, 'Widget', w)[1]
    assert opts['map_uuid'] == gid
    assert opts['device_selection_output'] == [oid, oid + '::1']


def test_함수를_고르는_위젯은_그_종류만_찾는다(db):
    fn = _function(db, 'env_coordinator', name='1동')
    _function(db, 'bang_bang', name='1동')
    w = _widget(db, 'AoT_facility')
    from aot.widgets.AoT_facility import WIDGET_INFORMATION as info
    key = next(o['id'] for o in info['custom_options'] if o.get('type') == 'select_device')
    out = _S().modify_widget(widget_id=w, options={key: '1동'})
    assert out['status'] == 'success', out
    assert _stored(db, 'Widget', w)[1][key] == fn


def test_위젯의_고정_선택지는_목록_밖을_거절한다(db):
    w = _widget(db, 'AoT_advice')
    assert _S().modify_widget(widget_id=w, options={'advice_scope': 'zone'})['status'] == 'success'
    out = _S().modify_widget(widget_id=w, options={'advice_scope': 'galaxy'})
    assert out['status'] == 'error' and 'must be one of' in out['message'], out


def test_구역은_연동_시설의_구역_이름으로(db):
    from aot.databases.models import GeoFacility
    from aot.space.facility_bays import compute_bay_slices, spec_from_row
    fid, _ = _facility(db, '1동 온실')
    fac = GeoFacility.query.filter_by(unique_id=fid).first()
    bay = compute_bay_slices(spec_from_row(fac))[0]
    fn = _function(db, 'env_coordinator')
    out = _S().modify_function_options(
        fn, {'bay_scope': bay['name'], 'geo_facility_id': '1동 온실'})
    assert 'error' not in out, out
    assert _stored(db, 'CustomController', fn)[1]['bay_scope'] == bay['id']
    assert 'error' in _S().modify_function_options(fn, {'bay_scope': '없는 구역'})


def test_제외_장치와_사전_출력(db):
    from aot.databases.models import Input
    a, _ = _output(db, '펌프 가')
    b, [(cid, _)] = _output(db, '펌프 나')
    fn = _function(db, 'env_coordinator')
    assert 'error' not in _S().modify_function_options(
        fn, {'disabled_actuators': '펌프 가, %s' % b})
    assert _stored(db, 'CustomController', fn)[1]['disabled_actuators'] == '%s,%s' % (a, b)
    assert 'error' in _S().modify_function_options(fn, {'disabled_actuators': '없는 펌프'})

    from aot.databases import set_uuid
    iid = set_uuid()
    types = _S()._input_types()
    kind = next(t for t, v in sorted(types.items()) if 'pre_output' in (v.get('options_enabled') or ()))
    _add(db, Input(unique_id=iid, name='센서', device=kind))
    assert 'error' not in _S().modify_input(iid, params={'pre_output_id': '펌프 나'})
    assert Input.query.filter_by(unique_id=iid).first().pre_output_id == '%s,%s' % (b, cid)
    assert 'error' in _S().modify_input(iid, params={'pre_output_id': '없는 펌프'})


def test_사용자가_등록한_다른_이름도_통한다(db):
    from aot.databases.models import TargetAlias
    from aot.tools.name_key import name_key
    oid, [(cid, _)] = _output(db, '펌프 1호')
    _add(db, TargetAlias(alias='큰 펌프', alias_key=name_key('큰 펌프'),
                         target_kind='output', target_id=oid))
    w = _widget(db, 'AoT_timer')
    assert _S().modify_widget(widget_id=w, options={'output': '큰펌프'})['status'] == 'success'
    assert _stored(db, 'Widget', w)[1]['output'] == '%s,%s' % (oid, cid)


def test_조건_규칙의_장치도_이름으로(db):
    from aot.tools.data_tools.conditional_rule import validate_rule
    iid, m = _sensor(db, '온습도 7', [('temperature', 'C')])
    oid, [(cid, _)] = _output(db, '환풍기')
    rule = {'conditions': [{'type': 'measurement', 'measurement': '온습도 7', 'op': '>',
                            'value': 30, 'max_age': 300}],
            'then': [{'type': 'output_on_off', 'options': {'output': '환풍기', 'state': 'on'}}],
            'period': 60, 'refractory': 60}
    norm, errors = validate_rule(rule)
    assert not errors, errors
    assert norm['conditions'][0]['measurement'] == '%s,%s' % (iid, m['temperature'])
    assert norm['then'][0]['options']['output'] == '%s,%s' % (oid, cid)
    rule['then'][0]['options']['output'] = '없는 환풍기'
    assert '없는 환풍기' in ' '.join(validate_rule(rule)[1])


def test_그룹_밖_장치의_이름은_거절_문구에_싣지_않는다(db, monkeypatch):
    from aot.aot_flask.access import write_scope
    hidden, _ = _output(db, '비밀 펌프')
    _output(db, '내 펌프')
    monkeypatch.setattr(write_scope, 'allows', lambda t: t != hidden)
    w = _widget(db, 'AoT_timer')
    out = _S().modify_widget(widget_id=w, options={'output': '없는 펌프'})
    assert '내 펌프' in out['message'] and '비밀' not in out['message'], out


@pytest.fixture
def others_pump(db, monkeypatch):
    """다른 그룹의 펌프 — 실제 판정처럼 id 로 물었을 때만 거부한다."""
    from aot.aot_flask.access import write_scope
    oid, [(cid, _)] = _output(db, '남의 펌프')

    def enforce(target):
        ids = target if isinstance(target, (list, tuple)) else [getattr(target, 'unique_id', target)]
        if oid in ids:
            raise write_scope.WriteScopeDenied(oid)
    monkeypatch.setattr(write_scope, 'enforce', enforce)
    return '%s,%s' % (oid, cid)


@pytest.mark.parametrize('by_name', [True, False])
def test_조건_규칙은_그룹_밖_장치를_이름으로도_못_쓴다(db, others_pump, by_name):
    from aot.aot_flask.access.write_scope import WriteScopeDenied
    from aot.databases.models import Conditional
    _sensor(db, '온습도', [('temperature', 'C')])
    rule = {'conditions': [{'type': 'measurement', 'measurement': '온습도', 'op': '>',
                            'value': 30, 'max_age': 300}],
            'then': [{'type': 'output_on_off', 'options': {
                'output': '남의 펌프' if by_name else others_pump, 'state': 'on'}}],
            'period': 60, 'refractory': 60}
    with pytest.raises(WriteScopeDenied):
        _S().create_function_tool(function_type='conditional_conditional', name='규칙',
                                  params={'rule': rule})
    assert Conditional.query.count() == 0


def test_입력은_그룹_밖_장치를_이름으로도_못_쓰고_행도_안_남는다(db, others_pump):
    from aot.aot_flask.access.write_scope import WriteScopeDenied
    from aot.databases import set_uuid
    from aot.databases.models import Input
    kind = next(t for t, v in sorted(_S()._input_types().items())
                if 'pre_output' in (v.get('options_enabled') or ()))
    with pytest.raises(WriteScopeDenied):
        _S().create_input(input_type=kind, name='센서', params={'pre_output_id': '남의 펌프'})
    assert Input.query.count() == 0
    iid = set_uuid()
    _add(db, Input(unique_id=iid, name='센서', device=kind))
    with pytest.raises(WriteScopeDenied):
        _S().modify_input(iid, name='새 이름', params={'pre_output_id': '남의 펌프'})
    db.session.commit()
    row = Input.query.filter_by(unique_id=iid).first()
    assert (row.name, row.pre_output_id or None) == ('센서', None)


def test_출력도_옵션_속_장치를_만들기_전에_묻는다(db, others_pump, monkeypatch):
    from aot.aot_flask.access.write_scope import WriteScopeDenied
    from aot.databases.models import Output
    oid = others_pump.split(',')[0]
    mine, _ = _output(db, '내 펌프')
    monkeypatch.setattr(_S(), '_device_params', classmethod(
        lambda cls, *a, **k: ({'linked': oid}, None)))       # 이름이 id 로 풀린 상태
    before = Output.query.count()
    with pytest.raises(WriteScopeDenied):
        _S().create_output(output_type='virtual_on_off_single', params={'linked': '남의 펌프'})
    with pytest.raises(WriteScopeDenied):
        _S().modify_output(mine, params={'linked': '남의 펌프'})
    assert Output.query.count() == before


def test_모든_선택형_옵션_종류를_해석기가_안다(app):
    """새 선택형 종류가 생기면 여기서 멈춘다 — 이름을 글자로 저장하는 구멍을 다시 열지 않게."""
    from aot.tools.option_names import HANDLED_TYPES, NOT_NAMES
    from aot.utils.actions import parse_action_information
    from aot.utils.functions import parse_function_information
    from aot.utils.widgets import parse_widget_information
    S = _S()
    with app.test_request_context():
        kinds = {}
        for catalog in (S._input_types(), S._output_types(), parse_function_information(),
                        parse_widget_information(), parse_action_information()):
            for mod, info in catalog.items():
                for o in info.get('custom_options') or []:
                    if isinstance(o, dict) and str(o.get('type') or '').startswith('select'):
                        kinds.setdefault(o['type'], mod)
    assert not {k: v for k, v in kinds.items() if k not in HANDLED_TYPES | NOT_NAMES}
