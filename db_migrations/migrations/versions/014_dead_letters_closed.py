"""Деньги: разобранные сообщения из DLQ начислений

Сообщение, которое transaction_listener не смог обработать, лежит в топике
``transactions.accrual.dlq``. Из середины топика запись не убрать, поэтому то,
что с ней уже разобрались, помнит ``dead_letters_closed``: отложенное =
топик минус эта таблица. Пишет и читает её команда ``python -m app.dlq``
(services/transaction_listener/app/dlq.py).

``outcome`` — чем кончилась повторная обработка (``accrued``, ``no_offer`` …)
либо ``dismissed``: закрыли вручную, причина — в ``reason``.

``message_at`` — часть ключа: если топик пересоздать, offset'ы начнутся с нуля
и новое сообщение нельзя принять за давно разобранное.

Порядок выката: любой — без таблицы не работает только сама команда.

Revision ID: 014
Revises: 013
Create Date: 2026-12-23
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "014"
down_revision: Union[str, None] = "013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "dead_letters_closed",
        sa.Column("topic", sa.String(249), nullable=False),  # предел имени топика Kafka
        sa.Column("partition_id", sa.Integer(), nullable=False),
        sa.Column("message_offset", sa.BigInteger(), nullable=False),
        sa.Column("message_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("outcome", sa.String(64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("closed_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("topic", "partition_id", "message_offset", "message_at"),
        sa.CheckConstraint(
            "(outcome = 'dismissed') = (reason IS NOT NULL)",
            name="ck_dead_letters_closed_dismissed_with_reason",
        ),
    )


def downgrade() -> None:
    op.drop_table("dead_letters_closed")
