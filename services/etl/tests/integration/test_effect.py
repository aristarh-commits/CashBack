"""Эффект кампаний: траты клиентов с предложениями против контрольной группы."""

from __future__ import annotations

import statistics
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from app import effect

from tests.integration.test_real_pipeline import (  # noqa: F401
    POSTGRES,
    ch,
    needs_clickhouse,
)
from tests.integration.test_reconcile import (  # noqa: F401
    NOW,
    World,
    migrated_template,
    world,
)

pytestmark = [
    pytest.mark.integration,
    needs_clickhouse,
    pytest.mark.skipif(not POSTGRES, reason="ETL_IT_POSTGRES_DSN is not set"),
]

STARTED = NOW - timedelta(days=20)


def _measured_campaign(world: World, *, share: str = "0.5", **kw) -> str:  # noqa: F811
    campaign_id = world.campaign(**kw)
    world.sql(
        "UPDATE cashback_campaigns SET control_share = %s, budget_spent = 300 "
        "WHERE campaign_id = %s",
        share,
        campaign_id,
    )
    return campaign_id


def _groups(world: World, campaign_id: str, users: list[str]) -> tuple[list, list]:  # noqa: F811
    offered, control = [], []
    for user_id in users:
        [(in_control,)] = world.sql("SELECT in_campaign_control(%s, %s, 0.5)", campaign_id, user_id)
        (control if in_control else offered).append(user_id)
    assert len(offered) > 2 and len(control) > 2
    return offered, control


def _effect(world: World, campaign_id: str) -> dict:  # noqa: F811
    with world.pg.cursor() as cur:
        cur.execute("SELECT * FROM campaign_effects WHERE campaign_id = %s", (campaign_id,))
        [row] = cur.fetchall()
        return dict(zip([d.name for d in cur.description], row))


def test_compares_everyone_who_could_get_the_offer(world):  # noqa: F811
    campaign_id = _measured_campaign(world)
    offered, control = _groups(world, campaign_id, [world.user() for _ in range(40)])
    world.offer(offered[0], campaign_id, STARTED + timedelta(minutes=5))

    spend = dict.fromkeys(offered + control, Decimal(0))
    for i, user_id in enumerate(offered[:-1] + control[:-1]):  # последние не покупали
        amount = Decimal(100 * (i % 5 + 1) + (250 if user_id in offered else 0))
        world.purchase(user_id, NOW - timedelta(days=3), str(amount))
        spend[user_id] += amount

    # Не в счёт: до первого предложения, чужая категория, возврат, клиенты без согласия.
    world.purchase(offered[0], STARTED - timedelta(days=1), "9000")
    world.purchase(offered[0], NOW - timedelta(days=1), "9000", mcc="5812")
    returned = world.purchase(control[0], NOW - timedelta(days=1), "9000")
    world.ch.insert(
        "purchase_refunds",
        [[uuid.uuid4().hex, returned, uuid.UUID(control[0]), Decimal("9000"), datetime.now(UTC)]],
        column_names=["refund_id", "transaction_id", "user_id", "amount", "recorded_at"],
    )
    for _ in range(3):
        world.purchase(world.user(consent="REVOKED"), NOW - timedelta(days=1), "9000")

    assert effect.measure(world.ch, world.dsn, now=NOW) == 1
    row = _effect(world, campaign_id)
    mine = [float(spend[u]) for u in offered]
    theirs = [float(spend[u]) for u in control]
    diff = statistics.mean(mine) - statistics.mean(theirs)
    error = (
        statistics.variance(mine) / len(mine) + statistics.variance(theirs) / len(theirs)
    ) ** 0.5
    assert (row["since"], row["until"]) == (STARTED, NOW)
    assert (row["offered_clients"], row["offered_buyers"]) == (len(offered), len(offered) - 1)
    assert (row["control_clients"], row["control_buyers"]) == (len(control), len(control) - 1)
    assert float(row["offered_avg"]) == pytest.approx(statistics.mean(mine), abs=0.01)
    assert float(row["control_avg"]) == pytest.approx(statistics.mean(theirs), abs=0.01)
    assert float(row["extra_amount"]) == pytest.approx(len(offered) * diff, abs=0.01)
    assert float(row["extra_margin"]) == pytest.approx(1.96 * len(offered) * error, abs=0.01)
    assert row["cashback"] == Decimal("300.00")

    # Следующая ночь заменяет числа, а не добавляет строку.
    world.purchase(control[0], NOW - timedelta(days=1), "500")
    assert effect.measure(world.ch, world.dsn, now=NOW + timedelta(days=1)) == 1
    assert _effect(world, campaign_id)["control_avg"] > row["control_avg"]


def test_target_segments_only(world):  # noqa: F811
    campaign_id = _measured_campaign(world)
    users = [world.user() for _ in range(30)]
    world.sql("UPDATE users SET segment_id = 3")
    world.sql("UPDATE cashback_campaigns SET target_segment_ids = '{3}'")
    for _ in range(5):
        world.user()  # без сегмента
    world.offer(users[0], campaign_id, STARTED)
    assert effect.measure(world.ch, world.dsn, now=NOW) == 1
    row = _effect(world, campaign_id)
    assert row["offered_clients"] + row["control_clients"] == 30
    assert (row["extra_amount"], row["extra_margin"]) == (0, 0)  # покупок нет


def test_campaigns_that_cannot_be_measured_are_left_out(world):  # noqa: F811
    users = [world.user() for _ in range(20)]
    without_control = world.campaign()
    not_shown_yet = _measured_campaign(world)
    ended = _measured_campaign(world, end=NOW - timedelta(days=5))
    long_gone = _measured_campaign(world, end=NOW - timedelta(days=10))
    world.sql(
        "UPDATE cashback_campaigns SET start_date = %s, end_date = %s WHERE campaign_id = %s",
        NOW - timedelta(days=200),
        NOW - timedelta(days=61),
        long_gone,
    )
    world.offer(users[0], without_control, STARTED)
    world.offer(users[0], ended, STARTED)
    world.offer(users[0], long_gone, NOW - timedelta(days=100))

    assert effect.measure(world.ch, world.dsn, now=NOW) == 1
    assert world.sql("SELECT campaign_id::text FROM campaign_effects") == [(ended,)]
    assert _effect(world, ended)["until"] == NOW - timedelta(days=5)
    assert not_shown_yet != ended


def test_no_one_in_the_control_group_yet(world):  # noqa: F811
    campaign_id = _measured_campaign(world, share="0.01")
    world.offer(world.user(), campaign_id, STARTED)
    assert effect.measure(world.ch, world.dsn, now=NOW) == 0
