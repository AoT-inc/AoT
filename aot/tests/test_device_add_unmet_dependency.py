# coding=utf-8
"""장치 추가 때 하위 Input/Output 의존성이 빠졌으면 아무것도 만들지 않고
기존 의존성 설치 흐름(dep_name/dep_list/dep_message)으로 안내한다."""
import pytest

from aot.config import ProdConfig
from aot.utils import device_blueprint as DB

BP = {'inputs': [{'device': 'DRV_IN'}], 'outputs': [{'device': 'DRV_OUT'}]}


def _patch(monkeypatch, unmet_for):
    import aot.aot_flask.utils.utils_general as ug
    monkeypatch.setattr(ug, 'dependency_sections', lambda: [])
    monkeypatch.setattr(
        ug, 'return_dependencies',
        lambda m, sections=None: (unmet_for.get(m, []), False, 'msg'))
    monkeypatch.setattr(DB, 'parse_input_information',
                        lambda: {'DRV_IN': {'input_name': 'Drv In'}})
    monkeypatch.setattr(DB, 'parse_output_information',
                        lambda: {'DRV_OUT': {'output_name': 'Drv Out'}})


PIP = [('pymavlink', 'pip-pypi pymavlink==1', 'pip-pypi', 'pymavlink==1')]


def test_helper_returns_first_unmet_child(monkeypatch):
    _patch(monkeypatch, {'DRV_OUT': PIP})
    module, unmet, message, label = DB.first_unmet_member_dependency(BP)
    assert (module, label, message) == ('DRV_OUT', 'Drv Out', 'msg')
    assert unmet == PIP


def test_helper_none_when_all_met(monkeypatch):
    _patch(monkeypatch, {})
    assert DB.first_unmet_member_dependency(BP) is None
    assert DB.first_unmet_member_dependency(None) is None


@pytest.fixture
def app(tmp_path):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = 'sqlite:///%s' % (tmp_path / 'dep.db')
        TESTING = True
        WTF_CSRF_ENABLED = False

    application = create_app(config=_Config)
    with application.app_context():
        db.create_all()
        yield application
        db.session.remove()


def test_function_add_unmet_child_persists_nothing(app, monkeypatch):
    from aot.aot_flask.utils import utils_function as uf
    from aot.databases.models import CustomController, Input, Output

    _patch(monkeypatch, {'DRV_IN': PIP})
    monkeypatch.setattr(uf, 'return_dependencies',
                        lambda m, sections=None: ([], False, ''))
    monkeypatch.setattr(uf, 'parse_function_information', lambda: {
        'dev_x': {'function_name': 'Dev X', 'device_blueprint': BP}})
    app.config['TESTING'] = False

    class _F:
        class function_type:
            data = 'dev_x'

    try:
        messages, dep_name, dep_list, dep_message, new_id = uf.function_add(_F)
    finally:
        app.config['TESTING'] = True

    assert new_id is None
    assert messages['error']
    assert dep_name == 'Drv In'
    assert dep_list == ['pymavlink==1']
    assert CustomController.query.count() == 0
    assert Input.query.count() == 0
    assert Output.query.count() == 0


def test_device_page_renders_with_install_modal(app):
    """/device 는 의존성 설치 모달을 포함한 채로 그려져야 한다(misc 누락 → 500 회귀)."""
    from aot.aot_flask.extensions import db
    from aot.databases.models import Misc
    if Misc.query.first() is None:
        db.session.add(Misc())
        db.session.commit()
    app.config['LOGIN_DISABLED'] = True
    try:
        resp = app.test_client().get('/device')
    finally:
        app.config['LOGIN_DISABLED'] = False
    assert resp.status_code == 200
    assert b'modal_config_dependency_install' in resp.data
