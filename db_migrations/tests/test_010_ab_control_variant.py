"""010: явная роль контрольного варианта A/B (B34).

* бэкфил: у каждого эксперимента ровно один контроль — первый вариант из
  ``ab_experiments.variants``, иначе ``control`` / ``baseline``, иначе первый
  по алфавиту (как считались результаты до 010);
* ``uq_ab_variant_control`` — второй контроль в эксперименте отвергается;
* upgrade → downgrade → upgrade возвращает схему 009 и не трогает данные.
"""

from __future__ import annotations

import json
import uuid

import psycopg2
import pytest
from dbm_support import run_alembic

pytestmark = pytest.mark.integration


def _query(dsn: str, sql: str, *params):
    conn = psycopg2.connect(dsn)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(sql, params or None)
            return cur.fetchall() if cur.description else None
    finally:
        conn.close()


def _experiment(dsn: str, names: list[str], *, jsonb_order: list[str] | None = None) -> str:
    exp_id = str(uuid.uuid4())
    variants = json.dumps([{"name": n} for n in jsonb_order]) if jsonb_order else None
    _query(
        dsn,
        "INSERT INTO ab_experiments (experiment_id, name, status, target_metric, "
        "start_date, variants) VALUES (%s, %s, 'ACTIVE', 'acceptance_rate', now(), "
        "%s::jsonb)",
        exp_id,
        f"exp-{exp_id[:8]}",
        variants,
    )
    for n in names:
        _query(
            dsn,
            "INSERT INTO ab_variants (variant_id, experiment_id, name, traffic_weight, "
            "strategy_class) VALUES (%s, %s, %s, %s, 'S')",
            str(uuid.uuid4()),
            exp_id,
            n,
            1 / len(names),
        )
    return exp_id


def _controls(dsn: str, exp_id: str) -> list[str]:
    return [
        n
        for (n,) in _query(
            dsn,
            "SELECT name FROM ab_variants WHERE experiment_id = %s " "AND is_control ORDER BY name",
            exp_id,
        )
    ]


def test_backfill_marks_exactly_one_control_per_experiment(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "009")
    # Порядок формы создания: «Вариант A (контроль)» первым — даже против алфавита.
    by_jsonb = _experiment(fresh_dsn, ["morning", "evening"], jsonb_order=["morning", "evening"])
    by_name = _experiment(fresh_dsn, ["treatment", "control"])
    by_baseline = _experiment(fresh_dsn, ["new-ranker", "Baseline", "zeta"])
    by_alphabet = _experiment(fresh_dsn, ["morning", "evening"])  # сидер до 010
    empty = _experiment(fresh_dsn, [])

    run_alembic(fresh_dsn, "upgrade", "010")
    assert _controls(fresh_dsn, by_jsonb) == ["morning"]
    assert _controls(fresh_dsn, by_name) == ["control"]
    assert _controls(fresh_dsn, by_baseline) == ["Baseline"]
    assert _controls(fresh_dsn, by_alphabet) == ["evening"]
    assert _controls(fresh_dsn, empty) == []


def test_second_control_in_an_experiment_is_rejected(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "010")
    exp_id = _experiment(fresh_dsn, ["a", "b"])
    _query(
        fresh_dsn,
        "UPDATE ab_variants SET is_control = (name = 'a') WHERE experiment_id = %s",
        exp_id,
    )
    with pytest.raises(psycopg2.errors.UniqueViolation):
        _query(
            fresh_dsn, "UPDATE ab_variants SET is_control = true WHERE experiment_id = %s", exp_id
        )
    # Новый вариант по умолчанию — не контроль.
    _query(
        fresh_dsn,
        "INSERT INTO ab_variants (variant_id, experiment_id, name, traffic_weight, "
        "strategy_class) VALUES (%s, %s, 'c', 0, 'S')",
        str(uuid.uuid4()),
        exp_id,
    )
    assert _controls(fresh_dsn, exp_id) == ["a"]


def test_cycle_restores_009_schema_and_keeps_variants(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "009")
    exp_id = _experiment(fresh_dsn, ["control", "treatment"])
    columns_009 = _query(
        fresh_dsn,
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'ab_variants' ORDER BY column_name",
    )
    run_alembic(fresh_dsn, "upgrade", "010")
    assert _query(fresh_dsn, "SELECT version_num FROM alembic_version") == [("010",)]
    run_alembic(fresh_dsn, "downgrade", "009")
    assert (
        _query(
            fresh_dsn,
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'ab_variants' ORDER BY column_name",
        )
        == columns_009
    )
    assert (
        _query(
            fresh_dsn,
            "SELECT indexname FROM pg_indexes " "WHERE indexname = 'uq_ab_variant_control'",
        )
        == []
    )
    assert _query(
        fresh_dsn, "SELECT count(*) FROM ab_variants WHERE experiment_id = %s", exp_id
    ) == [(2,)]
    run_alembic(fresh_dsn, "upgrade", "010")
    assert _controls(fresh_dsn, exp_id) == ["control"]
