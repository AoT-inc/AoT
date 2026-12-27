# coding=utf-8
"""장치 화면(`/device` 와 그 읽기 경로)은 조작할 수 없는 장치를 감춘다.

판정은 `scope.can_operate_device` 하나다(`page_input` 이 탭을 거르는 것과 같은 줄).
네 경우를 모두 본다: 그룹 안, 그룹 밖, 면제, 그룹이 하나도 없는 설치.
정보 격리가 아니다 — 입력·출력·그래프·대시보드의 조회는 건드리지 않는다.
"""
import contextlib
import uuid

import pytest

from aot.config import ProdConfig

MODULE = 'device_remote_aot'


@pytest.fixture
def app(tmp_path):
    from aot.aot_flask.app import create_app
    from aot.aot_flask.extensions import db

    class _Config(ProdConfig):
        SQLALCHEMY_DATABASE_URI = 'sqlite:///%s' % (tmp_path / 'hide.db')
        TESTING = True
        WTF_CSRF_ENABLED = False

    application = create_app(config=_Config)
    with application.app_context():
        db.create_all()
        from aot.databases.models import Misc
        if Misc.query.first() is None:
            db.session.add(Misc())
            db.session.commit()
        yield application
        db.session.remove()


class World(object):
    """탭 둘(A: 그룹 g1 만, B: 미지정)에 장치 하나씩, 사용자 셋(안·밖·면제)."""

    def __init__(self, with_grants=True):
        from aot.aot_flask.extensions import db
        from aot.databases.models import CustomController, Role, Tab, User
        from aot.databases.models.user_group import (
            GroupGrant, LEVEL_OPERATE, UserGroup, UserGroupMember)
        self.db = db
        role = Role(name='HideEditor', edit_controllers=True, bypass_group_scope=False)
        admin = Role(name='HideAdmin', edit_controllers=True, bypass_group_scope=True)
        db.session.add_all([role, admin])
        db.session.flush()
        self.users = {}
        for name, r in (('inside', role), ('outside', role), ('root', admin)):
            u = User(name=name, role_id=r.id, is_enabled=True)
            db.session.add(u)
            db.session.flush()
            self.users[name] = u
        self.tab_a = Tab(name='A', page_type='device', position=0)
        self.tab_b = Tab(name='B', page_type='device', position=1)
        db.session.add_all([self.tab_a, self.tab_b])
        db.session.flush()
        self.hidden = self._device('Hidden One', self.tab_a.unique_id, 0)
        self.open = self._device('Open Two', self.tab_b.unique_id, 1)
        if with_grants:
            g1 = UserGroup(name='g1')
            db.session.add(g1)
            db.session.flush()
            db.session.add(UserGroupMember(group_uuid=g1.unique_id,
                                           user_uuid=self.users['inside'].unique_id))
            db.session.add(GroupGrant(group_uuid=g1.unique_id, resource_type='tab',
                                      resource_uuid=self.tab_a.unique_id,
                                      level=LEVEL_OPERATE))
        db.session.commit()

    def _device(self, name, tab_id, y):
        from aot.databases.models import CustomController
        row = CustomController(unique_id=str(uuid.uuid4()), name=name, device=MODULE,
                               tab_id=tab_id, position_y=y)
        self.db.session.add(row)
        self.db.session.flush()
        return row


_ACTING = {}


@contextlib.contextmanager
def logged_in(user):
    """이 사용자가 요청을 낸 것으로 본다 — 스코프의 신원 해석만 바꾼다(화면 렌더가
    쓰는 `current_user` 는 건드리지 않는다)."""
    from flask import g
    if hasattr(g, '_aot_scope_cache'):
        del g._aot_scope_cache
    _ACTING['user'] = user
    try:
        yield
    finally:
        _ACTING.pop('user', None)


@pytest.fixture
def client(app, monkeypatch):
    import aot.aot_flask.utils.utils_general as ug
    from aot.aot_flask.access import scope
    monkeypatch.setattr(ug, 'user_has_permission', lambda *a, **k: True)
    monkeypatch.setattr(scope, '_resolve_user',
                        lambda user=None: user if user is not None else _ACTING.get('user'))
    app.config['LOGIN_DISABLED'] = True
    with app.test_request_context():
        pass
    yield app.test_client()
    app.config['LOGIN_DISABLED'] = False


def _get(app, client, user, url):
    with app.test_request_context():
        pass
    with logged_in(user):
        return client.get(url)


def _post(app, client, user, url, payload):
    with logged_in(user):
        return client.post(url, json=payload)


@pytest.mark.parametrize('who, sees_hidden', [
    ('inside', True), ('outside', False), ('root', True)])
def test_page_lists_only_devices_the_user_can_operate(app, client, who, sees_hidden):
    w = World()
    resp = _get(app, client, w.users[who], '/device')
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert ('gs-id="%s"' % w.open.unique_id) in text
    assert (('gs-id="%s"' % w.hidden.unique_id) in text) is sees_hidden
    assert (w.hidden.name in text) is sees_hidden


