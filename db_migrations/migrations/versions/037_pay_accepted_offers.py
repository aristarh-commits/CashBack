"""Принятое предложение оплачивается, даже если клиент перестал подходить под кампанию

RFM и сегмент клиента пересчитываются каждую ночь. Предложение он принял, когда
подходил, а начисление проверяло его заново: за обещанную покупку не платили.
Теперь кому предложить и кому заплатить — разные вопросы:

* ``payable_campaigns(user, mcc, amount, at)`` — кампании, которые заплатят по
  принятому предложению: статус, даты, категория и её минимум, последнее согласие,
  бюджет, дневной лимит, предел клиента за месяц. Сегмент, RFM и контрольную группу
  проверили, когда клиент принимал предложение; подходит ли он сейчас — столбец
  ``in_target``;
* ``eligible_campaigns`` — те же кампании, но только с ``in_target``: по ней
  предлагают. Условия и строки — как в 029;
* ``payable_refusals(campaign, user, mcc, amount, at)`` — почему по принятому
  предложению не заплатят: ``campaign_refusals`` без сегмента, RFM и контрольной группы.

Порядок выката: миграция — до transaction_listener, mobile_api и ETL. Прежние
версии на новой схеме работают и платят по-старому.

Revision ID: 037
Revises: 036
Create Date: 2026-12-27
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "037"
down_revision: Union[str, None] = "036"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = """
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
    name                   TEXT"""

# Кого кампания выбирает. Неизвестный сегмент или RFM даёт NULL — «не подходит».
_IN_TARGET = """(c.target_segment_ids IS NULL
            OR cardinality(c.target_segment_ids) = 0
            OR u.segment_id = ANY(c.target_segment_ids))
       AND ((c.rfm_min IS NULL AND c.rfm_max IS NULL)
            OR (u.rfm_score IS NOT NULL
                AND (c.rfm_min IS NULL OR u.rfm_score >= c.rfm_min)
                AND (c.rfm_max IS NULL OR u.rfm_score <= c.rfm_max)))
       AND NOT in_campaign_control(c.campaign_id, u.user_id, c.control_share)"""


def _campaigns_sql(
    name: str, *, column: str = "", value: str = "", condition: str = "", order: str = ""
) -> str:
    """Условия ``eligible_campaigns`` из 029, кроме ``_IN_TARGET`` (миграции не
    импортируют друг друга)."""
    return f"""
CREATE OR REPLACE FUNCTION {name}(
    p_user_id UUID,
    p_mcc TEXT,
    p_amount NUMERIC,
    p_at TIMESTAMPTZ
) RETURNS TABLE ({_COLUMNS}{column}
) AS $$
    SELECT c.campaign_id,
           cc.mcc_code::text,
           c.cashback_rate::numeric,
           c.rate_tiers,
           COALESCE(cc.min_transaction_amount, c.min_transaction_amount)::numeric,
           c.allowed_channels,
           c.budget_total::numeric,
           c.budget_spent::numeric,
           c.daily_limit::numeric,
           spent.spent_today,
           c.start_date,
           c.end_date,
           c.name::text{value}
      FROM users u
      JOIN campaign_categories cc
        ON cc.mcc_code = p_mcc::bpchar
      JOIN cashback_campaigns c
        ON c.campaign_id = cc.campaign_id
      -- последнее согласие клиента; нет записи — нет строки (не положено)
      CROSS JOIN LATERAL (
            SELECT uc.status
              FROM user_consents uc
             WHERE uc.user_id = u.user_id
               AND uc.consent_type = 'personalised_cashback'
             ORDER BY uc.created_at DESC, uc.consent_id DESC
             LIMIT 1
      ) consent
      CROSS JOIN LATERAL (
            SELECT COALESCE(sum(a.cashback_amount), 0)::numeric AS spent_today
              FROM cashback_accruals a
             WHERE a.campaign_id = c.campaign_id
               AND LEAST(a.transaction_at, a.accrued_at)
                   >= cashback_day_start(LEAST(p_at, now()))
               AND LEAST(a.transaction_at, a.accrued_at)
                   < cashback_day_start(LEAST(p_at, now())) + interval '24 hours'
      ) spent
     WHERE u.user_id = p_user_id
       AND (c.status = 'ACTIVE'
            OR (c.status = 'COMPLETED' AND c.active_until >= c.end_date))
       AND c.archived_at IS NULL
       AND p_at >= c.start_date
       AND p_at <  c.end_date
       AND (p_amount IS NULL
            OR p_amount >= COALESCE(cc.min_transaction_amount,
                                    c.min_transaction_amount, 0))
       AND consent.status = 'GRANTED'
       AND c.budget_total - c.budget_spent > 0
       AND (c.daily_limit IS NULL OR spent.spent_today < c.daily_limit)
       AND (c.max_cashback_per_month IS NULL
            OR client_cashback_left(c.campaign_id, u.user_id, p_at) > 0)
{condition}{order}
$$ LANGUAGE sql STABLE;
"""


_ELIGIBLE_SQL = f"""
CREATE OR REPLACE FUNCTION eligible_campaigns(
    p_user_id UUID,
    p_mcc TEXT,
    p_amount NUMERIC,
    p_at TIMESTAMPTZ
) RETURNS TABLE ({_COLUMNS}
) AS $$
    SELECT p.campaign_id, p.mcc_code, p.cashback_rate, p.rate_tiers,
           p.min_transaction_amount, p.allowed_channels, p.budget_total, p.budget_spent,
           p.daily_limit, p.spent_today, p.start_date, p.end_date, p.name
      FROM payable_campaigns(p_user_id, p_mcc, p_amount, p_at) p
     WHERE p.in_target
     ORDER BY p.cashback_rate DESC, p.start_date DESC, p.campaign_id
$$ LANGUAGE sql STABLE;
"""

_PAYABLE_REFUSALS_SQL = """
CREATE FUNCTION payable_refusals(
    p_campaign_id UUID,
    p_user_id UUID,
    p_mcc TEXT,
    p_amount NUMERIC,
    p_at TIMESTAMPTZ
) RETURNS TEXT[] AS $$
    SELECT array_remove(array_remove(array_remove(
               campaign_refusals(p_campaign_id, p_user_id, p_mcc, p_amount, p_at),
               'segment'), 'rfm'), 'control_group')
$$ LANGUAGE sql STABLE;
"""


def upgrade() -> None:
    op.execute(
        _campaigns_sql(
            "payable_campaigns",
            column=",\n    in_target              BOOLEAN",
            value=f",\n           {_IN_TARGET}",
        )
    )
    op.execute(_ELIGIBLE_SQL)
    op.execute(_PAYABLE_REFUSALS_SQL)


def downgrade() -> None:
    op.execute(
        _campaigns_sql(
            "eligible_campaigns",
            condition=f"       AND {_IN_TARGET}\n",
            order="     ORDER BY c.cashback_rate DESC, c.start_date DESC, c.campaign_id",
        )
    )
    op.execute("DROP FUNCTION payable_refusals(UUID, UUID, TEXT, NUMERIC, TIMESTAMPTZ);")
    op.execute("DROP FUNCTION payable_campaigns(UUID, TEXT, NUMERIC, TIMESTAMPTZ);")
