# coding=utf-8
from aot.utils.timekit import utc_now
from aot.databases import CRUDMixin
from aot.databases import set_uuid
from aot.databases.sqla import db


class DevicePanel(CRUDMixin, db.Model):
    """One version of a device panel (장치 화면): a declarative spec for one device.

    - `panel_uid` is stable across versions; `unique_id` is this row.
    - An edit is a new row (version + 1, status `draft`). Approving makes it `active` and the
      previous active version `archived`. Rolling back re-activates an archived version.
    - `spec_json` is validated against the device's capability list on every write
      (`aot/utils/device_panel/validate.py`); it holds no HTML, CSS or script.
    - `device_id` is CustomController.unique_id. Panels are deleted with the device.

    @phase active
    @stability experimental
    @dependency CustomController
    """
    __tablename__ = "device_panel"
    __table_args__ = {'extend_existing': True}

    id = db.Column(db.Integer, unique=True, primary_key=True)
    unique_id = db.Column(db.String(36), nullable=False, unique=True, default=set_uuid)

    panel_uid = db.Column(db.String(36), nullable=False, index=True, default=set_uuid)
    device_id = db.Column(db.String(36), nullable=False, index=True)
    version = db.Column(db.Integer, nullable=False, default=1)
    status = db.Column(db.String(16), nullable=False, default='draft')   # draft|active|archived
    is_default = db.Column(db.Boolean, nullable=False, default=False)

    spec_json = db.Column(db.JSON, nullable=False)
    capability_hash = db.Column(db.String(80), nullable=False, default='')
    created_via = db.Column(db.String(16), nullable=False, default='user')   # user|ai

    created_by = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)
    approved_by = db.Column(db.String(64), nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)

    def __repr__(self):
        return ("<DevicePanel(device={s.device_id!r}, panel={s.panel_uid!r}, v{s.version}, "
                "{s.status})>".format(s=self))
