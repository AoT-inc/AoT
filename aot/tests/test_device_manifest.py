# coding=utf-8
"""장치 명세(`GET /api/device/manifest`)와 설치 고유 ID(`misc.instance_id`) — 장치화 계획 D2.

다른 AoT(상위)가 이 서버를 하위 장치로 붙일 때 이 문서 하나로 "누구인지·무엇을 조작할 수
있는지·무엇을 재는지" 를 안다. 지키는 것:

- 설치 ID 는 마이그레이션이 기존 행에 채우고, 이미 있는 값은 건드리지 않는다(재실행 안전).
- 명세는 **DB 에 쓰지 않는다** — 읽기 전용 키로 부르는 GET 이다. ID 가 비었으면 채우지 않고 None.
- 출력마다 `operable` 은 그룹 범위 판정을 그대로 싣는다(따로 설정을 두지 않는다).
- 주인 없는 측정·지워진 측정은 싣지 않는다 — 상위가 수집할 수 없는 채널이다.
- 접속 정보·키 같은 값은 싣지 않는다.
"""
import importlib.util
import json
import pathlib
import uuid
from unittest.mock import patch

import pytest
import sqlalchemy as sa

from aot.config import ProdConfig

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATION = ROOT / 'alembic_db/alembic/versions/p7_12_misc_instance_id_20261114.py'


# ---------------------------------------------------------------------------
# 마이그레이션
# ---------------------------------------------------------------------------

def _load_migration():
    spec = importlib.util.spec_from_file_location('p7_12', MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(engine, fn_name):
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    mod = _load_migration()
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            getattr(mod, fn_name)()


def _cols(engine):
    return {c['name'] for c in sa.inspect(engine).get_columns('misc')}


def test_migration_adds_the_column_and_fills_every_row(tmp_path):
    engine = sa.create_engine(f'sqlite:///{tmp_path / "m.db"}')
    with engine.begin() as c:
        c.execute(sa.text('CREATE TABLE misc (id INTEGER PRIMARY KEY, timezone VARCHAR(64))'))
        c.execute(sa.text("INSERT INTO misc (id, timezone) VALUES (1, 'UTC'), (2, 'UTC')"))
    _run(engine, 'upgrade')
    assert 'instance_id' in _cols(engine)
    with engine.begin() as c:
        ids = [r[0] for r in c.execute(sa.text('SELECT instance_id FROM misc ORDER BY id'))]
    assert all(uuid.UUID(v) for v in ids)
    assert len(set(ids)) == 2


def test_migration_rerun_keeps_an_existing_id_and_downgrade_removes_it(tmp_path):
    engine = sa.create_engine(f'sqlite:///{tmp_path / "m.db"}')
    with engine.begin() as c:
        c.execute(sa.text('CREATE TABLE misc (id INTEGER PRIMARY KEY, timezone VARCHAR(64))'))
        c.execute(sa.text("INSERT INTO misc (id, timezone) VALUES (1, 'UTC')"))
    _run(engine, 'upgrade')
    with engine.begin() as c:
        first = c.execute(sa.text('SELECT instance_id FROM misc')).scalar()
    _run(engine, 'upgrade')
    with engine.begin() as c:
        assert c.execute(sa.text('SELECT instance_id FROM misc')).scalar() == first
    _run(engine, 'downgrade')
    assert 'instance_id' not in _cols(engine)


def test_migration_without_a_misc_table_is_a_no_op(tmp_path):
    engine = sa.create_engine(f'sqlite:///{tmp_path / "m.db"}')
    _run(engine, 'upgrade')
    assert not sa.inspect(engine).has_table('misc')


# ---------------------------------------------------------------------------
# 앱·DB
# ---------------------------------------------------------------------------

@pytest.fixture
def app(tmp_path):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'manifest.db'}"
        TESTING = True
        LOGIN_DISABLED = True

    application = create_app(config=_Config)
    with application.app_context():
        db.create_all()
    yield application
    with application.app_context():
        db.session.remove()


@pytest.fixture
def ctx(app):
    with app.test_request_context():
        yield app


OUTPUT_INFO = {
    'virtual_on_off_single': {'channels_dict': {0: {'types': ['on_off']}}, 'output_types': ['on_off']},
    'pwm_x': {'channels_dict': {}, 'output_types': ['pwm']},
}


