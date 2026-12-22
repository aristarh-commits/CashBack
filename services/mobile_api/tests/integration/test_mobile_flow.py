"""Integration: mobile recommendations → respond ACCEPTED → Redis hot key.

Spins up Postgres + Redis via testcontainers; mocks the upstream
Recommendation API with httpx.MockTransport so the test stays hermetic.
The end-to-end assertion is:

    1) GET /v1/mobile/recommendations/{user} returns trimmed/enriched items
       (no model_score, no top_factors; cashback_rate as "5%"; deeplink set).
    2) POST /respond with action=ACCEPTED writes accepted_offers:{user}:{mcc}
       in Redis with the correct TTL.
    3) The response transition is one-shot (B13): a repeated / changed
       response is 409, an expired offer is 410, concurrent ACCEPTs on one
       offer produce exactly one 200 — on real Postgres row locking.
       A snoozed offer can still be answered (once).
    4) A failed activation (Redis reply lost / late) leaves no hot key behind,
       so a retry cannot arm the same offer twice — on real Redis Lua.
    6) One row per show (B29): the row recommendation_api wrote (its
       ``recommendation_id``) is reused, mobile writes one itself (with the
       model version) only when upstream did not; the delivery channel is
       kept on respond.
    5) Customer authentication (B12): every /v1/mobile call carries the
       customer token of the primed user (demo-IdP claims); no token → 401,
       another user's id → 403, another user's recommendation → 404 with the
       row and Redis untouched. The mocked upstream accepts only the service
       token recommendation_api accepts (SERVICE_JWT_SECRET, iss mobile-api,
       aud recommendation-api).
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
import pytest_asyncio
from jose import JWTError, jwt

from tests.conftest import bearer, make_token, service_secret

# Один event loop на модуль: module-scoped фикстура держит engine/redis,
# привязанные к своему loop; тесты в других loop'ах ловят "different loop".
pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def postgres_container():
    pytest.importorskip("testcontainers")
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("postgres:16-alpine") as pg:
        yield pg


@pytest.fixture(scope="module")
def redis_container():
    pytest.importorskip("testcontainers")
    from testcontainers.redis import RedisContainer

    with RedisContainer("redis:7.2-alpine") as r:
        yield r


# ---------------------------------------------------------------------------
@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def primed(postgres_container, redis_container):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    pg_dsn = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2", "postgresql+asyncpg"
    )
    redis_url = (
        f"redis://{redis_container.get_container_host_ip()}"
        f":{redis_container.get_exposed_port(6379)}/0"
    )

    user_id = uuid.uuid4()
    campaign_id = uuid.uuid4()

    engine = create_async_engine(pg_dsn)
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS \"uuid-ossp\";"))
        for stmt in [
            """DO $$BEGIN
                CREATE TYPE campaign_status AS ENUM
                    ('DRAFT','ACTIVE','PAUSED','COMPLETED');
               EXCEPTION WHEN duplicate_object THEN null; END$$;""",
            """DO $$BEGIN
                CREATE TYPE accrual_status AS ENUM ('PENDING','PAID');
               EXCEPTION WHEN duplicate_object THEN null; END$$;""",
            """DO $$BEGIN
                CREATE TYPE recommendation_response_status AS ENUM
                    ('PENDING','ACCEPTED','DECLINED','EXPIRED','SNOOZE');
               EXCEPTION WHEN duplicate_object THEN null; END$$;""",
            # миграция 003: канал отклика
            """DO $$BEGIN
                CREATE TYPE delivery_channel AS ENUM ('PUSH','SMS','EMAIL','IN_APP');
               EXCEPTION WHEN duplicate_object THEN null; END$$;""",
        ]:
            await conn.execute(text(stmt))

        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS users (
                user_id UUID PRIMARY KEY, external_id VARCHAR(64) UNIQUE,
                segment_id INT
            )
        """))
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS cashback_campaigns (
                campaign_id UUID PRIMARY KEY,
                name TEXT NOT NULL,
                cashback_rate NUMERIC(5,2) NOT NULL,
                budget_total NUMERIC(15,2) NOT NULL,
                budget_spent NUMERIC(15,2) DEFAULT 0,
                status campaign_status DEFAULT 'ACTIVE',
                start_date TIMESTAMPTZ DEFAULT now(),
                end_date   TIMESTAMPTZ DEFAULT now() + interval '30 days'
            )
        """))
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS recommendations (
                recommendation_id UUID PRIMARY KEY,
                user_id UUID, campaign_id UUID,
                mcc_code CHAR(4), model_score REAL,
                generated_at TIMESTAMPTZ DEFAULT now(),
                response_status recommendation_response_status DEFAULT 'PENDING',
                expires_at TIMESTAMPTZ NOT NULL,
                responded_at TIMESTAMPTZ,
                channel delivery_channel,
                model_version VARCHAR(64),
                snoozed_until TIMESTAMPTZ
            )
        """))
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS cashback_accruals (
                accrual_id UUID PRIMARY KEY,
                user_id UUID, campaign_id UUID,
                transaction_id VARCHAR(128), mcc_code CHAR(4),
                transaction_amount NUMERIC(15,2),
                cashback_amount NUMERIC(15,2),
                status accrual_status DEFAULT 'PENDING',
                accrued_at TIMESTAMPTZ DEFAULT now()
            )
        """))
        await conn.execute(
            text("INSERT INTO users (user_id, external_id, segment_id) "
                 "VALUES (:uid, 'test', 5)"),
            {"uid": user_id},
        )
        await conn.execute(text("""
            INSERT INTO cashback_campaigns (
                campaign_id, name, cashback_rate, budget_total, status,
                start_date, end_date
            ) VALUES (
                :cid, 'Grocery promo', 5.00, 100000, 'ACTIVE',
                now() - interval '1 day', now() + interval '14 days'
            )
        """), {"cid": campaign_id})
    await engine.dispose()

    os.environ["POSTGRES_DSN"] = pg_dsn
    os.environ["REDIS_URL"] = redis_url
    os.environ["RECOMMENDATION_API_URL"] = "http://recommendation-api:8001"
    os.environ["KAFKA_BOOTSTRAP_SERVERS"] = "kafka:9092"

    from app.config import get_settings
    get_settings.cache_clear()

    # ---- mock the upstream Recommendation API --------------------
    upstream_payload = {
        "user_id": str(user_id),
        "recommendations": [
            {
                "mcc_code": "5411",
                "score": 0.83,
                "campaign_id": str(campaign_id),
                "top_factors": {"recency_days": 0.12, "freq_5411": 0.07},
            }
        ],
        "model_version": "42",
        "candidates_considered": 7,
    }

    upstream_callers: list[dict] = []
    # B30: ответ апстрима для клиентов из этого словаря (user_id → status).
    upstream_status: dict[str, int] = {}

    async def mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/recommendations/"):
            forced = upstream_status.get(request.url.path.rsplit("/", 1)[-1])
            if forced is not None:
                return httpx.Response(forced, json={"detail": "forced by test"})
            # Как recommendation_api (app/security.py там): боевая выдача —
            # только service-токен издателя mobile-api.
            scheme, _, token = request.headers.get("Authorization", "").partition(" ")
            try:
                claims = jwt.decode(
                    token, service_secret(), algorithms=["HS256"],
                    audience="recommendation-api",
                    options={"require_exp": True, "require_iat": True,
                             "require_iss": True, "require_aud": True},
                )
            except JWTError:
                return httpx.Response(401, json={"detail": "invalid or expired token"})
            if scheme != "Bearer" or claims.get("type") != "service":
                return httpx.Response(401, json={"detail": "service token required"})
            if claims["iss"] != "mobile-api":
                return httpx.Response(403, json={"detail": "caller is not allowed"})
            upstream_callers.append(claims)
            return httpx.Response(200, json=upstream_payload)
        return httpx.Response(200, json={"status": "ok"})

    transport = httpx.MockTransport(mock_handler)

    from app.clients.recommendation_client import (
        CircuitBreaker,
        RecommendationClient,
    )
    from app.main import create_app
    from httpx import ASGITransport, AsyncClient

    app = create_app()

    # ASGITransport не шлёт lifespan-события — запускаем lifespan явно,
    # иначе app.state (db_engine, redis, settings) не заполнится.
    # Клиент по умолчанию — подготовленный пользователь с customer-токеном
    # демо-IdP; anon — без токена.
    async with app.router.lifespan_context(app), AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
        headers=bearer(make_token(sub=str(user_id))),
    ) as ac, AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
    ) as anon:
        # Lifespan attached state; swap the upstream transport with a mock
        # for hermetic testing — the auth header provider (service token
        # signed in lifespan) stays the real one.
        mock_http = httpx.AsyncClient(transport=transport, base_url="http://up")
        app.state.http_client = mock_http
        app.state.recommendation_client = RecommendationClient(
            "http://up", mock_http, breaker=CircuitBreaker(), max_attempts=1,
            auth_header_provider=app.state.recommendation_client._auth,
        )
        # Disable Kafka producer in this hermetic env.
        app.state.kafka_producer = None
        yield {
            "app": app,
            "client": ac,
            "anon": anon,
            "user_id": user_id,
            "campaign_id": campaign_id,
            "redis_url": redis_url,
            "upstream_callers": upstream_callers,
            "upstream_payload": upstream_payload,
            "upstream_status": upstream_status,
            "pg_dsn": pg_dsn,
        }
        await mock_http.aclose()


# ---------------------------------------------------------------------------
async def test_get_recommendations_strips_internals_and_adds_mobile_fields(primed):
    ac = primed["client"]
    user_id = primed["user_id"]

    resp = await ac.get(f"/v1/mobile/recommendations/{user_id}?top_k=5")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["user_id"] == str(user_id)
    items = body["recommendations"]
    assert len(items) == 1
    item = items[0]

    # Internals are gone.
    assert "model_score" not in item
    assert "top_factors" not in item
    assert "score" not in item

    # Mobile-friendly enrichment.
    assert item["category_name"] == "Продукты"
    assert item["category_icon_url"].endswith("/groceries.png")
    assert item["cashback_rate"] == "5%"
    assert item["expires_at"] is not None
    assert len(item["terms_summary"]) <= 140
    assert item["deeplink"].startswith("cashback://offer/")
    assert item["recommendation_id"] is not None
    assert body["model_version"] == "42"


async def test_respond_accepted_creates_redis_hot_path_key(primed):
    import redis.asyncio as aioredis

    ac = primed["client"]
    user_id = primed["user_id"]

    # Get a recommendation_id from the previous endpoint.
    resp = await ac.get(f"/v1/mobile/recommendations/{user_id}?top_k=5")
    rec = resp.json()["recommendations"][0]
    rec_id = rec["recommendation_id"]

    # Accept it.
    accept = await ac.post(
        f"/v1/mobile/recommendations/{rec_id}/respond",
        json={"action": "ACCEPTED"},
    )
    assert accept.status_code == 200, accept.text
    body = accept.json()
    assert body["action"] == "ACCEPTED"
    assert body["accepted_offer_key"] is not None
    assert body["accepted_offer_key"].startswith(f"accepted_offers:{user_id}:")

    # The Redis key really exists.
    r = aioredis.Redis.from_url(primed["redis_url"], decode_responses=True)
    raw = await r.get(body["accepted_offer_key"])
    assert raw is not None
    payload = json.loads(raw)
    assert payload["recommendation_id"] == rec_id
    ttl = await r.ttl(body["accepted_offer_key"])
    # TTL = expires_at оффера (7 дней, кампания — 14: срок — меньший) − now,
    # без пола в 60 с.
    assert 6 * 86400 < ttl <= 7 * 86400
    await r.aclose()


async def _fresh_rec_id(primed) -> str:
    """Каждый GET сохраняет новую PENDING-рекомендацию."""
    resp = await primed["client"].get(
        f"/v1/mobile/recommendations/{primed['user_id']}?top_k=5",
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["recommendations"][0]["recommendation_id"]


async def _respond(primed, rec_id: str, action: str) -> httpx.Response:
    return await primed["client"].post(
        f"/v1/mobile/recommendations/{rec_id}/respond", json={"action": action},
    )


async def test_respond_is_one_shot_even_after_payout(primed):
    import redis.asyncio as aioredis

    rec_id = await _fresh_rec_id(primed)
    accept = await _respond(primed, rec_id, "ACCEPTED")
    assert accept.status_code == 200, accept.text
    key = accept.json()["accepted_offer_key"]

    r = aioredis.Redis.from_url(primed["redis_url"], decode_responses=True)
    try:
        await r.delete(key)  # listener начислил кэшбэк и удалил ключ

        again = await _respond(primed, rec_id, "ACCEPTED")
        assert again.status_code == 409, again.text
        assert again.json()["detail"] == "recommendation already responded (status=ACCEPTED)"
        assert await r.exists(key) == 0  # повторной выплаты не будет

        decline = await _respond(primed, rec_id, "DECLINED")
        assert decline.status_code == 409, decline.text
    finally:
        await r.aclose()


async def test_respond_to_expired_offer_is_gone(primed):
    import redis.asyncio as aioredis
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    rec_id = uuid.uuid4()
    engine = create_async_engine(os.environ["POSTGRES_DSN"])
    async with engine.begin() as conn:
        await conn.execute(text("""
            INSERT INTO recommendations (recommendation_id, user_id, campaign_id,
                                         mcc_code, model_score, expires_at)
            VALUES (:rid, :uid, :cid, '5812', 0.5, now() - interval '1 minute')
        """), {"rid": rec_id, "uid": primed["user_id"], "cid": primed["campaign_id"]})

    resp = await _respond(primed, str(rec_id), "ACCEPTED")

    assert resp.status_code == 410, resp.text
    async with engine.connect() as conn:
        st = (await conn.execute(text(
            "SELECT response_status::text FROM recommendations WHERE recommendation_id = :rid",
        ), {"rid": rec_id})).scalar_one()
    await engine.dispose()
    assert st == "PENDING"
    r = aioredis.Redis.from_url(primed["redis_url"], decode_responses=True)
    assert await r.exists(f"accepted_offers:{primed['user_id']}:5812") == 0
    await r.aclose()


async def test_concurrent_accepts_exactly_one_wins(primed):
    import asyncio
    from collections import Counter

    rec_id = await _fresh_rec_id(primed)

    responses = await asyncio.gather(
        *[_respond(primed, rec_id, "ACCEPTED") for _ in range(8)],
    )

    assert Counter(x.status_code for x in responses) == Counter({200: 1, 409: 7})


async def test_snoozed_offer_can_be_accepted_once(primed):
    """SNOOZE не терминален (оффер можно принять и до повторного показа),
    но принять его можно ровно один раз. Повторный показ — на настоящих
    миграциях: test_offer_lifecycle.py."""
    rec_id = await _fresh_rec_id(primed)
    assert (await _respond(primed, rec_id, "SNOOZE")).status_code == 200

    accept = await _respond(primed, rec_id, "ACCEPTED")
    assert accept.status_code == 200, accept.text
    assert accept.json()["accepted_offer_key"] is not None

    again = await _respond(primed, rec_id, "ACCEPTED")
    assert again.status_code == 409, again.text
    assert again.json()["detail"] == "recommendation already responded (status=ACCEPTED)"


class _FaultyRedis:
    """Настоящий Redis, но с ответом на запись ключа оффера что-то не так.

    ``lose_reply`` — Redis применил запись, ответ потерян (тайм-аут клиента);
    ``late`` — запись дойдёт до Redis через 0.5 с, когда клиент уже сдался.
    Сбой применяется к записи ключа, чем бы её ни делал код (SETEX или
    Lua-скрипт активации); остальные команды идут в Redis как есть.
    """

    def __init__(self, real: Any, mode: str) -> None:
        self._real = real
        self._mode = mode
        self.late: list[asyncio.Future] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    async def _write(self, send: Any) -> Any:
        if self._mode == "lose_reply":
            await send()
            raise TimeoutError("Timeout reading from redis")

        async def deliver_later() -> Any:
            await asyncio.sleep(0.5)
            return await send()

        self.late.append(asyncio.ensure_future(deliver_later()))
        await asyncio.sleep(3600)

    async def setex(self, key: str, ttl: int, value: str) -> Any:
        return await self._write(lambda: self._real.setex(key, ttl, value))

    async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
        from app.api import mobile

        if script != getattr(mobile, "_ACTIVATE_OFFER_LUA", None):
            return await self._real.eval(script, numkeys, *args)
        return await self._write(lambda: self._real.eval(script, numkeys, *args))


async def _row_status(rec_id: str) -> str:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(os.environ["POSTGRES_DSN"])
    try:
        async with engine.connect() as conn:
            return (await conn.execute(text(
                "SELECT response_status::text FROM recommendations"
                " WHERE recommendation_id = :rid",
            ), {"rid": rec_id})).scalar_one()
    finally:
        await engine.dispose()


async def test_lost_activation_reply_leaves_no_key_and_retry_arms_once(primed):
    import redis.asyncio as aioredis

    app = primed["app"]
    key = f"accepted_offers:{primed['user_id']}:5411"
    r = aioredis.Redis.from_url(primed["redis_url"], decode_responses=True)
    await r.delete(key)
    rec_id = await _fresh_rec_id(primed)

    real = app.state.redis
    app.state.redis = _FaultyRedis(real, "lose_reply")
    try:
        resp = await _respond(primed, rec_id, "ACCEPTED")
    finally:
        app.state.redis = real

    try:
        assert resp.status_code == 503, resp.text
        assert await _row_status(rec_id) == "PENDING"
        # Запись применилась, но откат её снял: покупке платить не за что.
        assert await r.exists(key) == 0

        retry = await _respond(primed, rec_id, "ACCEPTED")
        assert retry.status_code == 200, retry.text
        assert await _row_status(rec_id) == "ACCEPTED"
        assert json.loads(await r.get(key))["recommendation_id"] == rec_id
    finally:
        await r.aclose()


async def test_late_activation_write_is_fenced(primed, monkeypatch):
    import redis.asyncio as aioredis
    from app.api import mobile

    monkeypatch.setattr(mobile, "_REDIS_OP_TIMEOUT_S", 0.2, raising=False)
    app = primed["app"]
    key = f"accepted_offers:{primed['user_id']}:5411"
    r = aioredis.Redis.from_url(primed["redis_url"], decode_responses=True)
    await r.delete(key)
    rec_id = await _fresh_rec_id(primed)

    faulty = _FaultyRedis(app.state.redis, "late")
    real, app.state.redis = app.state.redis, faulty
    try:
        # Ожидание Redis внутри транзакции ограничено — запрос не висит.
        resp = await asyncio.wait_for(_respond(primed, rec_id, "ACCEPTED"), timeout=10)
    finally:
        app.state.redis = real

    try:
        assert resp.status_code == 503, resp.text
        assert await _row_status(rec_id) == "PENDING"
        [late] = faulty.late
        await late  # запись дошла до Redis уже после аннулирования…
        assert await r.exists(key) == 0  # …и ключ не создала
    finally:
        await r.aclose()


async def test_activation_scripts_on_real_redis(primed):
    """Семантика Lua-скриптов активации на настоящем Redis."""
    import redis.asyncio as aioredis
    from app.api import mobile

    r = aioredis.Redis.from_url(primed["redis_url"], decode_responses=True)
    key = f"accepted_offers:{uuid.uuid4()}:5411"
    fence = f"accepted_offers_void:{uuid.uuid4().hex}"
    other_fence = f"accepted_offers_void:{uuid.uuid4().hex}"
    try:
        assert await r.eval(mobile._ACTIVATE_OFFER_LUA, 2, key, fence, "mine", 100) == 1
        assert await r.get(key) == "mine"
        assert 0 < await r.ttl(key) <= 100

        # Аннулирование чужой попытки не трогает ключ (compare-and-delete).
        assert await r.eval(mobile._VOID_ACTIVATION_LUA, 2, key, other_fence, "theirs", 60) == 0
        assert await r.get(key) == "mine"
        assert 0 < await r.ttl(other_fence) <= 60

        # Своё аннулирование снимает ключ, а запоздавшая запись упирается в fence.
        assert await r.eval(mobile._VOID_ACTIVATION_LUA, 2, key, fence, "mine", 60) == 1
        assert await r.exists(key) == 0
        assert await r.eval(mobile._ACTIVATE_OFFER_LUA, 2, key, fence, "mine", 100) == 0
        assert await r.exists(key) == 0
    finally:
        await r.delete(key, fence, other_fence)
        await r.aclose()


async def test_respond_snooze_returns_run_at(primed):
    ac = primed["client"]
    user_id = primed["user_id"]
    resp = await ac.get(f"/v1/mobile/recommendations/{user_id}?top_k=5")
    rec_id = resp.json()["recommendations"][0]["recommendation_id"]

    accept = await ac.post(
        f"/v1/mobile/recommendations/{rec_id}/respond",
        json={"action": "SNOOZE"},
    )
    assert accept.status_code == 200
    body = accept.json()
    assert body["action"] == "SNOOZE"
    assert body["snooze_until"] is not None


async def test_balance_endpoint_aggregates_accruals(primed):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    user_id = primed["user_id"]
    campaign_id = primed["campaign_id"]

    engine = create_async_engine(os.environ["POSTGRES_DSN"])
    async with engine.begin() as conn:
        # Two PENDING + one PAID accrual.
        for amount, status in [(10, "PENDING"), (15, "PENDING"), (25, "PAID")]:
            await conn.execute(text("""
                INSERT INTO cashback_accruals
                  (accrual_id, user_id, campaign_id, transaction_id,
                   mcc_code, transaction_amount, cashback_amount, status)
                VALUES
                  (gen_random_uuid(), :uid, :cid, :tid,
                   '5411', 100, :amt, :st)
            """), {"uid": user_id, "cid": campaign_id,
                   "tid": f"tx-{amount}", "amt": amount, "st": status})
    await engine.dispose()

    ac = primed["client"]
    resp = await ac.get(f"/v1/mobile/cashback/balance/{user_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert float(body["pending_amount"]) == 25.0
    assert float(body["paid_amount"]) == 25.0
    assert float(body["available_amount"]) == 25.0


async def test_history_endpoint_returns_recent_accruals(primed):
    user_id = primed["user_id"]
    ac = primed["client"]
    resp = await ac.get(f"/v1/mobile/cashback/history/{user_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert "items" in body
    assert all("category_name" in item for item in body["items"])


# ---------------------------------------------------------------------------
# B12: аутентификация клиента и владение данными — на реальных Postgres/Redis
# ---------------------------------------------------------------------------
async def test_upstream_is_called_with_mobile_api_service_token(primed):
    primed["upstream_callers"].clear()

    rec_id = await _fresh_rec_id(primed)

    assert rec_id is not None
    [claims] = primed["upstream_callers"]
    assert claims["iss"] == claims["sub"] == "mobile-api"
    assert claims["aud"] == "recommendation-api"
    assert claims["type"] == "service"


async def _recommendation_count(user_id: uuid.UUID) -> int:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(os.environ["POSTGRES_DSN"])
    try:
        async with engine.connect() as conn:
            return (await conn.execute(text(
                "SELECT count(*) FROM recommendations WHERE user_id = :uid",
            ), {"uid": user_id})).scalar_one()
    finally:
        await engine.dispose()


@pytest.mark.parametrize("path", [
    "/v1/mobile/recommendations/{uid}?top_k=5",
    "/v1/mobile/cashback/history/{uid}",
    "/v1/mobile/cashback/balance/{uid}",
])
async def test_request_without_token_is_401(primed, path):
    before = await _recommendation_count(primed["user_id"])

    resp = await primed["anon"].get(path.format(uid=primed["user_id"]))

    assert resp.status_code == 401, resp.text
    assert resp.headers["www-authenticate"] == "Bearer"
    assert await _recommendation_count(primed["user_id"]) == before


@pytest.mark.parametrize("token", [
    # подпись чужим ключом (service-токен для rec_api) и пустым ключом
    lambda uid: make_token(sub=str(uid), secret=service_secret()),
    lambda uid: make_token(sub=str(uid), secret=""),
    # просроченный и выпущенный не демо-IdP
    lambda uid: make_token(sub=str(uid), ttl=-1),
    lambda uid: make_token(sub=str(uid), iss="evil-idp"),
], ids=["service-secret", "empty-key", "expired", "foreign-issuer"])
async def test_forged_or_expired_customer_token_is_401(primed, token):
    resp = await primed["anon"].get(
        f"/v1/mobile/cashback/balance/{primed['user_id']}",
        headers=bearer(token(primed["user_id"])),
    )

    assert resp.status_code == 401, resp.text


@pytest.mark.parametrize("path", [
    "/v1/mobile/recommendations/{uid}?top_k=5",
    "/v1/mobile/cashback/history/{uid}",
    "/v1/mobile/cashback/balance/{uid}",
])
async def test_another_users_id_is_403(primed, path):
    """Свой валидный токен, но {user_id} — подготовленного пользователя."""
    intruder = uuid.uuid4()
    primed["upstream_callers"].clear()
    before = await _recommendation_count(primed["user_id"])

    resp = await primed["anon"].get(
        path.format(uid=primed["user_id"]),
        headers=bearer(make_token(sub=str(intruder))),
    )

    assert resp.status_code == 403, resp.text
    assert resp.json() == {"detail": "forbidden"}
    assert primed["upstream_callers"] == []
    assert await _recommendation_count(primed["user_id"]) == before


@pytest.mark.parametrize("action", ["ACCEPTED", "DECLINED", "SNOOZE"])
async def test_responding_to_another_users_recommendation_is_404(primed, action):
    import redis.asyncio as aioredis

    key = f"accepted_offers:{primed['user_id']}:5411"
    r = aioredis.Redis.from_url(primed["redis_url"], decode_responses=True)
    await r.delete(key)
    rec_id = await _fresh_rec_id(primed)  # оффер подготовленного пользователя
    intruder = bearer(make_token(sub=str(uuid.uuid4())))

    resp = await primed["anon"].post(
        f"/v1/mobile/recommendations/{rec_id}/respond",
        json={"action": action}, headers=intruder,
    )
    unknown = await primed["anon"].post(
        f"/v1/mobile/recommendations/{uuid.uuid4()}/respond",
        json={"action": action}, headers=intruder,
    )

    try:
        assert resp.status_code == 404, resp.text
        assert (resp.status_code, resp.content) == (unknown.status_code, unknown.content)
        assert await _row_status(rec_id) == "PENDING"
        assert await r.exists(key) == 0

        # Владелец по-прежнему может ответить.
        own = await _respond(primed, rec_id, "ACCEPTED")
        assert own.status_code == 200, own.text
        assert own.json()["accepted_offer_key"] == key
    finally:
        await r.delete(key)
        await r.aclose()


async def test_foreign_accruals_are_not_counted_in_own_balance(primed):
    """Начисления другого клиента не видны в своём балансе и истории."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    other = uuid.uuid4()
    own_before = (await primed["client"].get(
        f"/v1/mobile/cashback/balance/{primed['user_id']}")).json()

    engine = create_async_engine(os.environ["POSTGRES_DSN"])
    async with engine.begin() as conn:
        await conn.execute(text("""
            INSERT INTO cashback_accruals
              (accrual_id, user_id, campaign_id, transaction_id,
               mcc_code, transaction_amount, cashback_amount, status)
            VALUES (gen_random_uuid(), :uid, :cid, 'tx-foreign', '5411', 100, 999, 'PAID')
        """), {"uid": other, "cid": primed["campaign_id"]})
    await engine.dispose()

    own = await primed["client"].get(f"/v1/mobile/cashback/balance/{primed['user_id']}")
    history = await primed["client"].get(f"/v1/mobile/cashback/history/{primed['user_id']}")
    theirs = await primed["anon"].get(
        f"/v1/mobile/cashback/balance/{other}",
        headers=bearer(make_token(sub=str(other))),
    )

    assert own.json() == own_before
    assert all(item["transaction_id"] != "tx-foreign" for item in history.json()["items"])
    assert theirs.status_code == 200, theirs.text
    assert float(theirs.json()["paid_amount"]) == 999.0


