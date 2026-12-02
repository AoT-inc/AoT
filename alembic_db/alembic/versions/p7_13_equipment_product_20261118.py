# coding=utf-8
"""P7-13: 설비 제품 라이브러리 (equipment_product).

지도 설비 종류(kind)별 제품(제조사·모델·사양·사진·3D·링크)을 담는 새 표.
배치된 지도 도형은 properties.product_id 로 이 표를 가리킨다(도형 스키마 변경 없음).

재실행 안전: 표가 이미 있으면 건너뛴다. downgrade 는 표를 지운다.

Revision ID: p7_13_equipment_product_20261118
Revises: p7_12_misc_instance_id_20261114
Create Date: 2026-11-18
"""
import sqlalchemy as sa
from alembic import op

revision = 'p7_13_equipment_product_20261118'
down_revision = 'p7_12_misc_instance_id_20261114'
branch_labels = None
depends_on = None

TABLE = 'equipment_product'


def _has_table():
    return sa.inspect(op.get_bind()).has_table(TABLE)


def upgrade():
    if _has_table():
        return
    op.create_table(
        TABLE,
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('unique_id', sa.String(36), nullable=False),
        sa.Column('kind', sa.String(32), nullable=False),
        sa.Column('manufacturer', sa.String(128), nullable=False, server_default=''),
        sa.Column('model_name', sa.String(128), nullable=False, server_default=''),
        sa.Column('specs', sa.JSON(), nullable=True),
        sa.Column('features', sa.Text(), nullable=True),
        sa.Column('use_cases', sa.Text(), nullable=True),
        sa.Column('links', sa.JSON(), nullable=True),
        sa.Column('photos', sa.JSON(), nullable=True),
        sa.Column('dims', sa.JSON(), nullable=True),
        sa.Column('model_asset_uuid', sa.String(36), nullable=True),
        sa.Column('source', sa.String(16), nullable=False, server_default='user'),
        sa.Column('pack_version', sa.String(32), nullable=True),
        sa.Column('owner_user_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('id'),
        sa.UniqueConstraint('unique_id'),
    )
    op.create_index('ix_equipment_product_kind', TABLE, ['kind'])
    op.create_index('ix_equipment_product_model_asset_uuid', TABLE, ['model_asset_uuid'])
    op.create_index('ix_equipment_product_owner_user_id', TABLE, ['owner_user_id'])


def downgrade():
    if _has_table():
        op.drop_table(TABLE)