def _seed():
    from aot.aot_flask.extensions import db
    from aot.databases.models import (DeviceMeasurements, Input, Misc, Output,
                                      OutputChannel)
    from aot.utils.timekit import naive_utc, utc_now

    misc = Misc()
    misc.hostname_override = 'site-b'
    db.session.add(misc)

    valve = Output(unique_id='out-valve', name='밸브', output_type='virtual_on_off_single')
    fan = Output(unique_id='out-fan', name='팬', output_type='pwm_x')
    db.session.add_all([valve, fan])
    db.session.add_all([
        OutputChannel(unique_id='ch-valve-0', output_id='out-valve', channel=0, name='1번'),
        OutputChannel(unique_id='ch-fan-0', output_id='out-fan', channel=0, name=''),
    ])

    inp = Input(unique_id='in-temp', name='온도계')
    db.session.add(inp)
    db.session.add_all([
        DeviceMeasurements(unique_id='m-temp', device_id='in-temp', channel=0,
                           name='', measurement='temperature', unit='C'),
        DeviceMeasurements(unique_id='m-orphan', device_id='gone-device', channel=0,
                           measurement='humidity', unit='percent'),
        DeviceMeasurements(unique_id='m-removed', device_id='in-temp', channel=1,
                           measurement='humidity', unit='percent',
                           removed_at=naive_utc(utc_now())),
    ])
    db.session.commit()
    return misc


def test_a_new_misc_row_gets_an_instance_id(ctx):
    misc = _seed()
    assert uuid.UUID(misc.instance_id)


def test_manifest_describes_identity_outputs_and_measurements(ctx):
    from aot.utils.device_manifest import CONTRACT_VERSION, build_manifest
    from aot.config import AOT_VERSION

    misc = _seed()
    m = build_manifest(can_operate=lambda uid: uid == 'out-valve', output_info=OUTPUT_INFO)

    assert m['contract_version'] == CONTRACT_VERSION == 1
    assert m['instance']['id'] == misc.instance_id
    assert m['instance']['name'] == 'site-b'
    assert m['instance']['aot_version'] == AOT_VERSION
    assert m['instance']['timezone']

    outs = {o['id']: o for o in m['outputs']}
    assert outs['out-valve']['channels'] == [{
        'id': 'ch-valve-0', 'channel': 0, 'name': '1번', 'kinds': ['on_off'], 'operable': True}]
    # 채널 스펙이 없으면 모듈의 output_types 로 떨어진다
    assert outs['out-fan']['channels'][0]['kinds'] == ['pwm']
    assert outs['out-fan']['channels'][0]['operable'] is False

    assert [x['id'] for x in m['measurements']] == ['m-temp']
    assert m['measurements'][0] == {
        'id': 'm-temp', 'device_id': 'in-temp', 'device_type': 'input', 'device_name': '온도계',
        'channel': 0, 'name': '', 'measurement': 'temperature', 'unit': 'C'}


def test_manifest_carries_no_connection_secrets(ctx):
    from aot.utils.device_manifest import build_manifest
    _seed()
    text = json.dumps(build_manifest(can_operate=lambda uid: True, output_info=OUTPUT_INFO))
    for word in ('api_key', 'password', 'custom_options', 'host'):
        assert word not in text


def test_manifest_does_not_write_even_when_the_id_is_missing(ctx):
    from aot.aot_flask.extensions import db
    from aot.utils.device_manifest import build_manifest

    misc = _seed()
    misc.instance_id = None
    db.session.commit()
    with patch.object(db.session, 'commit') as commit, patch.object(db.session, 'add') as add:
        m = build_manifest(can_operate=lambda uid: True, output_info=OUTPUT_INFO)
    assert m['instance']['id'] is None
    commit.assert_not_called()
    add.assert_not_called()
    assert not db.session.dirty and not db.session.new


def test_operable_defaults_to_the_group_scope(ctx):
    from aot.utils.device_manifest import build_manifest
    _seed()
    with patch('aot.aot_flask.access.scope.can_operate_device',
               side_effect=lambda uid: uid == 'out-fan') as scope:
        m = build_manifest(output_info=OUTPUT_INFO)
    assert {o['id']: o['channels'][0]['operable'] for o in m['outputs']} == {
        'out-valve': False, 'out-fan': True}
    assert scope.call_count == 2


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _get(app):
    return app.test_client().get(
        '/api/device/manifest', headers={'Accept': 'application/vnd.aot.v1+json'})


def test_endpoint_returns_the_manifest(app):
    with app.app_context():
        _seed()
    with patch('aot.aot_flask.utils.utils_general.user_has_permission', return_value=True), \
            patch('aot.aot_flask.access.scope.can_operate_device', return_value=True):
        resp = _get(app)
    assert resp.status_code == 200, resp.data
    body = resp.get_json()
    assert body['contract_version'] == 1
    assert {o['id'] for o in body['outputs']} == {'out-valve', 'out-fan'}


def test_endpoint_needs_view_settings(app):
    with patch('aot.aot_flask.utils.utils_general.user_has_permission', return_value=False):
        assert _get(app).status_code == 403
