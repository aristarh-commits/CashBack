"""users.rfm_score: правило оценки и его паритет с демо-сидером."""

from __future__ import annotations

import importlib.util
import random
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from app.rfm_score import libpq_dsn, rfm_scores, update_users

SEEDER = Path(__file__).resolve().parents[4] / "scripts" / "seed_demo_data.py"


def _rows(n: int, seed: int = 1) -> list[tuple[str, int, int, Decimal]]:
    rng = random.Random(seed)
    return [
        (f"u{i}", rng.randint(0, 120), rng.randint(0, 60), Decimal(rng.randint(0, 9_000_000)) / 100)
        for i in range(n)
    ]


def test_best_client_is_5_and_worst_is_1():
    rows = [(f"u{i}", 100 - i, i, Decimal(i * 100)) for i in range(100)]
    scores = rfm_scores(rows)
    assert (scores["u99"], scores["u0"], scores["u50"]) == (5, 1, 3)
    assert sorted(set(scores.values())) == [1, 2, 3, 4, 5]


def test_equal_clients_and_a_single_one_get_the_middle_score():
    assert set(rfm_scores([(f"u{i}", 3, 5, Decimal(10)) for i in range(7)]).values()) == {3}
    assert rfm_scores([("only", 3, 5, Decimal(10))]) == {"only": 3}
    assert rfm_scores([]) == {}


def test_same_rule_as_the_demo_seeder():
    spec = importlib.util.spec_from_file_location("seed_demo_data_for_etl", SEEDER)
    seeder = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = seeder  # dataclass / NamedTuple ищут модуль
    try:
        spec.loader.exec_module(seeder)
    except ImportError as exc:
        pytest.skip(f"seeder dependency is not installed: {exc}")
    finally:
        sys.modules.pop(spec.name, None)
    rows = _rows(500)
    assert rfm_scores(rows) == seeder.rfm_scores(rows)


@pytest.mark.parametrize(
    "dsn", ["postgresql+asyncpg://u:p@h:5432/db", "postgresql://u:p@h:5432/db"]
)
def test_service_dsn_is_accepted(dsn):
    assert libpq_dsn(dsn) == "postgresql://u:p@h:5432/db"


def test_no_features_leaves_postgres_alone():
    class EmptyClickHouse:
        def query(self, _sql):
            return type("Result", (), {"result_rows": []})()

    assert update_users(EmptyClickHouse(), "postgresql://nobody@127.0.0.1:1/none") == 0
