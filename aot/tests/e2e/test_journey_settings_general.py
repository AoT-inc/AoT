# coding=utf-8
"""L2 · Settings > General — a save persists, and a Monitor cannot save.

Why: the page is one big form (timezone, retention, reports, security flags).
A save that reads back the old value, or one a read-only role can post, is a
silent failure on the most sensitive settings page. The test replays the page's
own form (every field with its current value, read from the rendered HTML) with
one harmless field changed, then restores the original in `finally`.
"""
from html.parser import HTMLParser

import pytest

from aot.tests.e2e.conftest import form_csrf

pytestmark = pytest.mark.e2e

FIELD = 'output_stats_currency'
PROBE = 'E2E$'


class _Form(HTMLParser):
    """Collect what a browser would submit for `<form id="form-general">`."""

    def __init__(self):
        super().__init__()
        self.inside = False
        self.fields = []
        self._select = None
        self._chosen = None
        self._first = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'form':
            self.inside = a.get('id') == 'form-general'
        if not self.inside:
            return
        if tag == 'input':
            name, kind = a.get('name'), a.get('type', 'text')
            if not name:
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

    def handle_endtag(self, tag):
        if tag == 'select' and self._select:
            self.fields.append((self._select, self._chosen
                                if self._chosen is not None else (self._first or '')))
            self._select = None
        if tag == 'form':
            self.inside = False


def _form(session, base_url):
    html = session.get(f'{base_url}/settings/general', timeout=60).text
    parser = _Form()
    parser.feed(html)
    assert any(k == 'settings_general_save' for k, _ in parser.fields), (
        'the General form has no save button')
    return html, parser.fields


def _value(fields, name):
    return dict(fields).get(name)


def _save(session, base_url, fields, **changes):
    html, _ = _form(session, base_url)
    data = [(k, v) for k, v in fields if k not in changes and k != 'csrf_token']
    data += list(changes.items()) + [('csrf_token', form_csrf(html))]
    return session.post(f'{base_url}/settings/general', data=data, timeout=60)


def test_general_settings_save_persists_and_monitor_is_refused(
        admin_http, monitor_http, base_url):
    _, original_fields = _form(admin_http, base_url)
    original = _value(original_fields, FIELD)
    assert original is not None, f'{FIELD} is not on the General form'
    try:
        resp = _save(admin_http, base_url, original_fields, **{FIELD: PROBE})
        assert resp.status_code == 200
        _, after = _form(admin_http, base_url)
        assert _value(after, FIELD) == PROBE, 'the saved value did not persist'

        # A Monitor posts the same form with another value: nothing may change.
        _, mon_fields = _form(monitor_http, base_url)
        _save(monitor_http, base_url, mon_fields, **{FIELD: 'E2E-MON'})
        _, after_mon = _form(admin_http, base_url)
        assert _value(after_mon, FIELD) == PROBE, (
            'a Monitor changed a General setting')
    finally:
        _save(admin_http, base_url, original_fields, **{FIELD: original})
    _, restored = _form(admin_http, base_url)
    assert _value(restored, FIELD) == original, 'the setting was not restored'
