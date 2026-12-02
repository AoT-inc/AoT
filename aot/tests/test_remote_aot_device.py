# coding=utf-8
"""원격 AoT 복합장치는 하위 서버의 장치 명세로 원격 Output 을 만든다 (장치화 계획 D4).

## 왜 이 테스트가 있나

예전 복합장치는 채널을 고르지 않은 제어 Output 을 하나만 만들었다. 하위 출력 20개를
붙이려면 Output 20개를 사람이 만들고 각각 골라야 했다. 이제 저장할 때 하위의
`GET /api/device/manifest` 를 읽어 채널마다 하나씩 만든다.

## 지키는 것

- 이미 있는 채널은 다시 만들지 않는다(저장할 때마다 불어나면 안 된다).
- 하위에서 사라진 채널의 Output 은 지우지 않고, 드라이버가 "모름"(fault)으로 보고한다.
- 조작 권한이 없는 채널·대리할 드라이버가 없는 종류·또 다른 서버를 대리하는 출력은 건너뛴다.
- 명세가 없는 옛 서버(404)는 `/api/outputs` 로 폴백하고, 인증 거부는 폴백으로 묻지 않는다.
- 자기 자신을 붙이면 만들지 않고, 같은 설치 ID 를 두 장치가 가리키면 알린다.
"""
from unittest.mock import MagicMock, patch

import pytest

from aot.utils import remote_aot_device as rad
from aot.utils.remote_aot_client import (
    RemoteAoTAuthError, RemoteAoTClient, RemoteAoTNotFound)


def _manifest(outputs=None, measurements=None, instance_id='child-1'):
    return {
        'contract_version': 1,
        'instance': {'id': instance_id, 'name': 'child'},
        'outputs': outputs or [],
        'measurements': measurements or [],
    }


def _out(oid, name, chans, typ='GPIO'):
    return {'id': oid, 'name': name, 'type': typ, 'channels': [
        {'id': cid, 'channel': n, 'name': cname, 'kinds': kinds, 'operable': op}
        for cid, n, cname, kinds, op in chans]}


# ---------------------------------------------------------------------------
# 클라이언트: 명세 404 만 None
# ---------------------------------------------------------------------------

def _client():
    return RemoteAoTClient(host='192.0.2.1:8084', api_key='k', scheme='http')


def test_manifest_404_means_an_older_server():
    c = _client()
    c.get = MagicMock(side_effect=RemoteAoTNotFound('no'))
    assert c.device_manifest() is None


def test_manifest_auth_error_is_not_read_as_an_older_server():
    c = _client()
    c.get = MagicMock(side_effect=RemoteAoTAuthError('bad key'))
    with pytest.raises(RemoteAoTAuthError):
        c.device_manifest()


def test_manifest_body_without_contract_is_refused():
    from aot.utils.remote_aot_client import RemoteAoTResponseError
    c = _client()
    c.get = MagicMock(return_value={'hello': 1})
    with pytest.raises(RemoteAoTResponseError):
        c.device_manifest()


def test_http_404_raises_not_found():
    c = _client()
    resp = MagicMock(status_code=404, text='nope')
    with patch('requests.request', return_value=resp):
        with pytest.raises(RemoteAoTNotFound):
            c.get('/api/device/manifest')


# ---------------------------------------------------------------------------
# 계획
# ---------------------------------------------------------------------------

def test_plan_creates_one_output_per_supported_channel():
    m = _manifest([
        _out('O1', 'Pump', [('C1', 0, '', ['on_off'], True)]),
        _out('O2', 'Dimmer', [('C2', 0, '', ['pwm'], True)]),
    ])
    plan = rad.plan_outputs(rad.channels_from_manifest(m), set())
    assert [(c['link'], c['driver']) for c in plan['create']] == [
        ('O1,C1', 'remote_output'), ('O2,C2', 'remote_output_pwm')]
    assert plan['missing'] == []


def test_plan_does_not_recreate_existing_channels():
    m = _manifest([_out('O1', 'Pump', [('C1', 0, '', ['on_off'], True)])])
    plan = rad.plan_outputs(rad.channels_from_manifest(m), {'O1,C1'})
    assert plan['create'] == []


