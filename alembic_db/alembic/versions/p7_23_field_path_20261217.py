# coding=utf-8
"""P7-23: saved work paths per plot (`geo_field_path`).

One row = one named path: planner params, no-fly exclusions, the plot outline
fingerprint at save time and a snapshot of the computed path. New table only;
existing rows are untouched.

Re-runnable: skips when the table exists. Downgrade drops the table (saved paths
are lost; the work path page still works without them).

Revision ID: p7_23_field_path_20261217
Revises: p7_22_geo_saved_route_20261217
Create Date: 2026-12-17
"""
import sqlalchemy as sa
from alembic import op

revision = 'p7_23_field_path_20261217'
down_revision = 'p7_22_geo_saved_route_20261217'
branch_labels = None
depends_on = None

_TABLE = 'geo_field_path'
_INDEX = 'ix_geo_field_path_plot_uuid'


def upgrade():
    insp = sa.inspect(op.get_bind())
    if insp.has_table(_TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('unique_id', sa.String(36), nullable=False, unique=True),
        sa.Column('plot_uuid', sa.String(36), nullable=False),
        sa.Column('name', sa.String(128), nullable=False),
        sa.Column('params', sa.JSON(), nullable=False),
        sa.Column('exclusions', sa.JSON(), nullable=True),
        sa.Column('geometry_hash', sa.String(32), nullable=False),
        sa.Column('path', sa.JSON(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.Column('updated_by', sa.String(64), nullable=True),
    )
    op.create_index(_INDEX, _TABLE, ['plot_uuid'])


def downgrade():
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(_TABLE):
        return
    if _INDEX in {i['name'] for i in insp.get_indexes(_TABLE)}:
        op.drop_index(_INDEX, table_name=_TABLE)
    op.drop_table(_TABLE)
