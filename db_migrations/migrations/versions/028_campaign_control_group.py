"""Контрольная группа кампании и измеренный эффект кэшбэка

Доля ``control_share`` подходящих клиентов не получает предложений кампании.
Разница трат этих клиентов и остальных — покупки, которых без кэшбэка не было бы:

* ``cashback_campaigns.control_share`` — доля, 0…0.5. У существующих кампаний 0:
  предложения уже показаны всем, и сравнивать их не с кем;
* ``in_campaign_control(campaign, user, share)`` — в контроле ли клиент. Решает
  хеш пары, поэтому ответ один и тот же всегда и у всех сервисов, а группы разных
  кампаний не совпадают. Хранить состав групп не нужно;
* ``eligible_campaigns`` не отдаёт кампанию её контрольной группе. Остальные
  условия — как в миграции 016;
* ``campaign_effects`` — сравнение групп. Пишет этап ``effect`` cashback_daily_etl
  (services/etl/app/effect.py), читает campaign_manager.

Строку этапа создаёт миграция, как у остальных (018, 026, 027).

Порядок выката: миграция, затем campaign_manager и ETL. Прежние версии сервисов на
новой схеме работают: их кампании создаются без контрольной группы.

Revision ID: 028
Revises: 027
Create Date: 2026-12-26
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "028"
down_revision: Union[str, None] = "027"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LOCK_TIMEOUT = "5s"

# Первые 32 бита md5 — равномерное число 0…2^32-1. Каждый аргумент использован один
# раз: PostgreSQL подставляет такую функцию в запрос, а не вызывает её.
_IN_CONTROL_SQL = """
CREATE FUNCTION in_campaign_control(p_campaign_id UUID, p_user_id UUID, p_share NUMERIC)
RETURNS BOOLEAN AS $$
    SELECT ('x' || substr(md5(p_campaign_id::text || ':' || p_user_id::text), 1, 8))
               ::bit(32)::bigint < p_share * 4294967296
$$ LANGUAGE sql IMMUTABLE PARALLEL SAFE;
"""

_NOT_IN_CONTROL = """       AND NOT in_campaign_control(c.campaign_id, u.user_id, c.control_share)
"""


def _eligible_campaigns_sql(not_in_control: str) -> str:
    """``eligible_campaigns`` из 016 (миграции не импортируют друг друга)."""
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
{not_in_control}       AND c.budget_total - c.budget_spent > 0
       AND (c.daily_limit IS NULL OR spent.spent_today < c.daily_limit)
     ORDER BY c.cashback_rate DESC, c.start_date DESC, c.campaign_id
$$ LANGUAGE sql STABLE;
"""


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}';")
    op.add_column(
        "cashback_campaigns",
        sa.Column("control_share", sa.Numeric(3, 2), nullable=False, server_default="0"),
    )
    op.create_check_constraint(
        "ck_campaign_control_share", "cashback_campaigns", "control_share BETWEEN 0 AND 0.5"
    )
    op.execute(_IN_CONTROL_SQL)
    op.execute(_eligible_campaigns_sql(_NOT_IN_CONTROL))

    op.create_table(
        "campaign_effects",
        sa.Column(
            "campaign_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("cashback_campaigns.campaign_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        # Покупки каких дней сравнили.
        sa.Column("since", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("until", sa.TIMESTAMP(timezone=True), nullable=False),
        # Клиентов в группе, из них покупали, средние траты на клиента группы.
        sa.Column("offered_clients", sa.Integer, nullable=False),
        sa.Column("offered_buyers", sa.Integer, nullable=False),
        sa.Column("offered_avg", sa.Numeric(15, 2), nullable=False),
        sa.Column("control_clients", sa.Integer, nullable=False),
        sa.Column("control_buyers", sa.Integer, nullable=False),
        sa.Column("control_avg", sa.Numeric(15, 2), nullable=False),
        # Лишние покупки всей группы с предложениями: оценка ± margin (95 %).
        sa.Column("extra_amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("extra_margin", sa.Numeric(18, 2), nullable=False),
        # Кэшбэк кампании на момент расчёта: с ним сравнивают extra_amount.
        sa.Column("cashback", sa.Numeric(15, 2), nullable=False),
        sa.Column(
            "computed_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.execute("INSERT INTO etl_stage_success (stage) VALUES ('effect') ON CONFLICT DO NOTHING")


def downgrade() -> None:
    op.execute("DELETE FROM etl_stage_success WHERE stage = 'effect'")
    op.drop_table("campaign_effects")
    op.execute(_eligible_campaigns_sql(""))
    op.execute("DROP FUNCTION in_campaign_control(UUID, UUID, NUMERIC);")
    op.drop_constraint("ck_campaign_control_share", "cashback_campaigns")
    op.drop_column("cashback_campaigns", "control_share")
