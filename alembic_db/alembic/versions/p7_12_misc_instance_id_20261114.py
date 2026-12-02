# coding=utf-8
"""P7-12: 설치 고유 ID (misc.instance_id).

다른 AoT 가 이 서버를 하위 장치로 붙일 때(장치 명세 `/api/device/manifest`) 이 서버가
누구인지 가리키는 값이다. 같은 서버를 두 번 붙였는지, 서버끼리 서로를 하위로 붙여
순환이 생겼는지를 이 값으로 가린다.

기존 행에는 여기서 새 UUID 를 채운다. 신규 설치는 db.create_all() 이 칸을 만들고
모델 기본값(set_uuid)이 값을 채운다.

**복제본은 ID 를 공유한다.** DB 파일·볼륨을 통째로 복사하거나 설정 내보내기를 다른
서버에 가져오면 ID 도 따라간다. 하드웨어를 옮긴 경우에는 그게 맞는 동작이고, 시험용
복제본이면 상위가 "같은 서버이거나 복제본" 으로 보고 경고해야 한다 — ID 를 몰래
다시 만들지 않는다(다시 만들면 이미 붙어 있던 상위가 이 서버를 잃는다).

재실행 안전: 칸이 있으면 추가를 건너뛰고, 빈 행만 채운다. downgrade 는 칸을 지운다.

Revision ID: p7_12_misc_instance_id_20261114
Revises: p7_11_ai_card_raised_at_20261109
Create Date: 2026-11-14
"""
import uuid

import sqlalchemy as sa
from alembic import op

revision = 'p7_12_misc_instance_id_20261114'
down_revision = 'p7_11_ai_card_raised_at_20261109'
branch_labels = None
depends_on = None

TABLE = 'misc'
COLUMN = 'instance_id'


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

    bind = op.get_bind()
    rows = bind.execute(sa.text(
        "SELECT id FROM misc WHERE instance_id IS NULL OR instance_id = ''")).fetchall()
    for (row_id,) in rows:
        bind.execute(
            sa.text("UPDATE misc SET instance_id = :v WHERE id = :i"),
            {'v': str(uuid.uuid4()), 'i': row_id})


def downgrade():
    if not _has_table():
        return
    if COLUMN in _columns():
        with op.batch_alter_table(TABLE, schema=None) as batch_op:
            batch_op.drop_column(COLUMN)
