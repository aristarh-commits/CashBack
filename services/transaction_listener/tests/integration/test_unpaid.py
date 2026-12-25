"""``python -m app.unpaid`` on Postgres at alembic head + real Redis.

The findings are written the way services/etl/app/reconcile.py writes them;
every refusal below is the engine's own rule, not the command's.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from app import journal
from app.unpaid import parse_args, run
from sqlalchemy import text

from tests.integration.seed import Offer, Seed

pytestmark = pytest.mark.integration

SERVICE = Path(__file__).resolve().parents[2]
BY = ("--by", "ivanov")


@pytest.fixture()
async def seed(db, redis):
    async with db.begin() as conn:  # the session database is shared
        await conn.execute(text("DELETE FROM unpaid_purchases"))
    return Seed(db, redis)


@pytest.fixture()
def command(pg_dsn, redis_url, capsys):
    from app.config import Settings

    settings = Settings(postgres_dsn=pg_dsn, redis_url=redis_url)

    async def _command(*argv: str) -> tuple[int, str]:
        code = await run(parse_args(argv), settings)
        return code, capsys.readouterr().out

    return _command


async def _finding(seed: Seed, offer: Offer, *, amount="1000.00", cashback="50.00") -> str:
    transaction_id = f"tx-{uuid.uuid4().hex}"
    async with seed.db.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO unpaid_purchases (transaction_id, recommendation_id, amount, "
                "cashback, transaction_at) VALUES (:tx, :rid, :amount, :cashback, :at)"
            ),
            {
                "tx": transaction_id,
                "rid": offer.recommendation_id,
                "amount": Decimal(amount),
                "cashback": Decimal(cashback),
                "at": datetime.now(UTC).replace(microsecond=0) - timedelta(hours=3),
            },
        )
    return transaction_id


async def _journal(seed: Seed, transaction_id: str) -> list[tuple]:
    async with seed.db.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT object, action, status, result, reason, requested_by, requested_by_email, "
                "finished_at IS NOT NULL FROM operation_requests WHERE target = :tx "
                "ORDER BY requested_at"
            ),
            {"tx": transaction_id},
        )
        return [tuple(row) for row in rows]


async def test_pays_only_the_chosen_findings_once(seed, command):
    cid = await seed.campaign()
    chosen, other = await seed.accepted_offer(cid), await seed.accepted_offer(cid)
    tx, tx_other = await _finding(seed, chosen), await _finding(seed, other)

    code, out = await command("list")
    assert code == 0 and tx in out and tx_other in out
    assert "Открытых находок: 2, кэшбэк по ним: 100.00 ₽" in out
    assert await seed.accruals(campaign_id=cid) == []  # list pays nothing

    code, out = await command("pay", tx, tx, *BY)
    assert code == 0
    assert f"{tx}: начислено 50.00 ₽" in out
    assert "Начислено: 1 на 50.00 ₽, не начислено: 0" in out
    [row] = await seed.accruals(campaign_id=cid)
    assert (row.transaction_id, row.recommendation_id) == (tx, chosen.recommendation_id)
    assert await seed.budget_spent(cid) == Decimal("50.00")
    assert await seed.redis.get(chosen.key) is None
    [event] = await seed.events(cid)  # the listener's relay publishes it
    assert event.payload["transaction_id"] == tx
    # The page shows who paid; the name is marked: nobody has checked it.
    done = ("unpaid", "retry", "DONE", "начислено 50.00 ₽", None, None, "ivanov (командой)", True)
    assert await _journal(seed, tx) == [done]
    assert await _journal(seed, tx_other) == []

    # Paid: not an open finding any more.
    code, out = await command("pay", tx, *BY)
    assert code == 1 and f"{tx}: нет среди открытых находок" in out
    assert len(await seed.accruals(campaign_id=cid)) == 1
    assert len(await _journal(seed, tx)) == 1  # nothing was done — nothing to add
    code, out = await command("list")
    assert tx not in out and "Открытых находок: 1" in out


async def test_all_pays_what_the_rules_allow_and_names_the_refusals(seed, command):
    good = await seed.campaign()
    paused = await seed.campaign(status="PAUSED")
    capped = await seed.campaign(daily_limit="80")
    tx_good = await _finding(seed, await seed.accepted_offer(good))
    tx_paused = await _finding(seed, await seed.accepted_offer(paused))
    tx_first = await _finding(seed, await seed.accepted_offer(capped))
    tx_second = await _finding(seed, await seed.accepted_offer(capped))

    code, out = await command("pay", "--all", *BY)

    assert code == 1
    assert f"{tx_good}: начислено 50.00 ₽" in out
    assert f"{tx_paused}: не начислено — not_eligible" in out
    # The daily limit fits one of the two.
    first, second = sorted([tx_first, tx_second])  # same second: ordered by id
    assert f"{first}: начислено 50.00 ₽" in out
    assert f"{second}: не начислено — daily_limit_reached" in out
    assert "Начислено: 2 на 100.00 ₽, не начислено: 2" in out
    assert await seed.budget_spent(capped) == Decimal("50.00")
    [refusal] = await _journal(seed, second)
    assert refusal[2:4] == ("FAILED", "не начислено: выбран дневной лимит кампании на день покупки")
    # The refused ones stay on the list.
    _code, out = await command("list")
    assert tx_paused in out and second in out and "Открытых находок: 2" in out


async def test_a_payment_stands_when_the_journal_fails(seed, command, monkeypatch):
    cid = await seed.campaign()
    findings = [await _finding(seed, await seed.accepted_offer(cid)) for _ in range(2)]
    monkeypatch.setattr(journal, "_WRITE_SQL", text("INSERT INTO no_such_table VALUES (1)"))

    code, out = await command("pay", "--all", *BY)

    assert code == 0 and "Начислено: 2 на 100.00 ₽" in out
    assert out.count("в журнал «Операций» не записано — ProgrammingError") == 2
    assert {a.transaction_id for a in await seed.accruals(campaign_id=cid)} == set(findings)


async def test_dismissed_finding_is_not_paid(seed, command):
    cid = await seed.campaign()
    tx = await _finding(seed, await seed.accepted_offer(cid))
    async with seed.db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE unpaid_purchases SET dismissed_at = now(), dismiss_reason = 'возврат' "
                "WHERE transaction_id = :tx"
            ),
            {"tx": tx},
        )

    code, out = await command("pay", tx, *BY)
    assert code == 1 and "нет среди открытых находок" in out
    code, out = await command("pay", "--all", *BY)
    assert code == 0 and "Начислено: 0" in out
    assert await seed.accruals(campaign_id=cid) == []


async def test_as_a_process_the_answer_is_on_stdout_and_the_log_on_stderr(seed, pg_dsn, redis_url):
    cid = await seed.campaign()
    tx = await _finding(seed, await seed.accepted_offer(cid))
    done = subprocess.run(
        [sys.executable, "-m", "app.unpaid", "pay", tx, *BY],
        cwd=SERVICE,
        env={**os.environ, "POSTGRES_DSN": pg_dsn, "REDIS_URL": redis_url},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        f"{tx}: начислено 50.00 ₽",
        "Начислено: 1 на 50.00 ₽, не начислено: 0",
    ]
    assert "accrual_committed" in done.stderr
