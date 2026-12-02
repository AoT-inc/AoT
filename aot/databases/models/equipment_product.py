# coding=utf-8
from sqlalchemy import JSON

from aot.databases import CRUDMixin, set_uuid
from aot.databases.sqla import db
from aot.utils.timekit import naive_utc, utc_now


def _now():
    """naive UTC (이 표의 시간 컬럼은 naive)."""
    return naive_utc(utc_now())


class EquipmentProduct(CRUDMixin, db.Model):
    """Product library entry for a map-equipment kind (pump, tank, valve ...).

    A product describes one purchasable model: manufacturer, model name, specs,
    features, use cases, photos, optional 3D asset and product links.

    Placement: a placed map feature references a product with
    ``feature.properties.product_id`` (this row's ``unique_id``) and orients it
    with ``feature.properties.heading_deg``. No GeoShape schema change.

    ``kind`` is the equipment sub_type (e.g. ``pump``). It is validated by
    ``aot.aot_flask.geo.equipment_product_io.is_valid_kind`` so the kind registry
    can be swapped without touching this table.

    ``specs`` JSON shape: ``{"ratings": {<rating key>: number}, "extra":
    [{"label": str, "value": str, "unit": str}]}``.
    ``links`` JSON shape: ``[{"label": str, "url": "http(s)://..."}]``.
    ``photos`` JSON shape: ``["uploads/equipment_products/<file>"]`` (relative to static/).
    ``dims`` JSON shape: ``{"w": m, "d": m, "h": m}``.

    @phase active
    """
    __tablename__ = 'equipment_product'
    __table_args__ = {'extend_existing': True}

    id = db.Column(db.Integer, unique=True, primary_key=True)
    unique_id = db.Column(db.String(36), nullable=False, unique=True, default=set_uuid)
    kind = db.Column(db.String(32), nullable=False, index=True)
    manufacturer = db.Column(db.String(128), nullable=False, default='')
    model_name = db.Column(db.String(128), nullable=False, default='')
    specs = db.Column(JSON, nullable=True)
    features = db.Column(db.Text, nullable=True)
    use_cases = db.Column(db.Text, nullable=True)
    links = db.Column(JSON, nullable=True)
    photos = db.Column(JSON, nullable=True)
    dims = db.Column(JSON, nullable=True)
    model_asset_uuid = db.Column(db.String(36), nullable=True, index=True)  # GeoModelAsset.unique_id
    source = db.Column(db.String(16), nullable=False, default='user')       # builtin|user|imported
    pack_version = db.Column(db.String(32), nullable=True)
    owner_user_id = db.Column(db.Integer, nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=_now)
    updated_at = db.Column(db.DateTime, default=_now, onupdate=_now)

    def __repr__(self):
        return "<EquipmentProduct(id={0}, kind='{1}', model='{2}')>".format(
            self.id, self.kind, self.model_name)
