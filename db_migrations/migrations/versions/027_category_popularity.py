"""Популярность категорий: сколько клиентов покупали в каждой за последние 90 дней

Новым клиентам, у которых ещё нет признаков, предложения показывают в порядке
популярности категорий. Порядок был зашит в коде recommendation_api. Теперь его
каждую ночь считает этап ``popularity`` cashback_daily_etl
(services/etl/app/popularity.py), а recommendation_api читает отсюда.

Пустая таблица — «ещё не считали»: действует прежний порядок из кода.

Строку этапа создаёт миграция, как у остальных (018, 026): иначе расчёт, который
не прошёл ни разу, ничем себя не выдал бы.

Порядок выката: миграция, затем ETL и recommendation_api в любом порядке. ETL без
таблицы роняет только новый этап, recommendation_api остаётся на порядке из кода.

Revision ID: 027
Revises: 026
Create Date: 2026-12-25
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "027"
down_revision: Union[str, None] = "026"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "category_popularity",
        sa.Column("mcc_code", sa.CHAR(4), primary_key=True),
        sa.Column("buyers", sa.Integer, nullable=False),
        sa.Column(
            "computed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("buyers > 0", name="ck_category_popularity_buyers"),
    )
    op.execute("INSERT INTO etl_stage_success (stage) VALUES ('popularity') ON CONFLICT DO NOTHING")


def downgrade() -> None:
    op.execute("DELETE FROM etl_stage_success WHERE stage = 'popularity'")
    op.drop_table("category_popularity")
