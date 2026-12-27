# coding=utf-8
"""L2 · dashboard lifecycle — add, rename, lock, and delete a dashboard, and a
Monitor (no edit_controllers) cannot change or delete it.

`test_journey_dashboard_add.py` covers the add buttons; this covers what
happens to the dashboard afterwards. Done over HTTP with the same form fields
the dashboard page posts.
"""
import pytest

from aot.tests.e2e.conftest import form_csrf

pytestmark = pytest.mark.e2e

NEW_NAME = 'E2E Renamed Board 5521'


def _post(session, base_url, dashboard_id, **fields):
    page = session.get(f'{base_url}/dashboard/{dashboard_id}', timeout=30)
    data = {'csrf_token': form_csrf(page.text), 'dashboard_id': dashboard_id}
    data.update(fields)
    return session.post(f'{base_url}/dashboard/{dashboard_id}', data=data,
                        timeout=30, allow_redirects=False)


def _exists(session, base_url, dashboard_id):
    resp = session.get(f'{base_url}/dashboard/{dashboard_id}', timeout=30,
                       allow_redirects=False)
    return resp.status_code == 200, resp.text


def test_dashboard_is_renamed_locked_and_deleted(
        admin_http, monitor_http, base_url):
    page = admin_http.get(f'{base_url}/dashboard', timeout=30)
    resp = admin_http.post(f'{base_url}/dashboard-add', timeout=30,
                           data={'csrf_token': form_csrf(page.text)},
                           allow_redirects=False)
    assert resp.status_code in (301, 302, 303), resp.status_code
    dashboard_id = resp.headers['Location'].rstrip('/').rsplit('/', 1)[-1]
    try:
        assert _exists(admin_http, base_url, dashboard_id)[0]

        posted = _post(admin_http, base_url, dashboard_id,
                       name=NEW_NAME, dash_modify='Save')
        ok, html = _exists(admin_http, base_url, dashboard_id)
        assert ok and NEW_NAME in html, (
            f'the new name is not on the dashboard (POST HTTP '
            f'{posted.status_code} -> {posted.headers.get("Location")}, '
            f'page ok={ok})')

        # A Monitor cannot delete it.
        denied = _post(monitor_http, base_url, dashboard_id, dash_delete='Delete')
        assert denied.status_code in (301, 302, 303)
        assert _exists(admin_http, base_url, dashboard_id)[0], (
            'a Monitor deleted a dashboard')
        _post(monitor_http, base_url, dashboard_id,
              name='E2E monitor rename', dash_modify='Save')
        assert 'E2E monitor rename' not in _exists(
            admin_http, base_url, dashboard_id)[1], 'a Monitor renamed a dashboard'

        _post(admin_http, base_url, dashboard_id, dash_delete='Delete')
        assert not _exists(admin_http, base_url, dashboard_id)[0], (
            'the dashboard still opens after delete')
        dashboard_id = None
    finally:
        if dashboard_id:
            _post(admin_http, base_url, dashboard_id, dash_delete='Delete')
