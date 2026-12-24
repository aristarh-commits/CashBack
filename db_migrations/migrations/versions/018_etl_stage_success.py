"""Алерты: когда ночной запуск ETL в последний раз удался

Упавший или не начавшийся запуск ETL виден только в Airflow. Каждый этап
запуска, закончившись, отмечает здесь время (services/etl/app/stages.py),
campaign_manager отдаёт его метрикой, и Prometheus замечает, что отметка
устарела, — неважно, упал этап, не дошла до него очередь или стоит весь Airflow.

Строки создаёт миграция, со временем наката: иначе ETL, который не запустился
ни разу, ничем себя не выдал бы.

Порядок выката: миграция → ETL и campaign_manager. Без таблицы прогон ETL
красный, но покупки загружаются.

Revision ID: 018
Revises: 017
Create Date: 2026-12-24
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "018"
down_revision: Union[str, None] = "017"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# app/stages.py сервиса etl; совпадение держит его интеграционный тест.
STAGES = ("load", "features", "reconcile", "quarantine", "cleanup")


def upgrade() -> None:
    table = op.create_table(
        "etl_stage_success",
        sa.Column("stage", sa.String(32), primary_key=True),
        sa.Column("succeeded_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.bulk_insert(table, [{"stage": stage} for stage in STAGES])


def downgrade() -> None:
    op.drop_table("etl_stage_success")
