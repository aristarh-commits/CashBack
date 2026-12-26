"""Обезличивание и согласия на настоящих Postgres и ClickHouse: что остаётся,
что удаляется и чьи покупки попадают в расчёты."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from app import feature_eng, personal_data, refunds
from app.ch_loader import ClickHouseLoader

from tests.integration.test_real_pipeline import (  # noqa: F401
    CUSTOMERS,
    POSTGRES,
    _features,
    _NullRedis,
    _record,
    _stage_like_dag,
    ch,
    needs_clickhouse,
)
from tests.integration.test_reconcile import World, migrated_template, world  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    needs_clickhouse,
    pytest.mark.skipif(not POSTGRES, reason="ETL_IT_POSTGRES_DSN is not set"),
]


def _ago(days: float) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


def _compute(world: World) -> dict:  # noqa: F811
    refunds.load_refunds(world.ch, world.dsn)
    feature_eng.RFMComputer(world.ch, _NullRedis()).run(window_days=90)
    return _features(world.ch)


def _ask(world: World, user_id: str) -> None:  # noqa: F811
    """Запрос из админки: согласие отзывают сразу."""
    _consent(world, user_id, "REVOKED")
    world.sql(
        "INSERT INTO erasure_requests (user_id, reason, requested_by_email) "
        "VALUES (%s, 'заявление', 'a@bank.ru')",
        user_id,
    )


def _consent(world: World, user_id: str, status: str) -> None:  # noqa: F811
    world.sql(
        "INSERT INTO user_consents (user_id, consent_type, status, document_version, created_at) "
        "VALUES (%s, 'personalised_cashback', %s, 'v1', clock_timestamp())",
        user_id,
        status,
    )


def _refund(world: World, user_id: str, tx: str, amount: str) -> None:  # noqa: F811
    world.sql(
        "INSERT INTO purchase_refunds (refund_id, transaction_id, user_id, amount, refunded_at) "
        "VALUES (%s, %s, %s, %s, now())",
        f"rf-{uuid.uuid4()}",
        tx,
        user_id,
        amount,
    )


def _rows(world: World, user_id: str) -> dict[str, int]:  # noqa: F811
    return {
        table: world.ch.query(
            f"SELECT count() FROM {table} WHERE user_id = %(uid)s", parameters={"uid": user_id}
        ).result_rows[0][0]
        for table in personal_data.CUSTOMER_TABLES
    }


def test_every_clickhouse_table_with_a_customer_is_known(world):  # noqa: F811
    tables = world.ch.query(
        "SELECT DISTINCT table FROM system.columns JOIN system.tables AS t "
        "ON t.database = columns.database AND t.name = columns.table "
        "WHERE columns.database = currentDatabase() AND columns.name = 'user_id' "
        "AND t.engine NOT IN ('View', 'Buffer')"
    ).result_rows
    assert {name for (name,) in tables} == set(personal_data.CUSTOMER_TABLES)


def test_consent_decides_whose_purchases_count(world):  # noqa: F811
    stays, leaves, silent = world.user(), world.user(), world.user(consent="REVOKED")
    for user_id in (stays, leaves, silent):
        world.purchase(user_id, _ago(3), "100.00")
    world.sql("UPDATE users SET rfm_score = 3")
    summary = personal_data.update(world.ch, world.dsn)
    assert summary == {
        "anonymised": 0,
        "customers": 3,
        "consented": 2,
        "features_removed": 0,
        "scores_removed": 1,
    }
    assert set(_compute(world)) == {stays, leaves}
    # Списка тестовой фикстуры больше нет: он заменяется целиком.
    assert _rows(world, CUSTOMERS[0])["consented_users"] == 0

    _consent(world, leaves, "REVOKED")
    summary = personal_data.update(world.ch, world.dsn)
    assert (summary["consented"], summary["features_removed"]) == (1, 1)
    assert set(_compute(world)) == {stays}
    assert dict(world.sql("SELECT user_id::text, rfm_score FROM users")) == {
        stays: 3,
        leaves: None,
        silent: None,
    }

    # Вернул согласие: загруженные покупки снова в расчёте, и возврат,
    # сделанный за это время, учтён.
    tx = world.purchase(leaves, _ago(2), "50.00")
    _refund(world, leaves, tx, "20.00")
    assert set(_compute(world)) == {stays}
    _consent(world, leaves, "GRANTED")
    personal_data.update(world.ch, world.dsn)
    assert _compute(world)[leaves] == (2, 2, Decimal("130"))


def test_list_is_never_empty_while_it_is_replaced(world, monkeypatch):  # noqa: F811
    users = [world.user() for _ in range(5)]
    personal_data.update(world.ch, world.dsn)
    monkeypatch.setattr(personal_data, "ROWS_PER_INSERT", 2)
    seen = []

    class Watching:
        def __getattr__(self, name):
            return getattr(world.ch, name)

        def command(self, sql, **kw):
            seen.append(world.ch.query("SELECT uniqExact(user_id) FROM consents_view").result_rows)
            return world.ch.command(sql, **kw)

        def insert(self, *args, **kw):
            result = world.ch.insert(*args, **kw)
            seen.append(world.ch.query("SELECT uniqExact(user_id) FROM consents_view").result_rows)
            return result

    world.ch.command("CREATE VIEW consents_view AS SELECT user_id FROM consented_users")
    assert personal_data.update(Watching(), world.dsn)["consented"] == len(users)
    assert set(map(str, seen)) == {"[(5,)]"} and len(seen) >= 4


def test_request_waits_for_the_payout_then_nothing_of_the_customer_is_left(
    world,  # noqa: F811
    tmp_path,
):
    campaign_id = world.campaign()
    user_id, other = world.user(), world.user()
    offer = world.offer(user_id, campaign_id, _ago(5))
    paid = world.purchase(user_id, _ago(4), "1000.00")
    returned = world.purchase(user_id, _ago(3), "70.00")
    _refund(world, user_id, returned, "70.00")
    world.purchase(other, _ago(3), "500.00")
    world.pay(user_id, campaign_id, offer, paid)
    assert set(_compute(world)) == {user_id, other}

    _ask(world, user_id)
    summary = personal_data.update(world.ch, world.dsn)
    assert (summary["anonymised"], summary["features_removed"]) == (0, 1)  # кэшбэк не выплачен
    assert _rows(world, user_id) == {
        "consented_users": 0,
        "transactions_raw": 2,
        "purchase_refunds": 1,
        "user_rfm_features": 0,
    }

    world.sql("UPDATE cashback_accruals SET status = 'PAID', paid_at = now()")
    summary = personal_data.update(world.ch, world.dsn)
    assert (summary["anonymised"], summary["customers"]) == (1, 1)
    assert set(_rows(world, user_id).values()) == {0}
    assert world.sql("SELECT count(*) FROM users WHERE user_id = %s", user_id) == [(0,)]
    [(transaction_id, owner)] = world.sql(
        "SELECT transaction_id, user_id::text FROM cashback_accruals"
    )
    assert transaction_id == paid and owner != user_id

    # Банк ещё шлёт покупки этого клиента: дальше порога они не проходят.
    path = _stage_like_dag(tmp_path, [_record(0, user_id=user_id), _record(1, user_id=other)])
    assert ClickHouseLoader(world.ch).load_paths([path]) == 1
    # Возвраты обезличенного в расчёты не привозят.
    world.ch.command("TRUNCATE TABLE purchase_refunds")
    assert refunds.load_refunds(world.ch, world.dsn) == 0
    assert set(_compute(world)) == {other}
    assert personal_data.update(world.ch, world.dsn)["anonymised"] == 0


def test_interrupted_request_is_finished_next_time(world):  # noqa: F811
    user_id = world.user()
    world.purchase(user_id, _ago(3))
    _ask(world, user_id)
    world.sql(
        "ALTER FUNCTION anonymise_customer(uuid) RENAME TO anonymise_customer_away"
    )  # Postgres отказал после удаления в ClickHouse
    with pytest.raises(Exception, match="anonymise_customer"):
        personal_data.update(world.ch, world.dsn)
    assert _rows(world, user_id)["transactions_raw"] == 0
    assert world.sql("SELECT status FROM erasure_requests") == [("WAITING",)]
    world.sql("ALTER FUNCTION anonymise_customer_away(uuid) RENAME TO anonymise_customer")
    assert personal_data.update(world.ch, world.dsn)["anonymised"] == 1
