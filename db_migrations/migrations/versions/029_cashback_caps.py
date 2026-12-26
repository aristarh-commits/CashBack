"""Потолок кэшбэка: за покупку и на клиента в месяц

Без него одна покупка на 1 млн ₽ при ставке 5 % забирала 50 000 ₽ бюджета. Оба
предела необязательны (NULL — без предела), покупка сверх них оплачивается до
предела, а не отклоняется:

* ``cashback_campaigns.max_cashback_per_purchase`` — его применяет
  ``calculate_cashback``: предел действует у всех, кто считает кэшбэк;
* ``cashback_campaigns.max_cashback_per_month`` — сколько клиент получит по кампании
  за покупки одного месяца. ``client_cashback_left(campaign, user, at)`` — сколько ему
  осталось; NULL — предела нет. Месяц — московский и по дате покупки, как у выплаты
  и дневного лимита (016). Возврат покупки освобождает место;
* ``purchase_cashback(campaign, user, mcc, amount, at)`` — кэшбэк за покупку с обоими
  пределами. Его зовут начисление, ночная сверка и сидер;
* ``eligible_campaigns`` не отдаёт кампанию клиенту, который свой месяц выбрал: иначе
  ему предложили бы кэшбэк, которого не будет. Остальные условия — как в 028.

Порядок выката: миграция, transaction_listener, затем campaign_manager — раньше
кампанию с пределом не создать. Прежний transaction_listener месячный предел
соблюдал бы только целиком: последняя покупка месяца могла бы его превысить.

Revision ID: 029
Revises: 028
Create Date: 2026-12-26
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "029"
down_revision: Union[str, None] = "028"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LOCK_TIMEOUT = "5s"
CAPS = ("max_cashback_per_purchase", "max_cashback_per_month")

_MONTH_START_SQL = """
CREATE FUNCTION cashback_month_start(p_at TIMESTAMPTZ) RETURNS TIMESTAMPTZ AS $$
    SELECT date_trunc('month', p_at AT TIME ZONE 'Europe/Moscow') AT TIME ZONE 'Europe/Moscow'
$$ LANGUAGE sql IMMUTABLE PARALLEL SAFE;
"""

# Дата начисления — вместо даты покупки, когда та неизвестна (до 015) или из будущего.
_CLIENT_LEFT_SQL = """
CREATE FUNCTION client_cashback_left(p_campaign_id UUID, p_user_id UUID, p_at TIMESTAMPTZ)
RETURNS NUMERIC AS $$
    SELECT c.max_cashback_per_month
           - (SELECT COALESCE(sum(a.cashback_amount), 0)
                FROM cashback_accruals a
               WHERE a.user_id = p_user_id
                 AND a.campaign_id = c.campaign_id
                 AND cashback_month_start(LEAST(a.transaction_at, a.accrued_at))
                     = cashback_month_start(LEAST(p_at, now())))
      FROM cashback_campaigns c
     WHERE c.campaign_id = p_campaign_id
       AND c.max_cashback_per_month IS NOT NULL
$$ LANGUAGE sql STABLE;
"""

# LEAST пропускает NULL: нет предела — остаётся calculate_cashback.
_PURCHASE_CASHBACK_SQL = """
CREATE FUNCTION purchase_cashback(
    p_campaign_id UUID,
    p_user_id UUID,
    p_mcc TEXT,
    p_amount NUMERIC,
    p_at TIMESTAMPTZ
) RETURNS NUMERIC AS $$
    SELECT GREATEST(0, LEAST(calculate_cashback(p_campaign_id, p_mcc, p_amount),
                             client_cashback_left(p_campaign_id, p_user_id, p_at)))
$$ LANGUAGE sql STABLE;
"""

_CAP_NOT_REACHED = """       AND (c.max_cashback_per_month IS NULL
            OR client_cashback_left(c.campaign_id, u.user_id, p_at) > 0)
"""


def _calculate_cashback_sql(*, capped: bool) -> str:
    """``calculate_cashback`` из 009; ``capped`` — с пределом за покупку."""
    declare = "\n    v_max            NUMERIC;" if capped else ""
    column = ",\n           c.max_cashback_per_purchase" if capped else ""
    into = ", v_max" if capped else ""

    def result(expression: str) -> str:
        return f"LEAST(ROUND({expression}, 2), v_max)" if capped else f"ROUND({expression}, 2)"

    return f"""
