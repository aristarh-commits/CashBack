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


async def _rec(
    engine,
    uid,
    cid,
    *,
    status="PENDING",
    channel=None,
    generated_at=None,
    responded_at=None,
    mcc="5411",
) -> uuid.UUID:
    rid = uuid.uuid4()
    generated_at = generated_at or _now() - timedelta(hours=2)
    if responded_at is None and status not in ("PENDING", "EXPIRED"):
        responded_at = generated_at + timedelta(minutes=5)
    await _sql(
        engine,
        """
        INSERT INTO recommendations (recommendation_id, user_id, campaign_id, mcc_code,
                                     model_score, response_status, channel,
                                     generated_at, responded_at, expires_at)
        VALUES (:rid, :uid, :cid, :mcc, 0.7,
                CAST(:st AS recommendation_response_status),
                CAST(:ch AS delivery_channel), :gen, :resp, :exp)""",
        rid=rid,
        uid=uid,
        cid=cid,
        mcc=mcc,
        st=status,
        ch=channel,
        gen=generated_at,
        resp=responded_at,
        exp=generated_at + timedelta(days=7),
    )
    return rid


# ── B9: ни один фильтр не ломает SQL ─────────────────────────────────────────
@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("by_campaign", [False, True])
@pytest.mark.parametrize("segment", [None, "premium"])
async def test_every_filter_combination_answers_200(stack, endpoint, by_campaign, segment):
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
        await _rec(
            stack.engine,
            uid,
            cid,
            status="ACCEPTED",
            generated_at=day - timedelta(hours=1),
            responded_at=day,
        )
    # Не принято — не точка тренда.
    await _rec(
        stack.engine,
        mass,
        a,
        status="DECLINED",
        generated_at=day - timedelta(hours=1),
        responded_at=day,
    )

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
        await _sql(
            stack.engine,
            "UPDATE users SET created_at = :at WHERE user_id = :uid",
            at=cohort + timedelta(days=3),
            uid=uid,
        )
    # Месяц 0 — все четверо, месяц 2 — двое; апрель (месяц 1) пуст.
    for i, uid in enumerate(users):
        months = [0] + ([2] if i < 2 else [])
        for m in months:
            await _sql(
                stack.engine,
                """
                INSERT INTO cashback_accruals (user_id, campaign_id, transaction_id,
                                               mcc_code, transaction_amount,
                                               cashback_amount, accrued_at)
                VALUES (:uid, :cid, :tx, '5411', 1000, 50,
                        CAST(:base AS timestamptz) + make_interval(months => :m, days => 10))""",
                uid=uid,
                cid=cid,
                tx=f"tx-{uuid.uuid4().hex}",
                base=cohort,
                m=m,
            )

    r = await stack.client.get(
        "/analytics/cohort-retention", params={"cohort_month": "2025-03", "periods": 6}
    )
    assert r.status_code == 200, r.text
    assert [(c["period"], c["active_users"], c["retention"]) for c in r.json()] == [
        (0, 4, 1.0),
        (2, 2, 0.5),
    ]

    # Окно ``periods`` отсекает более поздние месяцы.
    r = await stack.client.get(
        "/analytics/cohort-retention", params={"cohort_month": "2025-03", "periods": 2}
    )
    assert r.status_code == 200, r.text
    assert [c["period"] for c in r.json()] == [0]


async def _accrue(engine, uid, cid, rid=None, *, status="PENDING", at=None) -> None:
    """Начисление; ``rid`` — оплаченное предложение (None — без оффера, до этапа C)."""
    await _sql(
        engine,
        """
        INSERT INTO cashback_accruals (user_id, campaign_id, recommendation_id,
                                       transaction_id, mcc_code, transaction_amount,
                                       cashback_amount, status, accrued_at)
        VALUES (:uid, :cid, :rid, :tx, '5411', 1000, 50,
                CAST(:st AS accrual_status), COALESCE(:at, now()))""",
        uid=uid,
        cid=cid,
        rid=rid,
        tx=f"tx-{uuid.uuid4().hex}",
        st=status,
        at=at,
    )


