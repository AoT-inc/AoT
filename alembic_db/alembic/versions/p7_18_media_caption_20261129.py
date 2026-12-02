# coding=utf-8
"""P7-18: photo captions (media_caption).

One short text per photo (note attachment or camera frame) so voice mode, which cannot see
image blocks, can still speak about the photo. Re-runnable; downgrade drops the table
(captions only — photos and notes stay).

Revision ID: p7_18_media_caption_20261129
Revises: p7_17_camera_share_20261129
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = 'p7_18_media_caption_20261129'
down_revision = 'p7_17_camera_share_20261129'
branch_labels = None
depends_on = None

TABLE = 'media_caption'


def upgrade():
    if TABLE in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        TABLE,
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('ref', sa.String(400), nullable=False, unique=True),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('source', sa.String(40), nullable=False, server_default='human'),
        sa.Column('image_sha256', sa.String(64), nullable=True),
        sa.Column('written_by', sa.String(64), nullable=True),
        sa.Column('written_at', sa.DateTime(), nullable=False))


def downgrade():
    if TABLE in set(sa.inspect(op.get_bind()).get_table_names()):
        op.drop_table(TABLE)
