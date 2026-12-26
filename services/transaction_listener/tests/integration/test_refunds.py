"""AccrualEngine.refund on Postgres at alembic head: what a returned purchase
does to its accrual, to the budget and to the daily limit of the campaign."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from app.accrual.engine import AccrualEngine
from sqlalchemy import text

from tests.integration.seed import Offer, Seed

pytestmark = pytest.mark.integration


@pytest.fixture()
async def env(db, redis):
    return Seed(db, redis), AccrualEngine(db, redis)


async def _buy(engine: AccrualEngine, offer: Offer, tx: str, amount: str = "1000.00") -> Any:
    return await engine.accrue(
        user_id=offer.user_id,
        campaign_id=offer.campaign_id,
        recommendation_id=offer.recommendation_id,
        transaction_id=tx,
        mcc=offer.mcc,
        amount=Decimal(amount),
        transaction_at=datetime.now(UTC),
    )


async def _refund(engine: AccrualEngine, user_id: str, tx: str, amount: str, **kw: Any) -> str:
    return await engine.refund(
        refund_id=kw.get("refund_id") or f"rf-{uuid.uuid4().hex}",
        transaction_id=tx,
        user_id=user_id,
        amount=Decimal(amount),
        refunded_at=datetime.now(UTC),
    )


async def _row(seed: Seed, tx: str) -> tuple[str, ...]:
    """(cashback, returned of the purchase, returned cashback, what was paid)."""
    async with seed.db.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT cashback_amount, refunded_amount, refunded_cashback, paid_amount"
                    " FROM cashback_accruals WHERE transaction_id = :tx"
                ),
                {"tx": tx},
            )
        ).one()
    return tuple(str(value) for value in row)


def _tx() -> str:
    return f"tx-{uuid.uuid4().hex}"


async def test_refunds_shrink_the_cashback_and_the_budget_from_the_original(env):
    """Three thirds of 10.01: rounding each step from the previous one would
    lose or add a kopeck, from the original it does not."""
    seed, engine = env
    cid = await seed.campaign(rate="1.00")
    offer, other = await seed.accepted_offer(cid), await seed.accepted_offer(cid)
    tx = _tx()
    await _buy(engine, offer, tx, "1001.00")  # 10.01
    await _buy(engine, other, _tx(), "500.00")  # 5.00

    states = []
    for part in ("333.67", "333.67", "333.66"):
        assert await _refund(engine, offer.user_id, tx, part) == "refund_applied"
        states.append((*await _row(seed, tx), str(await seed.budget_spent(cid))))
    assert states == [
        ("6.67", "333.67", "3.34", "None", "11.67"),
        ("3.34", "667.34", "6.67", "None", "8.34"),
        ("0.00", "1001.00", "10.01", "None", "5.00"),
    ]


async def test_refund_is_applied_once_and_never_beyond_the_purchase(env):
    seed, engine = env
    cid = await seed.campaign()
    offer = await seed.accepted_offer(cid)
    tx = _tx()
    await _buy(engine, offer, tx)
    assert await _refund(engine, offer.user_id, tx, "400", refund_id=f"rf-{tx}") == "refund_applied"
    assert (
        await _refund(engine, offer.user_id, tx, "400", refund_id=f"rf-{tx}") == "refund_duplicate"
    )
    assert await _row(seed, tx) == ("30.00", "400.00", "20.00", "None")
    assert await _refund(engine, offer.user_id, tx, "5000") == "refund_applied"
    assert await _row(seed, tx) == ("0.00", "1000.00", "50.00", "None")
    assert await seed.budget_spent(cid) == 0


async def test_refund_of_a_paid_cashback_remembers_what_was_paid(env):
    seed, engine = env
    cid = await seed.campaign()
    offer = await seed.accepted_offer(cid)
    tx = _tx()
    await _buy(engine, offer, tx)
    async with seed.db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE cashback_accruals SET status = 'PAID', paid_at = now()"
                " WHERE transaction_id = :tx"
            ),
            {"tx": tx},
        )
    await _refund(engine, offer.user_id, tx, "400")
    assert await _row(seed, tx) == ("30.00", "400.00", "20.00", "50.00")
    await _refund(engine, offer.user_id, tx, "600")
    assert await _row(seed, tx) == ("0.00", "1000.00", "50.00", "50.00")


async def test_refund_that_comes_before_the_purchase(env):
    """The topics are not ordered: a part returned is taken off at once, a
    purchase returned in full pays nothing and leaves the offer to the next one."""
    seed, engine = env
    cid = await seed.campaign()
    partly, fully = await seed.accepted_offer(cid), await seed.accepted_offer(cid)
    tx, gone = _tx(), _tx()
    assert await _refund(engine, partly.user_id, tx, "250") == "refund_recorded"
    assert await _refund(engine, fully.user_id, gone, "1000") == "refund_recorded"

    result = await _buy(engine, partly, tx)
    assert result.cashback_amount == Decimal("37.50")
    assert await _row(seed, tx) == ("37.50", "250.00", "12.50", "None")
    [event] = await seed.events(cid)
    assert event.payload["cashback_amount"] == "37.50"
    # the next refund goes on from the original 50.00
    await _refund(engine, partly.user_id, tx, "250")
    assert await _row(seed, tx) == ("25.00", "500.00", "25.00", "None")

    assert (await _buy(engine, fully, gone)).skipped_reason == "refunded"
    assert await seed.redis.get(fully.key) is not None
    assert (await _buy(engine, fully, _tx())).accrued
    assert await seed.budget_spent(cid) == Decimal("75.00")


async def test_refund_of_another_customers_purchase_changes_nothing(env):
    seed, engine = env
    cid = await seed.campaign()
    offer = await seed.accepted_offer(cid)
    stranger = await seed.user()
    tx, unknown = _tx(), _tx()
    await _buy(engine, offer, tx)
    assert await _refund(engine, stranger, tx, "1000") == "refund_mismatch"
    assert await _row(seed, tx) == ("50.00", "0.00", "0.00", "None")
    # Before the purchase nobody knows whose it is: it takes nothing off either.
    await _refund(engine, stranger, unknown, "1000")
    buyer = await seed.accepted_offer(cid)
    assert (await _buy(engine, buyer, unknown)).cashback_amount == Decimal("50.00")


async def test_refund_frees_the_daily_limit(env):
    seed, engine = env
    cid = await seed.campaign(daily_limit="50")
    first, second = await seed.accepted_offer(cid), await seed.accepted_offer(cid)
    tx, later = _tx(), _tx()
    await _buy(engine, first, tx)
    assert not (await _buy(engine, second, later)).accrued  # nothing left of today
    await _refund(engine, first.user_id, tx, "1000")
    assert (await _buy(engine, second, later)).accrued


async def test_purchase_and_its_refund_at_the_same_moment(env):
    """Whichever is first, the cashback of the returned part is not there."""
    seed, engine = env
    cid = await seed.campaign()
    offers = [await seed.accepted_offer(cid) for _ in range(15)]
    txs = [_tx() for _ in offers]
    await asyncio.gather(
        *(_buy(engine, offer, tx) for offer, tx in zip(offers, txs, strict=True)),
        *(
            _refund(engine, offer.user_id, tx, part)
            for offer, tx in zip(offers, txs, strict=True)
            for part in ("100", "300")
        ),
    )
    assert {await _row(seed, tx) for tx in txs} == {("30.00", "400.00", "20.00", "None")}
    assert await seed.budget_spent(cid) == Decimal("30.00") * 15


async def test_refund_after_the_customer_was_anonymised(env):
    """The bank goes on sending the old number: the ledger is still corrected,
    and the number does not come back into the database."""
    seed, engine = env
    cid = await seed.campaign()
    offer = await seed.accepted_offer(cid)
    tx = _tx()
    await _buy(engine, offer, tx)
    async with seed.db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE cashback_accruals SET status = 'PAID', paid_at = now()"
                " WHERE transaction_id = :tx"
            ),
            {"tx": tx},
        )
        request = await conn.execute(
            text(
                "INSERT INTO erasure_requests (user_id, reason, requested_by_email)"
                " VALUES (:uid, 'тест', 'a@bank.ru') RETURNING request_id"
            ),
            {"uid": offer.user_id},
        )
        done = await conn.execute(
            text("SELECT anonymise_customer(:id)"), {"id": request.scalar_one()}
        )
        assert done.scalar_one() is True

    assert await _refund(engine, offer.user_id, tx, "400") == "refund_applied"
    assert await _row(seed, tx) == ("30.00", "400.00", "20.00", "50.00")
    assert await _refund(engine, offer.user_id, _tx(), "400") == "refund_unknown_customer"
    await engine.record_refusal(
        transaction_id=_tx(),
        user_id=offer.user_id,
        campaign_id=cid,
        recommendation_id=offer.recommendation_id,
        mcc=offer.mcc,
        amount=Decimal("100"),
        transaction_at=datetime.now(UTC),
        reason="offer_mismatch",
        causes=[],
    )
    async with seed.db.connect() as conn:
        for table in ("purchase_refunds", "accrual_refusals", "cashback_accruals", "users"):
            count = await conn.execute(
                text(f"SELECT count(*) FROM {table} WHERE user_id = :uid"), {"uid": offer.user_id}
            )
            assert count.scalar_one() == 0, table
