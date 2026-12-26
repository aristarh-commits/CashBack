"""035: реестр выплат — начисление оплачивается один раз, открытый реестр один."""

from __future__ import annotations

import psycopg2
import pytest
from dbm_support import Pg, run_alembic

pytestmark = pytest.mark.integration

REGISTER = "INSERT INTO payout_registers (purchased_before) VALUES (now()) RETURNING register_id"
LINE = (
    "INSERT INTO payout_register_lines (register_id, accrual_id, amount, held)"
    " VALUES (%s, %s, %s, %s)"
)
CLOSE = "UPDATE payout_registers SET status = %s, closed_at = now() WHERE register_id = %s"
CREDIT = "UPDATE payout_register_lines SET credited = %s WHERE register_id = %s"


def _accrual(pg, cashback: float = 50) -> tuple[str, int]:
    user = pg.user()
    pg.accrual(user, pg.campaign(), cashback=cashback)
    [(accrual,)] = pg.rows("SELECT accrual_id FROM cashback_accruals WHERE user_id = %s", user)
    return user, accrual


def test_only_one_register_is_open(pg):
    first = pg.value(REGISTER)
    assert "uq_payout_register_open" in str(pg.error(REGISTER))
    pg.rows(CLOSE, "CANCELLED", first)
    second = pg.value(REGISTER)
    pg.rows(CLOSE, "CONFIRMED", second)
    pg.value(REGISTER)


def test_register_states(pg):
    register = pg.value(REGISTER)
    undated = "UPDATE payout_registers SET status = 'CONFIRMED' WHERE register_id = %s"
    assert "ck_payout_register_closed" in str(pg.error(undated, register))
    assert "ck_payout_register_status" in str(pg.error(CLOSE, "PAID", register))


def test_accrual_is_paid_once(pg):
    """Второй раз начисление попадает в реестр, только если банк отказал."""
    _, accrual = _accrual(pg)
    first = pg.value(REGISTER)
    pg.rows(LINE, first, accrual, 50, 0)
    pg.rows(CREDIT, True, first)
    pg.rows(CLOSE, "CONFIRMED", first)
    second = pg.value(REGISTER)
    assert "uq_payout_line_accrual" in str(pg.error(LINE, second, accrual, 50, 0))
    pg.rows(CREDIT, False, first)
    pg.rows(LINE, second, accrual, 50, 0)
    for amount, held in ((-1, 0), (0, -1)):
        _, other = _accrual(pg)
        assert "ck_payout_line_amounts" in str(pg.error(LINE, second, other, amount, held))


def test_ledger_rows_of_a_register_are_kept(pg):
    _, accrual = _accrual(pg)
    register = pg.value(REGISTER)
    pg.rows(LINE, register, accrual, 50, 0)
    for table, key in (("cashback_accruals", accrual), ("payout_registers", register)):
        column = "accrual_id" if table == "cashback_accruals" else "register_id"
        error = pg.error(f"DELETE FROM {table} WHERE {column} = %s", key)
        assert "payout_register_lines" in str(error), table


def test_erasure_waits_only_for_money(pg):
    """Возвращённая целиком покупка выплаты не ждёт: её «ждали» бы вечно. Но пока
    она в файле у банка, клиента не обезличить — по номеру придёт отказ."""
    waits = "SELECT erasure_waits_for(%s)"
    user, accrual = _accrual(pg)
    assert pg.value(waits, user) == ["payout"]
    pg.rows("UPDATE cashback_accruals SET cashback_amount = 0 WHERE accrual_id = %s", accrual)
    assert pg.value(waits, user) == []
    register = pg.value(REGISTER)
    pg.rows(LINE, register, accrual, 50, 0)
    assert pg.value(waits, user) == ["payout"]
    pg.rows(CREDIT, False, register)
    pg.rows(CLOSE, "CANCELLED", register)
    assert pg.value(waits, user) == []


def test_downgrade_and_upgrade(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "head")
    with psycopg2.connect(fresh_dsn) as conn:
        _, accrual = _accrual(Pg(conn))
        Pg(conn).rows(LINE, Pg(conn).value(REGISTER), accrual, 50, 0)
    run_alembic(fresh_dsn, "downgrade", "034")
    with psycopg2.connect(fresh_dsn) as conn:
        [user] = [u for (u,) in Pg(conn).rows("SELECT user_id::text FROM users")]
        assert Pg(conn).value("SELECT erasure_waits_for(%s)", user) == ["payout"]
    run_alembic(fresh_dsn, "upgrade", "head")
    with psycopg2.connect(fresh_dsn) as conn:
        assert Pg(conn).value("SELECT count(*) FROM cashback_accruals") == 1
