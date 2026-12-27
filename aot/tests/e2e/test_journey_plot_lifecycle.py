# coding=utf-8
"""L2 · plots — create a plot, see it listed, end it, see it leave the active list.

Why: test_journey_plots only checks the seeded plot is listed. A plot that saves
but never shows, or an "end" that leaves it active, silently corrupts everything
built on a plot (journal, targets, resource totals). Ending keeps the row and
writes an end date, so there is no delete; the name carries a run suffix so a
re-run against the same stack does not collide with an earlier probe.
A Monitor must not be able to create one.
"""
import uuid

import pytest

from aot.tests.e2e.conftest import csrf_headers
from aot.utils.timekit import utc_now

pytestmark = pytest.mark.e2e

_JSON = {'Accept': 'application/json'}


def _poly(lon, lat, size=0.0006):
    return {'type': 'Feature', 'properties': {}, 'geometry': {
        'type': 'Polygon', 'coordinates': [[
            [lon, lat], [lon + size, lat], [lon + size, lat + size],
            [lon, lat + size], [lon, lat]]]}}


def _active(session, base_url):
    resp = session.get(f'{base_url}/api/geo/plots', headers=_JSON, timeout=60)
    assert resp.status_code == 200, resp.text
    return resp.json()['plots']


def test_a_plot_can_be_created_and_ended(admin_http, monitor_http, base_url):
    headers = dict(_JSON, **csrf_headers(admin_http, base_url))
    existing = _active(admin_http, base_url)
    assert existing, 'no active plot to learn the map id from'
    map_uuid = existing[0]['geo_id']
    name = f'E2E Probe Plot {uuid.uuid4().hex[:8]}'
    payload = {'map_uuid': map_uuid, 'name': name, 'subject': 'E2E Probe Crop',
               'kind': 'vegetation',
               'started_on': utc_now().strftime('%Y-%m-%d'),
               'feature': _poly(127.0040, 37.0040)}

    denied = monitor_http.post(
        f'{base_url}/api/geo/plot', timeout=60,
        headers=dict(_JSON, **csrf_headers(monitor_http, base_url)),
        json=payload)
    assert denied.status_code in (401, 403) or not denied.json().get('ok'), (
        'a Monitor created a plot')

    resp = admin_http.post(f'{base_url}/api/geo/plot', headers=headers,
                           timeout=60, json=payload)
    assert resp.status_code == 200 and resp.json()['ok'], resp.text
    plot_id = resp.json()['plot']['unique_id']

    listed = [p for p in _active(admin_http, base_url)
              if p['unique_id'] == plot_id]
    assert listed and listed[0]['active'], 'the new plot is not in the list'
    assert listed[0]['name'] == name

    resp = admin_http.post(f'{base_url}/api/geo/plot/{plot_id}/end',
                           headers=headers, timeout=60,
                           json={'reason': 'harvested'})
    assert resp.status_code == 200 and resp.json()['ok'], resp.text
    ended = resp.json()['plot']
    assert ended['active'] is False and ended['ended_on'], (
        'end did not write an end date')
    assert not [p for p in _active(admin_http, base_url)
                if p['unique_id'] == plot_id], (
        'an ended plot is still in the active list')
