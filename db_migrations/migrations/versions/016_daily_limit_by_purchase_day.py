"""Дневной лимит — по московским суткам и по дню покупки

``spent_today`` в ``eligible_campaigns`` считал начисления с полуночи UTC
(3 часа ночи по Москве) по времени начисления и без верхней границы. Поэтому
покупка, опоздавшая на несколько дней, сравнивалась с тратами за все эти дни
и упиралась в чужой лимит. Теперь это расход за московские сутки покупки:

* ``cashback_day_start(at)`` — начало московских суток, единственное место,
  где задан их часовой пояс; её же вызывает ``GET /campaigns/{id}/budget``;
* начисление относится к дню покупки — ``LEAST(transaction_at, accrued_at)``.
  ``transaction_at`` пуст у начислений до миграции 015 (LEAST пропускает
  NULL) — тогда это день начисления; покупка «из будущего» (часы продюсера) —
  тоже: иначе она обошла бы лимит дня, в который её оплатили;
* индекс ``ix_accruals_campaign_day`` (по ``accrued_at``) заменён индексом по
  этому же выражению.

Лимиты кампаний не меняются. Остальные условия — как в миграции 012.

Порядок выката: миграция — до нового campaign_manager (эндпоинт бюджета
вызывает ``cashback_day_start``). Прежние версии сервисов на новой схеме
работают; лимит у всех меняется сразу, вместе с миграцией.

Revision ID: 016
Revises: 015
Create Date: 2026-12-23
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "016"
down_revision: Union[str, None] = "015"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LOCK_TIMEOUT = "5s"

# Одно выражение — функция подставляется в запрос и не мешает индексу.
_DAY_START_SQL = """
CREATE FUNCTION cashback_day_start(p_at TIMESTAMPTZ) RETURNS TIMESTAMPTZ AS $$
    SELECT date_trunc('day', p_at AT TIME ZONE 'Europe/Moscow') AT TIME ZONE 'Europe/Moscow'
$$ LANGUAGE sql IMMUTABLE PARALLEL SAFE;
"""

# В Москве нет перехода на летнее время: сутки — всегда 24 часа.
_SPENT_ON_PURCHASE_DAY = """LEAST(a.transaction_at, a.accrued_at)
                   >= cashback_day_start(LEAST(p_at, now()))
               AND LEAST(a.transaction_at, a.accrued_at)
                   < cashback_day_start(LEAST(p_at, now())) + interval '24 hours'"""

_SPENT_SINCE_UTC_MIDNIGHT = """a.accrued_at >= date_trunc('day', LEAST(p_at, now())
                                                     AT TIME ZONE 'UTC')
                                   AT TIME ZONE 'UTC'"""


def _eligible_campaigns_sql(spent_on_the_day: str) -> str:
    """``eligible_campaigns`` из 012; отличается только расход за день
    (миграции не импортируют друг друга: каждая — снимок на момент написания)."""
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
               AND {spent_on_the_day}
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
       AND c.budget_total - c.budget_spent > 0
       AND (c.daily_limit IS NULL OR spent.spent_today < c.daily_limit)
     ORDER BY c.cashback_rate DESC, c.start_date DESC, c.campaign_id
$$ LANGUAGE sql STABLE;
"""


def upgrade() -> None:
    # Журнал блокируется на запись, пока строится индекс: секунды на миллион
    # строк. Начисления в это время ждут.
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}';")
    op.execute(_DAY_START_SQL)
    op.create_index("ix_accruals_campaign_purchase_day", "cashback_accruals",
                    ["campaign_id", sa.text("LEAST(transaction_at, accrued_at)")])
    op.execute(_eligible_campaigns_sql(_SPENT_ON_PURCHASE_DAY))
    op.drop_index("ix_accruals_campaign_day", table_name="cashback_accruals")


def downgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}';")
    op.create_index("ix_accruals_campaign_day", "cashback_accruals",
                    ["campaign_id", "accrued_at"])
    op.execute(_eligible_campaigns_sql(_SPENT_SINCE_UTC_MIDNIGHT))
    op.drop_index("ix_accruals_campaign_purchase_day", table_name="cashback_accruals")
    op.execute("DROP FUNCTION cashback_day_start(TIMESTAMPTZ);")
