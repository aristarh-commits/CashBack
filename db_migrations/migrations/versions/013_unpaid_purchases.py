"""Деньги: рабочий список ночной сверки

``unpaid_purchases`` — покупки, по которым кэшбэк положен, а начисления нет.
Пишет их задача ``find_unpaid_purchases`` DAG ``cashback_daily_etl``
(services/etl/app/reconcile.py). Клиент, кампания и категория — в
``recommendations``.

``unpaid_purchases_open`` — находки, с которыми ещё надо разобраться: оффер и
покупка не оплачены, находка не закрыта вручную. По ней campaign_manager
отдаёт метрику ``unpaid_purchases_open`` (алерт ``UnpaidPurchasesFound``).

Закрыть находку, по которой платить не нужно::

    UPDATE unpaid_purchases SET dismissed_at = now(), dismiss_reason = '…'
     WHERE transaction_id = '…';

На оффер — одна открытая находка: платят по нему один раз. После закрытия
следующая сверка может найти по нему другую покупку.

Порядок выката: миграция — до новых ETL и campaign_manager. Без неё задача
сверки и экспорт метрики падают, остальное работает.

Revision ID: 013
Revises: 012
Create Date: 2026-12-23
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "013"
down_revision: Union[str, None] = "012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s';")  # FK берёт блокировку recommendations
    op.create_table(
        "unpaid_purchases",
        sa.Column("transaction_id", sa.String(128), primary_key=True),
        sa.Column(
            "recommendation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("recommendations.recommendation_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("amount", sa.Numeric(15, 2), nullable=False),
        # Сколько начислил бы движок на момент сверки.
        sa.Column("cashback", sa.Numeric(15, 2), nullable=False),
        sa.Column("transaction_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("found_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("dismissed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("dismiss_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "(dismissed_at IS NULL) = (dismiss_reason IS NULL)",
            name="ck_unpaid_purchases_dismissed_with_reason",
        ),
    )
    op.create_index("uq_unpaid_purchases_open_offer", "unpaid_purchases", ["recommendation_id"],
                    unique=True, postgresql_where=sa.text("dismissed_at IS NULL"))
    op.execute(
        """
        CREATE VIEW unpaid_purchases_open AS
        SELECT u.transaction_id, u.recommendation_id, r.user_id, r.campaign_id,
               r.mcc_code, u.amount, u.cashback, u.transaction_at, u.found_at
          FROM unpaid_purchases u
          JOIN recommendations r USING (recommendation_id)
         WHERE u.dismissed_at IS NULL
           AND NOT EXISTS (SELECT 1 FROM cashback_accruals a
                            WHERE a.recommendation_id = u.recommendation_id
                               OR a.transaction_id = u.transaction_id);
        """
    )


def downgrade() -> None:
    op.execute("DROP VIEW unpaid_purchases_open;")
    op.drop_table("unpaid_purchases")
