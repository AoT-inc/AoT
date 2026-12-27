# coding=utf-8
"""Panel save/activate for callers that have no web request (the AI tool layer).

Same rules as `routes_device_panel`: the spec goes through `validate_spec` against the device's
current capabilities, a save is always a new DRAFT version (one open draft per panel), and only
`activate` makes a version live. The AI path may call `save_draft` (config only: nothing can run
from a draft except a dry run) and `activate` only behind the human approval queue.

@phase active
@stability experimental
@dependency validate, capabilities, DevicePanel
"""
from aot.aot_flask.extensions import db
from aot.databases.models import DevicePanel
from aot.utils.audit import audit_log
from aot.utils.device_panel.validate import validate_spec
from aot.utils.timekit import utc_now

MAX_VERSIONS = 30


def versions(device_id, panel_uid=None):
    query = DevicePanel.query.filter_by(device_id=device_id)
    if panel_uid:
        query = query.filter_by(panel_uid=panel_uid)
    return query.order_by(DevicePanel.panel_uid, DevicePanel.version.desc()).all()


def save_draft(device, caps, spec, panel_uid=None, who='ai'):
    """-> (row, None) or (None, {'code', 'errors'|'message'}). Never activates."""
    errors, clean = validate_spec(spec, caps)
    if errors:
        return None, {'code': 'invalid_spec', 'errors': errors}
    version = 1
    if panel_uid:
        existing = versions(device.unique_id, str(panel_uid))
        if not existing:
            return None, {'code': 'not_found', 'message': 'panel not found'}
        version = max(r.version for r in existing) + 1
        # Replace only an open draft the AI made; a person's draft is kept (a new one is added).
        for row in existing:
            if row.status == 'draft' and row.created_via == 'ai':
                db.session.delete(row)
    row = DevicePanel(device_id=device.unique_id, version=version, status='draft',
                      is_default=False, spec_json=clean, capability_hash=caps.hash,
                      created_via='ai', created_by=who, created_at=utc_now())
    if panel_uid:
        row.panel_uid = str(panel_uid)
    db.session.add(row)
    db.session.commit()
    old = [r for r in versions(device.unique_id, row.panel_uid)
           if r.status == 'archived'][MAX_VERSIONS:]
    for r in old:
        db.session.delete(r)
    if old:
        db.session.commit()
    audit_log('device_panel.save', target_type='Device', target_id=device.unique_id,
              target_name=device.name, detail='ai panel %s v%d draft' % (row.panel_uid, row.version))
    return row, None


def newest_draft(device_id, panel_uid):
    rows = [r for r in versions(device_id, str(panel_uid or '')) if r.status == 'draft']
    return max(rows, key=lambda r: r.version) if rows else None


def activate_draft(device, caps, panel_uid, who):
    """Make the newest draft of ONE panel live. `who` is the approving person (approved_by)."""
    rows = versions(device.unique_id, panel_uid)
    row = newest_draft(device.unique_id, panel_uid)
    if row is None:
        return None, {'code': 'no_draft', 'message': 'no draft of this panel to activate'}
    errors, clean = validate_spec(row.spec_json, caps)
    if errors:
        return None, {'code': 'invalid_spec', 'errors': errors}
    for other in rows:
        if other.status == 'active':
            other.status = 'archived'
    row.spec_json = clean
    row.capability_hash = caps.hash
    row.status = 'active'
    row.approved_by = who
    row.approved_at = utc_now()
    if not any(r.is_default for r in versions(device.unique_id)):
        row.is_default = True
    db.session.commit()
    audit_log('device_panel.approve', target_type='Device', target_id=device.unique_id,
              target_name=device.name, detail='ai-requested panel %s v%d active by %s' % (
                  row.panel_uid, row.version, who))
    return row, None
