"""Алерты: когда последний раз удалась резервная копия Postgres

Журнал начислений хранится только в Postgres. Копию делает и проверяет
восстановлением задание чарта (helm/cashback/files/postgres-backup.sh), здесь
оно отмечает время, campaign_manager отдаёт его метрикой, и о вставших копиях
сообщает алерт.

Строка одна, и создаёт её первая попытка, а не миграция: без строки алерт
молчит — копии делает сама база или они не включены. Пока ни одна копия не
удалась, отсчёт идёт от первой попытки.

Порядок выката: миграция → campaign_manager. Копия без таблицы не делается.

Revision ID: 025
Revises: 024
Create Date: 2026-12-25
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "025"
down_revision: Union[str, None] = "024"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "postgres_backup",
        sa.Column("only_row", sa.Boolean(), primary_key=True, server_default=sa.text("true")),
        sa.Column("first_attempt_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        # Момент, на который снята копия, а не когда она закончилась.
        sa.Column("succeeded_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("file", sa.Text(), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.CheckConstraint("only_row", name="ck_postgres_backup_only_row"),
    )


def downgrade() -> None:
    op.drop_table("postgres_backup")
