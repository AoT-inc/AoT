# coding=utf-8
"""P7-20: zone the user picked for a drawn plot (geo_plot.chosen_zone_uuid).

When a site holds two or more zones, the person drawing a plot picks which zone it
belongs to. The pick is a preference, not the location: membership readers honour it
only while that zone still exists on the plot's own map, and fall back to spatial
containment otherwise (zone regenerated, map cloned). NULL = derive as before, so
every existing row keeps its current zone.

Re-runnable: skips the add when the column exists. Downgrade drops the column (picks
are lost, plots fall back to the derived zone).

Revision ID: p7_20_plot_chosen_zone_20261204
Revises: p7_19_camera_binding_kind_20261204
Create Date: 2026-12-04
"""
import sqlalchemy as sa
from alembic import op

revision = 'p7_20_plot_chosen_zone_20261204'
down_revision = 'p7_19_camera_binding_kind_20261204'
branch_labels = None
depends_on = None

TABLE = 'geo_plot'
COLUMN = 'chosen_zone_uuid'


def _has_table():
    return sa.inspect(op.get_bind()).has_table(TABLE)


def _columns():
    return {c['name'] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade():
    if not _has_table():
        return
    if COLUMN not in _columns():
        with op.batch_alter_table(TABLE, schema=None) as batch_op:
            batch_op.add_column(sa.Column(COLUMN, sa.String(36), nullable=True))


def downgrade():
    if not _has_table():
        return
    if COLUMN in _columns():
        with op.batch_alter_table(TABLE, schema=None) as batch_op:
            batch_op.drop_column(COLUMN)
