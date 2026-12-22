"""Integration: каждый SQL аналитики на настоящем Postgres (этап D).

Unit-тесты подменяют сессию и поэтому пропустили B9: SQLAlchemy ``text()``
не видел bind-параметр перед ``::`` (``:campaign_id::uuid``), а asyncpg
отвергал ``int || text`` — daily-trend, channels и cohort-retention
стабильно отвечали 500. Здесь — схема alembic head, настоящее приложение
через ASGI (``stack`` из conftest.py) и данные прямыми INSERT'ами.
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tests.integration.test_money_integrity import _campaign, _sql, _user

pytestmark = pytest.mark.integration

ENDPOINTS = ("funnel", "kpis", "segment-matrix", "daily-trend", "channels")


def _now() -> datetime:
    return datetime.now(UTC)


async def _rec(engine, uid, cid, *, status="PENDING", channel=None,
               generated_at=None, responded_at=None, mcc="5411") -> uuid.UUID:
    rid = uuid.uuid4()
    generated_at = generated_at or _now() - timedelta(hours=2)
    if responded_at is None and status not in ("PENDING", "EXPIRED"):
        responded_at = generated_at + timedelta(minutes=5)
    await _sql(engine, """
        INSERT INTO recommendations (recommendation_id, user_id, campaign_id, mcc_code,
                                     model_score, response_status, channel,
                                     generated_at, responded_at, expires_at)
        VALUES (:rid, :uid, :cid, :mcc, 0.7,
                CAST(:st AS recommendation_response_status),
                CAST(:ch AS delivery_channel), :gen, :resp, :exp)""",
               rid=rid, uid=uid, cid=cid, mcc=mcc, st=status, ch=channel,
               gen=generated_at, resp=responded_at, exp=generated_at + timedelta(days=7))
    return rid


# ── B9: ни один фильтр не ломает SQL ─────────────────────────────────────────
@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("by_campaign", [False, True])
@pytest.mark.parametrize("segment", [None, "premium"])
async def test_every_filter_combination_answers_200(stack, endpoint, by_campaign,
                                                    segment):
    cid = await _campaign(stack.engine, segs=(9, 5))
    uid = await _user(stack.engine, segment=9)
    await _rec(stack.engine, uid, cid, status="ACCEPTED", channel="PUSH")
    params: dict = {"period": 30}
    if by_campaign:
        params["campaign_id"] = str(cid)
    if segment:
        params["segment_id"] = segment
    r = await stack.client.get(f"/analytics/{endpoint}", params=params)
    assert r.status_code == 200, r.text


async def test_daily_trend_applies_campaign_and_segment_filters(stack):
    a = await _campaign(stack.engine, segs=(9, 5))
    b = await _campaign(stack.engine, segs=(9, 5))
    premium = await _user(stack.engine, segment=9)
    mass = await _user(stack.engine, segment=5)
    day = _now().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    for uid, cid in ((premium, a), (premium, b), (mass, a)):
        await _rec(stack.engine, uid, cid, status="ACCEPTED",
                   generated_at=day - timedelta(hours=1), responded_at=day)
    # Не принято — не точка тренда.
    await _rec(stack.engine, mass, a, status="DECLINED",
               generated_at=day - timedelta(hours=1), responded_at=day)

    async def points(**params):
        r = await stack.client.get("/analytics/daily-trend", params=params)
        assert r.status_code == 200, r.text
        return sorted((p["segment_bucket"], p["accepted"]) for p in r.json()["points"])

    assert await points() == [("mass", 1), ("premium", 2)]
    assert await points(campaign_id=str(a)) == [("mass", 1), ("premium", 1)]
    assert await points(segment_id="premium") == [("premium", 2)]
    assert await points(campaign_id=str(b), segment_id="mass") == []


async def test_channels_apply_campaign_and_segment_filters(stack):
    a = await _campaign(stack.engine, segs=(9, 5))
    b = await _campaign(stack.engine, segs=(9, 5))
    premium = await _user(stack.engine, segment=9)
    mass = await _user(stack.engine, segment=5)
    await _rec(stack.engine, premium, a, status="ACCEPTED", channel="PUSH")
    await _rec(stack.engine, mass, a, status="DECLINED", channel="PUSH")
    await _rec(stack.engine, mass, b, status="ACCEPTED", channel="EMAIL")

    async def channels(**params):
        r = await stack.client.get("/analytics/channels", params=params)
        assert r.status_code == 200, r.text
        return {c["channel"]: (c["sent"], c["converted"]) for c in r.json()}

    assert await channels() == {"PUSH": (2, 1), "EMAIL": (1, 1)}
    assert await channels(campaign_id=str(a)) == {"PUSH": (2, 1)}
    assert await channels(segment_id="mass") == {"PUSH": (1, 0), "EMAIL": (1, 1)}
    assert await channels(campaign_id=str(b), segment_id="premium") == {}


async def test_cohort_retention_counts_active_users_per_month(stack):
    cid = await _campaign(stack.engine)
    users = [await _user(stack.engine) for _ in range(4)]
    cohort = datetime(2025, 3, 1, tzinfo=UTC)
    for uid in users:
        await _sql(stack.engine, "UPDATE users SET created_at = :at WHERE user_id = :uid",
                   at=cohort + timedelta(days=3), uid=uid)
    # Месяц 0 — все четверо, месяц 2 — двое; апрель (месяц 1) пуст.
    for i, uid in enumerate(users):
        months = [0] + ([2] if i < 2 else [])
        for m in months:
            await _sql(stack.engine, """
                INSERT INTO cashback_accruals (user_id, campaign_id, transaction_id,
                                               mcc_code, transaction_amount,
                                               cashback_amount, accrued_at)
                VALUES (:uid, :cid, :tx, '5411', 1000, 50,
                        CAST(:base AS timestamptz) + make_interval(months => :m, days => 10))""",
                       uid=uid, cid=cid, tx=f"tx-{uuid.uuid4().hex}", base=cohort, m=m)

    r = await stack.client.get("/analytics/cohort-retention",
                               params={"cohort_month": "2025-03", "periods": 6})
    assert r.status_code == 200, r.text
    assert [(c["period"], c["active_users"], c["retention"]) for c in r.json()] == [
        (0, 4, 1.0), (2, 2, 0.5)]

    # Окно ``periods`` отсекает более поздние месяцы.
    r = await stack.client.get("/analytics/cohort-retention",
                               params={"cohort_month": "2025-03", "periods": 2})
    assert r.status_code == 200, r.text
    assert [c["period"] for c in r.json()] == [0]
