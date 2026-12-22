"""Рекомендации: срок SNOOZE в БД и индексы жизненного цикла (stage E — B52)

Раньше «отложить» планировало реактивацию задачей APScheduler в памяти
процесса mobile_api: рестарт или другая реплика — и задача терялась, а
реактивированная строка (SNOOZE → PENDING) нигде не выдавалась. В EXPIRED
рекомендации не переводил никто.

* ``recommendations.snoozed_until`` — когда отложенный оффер снова
  показывается. Пишется в том же UPDATE, что и отклик SNOOZE; выдача
  mobile_api показывает такой оффер один раз (обнуляет колонку), статус
  остаётся SNOOZE — отклик учтён в воронке и в обучении как был.
* Бэкфил: у строк в SNOOZE срок = отклик + 3 дня (``snooze_days`` по
  умолчанию); у строки без ``responded_at`` — от ``generated_at``.
* ``ix_recommendations_snoozed`` — выборка «пора показать снова» по клиенту;
  ``ix_recommendations_open_expiry`` — sweep открытых офферов с истёкшим
  сроком (PENDING/SNOOZE → EXPIRED).

Downgrade убирает индексы и колонку; статусы строк не меняются.

Revision ID: 011
Revises: 010
Create Date: 2026-12-22
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "011"
down_revision: Union[str, None] = "010"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "recommendations",
        sa.Column("snoozed_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        """
        UPDATE recommendations
           SET snoozed_until = COALESCE(responded_at, generated_at) + interval '3 days'
         WHERE response_status = 'SNOOZE'
        """
    )
    op.create_index(
        "ix_recommendations_snoozed", "recommendations", ["user_id", "snoozed_until"],
        postgresql_where=sa.text(
            "response_status = 'SNOOZE' AND snoozed_until IS NOT NULL"),
    )
    op.create_index(
        "ix_recommendations_open_expiry", "recommendations", ["expires_at"],
        postgresql_where=sa.text("response_status IN ('PENDING', 'SNOOZE')"),
    )


def downgrade() -> None:
    op.drop_index("ix_recommendations_open_expiry", table_name="recommendations")
    op.drop_index("ix_recommendations_snoozed", table_name="recommendations")
    op.drop_column("recommendations", "snoozed_until")
