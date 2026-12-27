# coding=utf-8
"""조건부 기능의 조건 삭제 — `utils_conditional.conditional_condition_del`.

E2E 가 '조건 삭제' 에서 HTTP 500 을 잡았다: 삭제 함수가 `form.function_id` 를 읽는데 이 경로의 폼
(`ConditionalConditions`)에는 `conditional_id` 만 있다. 권한 판정은 수정 경로(`conditional_condition_mod`)와
같이 **찾은 조건의 부모 Conditional** 로 해야 한다 — 폼이 보낸 id 를 믿으면 남의 조건을 지울 수 있다.
실제 폼 클래스와 임시 SQLite DB 로 시험한다.
"""
import pytest

from aot.config import ProdConfig


@pytest.fixture
def app(tmp_path):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = 'sqlite:///%s' % (tmp_path / 'conditional.db')
        TESTING = True
        WTF_CSRF_ENABLED = False

    application = create_app(config=_Config)
    with application.app_context():
        db.create_all()
    yield application
    with application.app_context():
        db.session.remove()


def _rows(activated=False):
    from aot.aot_flask.extensions import db
    from aot.databases.models import Conditional, ConditionalConditions
    cond = Conditional(name='vent rule', is_activated=activated)
    db.session.add(cond)
    db.session.commit()
    child = ConditionalConditions(conditional_id=cond.unique_id, condition_type='measurement')
    db.session.add(child)
    db.session.commit()
    return cond.unique_id, child.unique_id


def _form(app, condition_id, conditional_id):
    from aot.aot_flask.forms.forms_conditional import ConditionalConditions as Form
    with app.test_request_context(method='POST', data={
            'conditional_condition_id': condition_id, 'conditional_id': conditional_id,
            'delete_condition': 'y'}):
        return Form()


def _call(form):
    from aot.aot_flask.utils import utils_conditional
    return utils_conditional.conditional_condition_del(form)


class TestDeleteCondition:
    def test_form_has_no_function_id_field(self):
        from aot.aot_flask.forms.forms_conditional import ConditionalConditions as Form
        assert not hasattr(Form, 'function_id') and hasattr(Form, 'conditional_id')

    def test_deletes_the_condition_of_an_inactive_conditional(self, app):
        from aot.databases.models import ConditionalConditions
        with app.app_context():
            parent, child = _rows()
            msgs = _call(_form(app, child, parent))
            assert msgs['error'] == [] and msgs['success']
            assert ConditionalConditions.query.filter_by(unique_id=child).first() is None

    def test_active_conditional_keeps_its_condition(self, app):
        from aot.databases.models import ConditionalConditions
        with app.app_context():
            parent, child = _rows(activated=True)
            msgs = _call(_form(app, child, parent))
            assert msgs['error'] and not msgs['success']
            assert ConditionalConditions.query.filter_by(unique_id=child).first() is not None

    def test_unknown_condition_is_an_error_not_a_crash(self, app):
        with app.app_context():
            msgs = _call(_form(app, 'no-such-id', 'whatever'))
            assert msgs['error'] == ['조건을 찾을 수 없습니다.']

    def test_scope_is_judged_on_the_conditions_own_parent(self, app, monkeypatch):
        from aot.aot_flask.access import scope
        from aot.databases.models import ConditionalConditions
        asked = []
        monkeypatch.setattr(scope, 'can_operate_device', lambda uid: asked.append(uid) or False)
        with app.app_context():
            parent, child = _rows()
            msgs = _call(_form(app, child, 'a-conditional-the-user-may-operate'))
            assert asked == [parent]
            assert msgs['error'] == [scope.deny_message()]
            assert ConditionalConditions.query.filter_by(unique_id=child).first() is not None