# ── B29: одна строка на показ ────────────────────────────────────────────────
async def _rows(primed, sql: str, **params):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(primed["pg_dsn"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return result.all() if result.returns_rows else None
    finally:
        await engine.dispose()


async def test_row_written_by_recommendation_api_is_reused(primed, monkeypatch):
    """Апстрим (как recommendation_api) записал строку показа с версией модели
    и вернул её id: mobile не пишет вторую, отклик меняет именно её."""
    rid = uuid.uuid4()
    expires = datetime.now(UTC) + timedelta(days=3)
    await _rows(primed, """
        INSERT INTO recommendations (recommendation_id, user_id, campaign_id, mcc_code,
                                     model_score, expires_at, model_version, channel)
        VALUES (:rid, :uid, :cid, '5411', 0.83, :exp, '42', 'IN_APP')""",
                rid=rid, uid=primed["user_id"], cid=primed["campaign_id"], exp=expires)
    item = dict(primed["upstream_payload"]["recommendations"][0],
                recommendation_id=str(rid), expires_at=expires.isoformat())
    monkeypatch.setitem(primed["upstream_payload"], "recommendations", [item])
    (before,), = await _rows(primed, "SELECT count(*) FROM recommendations")

    resp = await primed["client"].get(f"/v1/mobile/recommendations/{primed['user_id']}")
    assert resp.status_code == 200, resp.text
    (got,) = resp.json()["recommendations"]
    assert got["recommendation_id"] == str(rid)
    assert datetime.fromisoformat(got["expires_at"]) == expires     # срок оффера
    assert await _rows(primed, "SELECT count(*) FROM recommendations") == [(before,)]

    answer = await primed["client"].post(f"/v1/mobile/recommendations/{rid}/respond",
                                         json={"action": "DECLINED", "channel": "PUSH"})
    assert answer.status_code == 200, answer.text
    assert await _rows(primed, "SELECT response_status::text, model_version, channel::text "
                               "FROM recommendations WHERE recommendation_id = :rid",
                       rid=rid) == [("DECLINED", "42", "IN_APP")]


async def test_mobile_writes_the_row_only_when_upstream_did_not(primed):
    """Апстрим без recommendation_id (старый rec_api / сбой записи там):
    ровно одна строка — с версией модели и каналом показа."""
    (before,), = await _rows(primed, "SELECT count(*) FROM recommendations")
    resp = await primed["client"].get(f"/v1/mobile/recommendations/{primed['user_id']}")
    (got,) = resp.json()["recommendations"]
    assert await _rows(primed, "SELECT count(*) FROM recommendations") == [(before + 1,)]
    assert await _rows(primed, "SELECT model_version, channel::text FROM recommendations "
                               "WHERE recommendation_id = :rid",
                       rid=uuid.UUID(got["recommendation_id"])) == [("42", "IN_APP")]


async def test_respond_sets_channel_only_on_rows_without_one(primed):
    """Строки до этапа D (канал не записан при показе) получают канал отклика."""
    rid = uuid.uuid4()
    await _rows(primed, """
        INSERT INTO recommendations (recommendation_id, user_id, campaign_id, mcc_code,
                                     model_score, expires_at)
        VALUES (:rid, :uid, :cid, '5411', 0.5, now() + interval '1 day')""",
                rid=rid, uid=primed["user_id"], cid=primed["campaign_id"])
    answer = await primed["client"].post(f"/v1/mobile/recommendations/{rid}/respond",
                                         json={"action": "DECLINED", "channel": "PUSH"})
    assert answer.status_code == 200, answer.text
    assert await _rows(primed, "SELECT channel::text FROM recommendations "
                               "WHERE recommendation_id = :rid", rid=rid) == [("PUSH",)]


async def test_upstream_4xx_for_some_clients_does_not_open_breaker(primed):
    """B30: 404 апстрима (старый recommendation_api — клиент без признаков)
    раньше повторялся и считался отказом: пять таких клиентов открывали
    breaker, и 30 с все остальные получали 503. Теперь 4xx — ошибка только
    этого запроса (502), breaker закрыт, другие клиенты обслуживаются."""
    app = primed["app"]
    newcomers = [str(uuid.uuid4()) for _ in range(8)]
    for uid in newcomers:
        primed["upstream_status"][uid] = 404
    for uid in newcomers:
        resp = await primed["client"].get(
            f"/v1/mobile/recommendations/{uid}", headers=bearer(make_token(sub=uid)))
        assert resp.status_code == 502, resp.text
        assert resp.json()["detail"] == "recommendation service rejected the request"
    assert app.state.recommendation_client.breaker.state == "closed"

    ok = await primed["client"].get(f"/v1/mobile/recommendations/{primed['user_id']}")
    assert ok.status_code == 200, ok.text

    # 5xx по-прежнему отказ сервиса: после порога breaker открыт → 503.
    breaker = app.state.recommendation_client.breaker
    try:
        for uid in newcomers:
            primed["upstream_status"][uid] = 500
        for uid in newcomers[:5]:
            await primed["client"].get(
                f"/v1/mobile/recommendations/{uid}", headers=bearer(make_token(sub=uid)))
        assert breaker.state == "open"
        resp = await primed["client"].get(f"/v1/mobile/recommendations/{primed['user_id']}")
        assert resp.status_code == 503
    finally:   # фикстура общая для модуля — вернуть breaker и апстрим как были
        primed["upstream_status"].clear()
        await breaker.record_success()
