# coding=utf-8
"""P7-22: 지도 경로 즐겨찾기 표 (길 찾기 카드의 '경로 저장', AI 의 record.route).

  geo_saved_route : 이름 붙여 담은 길 — 들르는 곳(이름·좌표, JSON)·이동 방법·공유 여부·순서.
                    선(geometry)은 담지 않는다(꺼낼 때 다시 구한다). 개인용(shared=0)은 담은 사람만.

재실행 안전(이미 있으면 건너뜀). downgrade 는 표를 지운다(담아 둔 경로만 사라지고 지도·즐겨찾기는 그대로다).

Revision ID: p7_22_geo_saved_route_20261217
Revises: p7_21_plot_layout_20261216
Create Date: 2026-12-17
"""
import sqlalchemy as sa
from alembic import op

revision = 'p7_22_geo_saved_route_20261217'
down_revision = 'p7_21_plot_layout_20261216'
branch_labels = None
depends_on = None


def upgrade():
    if 'geo_saved_route' in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        'geo_saved_route',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('name', sa.String(80), nullable=False),
        sa.Column('points', sa.Text(), nullable=False),
        sa.Column('mode', sa.String(16), nullable=False, server_default='car'),
        sa.Column('created_by', sa.String(64), nullable=True),
        sa.Column('shared', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('sort_order', sa.Float(), nullable=False, server_default='0'),
        sa.Column('created_at', sa.Float(), nullable=False))


def downgrade():
    if 'geo_saved_route' in set(sa.inspect(op.get_bind()).get_table_names()):
        op.drop_table('geo_saved_route')
