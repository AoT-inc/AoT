# coding=utf-8
"""Conditional 의 칸 이름을 옵션으로 주면 거절한다 (26-11-27).

Conditional 은 모듈 옵션 정의가 없어 키 검사를 건너뛰었다. 그래서
`conditional_statement`·`period` 를 params 로 주면 custom_options JSON 에만
쌓이고 실제 칸은 그대로인데 "modified"/"created" 로 답했다(거짓 성공).
사용자 코드가 get_custom_option() 으로 읽는 평범한 키는 계속 받는다.
"""
import json

import pytest

from aot.config import ProdConfig


@pytest.fixture
def app(tmp_path):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'shadow.db'}"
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


def _tools():
    from aot.tools.data_tools.function import FunctionToolsMixin
    return FunctionToolsMixin


def _count():
    from aot.databases.models import Conditional
    return Conditional.query.count()


def test_만들기_칸_이름은_거절하고_빈_행을_남기지_않는다(app):
    with app.test_request_context():
        out = _tools().create_function_tool(
            function_type='conditional_conditional', name='c',
            params={'conditional_statement': 'self.run_all_actions()', 'period': 30})
        assert 'error' in out
        assert out['not_options'] == ['conditional_statement', 'period']
        assert _count() == 0


def test_고치기_칸_이름은_거절하고_코드는_그대로(app):
    from aot.databases.models import Conditional
    with app.test_request_context():
        fid = _tools().create_function_tool(
            function_type='conditional_conditional', name='c')['function_id']
        before = Conditional.query.filter_by(unique_id=fid).first().conditional_statement
        for call in (_tools().validate_function_options, _tools().modify_function_options):
            out = call(function_id=fid, params={'conditional_statement': 'x = 1'})
            assert 'error' in out and out['not_options'] == ['conditional_statement']
        row = Conditional.query.filter_by(unique_id=fid).first()
        assert row.conditional_statement == before
        assert 'conditional_statement' not in json.loads(row.custom_options or '{}')


def test_예약_키는_거절(app):
    with app.test_request_context():
        fid = _tools().create_function_tool(
            function_type='conditional_conditional', name='c')['function_id']
        out = _tools().modify_function_options(
            function_id=fid, params={'__aot_refractory_last_fired_ts__': 0})
        assert out['not_options'] == ['__aot_refractory_last_fired_ts__']


def test_사용자_코드용_키는_계속_받는다(app):
    from aot.databases.models import Conditional
    with app.test_request_context():
        fid = _tools().create_function_tool(
            function_type='conditional_conditional', name='c',
            params={'threshold': 23})['function_id']
        out = _tools().modify_function_options(function_id=fid, params={'threshold': 25})
        assert out.get('status') == 'modified', out
        row = Conditional.query.filter_by(unique_id=fid).first()
        assert json.loads(row.custom_options)['threshold'] == 25
