# coding=utf-8
"""P7-15: statistics area switch (misc.stats_areas).

Own switch, default ON (existing rows become True): the basic report may carry the approximate
area (geohash-5 cell) of each site that has inputs or outputs. Re-runnable; downgrade drops the column.

Revision ID: p7_15_misc_stats_areas_20261201
Revises: p7_14_misc_stats_detail_20261122
Create Date: 2026-11-23
"""
import sqlalchemy as sa
from alembic import op

revision = 'p7_15_misc_stats_areas_20261201'
down_revision = 'p7_14_misc_stats_detail_20261122'
branch_labels = None
depends_on = None

TABLE = 'misc'
COLUMN = 'stats_areas'


def _has_table():
    return sa.inspect(op.get_bind()).has_table(TABLE)


def _columns():
    return {c['name'] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade():
    if not _has_table() or COLUMN in _columns():
        return
    with op.batch_alter_table(TABLE, schema=None) as batch_op:
        batch_op.add_column(sa.Column(
            COLUMN, sa.Boolean(), nullable=True, server_default=sa.true()))


def downgrade():
    if not _has_table() or COLUMN not in _columns():
        return
    with op.batch_alter_table(TABLE, schema=None) as batch_op:
        batch_op.drop_column(COLUMN)
