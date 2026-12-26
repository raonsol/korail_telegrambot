"""korail_checks, admin_chats: 코레일 통신 일일 점검 기록과 운영 알림을 받는 텔레그램 대화

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-26
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0010"
down_revision: Union[str, None] = "0009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "korail_checks",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("trigger", sa.String(length=10), nullable=False),
        sa.Column("check_date", sa.String(length=8), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("failed_step", sa.String(length=10), nullable=True),
        sa.Column("error_code", sa.String(length=40), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("search_ms", sa.Integer(), nullable=True),
        sa.Column("login_ms", sa.Integer(), nullable=True),
        sa.Column("login_skipped", sa.String(length=20), nullable=True),
        sa.Column("login_rejected_fp", sa.String(length=64), nullable=True),
        sa.Column("alert", sa.String(length=10), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("korail_checks") as batch:
        batch.create_index("ix_korail_checks_check_date", ["check_date"])
        batch.create_index("ix_korail_checks_started_at", ["started_at"])
    op.create_table(
        "admin_chats",
        sa.Column("chat_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("chat_id"),
    )


def downgrade() -> None:
    op.drop_table("admin_chats")
    with op.batch_alter_table("korail_checks") as batch:
        batch.drop_index("ix_korail_checks_started_at")
        batch.drop_index("ix_korail_checks_check_date")
    op.drop_table("korail_checks")
