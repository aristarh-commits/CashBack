"""022: событие A/B-эксперимента относится к предложению.

* на предложение — один показ и одно принятие; события без предложения (демо и
  прежние) не ограничены;
* предложение удалили — событие и итоги эксперимента остаются;
* upgrade → downgrade → upgrade на базе с событиями.
"""

from __future__ import annotations

import uuid

import psycopg2
import pytest
from dbm_support import Pg, run_alembic

pytestmark = pytest.mark.integration


def _assignment(pg: Pg) -> str:
    exp, variant, assignment = (str(uuid.uuid4()) for _ in range(3))
    pg.rows(
        "INSERT INTO ab_experiments (experiment_id, name, target_metric, start_date) "
        "VALUES (%s, %s, 'acceptance_rate', now())",
        exp,
        exp,
    )
    pg.rows(
        "INSERT INTO ab_variants (variant_id, experiment_id, name, traffic_weight, "
        "strategy_class) VALUES (%s, %s, 'a', 1, 'SVDRanker')",
        variant,
        exp,
    )
    pg.rows(
        "INSERT INTO ab_assignments (assignment_id, user_id, experiment_id, variant_id) "
        "VALUES (%s, %s, %s, %s)",
        assignment,
        str(uuid.uuid4()),
        exp,
        variant,
    )
    return assignment


def test_one_event_of_a_kind_per_offer(pg):
    assignment = _assignment(pg)
    offer = pg.recommendation(pg.user(), pg.campaign())
    insert = (
        "INSERT INTO ab_events (assignment_id, event_type, recommendation_id) VALUES (%s, %s, %s)"
    )
    pg.rows(insert, assignment, "IMPRESSION", offer)
    pg.rows(insert, assignment, "CONVERSION", offer)
    for kind in ("IMPRESSION", "CONVERSION"):
        assert isinstance(
            pg.error(insert, assignment, kind, offer), psycopg2.errors.UniqueViolation
        )
    for _ in range(2):
        pg.rows(insert, assignment, "IMPRESSION", None)

    pg.rows("DELETE FROM recommendations WHERE recommendation_id = %s", offer)
    assert pg.rows("SELECT count(*), count(recommendation_id) FROM ab_events") == [(4, 0)]


def test_upgrade_downgrade_upgrade_with_events(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "021")
    conn = psycopg2.connect(fresh_dsn)
    try:
        pg = Pg(conn)

        def rows(sql: str) -> list[tuple]:
            found = pg.rows(sql)
            conn.commit()  # не держать блокировку, пока идёт миграция
            return found

        pg.rows(
            "INSERT INTO ab_events (assignment_id, event_type) VALUES (%s, 'CLICK')",
            _assignment(pg),
        )
        events = "SELECT event_id, assignment_id, event_type::text, event_at FROM ab_events"
        columns = (
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'ab_events' ORDER BY ordinal_position"
        )
        before = rows(events), rows(columns)
        run_alembic(fresh_dsn, "upgrade", "022")
        assert rows(events) == before[0]
        run_alembic(fresh_dsn, "downgrade", "021")
        assert (rows(events), rows(columns)) == before
        run_alembic(fresh_dsn, "upgrade", "head")
        assert rows("SELECT recommendation_id FROM ab_events") == [(None,)]
    finally:
        conn.close()
