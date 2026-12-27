# coding=utf-8
"""L2 · api-key (issued for the editor account) — a user API key works, a read-only key cannot write, and a
revoked key stops working.

Keys are the credential external AI/MCP clients hold. Three promises:
issued key authenticates; `readonly` scope really blocks writes (the guard sits
in front of every route); revoke cuts the key off. Uses a fresh login for the
issue step because issuing requires a fresh (password-entered) session.
"""
import re

import pytest
import requests

from aot.tests.e2e import fixtures as F
from aot.tests.e2e.conftest import _login, _tracked, form_csrf

pytestmark = pytest.mark.e2e

KEY_ACCEPT = {'Accept': 'application/vnd.aot.v1+json'}


def _editor_uid(session, base_url):
    html = session.get(f'{base_url}/settings/users', timeout=60).text
    m = re.search(
        r'data-open-detail="user"\s+data-uid="([^"]+)"\s+data-drawer-title="[^"]*'
        + re.escape(F.EDITOR_USER), html)
    assert m, 'editor user not found on the Users page'
    return m.group(1), html


def _issue(session, base_url, uid, html, scope, name):
    resp = session.post(f'{base_url}/settings/users_submit', timeout=60, data={
        'csrf_token': form_csrf(html), 'user_id': uid, 'user_generate_api_key': '1',
        'api_key_name': name, 'api_key_scope': scope,
        'api_key_tool_profile': 'operations'})
    assert resp.status_code == 200, resp.text
    data = resp.json()['data']
    assert not data['messages']['error'], data['messages']
    assert data['generated_api_key'], 'no key returned'
    return data['generated_api_key']


def test_api_key_scope_and_revoke(base_url):
    admin = _tracked(requests.Session())
    resp = _login(admin, base_url, F.ADMIN_USER, F.ADMIN_PASS)
    assert '/login' not in resp.url
    uid, html = _editor_uid(admin, base_url)

    key = _issue(admin, base_url, uid, html, 'readonly', 'e2e-readonly')
    anon = requests.Session()
    headers = dict(KEY_ACCEPT, **{'X-API-KEY': key})

    read = anon.get(f'{base_url}/api/inputs/', headers=headers, timeout=60)
    assert read.status_code == 200, f'issued key rejected: {read.status_code}'

    write = anon.post(f'{base_url}/notes/create', headers=headers, timeout=60,
                      json={'note': 'e2e must not be written'})
    assert write.status_code == 403, (
        f'a read-only key was allowed to write (HTTP {write.status_code})')

    # Revoke: the key id comes from the user's detail drawer.
    detail = admin.get(f'{base_url}/settings/users/detail/{uid}', timeout=60).text
    ids = re.findall(r'data-revoke-key="([^"]+)"', detail)
    assert ids, 'no revocable key listed in the user drawer'
    for key_id in ids:
        r = admin.post(f'{base_url}/settings/users_submit', timeout=60, data={
            'csrf_token': form_csrf(html), 'user_id': uid,
            'user_revoke_api_key': '1', 'api_key_id': key_id})
        assert r.status_code == 200

    after = anon.get(f'{base_url}/api/inputs/', headers=headers, timeout=60)
    assert after.status_code == 401, (
        f'a revoked key still works (HTTP {after.status_code})')
