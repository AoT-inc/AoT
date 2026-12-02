# coding=utf-8
"""P7-17: per-camera sharing switches (camera.share_view, camera.share_control).

Default OFF (existing rows become False): a parent AoT that is linked with a
device key sees only the cameras someone shared on purpose. Re-runnable;
downgrade drops both columns.

Revision ID: p7_17_camera_share_20261129
Revises: p7_16_camera_ai_view_20261128
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = 'p7_17_camera_share_20261129'
down_revision = 'p7_16_camera_ai_view_20261128'
branch_labels = None
depends_on = None

TABLE = 'camera'
COLUMNS = ('share_view', 'share_control')


def _has_table():
    return sa.inspect(op.get_bind()).has_table(TABLE)


def _columns():
    return {c['name'] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade():
    if not _has_table():
        return
    missing = [c for c in COLUMNS if c not in _columns()]
    if not missing:
        return
    with op.batch_alter_table(TABLE, schema=None) as batch_op:
        for name in missing:
            batch_op.add_column(sa.Column(
                name, sa.Boolean(), nullable=True, server_default=sa.false()))


def downgrade():
    if not _has_table():
        return
    present = [c for c in COLUMNS if c in _columns()]
    if not present:
        return
    with op.batch_alter_table(TABLE, schema=None) as batch_op:
        for name in present:
            batch_op.drop_column(name)