def test_plan_keeps_vanished_channels_as_missing():
    m = _manifest([_out('O1', 'Pump', [('C1', 0, '', ['on_off'], True)])])
    plan = rad.plan_outputs(rad.channels_from_manifest(m), {'O1,C1', 'GONE,CX'})
    assert plan['missing'] == ['GONE,CX']


def test_plan_skips_what_cannot_be_driven():
    m = _manifest([
        _out('O1', 'Locked', [('C1', 0, '', ['on_off'], False)]),
        _out('O2', 'Valve', [('C2', 0, '', ['value'], True)]),
        _out('O3', 'Proxy', [('C3', 0, '', ['on_off'], True)], typ='remote_output'),
    ])
    plan = rad.plan_outputs(rad.channels_from_manifest(m), set())
    assert plan['create'] == []
    assert plan['skipped'] == {'not_operable': 1, 'unsupported': 1, 'proxy': 1}


def test_on_off_wins_when_a_channel_takes_both():
    assert rad.driver_for_kinds(['pwm', 'on_off']) == 'remote_output'
    assert rad.driver_for_kinds(['volume']) is None


def test_names_show_the_channel_only_for_multi_channel_outputs():
    m = _manifest([
        _out('O1', 'Pump', [('C1', 0, '', ['on_off'], True)]),
        _out('O2', 'Relay board', [('C2', 0, 'fan', ['on_off'], True),
                                   ('C3', 1, '', ['on_off'], True)]),
    ])
    names = [rad.child_base_name(c) for c in rad.channels_from_manifest(m)]
    assert names == ['Pump', 'Relay board CH0 fan', 'Relay board CH1']


# ---------------------------------------------------------------------------
# 옛 서버 폴백
# ---------------------------------------------------------------------------

def test_outputs_fallback_guesses_kinds_from_local_drivers():
    payload = {
        'output devices': [{'unique_id': 'O1', 'name': 'Pump', 'output_type': 'GPIO'}],
        'output channels': [{'unique_id': 'C1', 'output_id': 'O1', 'channel': 0, 'name': ''}],
    }
    info = {'GPIO': {'channels_dict': {0: {'types': ['on_off']}}}}
    chans = rad.channels_from_outputs(payload, info)
    assert chans[0]['kinds'] == ['on_off'] and chans[0]['operable'] is True
    plan = rad.plan_outputs(chans, set())
    assert plan['create'][0]['link'] == 'O1,C1'


# ---------------------------------------------------------------------------
# 설치 ID
# ---------------------------------------------------------------------------

def test_attaching_this_server_to_itself_is_refused():
    is_self, warns = rad.instance_warnings('ME', 'ME', [])
    assert is_self and warns


def test_same_installation_twice_is_warned_not_refused():
    is_self, warns = rad.instance_warnings('X', 'ME', ['X'])
    assert not is_self and warns


def test_older_server_without_id_has_no_warnings():
    assert rad.instance_warnings(None, 'ME', ['X']) == (False, [])


# ---------------------------------------------------------------------------
# 측정 목록
# ---------------------------------------------------------------------------

def test_measurement_choices_match_the_discovery_format():
    m = _manifest(measurements=[
        {'id': 'M1', 'device_id': 'I1', 'device_type': 'input', 'device_name': 'Air',
         'channel': 0, 'name': '', 'measurement': 'temperature', 'unit': 'C'},
        {'id': 'M2', 'device_id': 'X', 'device_type': 'weird'},
    ])
    assert rad.measurement_choices_from_manifest(m) == [
        ('I1,M1,input', 'Air: temperature (C) CH0')]


# ---------------------------------------------------------------------------
# 동기 (DB 는 흉내)
# ---------------------------------------------------------------------------

def _sync(manifest, links=(), own='ME', others=()):
    client = MagicMock(host='h:1')
    client.device_manifest.return_value = manifest
    made = []

    def fake_create(parent, options, ch, host, keys, error):
        made.append(ch['link'])
        return 'NEW'

    with patch.object(rad, 'existing_links', return_value={l: 'X' for l in links}), \
            patch.object(rad, '_own_instance_id', return_value=own), \
            patch.object(rad, '_other_instance_ids', return_value=list(others)), \
            patch.object(rad, '_create_owned_output', side_effect=fake_create), \
            patch('aot.utils.outputs.parse_output_information', return_value={}):
        notes, stored, got = rad.sync_device(
            MagicMock(unique_id='P'), {}, client, ['host'], 'device_remote_aot')
    return notes, stored, made


