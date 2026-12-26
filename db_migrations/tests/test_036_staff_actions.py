"""036: журнал действий сотрудников только дополняется."""

from __future__ import annotations

import psycopg2
import pytest
from dbm_support import Pg, run_alembic

pytestmark = pytest.mark.integration

ADD = "INSERT INTO staff_actions (actor_email, action) VALUES ('a@bank.ru', %s) RETURNING action_id"


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE staff_actions SET actor_email = 'b@bank.ru'",
        "DELETE FROM staff_actions",
        "TRUNCATE staff_actions",
    ],
)
def test_entries_are_final(pg, change):
    pg.value(ADD, "user.created")
    assert "append-only" in str(pg.error(change))
    assert pg.rows("SELECT actor_email, changes, at IS NOT NULL FROM staff_actions") == [
        ("a@bank.ru", [], True)
    ]


def test_action_is_a_code(pg):
    assert "ck_staff_action_code" in str(pg.error(ADD, "Учётка создана"))


def test_downgrade_removes_the_journal(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "head")
    run_alembic(fresh_dsn, "downgrade", "035")
    with psycopg2.connect(fresh_dsn) as conn:
        left = "SELECT count(*) FROM pg_proc WHERE proname = 'staff_actions_are_final'"
        assert Pg(conn).value(left) == 0
        assert Pg(conn).value("SELECT to_regclass('staff_actions')") is None
    run_alembic(fresh_dsn, "upgrade", "head")
    with psycopg2.connect(fresh_dsn) as conn:
        Pg(conn).value(ADD, "user.created")
