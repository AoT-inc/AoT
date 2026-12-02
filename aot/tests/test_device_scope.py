# coding=utf-8
"""장치 연결 키(`device` 스코프) — 읽기 전용 + 출력 조작만 (장치화 계획 D3).

다른 AoT(상위)가 이 서버를 하위 장치로 붙일 때 줄 키다. 예전에는 `full`(설정까지
바꿀 수 있음)과 `readonly`(출력도 못 켬) 둘뿐이라, 출력을 맡기려면 설정 변경 권한까지
함께 넘겨야 했다.

지키는 것:
- 판정은 **읽기 전용으로 시작한다**(`is_readonly` 참). MCP 처럼 "읽기 전용인가" 만 보는
  곳은 따로 고치지 않아도 좁은 쪽으로 간다 — 스코프 강제가 두 곳(요청 가드·MCP)이라
  한 곳만 고치면 뚫리는 문제(ops-archive 「스코프는 두 곳에서」)를 구조로 피한다.
- 요청 가드는 `POST /api/outputs/<id>` 하나만 통과시킨다. 같은 출력 경로라도 하위 경로·
  다른 메서드, 다른 POST 는 막는다.
- 발급 화면에서 고를 수 있고, 발급 값이 그대로 저장된다.
"""
import base64

import pytest

from aot.databases.models.user_api_key import (SCOPE_DEVICE, SCOPE_FULL, SCOPE_READONLY,
                                               SCOPES, UserAPIKey, device_scope_allows)


# ---------------------------------------------------------------------------
# 어휘·판정
# ---------------------------------------------------------------------------

def test_device_is_a_known_scope_that_reads_as_readonly():
    assert SCOPE_DEVICE == 'device' and SCOPE_DEVICE in SCOPES
    row = UserAPIKey()
    row.scope = SCOPE_DEVICE
    assert row.is_readonly is True
    assert row.is_device_link is True
    for other in (SCOPE_FULL, SCOPE_READONLY):
        row.scope = other
        assert row.is_device_link is False


@pytest.mark.parametrize('method, path, allowed', [
    ('POST', '/api/outputs/0f9cb5d5-cd82-4ddf-8828-c5a786860009', True),
    ('post', '/api/outputs/abc/', True),
    ('PUT', '/api/outputs/abc', False),
    ('DELETE', '/api/outputs/abc', False),
    ('POST', '/api/outputs/', False),
    ('POST', '/api/outputs/abc/extra', False),
    ('POST', '/api/inputs/abc/force-measurement', False),
    ('POST', '/api/settings/users', False),
    ('POST', '/settings/users', False),
    ('POST', '/api/outputs/abc?x=1', False),   # request.path 에는 쿼리가 없다 — 섞여 오면 거절
    ('POST', '', False),
    (None, None, False),
])
def test_device_scope_allows_only_single_output_operation(method, path, allowed):
    assert device_scope_allows(method, path) is allowed


# ---------------------------------------------------------------------------
# 요청 가드 — 실제 키, 가짜 라우트
# ---------------------------------------------------------------------------

@pytest.fixture()
def guarded(tmp_path):
    import flask_login
    from flask import Flask

    from aot.aot_flask.app import register_api_key_scope_guard
    from aot.aot_flask.extensions import db
    import aot.databases.models  # noqa: F401
    from aot.databases.models import Role, User

    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite:///{}'.format(tmp_path / 'g.db'),
                      SQLALCHEMY_TRACK_MODIFICATIONS=False, SECRET_KEY='x', TESTING=True)
    db.init_app(app)
    register_api_key_scope_guard(app)
    lm = flask_login.LoginManager()
    lm.init_app(app)

    @lm.request_loader
    def _load(req):
        try:
            return User.find_by_api_key(base64.b64decode(req.headers.get('X-API-KEY')))
        except Exception:
            return None

    for rule, name in (('/api/outputs/<uid>', 'out_one'), ('/api/outputs/<uid>/extra', 'out_extra'),
                       ('/api/settings/users', 'settings'), ('/api/outputs', 'out_list')):
        app.add_url_rule(rule, name, lambda **kw: ('ok', 200),
                         methods=['GET', 'POST', 'PUT', 'DELETE'])

    with app.app_context():
        db.create_all()
        role = Role(name='Admin', edit_controllers=True, view_settings=True)
        db.session.add(role)
        db.session.commit()
        keys = {}
        for scope in (SCOPE_FULL, SCOPE_READONLY, SCOPE_DEVICE):
            u = User(name='u_' + scope, email=scope + '@example.com', role_id=role.id)
            db.session.add(u)
            db.session.flush()
            keys[scope] = base64.b64encode(u.issue_api_key(scope, scope)).decode()
        db.session.commit()
        stored = {r.name: r.scope for r in UserAPIKey.query.all()}
    yield app.test_client(), keys, stored


def _call(client, key, method, path):
    return client.open(path, method=method, headers={'X-API-KEY': key}).status_code


def test_issued_device_key_keeps_its_scope(guarded):
    _client, _keys, stored = guarded
    assert stored == {'full': 'full', 'readonly': 'readonly', 'device': 'device'}


def test_device_key_may_operate_an_output(guarded):
    client, keys, _ = guarded
    assert _call(client, keys['device'], 'POST', '/api/outputs/abc') == 200


@pytest.mark.parametrize('method, path', [
    ('POST', '/api/settings/users'),
    ('POST', '/api/outputs/abc/extra'),
    ('PUT', '/api/outputs/abc'),
    ('DELETE', '/api/outputs/abc'),
    ('POST', '/api/outputs'),
])
def test_device_key_is_refused_everything_else_that_writes(guarded, method, path):
    client, keys, _ = guarded
    assert _call(client, keys['device'], method, path) == 403


def test_device_key_reads_like_readonly(guarded):
    client, keys, _ = guarded
    assert _call(client, keys['device'], 'GET', '/api/outputs') == 200
    assert _call(client, keys['device'], 'GET', '/api/settings/users') == 200


def test_readonly_key_still_cannot_operate_an_output(guarded):
    """장치 예외가 읽기 전용 키로 새면 안 된다."""
    client, keys, _ = guarded
    assert _call(client, keys['readonly'], 'POST', '/api/outputs/abc') == 403
    assert _call(client, keys['full'], 'POST', '/api/settings/users') == 200


# ---------------------------------------------------------------------------
# MCP — 고치지 않아도 좁은 쪽으로 간다
# ---------------------------------------------------------------------------

def test_mcp_treats_a_device_key_as_read_only(tmp_path):
    from flask import Flask

    from aot.aot_flask.extensions import db
    import aot.databases.models  # noqa: F401
    from aot.databases.models import Role, User
    from aot.tools import mcp_auth

    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite:///{}'.format(tmp_path / 'm.db'),
                      SQLALCHEMY_TRACK_MODIFICATIONS=False)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        role = Role(name='Editor', edit_controllers=True, edit_users=False)
        db.session.add(role)
        db.session.commit()
        user = User(name='parent-link', email='p@example.com', role_id=role.id)
        db.session.add(user)
        db.session.commit()
        raw = user.issue_api_key('parent AoT', SCOPE_DEVICE)
        db.session.commit()
        _u, row = User.resolve_api_key(raw)
        info = mcp_auth._role_for(user, row)
        assert mcp_auth.role_can_write(info) is False
        assert info.read_only is True
        db.session.remove()


def test_the_issue_form_offers_the_device_choice():
    from aot.aot_flask.forms import forms_settings
    src = open(forms_settings.__file__, encoding='utf-8').read()
    assert "('device', lazy_gettext('Device link (read + output control)'))" in src
