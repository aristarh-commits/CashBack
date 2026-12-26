"""Integration: то, на чём стоит страница клиента (frontend/src/client).

* ``GET /v1/mobile/offers``: принятые действующие предложения и те, что ждут
  ответа, — со всеми условиями и только то, за что сейчас заплатят;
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


async def test_offers_of_a_stopped_campaign_or_past_their_term_are_not_in_force(stack):
    uid = await _user(stack)
    paused = await _campaign(stack, "5691")
    for cid, mcc, expires in (
        (paused, "5691", timedelta(days=2)),
        (await _campaign(stack, "5712"), "5712", timedelta(minutes=-1)),
    ):
        await _offer(stack, uid, cid, mcc, status="ACCEPTED", snoozed=None, expires=expires)
    assert len((await _offers(stack, uid))["accepted"]) == 1
    await _set(stack, paused, "status = 'PAUSED'")
    assert (await _offers(stack, uid))["accepted"] == []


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
