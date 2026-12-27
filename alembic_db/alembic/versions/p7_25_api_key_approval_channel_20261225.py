# coding=utf-8
"""P7-25: where requests are approved, per API key (`user_api_key.approval_channel`).

Adds one nullable column. NULL means "in the chat or by voice", which is what every key did
before, so an upgrade changes nothing. Downgrade drops the column: restricted keys go back to
chat approval.

Revision ID: p7_25_api_key_approval_channel_20261225
Revises: p7_24_device_panel_20261222
Create Date: 2026-12-25
"""
import sqlalchemy as sa
from alembic import op

revision = 'p7_25_api_key_approval_channel_20261225'
down_revision = 'p7_24_device_panel_20261222'
branch_labels = None
depends_on = None

_TABLE = 'user_api_key'
_COLUMN = 'approval_channel'


def _columns(bind):
    return {c['name'] for c in sa.inspect(bind).get_columns(_TABLE)}


def upgrade():
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        return                      # new installs get it from create_all
    if _COLUMN not in _columns(bind):
        with op.batch_alter_table(_TABLE) as batch:
            batch.add_column(sa.Column(_COLUMN, sa.String(length=16), nullable=True))


def downgrade():
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        return
    if _COLUMN in _columns(bind):
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column(_COLUMN)
