"""014: разобранные сообщения из DLQ начислений.

* одно сообщение закрывается один раз, но после пересоздания топика тот же
  offset — уже другое сообщение;
* причина есть ровно у закрытых вручную;
* upgrade → downgrade → upgrade возвращает схему 013.
"""

from __future__ import annotations

from datetime import timedelta

import psycopg2
import pytest
from dbm_support import NOW, Pg, run_alembic

pytestmark = pytest.mark.integration

INSERT = (
    "INSERT INTO dead_letters_closed (topic, partition_id, message_offset, message_at, outcome, "
    "reason) VALUES ('dlq', 0, 7, %s, %s, %s)"
)


def test_message_is_closed_once_and_a_recreated_topic_starts_over(pg):
    pg.rows(INSERT, NOW, "accrued", None)
    assert isinstance(pg.error(INSERT, NOW, "no_offer", None), psycopg2.errors.UniqueViolation)
    pg.rows(INSERT, NOW + timedelta(days=1), "no_offer", None)
    assert pg.rows("SELECT count(*) FROM dead_letters_closed") == [(2,)]


@pytest.mark.parametrize("outcome, reason", [("dismissed", None), ("accrued", "мусор")])
def test_reason_goes_with_manual_closing_only(pg, outcome, reason):
    assert isinstance(pg.error(INSERT, NOW, outcome, reason), psycopg2.errors.CheckViolation)
    pg.rows(INSERT, NOW, "dismissed", "мусор")


def test_upgrade_downgrade_upgrade(fresh_dsn):
    def tables() -> set[str]:
        conn = psycopg2.connect(fresh_dsn)
        try:
            return {
                name
                for (name,) in Pg(conn).rows(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                )
            }
        finally:
            conn.close()

    run_alembic(fresh_dsn, "upgrade", "013")
    before = tables()
    run_alembic(fresh_dsn, "upgrade", "014")
    assert tables() - before == {"dead_letters_closed"}
    run_alembic(fresh_dsn, "downgrade", "013")
    assert tables() == before
    run_alembic(fresh_dsn, "upgrade", "head")
    assert "dead_letters_closed" in tables()
