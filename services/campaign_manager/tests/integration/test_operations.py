"""Страница «Операции» на настоящем Postgres: что показывает и что записывает.

Исполнение просьб проверяют тесты transaction_listener и etl.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from tests.integration.test_money_integrity import (
    _accrual,
    _campaign,
    _refunded_after_payout,
    _sql,
    _user,
    _waiting_on_a_lock,
)

pytestmark = pytest.mark.integration

AT = datetime(2026, 12, 20, 10, 0, 0, 123000, tzinfo=UTC)
AT_MS = int(AT.timestamp() * 1000)


async def _finding(engine, amount="1000.00", cashback="50.00", at=AT) -> str:
    uid, cid = await _user(engine), await _campaign(engine)
    tx = f"tx-{uuid.uuid4().hex}"
    await _sql(
        engine,
        "WITH r AS (INSERT INTO recommendations (user_id, campaign_id, mcc_code, model_score,"
        "  response_status, expires_at) VALUES (:uid, :cid, '5411', 0.9, 'ACCEPTED',"
        "  now() + interval '7 days') RETURNING recommendation_id) "
        "INSERT INTO unpaid_purchases (transaction_id, recommendation_id, amount, cashback, "
        "transaction_at) SELECT :tx, recommendation_id, :amount, :cashback, :at FROM r",
        uid=uid,
        cid=cid,
        tx=tx,
        amount=Decimal(amount),
        cashback=Decimal(cashback),
        at=at,
    )
    return tx


async def _letter(engine, offset: int, event: dict | None = None) -> str:
    await _sql(
        engine,
        "INSERT INTO dead_letters (topic, partition_id, message_offset, message_at, source_topic,"
        " source, error, event, value) VALUES ('dlq', 0, :offset, :at, 'transactions.raw', "
        "'transactions.raw[0]@5', 'bug', CAST(:event AS jsonb), 'x'::bytea)",
        offset=offset,
        at=AT,
        event=json.dumps(event) if event else None,
    )
    return f"0:{offset}@{AT_MS}"


async def _file(engine, name: str, entries: int) -> str:
    await _sql(
        engine,
        "INSERT INTO etl_quarantine_files (file, kind, entries, reasons) VALUES "
        "(:name, 'rejected', :entries, CAST(:reasons AS jsonb))",
        name=name,
        entries=entries,
        reasons=json.dumps([{"text": "R3: нет", "count": entries}]),
    )
    return name


async def _overview(stack) -> dict:
    r = await stack.client.get("/operations")
    assert r.status_code == 200, r.text
    return r.json()


async def _ask(stack, object_: str, action: str, *targets: str, reason=None):
    body = {"object": object_, "action": action, "targets": list(targets), "reason": reason}
    return await stack.client.post("/operations/requests", json=body)


async def test_overview_shows_what_waits_for_a_person(stack):
    e = stack.engine
    late, early = await _finding(e), await _finding(e, "200.00", "10.50", AT - timedelta(days=1))
    readable = await _letter(e, 3, {"transaction_id": "tx-1", "amount": "10.00"})
    junk = await _letter(e, 4)
    await _file(e, "dt=2026-12-20/rejected_a.jsonl", 7)
    await _sql(
        e,
        "UPDATE etl_stage_success SET succeeded_at = now() - CASE stage "
        "WHEN 'load' THEN interval '27 hours' ELSE interval '25 hours' END",
    )
    await _sql(
        e,
        "UPDATE ml_training_status SET trained_at = now() - interval '9 days', rejected = true, "
        "outcome = 'rejected_ndcg'",
    )

    body = await _overview(stack)

    assert body["unpaid"]["total"] == 2 and body["unpaid"]["cashback"] == "60.50"
    first = body["unpaid"]["items"][0]
    assert [i["transaction_id"] for i in body["unpaid"]["items"]] == [early, late]
    assert (first["mcc_code"], first["amount"], first["cashback"]) == ("5411", "200.00", "10.50")
    assert first["campaign_status"] == "ACTIVE" and first["pending"] is None
    assert body["dead_letters"]["total"] == 2
    assert [(i["letter_id"], i["event"]) for i in body["dead_letters"]["items"]] == [
        (readable, {"transaction_id": "tx-1", "amount": "10.00"}),
        (junk, None),
    ]
    assert body["quarantine"]["total"] == 1 and body["quarantine"]["entries"] == 7
    assert body["quarantine"]["items"][0]["reasons"] == [{"text": "R3: нет", "count": 7}]
    jobs = {job["job"]: job for job in body["jobs"]}
    assert {name for name, job in jobs.items() if job["overdue"]} == {"load", "ml_training"}
    etl = {"load", "features", "popularity", "effect", "reconcile"}
    etl |= {"personal_data", "quarantine", "cleanup", "history"}
    assert set(jobs) == etl | {"ml_training"}
    assert jobs["ml_training"]["rejected"] and jobs["ml_training"]["outcome"] == "rejected_ndcg"
    assert body["requests"] == []


async def test_a_retry_waits_for_its_executor_and_blocks_other_actions(stack):
    e = stack.engine
    tx, other = await _finding(e), await _finding(e)

    r = await _ask(stack, "unpaid", "retry", tx, tx)
    assert r.status_code == 201, r.text
    [request] = r.json()["requests"]
    assert (request["status"], request["target"], request["result"]) == ("PENDING", tx, None)
    assert request["requested_by_email"] == "admin@bank.ru" and r.json()["skipped"] == []

    items = {i["transaction_id"]: i for i in (await _overview(stack))["unpaid"]["items"]}
    assert (items[tx]["pending"], items[other]["pending"]) == ("retry", None)

    assert (await _ask(stack, "unpaid", "close", tx, reason="ошибка")).status_code == 409
    r = await _ask(stack, "unpaid", "retry", tx, other, "tx-никогда")
    assert r.status_code == 201
    assert [q["target"] for q in r.json()["requests"]] == [other]
    assert {s["target"]: s["why"] for s in r.json()["skipped"]} == {
        tx: "busy",
        "tx-никогда": "not_open",
    }
    # О том, чего нет, в журнале не остаётся ничего.
    rows = await _sql(e, "SELECT target, requested_by::text FROM operation_requests")
    [(admin,)] = await _sql(e, "SELECT user_id::text FROM admin_users WHERE email='admin@bank.ru'")
    assert {tuple(row) for row in rows} == {(tx, admin), (other, admin)}


async def test_closing_needs_a_reason_and_is_done_at_once(stack):
    e = stack.engine
    tx, letter = await _finding(e), await _letter(e, 3)
    for object_, target in (("unpaid", tx), ("dead_letter", letter)):
        r = await _ask(stack, object_, "close", target, reason="  кампания стояла на паузе ")
        assert r.status_code == 201, r.text
        [request] = r.json()["requests"]
        assert (request["status"], request["result"]) == ("DONE", "закрыто")
        assert request["reason"] == "кампания стояла на паузе" and request["finished_at"]
        assert (await _ask(stack, object_, "retry", target)).status_code == 409

    body = await _overview(stack)
    assert body["unpaid"]["total"] == body["dead_letters"]["total"] == 0
    assert [q["target"] for q in body["requests"]] == [letter, tx]  # новые сверху
    [(reason,)] = await _sql(e, "SELECT dismiss_reason FROM unpaid_purchases")
    [closed] = await _sql(
        e,
        "SELECT topic, partition_id, message_offset, message_at, outcome, reason "
        "FROM dead_letters_closed",
    )
    assert reason == "кампания стояла на паузе"
    assert tuple(closed) == ("dlq", 0, 3, AT, "dismissed", reason)


async def test_a_mistaken_closing_is_cancelled_at_once(stack):
    e = stack.engine
    tx, letter = await _finding(e), await _letter(e, 3)
    for object_, target in (("unpaid", tx), ("dead_letter", letter)):
        r = await _ask(stack, object_, "reopen", target)
        assert r.status_code == 409  # ещё не закрыто
        await _ask(stack, object_, "close", target, reason="не та строка")
        [closing] = [q for q in (await _overview(stack))["requests"] if q["target"] == target]
        assert closing["can_reopen"]

        r = await _ask(stack, object_, "reopen", target, "чего-нет")
        assert r.status_code == 201, r.text
        [request] = r.json()["requests"]
        assert (request["status"], request["result"]) == ("DONE", "возвращено в список")
        assert request["reason"] is None and request["requested_by_email"] == "admin@bank.ru"
        assert r.json()["skipped"] == [{"target": "чего-нет", "why": "not_closed"}]
        assert (await _ask(stack, object_, "reopen", target)).status_code == 409

    body = await _overview(stack)
    assert [i["transaction_id"] for i in body["unpaid"]["items"]] == [tx]
    assert [i["letter_id"] for i in body["dead_letters"]["items"]] == [letter]
    assert not any(q["can_reopen"] for q in body["requests"]) and len(body["requests"]) == 4
    # Дальше — как с любой открытой: начислить или закрыть уже верно.
    assert (await _ask(stack, "unpaid", "retry", tx)).status_code == 201
    r = await _ask(stack, "dead_letter", "close", letter, reason="теперь та")
    assert r.status_code == 201, r.text


async def test_a_paid_offer_is_not_reopened(stack):
    """Закрыли две покупки по одному офферу: вернуть можно одну, а после
    начисления — ни одной."""
    e = stack.engine
    first, second = await _finding(e), f"tx-{uuid.uuid4().hex}"
    await _ask(stack, "unpaid", "close", first, reason="ошибка")
    await _sql(
        e,
        "INSERT INTO unpaid_purchases (transaction_id, recommendation_id, amount, cashback, "
        "transaction_at) SELECT :tx, recommendation_id, 100, 5, transaction_at "
        "FROM unpaid_purchases",
        tx=second,
    )
    await _ask(stack, "unpaid", "close", second, reason="ошибка")

    r = await _ask(stack, "unpaid", "reopen", first, second)
    assert r.status_code == 409 and "same offer" in r.json()["detail"]
    assert (await _overview(stack))["unpaid"]["total"] == 0
    assert len(await _sql(e, "SELECT 1 FROM operation_requests")) == 2  # отказ — не действие

    assert (await _ask(stack, "unpaid", "reopen", first)).status_code == 201
    assert (await _ask(stack, "unpaid", "reopen", second)).status_code == 409
    await _ask(stack, "unpaid", "close", first, reason="всё-таки ошибка")
    await _sql(
        e,
        "INSERT INTO cashback_accruals (user_id, campaign_id, transaction_id, mcc_code, "
        "transaction_amount, cashback_amount, recommendation_id) SELECT user_id, campaign_id, "
        "'tx-paid', '5411', 100, 5, recommendation_id FROM recommendations",
    )
    for tx in (first, second):
        assert (await _ask(stack, "unpaid", "reopen", tx)).status_code == 409
    assert not any(q["can_reopen"] for q in (await _overview(stack))["requests"])


async def test_a_closed_file_is_returned_by_the_etl(stack):
    e = stack.engine
    name = "dt=2026-12-20/rejected_a.jsonl"
    assert (await _ask(stack, "quarantine", "reopen", name)).status_code == 409
    await _sql(
        e,
        "INSERT INTO operation_requests (object, action, target, reason, requested_by_email, "
        "status, result, finished_at) VALUES ('quarantine', 'close', :name, 'ошибка', 'a@b', "
        "'DONE', 'закрыто записей: 2', now())",
        name=name,
    )
    [closing] = (await _overview(stack))["requests"]
    assert closing["can_reopen"]

    r = await _ask(stack, "quarantine", "reopen", name)
    assert r.status_code == 201 and r.json()["requests"][0]["status"] == "PENDING"
    waiting, closing = (await _overview(stack))["requests"]
    assert (waiting["action"], waiting["stuck"]) == ("reopen", False)
    assert not closing["can_reopen"]  # уже просят
    await _sql(
        e,
        "UPDATE operation_requests SET requested_at = now() - interval '31 minutes' "
        "WHERE status = 'PENDING'",
    )
    waiting, closing = (await _overview(stack))["requests"]
    assert waiting["stuck"] and not closing["stuck"]


async def test_the_metric_is_the_age_of_the_oldest_waiting_request(stack):
    from app import scheduling
    from prometheus_client import REGISTRY

    def _age(object_: str) -> float | None:
        return REGISTRY.get_sample_value(
            "operation_requests_oldest_pending_age_seconds", {"object": object_}
        )

    e = stack.engine
    for minutes in (5, 40):
        await _ask(stack, "unpaid", "retry", await _finding(e))
        await _sql(
            e,
            "UPDATE operation_requests SET requested_at = now() - make_interval(mins => :m) "
            "WHERE requested_at > now() - interval '1 minute'",
            m=minutes,
        )
    await _ask(stack, "dead_letter", "close", await _letter(e, 3), reason="мусор")  # уже сделано
    assert await scheduling.export_operation_requests(e) == 1
    assert 2400 <= _age("unpaid") < 2460
    assert _age("dead_letter") == _age("quarantine") == 0

    await _sql(
        e,
        "UPDATE operation_requests SET status = 'DONE', result = 'ок', finished_at = now()",
    )
    assert await scheduling.export_operation_requests(e) == 0
    assert _age("unpaid") == 0  # алерт гаснет


async def test_the_quarantine_is_closed_by_the_etl(stack):
    name = await _file(stack.engine, "dt=2026-12-20/rejected_a.jsonl", 2)
    r = await _ask(stack, "quarantine", "close", name, reason="источник пришлёт заново")
    assert r.status_code == 201 and r.json()["requests"][0]["status"] == "PENDING"
    [item] = (await _overview(stack))["quarantine"]["items"]
    assert item["file"] == name and item["pending"] == "close"


async def test_a_pending_request_stays_on_top_of_the_journal(stack):
    e = stack.engine
    waiting = await _finding(e)
    await _ask(stack, "unpaid", "retry", waiting)
    await _sql(e, "UPDATE operation_requests SET requested_at = now() - interval '1 hour'")
    await _sql(
        e,
        "INSERT INTO operation_requests (object, action, target, requested_by_email, status, "
        "result, finished_at) SELECT 'unpaid', 'retry', 'tx-' || n, 'a@b', 'DONE', 'ок', now() "
        "FROM generate_series(1, 60) n",
    )
    requests = (await _overview(stack))["requests"]
    assert len(requests) == 50 and requests[0]["target"] == waiting


async def test_two_admins_at_once_close_a_finding_once(stack):
    """Второе действие ждёт первого и узнаёт, что находка уже закрыта."""
    from sqlalchemy import text

    tx = await _finding(stack.engine)
    async with stack.engine.connect() as first:
        await first.execute(
            text(
                "INSERT INTO operation_requests (object, action, target, reason, "
                "requested_by_email, status, result, finished_at) VALUES ('unpaid', 'close', "
                ":tx, 'раньше', 'other@bank.ru', 'PENDING', NULL, NULL)"
            ),
            {"tx": tx},
        )
        second = asyncio.create_task(_ask(stack, "unpaid", "retry", tx))
        async with asyncio.timeout(10):
            while not await _waiting_on_a_lock(stack.engine):
                await asyncio.sleep(0.02)
        await first.execute(
            text("UPDATE unpaid_purchases SET dismissed_at = now(), dismiss_reason = 'раньше'")
        )
        await first.execute(
            text("UPDATE operation_requests SET status='DONE', result='ок', finished_at=now()")
        )
        await first.commit()
    assert (await second).status_code == 409
    assert await _sql(stack.engine, "SELECT action FROM operation_requests") == [("close",)]


@pytest.mark.parametrize(
    "body",
    [
        {"object": "unpaid", "action": "close", "targets": ["tx"]},
        {"object": "unpaid", "action": "close", "targets": ["tx"], "reason": "  "},
        {"object": "unpaid", "action": "retry", "targets": ["tx"], "reason": "зачем"},
        {"object": "unpaid", "action": "reopen", "targets": ["tx"], "reason": "зачем"},
        {"object": "unpaid", "action": "retry", "targets": []},
        {"object": "unpaid", "action": "retry", "targets": [f"tx-{n}" for n in range(101)]},
        {"object": "unpaid", "action": "retry", "targets": ["tx\x00"]},
        {"object": "campaign", "action": "retry", "targets": ["tx"]},
        {"object": "unpaid", "action": "pay", "targets": ["tx"]},
    ],
)
async def test_unclear_requests_are_refused(stack, body):
    assert (await stack.client.post("/operations/requests", json=body)).status_code == 422


async def _debts(stack) -> tuple[tuple, list[tuple]]:
    debts = (await _overview(stack))["refund_debts"]
    return (debts["total"], Decimal(debts["owed"]), Decimal(debts["covered"])), [
        (i["user_id"], Decimal(i["owed"]), Decimal(i["covered"])) for i in debts["items"]
    ]


async def test_refund_debts_are_what_the_payout_holds_back(stack):
    """Кто и сколько должен; сверху — у кого не с чего удержать. Выплата
    удерживает ровно показанное."""
    e = stack.engine
    assert await _debts(stack) == ((0, 0, 0), [])

    cid = await _campaign(e)
    owes, covered, clean = str(await _user(e)), str(await _user(e)), await _user(e)
    before = datetime.now(UTC) - timedelta(days=60)
    await _refunded_after_payout(e, owes, cid, "20.00", left="8.00")
    await _accrual(e, owes, cid, "5.00", at=before)
    await _refunded_after_payout(e, covered, cid, "30.00")
    await _accrual(e, covered, cid, "40.00", at=before)
    await _accrual(e, clean, cid, "3.00", at=before)
    # Возвращали дважды; чужой и неоплаченный возврат к долгу не относятся.
    await _sql(
        e,
        "INSERT INTO purchase_refunds (refund_id, transaction_id, user_id, amount, refunded_at) "
        "SELECT gen_random_uuid()::text, a.transaction_id, a.user_id, 100, at "
        "  FROM cashback_accruals a, unnest(CAST(:at AS timestamptz[])) AS at "
        " WHERE a.user_id = CAST(:uid AS uuid) AND a.status = 'PAID'",
        at=[AT - timedelta(days=3), AT],
        uid=owes,
    )
    await _sql(
        e,
        "INSERT INTO purchase_refunds (refund_id, transaction_id, user_id, amount, refunded_at) "
        "SELECT gen_random_uuid()::text, transaction_id, user_id, 1, CAST(:at AS timestamptz) "
        "  FROM cashback_accruals WHERE status = 'PENDING'",
        at=AT + timedelta(days=1),
    )

    [first, second] = (await _overview(stack))["refund_debts"]["items"]
    assert datetime.fromisoformat(first["last_refund_at"]) == AT
    assert first["external_id"].startswith("u-") and second["last_refund_at"] is None
    assert await _debts(stack) == ((2, 42, 35), [(owes, 12, 5), (covered, 30, 30)])

    # Удержано 35.00, выплачено остальное: 40 - 30 и 3.
    register = (await stack.client.post("/payouts/registers")).json()
    assert (register["purchases"], register["amount"], register["held"]) == (3, "13.00", "35.00")
    path = f"/payouts/registers/{register['register_id']}/confirm"
    assert (await stack.client.post(path, json={})).status_code == 200
    assert await _debts(stack) == ((1, 7, 0), [(owes, 7, 0)])
