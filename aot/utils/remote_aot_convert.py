# coding=utf-8
# @manual Device#convert
"""Convert an existing sub-AoT device from ``children`` to ``owned`` values (P8, plan A).

Plan A touches the *values* side only. The child ``remote_output*`` Outputs stay exactly as
they are: they own the link-loss lease, the state poll and the startup/shutdown states, and the
device actions dispatch through them. Nothing is swapped, renamed or restarted on the Output
side, so Functions, maps and schedules keep working untouched.

* ``build_plan`` -- read-only dry run: the Outputs that stay (transport), the collection Input
  with the keys it still collects, every referrer, and whether the Input could be deleted.
* ``apply_conversion`` -- defines the device's own values from the child's manifest, then sets
  ``values_mode=owned`` **last**. Any failure before that leaves the device in ``children``.
  Deleting the collection Input is a separate, explicit, best-effort step (never default).
* ``rollback`` -- flips the mode back (only for devices this module converted). Values already
  recorded under the device are kept.

While the legacy collection Input is active, the device's poll loop skips the keys it still
collects (``active_input_keys``) so no point is written twice.

Web context only (DB session). Time through timekit.

@phase active
@stability experimental
@dependency remote_aot_values, device_references, device_panel.capabilities
"""
import json
import logging

from aot.utils.timekit import iso_utc, utc_now

logger = logging.getLogger(__name__)

CONVERTED_KEY = 'converted_from_children_at'
MODULE = 'device_remote_aot'
INPUT_DEVICE = 'REMOTE_AOT'


def _opts(device):
    from aot.utils.remote_aot_values import load_options
    return load_options(getattr(device, 'custom_options', None))


def legacy_input(device_id):
    """The collection Input of a children-mode device, or None."""
    from aot.databases.models import Input
    return Input.query.filter_by(parent_device_id=device_id, device=INPUT_DEVICE).first()


def collected_keys(input_id, session=None):
    """Value keys ("device,measurement,type") the Input collects now (enabled channels).
    ``session`` is a daemon session (no Flask context); default reads through Flask."""
    from aot.databases.models import DeviceMeasurements, InputChannel
    from aot.utils.remote_aot_client import parse_channel_value
    from aot.utils.remote_aot_values import value_key
    if session is not None:
        dms = session.query(DeviceMeasurements).filter(DeviceMeasurements.device_id == input_id).all()
        chans = session.query(InputChannel).filter(InputChannel.input_id == input_id).all()
    else:
        dms = DeviceMeasurements.query.filter_by(device_id=input_id).all()
        chans = InputChannel.query.filter_by(input_id=input_id).all()
    enabled = {m.channel: m for m in dms}
    keys = []
    for ch in sorted(chans, key=lambda c: c.channel):
        dm = enabled.get(ch.channel)
        if dm is None or not getattr(dm, 'is_enabled', True):
            continue
        parsed = parse_channel_value((_json(ch.custom_options)).get('remote_measurement'))
        if parsed:
            keys.append(value_key(*parsed))
    return keys


def _daemon_scope():
    from aot.config import AOT_DB_PATH
    from aot.databases.utils import session_scope
    return session_scope(AOT_DB_PATH)


def active_input_keys(device_id):
    """Keys still collected by an *active* legacy Input of this device -- the device loop (daemon)
    skips them. Empty once the Input is deactivated or deleted.

    Fails closed: a database error RAISES (db_retrieve_table_daemon would return "nothing", which
    reads as "no legacy keys" and writes every point twice). The poller turns it into a fault."""
    from aot.databases.models import Input
    with _daemon_scope() as session:
        rows = session.query(Input).filter(
            Input.parent_device_id == device_id, Input.device == INPUT_DEVICE).all()
        keys = set()
        for inp in rows:
            if inp.is_activated:
                keys.update(collected_keys(inp.unique_id, session=session))
    return keys


def _json(text):
    try:
        val = json.loads(text) if text else {}
        return val if isinstance(val, dict) else {}
    except (TypeError, ValueError):
        return {}


def _output_rows(device_id):
    from aot.databases.models import Output, OutputChannel
    from aot.utils.remote_aot_device import REMOTE_OUTPUT_DRIVERS
    rows = []
    for out in Output.query.filter(Output.parent_device_id == device_id,
                                   Output.output_type.in_(REMOTE_OUTPUT_DRIVERS)).order_by(
            Output.id).all():
        link = None
        for oc in OutputChannel.query.filter_by(output_id=out.unique_id).all():
            link = _json(oc.custom_options).get('remote_output') or link
        rows.append((out, link))
    return rows


