# coding=utf-8
"""AI 생성 도구가 함수 모듈(Bang-Bang 등)도 만든다 (26-11-27).

웹 '함수 추가' 목록은 기본 종류와 함수 모듈을 함께 내는데, AI 도구는 기본
종류(FUNCTION_INFO)만 받아 Bang-Bang·pH/EC 조절 같은 코드 없는 조건 제어를
MCP 로 만들 수 없었다. 모듈은 만들기 전에 옵션 키·값을 다 검사한다.
"""
import json

import pytest

from aot.config import ProdConfig


@pytest.fixture
def app(tmp_path):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'modules.db'}"
        TESTING = True

    application = create_app(config=_Config)
    with application.app_context():
        db.create_all()
    yield application
    with application.app_context():
        db.session.remove()


@pytest.fixture(autouse=True)
def _no_daemon(monkeypatch):
    import aot.aot_client as aot_client

    class _Rec:
        def __getattr__(self, name):
            return lambda *a, **kw: (0, 'ok')
    monkeypatch.setattr(aot_client, 'DaemonControl', lambda *a, **kw: _Rec())


def _F():
    from aot.tools.data_tools.function import FunctionToolsMixin
    return FunctionToolsMixin


def test_목록에_함수_모듈이_있다(app):
    from aot.tools.data_tools.definition import DefinitionToolsMixin as D
    with app.test_request_context():
        types = {t['type'] for t in D.list_device_types(kind='function')['types']}
        assert {'bang_bang', 'REGULATE_PH_EC', 'conditional_conditional'} <= types
        opts = D.get_device_type_options(kind='function', device_type='bang_bang')
        assert 'setpoint' in {o['id'] for o in opts['options']}


def test_bang_bang_을_옵션과_함께_꺼진_채로_만든다(app):
    from aot.databases.models import CustomController
    with app.test_request_context():
        out = _F().create_function_tool(
            function_type='bang_bang', name='환기 온도',
            params={'setpoint': 25, 'hysteresis': 1, 'direction': 'lower'})
        assert out.get('status') == 'created', out
        row = CustomController.query.filter_by(unique_id=out['function_id']).first()
        assert row.device == 'bang_bang' and row.name == '환기 온도'
        assert not row.is_activated
        opts = json.loads(row.custom_options)
        assert opts['setpoint'] == 25 and opts['direction'] == 'lower'
        # 고치기도 같은 검사로 받는다
        assert _F().modify_function_options(
            function_id=out['function_id'], params={'setpoint': 26}).get('status') == 'modified'


@pytest.mark.parametrize('params,field', [
    ({'target': 25}, 'unknown'),
    ({'direction': 'sideways'}, 'invalid'),
    ({'setpoint': 'warm'}, 'invalid'),
])
def test_틀린_옵션은_만들기_전에_거절(app, params, field):
    from aot.databases.models import CustomController
    with app.test_request_context():
        out = _F().create_function_tool(function_type='bang_bang', name='x', params=params)
        assert 'error' in out and 'Nothing was created' in out['error'], out
        if field == 'unknown':
            assert 'setpoint' in out['valid_keys']
        else:
            assert out['invalid']
        assert CustomController.query.count() == 0


def test_없는_종류는_여전히_거절(app):
    with app.test_request_context():
        out = _F().create_function_tool(function_type='no_such_module', name='x')
        assert 'bang_bang' in out['valid_function_types']


# ── 출력 칸: '출력,측정,출력 채널' 세 부분 (26-11-28 커넥터 실측) ─────────────
# 상세 조회가 두 부분짜리 select_value 만 실어 AI 가 그것을 넣었고, 함수는 저장·
# 켜기까지 되는데 출력 채널이 없어 출력을 못 움직였다.

def _make_output():
    from aot.aot_flask.extensions import db
    from aot.databases import set_uuid
    from aot.databases.models import DeviceMeasurements, Output
    from aot.databases.models.output import OutputChannel
    oid, mid, cid = set_uuid(), set_uuid(), set_uuid()
    db.session.add(Output(unique_id=oid, name='fan', output_type='virtual_on_off_single'))
    db.session.add(OutputChannel(unique_id=cid, output_id=oid, channel=0, name=''))
    db.session.add(DeviceMeasurements(unique_id=mid, device_id=oid, channel=0,
                                      measurement='duration_time', unit='s'))
    db.session.commit()
    return oid, mid, cid


def test_상세_조회가_출력_칸_값을_싣는다(app):
    from aot.tools.aot_data_tool_service import AoTDataToolService
    with app.test_request_context():
        oid, mid, cid = _make_output()
        out = AoTDataToolService.get_device_detail(device_id=oid, fields=['measurements'])
        m = out['measurements'][0]
        assert m['output_select_value'] == '%s,%s,%s' % (oid, mid, cid), out


def test_두_부분_출력_값은_거절(app):
    from aot.databases.models import CustomController
    with app.test_request_context():
        oid, mid, cid = _make_output()
        out = _F().create_function_tool(function_type='bang_bang', name='x',
                                        params={'output': '%s,%s' % (oid, mid)})
        assert 'output' in out.get('invalid', {}), out
        assert 'output_select_value' in out['invalid']['output']
        # 남의 출력 채널도 거절
        other = _make_output()
        out = _F().create_function_tool(function_type='bang_bang', name='x',
                                        params={'output': '%s,%s,%s' % (oid, mid, other[2])})
        assert 'output' in out.get('invalid', {}), out
        assert CustomController.query.count() == 0


def test_세_부분_출력_값은_받고_함수가_채널을_읽는다(app):
    from aot.databases.models import CustomController
    with app.test_request_context():
        oid, mid, cid = _make_output()
        out = _F().create_function_tool(function_type='bang_bang', name='x',
                                        params={'output': '%s,%s,%s' % (oid, mid, cid)})
        assert out.get('status') == 'created', out
        import logging
        from aot.functions.bang_bang import CustomModule, FUNCTION_INFORMATION
        fn = CustomModule.__new__(CustomModule)        # 데몬 없이 옵션 읽기만
        fn.logger = logging.getLogger('test')
        fn.output_channel_id = None
        fn.setup_custom_options(FUNCTION_INFORMATION['custom_options'],
                                CustomController.query.filter_by(
                                    unique_id=out['function_id']).first())
        assert (fn.output_device_id, fn.output_channel_id) == (oid, cid)
