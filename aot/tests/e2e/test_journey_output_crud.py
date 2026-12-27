# coding=utf-8
"""L2 · output CRUD — add an output, rename it, reload, delete it.

Inputs (J9) and functions (J10) have this round trip; outputs — the thing that
switches hardware — did not. The Output page differs from the other two: the
name is plain text on the card, the settings modal is `#modal_config_<id>` and
is fetched lazily on first open. A virtual (no hardware) output is used.
"""
import pytest

from aot.tests.e2e.journeys import pick_device

pytestmark = pytest.mark.e2e

KIND_VALUE = 'virtual_on_off_single,'  # picker value = '<module>,<interface>'
NEW_NAME = 'E2E Temp Output'


def _is_form_post(r):
    return r.request.method == 'POST' and '/csp-report' not in r.url


def _open(page, base_url):
    page.goto(f'{base_url}/output', wait_until='domcontentloaded')
    page.wait_for_selector('#output_picker_open', timeout=25000)
    page.wait_for_timeout(1500)


def _cards(page):
    """(id, name) of each output card, read together."""
    return page.evaluate(
        "() => Array.from(document.querySelectorAll('[id^=\"output_name_\"]'))"
        "  .map(el => ({id: el.id.replace('output_name_', ''),"
        "               name: el.innerText.trim()}))")


def _ids(page):
    return [c['id'] for c in _cards(page)]


def _open_modal(page, output_id):
    page.locator(f'.aot-output-settings-open[data-output-id="{output_id}"]'
                 ).first.click()
    page.wait_for_selector(f'#modal_config_{output_id}.show', timeout=20000)
    page.wait_for_timeout(800)


def test_an_output_can_be_created_renamed_and_deleted(page, base_url):
    _open(page, base_url)
    before = _ids(page)
    new_id = None
    try:
        with page.expect_response(_is_form_post, timeout=40000) as added:
            pick_device(page, 'output', KIND_VALUE)
        assert added.value.status in (200, 302), added.value.status
        page.wait_for_timeout(3000)

        _open(page, base_url)
        created = [i for i in _ids(page) if i not in before]
        assert len(created) == 1, f'{len(created)} new cards after one add'
        new_id = created[0]

        _open_modal(page, new_id)
        page.fill(f'#modal_config_{new_id} input[name="name"]', NEW_NAME)
        with page.expect_response(_is_form_post, timeout=40000) as saved:
            page.locator(f'#mod_output_save_{new_id}').click()
        assert saved.value.status in (200, 302), saved.value.status
        page.wait_for_timeout(2500)

        _open(page, base_url)
        names = {c['id']: c['name'] for c in _cards(page)}
        assert names.get(new_id) == NEW_NAME, (
            f'name after reload: {names.get(new_id)!r}')
    finally:
        if new_id:
            try:
                _open(page, base_url)
                if new_id in _ids(page):
                    _open_modal(page, new_id)
                    page.locator(f'#modal_config_{new_id} '
                                 '[data-aot-action="output_delete"]').first.click()
                    page.wait_for_selector('#aotConfirmModal.show', timeout=15000)
                    page.wait_for_timeout(500)
                    with page.expect_response(_is_form_post, timeout=40000):
                        page.locator('#aotConfirmModal.show .aot-confirm-ok'
                                     ).first.click()
                    page.wait_for_timeout(3000)
            except Exception:                # noqa: BLE001
                pass

    _open(page, base_url)
    assert new_id not in _ids(page), 'the output is still listed after delete'
    assert _ids(page) == before