async def _funnel(stack, **params) -> dict[str, tuple[int, float, bool]]:
    r = await stack.client.get("/analytics/funnel", params={"period": 30, **params})
    assert r.status_code == 200, r.text
    return {s["name"]: (s["count"], s["drop_off_pct"], s["pending"]) for s in r.json()["steps"]}


# ── B33: воронка — клиенты на каждом шаге, шаги вложены ──────────────────────
async def test_funnel_counts_distinct_clients_and_steps_are_nested(stack):
    e = stack.engine
    cid = await _campaign(e, segs=(5,))
    a, b, c, d, f = [await _user(e, segment=5) for _ in range(5)]
    await _user(e, segment=9)  # вне аудитории кампании
    # a: три предложения — принял (начисление), отклонил, истекло.
    rid = await _rec(e, a, cid, status="ACCEPTED")
    await _accrue(e, a, cid, rid)
    await _rec(e, a, cid, status="DECLINED")
    await _rec(e, a, cid, status="EXPIRED")
    # b: два истёкших — получил, но не открывал; начисление без оффера — не шаг.
    await _rec(e, b, cid, status="EXPIRED")
    await _rec(e, b, cid, status="EXPIRED")
    await _accrue(e, b, cid)
    # c: принял, начисление выплачено; d: отложил; f: ещё не ответил.
    rid = await _rec(e, c, cid, status="ACCEPTED")
    await _accrue(e, c, cid, rid, status="PAID")
    await _rec(e, d, cid, status="SNOOZE")
    await _rec(e, f, cid, status="PENDING")
    # Вне периода — не считается.
    await _rec(e, d, cid, status="ACCEPTED", generated_at=_now() - timedelta(days=40))

    steps = await _funnel(stack, campaign_id=str(cid))
    assert {k: v[0] for k, v in steps.items()} == {
        "target_audience": 5,
        "received": 5,
        "opened": 3,
        "accepted": 2,
        "transacted": 2,
        "cashback_paid": 1,
    }
    assert [v[1] for v in steps.values()] == [0.0, 0.0, 40.0, 33.33, 0.0, 50.0]
    assert not any(v[2] for v in steps.values())

    # Сегмент-фильтр вне аудитории — пусто на всех шагах.
    assert {
        v[0] for v in (await _funnel(stack, campaign_id=str(cid), segment_id="premium")).values()
    } == {0}


async def test_funnel_paid_stage_is_pending_while_nothing_settled(stack):
    e = stack.engine
    cid = await _campaign(e, segs=(5,))
    uid = await _user(e, segment=5)
    rid = await _rec(e, uid, cid, status="ACCEPTED")
    await _accrue(e, uid, cid, rid)  # PENDING: ещё не выплачено
    steps = await _funnel(stack, campaign_id=str(cid))
    assert steps["transacted"] == (1, 0.0, False)
    assert steps["cashback_paid"] == (0, 100.0, True)


async def test_funnel_campaign_without_target_segments_targets_everyone(stack):
    e = stack.engine
    cid = await _campaign(e, segs=())
    for seg in (1, 5, 9):
        await _user(e, segment=seg)
    steps = await _funnel(stack, campaign_id=str(cid))
    assert steps["target_audience"][0] == 3
    steps = await _funnel(stack, campaign_id=str(cid), segment_id="premium")
    assert steps["target_audience"][0] == 1
    steps = await _funnel(stack, campaign_id=str(uuid.uuid4()))
    assert steps["target_audience"][0] == 0


# ── B33: каналы — EXPIRED не «открыто» ───────────────────────────────────────
async def test_channels_expired_is_not_opened(stack):
    e = stack.engine
    cid = await _campaign(e)
    uid = await _user(e)
    for status in ("ACCEPTED", "DECLINED", "SNOOZE", "EXPIRED", "EXPIRED", "PENDING"):
        await _rec(e, uid, cid, status=status, channel="PUSH")
    r = await stack.client.get("/analytics/channels", params={"period": 30})
    assert r.status_code == 200, r.text
    assert [
        (c["channel"], c["sent"], c["opened"], c["converted"], c["pending"]) for c in r.json()
    ] == [("PUSH", 6, 3, 1, False)]


