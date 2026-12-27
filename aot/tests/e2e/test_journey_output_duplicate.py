# coding=utf-8
"""L2 · output duplicate — the copy appears with its own name, and only an
editor-level role may make one.

Why: duplicating clones a whole device row (settings, measurements, channels). A
copy that reuses the original's name, or one a Monitor can request, leaves two
indistinguishable switches on the list. Done with the same `/output_submit` form
post the page's button sends. The copy is deleted in `finally`; the delete reply
may carry a daemon error on stacks without a daemon, so only the list is checked.
"""
import re

import pytest

from aot.tests.e2e import fixtures as F
from aot.tests.e2e.conftest import form_csrf

pytestmark = pytest.mark.e2e


def _outputs(session, base_url):
    html = session.get(f'{base_url}/output', timeout=60).text
    found = re.findall(
        r'id="output_name_([0-9a-f-]{36})"[^>]*>([^<]*)<', html)
    return html, dict(found)


def _post(session, base_url, html, **fields):
    data = {'csrf_token': form_csrf(html)}
    data.update(fields)
    return session.post(f'{base_url}/output_submit', data=data, timeout=60)


def test_duplicate_makes_a_distinctly_named_copy(
        admin_http, monitor_http, base_url):
    html, before = _outputs(admin_http, base_url)
    source = next(i for i, n in before.items() if n == F.OUTPUT_MULTI)
    new_id = None
    try:
        # A Monitor must not be able to duplicate.
        mon_html, _ = _outputs(monitor_http, base_url)
        _post(monitor_http, base_url, mon_html, output_id=source,
              output_duplicate='1')
        assert _outputs(admin_http, base_url)[1].keys() == before.keys(), (
            'a Monitor duplicated an output')

        resp = _post(admin_http, base_url, html, output_id=source,
                     output_duplicate='1')
        assert resp.status_code == 200, resp.text[:200]
        new_id = resp.json()['data'].get('output_id')
        assert new_id, f'no new output id in the reply: {resp.text[:200]}'

        _, after = _outputs(admin_http, base_url)
        assert new_id in after, 'the copy is not on the Output page'
        assert after[new_id] != F.OUTPUT_MULTI, (
            'the copy kept the original name — two identical switches')
        assert F.OUTPUT_MULTI in after[new_id]
    finally:
        if new_id:
            fresh, _ = _outputs(admin_http, base_url)
            _post(admin_http, base_url, fresh, output_id=new_id,
                  output_delete='1')
    _, final = _outputs(admin_http, base_url)
    assert final.keys() == before.keys(), 'the copy was not removed'
