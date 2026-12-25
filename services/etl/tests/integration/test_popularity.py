"""Популярность категорий: покупки ClickHouse → ``category_popularity`` (Postgres)."""

from __future__ import annotations

import uuid

import pytest
from app import popularity

from tests.integration.test_real_pipeline import (  # noqa: F401
    POSTGRES,
    ch,
    needs_clickhouse,
)
from tests.integration.test_reconcile import World, migrated_template, world  # noqa: F401
from tests.integration.test_refunds import _ago, _compute, _refund

pytestmark = [
    pytest.mark.integration,
    needs_clickhouse,
    pytest.mark.skipif(not POSTGRES, reason="ETL_IT_POSTGRES_DSN is not set"),
]


def _buyers(world: World) -> dict[str, int]:  # noqa: F811
    return dict(world.sql("SELECT mcc_code, buyers FROM category_popularity"))


def test_counts_customers_who_kept_their_purchase(world):  # noqa: F811
    regular, *others = (str(uuid.uuid4()) for _ in range(3))
    for _ in range(5):  # один человек, сколько бы ни покупал, — один покупатель
        world.purchase(regular, _ago(2), mcc="5814")
    for user in (regular, *others):
        world.purchase(user, _ago(3), mcc="5411")
    world.purchase(others[0], _ago(100), mcc="5812")  # старше окна
    part = world.purchase(others[0], _ago(4), "100.00", mcc="5541")
    whole = world.purchase(others[1], _ago(4), "100.00", mcc="5732")
    _refund(world, others[0], part, "40.00")
    _refund(world, others[1], whole, "100.00")
    _compute(world)  # возвраты загружены, как в DAG

    assert popularity.update(world.ch, world.dsn, window_days=90) == 3
    assert _buyers(world) == {"5411": 3, "5814": 1, "5541": 1}


def test_every_night_replaces_the_previous_one(world):  # noqa: F811
    world.sql("INSERT INTO category_popularity (mcc_code, buyers) VALUES ('7011', 9), ('5411', 1)")
    for _ in range(2):
        world.purchase(str(uuid.uuid4()), _ago(1), mcc="5411")
    popularity.update(world.ch, world.dsn, window_days=90)
    assert _buyers(world) == {"5411": 2}

    world.ch.command("TRUNCATE TABLE transactions_raw")
    assert popularity.update(world.ch, world.dsn, window_days=90) == 0
    assert _buyers(world) == {}  # снова порядок из кода


def test_failed_write_keeps_the_previous_numbers(world):  # noqa: F811
    world.sql("INSERT INTO category_popularity (mcc_code, buyers) VALUES ('7011', 9)")
    world.sql(
        "ALTER TABLE category_popularity ADD CONSTRAINT no_groceries CHECK (mcc_code <> '5411')"
    )
    world.purchase(str(uuid.uuid4()), _ago(1), mcc="5411")
    with pytest.raises(Exception, match="no_groceries"):
        popularity.update(world.ch, world.dsn, window_days=90)
    assert _buyers(world) == {"7011": 9}
