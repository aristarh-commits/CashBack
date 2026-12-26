"""Деньги: реестр выплат — «выплачено» только после зачисления

До 035 планировщик campaign_manager сам помечал созревший кэшбэк выплаченным,
хотя деньги никто не переводил. Теперь сотрудник формирует реестр, отдаёт файл
банку и подтверждает зачисление — тогда начисления и становятся PAID.

* ``payout_registers`` — реестр: что в него вошло (итоги), кто сформировал и чем
  кончилось. OPEN — ждёт зачисления, такой один: пока он открыт, долги клиентов
  за возвраты посчитаны в нём, и второй удержал бы их снова. CONFIRMED — деньги
  зачислены, CANCELLED — реестр отменён, начисления войдут в следующий;
* ``payout_register_lines`` — по строке на начисление. ``amount`` — сколько
  ушло в банк, ``held`` — удержано за возвращённые покупки. Суммы не меняются:
  покупку, возвращённую после отправки файла, удержит следующий реестр.
  ``credited``: NULL — реестр открыт, false — банк не зачислил или реестр
  отменён;
* ``erasure_waits_for``: обезличиванию мешает только кэшбэк, который ещё
  выплатят, — не нулевой, оставшийся от возвращённой покупки, — и открытый
  реестр.

Порядок выката: миграция — до campaign_manager. Прежний campaign_manager на новой
схеме работает и по-прежнему сам помечает кэшбэк выплаченным.

Revision ID: 035
Revises: 034
Create Date: 2026-12-26
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "035"
down_revision: Union[str, None] = "034"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = postgresql.UUID(as_uuid=True)

_WAITS_SQL = """
CREATE OR REPLACE FUNCTION erasure_waits_for(p_user_id UUID) RETURNS TEXT[] AS $$
    SELECT array_remove(ARRAY[
        CASE WHEN {payout}
             THEN 'payout' END,
        CASE WHEN EXISTS (SELECT 1 FROM unpaid_purchases_open WHERE user_id = p_user_id)
               OR EXISTS (SELECT 1 FROM dead_letters_open
                           WHERE event ->> 'user_id' = p_user_id::text)
             THEN 'operations' END
    ]::TEXT[], NULL)
$$ LANGUAGE sql STABLE;
"""
_ANY_PENDING = """EXISTS (SELECT 1 FROM cashback_accruals
                           WHERE user_id = p_user_id AND status = 'PENDING')"""
_TO_BE_PAID = """EXISTS (SELECT 1 FROM cashback_accruals a
                           WHERE a.user_id = p_user_id AND a.status = 'PENDING'
                             AND (a.cashback_amount > 0
                                  OR EXISTS (SELECT 1 FROM payout_register_lines l
                                              WHERE l.accrual_id = a.accrual_id
                                                AND l.credited IS NULL)))"""


def _employee(name: str) -> sa.Column:
    return sa.Column(
        name, UUID, sa.ForeignKey("admin_users.user_id", ondelete="SET NULL"), nullable=True
    )


def _count(name: str) -> sa.Column:
    return sa.Column(name, sa.Integer, nullable=False, server_default="0")


def _money(name: str) -> sa.Column:
    return sa.Column(name, sa.Numeric(15, 2), nullable=False, server_default="0")


def upgrade() -> None:
    op.create_table(
        "payout_registers",
        sa.Column("register_id", sa.Integer, sa.Identity(), primary_key=True),
        sa.Column("status", sa.Text, nullable=False, server_default="OPEN"),
        # Покупки до этого времени: начало месяца, в который платят.
        sa.Column("purchased_before", sa.DateTime(timezone=True), nullable=False),
        # Строк в файле. Кому после удержания переводить нечего, в нём нет.
        _count("customers"),
        _count("purchases"),
        _money("amount"),
        _money("held"),
        _count("refused_customers"),
        _money("refused_amount"),
        _employee("created_by"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        _employee("closed_by"),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('OPEN', 'CONFIRMED', 'CANCELLED')", name="ck_payout_register_status"
        ),
        sa.CheckConstraint(
            "(status = 'OPEN') = (closed_at IS NULL)", name="ck_payout_register_closed"
        ),
    )
    op.create_index(
        "uq_payout_register_open",
        "payout_registers",
        ["status"],
        unique=True,
        postgresql_where=sa.text("status = 'OPEN'"),
    )
    op.create_table(
        "payout_register_lines",
        sa.Column(
            "register_id",
            sa.Integer,
            sa.ForeignKey("payout_registers.register_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column(
            "accrual_id",
            UUID,
            sa.ForeignKey("cashback_accruals.accrual_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("held", sa.Numeric(15, 2), nullable=False),
        sa.Column("credited", sa.Boolean, nullable=True),
        sa.CheckConstraint("amount >= 0 AND held >= 0", name="ck_payout_line_amounts"),
    )
    # Начисление уходит в банк один раз: снова — только если его не зачислили.
    op.create_index(
        "uq_payout_line_accrual",
        "payout_register_lines",
        ["accrual_id"],
        unique=True,
        postgresql_where=sa.text("credited IS NOT FALSE"),
    )
    op.create_index("ix_payout_line_accrual", "payout_register_lines", ["accrual_id"])
    op.execute(_WAITS_SQL.format(payout=_TO_BE_PAID))


def downgrade() -> None:
    op.execute(_WAITS_SQL.format(payout=_ANY_PENDING))
    op.drop_table("payout_register_lines")
    op.drop_table("payout_registers")
