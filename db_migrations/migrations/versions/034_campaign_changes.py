"""Пополнение бюджета и продление срока у запущенной кампании

Условия запущенной кампании не меняются, поэтому кампания с кончившимся бюджетом
останавливалась насовсем: добавить денег или дней было нельзя.

``campaign_changes`` — запрос сотрудника и решение другого:

* ``budget_from``, ``end_from`` — как было в момент запроса; ``budget_to``,
  ``end_to`` — как станет, NULL — не меняется. ``ck_campaign_change_grows``: бюджет
  только растёт, срок только отодвигается — обещанное клиентам не отнять;
* ``status`` — PENDING, пока решения нет; у кампании такой запрос один
  (``uq_campaign_change_pending``);
* ``ck_campaign_change_two_people`` — подтверждает не тот, кто запросил.

В ``cashback_campaigns`` новые значения записывает campaign_manager вместе с
подтверждением, одной транзакцией.

Порядок выката: миграция, затем campaign_manager и фронтенд.

Revision ID: 034
Revises: 033
Create Date: 2026-12-26
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "034"
down_revision: Union[str, None] = "033"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = postgresql.UUID(as_uuid=True)


def _employee(name: str) -> sa.Column:
    return sa.Column(
        name, UUID, sa.ForeignKey("admin_users.user_id", ondelete="SET NULL"), nullable=True
    )


def upgrade() -> None:
    op.create_table(
        "campaign_changes",
        sa.Column("change_id", UUID, primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "campaign_id",
            UUID,
            sa.ForeignKey("cashback_campaigns.campaign_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("status", sa.Text, nullable=False, server_default="PENDING"),
        sa.Column("budget_from", sa.Numeric(15, 2), nullable=False),
        sa.Column("budget_to", sa.Numeric(15, 2), nullable=True),
        sa.Column("end_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_to", sa.DateTime(timezone=True), nullable=True),
        _employee("requested_by"),
        sa.Column(
            "requested_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        _employee("decided_by"),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.Text, nullable=True),
        sa.CheckConstraint(
            "status IN ('PENDING', 'APPROVED', 'REJECTED', 'WITHDRAWN')",
            name="ck_campaign_change_status",
        ),
        sa.CheckConstraint(
            "(budget_to IS NOT NULL OR end_to IS NOT NULL)"
            " AND (budget_to IS NULL OR budget_to > budget_from)"
            " AND (end_to IS NULL OR end_to > end_from)",
            name="ck_campaign_change_grows",
        ),
        sa.CheckConstraint(
            "(status = 'PENDING') = (decided_at IS NULL)", name="ck_campaign_change_decided"
        ),
        sa.CheckConstraint(
            "status <> 'APPROVED' OR decided_by <> requested_by",
            name="ck_campaign_change_two_people",
        ),
    )
    op.create_index(
        "ix_campaign_changes_campaign", "campaign_changes", ["campaign_id", "requested_at"]
    )
    op.create_index(
        "uq_campaign_change_pending",
        "campaign_changes",
        ["campaign_id"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING'"),
    )


def downgrade() -> None:
    op.drop_table("campaign_changes")
