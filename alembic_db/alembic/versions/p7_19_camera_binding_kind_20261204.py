# coding=utf-8
"""P7-19: camera becomes the 8th device kind in geo_binding.

- camera.hfov_deg (lens horizontal FOV, device side; the aim itself lives on the slot).
- Re-applies the geo_binding triggers (GB-2 vocabulary now allows device_kind='camera';
  GB-3 gets a delete trigger on `camera` that ends its bindings, reason 'device_deleted').
  The DDL is idempotent (DROP IF EXISTS + CREATE).

Revision ID: p7_19_camera_binding_kind_20261204
Revises: p7_18_media_caption_20261129
Create Date: 2026-12-04
"""
import sqlalchemy as sa
from alembic import op

revision = 'p7_19_camera_binding_kind_20261204'
down_revision = 'p7_18_media_caption_20261129'
branch_labels = None
depends_on = None


def _apply_binding(bind):
    try:
        from aot.databases.geo_integrity_ddl import apply_binding
    except ModuleNotFoundError:
        import os
        import sys
        root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))))
        if root not in sys.path:
            sys.path.insert(0, root)
        from aot.databases.geo_integrity_ddl import apply_binding
    apply_binding(bind)


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if 'camera' in insp.get_table_names():
        cols = {c['name'] for c in insp.get_columns('camera')}
        if 'hfov_deg' not in cols:
            with op.batch_alter_table('camera') as b:
                b.add_column(sa.Column('hfov_deg', sa.Float(), nullable=True))
    _apply_binding(bind)


def downgrade():
    bind = op.get_bind()
    bind.execute(sa.text('DROP TRIGGER IF EXISTS geo_itg_gb3_camera'))
    insp = sa.inspect(bind)
    if 'camera' in insp.get_table_names() and 'hfov_deg' in {
            c['name'] for c in insp.get_columns('camera')}:
        with op.batch_alter_table('camera') as b:
            b.drop_column('hfov_deg')
