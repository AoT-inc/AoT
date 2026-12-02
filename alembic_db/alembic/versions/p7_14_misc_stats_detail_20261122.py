# coding=utf-8
"""P7-14: 상세 통계 동의 (misc.stats_detail_opt_in).

기본 통계는 기존 stats_opt_out(옵트아웃), 상세 통계는 이 칸(옵트인, 기본 False).
기존 행은 False 가 된다. 재실행 안전, downgrade 는 칸을 지운다.

Revision ID: p7_14_misc_stats_detail_20261122
Revises: p7_13_equipment_product_20261118
Create Date: 2026-11-22
"""
import sqlalchemy as sa
from alembic import op

revision = 'p7_14_misc_stats_detail_20261122'
down_revision = 'p7_13_equipment_product_20261118'
branch_labels = None
depends_on = None

TABLE = 'misc'
COLUMN = 'stats_detail_opt_in'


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
