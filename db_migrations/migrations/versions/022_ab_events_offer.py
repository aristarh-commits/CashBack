"""A/B: событие эксперимента относится к предложению.

``ab_events.recommendation_id`` — какое предложение показали (IMPRESSION, пишет
recommendation_api) и приняли (CONVERSION, пишет mobile_api). По нему принятие
находит вариант, в котором предложение показали. На предложение — одно событие
каждого вида.

У прежних событий и у демо-данных предложения нет: остаётся NULL.

Порядок выката: миграция — до новых recommendation_api, mobile_api и
campaign_manager. Прежние версии на новой схеме работают, но в эксперименте не
участвуют.

Revision ID: 022
Revises: 021
Create Date: 2026-12-24
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "022"
down_revision: Union[str, None] = "021"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        """
        ALTER TABLE ab_events
          ADD COLUMN recommendation_id uuid
              REFERENCES recommendations (recommendation_id) ON DELETE SET NULL
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX uq_ab_events_offer
            ON ab_events (recommendation_id, event_type)
         WHERE recommendation_id IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE ab_events DROP COLUMN recommendation_id")
