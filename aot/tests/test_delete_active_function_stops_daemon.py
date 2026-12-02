# coding=utf-8
"""켜진 함수를 MCP 로 지우면 데몬에서도 먼저 끈다 (26-11-28).

웹 삭제 함수의 "켜져 있으면 끄기"는 로그인 사용자 권한을 묻는 웹 경로라 MCP
호출에서는 막히고, 행만 지워져 데몬 컨트롤러가 고아로 계속 돌았다.
"""
import pytest

from aot.config import ProdConfig


@pytest.fixture
def app(tmp_path):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'del.db'}"
        TESTING = True

    application = create_app(config=_Config)
    with application.app_context():
        db.create_all()
    yield application
    with application.app_context():
        db.session.remove()


@pytest.fixture
def daemon(monkeypatch):
    import aot.aot_client as aot_client
    calls = []

    class _Rec:
        result = (0, 'ok')

        def __getattr__(self, name):
            def _call(*a, **kw):
                calls.append((name, a))
                return _Rec.result
            return _call
    monkeypatch.setattr(aot_client, 'DaemonControl', lambda *a, **kw: _Rec())
    return calls, _Rec


def _F():
    from aot.tools.data_tools.function import FunctionToolsMixin
    return FunctionToolsMixin


@pytest.mark.parametrize('ftype', ['conditional_conditional', 'bang_bang'])
def test_켜진_함수는_지우기_전에_데몬에서_끈다(app, daemon, ftype):
    from aot.aot_flask.extensions import db
    from aot.databases.models.controller import CustomController
    from aot.databases.models.function import Conditional
    calls, _ = daemon
    with app.test_request_context():
        fid = _F().create_function_tool(function_type=ftype, name='x')['function_id']
        Model = Conditional if ftype.startswith('conditional') else CustomController
        Model.query.filter_by(unique_id=fid).first().is_activated = True
        db.session.commit()
        calls.clear()
        out = _F().delete_function(function_id=fid)
        assert out.get('status') == 'deleted', out
        assert ('controller_deactivate', (fid,)) in calls, calls
        assert Model.query.filter_by(unique_id=fid).first() is None


def test_꺼진_함수는_데몬을_부르지_않고_지운다(app, daemon):
    calls, _ = daemon
    with app.test_request_context():
        fid = _F().create_function_tool(function_type='conditional_conditional', name='x')['function_id']
        calls.clear()
        assert _F().delete_function(function_id=fid).get('status') == 'deleted'
        assert not [c for c in calls if c[0] == 'controller_deactivate']


def test_데몬이_경고하면_지우되_알린다(app, daemon):
    from aot.aot_flask.extensions import db
    from aot.databases.models.function import Conditional
    calls, rec = daemon
    with app.test_request_context():
        fid = _F().create_function_tool(function_type='conditional_conditional', name='x')['function_id']
        Conditional.query.filter_by(unique_id=fid).first().is_activated = True
        db.session.commit()
        rec.result = (1, 'timeout')
        out = _F().delete_function(function_id=fid)
        assert out.get('status') == 'deleted' and out.get('daemon_warning') == 'timeout', out
