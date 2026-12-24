"""Деньги: возврат покупки уменьшает или отменяет кэшбэк

* ``purchase_refunds`` — возвраты из топика ``transactions.refunds``, пишет
  transaction_listener. Возврат хранится и тогда, когда покупка ещё не
  начислена: начислят её уже за вычетом возвращённого. Без FK: возвращают и
  покупки, о которых проект не знает;
* ``cashback_accruals.refunded_amount`` — сколько от покупки вернули;
  ``refunded_cashback`` — сколько кэшбэка из-за этого отменено. Отменённое
  вычтено из ``cashback_amount`` и из ``budget_spent`` кампании, поэтому
  сверка бюджета с журналом и дневной лимит считаются как прежде;
* ``cashback_accruals.paid_amount`` — сколько выплатили на самом деле. NULL —
  ровно ``cashback_amount``. Расходятся они в двух случаях: покупку вернули
  после выплаты (выплачено больше положенного) и возвращённое удержали из этой
  выплаты (меньше). Долг клиента — сумма ``paid_amount - cashback_amount`` по
  его выплатам; отдельно он нигде не хранится;
* ``unpaid_purchases_open`` не показывает покупки, возвращённые целиком.

Порядок выката: миграция — до новых transaction_listener, campaign_manager,
mobile_api и ETL. Прежние версии на новой схеме работают, но возвратов не
видят.

Revision ID: 021
Revises: 020
Create Date: 2026-12-24
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "021"
down_revision: Union[str, None] = "020"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PAID_CHECK = "ck_accrual_paid_amount_only_when_paid"
REFUND_CHECK = "ck_accrual_refund_within_purchase"

OPEN_VIEW = """
CREATE OR REPLACE VIEW unpaid_purchases_open AS
SELECT u.transaction_id, u.recommendation_id, r.user_id, r.campaign_id,
       r.mcc_code, u.amount, u.cashback, u.transaction_at, u.found_at
  FROM unpaid_purchases u
  JOIN recommendations r USING (recommendation_id)
 WHERE u.dismissed_at IS NULL
   AND NOT EXISTS (SELECT 1 FROM cashback_accruals a
                    WHERE a.recommendation_id = u.recommendation_id
                       OR a.transaction_id = u.transaction_id){refunded};
"""
NOT_REFUNDED = """
   AND u.amount > COALESCE((SELECT sum(p.amount) FROM purchase_refunds p
                             WHERE p.transaction_id = u.transaction_id
                               AND p.user_id = r.user_id), 0)"""


def upgrade() -> None:
    # Журнал заблокирован до COMMIT: колонки с постоянным значением по
    # умолчанию таблицу не переписывают, её один раз читают CHECK и индекс.
    op.execute("SET LOCAL lock_timeout = '5s';")
    op.create_table(
        "purchase_refunds",
        sa.Column("refund_id", sa.String(128), primary_key=True),
        sa.Column("transaction_id", sa.String(128), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("refunded_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("recorded_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.CheckConstraint("amount > 0", name="ck_purchase_refunds_amount_positive"),
    )
    op.create_index("ix_purchase_refunds_transaction", "purchase_refunds", ["transaction_id"])

    for column in ("refunded_amount", "refunded_cashback"):
        op.add_column("cashback_accruals", sa.Column(column, sa.Numeric(15, 2), nullable=False,
                                                     server_default=sa.text("0")))
    op.add_column("cashback_accruals", sa.Column("paid_amount", sa.Numeric(15, 2), nullable=True))
    op.create_check_constraint(PAID_CHECK, "cashback_accruals",
                               "paid_amount IS NULL OR status = 'PAID'")
    op.create_check_constraint(
        REFUND_CHECK, "cashback_accruals",
        "refunded_amount = 0 OR refunded_amount BETWEEN 0 AND transaction_amount",
    )
    # Долги клиентов: таких строк единицы, выплата ищет их на каждом шаге.
    op.create_index("ix_accruals_paid_differently", "cashback_accruals", ["user_id"],
                    postgresql_where=sa.text("paid_amount IS NOT NULL"))
    op.execute(OPEN_VIEW.format(refunded=NOT_REFUNDED))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s';")
    op.execute(OPEN_VIEW.format(refunded=""))
    op.drop_index("ix_accruals_paid_differently", table_name="cashback_accruals")
    op.drop_constraint(REFUND_CHECK, "cashback_accruals", type_="check")
    op.drop_constraint(PAID_CHECK, "cashback_accruals", type_="check")
    op.drop_column("cashback_accruals", "paid_amount")
    op.drop_column("cashback_accruals", "refunded_cashback")
    op.drop_column("cashback_accruals", "refunded_amount")
    op.drop_table("purchase_refunds")