def build_plan(device):
    """Dry run. Reads only. -> dict (JSON-safe)."""
    from aot.services.device_references import find_device_referrers
    from aot.utils.remote_aot_values import MODE_CHILDREN, values_mode
    opts = _opts(device)
    plan = {'device_id': device.unique_id, 'mode': values_mode(opts),
            'can_convert': False, 'reason': None, 'can_rollback': False,
            'outputs': [], 'input': None}
    if device.device != MODULE:
        plan['reason'] = 'not_sub_aot'
        return plan
    if values_mode(opts) != MODE_CHILDREN:
        plan['reason'] = 'already_owned'
        plan['can_rollback'] = bool(opts.get(CONVERTED_KEY))
        return plan

    rows = _output_rows(device.unique_id)
    inp = legacy_input(device.unique_id)
    ids = [o.unique_id for o, _l in rows] + ([inp.unique_id] if inp is not None else [])
    refs = find_device_referrers(ids) if ids else {}
    for out, link in rows:
        plan['outputs'].append({'id': out.unique_id, 'name': out.name, 'driver': out.output_type,
                                'link': link, 'action': 'keep',
                                'referrers': refs.get(out.unique_id, [])})
    if inp is not None:
        keys = collected_keys(inp.unique_id)
        plan['input'] = {'id': inp.unique_id, 'name': inp.name, 'active': bool(inp.is_activated),
                         'keys': keys, 'referrers': refs.get(inp.unique_id, []),
                         # offered for deletion only when nothing uses it; never pre-checked
                         'deletable': not refs.get(inp.unique_id)}
    plan['can_convert'] = True
    return plan


def _restart(device):
    """Re-create the device module so it picks up the new mode. Best effort -> warnings."""
    if not device.is_activated:
        return []
    from aot.aot_flask.utils.utils_general import controller_activate_deactivate
    notes = []
    for what in ('deactivate', 'activate'):
        msgs = controller_activate_deactivate(
            {'success': [], 'info': [], 'warning': [], 'error': []}, what, 'Function',
            device.unique_id, flash_message=False)
        notes.extend(str(e) for e in msgs.get('error') or [])
    return notes


def _save_options(device, opts):
    from aot.aot_flask.extensions import db
    device.custom_options = json.dumps(opts)
    db.session.add(device)
    db.session.commit()


def _restore(device, original):
    """Put the options back after a failure. Its own try: a dead DB must not turn the caller's
    clean "not converted" answer into a 500."""
    from aot.aot_flask.extensions import db
    try:
        db.session.rollback()
        device.custom_options = original
        db.session.add(device)
        db.session.commit()
    except Exception:
        logger.exception("remote_aot_convert: restoring options of %s failed", device.unique_id)
        try:
            db.session.rollback()
        except Exception:
            pass


def apply_conversion(device, delete_input=False, manifest=None):
    """Convert to owned. -> (ok, dict). A failure before the mode flip leaves ``children``.

    ``manifest`` is a seam for tests; by default the child is read now.
    """
    from aot.aot_flask.extensions import db
    from aot.utils import remote_aot_values as rav

    plan = build_plan(device)
    if not plan['can_convert']:
        return False, {'code': plan['reason'] or 'cannot_convert'}
    if manifest is None:
        from aot.utils.device_panel.capabilities import manifest_for
        manifest, ok = manifest_for(device, force=True)
        if not ok:
            return False, {'code': 'manifest_unreadable'}
    if rav.specs_from_manifest(manifest) is None:
        return False, {'code': 'manifest_unreadable'}

    original = device.custom_options
    try:
        rav.sync_owned_values(device, manifest)          # defines values; mode is still children
        opts = _opts(device)
        opts[rav.VALUES_MODE_KEY] = rav.MODE_OWNED       # last step
        opts[CONVERTED_KEY] = iso_utc(utc_now())
        _save_options(device, opts)
    except Exception:
        logger.exception("remote_aot_convert: conversion of %s failed", device.unique_id)
        _restore(device, original)
        return False, {'code': 'failed'}

    result = {'warnings': _restart(device), 'deleted_input': None}
    inp = plan['input']
    if delete_input and inp is not None and inp['deletable']:
        result['deleted_input'] = _delete_input(inp['id'], result['warnings'])
    return True, result


def _delete_input(input_id, warnings):
    """Explicit, best effort. input_del re-checks referrers and group scope itself."""
    from aot.aot_flask.utils.utils_input import input_del
    msgs = input_del(input_id)
    errors = [str(e) for e in msgs.get('error') or []]
    warnings.extend(errors)
    return not errors


def rollback(device):
    """-> (ok, dict). Only a device this module converted can go back."""
    from aot.utils import remote_aot_values as rav
    opts = _opts(device)
    if rav.values_mode(opts) != rav.MODE_OWNED or not opts.get(CONVERTED_KEY):
        return False, {'code': 'not_converted'}
    original = device.custom_options
    try:
        opts[rav.VALUES_MODE_KEY] = rav.MODE_CHILDREN
        opts.pop(CONVERTED_KEY, None)
        _save_options(device, opts)
    except Exception:
        logger.exception("remote_aot_convert: rollback of %s failed", device.unique_id)
        _restore(device, original)
        return False, {'code': 'failed'}
    return True, {'warnings': _restart(device),
                  'input_present': legacy_input(device.unique_id) is not None}
