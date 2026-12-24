"""023: очередь действий администратора и копия DLQ.

* по одной цели ждёт только одно действие, законченных — сколько угодно;
* закрыть можно только с причиной, у законченного есть итог и время;
* учётную запись удалили — запись журнала остаётся;
* dead_letters_open прячет разобранное, в том числе прежней командой;
* upgrade → downgrade → upgrade.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import psycopg2
import pytest
from dbm_support import Pg, run_alembic

pytestmark = pytest.mark.integration

ASK = (
    "INSERT INTO operation_requests (object, action, target, reason, requested_by_email, status, "
    "result, finished_at) VALUES (%s, %s, %s, %s, 'admin@bank.ru', %s, %s, %s)"
)
AT = datetime(2026, 12, 20, 10, 0, 0, 123000, tzinfo=UTC)
AT_MS = int(AT.timestamp() * 1000)


def test_one_action_waits_per_target(pg):
    pg.rows(ASK, "unpaid", "retry", "tx", None, "PENDING", None, None)
    again = pg.error(ASK, "unpaid", "close", "tx", "причина", "PENDING", None, None)
    assert isinstance(again, psycopg2.errors.UniqueViolation)
    pg.rows(ASK, "dead_letter", "retry", "tx", None, "PENDING", None, None)  # другой объект
    pg.rows("UPDATE operation_requests SET status = 'FAILED', result = 'x', finished_at = now()")
    for _ in range(2):
        pg.rows(ASK, "unpaid", "retry", "tx", None, "FAILED", "нет", AT)
    pg.rows(ASK, "unpaid", "retry", "tx", None, "PENDING", None, None)


@pytest.mark.parametrize(
    "row",
    [
        ("unpaid", "close", "tx", None, "PENDING", None, None),  # закрыть без причины
        ("unpaid", "retry", "tx", "зачем", "PENDING", None, None),
        ("unpaid", "retry", "tx", None, "DONE", None, AT),  # готово, но чем кончилось?
        ("unpaid", "retry", "tx", None, "DONE", "ок", None),
        ("unpaid", "retry", "tx", None, "PENDING", "ок", None),
        ("unpaid", "retry", "tx", None, "PENDING", None, AT),
        ("campaign", "retry", "tx", None, "PENDING", None, None),
        ("unpaid", "pay", "tx", None, "PENDING", None, None),
        ("unpaid", "retry", "tx", None, "LOST", "ок", AT),
    ],
)
def test_a_vague_action_is_refused(pg, row):
    assert isinstance(pg.error(ASK, *row), psycopg2.errors.CheckViolation)


def test_the_journal_outlives_the_account(pg):
    [(admin,)] = pg.rows(
        "INSERT INTO admin_users (email, password_hash, full_name, role) "
        "VALUES ('gone@bank.ru', 'x', 'x', 'ADMIN') RETURNING user_id"
    )
    pg.rows(
        "INSERT INTO operation_requests (object, action, target, requested_by, "
        "requested_by_email) VALUES ('unpaid', 'retry', 'tx', %s, 'gone@bank.ru')",
        admin,
    )
    pg.rows("DELETE FROM admin_users WHERE user_id = %s", admin)
    assert pg.rows("SELECT requested_by, requested_by_email FROM operation_requests") == [
        (None, "gone@bank.ru")
    ]


def test_open_letters_are_those_not_closed(pg):
    letter = (
        "INSERT INTO dead_letters (topic, partition_id, message_offset, message_at, source_topic, "
        "source, error) VALUES ('dlq', %s, %s, %s, 'transactions.raw', 's', 'e')"
    )
    pg.rows(letter, 0, 7, AT)
    pg.rows(letter, 1, 7, AT)
    # Топик пересоздали: то же место, но сообщение другое.
    pg.rows(letter, 0, 7, AT + timedelta(days=1))
    pg.rows(
        "INSERT INTO dead_letters_closed (topic, partition_id, message_offset, message_at, "
        "outcome, reason) VALUES ('dlq', 0, 7, %s, 'dismissed', 'мусор')",
        AT,
    )
    assert pg.rows("SELECT letter_id FROM dead_letters_open ORDER BY letter_id") == [
        (f"0:7@{AT_MS + 86_400_000}",),
        (f"1:7@{AT_MS}",),
    ]


def test_upgrade_downgrade_upgrade(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "022")
    conn = psycopg2.connect(fresh_dsn)
    try:
        pg = Pg(conn)

        def relations() -> set[str]:
            found = pg.rows(
                "SELECT relname FROM pg_class WHERE relkind IN ('r', 'v') AND relname IN "
                "('operation_requests', 'dead_letters', 'dead_letters_open', "
                "'dead_letters_closed', 'etl_quarantine_files')"
            )
            conn.commit()  # не держать блокировку, пока идёт миграция
            return {name for (name,) in found}

        assert relations() == {"dead_letters_closed"}
        run_alembic(fresh_dsn, "upgrade", "023")
        assert len(relations()) == 5
        pg.rows(ASK, "unpaid", "retry", "tx", None, "PENDING", None, None)
        conn.commit()
        run_alembic(fresh_dsn, "downgrade", "022")
        assert relations() == {"dead_letters_closed"}
        run_alembic(fresh_dsn, "upgrade", "023")
        assert pg.rows("SELECT count(*) FROM operation_requests") == [(0,)]
    finally:
        conn.close()
