# coding=utf-8
"""P7-24: device panels (`device_panel`).

One row = one version of one panel of one device: a declarative spec (JSON) that may only
reference the device's capability list. New table only; existing rows are untouched.

Re-runnable: skips when the table exists. Downgrade drops the table (panels are lost; devices
keep working without them).

Revision ID: p7_24_device_panel_20261222
Revises: p7_23_field_path_20261217
Create Date: 2026-12-22
"""
import sqlalchemy as sa
from alembic import op

revision = 'p7_24_device_panel_20261222'
down_revision = 'p7_23_field_path_20261217'
branch_labels = None
depends_on = None

_TABLE = 'device_panel'
_INDEXES = (('ix_device_panel_device_id', 'device_id'),
            ('ix_device_panel_panel_uid', 'panel_uid'))


def upgrade():
    insp = sa.inspect(op.get_bind())
    if insp.has_table(_TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('unique_id', sa.String(36), nullable=False, unique=True),
        sa.Column('panel_uid', sa.String(36), nullable=False),
        sa.Column('device_id', sa.String(36), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('is_default', sa.Boolean(), nullable=False),
        sa.Column('spec_json', sa.JSON(), nullable=False),
        sa.Column('capability_hash', sa.String(80), nullable=False),
        sa.Column('created_via', sa.String(16), nullable=False),
        sa.Column('created_by', sa.String(64), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('approved_by', sa.String(64), nullable=True),
        sa.Column('approved_at', sa.DateTime(), nullable=True),
    )
    for name, column in _INDEXES:
        op.create_index(name, _TABLE, [column])


def downgrade():
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(_TABLE):
        return
    existing = {i['name'] for i in insp.get_indexes(_TABLE)}
    for name, _column in _INDEXES:
        if name in existing:
            op.drop_index(name, table_name=_TABLE)
    op.drop_table(_TABLE)
