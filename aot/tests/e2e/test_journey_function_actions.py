# coding=utf-8
"""L2 · Conditional / Trigger — add and remove conditions and actions.

Why: a function is only as good as what it does when it fires. test_journey_
function_crud covers adding and deleting the function card; the rows inside it
(a Conditional's conditions, the actions of a Conditional or Trigger) are posted
through the same `/function_submit` and have no coverage. An add that reports
success but stores nothing, or a delete that errors, leaves a function that
fires the wrong thing or cannot be cleaned up.
Each test makes its own function so the seeded one is untouched, and deletes it
in `finally`. The daemon may be absent (an error about it is expected and
ignored); the saved rows are read back from the options fragment the page loads.
"""
import re
from html.parser import HTMLParser

import pytest

from aot.tests.e2e.conftest import csrf_headers, form_csrf

pytestmark = pytest.mark.e2e

ACTION = 'create_log_line'   # needs no device, no dependency install


def _function_ids(session, base_url):
    html = session.get(f'{base_url}/function', timeout=60).text
    return html, set(re.findall(r'name="function_id"[^>]*value="([^"]+)"', html))


def _submit(session, base_url, html, **fields):
    data = {'csrf_token': form_csrf(html)}
    data.update(fields)
    resp = session.post(f'{base_url}/function_submit', data=data, timeout=60,
                        headers=csrf_headers(session, base_url))
    return resp


def _options(session, base_url, function_id):
    return session.get(
        f'{base_url}/function?function_type=options&function_id={function_id}',
        timeout=60).text


def _make_function(session, base_url, function_type):
    html, before = _function_ids(session, base_url)
    resp = _submit(session, base_url, html, function_type=function_type,
                   function_add='1')
    assert resp.status_code == 200, resp.text[:200]
    function_id = resp.json()['data'].get('function_id')
    assert function_id and function_id not in before, (
        f'no new {function_type} function: {resp.text[:200]}')
    return html, function_id


def _drop_function(session, base_url, html, function_id):
    fresh, _ = _function_ids(session, base_url)
    _submit(session, base_url, fresh, function_id=function_id,
            function_delete='1')


def test_conditional_action_can_be_added_and_deleted(admin_http, base_url):
    html, fid = _make_function(admin_http, base_url, 'conditional_conditional')
    try:
        resp = _submit(admin_http, base_url, html, device_id=fid,
                       function_type='conditional_conditional',
                       action_type=ACTION, add_action='1')
        data = resp.json()['data']
        aid = data.get('action_id')
        assert aid, f'add_action stored no action: {data["messages"]}'
        assert aid in _options(admin_http, base_url, fid), (
            'the new action is not in the function options')

        resp = _submit(admin_http, base_url, html, device_id=fid, action_id=aid,
                       function_type='conditional_conditional',
                       delete_action='1')
        assert resp.status_code == 200
        assert aid not in _options(admin_http, base_url, fid), (
            'the action is still listed after delete')
    finally:
        _drop_function(admin_http, base_url, html, fid)


def test_trigger_action_can_be_added_and_deleted(admin_http, base_url):
    html, fid = _make_function(admin_http, base_url, 'trigger_timer_daily_time_point')
    try:
        resp = _submit(admin_http, base_url, html, device_id=fid,
                       function_type='trigger_timer_daily_time_point',
                       action_type=ACTION, add_action='1')
        aid = resp.json()['data'].get('action_id')
        assert aid, f'add_action stored no action: {resp.text[:300]}'
        assert aid in _options(admin_http, base_url, fid)

        _submit(admin_http, base_url, html, device_id=fid, action_id=aid,
                function_type='trigger_timer_daily_time_point',
                delete_action='1')
        assert aid not in _options(admin_http, base_url, fid)
    finally:
        _drop_function(admin_http, base_url, html, fid)


