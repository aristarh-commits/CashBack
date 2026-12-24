"""Алерты: когда модель обучалась в последний раз и чем это кончилось

Модель переобучает CronJob раз в неделю. Упал он, не запустился или проверка
качества забраковала новую модель — рекомендации молча работают на старой.
ml_training после обучения пишет сюда время и исход
(services/ml_training/app/status.py), campaign_manager отдаёт их метриками.

* ``trained_at`` — конец последнего обучения; строку создаёт миграция, со
  временем наката: иначе обучение, которого не было ни разу, себя не выдало бы;
* ``outcome`` — исход промоушена, ``NULL`` — обучения ещё не было;
* ``rejected`` — новую модель забраковали; «не лучше действующей» сюда не входит.

Порядок выката: миграция → ml_training и campaign_manager. Без таблицы модель
обучается и продвигается, но отметки нет.

Revision ID: 020
Revises: 019
Create Date: 2026-12-24
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "020"
down_revision: Union[str, None] = "019"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# app/promote_model.py сервиса ml_training, MODEL_NAME.
MODEL = "cashback_lgbm_ranker"


def upgrade() -> None:
    table = op.create_table(
        "ml_training_status",
        sa.Column("model", sa.String(64), primary_key=True),
        sa.Column("trained_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("outcome", sa.String(64), nullable=True),
        sa.Column("rejected", sa.Boolean(), nullable=False,
                  server_default=sa.text("false")),
    )
    op.bulk_insert(table, [{"model": MODEL}])


def downgrade() -> None:
    op.drop_table("ml_training_status")