# ── B33: KPI ─────────────────────────────────────────────────────────────────
async def _kpis(stack, **params) -> dict:
    r = await stack.client.get("/analytics/kpis", params={"period": 30, **params})
    assert r.status_code == 200, r.text
    return r.json()


async def test_kpis_has_data_with_responses_but_no_spend(stack):
    e = stack.engine
    cid = await _campaign(e, segs=(5,))
    uid = await _user(e, segment=5)
    await _rec(e, uid, cid, status="ACCEPTED")
    await _rec(e, uid, cid, status="DECLINED")
    k = await _kpis(stack)
    assert (k["campaigns_count"], k["reach"], k["avg_ctr"], float(k["spent"])) == (1, 1, 0.5, 0.0)
    assert k["has_data"] is True


async def test_kpis_without_active_campaigns_do_not_count_history(stack):
    e = stack.engine
    done = await _campaign(e, status="COMPLETED", segs=(5,), spent="50")
    uid = await _user(e, segment=5)
    rid = await _rec(e, uid, done, status="ACCEPTED")
    await _accrue(e, uid, done, rid)
    k = await _kpis(stack)
    assert (k["campaigns_count"], k["reach"], k["avg_ctr"], float(k["spent"]), k["has_data"]) == (
        0,
        0,
        0.0,
        0.0,
        False,
    )
    # Конкретная кампания — по-прежнему по ней самой.
    k = await _kpis(stack, campaign_id=str(done))
    assert (k["campaigns_count"], k["avg_ctr"], float(k["spent"])) == (1, 1.0, 50.0)


async def test_kpis_reach_of_untargeted_campaign_is_everyone(stack):
    e = stack.engine
    await _campaign(e, segs=(9,))
    await _campaign(e, segs=())  # всем клиентам
    for seg in (1, 5, 9):
        await _user(e, segment=seg)
    assert (await _kpis(stack))["reach"] == 3
    assert (await _kpis(stack, segment_id="mass"))["reach"] == 1


# ── B33: когорты дальше 12 месяцев ───────────────────────────────────────────
async def test_cohort_retention_past_twelve_months(stack):
    e = stack.engine
    cid = await _campaign(e)
    uid = await _user(e)
    cohort = datetime(2024, 1, 1, tzinfo=UTC)
    await _sql(
        e,
        "UPDATE users SET created_at = :at WHERE user_id = :uid",
        at=cohort + timedelta(days=2),
        uid=uid,
    )
    for months in (0, 12, 13):
        await _sql(
            e,
            """
            INSERT INTO cashback_accruals (user_id, campaign_id, transaction_id, mcc_code,
                                           transaction_amount, cashback_amount, accrued_at)
            VALUES (:uid, :cid, :tx, '5411', 1000, 50,
                    CAST(:base AS timestamptz) + make_interval(months => :m, days => 5))""",
            uid=uid,
            cid=cid,
            tx=f"tx-{uuid.uuid4().hex}",
            base=cohort,
            m=months,
        )
    r = await stack.client.get(
        "/analytics/cohort-retention", params={"cohort_month": "2024-01", "periods": 14}
    )
    assert r.status_code == 200, r.text
    # Раньше месяцы 12 и 13 сворачивались в 0 и 1.
    assert [(c["period"], c["active_users"]) for c in r.json()] == [(0, 1), (12, 1), (13, 1)]


# ── B33: top-campaigns — conversion_rate ≠ ctr ───────────────────────────────
async def test_top_campaigns_conversion_rate_is_paid_share_of_accepted(stack):
    e = stack.engine
    x = await _campaign(e)
    y = await _campaign(e)
    uid = await _user(e)
    # x: 4 показа, 2 принято, оплачено одно; начисление без оффера не в счёт.
    rid = await _rec(e, uid, x, status="ACCEPTED")
    await _accrue(e, uid, x, rid)
    await _rec(e, uid, x, status="ACCEPTED")
    await _rec(e, uid, x, status="DECLINED")
    await _rec(e, uid, x, status="EXPIRED")
    await _accrue(e, uid, x)
    # y: 4 показа, 1 принято и оплачено.
    rid = await _rec(e, uid, y, status="ACCEPTED")
    await _accrue(e, uid, y, rid)
    for _ in range(3):
        await _rec(e, uid, y, status="DECLINED")

    async def top(metric):
        r = await stack.client.get(
            "/analytics/top-campaigns", params={"metric": metric, "limit": 5}
        )
        assert r.status_code == 200, r.text
        return {i["campaign_id"]: i["metric"] for i in r.json()}

    assert await top("ctr") == {str(x): 0.5, str(y): 0.25}
    assert await top("conversion_rate") == {str(x): 0.5, str(y): 1.0}