def test_conditional_condition_can_be_added(admin_http, base_url):
    html, fid = _make_function(admin_http, base_url, 'conditional_conditional')
    try:
        resp = _submit(admin_http, base_url, html, function_id=fid,
                       function_type='conditional_conditional',
                       condition_type='measurement', add_condition='1')
        cid = resp.json()['data'].get('condition_id')
        assert cid, f'add_condition stored nothing: {resp.text[:300]}'
        assert cid in _options(admin_http, base_url, fid)
    finally:
        _drop_function(admin_http, base_url, html, fid)


def test_conditional_condition_can_be_deleted(admin_http, base_url):
    html, fid = _make_function(admin_http, base_url, 'conditional_conditional')
    try:
        resp = _submit(admin_http, base_url, html, function_id=fid,
                       function_type='conditional_conditional',
                       condition_type='measurement', add_condition='1')
        cid = resp.json()['data'].get('condition_id')
        assert cid
        resp = _submit(admin_http, base_url, html, conditional_id=fid,
                       conditional_condition_id=cid, delete_condition='1')
        assert resp.status_code == 200, (
            f'deleting a condition returned HTTP {resp.status_code}')
        assert cid not in _options(admin_http, base_url, fid)
    finally:
        _drop_function(admin_http, base_url, html, fid)


class _OptionsForm(HTMLParser):
    """What a browser would submit for a function's options form."""

    def __init__(self):
        super().__init__()
        self.fields = []
        self._select = self._chosen = self._first = None
        self._area = None
        self._text = ''

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'input':
            name, kind = a.get('name'), a.get('type', 'text')
            if not name or kind in ('button', 'submit'):
                return
            if kind in ('checkbox', 'radio'):
                if 'checked' in a:
                    self.fields.append((name, a.get('value', 'y')))
            else:
                self.fields.append((name, a.get('value', '')))
        elif tag == 'select':
            self._select, self._chosen, self._first = a.get('name'), None, None
        elif tag == 'option' and self._select:
            if self._first is None:
                self._first = a.get('value', '')
            if 'selected' in a:
                self._chosen = a.get('value', '')
        elif tag == 'textarea':
            self._area, self._text = a.get('name'), ''

    def handle_data(self, data):
        if self._area:
            self._text += data

    def handle_endtag(self, tag):
        if tag == 'select' and self._select:
            self.fields.append((self._select, self._chosen
                                if self._chosen is not None else (self._first or '')))
            self._select = None
        if tag == 'textarea' and self._area:
            self.fields.append((self._area, self._text.strip()))
            self._area = None


def _field(html, name):
    m = re.search(rf'name="{name}"[^>]*value="([^"]*)"', html)
    return m.group(1) if m else None


def test_pid_config_save_persists(admin_http, base_url):
    """Replay the PID options form (as rendered) with a new name and setpoint."""
    html, fid = _make_function(admin_http, base_url, 'pid_pid')
    try:
        options = _options(admin_http, base_url, fid)
        form = _OptionsForm()
        form.feed(options)
        # A PID needs a measurement; take the first real one the form offers.
        chosen = re.search(
            r'name="measurement".*?<option value="">.*?<option value="([^"]+)"',
            options, re.S)
        assert chosen, 'the PID form offers no measurement to choose'
        skip = {'name', 'function_mod', 'measurement', 'setpoint'}
        data = [(k, v) for k, v in form.fields if k not in skip]
        data += [('name', 'E2E PID Renamed'), ('setpoint', '42'),
                 ('measurement', chosen.group(1)), ('function_mod', '1')]
        resp = _submit(admin_http, base_url, html, **dict(data))
        body = resp.json()['data']['messages']
        assert resp.status_code == 200 and not body['error'], body

        after = _options(admin_http, base_url, fid)
        assert _field(after, 'name') == 'E2E PID Renamed', 'name not saved'
        assert float(_field(after, 'setpoint')) == 42.0, 'setpoint not saved'
    finally:
        _drop_function(admin_http, base_url, html, fid)
