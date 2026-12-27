# coding=utf-8
"""L2 · roles and user groups — add, edit, delete, and who may do it.

Why: roles decide what a person can do, groups decide on what. A role save that
silently drops a permission flag, or a group edit an editor can make, breaks the
access model everything else relies on. Done over HTTP with the same forms the
Users page posts; an editor (no edit_users) must be refused.
"""
import re

import pytest

from aot.tests.e2e.conftest import form_csrf

pytestmark = pytest.mark.e2e

ROLE = 'E2ERoleProbe'
GROUP = 'E2EGroupProbe'


def _users_html(session, base_url):
    resp = session.get(f'{base_url}/settings/users', timeout=60)
    assert resp.status_code == 200
    return resp.text


def _uid(html, kind, label, name):
    m = re.search(
        rf'data-open-detail="{kind}"\s+data-uid="([^"]+)"\s+data-drawer-title="'
        rf'[^"]*{label}[^"]*{re.escape(name)}', html)
    return m.group(1) if m else None


def _submit(session, base_url, **fields):
    html = _users_html(session, base_url)
    data = {'csrf_token': form_csrf(html)}
    data.update(fields)
    return session.post(f'{base_url}/settings/users_submit', data=data,
                        timeout=60)


def _checked(detail_html, flag):
    m = re.search(rf'<input[^>]*name="{flag}"[^>]*>', detail_html)
    return bool(m and 'checked' in m.group(0))


def test_role_can_be_added_edited_and_deleted(admin_http, editor_http, base_url):
    html = _users_html(admin_http, base_url)
    assert _uid(html, 'role', 'Role', ROLE) is None, 'leftover role'
    uid = None
    try:
        resp = admin_http.post(f'{base_url}/settings/users', timeout=60, data={
            'csrf_token': form_csrf(html), 'user_role_add': '1',
            'name': ROLE, 'view_logs': 'y'})
        assert resp.status_code == 200
        uid = _uid(_users_html(admin_http, base_url), 'role', 'Role', ROLE)
        assert uid, 'the new role does not appear on the Users page'

        detail = admin_http.get(
            f'{base_url}/settings/users/role_detail/{uid}', timeout=60).text
        assert _checked(detail, 'view_logs')
        assert not _checked(detail, 'view_camera')

        # Edit: drop view_logs, grant view_camera. The save replaces all flags.
        resp = _submit(admin_http, base_url, user_role_save='1', role_id=uid,
                       name=ROLE, view_camera='y')
        assert resp.status_code == 200
        assert not resp.json()['data']['messages']['error'], resp.text
        detail = admin_http.get(
            f'{base_url}/settings/users/role_detail/{uid}', timeout=60).text
        assert _checked(detail, 'view_camera'), 'granted flag was not saved'
        assert not _checked(detail, 'view_logs'), 'dropped flag stayed on'

        # An editor lacks edit_users: the delete must be refused.
        _submit(editor_http, base_url, user_role_delete='1', role_id=uid)
        assert _uid(_users_html(admin_http, base_url), 'role', 'Role', ROLE) \
            == uid, 'an editor deleted a role'

        resp = _submit(admin_http, base_url, user_role_delete='1', role_id=uid)
        assert resp.status_code == 200
        assert _uid(_users_html(admin_http, base_url), 'role', 'Role', ROLE) \
            is None, 'role still listed after delete'
        uid = None
    finally:
        if uid:
            _submit(admin_http, base_url, user_role_delete='1', role_id=uid)


def test_group_can_be_added_edited_and_deleted(admin_http, editor_http, base_url):
    html = _users_html(admin_http, base_url)
    assert _uid(html, 'group', 'Group', GROUP) is None, 'leftover group'
    uid = None
    try:
        resp = admin_http.post(f'{base_url}/settings/users', timeout=60, data={
            'csrf_token': form_csrf(html), 'user_group_add': '1',
            'name': GROUP, 'description': 'first'})
        assert resp.status_code == 200
        uid = _uid(_users_html(admin_http, base_url), 'group', 'Group', GROUP)
        assert uid, 'the new group does not appear on the Users page'

        resp = _submit(admin_http, base_url, user_group_save='1', group_id=uid,
                       name=GROUP, description='second description')
        assert resp.status_code == 200
        assert not resp.json()['data']['messages']['error'], resp.text
        detail = admin_http.get(
            f'{base_url}/settings/users/group_detail/{uid}', timeout=60).text
        assert 'second description' in detail, 'group edit was not saved'

        # An editor cannot delete a group.
        _submit(editor_http, base_url, user_group_delete='1', group_id=uid)
        assert _uid(_users_html(admin_http, base_url), 'group', 'Group',
                    GROUP) == uid, 'an editor deleted a group'

        resp = _submit(admin_http, base_url, user_group_delete='1',
                       group_id=uid)
        assert resp.status_code == 200
        assert _uid(_users_html(admin_http, base_url), 'group', 'Group',
                    GROUP) is None, 'group still listed after delete'
        uid = None
    finally:
        if uid:
            _submit(admin_http, base_url, user_group_delete='1', group_id=uid)
