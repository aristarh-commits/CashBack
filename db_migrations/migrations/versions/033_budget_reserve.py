"""Запас бюджета для принятых предложений

Клиент принял предложение, а бюджет кампании кончился раньше его покупки —
обещанный кэшбэк не начислялся. Теперь последние 10 % бюджета платят только за
уже принятое:

* ``campaign_budget_reserved(total, spent)`` — от бюджета остался только запас;
* ``offerable_campaigns(user, mcc, amount, at)`` — кампании, которые клиенту можно
  предложить: ``eligible_campaigns`` без тех, у кого остался только запас. Её
  зовут выдача, приём предложения и охват клиента.

``eligible_campaigns`` по-прежнему отвечает, платить ли за покупку: по ней
начисление тратит бюджет до конца, вместе с запасом.

Порядок выката: миграция — до recommendation_api, mobile_api и campaign_manager.
Прежние версии на новой схеме работают, но запаса не соблюдают.

Revision ID: 033
Revises: 032
Create Date: 2026-12-26
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "033"
down_revision: Union[str, None] = "032"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_RESERVED_SQL = """
CREATE FUNCTION campaign_budget_reserved(p_total NUMERIC, p_spent NUMERIC)
RETURNS BOOLEAN AS $$
    SELECT p_spent >= p_total * 0.9
$$ LANGUAGE sql IMMUTABLE PARALLEL SAFE;
"""

# Столбцы — как у eligible_campaigns (029): вызовы различаются только именем.
_OFFERABLE_SQL = """
CREATE FUNCTION offerable_campaigns(
    p_user_id UUID,
    p_mcc TEXT,
    p_amount NUMERIC,
    p_at TIMESTAMPTZ
) RETURNS TABLE (
    campaign_id            UUID,
    mcc_code               TEXT,
    cashback_rate          NUMERIC,
    rate_tiers             JSONB,
    min_transaction_amount NUMERIC,
    allowed_channels       TEXT[],
    budget_total           NUMERIC,
    budget_spent           NUMERIC,
    daily_limit            NUMERIC,
    spent_today            NUMERIC,
    start_date             TIMESTAMPTZ,
    end_date               TIMESTAMPTZ,
    name                   TEXT
) AS $$
    SELECT e.*
      FROM eligible_campaigns(p_user_id, p_mcc, p_amount, p_at) e
     WHERE NOT campaign_budget_reserved(e.budget_total, e.budget_spent)
$$ LANGUAGE sql STABLE;
"""


def upgrade() -> None:
    op.execute(_RESERVED_SQL)
    op.execute(_OFFERABLE_SQL)


def downgrade() -> None:
    op.execute("DROP FUNCTION offerable_campaigns(UUID, TEXT, NUMERIC, TIMESTAMPTZ);")
    op.execute("DROP FUNCTION campaign_budget_reserved(NUMERIC, NUMERIC);")
