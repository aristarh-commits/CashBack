"""Возвращённые покупки не входят в признаки клиента: Postgres → ClickHouse → RFM."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from app import feature_eng, refunds

from tests.integration.test_real_pipeline import (  # noqa: F401
    POSTGRES,
    _features,
    _NullRedis,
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


def _refund(world: World, user_id: str, tx: str, amount: str, recorded: datetime | None = None):  # noqa: F811
    world.sql(
        "INSERT INTO purchase_refunds (refund_id, transaction_id, user_id, amount, "
        "refunded_at, recorded_at) VALUES (%s, %s, %s, %s, now(), COALESCE(%s, now()))",
        f"rf-{uuid.uuid4()}",
        tx,
        user_id,
        amount,
        recorded,
    )


def _compute(world: World) -> dict[str, tuple[int, int, Decimal]]:  # noqa: F811
    refunds.load_refunds(world.ch, world.dsn)
    feature_eng.RFMComputer(world.ch, _NullRedis()).run(window_days=90)
    return _features(world.ch)


def test_features_count_what_the_client_kept(world):  # noqa: F811
    client, other = (str(uuid.uuid4()) for _ in range(2))
    world.purchase(client, _ago(30), "100.00", mcc="5812")
    part = world.purchase(client, _ago(20), "1000.00")
    whole = world.purchase(client, _ago(3), "500.00", mcc="5732")
    world.purchase(other, _ago(3), "500.00")
    assert _compute(world) == {client: (3, 3, Decimal("1600")), other: (3, 1, Decimal("500"))}

    _refund(world, client, part, "250.50")
    _refund(world, client, part, "249.50")
    _refund(world, client, whole, "500.00")
    _refund(world, other, whole, "500.00")  # чужая покупка

    features = _compute(world)
    assert features[client] == (20, 2, Decimal("600"))  # 100 + (1000 − 500)
    assert features[other] == (3, 1, Decimal("500"))
    [row] = world.ch.query(
        "SELECT avg_ticket, distinct_mcc_count, freq_5411, amt_5411, freq_5732, amt_5732 "
        "FROM user_rfm_features FINAL WHERE user_id = %(uid)s",
        parameters={"uid": client},
    ).result_rows
    assert row == (Decimal("300"), 2, 1, Decimal("500"), 0, Decimal("0"))


def test_client_who_returned_everything_looks_like_one_who_bought_nothing(world):  # noqa: F811
    recent, old = (str(uuid.uuid4()) for _ in range(2))
    returned = [
        (recent, world.purchase(recent, _ago(5), "300.00")),
        (old, world.purchase(old, _ago(5), "300.00")),
    ]
    kept_long_ago = world.purchase(old, _ago(150), "70.00")
    assert _compute(world) == {
        recent: (5, 1, Decimal("300")),
        old: (5, 1, Decimal("300")),
    }

    for user_id, tx in returned:
        _refund(world, user_id, tx, "300.00")
    assert _compute(world) == {recent: (90, 0, Decimal("0")), old: (150, 0, Decimal("0"))}

    _refund(world, old, kept_long_ago, "70.00")
    assert _compute(world)[old] == (150, 0, Decimal("0"))


def test_refunds_are_loaded_once_and_none_is_missed(world):  # noqa: F811
    client = str(uuid.uuid4())
    tx = world.purchase(client, _ago(10), "1000.00")
    _refund(world, client, tx, "100.00", recorded=_ago(9))
    _refund(world, client, tx, "100.00", recorded=_ago(2))
    assert refunds.load_refunds(world.ch, world.dsn) == 2
    assert _compute(world)[client] == (10, 1, Decimal("800"))

    # Транзакция listener'а началась раньше загруженного возврата, а
    # закончилась после загрузки.
    _refund(world, client, tx, "50.00", recorded=_ago(2.5))
    assert refunds.load_refunds(world.ch, world.dsn) == 2  # перекрытие — сутки, не всё
    assert _compute(world)[client] == (10, 1, Decimal("750"))


def test_first_load_does_not_depend_on_the_batch_size(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(refunds, "ROWS_PER_INSERT", 2)
    client = str(uuid.uuid4())
    tx = world.purchase(client, _ago(10), "1000.00")
    for _ in range(5):
        _refund(world, client, tx, "10.00")
    assert _compute(world)[client] == (10, 1, Decimal("950"))
