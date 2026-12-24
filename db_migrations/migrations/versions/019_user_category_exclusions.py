"""Категории кэшбэка, от которых клиент отказался (правило R1)

Клиент сам задаёт их в приложении (mobile_api, ``/v1/mobile/categories``),
recommendation_api такие категории ему не предлагает. Строка есть — категория
исключена; «вернуть» — удалить строку.

В ``eligible_campaigns`` проверка намеренно не добавлена: по ней же идёт
начисление, и отказ отменил бы кэшбэк по уже принятым офферам.

Порядок выката: миграция → recommendation_api и mobile_api. Без таблицы
recommendation_api не отдаёт ни одного оффера.

Revision ID: 019
Revises: 018
Create Date: 2026-12-24
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "019"
down_revision: Union[str, None] = "018"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "user_category_exclusions",
        sa.Column("user_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False),
        sa.Column("mcc_code", sa.CHAR(4), nullable=False),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("user_id", "mcc_code"),
    )


def downgrade() -> None:
    op.drop_table("user_category_exclusions")
