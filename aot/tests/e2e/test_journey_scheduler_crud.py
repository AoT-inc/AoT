# coding=utf-8
"""L2 · scheduler — create, edit and cancel a device job through the API the UI uses.

Why: test_journey_scheduler only checks that a seeded job is drawn. If "create"
saves a job the calendar never shows, "edit" leaves the old time on the calendar,
or "cancel" leaves the job to fire later, nobody notices until a device switches
at the wrong time. The job is far in the future and targets a virtual output, so
it can never fire during the run; it is cancelled in `finally`.
Permission: a Monitor (no edit_controllers) must be refused on all three.
"""
import re
from datetime import timedelta

import pytest

from aot.tests.e2e.conftest import csrf_headers
from aot.utils.timekit import utc_now

pytestmark = pytest.mark.e2e

_JSON = {'Accept': 'application/json'}


def _output_id(session, base_url):
    html = session.get(f'{base_url}/output', timeout=60).text
    ids = re.findall(r'id="output_name_([0-9a-f-]{36})"', html)
    assert ids, 'no output on the Output page'
    return ids[0]


def _event(session, base_url, job_id):
    now = utc_now()
    resp = session.get(
        f'{base_url}/api/v1/scheduler/timeline', timeout=60, headers=_JSON,
        params={'start': (now + timedelta(days=1)).strftime('%Y-%m-%dT00:00:00'),
                'end': (now + timedelta(days=12)).strftime('%Y-%m-%dT00:00:00')})
    assert resp.status_code == 200
    for each in resp.json():
        if each.get('id') == job_id:
            return each
    return None


def test_a_job_can_be_created_edited_and_cancelled(admin_http, base_url):
    headers = dict(_JSON, **csrf_headers(admin_http, base_url))
    target = _output_id(admin_http, base_url)
    first = (utc_now() + timedelta(days=4)).strftime('%Y-%m-%dT10:00')
    job_id = uid = None
    try:
        resp = admin_http.post(
            f'{base_url}/api/v1/scheduler/propose', headers=headers, timeout=60,
            json={'action_type': 'output', 'target_id': target,
                  'params': {'state': 'on'}, 'schedule_time': first,
                  'reasoning': 'e2e scheduler probe'})
        assert resp.status_code == 201, resp.text
        job_id, uid = resp.json()['id'], resp.json()['unique_id']

        created = _event(admin_http, base_url, job_id)
        assert created, 'the new job is not on the calendar feed'

        edit_day = (utc_now() + timedelta(days=6)).strftime('%Y-%m-%d')
        resp = admin_http.put(
            f'{base_url}/api/v1/scheduler/jobs/{job_id}', headers=headers,
            timeout=60, json={'date': edit_day, 'time': '11:30'})
        assert resp.status_code == 200, resp.text
        edited = _event(admin_http, base_url, job_id)
        assert edited, 'the edited job vanished from the calendar'
        assert edited['start'] != created['start'], (
            'edit saved but the calendar still shows the old time')
        assert edited['start'] > created['start']

        resp = admin_http.delete(
            f'{base_url}/api/v1/scheduler/jobs/{job_id}', headers=headers,
            timeout=60)
        assert resp.status_code == 200, resp.text
        assert _event(admin_http, base_url, job_id) is None, (
            'a cancelled job is still on the calendar')
        job_id = None
    finally:
        if job_id:
            admin_http.delete(f'{base_url}/api/v1/scheduler/jobs/{job_id}',
                              headers=headers, timeout=60)


def test_a_monitor_cannot_create_edit_or_cancel_a_job(
        admin_http, monitor_http, base_url):
    admin_headers = dict(_JSON, **csrf_headers(admin_http, base_url))
    mon_headers = dict(_JSON, **csrf_headers(monitor_http, base_url))
    target = _output_id(admin_http, base_url)
    when = (utc_now() + timedelta(days=4)).strftime('%Y-%m-%dT10:00')

    denied = monitor_http.post(
        f'{base_url}/api/v1/scheduler/propose', headers=mon_headers, timeout=60,
        json={'action_type': 'output', 'target_id': target,
              'params': {'state': 'on'}, 'schedule_time': when})
    assert denied.status_code == 403, 'a Monitor created a job'

    resp = admin_http.post(
        f'{base_url}/api/v1/scheduler/propose', headers=admin_headers,
        timeout=60, json={'action_type': 'output', 'target_id': target,
                          'params': {'state': 'on'}, 'schedule_time': when,
                          'reasoning': 'e2e scheduler perm probe'})
    assert resp.status_code == 201, resp.text
    job_id = resp.json()['id']
    try:
        edit = monitor_http.put(
            f'{base_url}/api/v1/scheduler/jobs/{job_id}', headers=mon_headers,
            timeout=60, json={'time': '12:00'})
        assert edit.status_code == 403, 'a Monitor edited a job'
        cancel = monitor_http.delete(
            f'{base_url}/api/v1/scheduler/jobs/{job_id}', headers=mon_headers,
            timeout=60)
        assert cancel.status_code == 403, 'a Monitor cancelled a job'
        assert _event(admin_http, base_url, job_id), 'job lost after the refusals'
    finally:
        admin_http.delete(f'{base_url}/api/v1/scheduler/jobs/{job_id}',
                          headers=admin_headers, timeout=60)