CREATE OR REPLACE FUNCTION calculate_cashback(
    p_campaign_id UUID,
    p_mcc TEXT,
    p_amount NUMERIC
) RETURNS NUMERIC AS $$
DECLARE
    v_tiers          JSONB;
    v_default_rate   NUMERIC;
    v_min            NUMERIC;
    v_in_category    BOOLEAN;
    v_cashback       NUMERIC := 0;
    v_tier           RECORD;
    v_segment        NUMERIC;{declare}
BEGIN
    SELECT c.rate_tiers, c.cashback_rate,
           COALESCE(cc.min_transaction_amount, c.min_transaction_amount),
           cc.campaign_id IS NOT NULL{column}
      INTO v_tiers, v_default_rate, v_min, v_in_category{into}
      FROM cashback_campaigns c
      LEFT JOIN campaign_categories cc
             ON cc.campaign_id = c.campaign_id
            AND cc.mcc_code = p_mcc::bpchar
     WHERE c.campaign_id = p_campaign_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'campaign % not found', p_campaign_id;
    END IF;

    IF NOT v_in_category THEN
        RETURN 0;
    END IF;

    IF v_min IS NOT NULL AND p_amount < v_min THEN
        RETURN 0;
    END IF;

    IF v_tiers IS NULL OR jsonb_typeof(v_tiers) <> 'array'
       OR jsonb_array_length(v_tiers) = 0 THEN
        RETURN {result('p_amount * v_default_rate / 100')};
    END IF;

    FOR v_tier IN
        SELECT
            COALESCE((value->>'min_amount')::NUMERIC, 0) AS min_amt,
            NULLIF(value->>'max_amount', '')::NUMERIC    AS max_amt,
            (value->>'rate')::NUMERIC                    AS rate
          FROM jsonb_array_elements(v_tiers)
         ORDER BY 1
    LOOP
        IF p_amount <= v_tier.min_amt THEN
            EXIT;
        END IF;
        v_segment := LEAST(p_amount, COALESCE(v_tier.max_amt, p_amount))
                     - v_tier.min_amt;
        IF v_segment > 0 THEN
            v_cashback := v_cashback + v_segment * v_tier.rate / 100;
        END IF;
    END LOOP;

    RETURN {result('v_cashback')};
END;
$$ LANGUAGE plpgsql STABLE;
"""


def _eligible_campaigns_sql(cap_not_reached: str) -> str:
    """``eligible_campaigns`` из 028 (миграции не импортируют друг друга)."""
    return f"""
CREATE OR REPLACE FUNCTION eligible_campaigns(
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
           c.name::text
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
       AND (c.target_segment_ids IS NULL
            OR cardinality(c.target_segment_ids) = 0
            OR u.segment_id = ANY(c.target_segment_ids))
       AND consent.status = 'GRANTED'
       AND ((c.rfm_min IS NULL AND c.rfm_max IS NULL)
            OR (u.rfm_score IS NOT NULL
                AND (c.rfm_min IS NULL OR u.rfm_score >= c.rfm_min)
                AND (c.rfm_max IS NULL OR u.rfm_score <= c.rfm_max)))
       AND NOT in_campaign_control(c.campaign_id, u.user_id, c.control_share)
       AND c.budget_total - c.budget_spent > 0
       AND (c.daily_limit IS NULL OR spent.spent_today < c.daily_limit)
{cap_not_reached}     ORDER BY c.cashback_rate DESC, c.start_date DESC, c.campaign_id
$$ LANGUAGE sql STABLE;
"""


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}';")
    for column in CAPS:
        op.add_column("cashback_campaigns", sa.Column(column, sa.Numeric(15, 2), nullable=True))
        op.create_check_constraint(f"ck_campaign_{column}", "cashback_campaigns", f"{column} > 0")
    op.execute(_MONTH_START_SQL)
    op.execute(_CLIENT_LEFT_SQL)
    op.execute(_calculate_cashback_sql(capped=True))
    op.execute(_PURCHASE_CASHBACK_SQL)
    op.execute(_eligible_campaigns_sql(_CAP_NOT_REACHED))


def downgrade() -> None:
    op.execute(_eligible_campaigns_sql(""))
    op.execute("DROP FUNCTION purchase_cashback(UUID, UUID, TEXT, NUMERIC, TIMESTAMPTZ);")
    op.execute(_calculate_cashback_sql(capped=False))
    op.execute("DROP FUNCTION client_cashback_left(UUID, UUID, TIMESTAMPTZ);")
    op.execute("DROP FUNCTION cashback_month_start(TIMESTAMPTZ);")
    for column in reversed(CAPS):
        op.drop_constraint(f"ck_campaign_{column}", "cashback_campaigns")
        op.drop_column("cashback_campaigns", column)