def test_sync_creates_and_records_the_child_id():
    m = _manifest([_out('O1', 'Pump', [('C1', 0, '', ['on_off'], True)])])
    notes, stored, made = _sync(m)
    assert made == ['O1,C1']
    assert stored[rad.OPT_INSTANCE_ID] == 'child-1'
    assert stored[rad.OPT_MISSING] == []


def test_sync_creates_nothing_for_itself():
    m = _manifest([_out('O1', 'Pump', [('C1', 0, '', ['on_off'], True)])], instance_id='ME')
    notes, stored, made = _sync(m)
    assert made == [] and any('this server' in n for n in notes)


def test_sync_caps_new_outputs_per_save():
    outs = [_out('O%d' % i, 'P', [('C%d' % i, 0, '', ['on_off'], True)])
            for i in range(rad.MAX_NEW_OUTPUTS_PER_SAVE + 3)]
    notes, stored, made = _sync(_manifest(outs))
    assert len(made) == rad.MAX_NEW_OUTPUTS_PER_SAVE
    assert any('3 more' in n for n in notes)


def test_sync_reports_unreachable_without_stored_values():
    from aot.utils.remote_aot_client import RemoteAoTUnreachable
    client = MagicMock(host='h:1')
    client.device_manifest.side_effect = RemoteAoTUnreachable('down')
    notes, stored, manifest = rad.sync_device(
        MagicMock(unique_id='P'), {}, client, ['host'], 'device_remote_aot')
    assert stored is None and manifest is None and notes


def test_failed_save_keeps_the_last_child_id():
    pytest.importorskip('flask_babel')
    from aot.functions.custom_functions import device_remote_aot as dev
    pre = {rad.OPT_INSTANCE_ID: 'child-1', rad.OPT_MISSING: ['A,B']}
    post = {'host': 'h'}
    dev._keep_stored(pre, post)
    assert post[rad.OPT_INSTANCE_ID] == 'child-1' and post[rad.OPT_MISSING] == ['A,B']


def test_new_devices_get_no_unmapped_control_output():
    pytest.importorskip('flask_babel')
    from aot.functions.custom_functions import device_remote_aot as dev
    assert dev.FUNCTION_INFORMATION['device_blueprint']['outputs'] == []
    drivers = {s['device'] for s in dev._SYNC_BLUEPRINT['outputs']}
    assert drivers == set(rad.REMOTE_OUTPUT_DRIVERS)


# ---------------------------------------------------------------------------
# 드라이버: 원격에서 사라진 채널은 "모름"
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('modname', ['remote_output_on_off', 'remote_output_pwm'])
def test_driver_reports_a_vanished_remote_channel_as_fault(modname):
    import importlib
    mod = importlib.import_module('aot.outputs.' + modname)
    drv = mod.OutputModule.__new__(mod.OutputModule)
    drv.logger = MagicMock()
    drv.output_setup = True
    drv._client = object()
    drv._remote_reachable = True
    drv._remote_device_fault = set()
    drv._remote_missing = set()
    drv.output_states = {0: None}
    drv.options_channels = {'remote_output': {0: 'O1,GONE'}}
    drv.api_output = {'output states': {}, 'output channels': [
        {'unique_id': 'C1', 'channel': 0}]}
    drv.parse_output_state_info()
    assert drv._remote_missing == {0}
    assert drv.comm_is_fault(0) is True

    drv.api_output['output channels'].append({'unique_id': 'GONE', 'channel': 1})
    drv.parse_output_state_info()
    assert drv._remote_missing == set()


# ---------------------------------------------------------------------------
# 통합: 실제 output_add 로 만들고, 두 번째 저장에서 다시 만들지 않는다
# (pytest 는 conftest 가 AOT_LOCAL_DIR 을 임시 디렉터리로 돌려 라이브 DB 에 닿지 않는다)
# ---------------------------------------------------------------------------

