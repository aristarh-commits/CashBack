"""B31: паритет признаков — ETL пишет ровно столбцы user_rfm_features.

Строка, которую ETL вставляет в ClickHouse и зеркалит в Redis
``features:{user_id}``, — это и есть признаки, из которых recommendation_api
строит строку кандидата, а ml_training — обучающую выборку
(services/ml_training/tests/unit/test_data_loader.py сверяет её с той же
DDL). Расхождение раньше молча превращалось в нули при выдаче.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.feature_eng import RFM_QUERY, TOP50_MCC

REPO = Path(__file__).resolve().parents[4]
RFM_DDL = REPO / "infrastructure/clickhouse/migrations/002_create_user_rfm_features.sql"
SEEDER = REPO / "scripts/seed_demo_data.py"


def _ddl_columns() -> list[str]:
    body = RFM_DDL.read_text().split("(", 1)[1].split("ENGINE")[0].rsplit(")", 1)[0]
    body = re.sub(r"--[^\n]*", "", body)
    return re.findall(
        r"(?:^|,)\s*([a-z_][a-z0-9_]*)\s+(?:UInt|Int|Float|Decimal|DateTime|UUID)", body, flags=re.M
    )


def _query_columns() -> list[str]:
    select = RFM_QUERY.split("FROM purchases_net")[0]
    return ["user_id"] + re.findall(r"\bAS\s+([a-z_][a-z0-9_]*)", select)


def test_rfm_query_produces_exactly_the_feature_table_columns():
    ddl = _ddl_columns()
    assert ddl[:2] == ["user_id", "computed_at"]  # computed_at — DEFAULT now()
    assert sorted(_query_columns()) == sorted(c for c in ddl if c != "computed_at")


def test_per_mcc_features_cover_top50():
    cols = set(_query_columns())
    assert {f"freq_{m}" for m in TOP50_MCC} <= cols
    assert {f"amt_{m}" for m in TOP50_MCC} <= cols


def test_demo_seeder_counts_the_same_purchases():
    """Сидер считает признаки своей копией запроса: иначе первая же ночь после
    демо-данных изменила бы их сама собой."""
    source = RFM_QUERY[RFM_QUERY.index("FROM ") :].format(window_days=90)
    assert "purchases_net" in source and "amount > 0" in source
    assert source in SEEDER.read_text(encoding="utf-8")
