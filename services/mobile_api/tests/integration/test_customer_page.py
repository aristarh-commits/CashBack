"""Integration: то, на чём стоит страница клиента (frontend/src/client).

* ``GET /v1/mobile/offers``: принятые действующие предложения и те, что ждут
  ответа, — со всеми условиями; если принятое сейчас не сработает — почему;
* ``GET /v1/mobile/cashback/history``: покупки, за которые кэшбэка нет, и причина;
* демонстрационный вход: пускает лишь к клиентам, которых создал сидер, и
  выдаёт токен, с которым работает настоящий API.

Стек и помощники — из test_offer_lifecycle.py.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from tests.conftest import bearer
from tests.integration.test_offer_lifecycle import (
    _accrual,
    _campaign,
    _client,
    _offer,
    _pending,
    _respond,
    _sql,
    _switch,
    _user,
    stack,
)

__all__ = ["stack"]  # фикстура

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


async def _offers(stack, uid) -> dict:
    async with _client(stack, uid) as ac:
        resp = await ac.get(f"/v1/mobile/offers/{uid}")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _set(stack, cid: str, assignment: str) -> None:
    await _sql(
        stack,
        f"UPDATE cashback_campaigns SET {assignment} WHERE campaign_id = :c",
        {"c": uuid.UUID(cid)},
    )


def _ids(offers: list[dict]) -> list[str]:
    return [o["recommendation_id"] for o in offers]


# ---------------------------------------------------------------------------
async def test_accepted_offer_moves_to_the_ones_in_force_and_leaves_after_the_purchase(stack):
    uid = await _user(stack)
    cid = await _campaign(stack, "5812", rate="7.50")
    await _set(stack, cid, "min_transaction_amount = 500, max_cashback_per_purchase = 300")
    rid = await _pending(stack, uid, cid, "5812")

    before = await _offers(stack, uid)
    (offer,) = before["open"]
    assert before["accepted"] == []
    assert offer["recommendation_id"] == rid
    assert offer["accepted_at"] is None
    assert {
        k: offer[k]
        for k in (
            "category_name",
            "cashback_rate",
            "campaign_name",
            "min_purchase_amount",
            "max_cashback_per_purchase",
            "max_cashback_per_month",
        )
    } == {
        "category_name": "Рестораны",
        "cashback_rate": "7.5%",
        "campaign_name": "Promo 5812",
        "min_purchase_amount": "500.00",
        "max_cashback_per_purchase": "300.00",
        "max_cashback_per_month": None,
    }
    # Список не расходует показы: сколько раз ни открой, он тот же.
    assert await _offers(stack, uid) == before

    assert (await _respond(stack, uid, rid, "ACCEPTED")).status_code == 200
    after = await _offers(stack, uid)
    assert after["open"] == []
    (taken,) = after["accepted"]
    assert datetime.fromisoformat(taken["accepted_at"]) <= datetime.now(UTC)
    assert {**taken, "accepted_at": None} == offer  # условия те же

    # Предложение — за одну покупку: оплачено — больше не действует.
    now = datetime.now(UTC)
    purchase = await _accrual(stack, uid, cid, "75", bought=now, accrued=now)
    await _sql(
        stack,
        "UPDATE cashback_accruals SET recommendation_id = :r WHERE transaction_id = :t",
        {"r": uuid.UUID(rid), "t": purchase},
    )
    assert await _offers(stack, uid) == {"user_id": str(uid), "accepted": [], "open": []}


async def test_minimum_of_the_category_is_shown_and_the_term_ends_with_the_campaign(stack):
    uid = await _user(stack)
    cid = await _campaign(stack, "5411")
    await _set(stack, cid, "min_transaction_amount = 500")
    await _sql(
        stack,
        "UPDATE campaign_categories SET min_transaction_amount = 1500 WHERE campaign_id = :c",
        {"c": uuid.UUID(cid)},
    )
    rid = await _pending(stack, uid, cid, "5411")
    await _set(stack, cid, "end_date = now() + interval '1 hour'")  # кампанию укоротили

    (offer,) = (await _offers(stack, uid))["open"]
    assert offer["min_purchase_amount"] == "1500.00"
    left = datetime.fromisoformat(offer["expires_at"]) - datetime.now(UTC)
    assert timedelta(minutes=55) < left <= timedelta(hours=1)

    assert (await _respond(stack, uid, rid, "ACCEPTED")).status_code == 200
    (taken,) = (await _offers(stack, uid))["accepted"]
    assert (taken["min_purchase_amount"], taken["expires_at"]) == ("1500.00", offer["expires_at"])


async def test_only_offers_that_would_be_paid_are_waiting_for_an_answer(stack):
    uid = await _user(stack)

    async def pending(mcc: str, **kwargs) -> str:
        return await _pending(stack, uid, await _campaign(stack, mcc, **kwargs), mcc)

    shown = await pending("5541")
    await pending("5912", status="PAUSED")
    spent = await _campaign(stack, "5814")
    await _pending(stack, uid, spent, "5814")
    await _set(stack, spent, "budget_spent = budget_total")
    # В этой категории клиент уже принял другое предложение.
    held = await pending("5732")
    await pending("5732", rate="9.00")
    assert (await _respond(stack, uid, held, "ACCEPTED")).status_code == 200
    # Просрочено; отложено на потом; отклонено; от категории отказался.
    books, hotel, cinema = [await _campaign(stack, m) for m in ("5942", "7011", "7832")]
    gone = timedelta(minutes=-1)
    await _offer(stack, uid, books, "5942", status="PENDING", snoozed=None, expires=gone)
    await _offer(stack, uid, hotel, "7011", snoozed=timedelta(days=1))
    await _offer(stack, uid, cinema, "7832", status="DECLINED", snoozed=None)
    await pending("4121")
    assert (await _switch(stack, uid, "PUT", "4121")).status_code == 204
    # Отложенное, которое уже показали снова, снова ждёт ответа.
    back = await _offer(stack, uid, await _campaign(stack, "5311"), "5311", snoozed=None)

    got = await _offers(stack, uid)
    assert set(_ids(got["open"])) == {shown, back}
    assert _ids(got["accepted"]) == [held]


async def test_one_offer_per_category_with_the_best_rate(stack):
    uid = await _user(stack)
    await _pending(stack, uid, await _campaign(stack, "5651", rate="3.00"), "5651")
    best = await _pending(stack, uid, await _campaign(stack, "5651", rate="8.00"), "5651")
    assert _ids((await _offers(stack, uid))["open"]) == [best]


async def _accepted(stack, uid, cid: str, mcc: str, **kwargs) -> str:
    return await _offer(stack, uid, cid, mcc, status="ACCEPTED", snoozed=None, **kwargs)


async def _problem(stack, uid) -> str | None:
    (offer,) = (await _offers(stack, uid))["accepted"]
    return offer["problem"]


@pytest.mark.parametrize(
    ("assignment", "problem"),
    [
        ("name = name", None),
        ("budget_spent = budget_total * 0.95", None),  # запас — как раз для принятых
        ("budget_spent = budget_total", "budget_spent"),
        ("status = 'PAUSED'", "campaign_stopped"),
        # Подходил, когда принимал, — заплатят (миграция 037).
        ("target_segment_ids = ARRAY[9]", None),
        ("rfm_min = 5", None),
        ("start_date = now() + interval '1 day'", "not_suitable"),
        # Причина нужна одна: сначала та, что сама не пройдёт.
        ("budget_spent = budget_total, status = 'PAUSED'", "campaign_stopped"),
    ],
)
async def test_accepted_offer_says_why_it_would_not_work_now(stack, assignment, problem):
    uid = await _user(stack)
    cid = await _campaign(stack, "5691")
    await _accepted(stack, uid, cid, "5691")
    await _set(stack, cid, assignment)
    assert await _problem(stack, uid) == problem


async def test_accepted_offer_depends_on_the_limits_and_the_consent(stack):
    uid, now = await _user(stack), datetime.now(UTC)
    cid = await _campaign(stack, "5691")
    await _accepted(stack, uid, cid, "5691")
    await _accrual(stack, uid, cid, "100", bought=now, accrued=now)
    assert await _problem(stack, uid) is None
    await _set(stack, cid, "daily_limit = 100")
    assert await _problem(stack, uid) == "daily_limit"
    await _set(stack, cid, "max_cashback_per_month = 100")
    assert await _problem(stack, uid) == "monthly_cap"
    await _sql(
        stack,
        "INSERT INTO user_consents (user_id, consent_type, status, document_version) "
        "VALUES (:u, 'personalised_cashback', 'REVOKED', 'v1')",
        {"u": uid},
    )
    assert await _problem(stack, uid) == "no_consent"


async def test_finished_or_replaced_offers_are_not_listed(stack):
    uid = await _user(stack)
    await _accepted(
        stack, uid, await _campaign(stack, "5712"), "5712", expires=timedelta(minutes=-1)
    )
    ended = await _campaign(stack, "5691")
    await _accepted(stack, uid, ended, "5691")
    await _set(stack, ended, "end_date = now() - interval '1 minute'")
    assert (await _offers(stack, uid))["accepted"] == []

    # Бюджет кончился — категория свободна: действует предложение, принятое вместо.
    dead = await _campaign(stack, "5812")
    await _accepted(stack, uid, dead, "5812")
    await _set(stack, dead, "budget_spent = budget_total")
    instead = await _pending(stack, uid, await _campaign(stack, "5812"), "5812")
    before = await _offers(stack, uid)
    assert ([o["problem"] for o in before["accepted"]], _ids(before["open"])) == (
        ["budget_spent"],
        [instead],
    )
    assert (await _respond(stack, uid, instead, "ACCEPTED")).status_code == 200
    after = await _offers(stack, uid)
    assert [(o["recommendation_id"], o["problem"]) for o in after["accepted"]] == [(instead, None)]


async def test_last_tenth_of_the_budget_is_not_promised_to_anyone_new(stack):
    uid = await _user(stack)
    cid = await _campaign(stack, "5814")
    rid = await _pending(stack, uid, cid, "5814")
    await _set(stack, cid, "budget_spent = budget_total * 0.8999")
    assert _ids((await _offers(stack, uid))["open"]) == [rid]

    await _set(stack, cid, "budget_spent = budget_total * 0.9")
    assert (await _offers(stack, uid))["open"] == []
    refused = await _respond(stack, uid, rid, "ACCEPTED")
    assert (refused.status_code, refused.json()["detail"]) == (
        409,
        "the campaign of this offer is not available now",
    )
    # Не принято — ключа начисления нет; отказаться по-прежнему можно.
    assert await stack["app"].state.redis.get(f"accepted_offers:{uid}:5814") is None
    assert (await _respond(stack, uid, rid, "DECLINED")).status_code == 200


async def _refusal(stack, uid, cid, reason, *, causes=(), amount="250.00", days=1) -> str:
    tx = f"tx-{uuid.uuid4()}"
    await _sql(
        stack,
        """
        INSERT INTO accrual_refusals (transaction_id, user_id, campaign_id, mcc_code, amount,
                                      transaction_at, reason, causes)
        VALUES (:t, :u, :c, '5812', CAST(:a AS numeric), :at, :r, CAST(:causes AS text[]))
        """,
        {
            "t": tx,
            "u": uid,
            "c": uuid.UUID(cid) if cid else None,
            "a": amount,
            "at": datetime.now(UTC) - timedelta(days=days),
            "r": reason,
            "causes": list(causes),
        },
    )
    return tx


async def _history(stack, uid, **params) -> dict:
    async with _client(stack, uid) as ac:
        resp = await ac.get(f"/v1/mobile/cashback/history/{uid}", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_history_says_why_a_purchase_brought_no_cashback(stack):
    uid, other = await _user(stack), await _user(stack)
    cid = await _campaign(stack, "5812")
    await _set(stack, cid, "min_transaction_amount = 500")
    small = await _refusal(stack, uid, cid, "not_eligible", causes=("consent", "amount"))
    expected = [
        ("budget_exhausted", (), "budget_spent"),
        ("daily_limit_reached", (), "daily_limit"),
        ("offer_expired", (), "offer_expired"),
        ("accepted_after_purchase", (), "accepted_later"),
        ("refunded", (), "refunded"),
        ("zero_cashback", (), "no_cashback"),
        ("not_eligible", ("budget", "rfm"), "budget_spent"),
        ("not_eligible", ("control_group",), "not_suitable"),
        ("not_eligible", (), "other"),
        ("campaign_not_found", (), "other"),
    ]
    for days, (reason, causes, _) in enumerate(expected, start=2):
        await _refusal(stack, uid, cid, reason, causes=causes, days=days)
    # Чужая, слишком давняя и оплаченная потом — не показываются.
    await _refusal(stack, other, cid, "budget_exhausted")
    await _refusal(stack, uid, cid, "budget_exhausted", days=60)
    paid = await _refusal(stack, uid, cid, "budget_exhausted")
    now = datetime.now(UTC)
    accrual = await _accrual(stack, uid, cid, "17.50", bought=now, accrued=now)
    await _sql(
        stack,
        "UPDATE cashback_accruals SET transaction_id = :new WHERE transaction_id = :old",
        {"new": paid, "old": accrual},
    )

    body = await _history(stack, uid)

    assert [i["transaction_id"] for i in body["items"]] == [paid]
    first, *rest = body["refusals"]
    assert {k: v for k, v in first.items() if k != "purchased_at"} == {
        "transaction_id": small,
        "mcc_code": "5812",
        "category_name": "Рестораны",
        "transaction_amount": "250.00",
        "campaign_name": "Promo 5812",
        "reason": "amount_too_small",
        "min_purchase_amount": "500.00",
    }
    assert [r["reason"] for r in rest] == [mobile for *_, mobile in expected]
    assert {r["min_purchase_amount"] for r in rest} == {None}
    assert len((await _history(stack, uid, limit=3))["refusals"]) == 3


async def test_refusal_without_a_known_campaign_is_still_listed(stack):
    uid = await _user(stack)
    await _refusal(stack, uid, None, "campaign_not_found")
    (refusal,) = (await _history(stack, uid))["refusals"]
    assert (refusal["campaign_name"], refusal["reason"]) == (None, "other")


# ---------------------------------------------------------------------------
@pytest.fixture()
def demo_login(stack, monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("DEMO_LOGIN", "true")
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


async def _demo_user(stack, external_id: str) -> uuid.UUID:
    uid = await _user(stack)
    await _sql(
        stack,
        "UPDATE users SET external_id = :e WHERE user_id = :u",
        {"e": external_id, "u": uid},
    )
    return uid


def _anonymous(stack) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=stack["app"]), base_url="http://test"
    )


async def _login(stack, external_id: str) -> httpx.Response:
    async with _anonymous(stack) as ac:
        return await ac.post("/v1/demo/login", json={"external_id": external_id})


async def test_demo_login_opens_the_api_of_that_customer_only(stack, demo_login):
    uid = await _demo_user(stack, "demo_90000001")
    response = await _login(stack, " demo_90000001 ")
    assert response.status_code == 200, response.text
    token = response.json()["access_token"]
    async with _anonymous(stack) as ac:
        own = await ac.get(f"/v1/mobile/offers/{uid}", headers=bearer(token))
        other = await ac.get(f"/v1/mobile/offers/{uuid.uuid4()}", headers=bearer(token))
    assert (own.status_code, other.status_code) == (200, 403)


async def test_demo_login_does_not_know_real_customers(stack, demo_login):
    await _demo_user(stack, "4400123")
    await _demo_user(stack, "demoX90000002")  # «_» в LIKE — любой символ, если его не экранировать
    erased = await _demo_user(stack, "demo_90000003")
    await _sql(stack, "UPDATE users SET anonymised_at = now() WHERE user_id = :u", {"u": erased})
    for external_id in ("4400123", "demoX90000002", "demo_90000003", "demo_99999999", "%"):
        response = await _login(stack, external_id)
        assert response.status_code == 404, external_id
        assert response.json() == {"detail": "demo customer not found"}


async def test_demo_customers_worth_showing_come_first(stack, demo_login):
    await _demo_user(stack, "demo_80000001")  # показать нечего
    refused = await _demo_user(stack, "demo_80000002")
    await _sql(
        stack, "UPDATE user_consents SET status = 'REVOKED' WHERE user_id = :u", {"u": refused}
    )
    rich = await _demo_user(stack, "demo_80000003")
    now = datetime.now(UTC)
    cid = await _campaign(stack, "5411")
    await _accrual(stack, rich, cid, "120.50", bought=now, accrued=now)
    await _accrual(stack, rich, cid, "80", bought=now, accrued=now, status="PAID", paid_at=now)

    async with _anonymous(stack) as ac:
        customers = (await ac.get("/v1/demo/customers")).json()["customers"]
    assert customers[0] == {
        "external_id": "demo_80000003",
        "pending_amount": "120.50",
        "paid_amount": "80.00",
    }
    numbers = [c["external_id"] for c in customers]
    assert "demo_80000001" in numbers
    assert "demo_80000002" not in numbers
