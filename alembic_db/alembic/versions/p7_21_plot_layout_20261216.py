# coding=utf-8
"""P7-21: planting layout of a drawn plot (geo_plot.layout).

Nullable JSON holding what the map needs to place plants (bed pitch, rows per bed,
row/plant spacing, row direction, edge margin). NULL = automatic arrangement, so
every existing row keeps drawing as before. Columns removed in p6_36 are not
restored; see the comment on GeoPlot.layout for why this one is different.

Re-runnable: skips the add when the column exists. Downgrade drops the column
(entered layouts are lost, plots fall back to the automatic arrangement).

Revision ID: p7_21_plot_layout_20261216
Revises: p7_20_plot_chosen_zone_20261204
Create Date: 2026-12-16
"""
import sqlalchemy as sa
from alembic import op

revision = 'p7_21_plot_layout_20261216'
down_revision = 'p7_20_plot_chosen_zone_20261204'
branch_labels = None
depends_on = None

TABLE = 'geo_plot'
COLUMN = 'layout'


def _has_table():
    return sa.inspect(op.get_bind()).has_table(TABLE)


def _columns():
    return {c['name'] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade():
    if not _has_table():
        return
    if COLUMN not in _columns():
        with op.batch_alter_table(TABLE, schema=None) as batch_op:
            batch_op.add_column(sa.Column(COLUMN, sa.JSON(), nullable=True))


def downgrade():
    if not _has_table():
        return
    if COLUMN in _columns():
        with op.batch_alter_table(TABLE, schema=None) as batch_op:
            batch_op.drop_column(COLUMN)
