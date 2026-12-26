"""Integration: жизненный цикл оффера — SNOOZE и EXPIRED (B52).

Postgres накатывается НАСТОЯЩИМИ миграциями db_migrations до head (011 —
``snoozed_until``; повторный показ проверяет право на кампанию той же
``eligible_campaigns``, что и выдача). recommendation_api подменён
httpx.MockTransport, Redis — настоящий (активация принятого оффера).

* «отложить» пишет срок в строку; после него GET показывает оффер снова —
  один раз (и при параллельных запросах), с ``resurfaced``;
* не показывается: срок не прошёл, кампания больше не положена, MCC уже
  есть в свежей выдаче (тогда — позже), нет свободных мест в top_k;
* sweep переводит открытые офферы с истёкшим сроком в EXPIRED, не трогая
  остальные; отклик на них — 410;
* категория, от которой клиент отказался: её офферы скрыты, но не закрыты, а
  принятый до отказа действует.

Инфраструктура (БД на alembic head, Redis) — tests/integration/conftest.py.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio

from tests.conftest import bearer, make_token

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def stack(pg_dsn, redis_url):
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import create_async_engine

    os.environ["POSTGRES_DSN"] = pg_dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    os.environ["REDIS_URL"] = redis_url
    os.environ["RECOMMENDATION_API_URL"] = "http://recommendation-api:8001"
    os.environ["KAFKA_BOOTSTRAP_SERVERS"] = "127.0.0.1:1"

    from app.clients.recommendation_client import CircuitBreaker, RecommendationClient
    from app.config import get_settings
    from app.main import create_app

    get_settings.cache_clear()
    # Свежая выдача апстрима: user_id → список элементов (по умолчанию пусто).
    fresh: dict[str, list[dict]] = {}
    # Поля ответа апстрима поверх обычных и параметры последнего запроса к нему.
    extra: dict[str, object] = {}
    asked: dict[str, str] = {}

    async def upstream(request: httpx.Request) -> httpx.Response:
        uid = request.url.path.rsplit("/", 1)[-1]
        asked.clear()
        asked.update(request.url.params)
        return httpx.Response(
            200,
            json={
                "user_id": uid,
                "recommendations": fresh.get(uid, []),
                "model_version": "42",
                **extra,
            },
        )

    app = create_app()
    engine = create_async_engine(os.environ["POSTGRES_DSN"])
    async with app.router.lifespan_context(app):
        app.state.offer_sweeper.shutdown()  # sweep — явно, в тестах
        mock_http = httpx.AsyncClient(transport=httpx.MockTransport(upstream), base_url="http://up")
        app.state.recommendation_client = RecommendationClient(
            "http://up",
            mock_http,
            breaker=CircuitBreaker(),
            max_attempts=1,
            auth_header_provider=app.state.recommendation_client._auth,
        )
        app.state.kafka_producer = None
        yield {"app": app, "db": engine, "fresh": fresh, "extra": extra, "asked": asked}
        await mock_http.aclose()
    await engine.dispose()
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
async def _sql(stack, sql: str, params: dict | None = None):
    from sqlalchemy import text

    async with stack["db"].begin() as conn:
        result = await conn.execute(text(sql), params or {})
        return result.fetchall() if result.returns_rows else None


async def _user(stack) -> uuid.UUID:
    uid = uuid.uuid4()
    await _sql(
        stack,
        "INSERT INTO users (user_id, external_id, segment_id) " "VALUES (:u, :e, 3)",
        {"u": uid, "e": f"t_{uid}"},
    )
    await _sql(
        stack,
        "INSERT INTO user_consents (consent_id, user_id, consent_type, "
        "status, document_version, created_at) VALUES (:c, :u, "
        "'personalised_cashback', 'GRANTED', 'v1', now() - interval '10 days')",
        {"c": uuid.uuid4(), "u": uid},
    )
    return uid


async def _campaign(stack, mcc: str, *, rate: str = "7.00", status: str = "ACTIVE") -> str:
    cid = uuid.uuid4()
    await _sql(
        stack,
        """
        INSERT INTO cashback_campaigns (campaign_id, name, cashback_rate, budget_total,
                                        status, start_date, end_date, allowed_channels)
        VALUES (:c, :n, CAST(:r AS numeric), 100000, 'ACTIVE', now() - interval '1 day',
                now() + interval '30 days', ARRAY['PUSH', 'IN_APP'])
    """,
        {"c": cid, "n": f"Promo {mcc}", "r": rate},
    )
    await _sql(
        stack,
        "INSERT INTO campaign_categories (campaign_id, mcc_code) " "VALUES (:c, :m)",
        {"c": cid, "m": mcc},
    )
    if status != "ACTIVE":
        await _sql(
            stack,
            "UPDATE cashback_campaigns SET status = CAST(:s AS campaign_status) "
            "WHERE campaign_id = :c",
            {"c": cid, "s": status},
        )
    return str(cid)


async def _offer(
    stack,
    uid,
    cid: str,
    mcc: str,
    *,
    status: str = "SNOOZE",
    snoozed: timedelta | None = timedelta(minutes=-1),
    expires: timedelta = timedelta(days=2),
) -> str:
    """Строка recommendations; ``snoozed`` — срок SNOOZE относительно now()."""
    rid = uuid.uuid4()
    await _sql(
        stack,
        """
        INSERT INTO recommendations (recommendation_id, user_id, campaign_id, mcc_code,
                                     model_score, generated_at, response_status,
                                     responded_at, expires_at, snoozed_until)
        VALUES (:r, :u, :c, :m, 0.5, now() - interval '4 days',
                CAST(:s AS recommendation_response_status), now() - interval '3 days',
                now() + CAST(:exp AS interval),
                now() + CAST(:snz AS interval))
    """,
        {
            "r": rid,
            "u": uid,
            "c": uuid.UUID(cid),
            "m": mcc,
            "s": status,
            "exp": expires,
            "snz": snoozed,
        },
    )
    return str(rid)


async def _row(stack, rid: str):
    (row,) = await _sql(
        stack,
        "SELECT response_status::text AS status, snoozed_until "
        "FROM recommendations WHERE recommendation_id = :r",
        {"r": uuid.UUID(rid)},
    )
    return row


def _client(stack, uid) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=stack["app"]),
        base_url="http://test",
        headers=bearer(make_token(sub=str(uid))),
    )


async def _get(stack, uid, top_k: int = 5) -> list[dict]:
    async with _client(stack, uid) as ac:
        resp = await ac.get(f"/v1/mobile/recommendations/{uid}?top_k={top_k}")
    assert resp.status_code == 200, resp.text
    return resp.json()["recommendations"]


async def _respond(stack, uid, rid: str, action: str) -> httpx.Response:
    async with _client(stack, uid) as ac:
        return await ac.post(f"/v1/mobile/recommendations/{rid}/respond", json={"action": action})


# ---------------------------------------------------------------------------
async def test_snoozed_offer_resurfaces_once_after_its_term(stack):
    uid = await _user(stack)
    cid = await _campaign(stack, "5812", rate="7.00")
    await _sql(
        stack,
        "UPDATE cashback_campaigns SET max_cashback_per_month = 3000 WHERE campaign_id = :c",
        {"c": uuid.UUID(cid)},
    )
    rid = await _offer(stack, uid, cid, "5812")

    (item,) = await _get(stack, uid)
    assert item["recommendation_id"] == rid
    assert (item["max_cashback_per_purchase"], item["max_cashback_per_month"]) == (None, "3000.00")
    assert item["resurfaced"] is True
    assert item["cashback_rate"] == "7%"
    assert item["campaign_id"] == cid
    assert item["category_name"] == "Рестораны"
    row = await _row(stack, rid)
    assert (row.status, row.snoozed_until) == ("SNOOZE", None)  # отклик учтён

    assert await _get(stack, uid) == []  # второй раз — нет

    accept = await _respond(stack, uid, rid, "ACCEPTED")
    assert accept.status_code == 200, accept.text
    assert (await _row(stack, rid)).status == "ACCEPTED"


async def test_snooze_writes_the_term_and_offer_comes_back_after_it(stack):
    uid = await _user(stack)
    cid = await _campaign(stack, "5411")
    stack["fresh"][str(uid)] = [{"mcc_code": "5411", "score": 0.8, "campaign_id": cid}]
    (shown,) = await _get(stack, uid)
    assert shown["resurfaced"] is False

    snooze = await _respond(stack, uid, shown["recommendation_id"], "SNOOZE")
    assert snooze.status_code == 200, snooze.text
    row = await _row(stack, shown["recommendation_id"])
    assert row.status == "SNOOZE"
    due = datetime.fromisoformat(snooze.json()["snooze_until"])
    assert due == row.snoozed_until
    assert timedelta(days=3) - timedelta(minutes=1) < due - datetime.now(UTC) <= timedelta(days=3)

    stack["fresh"][str(uid)] = []
    assert await _get(stack, uid) == []  # срок не прошёл
    # «Прошло три дня» — без задач в памяти процесса: только строка в БД.
    await _sql(
        stack,
        "UPDATE recommendations SET snoozed_until = now() - interval '1 second' "
        "WHERE recommendation_id = :r",
        {"r": uuid.UUID(shown["recommendation_id"])},
    )
    (back,) = await _get(stack, uid)
    assert (back["recommendation_id"], back["resurfaced"]) == (shown["recommendation_id"], True)


async def test_not_resurfaced_when_not_due_ineligible_or_mcc_is_taken(stack):
    uid = await _user(stack)
    later = await _offer(
        stack, uid, await _campaign(stack, "5541"), "5541", snoozed=timedelta(hours=1)
    )
    paused = await _offer(stack, uid, await _campaign(stack, "5912", status="PAUSED"), "5912")
    grocery = await _campaign(stack, "5411")
    taken = await _offer(stack, uid, grocery, "5411")
    stack["fresh"][str(uid)] = [{"mcc_code": "5411", "score": 0.9, "campaign_id": grocery}]

    items = await _get(stack, uid)
    assert [(i["mcc_code"], i["resurfaced"]) for i in items] == [("5411", False)]
    for rid in (later, paused, taken):
        assert (await _row(stack, rid)).snoozed_until is not None  # ждут своего

    # MCC больше нет в свежей выдаче — отложенный оффер показывается.
    stack["fresh"][str(uid)] = []
    assert [i["recommendation_id"] for i in await _get(stack, uid)] == [taken]


async def test_resurfaced_offers_take_only_free_slots_one_per_mcc(stack):
    uid = await _user(stack)
    first = await _offer(
        stack, uid, await _campaign(stack, "5814"), "5814", snoozed=timedelta(hours=-3)
    )
    dup_cid = await _campaign(stack, "5814")
    dup = await _offer(stack, uid, dup_cid, "5814", snoozed=timedelta(hours=-2))
    second = await _offer(
        stack, uid, await _campaign(stack, "5651"), "5651", snoozed=timedelta(hours=-1)
    )
    fresh_cid = await _campaign(stack, "5732")
    stack["fresh"][str(uid)] = [{"mcc_code": "5732", "score": 0.9, "campaign_id": fresh_cid}]

    items = await _get(stack, uid, top_k=2)
    assert [(i["mcc_code"], i["resurfaced"]) for i in items] == [("5732", False), ("5814", True)]
    assert items[1]["recommendation_id"] == first  # самый давний срок
    items = await _get(stack, uid, top_k=2)
    assert [i["recommendation_id"] for i in items if i["resurfaced"]] == [dup]
    items = await _get(stack, uid, top_k=2)
    assert [i["recommendation_id"] for i in items if i["resurfaced"]] == [second]


async def test_parallel_requests_show_a_resurfaced_offer_once(stack):
    uid = await _user(stack)
    rid = await _offer(stack, uid, await _campaign(stack, "5311"), "5311")

    responses = await asyncio.gather(*[_get(stack, uid) for _ in range(6)])
    shown = Counter(i["recommendation_id"] for items in responses for i in items)
    assert shown == Counter({rid: 1})


async def test_sweep_expires_only_open_offers_past_their_term(stack):
    from app.scheduling import expire_offers

    uid = await _user(stack)
    cid = await _campaign(stack, "4121")
    past = timedelta(minutes=-5)
    pending_old = await _offer(
        stack, uid, cid, "4121", status="PENDING", snoozed=None, expires=past
    )
    snoozed_old = await _offer(stack, uid, cid, "4121", expires=past, snoozed=timedelta(days=-1))
    pending_live = await _offer(stack, uid, cid, "4121", status="PENDING", snoozed=None)
    accepted_old = await _offer(
        stack, uid, cid, "4121", status="ACCEPTED", snoozed=None, expires=past
    )

    assert await expire_offers(stack["db"], batch=1) >= 2  # батчами до пустого
    assert (await _row(stack, pending_old)).status == "EXPIRED"
    row = await _row(stack, snoozed_old)
    assert (row.status, row.snoozed_until) == ("EXPIRED", None)
    assert (await _row(stack, pending_live)).status == "PENDING"
    assert (await _row(stack, accepted_old)).status == "ACCEPTED"

    late = await _respond(stack, uid, pending_old, "ACCEPTED")
    assert late.status_code == 410, late.text
    assert await expire_offers(stack["db"]) == 0  # идемпотентно


# ---------------------------------------------------------------------------
# Входящие in-app уведомления (B52)
# ---------------------------------------------------------------------------
async def test_inbox_lists_only_open_own_offers_newest_first(stack):
    import json

    import redis.asyncio as aioredis

    uid, other = await _user(stack), await _user(stack)
    cid = await _campaign(stack, "5812", rate="6.50")
    await _sql(
        stack,
        "UPDATE cashback_campaigns SET max_cashback_per_purchase = 500 WHERE campaign_id = :c",
        {"c": uuid.UUID(cid)},
    )
    open_pending = await _offer(stack, uid, cid, "5812", status="PENDING", snoozed=None)
    snoozed = await _offer(stack, uid, cid, "5812", snoozed=timedelta(days=1))
    accepted = await _offer(stack, uid, cid, "5812", status="ACCEPTED", snoozed=None)
    expired = await _offer(
        stack, uid, cid, "5812", status="PENDING", snoozed=None, expires=timedelta(minutes=-1)
    )
    foreign = await _offer(stack, other, cid, "5812", status="PENDING", snoozed=None)

    def entry(rid, at):
        # Форма записи — как у InAppAdapter (transaction_listener).
        return json.dumps(
            {
                "recommendation_id": rid,
                "campaign_id": cid,
                "campaign_name": "из события",
                "mcc_code": "5812",
                "cashback_rate": 1.0,
                "score": 0.5,
                "expires_at": None,
                "delivered_at": f"2026-12-22T10:0{at}:00+00:00",
            }
        )

    r = aioredis.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    key = f"in_app_queue:{uid}"
    try:
        # LPUSH: последняя запись — первая в списке.
        for value in (
            entry(open_pending, 0),
            entry(snoozed, 1),
            entry(accepted, 2),
            entry(expired, 3),
            entry(foreign, 4),
            "{broken",
            json.dumps({"mcc_code": "5411"}),
            entry(open_pending, 5),
        ):
            await r.lpush(key, value)
        async with _client(stack, uid) as ac:
            resp = await ac.get(f"/v1/mobile/notifications/{uid}")
    finally:
        await r.delete(key)
        await r.aclose()

    assert resp.status_code == 200, resp.text
    items = resp.json()["notifications"]
    assert [i["recommendation_id"] for i in items] == [open_pending, snoozed]
    first = items[0]
    assert first["delivered_at"] == "2026-12-22T10:05:00Z"  # самая свежая запись
    assert (first["cashback_rate"], first["campaign_name"]) == ("6.5%", "Promo 5812")
    caps = (first["max_cashback_per_purchase"], first["max_cashback_per_month"])
    assert caps == ("500.00", None)
    assert first["deeplink"] == f"cashback://offer/{open_pending}"

    async with _client(stack, other) as ac:  # чужие входящие — 403
        assert (await ac.get(f"/v1/mobile/notifications/{uid}")).status_code == 403


async def test_inbox_tells_about_a_payout_once_per_month(stack):
    import json
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    import redis.asyncio as aioredis

    now = datetime.now(ZoneInfo("Europe/Moscow"))
    this_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prev_month = (this_month - timedelta(days=1)).replace(day=1)
    minute = timedelta(minutes=1)

    uid, other = await _user(stack), await _user(stack)
    cid = await _campaign(stack, "5812")
    offer = await _offer(stack, uid, cid, "5812", status="PENDING", snoozed=None)

    async def accrued(user, amount: str, paid_at) -> None:
        await _sql(
            stack,
            """
            INSERT INTO cashback_accruals (user_id, campaign_id, transaction_id, mcc_code,
                transaction_amount, cashback_amount, status, paid_at)
            VALUES (:u, :c, :t, '5812', 1000, CAST(:a AS numeric),
                CAST(:s AS accrual_status), :p)
        """,
            {
                "u": user,
                "c": uuid.UUID(cid),
                "t": f"tx-{uuid.uuid4()}",
                "a": amount,
                "s": "PAID" if paid_at else "PENDING",
                "p": paid_at,
            },
        )

    await accrued(uid, "25.50", this_month)
    await accrued(uid, "10.00", this_month + minute)  # опоздавшая: то же сообщение
    await accrued(uid, "7.00", this_month - minute)  # выплата прошлого месяца
    await accrued(uid, "3.00", prev_month - minute)  # позапрошлого — уже не показываем
    await accrued(uid, "99.00", None)  # ещё не выплачено
    await accrued(other, "500.00", this_month)

    r = aioredis.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    delivered = {"recommendation_id": offer, "delivered_at": this_month.isoformat()}
    key = f"in_app_queue:{uid}"
    try:
        await r.lpush(key, json.dumps(delivered))
        async with _client(stack, uid) as ac:
            with_offer = await ac.get(f"/v1/mobile/notifications/{uid}")
            await r.delete(key)  # сброс Redis: сообщения о выплате остаются
            without_queue = await ac.get(f"/v1/mobile/notifications/{uid}")
    finally:
        await r.delete(key)
        await r.aclose()

    def payout(month, amount: str, purchases: int, at) -> dict:
        return {
            "type": "cashback_paid",
            "payout_month": f"{month:%Y-%m}",
            "amount": amount,
            "currency": "RUB",
            "purchases": purchases,
            "delivered_at": at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        }

    latest = payout(this_month, "35.50", 2, this_month + minute)
    previous = payout(prev_month, "7.00", 1, this_month - minute)
    assert with_offer.status_code == 200, with_offer.text
    first, middle, last = with_offer.json()["notifications"]  # новые первыми
    assert (first, last) == (latest, previous)
    assert (middle["type"], middle["recommendation_id"]) == ("offer", offer)
    assert without_queue.json()["notifications"] == [latest, previous]


# ---------------------------------------------------------------------------
# Один действующий принятый оффер на категорию клиента (P2, этап F)
# ---------------------------------------------------------------------------
_TAKEN = "another accepted offer in this category is still active"


async def _pending(stack, uid, cid: str, mcc: str) -> str:
    return await _offer(stack, uid, cid, mcc, status="PENDING", snoozed=None)


async def test_second_accept_in_the_category_is_refused_while_the_first_is_active(stack):
    uid = await _user(stack)
    first = await _pending(stack, uid, await _campaign(stack, "5411"), "5411")
    second = await _pending(stack, uid, await _campaign(stack, "5411"), "5411")
    other_mcc = await _pending(stack, uid, await _campaign(stack, "5541"), "5541")
    assert (await _respond(stack, uid, first, "ACCEPTED")).status_code == 200

    refused = await _respond(stack, uid, second, "ACCEPTED")

    assert (refused.status_code, refused.json()["detail"]) == (409, _TAKEN)
    assert (await _row(stack, second)).status == "PENDING"
    key = await stack["app"].state.redis.get(f"accepted_offers:{uid}:5411")
    assert first in key  # ключ первого не заменён
    # Отказаться от второго и принять оффер другой категории — можно.
    assert (await _respond(stack, uid, second, "DECLINED")).status_code == 200
    assert (await _respond(stack, uid, other_mcc, "ACCEPTED")).status_code == 200


async def test_category_is_free_again_after_payout_or_when_the_campaign_stops(stack):
    uid = await _user(stack)
    cid, paused = await _campaign(stack, "5912"), await _campaign(stack, "5912")
    first, second, third = [await _pending(stack, uid, c, "5912") for c in (cid, paused, cid)]
    assert (await _respond(stack, uid, first, "ACCEPTED")).status_code == 200
    await _sql(
        stack,
        """
        INSERT INTO cashback_accruals (user_id, campaign_id, recommendation_id,
            transaction_id, mcc_code, transaction_amount, cashback_amount)
        VALUES (:u, :c, :r, :t, '5912', 1000, 70)
    """,
        {"u": uid, "c": uuid.UUID(cid), "r": uuid.UUID(first), "t": f"tx-{uid}"},
    )

    assert (await _respond(stack, uid, second, "ACCEPTED")).status_code == 200
    assert (await _respond(stack, uid, third, "ACCEPTED")).status_code == 409
    await _sql(
        stack,
        "UPDATE cashback_campaigns SET status = 'PAUSED' WHERE campaign_id = :c",
        {"c": uuid.UUID(paused)},
    )
    assert (await _respond(stack, uid, third, "ACCEPTED")).status_code == 200


async def test_parallel_accepts_of_two_offers_in_one_category(stack):
    uid = await _user(stack)
    offers = [await _pending(stack, uid, await _campaign(stack, "5732"), "5732") for _ in range(4)]

    responses = await asyncio.gather(*[_respond(stack, uid, r, "ACCEPTED") for r in offers])

    assert Counter(r.status_code for r in responses) == Counter({200: 1, 409: 3})


async def test_first_request_after_a_redis_restart_succeeds(stack):
    """Соединения пула мертвы, а Redis жив: клиент переподключается сам."""
    redis = stack["app"].state.redis
    await redis.ping()
    killer = redis.client()
    async with killer:
        await killer.execute_command("CLIENT", "KILL", "TYPE", "normal", "SKIPME", "yes")
    assert await redis.ping()


# ---------------------------------------------------------------------------
# Исключённые категории (R1)
# ---------------------------------------------------------------------------
async def _switch(stack, uid, method: str, mcc: str) -> httpx.Response:
    async with _client(stack, uid) as ac:
        return await ac.request(method, f"/v1/mobile/categories/{uid}/excluded/{mcc}")


async def _excluded(stack, uid) -> set[str]:
    async with _client(stack, uid) as ac:
        resp = await ac.get(f"/v1/mobile/categories/{uid}")
    assert resp.status_code == 200, resp.text
    return {c["mcc_code"] for c in resp.json()["categories"] if c["excluded"]}


async def test_customer_switches_categories_off_and_on(stack):
    from app.mcc_registry import OFFERED_CATEGORIES

    uid, neighbour = await _user(stack), await _user(stack)
    async with _client(stack, uid) as ac:
        body = (await ac.get(f"/v1/mobile/categories/{uid}")).json()
    assert [c["mcc_code"] for c in body["categories"]] == list(OFFERED_CATEGORIES)
    assert not any(c["excluded"] for c in body["categories"])
    assert body["categories"][0]["category_name"] == "Продукты"
    assert body["categories"][0]["category_icon_url"].endswith("/groceries.png")

    for mcc in ("7011", "5462", "7011"):  # повтор ничего не меняет
        resp = await _switch(stack, uid, "PUT", mcc)
        assert (resp.status_code, resp.content) == (204, b"")
    assert await _excluded(stack, uid) == {"7011", "5462"}
    assert await _excluded(stack, neighbour) == set()

    for _ in range(2):
        assert (await _switch(stack, uid, "DELETE", "7011")).status_code == 204
    assert await _excluded(stack, uid) == {"5462"}


async def test_only_known_categories_of_existing_customers_are_excluded(stack):
    uid = await _user(stack)
    for mcc in ("0001", "5921", "5993", "7995"):  # последние три не предлагаются никому
        unknown = await _switch(stack, uid, "PUT", mcc)
        assert (unknown.status_code, unknown.json()["detail"]) == (404, "unknown category")
    for malformed in ("541", "54111", "abcd"):
        assert (await _switch(stack, uid, "PUT", malformed)).status_code == 422
    assert await _excluded(stack, uid) == set()

    stranger = await _switch(stack, uuid.uuid4(), "PUT", "5411")
    assert (stranger.status_code, stranger.json()["detail"]) == (404, "customer not found")


async def test_offers_of_an_excluded_category_are_hidden_until_it_is_back(stack):
    import json

    uid = await _user(stack)
    snoozed = await _offer(stack, uid, await _campaign(stack, "5812"), "5812")
    kept = await _offer(stack, uid, await _campaign(stack, "5814"), "5814")
    pushed = await _pending(stack, uid, await _campaign(stack, "5812"), "5812")
    entry = json.dumps({"recommendation_id": pushed, "mcc_code": "5812"})
    await stack["app"].state.redis.lpush(f"in_app_queue:{uid}", entry)

    async def inbox() -> list[str]:
        async with _client(stack, uid) as ac:
            resp = await ac.get(f"/v1/mobile/notifications/{uid}")
        assert resp.status_code == 200, resp.text
        return [n["recommendation_id"] for n in resp.json()["notifications"]]

    # Отказы другого клиента ничего здесь не скрывают.
    neighbour = await _user(stack)
    for mcc in ("5812", "5814"):
        assert (await _switch(stack, neighbour, "PUT", mcc)).status_code == 204
    assert await inbox() == [pushed]
    assert (await _switch(stack, uid, "PUT", "5812")).status_code == 204
    assert [i["recommendation_id"] for i in await _get(stack, uid)] == [kept]
    assert await inbox() == []
    # Напоминание не израсходовано, офферы не закрыты.
    assert (await _row(stack, snoozed)).snoozed_until is not None
    assert (await _row(stack, pushed)).status == "PENDING"

    assert (await _switch(stack, uid, "DELETE", "5812")).status_code == 204
    assert [i["recommendation_id"] for i in await _get(stack, uid)] == [snoozed]
    assert await inbox() == [pushed]


async def test_offer_accepted_before_the_exclusion_stays_active(stack):
    uid = await _user(stack)
    rid = await _pending(stack, uid, await _campaign(stack, "5411"), "5411")
    accepted = await _respond(stack, uid, rid, "ACCEPTED")
    assert accepted.status_code == 200, accepted.text

    assert (await _switch(stack, uid, "PUT", "5411")).status_code == 204
    assert (await _row(stack, rid)).status == "ACCEPTED"
    assert await stack["app"].state.redis.exists(accepted.json()["accepted_offer_key"]) == 1


async def test_offer_still_on_the_screen_can_be_answered(stack):
    """Клиент отказался от категории, а карточка оффера осталась открытой."""
    uid = await _user(stack)
    rid = await _pending(stack, uid, await _campaign(stack, "5411"), "5411")
    assert (await _switch(stack, uid, "PUT", "5411")).status_code == 204
    assert (await _respond(stack, uid, rid, "ACCEPTED")).status_code == 200


@pytest.mark.parametrize("mcc", ["5921", "5993", "7995"])
async def test_old_offers_of_categories_offered_to_nobody_are_hidden(stack, mcc):
    """Созданные до запрета: не напоминаются и не лежат во входящих, но принятый
    с открытого экрана оффер ещё действует."""
    import json

    uid = await _user(stack)
    cid = await _campaign(stack, mcc)
    snoozed = await _offer(stack, uid, cid, mcc)
    pushed = await _pending(stack, uid, cid, mcc)
    entry = json.dumps({"recommendation_id": pushed, "mcc_code": mcc})
    await stack["app"].state.redis.lpush(f"in_app_queue:{uid}", entry)

    assert await _get(stack, uid) == []
    async with _client(stack, uid) as ac:
        inbox = await ac.get(f"/v1/mobile/notifications/{uid}")
    assert inbox.json()["notifications"] == []
    assert (await _row(stack, snoozed)).status == "SNOOZE"
    assert (await _respond(stack, uid, pushed, "ACCEPTED")).status_code == 200


# ── Когда и сколько кэшбэка придёт ────────────────────────────────────────────
MINUTE = timedelta(minutes=1)


def _month_start(day: datetime) -> datetime:
    return day.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def _accrual(stack, uid, cid, amount, *, bought, accrued, status="PENDING", paid_at=None):
    tx = f"tx-{uuid.uuid4()}"
    await _sql(
        stack,
        """
        INSERT INTO cashback_accruals (user_id, campaign_id, transaction_id, mcc_code,
            transaction_amount, cashback_amount, status, transaction_at, accrued_at, paid_at)
        VALUES (:u, :c, :t, '5812', 1000, CAST(:a AS numeric),
            CAST(:s AS accrual_status), :bought, :accrued, :paid)
        """,
        {
            "u": uid,
            "c": uuid.UUID(cid),
            "t": tx,
            "a": amount,
            "s": status,
            "bought": bought,
            "accrued": accrued,
            "paid": paid_at,
        },
    )
    return tx


async def test_customer_sees_when_and_how_much_will_come(stack):
    now = datetime.now(ZoneInfo("Europe/Moscow"))
    this_month = _month_start(now)
    next_month = _month_start(this_month + timedelta(days=32))
    after_next = _month_start(next_month + timedelta(days=32))
    uid, other = await _user(stack), await _user(stack)
    cid = await _campaign(stack, "5812")

    async def add(amount, bought, accrued=now, **kw):
        return await _accrual(stack, uid, cid, amount, bought=bought, accrued=accrued, **kw)

    first = await add("10.00", this_month)  # ровно в полночь 1-го по Москве
    await add("5.50", now)
    # Опоздавшая покупка: реестр этого месяца мог уже уйти в банк — придёт со следующим.
    late = await add("7.00", this_month - MINUTE)
    due = await add("3.00", this_month - MINUTE, accrued=this_month - MINUTE)
    # до миграции 015, и ещё месяцем раньше: деньги переводят вместе с due
    old = await add("2.00", None, accrued=_month_start(this_month - MINUTE) - MINUTE)
    ahead = await add("1.00", next_month + MINUTE)  # у отправителя спешат часы
    paid = await add("30.00", this_month - MINUTE, status="PAID", paid_at=this_month + MINUTE)
    await _accrual(stack, other, cid, "500.00", bought=now, accrued=now)

    async with _client(stack, uid) as ac:
        balance = (await ac.get(f"/v1/mobile/cashback/balance/{uid}")).json()
        history = (await ac.get(f"/v1/mobile/cashback/history/{uid}")).json()
    async with _client(stack, fresh := await _user(stack)) as ac:
        empty = (await ac.get(f"/v1/mobile/cashback/balance/{fresh}")).json()

    assert balance["upcoming_payouts"] == [
        {"payout_date": this_month.date().isoformat(), "amount": "5.00"},
        {"payout_date": next_month.date().isoformat(), "amount": "22.50"},
        {"payout_date": after_next.date().isoformat(), "amount": "1.00"},
    ]
    assert (balance["pending_amount"], balance["paid_amount"]) == ("28.50", "30.00")
    dates = {i["transaction_id"]: i["payout_date"] for i in history["items"]}
    assert dates[first] == next_month.date().isoformat()
    assert dates[late] == next_month.date().isoformat()
    assert dates[ahead] == after_next.date().isoformat()
    assert dates[paid] == this_month.date().isoformat()
    # Старше 30 дней — вне истории.
    for ready in (due, old):
        assert dates.get(ready, this_month.date().isoformat()) == this_month.date().isoformat()

    assert empty["upcoming_payouts"] == []
    assert float(empty["pending_amount"]) == float(empty["paid_amount"]) == 0


async def test_returned_purchases_in_the_balance_the_history_and_the_inbox(stack):
    """Покупку вернули после выплаты: лишнее — долг, его удержат из ближайших
    выплат. Вернули всё — покупка отменена и срока выплаты у неё нет."""
    now = datetime.now(ZoneInfo("Europe/Moscow"))
    this_month = _month_start(now)
    next_month = _month_start(this_month + timedelta(days=32))
    after_next = _month_start(next_month + timedelta(days=32))
    uid, cid = await _user(stack), await _campaign(stack, "5812")

    async def add(cashback, bought, refunded="0", received=None, **kw):
        tx = await _accrual(stack, uid, cid, cashback, bought=bought, accrued=now, **kw)
        await _sql(
            stack,
            """
            UPDATE cashback_accruals
               SET paid_amount = CAST(:received AS numeric),
                   refunded_amount = CAST(:refunded AS numeric)
             WHERE transaction_id = :tx""",
            {"tx": tx, "received": received, "refunded": refunded},
        )
        return tx

    paid = {"status": "PAID", "paid_at": this_month + MINUTE}
    # Выплатили 50, положено 30; ещё одну выплату целиком удержали раньше.
    partly = await add("30.00", this_month - MINUTE, "400", "50.00", **paid)
    await add("5.00", this_month - MINUTE, "0", "0.00", **paid)
    cancelled = await add("0.00", now, "1000")
    await add("10.00", now)
    await add("20.00", next_month + MINUTE)

    async with _client(stack, uid) as ac:
        balance = (await ac.get(f"/v1/mobile/cashback/balance/{uid}")).json()
        history = (await ac.get(f"/v1/mobile/cashback/history/{uid}")).json()
        inbox = (await ac.get(f"/v1/mobile/notifications/{uid}")).json()

    # Лишних 20 - 5: первая выплата уйдёт в счёт долга, из второй — остаток.
    assert (balance["paid_amount"], balance["pending_amount"]) == ("50.00", "30.00")
    assert balance["refund_debt"] == "15.00"
    assert balance["upcoming_payouts"] == [
        {"payout_date": after_next.date().isoformat(), "amount": "15.00"}
    ]
    items = {i["transaction_id"]: i for i in history["items"]}
    assert (items[cancelled]["status"], items[cancelled]["payout_date"]) == ("CANCELLED", None)
    assert (items[partly]["status"], items[partly]["cashback_amount"]) == ("PAID", "30.00")
    assert float(items[partly]["refunded_amount"]) == 400
    # Сообщение о выплате — о полученном.
    [message] = inbox["notifications"]
    assert (message["amount"], message["purchases"]) == ("50.00", 2)

    # Всё удержано — выплаты не было, и сообщать не о чем.
    await _sql(stack, "UPDATE cashback_accruals SET paid_amount = 0 WHERE paid_at IS NOT NULL", {})
    async with _client(stack, uid) as ac:
        assert (await ac.get(f"/v1/mobile/notifications/{uid}")).json()["notifications"] == []


async def test_inbox_explains_why_there_is_less_cashback(stack):
    """Одно сообщение на возвращённую покупку: сколько вернули, сколько кэшбэка
    отменено и сколько удержат, если он уже выплачен."""
    now = datetime.now(ZoneInfo("Europe/Moscow"))
    this_month = _month_start(now)
    prev_month = _month_start(this_month - MINUTE)
    uid, other = await _user(stack), await _user(stack)
    cid = await _campaign(stack, "5812")

    async def returned(user, left, cancelled, refunds, *, accrued=prev_month, paid=None):
        """Состояние журнала после AccrualEngine.refund; refunds — (сумма, когда)."""
        kw = {"status": "PAID", "paid_at": prev_month + MINUTE} if paid else {}
        tx = await _accrual(stack, user, cid, left, bought=prev_month, accrued=accrued, **kw)
        await _sql(
            stack,
            """
            UPDATE cashback_accruals
               SET refunded_cashback = CAST(:cancelled AS numeric),
                   refunded_amount = CAST(:amount AS numeric),
                   paid_amount = CAST(:paid AS numeric)
             WHERE transaction_id = :tx""",
            {
                "tx": tx,
                "cancelled": cancelled,
                "amount": str(sum(amount for amount, _ in refunds)),
                "paid": paid,
            },
        )
        for amount, at in refunds:
            await _sql(
                stack,
                "INSERT INTO purchase_refunds (refund_id, transaction_id, user_id, amount, "
                "refunded_at, recorded_at) VALUES (:id, :tx, :u, :amount, :at, :at)",
                {"id": f"rf-{uuid.uuid4()}", "tx": tx, "u": user, "amount": amount, "at": at},
            )
        return tx

    partly = await returned(
        uid,
        "30.00",
        "20.00",
        [(100, this_month + MINUTE), (300, this_month + 3 * MINUTE)],
        paid="50.00",
    )
    whole = await returned(uid, "0.00", "50.00", [(1000, this_month + 2 * MINUTE)])
    # Возврат пришёл раньше покупки: сообщать начинаем с начислением.
    early = await returned(
        uid, "25.00", "25.00", [(500, prev_month - MINUTE)], accrued=this_month - MINUTE
    )
    await returned(
        uid, "0.00", "9.00", [(1000, prev_month - MINUTE)], accrued=prev_month - 2 * MINUTE
    )  # позапрошлый месяц
    await returned(other, "0.00", "50.00", [(1000, this_month)])
    await _accrual(stack, uid, cid, "5.00", bought=now, accrued=now)

    async with _client(stack, uid) as ac:
        messages = (await ac.get(f"/v1/mobile/notifications/{uid}")).json()["notifications"]

    refunds = [m for m in messages if m["type"] == "cashback_refund"]
    assert [m["transaction_id"] for m in refunds] == [partly, whole, early]  # новые первыми
    assert refunds[0] == {
        "type": "cashback_refund",
        "transaction_id": partly,
        "mcc_code": "5812",
        "category_name": refunds[1]["category_name"],
        "transaction_amount": "1000.00",
        "refunded_amount": "400.00",
        "cancelled_cashback": "20.00",
        "cashback_amount": "30.00",
        "to_withhold": "20.00",
        "currency": "RUB",
        "delivered_at": (this_month + 3 * MINUTE)
        .astimezone(ZoneInfo("UTC"))
        .isoformat()
        .replace("+00:00", "Z"),
    }
    assert refunds[0]["category_name"] not in ("", "5812")
    assert [(m["cashback_amount"], m["cancelled_cashback"]) for m in refunds[1:]] == [
        ("0.00", "50.00"),
        ("25.00", "25.00"),
    ]
    assert [Decimal(m["to_withhold"]) for m in refunds[1:]] == [0, 0]
    assert datetime.fromisoformat(refunds[2]["delivered_at"]) == this_month - MINUTE
    # Сообщение о выплате — прежнее: о полученном тогда.
    [payout] = [m for m in messages if m["type"] == "cashback_paid"]
    assert payout["amount"] == "50.00"


async def test_acceptance_is_credited_to_the_experiment_that_showed_the_offer(stack):
    uid = await _user(stack)
    ids = {k: uuid.uuid4() for k in ("e", "v", "a")}
    await _sql(
        stack,
        "INSERT INTO ab_experiments (experiment_id, name, target_metric, start_date) "
        "VALUES (:e, :n, 'acceptance_rate', now())",
        {"e": ids["e"], "n": f"exp-{ids['e']}"},
    )
    await _sql(
        stack,
        "INSERT INTO ab_variants (variant_id, experiment_id, name, traffic_weight, "
        "strategy_class) VALUES (:v, :e, 'a', 1, 'SVDRanker')",
        {"v": ids["v"], "e": ids["e"]},
    )
    await _sql(
        stack,
        "INSERT INTO ab_assignments (assignment_id, user_id, experiment_id, variant_id) "
        "VALUES (:a, :u, :e, :v)",
        {**ids, "u": uid},
    )

    async def offer(mcc: str, *, in_experiment: bool = True) -> str:
        cid = await _campaign(stack, mcc)
        rid = await _offer(stack, uid, cid, mcc, status="PENDING", snoozed=None)
        if in_experiment:
            await _sql(
                stack,
                "INSERT INTO ab_events (assignment_id, event_type, recommendation_id) "
                "VALUES (:a, 'IMPRESSION', :r), (:a, 'CLICK', :r)",
                {"a": ids["a"], "r": uuid.UUID(rid)},
            )
        return rid

    accepted, declined, outside = (
        await offer("5812"),
        await offer("5411"),
        await offer("5541", in_experiment=False),
    )
    for rid, action, code in (
        (accepted, "ACCEPTED", 200),
        (accepted, "ACCEPTED", 409),  # повтор второй конверсии не даёт
        (declined, "DECLINED", 200),
        (outside, "ACCEPTED", 200),
    ):
        assert (await _respond(stack, uid, rid, action)).status_code == code
    conversions = await _sql(
        stack,
        "SELECT assignment_id, recommendation_id::text FROM ab_events "
        "WHERE event_type = 'CONVERSION'",
    )
    assert conversions == [(ids["a"], accepted)]


async def test_experiment_sets_the_number_of_offers_within_what_the_app_asked(stack):
    uid = await _user(stack)
    for mcc in ("5814", "5651", "5732"):
        await _offer(stack, uid, await _campaign(stack, mcc), mcc)
    stack["extra"]["top_k"] = 1
    try:
        async with _client(stack, uid) as ac:
            resp = await ac.get(f"/v1/mobile/recommendations/{uid}")
        # Отложенные офферы не добирают выдачу сверх числа из варианта.
        assert len(resp.json()["recommendations"]) == 1
        assert stack["asked"] == {"top_k": "5"}  # приложение число не задало
        await _get(stack, uid, top_k=3)
        assert stack["asked"] == {"top_k": "3", "limit": "3"}
    finally:
        stack["extra"].clear()
