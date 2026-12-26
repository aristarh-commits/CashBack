"""Карточка клиента на настоящем Postgres: что увидит поддержка."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from tests.integration.test_money_integrity import _accrual, _campaign, _sql, _user

pytestmark = pytest.mark.integration

MOSCOW = ZoneInfo("Europe/Moscow")


def _now() -> datetime:
    return datetime.now(UTC)


async def _number(engine, uid) -> str:
    [(number,)] = await _sql(engine, "SELECT external_id FROM users WHERE user_id = :u", u=uid)
    return number


async def _card(stack, number) -> dict:
    r = await stack.client.get("/customers/card", params={"number": str(number)})
    assert r.status_code == 200, r.text
    return r.json()


async def _refusal(engine, uid, reason, *, tx=None, cid=None, causes=(), at=None) -> str:
    tx = tx or f"tx-{uuid.uuid4().hex}"
    await _sql(
        engine,
        "INSERT INTO accrual_refusals (transaction_id, user_id, campaign_id, mcc_code, amount,"
        " transaction_at, reason, causes)"
        " VALUES (:tx, :uid, :cid, '5411', 1500, :at, :reason, CAST(:causes AS text[]))",
        tx=tx,
        uid=uid,
        cid=cid,
        at=at or _now(),
        reason=reason,
        causes=list(causes),
    )
    return tx


async def test_a_customer_is_found_by_either_number(stack):
    e = stack.engine
    uid = await _user(e, segment=5, rfm=4, consents=("GRANTED", "REVOKED"))
    await _user(e)
    await _sql(
        e,
        "INSERT INTO user_category_exclusions (user_id, mcc_code) VALUES (:u, '5812')",
        u=uid,
    )
    number = await _number(e, uid)

    card = await _card(stack, f" {number} ")

    assert (card["user_id"], card["external_id"], card["rfm_score"]) == (str(uid), number, 4)
    assert card["segment"] and card["consent"] == "REVOKED"  # последнее слово клиента
    assert card["excluded_mcc"] == ["5812"]
    assert card["money"] == {"pending": "0", "paid": "0", "refund_debt": "0"}
    lists = ("accruals", "refusals", "waiting", "offers", "campaigns")
    assert [card[key] for key in lists] == [[]] * 5
    assert await _card(stack, uid) == card

    for unknown in ("нет-такого", str(uuid.uuid4())):
        r = await stack.client.get("/customers/card", params={"number": unknown})
        assert r.status_code == 404


async def test_accruals_show_payouts_and_refunds(stack):
    e = stack.engine
    uid, cid = await _user(e), await _campaign(e)
    december = datetime(2020, 12, 31, 21, 30, tzinfo=UTC)  # в Москве уже 1 января
    await _accrual(e, uid, cid, "50.00", bought=_now())
    await _accrual(e, uid, cid, "40.00", at=_now() - timedelta(days=60), bought=december)
    await _accrual(e, uid, cid, "30.00", at=_now() - timedelta(days=70))
    await _accrual(e, uid, cid, "20.00", at=_now() - timedelta(days=80))
    await _sql(
        e,
        "UPDATE cashback_accruals SET status = 'PAID', paid_at = :at, paid_amount = 30,"
        " cashback_amount = 10, refunded_amount = 600, refunded_cashback = 20"
        " WHERE cashback_amount = 30",
        at=december,
    )
    await _sql(
        e,
        "UPDATE cashback_accruals SET cashback_amount = 0, refunded_amount = 1000,"
        " refunded_cashback = 20 WHERE cashback_amount = 20",
    )

    card = await _card(stack, uid)

    today = datetime.now(MOSCOW).date()
    next_payout = (today.replace(day=1) + timedelta(days=32)).replace(day=1).isoformat()
    assert [(a["cashback"], a["status"], a["payout_date"]) for a in card["accruals"]] == [
        ("50.00", "PENDING", next_payout),
        ("40.00", "PENDING", today.isoformat()),  # срок прошёл — выплатят в ближайший час
        ("10.00", "PAID", "2021-01-01"),
        ("0.00", "CANCELLED", None),
    ]
    refunded = card["accruals"][2]
    assert (refunded["paid_amount"], refunded["refunded_amount"]) == ("30.00", "600.00")
    assert card["money"] == {"pending": "90.00", "paid": "30.00", "refund_debt": "20.00"}


async def test_refusals_are_told_in_words_until_the_purchase_is_paid(stack):
    e = stack.engine
    uid, cid = await _user(e), await _campaign(e)
    first = await _refusal(
        e, uid, "not_eligible", cid=cid, causes=("consent", "новое"), at=_now() - timedelta(days=1)
    )
    second = await _refusal(e, uid, "bad_offer")
    await _refusal(e, await _user(e), "offer_expired")  # чужая

    card = await _card(stack, uid)

    assert [r["transaction_id"] for r in card["refusals"]] == [second, first]
    assert card["refusals"][0]["campaign_name"] is None
    refusal = card["refusals"][1]
    assert (refusal["code"], refusal["amount"]) == ("not_eligible", "1500")
    assert refusal["reason"] == "Кампания не подходила клиенту"
    assert refusal["causes"] == ["нет согласия на персональные предложения", "новое"]

    await _accrual(e, uid, cid, "50.00")  # оплатили позже
    await _sql(e, "UPDATE cashback_accruals SET transaction_id = :tx", tx=first)
    card = await _card(stack, uid)
    assert [r["transaction_id"] for r in card["refusals"]] == [second]


async def test_offers_name_the_purchase_they_were_spent_on(stack):
    e = stack.engine
    uid, cid = await _user(e), await _campaign(e, rate="7.50")
    await _accrual(e, uid, cid, "50.00")
    await _sql(
        e,
        "INSERT INTO recommendations (user_id, campaign_id, mcc_code, model_score,"
        " generated_at, expires_at)"
        " VALUES (:u, :c, '5812', 0.5, now() - interval '2 days', now() - interval '1 day')",
        u=uid,
        c=cid,
    )

    card = await _card(stack, uid)

    assert [(o["mcc_code"], o["status"], o["cashback_rate"]) for o in card["offers"]] == [
        ("5411", "ACCEPTED", "7.50"),
        ("5812", "PENDING", "7.50"),
    ]
    assert [o["used_by"] for o in card["offers"]] == [card["accruals"][0]["transaction_id"], None]


async def test_active_campaigns_say_why_the_customer_does_not_get_them(stack):
    e = stack.engine
    uid = await _user(e, segment=5, consents=())
    ours = await _campaign(e)
    others = await _campaign(e, segs=(1,), budget="100", spent="100")
    await _campaign(e, status="PAUSED")

    causes = {c["campaign_id"]: c["causes"] for c in (await _card(stack, uid))["campaigns"]}

    no_consent = "нет согласия на персональные предложения"
    assert causes == {
        str(ours): [no_consent],
        str(others): [
            "сегмент клиента не входит в кампанию",
            no_consent,
            "бюджет кампании выбран",
        ],
    }
    ready = await _user(e, segment=5)
    reserved = await _campaign(e, budget="100", spent="90")
    causes = {c["campaign_id"]: c["causes"] for c in (await _card(stack, ready))["campaigns"]}
    assert causes[str(ours)] == []
    assert causes[str(reserved)] == ["остаток бюджета — для уже принятых предложений"]


async def test_purchases_waiting_on_the_operations_page_are_listed(stack):
    e = stack.engine
    uid, cid = await _user(e), await _campaign(e)
    await _sql(
        e,
        "WITH r AS (INSERT INTO recommendations (user_id, campaign_id, mcc_code, model_score,"
        "  response_status, expires_at) VALUES (:uid, :cid, '5411', 0.9, 'ACCEPTED',"
        "  now() + interval '7 days') RETURNING recommendation_id) "
        "INSERT INTO unpaid_purchases (transaction_id, recommendation_id, amount, cashback,"
        " transaction_at) SELECT 'tx-found', recommendation_id, :a, 50, now() FROM r",
        uid=uid,
        cid=cid,
        a=Decimal("1000"),
    )
    for offset, owner in enumerate((uid, uuid.uuid4())):
        await _sql(
            e,
            "INSERT INTO dead_letters (topic, partition_id, message_offset, message_at,"
            " source_topic, source, error, event, value) VALUES ('dlq', 0, :offset,"
            " now() - interval '1 day', 'transactions.raw', 'transactions.raw[0]@5', 'bug',"
            " CAST(:event AS jsonb), 'x'::bytea)",
            offset=offset,
            event=json.dumps({"transaction_id": f"tx-{offset}", "user_id": str(owner)}),
        )

    waiting = (await _card(stack, uid))["waiting"]

    assert [(w["kind"], w["transaction_id"]) for w in waiting] == [
        ("unpaid", "tx-found"),
        ("dead_letter", "tx-0"),
    ]


async def test_support_sees_the_card_and_nothing_else(stack):
    e = stack.engine
    number = await _number(e, await _user(e))
    password = "Support-chosen-42"
    r = await stack.client.post(
        "/auth/users",
        json={
            "email": "support@bank.ru",
            "password": password,
            "full_name": "S",
            "role": "SUPPORT",
        },
    )
    assert r.status_code == 201, r.text
    await _sql(e, "UPDATE admin_users SET must_change_password = false")
    r = await stack.client.post(
        "/auth/login", json={"email": "support@bank.ru", "password": password}
    )
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    r = await stack.client.get("/auth/me", headers=headers)
    assert [k for k, on in r.json()["permissions"].items() if on] == ["customers"]
    r = await stack.client.get("/customers/card", params={"number": number}, headers=headers)
    assert r.status_code == 200, r.text
    for path in ("/campaigns", "/analytics/kpis", "/operations", "/auth/users"):
        assert (await stack.client.get(path, headers=headers)).status_code == 403, path


async def _erasure(stack, uid, number=None, reason="заявление 12"):
    number = number or await _number(stack.engine, uid)
    return await stack.client.post(
        f"/customers/{uid}/erasure", json={"number": number, "reason": reason}
    )


async def test_erasure_revokes_the_consent_and_waits_for_the_payout(stack):
    e = stack.engine
    uid, cid = await _user(e), await _campaign(e)
    await _accrual(e, uid, cid, "50.00")
    number = await _number(e, uid)

    r = await _erasure(stack, uid, f" {number} ")

    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["status"], body["customer"], body["reason"]) == ("WAITING", number, "заявление 12")
    assert body["waits_for"] == ["payout"] and body["requested_by_email"]
    card = await _card(stack, number)
    assert card["consent"] == "REVOKED" and card["erasure"] == body
    [campaign] = card["campaigns"]
    assert campaign["causes"] == ["нет согласия на персональные предложения"]
    assert card["money"]["pending"] == "50.00"  # начисленное остаётся клиенту
    assert (await stack.client.get("/customers/erasures")).json() == [body]
    assert (await _erasure(stack, uid)).status_code == 409  # уже попросили

    # Отмена: согласие само не возвращается.
    assert (await stack.client.delete(f"/customers/{uid}/erasure")).status_code == 204
    assert (await stack.client.delete(f"/customers/{uid}/erasure")).status_code == 404
    card = await _card(stack, number)
    assert (card["consent"], card["erasure"]) == ("REVOKED", None)
    assert (await _erasure(stack, uid)).status_code == 201
    history = (await stack.client.get("/customers/erasures")).json()
    assert [(h["status"], h["waits_for"]) for h in history] == [
        ("WAITING", ["payout"]),
        ("CANCELLED", []),
    ]
    assert await _sql(e, "SELECT count(*) FROM user_consents WHERE status = 'REVOKED'") == [(1,)]


async def test_after_anonymisation_only_the_ledger_is_left(stack):
    e = stack.engine
    uid, cid = await _user(e), await _campaign(e)
    await _user(e)
    await _accrual(e, uid, cid, "50.00")
    await _sql(e, "UPDATE cashback_accruals SET status = 'PAID', paid_at = now()")
    number = await _number(e, uid)
    funnel = "/analytics/funnel"
    before = [s["count"] for s in (await stack.client.get(funnel)).json()["steps"]]
    request = (await _erasure(stack, uid)).json()
    assert request["waits_for"] == []

    [(done,)] = await _sql(
        e, "SELECT anonymise_customer(CAST(:id AS uuid))", id=request["request_id"]
    )

    assert done is True
    for gone in (number, str(uid)):
        r = await stack.client.get("/customers/card", params={"number": gone})
        assert r.status_code == 404
    [entry] = (await stack.client.get("/customers/erasures")).json()
    assert entry["status"] == "DONE" and entry["finished_at"] and entry["waits_for"] == []
    assert entry["customer"].startswith("anon-")
    card = await _card(stack, entry["customer"])
    assert card["anonymised_at"] and card["segment"] is None and card["erasure"] is None
    assert card["money"]["paid"] == "50.00" and len(card["accruals"]) == 1
    assert (await _erasure(stack, card["user_id"], entry["customer"])).status_code == 409

    # Клиентом он больше не считается, а его история — да.
    after = [s["count"] for s in (await stack.client.get(funnel)).json()["steps"]]
    assert (before[0], after[0]) == (2, 1) and after[1:] == before[1:]
    assert (await stack.client.get("/ml/customers")).json() == []
    r = await stack.client.get("/campaigns/audience/estimate", params={"mcc_codes": "5411"})
    assert (r.json()["in_segments"], r.json()["without_consent"]) == (1, 0)


@pytest.mark.parametrize(
    "body",
    [
        {"number": "другой", "reason": "заявление"},
        {"number": None, "reason": "  "},
        {"number": None, "reason": "a\x00b"},
        {"number": None, "reason": "я" * 501},
    ],
)
async def test_erasure_needs_the_number_and_a_reason(stack, body):
    uid = await _user(stack.engine)
    r = await _erasure(stack, uid, body["number"], body["reason"])
    assert r.status_code == 422
    assert await _sql(stack.engine, "SELECT count(*) FROM erasure_requests") == [(0,)]
    assert (await _erasure(stack, uuid.uuid4(), "x")).status_code == 404