def test_page_shows_everything_when_no_grants_exist(app, client):
    w = World(with_grants=False)
    text = _get(app, client, w.users['outside'], '/device').get_data(as_text=True)
    assert 'gs-id="%s"' % w.hidden.unique_id in text
    assert 'gs-id="%s"' % w.open.unique_id in text


@pytest.mark.parametrize('suffix', ['summary', 'values', 'candidates'])
@pytest.mark.parametrize('who, status', [('inside', 200), ('outside', 404), ('root', 200)])
def test_read_routes_answer_404_like_an_unknown_device(app, client, who, status, suffix):
    w = World()
    resp = _get(app, client, w.users[who], '/device/%s/%s' % (w.hidden.unique_id, suffix))
    assert resp.status_code == status
    if status == 404:
        unknown = _get(app, client, w.users[who], '/device/%s/%s' % (uuid.uuid4(), suffix))
        assert (unknown.status_code, unknown.get_json()) == (404, resp.get_json())
    # 감추지 않은 장치는 누구에게나 열린다.
    ok = _get(app, client, w.users[who], '/device/%s/%s' % (w.open.unique_id, suffix))
    assert ok.status_code == 200


def test_candidates_leave_out_hidden_devices(app, client):
    w = World()
    names = lambda who: [d['name'] for d in _get(  # noqa: E731
        app, client, w.users[who],
        '/device/%s/candidates' % w.open.unique_id).get_json()['devices']]
    assert 'Hidden One' not in names('outside')
    assert 'Hidden One' in names('inside')


def test_convert_plan_hides_like_unknown(app, client):
    w = World()
    resp = _get(app, client, w.users['outside'], '/device/%s/convert/plan' % w.hidden.unique_id)
    assert resp.status_code == 404
    assert resp.get_json()['message'] == 'Device not found'


def test_connection_get_hides_like_unknown_and_post_is_still_403(app, client):
    w = World()
    url = '/api/device/%s/connection' % w.hidden.unique_id
    resp = _get(app, client, w.users['outside'], url)
    unknown = _get(app, client, w.users['outside'], '/api/device/%s/connection' % uuid.uuid4())
    assert (resp.status_code, resp.get_json()) == (unknown.status_code, unknown.get_json())
    assert _post(app, client, w.users['outside'], url, {'values': {}}).status_code == 403


@pytest.mark.parametrize('verb', ['link', 'unlink'])
def test_link_and_unlink_are_refused_before_any_side_effect(app, client, verb):
    from aot.databases.models import DeviceMember
    w = World()
    # 밖 사람이 감춘 장치에 열린 장치를 연결하려 한다.
    resp = _post(app, client, w.users['outside'], '/device/%s/%s' % (w.hidden.unique_id, verb),
                 {'type': 'device', 'id': w.open.unique_id})
    assert resp.status_code == 403
    # 반대로 열린 장치에 감춘 장치를 붙이는 것도 막는다(붙는 쪽도 조작 대상이다).
    resp = _post(app, client, w.users['outside'], '/device/%s/%s' % (w.open.unique_id, verb),
                 {'type': 'device', 'id': w.hidden.unique_id})
    assert resp.status_code == 403
    assert DeviceMember.query.count() == 0
    # 안 사람·면제는 통과한다.
    for who in ('inside', 'root'):
        resp = _post(app, client, w.users[who], '/device/%s/link' % w.open.unique_id,
                     {'type': 'device', 'id': w.hidden.unique_id})
        assert resp.status_code == 200, resp.get_json()
        _post(app, client, w.users[who], '/device/%s/unlink' % w.open.unique_id,
              {'type': 'device', 'id': w.hidden.unique_id})


def test_layout_save_by_outsider_never_moves_a_hidden_device(app, client):
    from aot.databases.models import CustomController
    w = World()
    extra = w._device('Open Three', w.tab_b.unique_id, 2)
    w.db.session.commit()
    hidden_y = w.hidden.position_y
    # 밖 사람은 보이는 둘의 순서만 바꾼다(감춘 장치는 목록에 없다). 서버가 받더라도 무시한다.
    payload = [{'id': extra.unique_id, 'y': 0}, {'id': w.open.unique_id, 'y': 1},
               {'id': w.hidden.unique_id, 'y': 2}]
    assert _post(app, client, w.users['outside'], '/save_device_layout', payload).data == b'success'
    ys = {d.name: d.position_y for d in CustomController.query.all()}
    assert ys['Hidden One'] == hidden_y
    assert ys['Open Three'] < ys['Open Two']
    assert ys['Open Three'] != ys['Hidden One'] != ys['Open Two']


def test_layout_save_without_grants_renumbers_as_before(app, client):
    from aot.databases.models import CustomController
    w = World(with_grants=False)
    payload = [{'id': w.open.unique_id, 'y': 0}, {'id': w.hidden.unique_id, 'y': 1}]
    _post(app, client, w.users['outside'], '/save_device_layout', payload)
    ys = {d.name: d.position_y for d in CustomController.query.all()}
    assert (ys['Open Two'], ys['Hidden One']) == (0, 1)
