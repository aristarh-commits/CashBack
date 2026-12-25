"""Алерты: этап «история Airflow» ночного запуска ETL

Очистка истории Airflow — новый этап cashback_daily_etl
(services/etl/app/airflow_history.py). Строку создаёт миграция, как и у
остальных этапов (018): иначе очистка, которая не прошла ни разу, ничем себя не
выдала бы.

Порядок выката любой: ETL без этой строки создаст её сам, а без нового ETL
алерт сработает через 26 часов.

Revision ID: 026
Revises: 025
Create Date: 2026-12-25
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "026"
down_revision: Union[str, None] = "025"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("INSERT INTO etl_stage_success (stage) VALUES ('history') ON CONFLICT DO NOTHING")


def downgrade() -> None:
    op.execute("DELETE FROM etl_stage_success WHERE stage = 'history'")
