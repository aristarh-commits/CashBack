"""Отметка об обучении в настоящем Postgres, схема — настоящие миграции."""

from __future__ import annotations

import pytest
from app import status
from app.promote_model import PromotionDecision

from tests.integration.test_data_loader_pg import pg_dsn, pytestmark  # noqa: F401


@pytest.fixture
def row(pg_dsn):  # noqa: F811
    """Читает отметку: (модель, исход, брак, свежая ли)."""
    import psycopg2

    conn = psycopg2.connect(pg_dsn)
    conn.autocommit = True

    def _read() -> tuple:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT model, outcome, rejected, trained_at > now() - interval '1 minute' "
                "FROM ml_training_status"
            )
            (only,) = cur.fetchall()
            return only

    def _age() -> None:
        with conn.cursor() as cur:
            cur.execute("UPDATE ml_training_status SET trained_at = now() - interval '9 days'")

    _read.age = _age
    yield _read
    conn.close()


def test_training_moves_the_time_and_manual_promotion_does_not(row, pg_dsn):  # noqa: F811
    model = "cashback_lgbm_ranker"
    async_dsn = pg_dsn.replace("postgresql://", "postgresql+asyncpg://", 1)

    row.age()
    assert status.note_training(PromotionDecision(False, "below_auc_floor"), async_dsn)
    assert row() == (model, "below_auc_floor", True, True)

    row.age()
    promoted = PromotionDecision(True, "promoted", version="7")
    assert status.note_manual_promotion(promoted, async_dsn)
    assert row() == (model, "promoted", False, False)

    assert status.note_training(PromotionDecision(False, "auc_delta_too_small"), async_dsn)
    assert row() == (model, "auc_delta_too_small", False, True)
