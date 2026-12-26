"""Карточка клиента: почему за покупку не заплатили

Причина отказа жила только в логах transaction_listener, и поддержка не могла
ответить клиенту, куда делся его кэшбэк.

* ``accrual_refusals`` — покупки, на которые у клиента было предложение, но
  кэшбэк не начислен, с причиной. Пишет transaction_listener, остаётся первая
  причина: она ближе всего к моменту покупки. Покупок без предложения здесь нет:
  это почти весь поток. Внешних ключей нет, числа и id без ограничений: запись
  о причине не должна мешать обработке самой покупки.
* ``campaign_refusals(campaign, user, mcc, amount, at)`` — какие условия
  ``eligible_campaigns`` не выполнены, пустой массив — кампания клиенту
  положена. Условия повторяют ``eligible_campaigns``, совпадение держит тест.
  ``p_mcc = NULL`` — кампания в целом, без категории и суммы.
* Роль ``SUPPORT`` — видит карточку клиента и больше ничего.

Порядок выката: миграция — до новых transaction_listener и campaign_manager.
Прежние версии на новой схеме работают.

Revision ID: 030
Revises: 029
Create Date: 2026-12-26
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "030"
down_revision: Union[str, None] = "029"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ROLES_BEFORE = ("ADMIN", "MARKETER", "ANALYST")

# Условие «не выполнено» — это и false, и NULL: WHERE отбрасывает оба.
_REFUSALS_SQL = """
CREATE FUNCTION campaign_refusals(
    p_campaign_id UUID,
    p_user_id UUID,
    p_mcc TEXT,
    p_amount NUMERIC,
    p_at TIMESTAMPTZ
) RETURNS TEXT[] AS $$
    SELECT array_remove(ARRAY[
        CASE WHEN (c.archived_at IS NULL
                   AND (c.status = 'ACTIVE'
                        OR (c.status = 'COMPLETED' AND c.active_until >= c.end_date)))
                  IS NOT TRUE THEN 'not_active' END,
        CASE WHEN (p_at >= c.start_date) IS NOT TRUE THEN 'not_started' END,
        CASE WHEN (p_at < c.end_date) IS NOT TRUE THEN 'ended' END,
        CASE WHEN NOT EXISTS (SELECT 1 FROM campaign_categories x
                               WHERE x.campaign_id = c.campaign_id
                                 AND (p_mcc IS NULL OR x.mcc_code = p_mcc::bpchar))
             THEN 'category' END,
        CASE WHEN (p_amount IS NULL
                   OR p_amount >= COALESCE(cc.min_transaction_amount,
                                           c.min_transaction_amount, 0))
                  IS NOT TRUE THEN 'amount' END,
        CASE WHEN (c.target_segment_ids IS NULL
                   OR cardinality(c.target_segment_ids) = 0
                   OR u.segment_id = ANY(c.target_segment_ids))
                  IS NOT TRUE THEN 'segment' END,
        CASE WHEN (consent.status = 'GRANTED') IS NOT TRUE THEN 'consent' END,
        CASE WHEN ((c.rfm_min IS NULL AND c.rfm_max IS NULL)
                   OR (u.rfm_score IS NOT NULL
                       AND (c.rfm_min IS NULL OR u.rfm_score >= c.rfm_min)
                       AND (c.rfm_max IS NULL OR u.rfm_score <= c.rfm_max)))
                  IS NOT TRUE THEN 'rfm' END,
        CASE WHEN in_campaign_control(c.campaign_id, u.user_id, c.control_share)
             THEN 'control_group' END,
        CASE WHEN (c.budget_total - c.budget_spent > 0) IS NOT TRUE THEN 'budget' END,
        CASE WHEN (c.daily_limit IS NULL
                   OR (SELECT COALESCE(sum(a.cashback_amount), 0)
                         FROM cashback_accruals a
                        WHERE a.campaign_id = c.campaign_id
                          AND LEAST(a.transaction_at, a.accrued_at)
                              >= cashback_day_start(LEAST(p_at, now()))
                          AND LEAST(a.transaction_at, a.accrued_at)
                              < cashback_day_start(LEAST(p_at, now())) + interval '24 hours'
                      ) < c.daily_limit)
                  IS NOT TRUE THEN 'daily_limit' END,
        CASE WHEN (c.max_cashback_per_month IS NULL
                   OR client_cashback_left(c.campaign_id, u.user_id, p_at) > 0)
                  IS NOT TRUE THEN 'monthly_cap' END
    ]::TEXT[], NULL)
      FROM cashback_campaigns c
      JOIN users u ON u.user_id = p_user_id
      LEFT JOIN campaign_categories cc
        ON cc.campaign_id = c.campaign_id AND cc.mcc_code = p_mcc::bpchar
      LEFT JOIN LATERAL (
            SELECT uc.status
              FROM user_consents uc
             WHERE uc.user_id = u.user_id
               AND uc.consent_type = 'personalised_cashback'
             ORDER BY uc.created_at DESC, uc.consent_id DESC
             LIMIT 1
      ) consent ON true
     WHERE c.campaign_id = p_campaign_id
$$ LANGUAGE sql STABLE;
"""


def upgrade() -> None:
    op.create_table(
        "accrual_refusals",
        sa.Column("transaction_id", sa.Text(), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("campaign_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("recommendation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("mcc_code", sa.Text(), nullable=False),
        sa.Column("amount", sa.Numeric(), nullable=False),
        sa.Column("transaction_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        # Для not_eligible — что вернула campaign_refusals.
        sa.Column("causes", postgresql.ARRAY(sa.Text()), nullable=False,
                  server_default=sa.text("'{}'")),
        sa.Column("refused_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index("ix_accrual_refusals_user", "accrual_refusals",
                    ["user_id", sa.text("transaction_at DESC")])
    op.execute(_REFUSALS_SQL)
    # Права роли — из дефолтов campaign_manager (rbac.py): новое значение типа
    # до COMMIT использовать нельзя.
    op.execute("ALTER TYPE admin_role ADD VALUE IF NOT EXISTS 'SUPPORT';")


def downgrade() -> None:
    op.execute("DROP FUNCTION campaign_refusals(UUID, UUID, TEXT, NUMERIC, TIMESTAMPTZ);")
    op.drop_table("accrual_refusals")
    # Убрать значение из типа нельзя, тип создаётся заново. Прежняя версия роли
    # SUPPORT не знает: такие учётные записи отключаются, а не получают чужие права.
    op.execute("DELETE FROM role_permissions WHERE role = 'SUPPORT';")
    op.execute("UPDATE admin_users SET is_active = false WHERE role::text = 'SUPPORT';")
    op.execute("ALTER TABLE admin_users ALTER COLUMN role DROP DEFAULT;")
    op.execute("ALTER TYPE admin_role RENAME TO admin_role_030;")
    postgresql.ENUM(*ROLES_BEFORE, name="admin_role").create(op.get_bind())
    op.execute(
        "ALTER TABLE admin_users ALTER COLUMN role TYPE admin_role "
        "USING CASE WHEN role::text = 'SUPPORT' THEN 'ANALYST' ELSE role::text END::admin_role;"
    )
    op.execute("ALTER TABLE admin_users ALTER COLUMN role SET DEFAULT 'ANALYST';")
    op.execute("DROP TYPE admin_role_030;")
