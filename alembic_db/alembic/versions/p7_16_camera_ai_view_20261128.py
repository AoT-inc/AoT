# coding=utf-8
"""P7-16: per-camera "AI may view" switch (camera.is_ai_view_enabled).

Default OFF (existing rows become False): camera frames can show people, so an
external AI sees a camera's pictures only after someone turns this on for that
camera. Re-runnable; downgrade drops the column.

Revision ID: p7_16_camera_ai_view_20261128
Revises: p7_15_misc_stats_areas_20261201
Create Date: 2026-11-28
"""
import sqlalchemy as sa
from alembic import op

revision = 'p7_16_camera_ai_view_20261128'
down_revision = 'p7_15_misc_stats_areas_20261201'
branch_labels = None
depends_on = None

TABLE = 'camera'
COLUMN = 'is_ai_view_enabled'


def _has_table():
    return sa.inspect(op.get_bind()).has_table(TABLE)


def _columns():
    return {c['name'] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade():
    if not _has_table() or COLUMN in _columns():
        return
    with op.batch_alter_table(TABLE, schema=None) as batch_op:
        batch_op.add_column(sa.Column(
            COLUMN, sa.Boolean(), nullable=True, server_default=sa.false()))


def downgrade():
    if not _has_table() or COLUMN not in _columns():
        return
    with op.batch_alter_table(TABLE, schema=None) as batch_op:
        batch_op.drop_column(COLUMN)
