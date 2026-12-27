# coding=utf-8
"""L2 · users — an admin can add a user, that user can sign in, and deletion
really closes the account.

Why: accounts are the access boundary. If "add" saves a row nobody can log in
with, or "delete" leaves the login working, nothing else about permissions can
be trusted. Done over HTTP with the same forms the Users page posts.
An editor (no edit_users) must not be able to delete anyone.
"""
import re

import pytest
import requests

from aot.tests.e2e.conftest import _login, _tracked, form_csrf

pytestmark = pytest.mark.e2e

LOGIN_NAME = 'e2etempuser'
LOGIN_PASS = 'E2e-temp-pass-9183'
DISPLAY = 'E2E Temp Person'


def _users_html(admin_http, base_url):
    resp = admin_http.get(f'{base_url}/settings/users', timeout=60)
    assert resp.status_code == 200
    return resp.text


def _uid_of(html, display):
    m = re.search(
        r'data-open-detail="user"\s+data-uid="([^"]+)"\s+data-drawer-title="[^"]*'
        + re.escape(display), html)
    return m.group(1) if m else None


def _can_log_in(base_url):
    session = _tracked(requests.Session())
    resp = _login(session, base_url, LOGIN_NAME, LOGIN_PASS)
    return resp.status_code == 200 and '/login' not in resp.url


def _delete(session, base_url, uid):
    html = _users_html(session, base_url)
    return session.post(f'{base_url}/settings/users_submit', timeout=60, data={
        'csrf_token': form_csrf(html), 'user_id': uid, 'user_delete': '1'})


def test_added_user_can_log_in_and_deletion_closes_the_account(
        admin_http, editor_http, base_url):
    html = _users_html(admin_http, base_url)
    assert _uid_of(html, DISPLAY) is None, 'leftover user from an earlier run'

    uid = None
    try:
        resp = admin_http.post(f'{base_url}/settings/users', timeout=60, data={
            'csrf_token': form_csrf(html), 'user_add': '1',
            'user_name': LOGIN_NAME, 'full_name': DISPLAY,
            'email': 'e2e-temp-user@example.com',
            'password_new': LOGIN_PASS, 'password_repeat': LOGIN_PASS,
            'addRole': 'Monitor', 'theme': 'light'})
        assert resp.status_code == 200

        uid = _uid_of(_users_html(admin_http, base_url), DISPLAY)
        assert uid, 'the new user does not appear on the Users page'
        assert _can_log_in(base_url), 'the new user cannot log in'

        # An editor lacks edit_users: the delete must be refused, user stays.
        _delete(editor_http, base_url, uid)
        assert _uid_of(_users_html(admin_http, base_url), DISPLAY) == uid, (
            'an editor deleted a user without edit_users')

        resp = _delete(admin_http, base_url, uid)
        assert resp.status_code == 200
        assert not resp.json()['data']['messages']['error'], resp.text
        assert _uid_of(_users_html(admin_http, base_url), DISPLAY) is None, (
            'deleted user is still listed')
        uid = None
        assert not _can_log_in(base_url), 'deleted user can still log in'
    finally:
        if uid:
            _delete(admin_http, base_url, uid)