# ── B11: тренды KPI при малой базе — null, а не ▲1286 % ──────────────────────
async def test_kpi_trends_need_a_base_in_both_periods(stack):
    e = stack.engine
    cid = await _campaign(e, segs=(5,))
    uid = await _user(e, segment=5)
    prev = _now() - timedelta(days=45)  # предыдущий 30-дневный период
    for i in range(40):  # текущий: 40 показов, 20 принято
        await _rec(e, uid, cid, status="ACCEPTED" if i % 2 else "DECLINED")
    for _ in range(5):  # прошлый: 5 показов
        await _rec(e, uid, cid, status="ACCEPTED", generated_at=prev)
    k = await _kpis(stack)
    assert k["trends"] == {"reach": None, "spent": None, "ctr": None}

    for i in range(30):  # прошлый: 35 показов, 10 принято
        await _rec(e, uid, cid, status="ACCEPTED" if i < 5 else "DECLINED", generated_at=prev)
    k = await _kpis(stack)
    assert k["trends"]["reach"] == round((40 - 35) / 35 * 100, 1)
    assert k["trends"]["ctr"] == round((0.5 - 10 / 35) / (10 / 35) * 100, 1)
    assert k["trends"]["spent"] is None  # начислений нет ни в одном


# ── B50: настоящие цифры вместо мок-подстановок UI ───────────────────────────
async def test_kpis_accrued_respects_period_and_segment(stack):
    e = stack.engine
    cid = await _campaign(e, segs=(5, 9))
    mass = await _user(e, segment=5)
    premium = await _user(e, segment=9)
    await _accrue(e, mass, cid)  # 50 сейчас
    await _accrue(e, premium, cid)  # 50 сейчас
    await _accrue(e, premium, cid, at=_now() - timedelta(days=40))  # вне 30 дн.
    assert float((await _kpis(stack))["accrued"]) == 100.0
    assert float((await _kpis(stack, segment_id="premium"))["accrued"]) == 50.0
    assert float((await _kpis(stack, period=90))["accrued"]) == 150.0


async def test_segment_matrix_counts_converted_offers(stack):
    e = stack.engine
    cid = await _campaign(e, segs=(5,))
    uid = await _user(e, segment=5)
    rid = await _rec(e, uid, cid, status="ACCEPTED")
    await _accrue(e, uid, cid, rid)
    await _rec(e, uid, cid, status="ACCEPTED")
    await _rec(e, uid, cid, status="DECLINED")
    await _rec(e, uid, cid, status="DECLINED")
    r = await stack.client.get("/analytics/segment-matrix", params={"period": 30})
    assert r.status_code == 200, r.text
    assert [
        (c["segment_id"], c["mcc_code"], c["impressions"], c["accepted"], c["ctr"], c["converted"])
        for c in r.json()
    ] == [(5, "5411", 4, 2, 0.5, 1)]


# ── B52: онлайн-CTR модели — EXPIRED не отклик ───────────────────────────────
async def test_online_ctr_does_not_count_expired_as_responded(stack):
    from app import scheduling

    e = stack.engine
    cid = await _campaign(e)
    uid = await _user(e)
    version = f"it-{uuid.uuid4().hex[:8]}"
    for status in ("ACCEPTED", "DECLINED", "EXPIRED", "EXPIRED", "PENDING"):
        rid = await _rec(e, uid, cid, status=status)
        await _sql(
            e,
            "UPDATE recommendations SET model_version = :v " "WHERE recommendation_id = :rid",
            v=version,
            rid=rid,
        )
    await scheduling.export_online_ctr(e)
    # Отреагировали двое из пяти (ACCEPTED, DECLINED): 1/2, а не 1/4.
    assert scheduling.ML_ONLINE_CTR.labels(model_version=version)._value.get() == 0.5
