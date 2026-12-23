"""Деньги: запоздавшие покупки и outbox событий (остаток этапа C)

**Запоздавшая покупка** — сделана, пока принятый оффер действовал, а
обработана позже (лаг консьюмера, сбой Postgres). Она должна быть оплачена:

* ``ix_recommendations_accepted`` — listener ищет в Postgres оффер, который
  действовал в момент покупки, когда ключа Redis уже нет. Тем же индексом
  пользуется проверка «в категории уже есть принятый оффер» в mobile_api.
* ``cashback_campaigns.active_until`` — до какого момента кампания была
  ACTIVE; пишет триггер ``trg_campaign_active_until`` при ACTIVE → COMPLETED.
  Планировщик завершает кампанию вскоре после ``end_date``, и покупка, сделанная до
  ``end_date``, но обработанная после завершения, получала ``not_eligible``.
* ``eligible_campaigns``: кампания подходит, если она ACTIVE **или** доработала
  в статусе ACTIVE до своего ``end_date`` и завершена (``COMPLETED``,
  ``active_until >= end_date``). Остальные условия, в том числе
  ``p_at < end_date``, те же, поэтому для выдачи (``p_at = now()``) ничего не меняется: кампания,
  дожившая до ``end_date``, на текущий момент уже не подходит по датам.
  Досрочно завершённая, стоящая на паузе и архивная кампании не платят, как и
  раньше. У завершённых до этой миграции ``active_until`` пуст — не платят тоже.

**Outbox.** ``event_outbox`` — событие пишется той же транзакцией, что и
начисление, а в Kafka его отправляет отдельный цикл transaction_listener и
удаляет строку после подтверждения брокера. Раньше падение процесса или Kafka
между COMMIT и отправкой теряло ``cashback.accrued``.

Порядок выката: миграция — до нового transaction_listener (без таблицы он не
начисляет, а повторяет сообщение). Старый listener со схемой 012 работает.

Downgrade: сначала остановить новый listener и дождаться пустого
``event_outbox`` — таблица удаляется вместе с неотправленными событиями.

Revision ID: 012
Revises: 011
Create Date: 2026-12-23
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "012"
down_revision: Union[str, None] = "011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LOCK_TIMEOUT = "5s"

_STATUS_ACTIVE = "c.status = 'ACTIVE'"
# active_until пуст (завершена с паузы или до 012) → сравнение даёт NULL, и
# кампания не подходит: fail-closed.
_STATUS_ACTIVE_AT_PURCHASE = """(c.status = 'ACTIVE'
            OR (c.status = 'COMPLETED' AND c.active_until >= c.end_date))"""


def _eligible_campaigns_sql(status_condition: str) -> str:
    """``eligible_campaigns`` из 009; отличается только условие на статус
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
               AND a.accrued_at >= date_trunc('day', LEAST(p_at, now())
                                                     AT TIME ZONE 'UTC')
                                   AT TIME ZONE 'UTC'
      ) spent
     WHERE u.user_id = p_user_id
       AND {status_condition}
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


# now() — время того же UPDATE, что проверил end_date <= now() в планировщике.
_ACTIVE_UNTIL_SQL = """
CREATE FUNCTION campaign_active_until() RETURNS trigger AS $$
BEGIN
    IF OLD.status = 'ACTIVE' AND NEW.status = 'COMPLETED' THEN
        NEW.active_until := now();
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}';")

    # 1. оффер, действовавший в момент покупки
    op.execute(
        "CREATE INDEX ix_recommendations_accepted "
        "ON recommendations (user_id, mcc_code, responded_at DESC) "
        "WHERE response_status = 'ACCEPTED';"
    )

    # 2. кампания доработала до своего end_date
    op.add_column(
        "cashback_campaigns",
        sa.Column("active_until", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.execute(_ACTIVE_UNTIL_SQL)
    op.execute(
        "CREATE TRIGGER trg_campaign_active_until "
        "BEFORE UPDATE OF status ON cashback_campaigns "
        "FOR EACH ROW EXECUTE FUNCTION campaign_active_until();"
    )
    op.execute(_eligible_campaigns_sql(_STATUS_ACTIVE_AT_PURCHASE))

    # 3. события, которые ждут отправки в Kafka
    op.create_table(
        "event_outbox",
        sa.Column("event_id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("topic", sa.Text(), nullable=False),
        sa.Column("event_key", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )


def downgrade() -> None:
    op.drop_table("event_outbox")
    op.execute(_eligible_campaigns_sql(_STATUS_ACTIVE))
    op.execute("DROP TRIGGER trg_campaign_active_until ON cashback_campaigns;")
    op.execute("DROP FUNCTION campaign_active_until();")
    op.drop_column("cashback_campaigns", "active_until")
    op.execute("DROP INDEX ix_recommendations_accepted;")