@pytest.fixture
def db_app():
    pytest.importorskip('flask_babel')
    from flask import Flask
    from flask_babel import Babel
    from aot.aot_flask.extensions import db
    from aot.config import AOT_DB_PATH
    import aot.databases.models  # noqa: F401

    app = Flask(__name__)
    app.config['SQLALCHEMY_DATABASE_URI'] = AOT_DB_PATH
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['SECRET_KEY'] = 'remote-aot-device-test'
    app.config['TESTING'] = True
    db.init_app(app)
    Babel(app)
    with app.test_request_context():
        db.create_all()
        yield db


def test_sync_creates_real_outputs_once(db_app):
    import json
    from aot.databases.models import Output, OutputChannel

    parent = MagicMock(unique_id='parent-remote-aot-test', name='Child')
    parent.name = 'Child'
    m = _manifest([
        _out('O1', 'Pump', [('C1', 0, '', ['on_off'], True)]),
        _out('O2', 'Dimmer', [('C2', 0, '', ['pwm'], True)]),
    ])
    client = MagicMock(host='192.0.2.9:8084')
    client.device_manifest.return_value = m
    opts = {'host': '192.0.2.9:8084', 'api_key': 'secret', 'scheme': 'http'}

    try:
        with patch('aot.aot_flask.utils.utils_output.manipulate_output',
                   return_value={'error': []}) as reload_:
            notes, stored, _ = rad.sync_device(
                parent, opts, client, ['host', 'api_key', 'scheme'], 'device_remote_aot')
            rows = Output.query.filter_by(parent_device_id=parent.unique_id).all()
            assert sorted(r.output_type for r in rows) == ['remote_output', 'remote_output_pwm']
            assert {r.name for r in rows} == {'Pump (192.0.2.9:8084)', 'Dimmer (192.0.2.9:8084)'}
            for r in rows:
                o = json.loads(r.custom_options)
                assert o['host'] == '192.0.2.9:8084' and o['api_key'] == 'secret'
            assert set(rad.existing_links(parent.unique_id)) == {'O1,C1', 'O2,C2'}
            # 데몬이 채널 옵션을 다시 읽게 했다
            assert reload_.call_count == 2

            # 두 번째 저장: 아무것도 새로 만들지 않고, 사라진 채널은 남긴다
            client.device_manifest.return_value = _manifest(
                [_out('O1', 'Pump', [('C1', 0, '', ['on_off'], True)])])
            notes, stored, _ = rad.sync_device(
                parent, opts, client, ['host'], 'device_remote_aot')
            assert Output.query.filter_by(parent_device_id=parent.unique_id).count() == 2
            assert stored[rad.OPT_MISSING] == ['O2,C2']
    finally:
        for r in Output.query.filter_by(parent_device_id=parent.unique_id).all():
            OutputChannel.query.filter_by(output_id=r.unique_id).delete()
            r.delete() if hasattr(r, 'delete') else db_app.session.delete(r)
        db_app.session.commit()


# ---------------------------------------------------------------------------
# D4b: 상위는 자기 설치 ID 를 헤더에 싣는다(하위 감사 기록의 parent 출처)
# ---------------------------------------------------------------------------

def test_client_sends_its_own_installation_id(monkeypatch):
    from aot.utils import remote_aot_client as rac
    monkeypatch.setattr(rac, '_own_instance_id_cache', ['0f1e2d3c-4b5a'])
    assert _client()._headers()[rac.PARENT_INSTANCE_HEADER] == '0f1e2d3c-4b5a'


def test_client_omits_the_header_without_an_id(monkeypatch):
    from aot.utils import remote_aot_client as rac
    monkeypatch.setattr(rac, '_own_instance_id_cache', [])
    monkeypatch.setattr(rac, 'own_instance_id', lambda: None)
    assert rac.PARENT_INSTANCE_HEADER not in _client()._headers()


def test_header_name_matches_on_both_sides():
    from aot.utils import command_origin, remote_aot_client
    assert command_origin.PARENT_INSTANCE_HEADER == remote_aot_client.PARENT_INSTANCE_HEADER
