"""A/B: явная роль контрольного варианта (stage D — B34)

Раньше ``GET /experiments/{id}/results`` брал контроль и тест по алфавиту
имени варианта: у эксперимента «morning / evening» контролем становился
«evening», знак эффекта переворачивался, и UI мог советовать «катить в
прод» проигравший вариант.

* ``ab_variants.is_control`` — вариант, с которым сравнивают остальные;
  ``uq_ab_variant_control`` — не больше одного контроля на эксперимент.
* Бэкфил существующих экспериментов (у каждого — ровно один контроль):
  первый вариант из ``ab_experiments.variants`` (порядок формы создания:
  «Вариант A (контроль)» — первым), если JSONB заполнен; иначе вариант с
  именем ``control`` / ``baseline``; иначе — первый по алфавиту (как
  считались результаты до 010, чтобы их знак не менялся задним числом).

Downgrade убирает колонку и индекс; данные остальных колонок не меняются.

Revision ID: 010
Revises: 009
Create Date: 2026-12-22
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "010"
down_revision: Union[str, None] = "009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "ab_variants",
        sa.Column("is_control", sa.Boolean(), nullable=False,
                  server_default=sa.text("false")),
    )
    op.execute(
        """
        WITH ranked AS (
            SELECT v.variant_id,
                   row_number() OVER (
                       PARTITION BY v.experiment_id
                       ORDER BY (v.name = e.variants -> 0 ->> 'name') DESC NULLS LAST,
                                (lower(v.name) IN ('control', 'baseline')) DESC,
                                v.name
                   ) AS rn
              FROM ab_variants v
              JOIN ab_experiments e USING (experiment_id)
        )
        UPDATE ab_variants v
           SET is_control = true
          FROM ranked r
         WHERE r.variant_id = v.variant_id AND r.rn = 1
        """
    )
    op.create_index(
        "uq_ab_variant_control", "ab_variants", ["experiment_id"], unique=True,
        postgresql_where=sa.text("is_control"),
    )


def downgrade() -> None:
    op.drop_index("uq_ab_variant_control", table_name="ab_variants")
    op.drop_column("ab_variants", "is_control")
