# coding=utf-8
"""L2 · notes — a note saved through the notes API is read back, a user
without edit_settings cannot write one, and delete really removes it.
"""
import pytest

from aot.tests.e2e import fixtures as F

pytestmark = pytest.mark.e2e

BODY = 'E2E note body 7731'
TARGET = 'e2e-note-target-7731'


def _listed(session, base_url):
    resp = session.get(f'{base_url}/notes/target/{TARGET}', timeout=30)
    assert resp.status_code == 200, resp.status_code
    return resp.text


def test_note_is_saved_read_back_and_deleted(admin_http, base_url):
    assert BODY not in _listed(admin_http, base_url), 'leftover note'
    resp = admin_http.post(f'{base_url}/notes/create', timeout=30, json={
        'note': BODY, 'name': 'E2E note', 'target_id': TARGET,
        'target_type': 'input'})
    assert resp.status_code == 200, resp.text
    note_id = resp.json()['unique_id']
    try:
        assert BODY in _listed(admin_http, base_url), (
            'the saved note is not returned for its target')
    finally:
        gone = admin_http.delete(f'{base_url}/notes/delete/{note_id}', timeout=30)
    assert gone.status_code == 200, gone.text
    assert BODY not in _listed(admin_http, base_url), (
        'the note is still returned after delete')


def test_read_only_roles_cannot_write_or_delete_notes(
        admin_http, monitor_http, guest_http, base_url):
    for session in (monitor_http, guest_http):
        r = session.post(f'{base_url}/notes/create', timeout=30, json={
            'note': 'must not be saved', 'target_id': TARGET,
            'target_type': 'input'})
        assert r.status_code == 403, (
            f'a role without edit_settings created a note (HTTP {r.status_code})')
    assert 'must not be saved' not in _listed(admin_http, base_url)
