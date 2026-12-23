"""Деньги: когда начисление стало выплаченным

``cashback_accruals.paid_at`` ставит вместе со статусом PAID планировщик
campaign_manager (задача ``pay-due-cashback``): начисление созревает через
``CASHBACK_HOLD_DAYS`` дней после ``accrued_at``.

У строк, которые стали PAID раньше (их писал только демо-сидер), время
неизвестно — остаётся NULL.

Порядок выката: миграция — до нового campaign_manager. Без неё задача выплаты
падает (алерт ``CashbackPayoutFailing``), остальное работает.

Revision ID: 015
Revises: 014
Create Date: 2026-12-23
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "015"
down_revision: Union[str, None] = "014"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CHECK = "ck_accrual_paid_at_only_when_paid"


def upgrade() -> None:
    # Журнал заблокирован до COMMIT: добавить пустую колонку и один раз
    # прочитать таблицу ради CHECK. Начисления в это время ждут.
    op.execute("SET LOCAL lock_timeout = '5s';")
    op.add_column("cashback_accruals",
                  sa.Column("paid_at", sa.TIMESTAMP(timezone=True), nullable=True))
    op.create_check_constraint(CHECK, "cashback_accruals", "paid_at IS NULL OR status = 'PAID'")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s';")
    op.drop_constraint(CHECK, "cashback_accruals", type_="check")
    op.drop_column("cashback_accruals", "paid_at")
