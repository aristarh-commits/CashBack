"""Integration: деньги кампаний на настоящем Postgres со схемой alembic head
(миграция 009) — этап C, контракт §3.

Каждый тест — своя свежая БД (``db_dsn`` из conftest.py), настоящее
приложение (``create_app``) через ASGI, данные — прямыми INSERT'ами.

* B24 — DELETE кампании с историей → 409, журнал начислений цел; архив.
* B25 — activate после end_date → 409; до start_date → ``starts_in_future``.
* B38 — activate, прочитавший PAUSED, против планировщика, успевшего
  завершить кампанию: COMPLETED остаётся COMPLETED; отказ триггера — 409;
  правка черновика против activate: работающая кампания не меняется.
* B23 — ``GET /campaigns/{id}/budget`` (только чтение, расход за московские сутки).
* B26 — ``/campaigns/applicable`` = ``eligible_campaigns``.
* B22 — задачи планировщика на схеме head: истёкшие завершаются (кроме
  архивных), дневной лимит статус не меняет; KPI не считают архивные.
* B39 — PUT /ml-limits при лежащем Redis → 503, изменение в БД; задача
  ``republish-ml-limits`` доставляет его в настоящий Redis.

Redis — ``CM_IT_REDIS_URL`` или одноразовый testcontainers-Redis.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import socket
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

pytestmark = pytest.mark.integration

HISTORY = "campaign has history — archive it instead"


def _now() -> datetime:
    return datetime.now(UTC)


# ── данные ────────────────────────────────────────────────────────────────────
async def _sql(engine, sql: str, **params):
    from sqlalchemy import text

    async with engine.begin() as conn:
        result = await conn.execute(text(sql), params)
        return result.fetchall() if result.returns_rows else None


async def _campaign(
    engine,
    *,
    status="ACTIVE",
    start=None,
    end=None,
    segs=(5,),
    rate="5.00",
    budget="10000",
    spent="0",
    daily_limit=None,
    rfm=(None, None),
    mccs=("5411",),
    archived=False,
) -> uuid.UUID:
    cid = uuid.uuid4()
    await _sql(
        engine,
        """
        INSERT INTO cashback_campaigns
               (campaign_id, name, target_segment_ids, cashback_rate, budget_total,
                budget_spent, status, start_date, end_date, daily_limit,
                rfm_min, rfm_max, archived_at)
        VALUES (:cid, :name, :segs, :rate, :budget, :spent,
                CAST(:status AS campaign_status), :start, :end, :daily,
                :rfm_min, :rfm_max, CASE WHEN :archived THEN now() END)""",
        cid=cid,
        name=f"c-{cid.hex[:8]}",
        segs=list(segs),
        rate=Decimal(rate),
        budget=Decimal(budget),
        spent=Decimal(spent),
        status=status,
        start=start or _now() - timedelta(days=1),
        end=end or _now() + timedelta(days=30),
        daily=Decimal(daily_limit) if daily_limit else None,
        rfm_min=rfm[0],
        rfm_max=rfm[1],
        archived=archived,
    )
    for mcc in mccs:
        await _sql(
            engine,
            "INSERT INTO campaign_categories (campaign_id, mcc_code) " "VALUES (:cid, :mcc)",
            cid=cid,
            mcc=mcc,
        )
    return cid


async def _user(engine, *, segment=5, rfm=3, consents=("GRANTED",)) -> uuid.UUID:
    """Клиент; ``consents`` — история согласий по порядку (последнее — в силе)."""
    uid = uuid.uuid4()
    await _sql(
        engine,
        "INSERT INTO users (user_id, external_id, segment_id, rfm_score) "
        "VALUES (:uid, :ext, :seg, :rfm)",
        uid=uid,
        ext=f"u-{uid.hex[:12]}",
        seg=segment,
        rfm=rfm,
    )
    for i, status in enumerate(consents):
        await _sql(
            engine,
            """
            INSERT INTO user_consents (user_id, consent_type, status, document_version,
                                       created_at)
            VALUES (:uid, 'personalised_cashback', CAST(:st AS consent_status), 'v1',
                    now() - make_interval(days => :ago))""",
            uid=uid,
            st=status,
            ago=len(consents) - i,
        )
    return uid


async def _accrual(engine, uid, cid, amount: str, *, at=None, bought=None, with_offer=True) -> None:
    rid = None
    if with_offer:
        rid = uuid.uuid4()
        await _sql(
            engine,
            """
            INSERT INTO recommendations (recommendation_id, user_id, campaign_id, mcc_code,
                                         model_score, response_status, expires_at)
            VALUES (:rid, :uid, :cid, '5411', 0.9, 'ACCEPTED', now() + interval '1 day')""",
            rid=rid,
            uid=uid,
            cid=cid,
        )
    await _sql(
        engine,
        """
        INSERT INTO cashback_accruals (user_id, campaign_id, recommendation_id,
                                       transaction_id, mcc_code, transaction_amount,
                                       cashback_amount, accrued_at, transaction_at)
        VALUES (:uid, :cid, :rid, :tx, '5411', 1000, :amount, COALESCE(:at, now()), :bought)""",
        uid=uid,
        cid=cid,
        rid=rid,
        tx=f"tx-{uuid.uuid4().hex}",
        amount=Decimal(amount),
        at=at,
        bought=bought,
    )


async def _status(engine, cid) -> str:
    ((status,),) = await _sql(
        engine, "SELECT status::text FROM cashback_campaigns " "WHERE campaign_id = :cid", cid=cid
    )
    return status


async def _ledger(engine, cid):
    return await _sql(
        engine,
        """
        SELECT count(*), COALESCE(sum(cashback_amount), 0),
               (SELECT count(*) FROM recommendations r WHERE r.campaign_id = :cid),
               (SELECT count(*) FROM campaign_categories cc WHERE cc.campaign_id = :cid),
               (SELECT count(*) FROM cashback_campaigns c WHERE c.campaign_id = :cid)
          FROM cashback_accruals WHERE campaign_id = :cid""",
        cid=cid,
    )


# ── B24: удаление и архив ────────────────────────────────────────────────────
@pytest.mark.parametrize("status", ["DRAFT", "PAUSED", "COMPLETED"])
async def test_delete_campaign_with_accruals_is_409_and_ledger_intact(stack, status):
    """Раньше DELETE PAUSED/COMPLETED каскадом стирал журнал начислений —
    долг перед клиентами (B24)."""
    cid = await _campaign(stack.engine, status=status)
    uid = await _user(stack.engine)
    await _accrual(stack.engine, uid, cid, "75.00")
    await _accrual(stack.engine, uid, cid, "25.00", with_offer=False)  # legacy
    before = await _ledger(stack.engine, cid)
    assert before == [(2, Decimal("100.00"), 1, 1, 1)]

    r = await stack.client.delete(f"/campaigns/{cid}")
    assert r.status_code == 409, r.text
    assert r.json() == {"detail": HISTORY}
    assert await _ledger(stack.engine, cid) == before  # ничего не удалено


async def test_delete_draft_with_only_recommendations_is_409(stack):
    cid = await _campaign(stack.engine, status="DRAFT")
    uid = await _user(stack.engine)
    await _sql(
        stack.engine,
        """
        INSERT INTO recommendations (user_id, campaign_id, mcc_code, model_score,
                                     expires_at)
        VALUES (:uid, :cid, '5411', 0.5, now() + interval '1 day')""",
        uid=uid,
        cid=cid,
    )
    r = await stack.client.delete(f"/campaigns/{cid}")
    assert (r.status_code, r.json()) == (409, {"detail": HISTORY})
    assert (await _ledger(stack.engine, cid))[0][2:] == (1, 1, 1)


@pytest.mark.parametrize("status", ["ACTIVE", "PAUSED", "COMPLETED"])
async def test_delete_non_draft_without_history_is_409(stack, status):
    cid = await _campaign(stack.engine, status=status)
    r = await stack.client.delete(f"/campaigns/{cid}")
    assert (r.status_code, r.json()) == (409, {"detail": HISTORY})
    assert await _status(stack.engine, cid) == status


async def test_delete_draft_without_history_removes_it_and_its_categories(stack):
    cid = await _campaign(stack.engine, status="DRAFT", mccs=("5411", "5812"))
    r = await stack.client.delete(f"/campaigns/{cid}")
    assert r.status_code == 204, r.text
    assert await _ledger(stack.engine, cid) == [(0, Decimal("0"), 0, 0, 0)]
    assert (await stack.client.delete(f"/campaigns/{cid}")).status_code == 404


async def test_archive_hides_campaign_and_freezes_its_status(stack):
    paused = await _campaign(stack.engine, status="PAUSED")
    completed = await _campaign(stack.engine, status="COMPLETED")
    active = await _campaign(stack.engine, status="ACTIVE")
    draft = await _campaign(stack.engine, status="DRAFT")
    uid = await _user(stack.engine)
    await _accrual(stack.engine, uid, paused, "10.00")

    r = await stack.client.post(f"/campaigns/{paused}/archive")
    assert r.status_code == 200, r.text
    archived_at = r.json()["archived_at"]
    assert archived_at is not None and r.json()["status"] == "PAUSED"
    assert (await stack.client.post(f"/campaigns/{completed}/archive")).status_code == 200

    # повторный архив — та же дата; история на месте
    again = await stack.client.post(f"/campaigns/{paused}/archive")
    assert again.status_code == 200 and again.json()["archived_at"] == archived_at
    assert (await _ledger(stack.engine, paused))[0][:2] == (1, Decimal("10.00"))

    r = await stack.client.post(f"/campaigns/{active}/archive")
    assert (r.status_code, r.json()["detail"]) == (409, "pause or complete the campaign first")
    r = await stack.client.post(f"/campaigns/{draft}/archive")
    assert r.status_code == 409 and "delete it instead" in r.json()["detail"]
    assert (await stack.client.post(f"/campaigns/{uuid.uuid4()}/archive")).status_code == 404

    listed = {c["campaign_id"] for c in (await stack.client.get("/campaigns")).json()}
    assert listed == {str(active), str(draft)}
    with_archive = (
        await stack.client.get("/campaigns", params={"include_archived": "true"})
    ).json()
    assert {c["campaign_id"] for c in with_archive} == {
        str(paused),
        str(completed),
        str(active),
        str(draft),
    }
    assert {c["campaign_id"] for c in with_archive if c["archived_at"]} == {
        str(paused),
        str(completed),
    }
    # архивная кампания не возвращается в работу
    r = await stack.client.patch(f"/campaigns/{paused}/status", params={"action": "activate"})
    assert (r.status_code, r.json()["detail"]) == (409, "campaign is archived")
    assert await _status(stack.engine, paused) == "PAUSED"
    # карточку архивной кампании по-прежнему можно открыть
    assert (await stack.client.get(f"/campaigns/{paused}")).json()["archived_at"]


async def test_active_list_hides_archived_unless_asked(stack):
    # ACTIVE+archived через API не получить; строка — как от старых данных
    shown = await _campaign(stack.engine)
    hidden = await _campaign(stack.engine, archived=True)
    ids = {c["campaign_id"] for c in (await stack.client.get("/campaigns/active")).json()}
    assert ids == {str(shown)}
    r = await stack.client.get("/campaigns/active", params={"include_archived": "true"})
    assert {c["campaign_id"] for c in r.json()} == {str(shown), str(hidden)}


# ── B25: окно дат при активации ───────────────────────────────────────────────
async def test_activate_after_end_date_is_409(stack):
    cid = await _campaign(
        stack.engine,
        status="PAUSED",
        start=_now() - timedelta(days=30),
        end=_now() - timedelta(minutes=1),
    )
    r = await stack.client.patch(f"/campaigns/{cid}/status", params={"action": "activate"})
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "campaign has already ended (end_date has passed)"
    assert await _status(stack.engine, cid) == "PAUSED"


async def test_launch_before_start_date_is_allowed_but_pays_from_start(stack, launch):
    future = await _campaign(
        stack.engine, status="DRAFT", start=_now() + timedelta(days=2), segs=()
    )
    running = await _campaign(stack.engine, status="DRAFT", segs=())
    uid = await _user(stack.engine)

    launched = await launch(future)
    assert launched["current"] == "ACTIVE" and launched["starts_in_future"] is True
    assert (await launch(running))["starts_in_future"] is False
    assert await _status(stack.engine, future) == "ACTIVE"
    # до start_date кампания никому не положена
    applicable = (await stack.client.get(f"/campaigns/applicable/{uid}")).json()
    assert [c["campaign_id"] for c in applicable] == [str(running)]


# ── B38: compare-and-set против планировщика ──────────────────────────────────
@pytest.mark.parametrize("stall", ["after_read", "before_write"])
async def test_activate_racing_scheduler_complete_keeps_completed(stack, stall):
    """activate прочитал PAUSED (end_date ещё впереди); пока он «думал»,
    end_date прошёл и планировщик завершил кампанию. Без compare-and-set
    обработчик записывал ACTIVE поверх COMPLETED — кампания «оживала» (B38).

    ``after_read`` — пауза сразу после чтения кампании (так устроены и
    старый, и новый обработчик): дальше его остановит уже проверка окна
    дат. ``before_write`` — пауза перед самим UPDATE, когда все проверки
    пройдены: остановить запись может только условие ``status = PAUSED``."""
    from app.models import CashbackCampaign
    from app.scheduling import complete_expired_campaigns
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from sqlalchemy.sql.dml import Update

    paused, release = asyncio.Event(), asyncio.Event()

    class _StallingSession(AsyncSession):
        async def get(self, entity, ident, *args, **kwargs):
            row = await super().get(entity, ident, *args, **kwargs)
            if stall == "after_read" and entity is CashbackCampaign:
                paused.set()
                await release.wait()
            return row

        async def execute(self, statement, *args, **kwargs):
            if (
                stall == "before_write"
                and isinstance(statement, Update)
                and statement.table.name == "cashback_campaigns"
            ):
                paused.set()
                await release.wait()
            return await super().execute(statement, *args, **kwargs)

    stack.app.state.sessionmaker = async_sessionmaker(
        stack.engine, class_=_StallingSession, expire_on_commit=False
    )
    end = _now() + timedelta(seconds=1.5)
    cid = await _campaign(stack.engine, status="PAUSED", end=end)

    activate = asyncio.create_task(
        stack.client.patch(f"/campaigns/{cid}/status", params={"action": "activate"})
    )
    await asyncio.wait_for(paused.wait(), timeout=10)  # прочитал PAUSED
    await asyncio.sleep((end - _now()).total_seconds() + 0.2)
    assert await complete_expired_campaigns(stack.engine) == 1  # планировщик успел
    release.set()
    r = await asyncio.wait_for(activate, timeout=10)

    assert r.status_code == 409, r.text
    assert (
        r.json()["detail"]
        == {
            "after_read": "campaign has already ended (end_date has passed)",
            "before_write": "campaign changed concurrently (expected status PAUSED) "
            "— reload and retry",
        }[stall]
    )
    assert await _status(stack.engine, cid) == "COMPLETED"


async def _waiting_on_a_lock(engine) -> bool:
    ((waiting,),) = await _sql(
        engine,
        """
        SELECT count(*) FROM pg_stat_activity
         WHERE datname = current_database() AND wait_event_type = 'Lock'""",
    )
    return waiting > 0


async def test_draft_edit_racing_activate_does_not_touch_the_live_campaign(stack):
    """PATCH читает черновик, пока activate уже записал ACTIVE, но ещё не
    закоммитил. Без блокировки строки правка проходила проверку «только
    DRAFT» и ложилась на работающую кампанию: ставка, минимум, категории."""
    from sqlalchemy import text

    cid = await _campaign(stack.engine, status="DRAFT", mccs=("5411",))
    async with stack.engine.connect() as activate:  # activate: CAS, не закоммичен
        await activate.begin()
        moved = await activate.execute(
            text(
                "UPDATE cashback_campaigns SET status = 'ACTIVE' "
                "WHERE campaign_id = :cid AND status = 'DRAFT' RETURNING campaign_id"
            ),
            {"cid": cid},
        )
        assert moved.first() is not None
        edit = asyncio.create_task(
            stack.client.patch(
                f"/campaigns/{cid}",
                json={
                    "cashback_rate": "50.00",
                    "min_transaction_amount": "0",
                    "mcc_codes": ["5411", "5812"],
                },
            )
        )
        for _ in range(100):  # правка ждёт строку
            if await _waiting_on_a_lock(stack.engine) or edit.done():
                break
            await asyncio.sleep(0.05)
        await activate.commit()
    r = await asyncio.wait_for(edit, timeout=10)

    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "only DRAFT campaigns are editable (status=ACTIVE)"
    assert await _sql(
        stack.engine,
        """
        SELECT c.status::text, c.cashback_rate, c.min_transaction_amount,
               array_agg(cc.mcc_code::text ORDER BY cc.mcc_code)
          FROM cashback_campaigns c JOIN campaign_categories cc USING (campaign_id)
         WHERE c.campaign_id = :cid
         GROUP BY 1, 2, 3""",
        cid=cid,
    ) == [("ACTIVE", Decimal("5.00"), None, ["5411"])]
    # без гонки черновик по-прежнему правится
    draft = await _campaign(stack.engine, status="DRAFT")
    r = await stack.client.patch(f"/campaigns/{draft}", json={"cashback_rate": "7.00"})
    assert (r.status_code, r.json()["cashback_rate"]) == (200, "7.00"), r.text


async def test_status_guard_trigger_is_the_last_line_and_maps_to_409(stack, monkeypatch):
    """Даже если FSM приложения пропустит запрещённый переход, триггер БД
    (миграция 009) его отвергнет — и это 409, а не 500."""
    from app import fsm

    monkeypatch.setitem(fsm.TRANSITIONS, ("COMPLETED", "activate"), "ACTIVE")
    cid = await _campaign(stack.engine, status="COMPLETED")
    r = await stack.client.patch(f"/campaigns/{cid}/status", params={"action": "activate"})
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "campaign status transition COMPLETED -> ACTIVE is not allowed"
    assert await _status(stack.engine, cid) == "COMPLETED"


async def test_regular_transitions_still_work(stack, launch):
    cid = await _campaign(stack.engine, status="DRAFT")
    assert (await launch(cid))["current"] == "ACTIVE"
    for action, status in [
        ("pause", "PAUSED"),
        ("activate", "ACTIVE"),
        ("complete", "COMPLETED"),
    ]:
        r = await stack.client.patch(f"/campaigns/{cid}/status", params={"action": action})
        assert (r.status_code, r.json()["current"]) == (200, status), r.text
        assert await _status(stack.engine, cid) == status
    r = await stack.client.patch(f"/campaigns/{cid}/status", params={"action": "activate"})
    assert r.status_code == 409


# ── B23: бюджет только для чтения ─────────────────────────────────────────────
async def test_budget_view_reports_spend_for_todays_purchases(stack):
    cid = await _campaign(stack.engine, budget="1000", spent="300", daily_limit="200")
    plain = await _campaign(stack.engine, budget="500", spent="0")
    uid = await _user(stack.engine)
    now = _now().astimezone(ZoneInfo("Europe/Moscow"))
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = midnight - timedelta(minutes=1)
    await _accrual(stack.engine, uid, cid, "70.00")
    await _accrual(stack.engine, uid, cid, "50.00", at=midnight)
    await _accrual(stack.engine, uid, cid, "100.00", at=yesterday)
    await _accrual(stack.engine, uid, cid, "80.00", bought=yesterday)  # опоздала

    r = await stack.client.get(f"/campaigns/{cid}/budget")
    assert r.status_code == 200, r.text
    body = {
        k: (Decimal(v) if k != "campaign_id" and v is not None else v) for k, v in r.json().items()
    }
    assert body == {
        "campaign_id": str(cid),
        "budget_total": Decimal("1000"),
        "budget_spent": Decimal("300"),
        "remaining": Decimal("700"),
        "daily_limit": Decimal("200"),
        "spent_today": Decimal("120"),
        "remaining_today": Decimal("80"),
    }
    r = await stack.client.get(f"/campaigns/{plain}/budget")
    assert r.json()["daily_limit"] is None and r.json()["remaining_today"] is None
    assert Decimal(r.json()["spent_today"]) == 0
    assert (await stack.client.get(f"/campaigns/{uuid.uuid4()}/budget")).status_code == 404
    # «резервирования» больше нет: бюджет меняет только начисление
    gone = await stack.client.post(f"/campaigns/{cid}/budget/check", json={"amount": "10"})
    assert gone.status_code in (404, 405)
    ((spent,),) = await _sql(
        stack.engine,
        "SELECT budget_spent FROM cashback_campaigns " "WHERE campaign_id = :cid",
        cid=cid,
    )
    assert spent == Decimal("300.00")


# ── B26: applicable = offerable_campaigns ─────────────────────────────────────
async def test_applicable_is_exactly_offerable_campaigns(stack):
    e = stack.engine
    best = await _campaign(e, segs=(), rate="7.00", mccs=("5812",))
    both = await _campaign(
        e, segs=(5,), rate="5.00", mccs=("5411", "5812"), budget="1000", spent="250"
    )
    # ни одна из этих не положена клиенту — по разным правилам eligibility
    await _campaign(e, segs=(7,))  # чужой сегмент
    await _campaign(e, rfm=(4, 5))  # RFM 3 вне [4, 5]
    await _campaign(e, start=_now() + timedelta(days=2))  # ещё не началась
    await _campaign(e, archived=True)  # в архиве
    await _campaign(e, status="PAUSED")  # не ACTIVE
    await _campaign(e, budget="100", spent="100")  # бюджет исчерпан
    await _campaign(e, budget="100", spent="90")  # остался запас для принятых
    capped = await _campaign(e, daily_limit="100")  # дневной лимит
    ok = await _user(e, segment=5, rfm=3, consents=("GRANTED",))
    revoked = await _user(e, segment=5, rfm=3, consents=("GRANTED", "REVOKED"))
    await _accrual(e, revoked, capped, "100.00")

    r = await stack.client.get(f"/campaigns/applicable/{ok}")
    assert r.status_code == 200, r.text
    assert [(c["campaign_id"], c["mcc_codes"]) for c in r.json()] == [
        (str(best), ["5812"]),
        (str(both), ["5411", "5812"]),
    ]
    assert Decimal(r.json()[1]["remaining_budget"]) == Decimal("750")
    # отозванное согласие (последняя запись) — ничего, хотя GRANTED было
    assert (await stack.client.get(f"/campaigns/applicable/{revoked}")).json() == []
    assert (await stack.client.get(f"/campaigns/applicable/{uuid.uuid4()}")).json() == []
    r = await stack.client.get(f"/campaigns/applicable/{ok}", params={"limit": 1})
    assert [c["campaign_id"] for c in r.json()] == [str(best)]


@pytest.mark.parametrize("spent", ["0", "89.99", "90", "90.01", "100"])
async def test_offers_stopped_is_the_rule_of_the_database(stack, spent):
    """Доля запаса записана дважды — в миграции 033 и в модели: здесь они сходятся."""
    cid = await _campaign(stack.engine, budget="100", spent=spent)
    ((reserved,),) = await _sql(
        stack.engine,
        "SELECT campaign_budget_reserved(budget_total, budget_spent)"
        " FROM cashback_campaigns WHERE campaign_id = :cid",
        cid=cid,
    )
    r = await stack.client.get(f"/campaigns/{cid}")
    assert r.status_code == 200, r.text
    assert r.json()["offers_stopped"] is reserved is (Decimal(spent) >= 90)


async def _exclude(engine, uid, *mccs) -> None:
    for mcc in mccs:
        await _sql(
            engine,
            "INSERT INTO user_category_exclusions (user_id, mcc_code) VALUES (:uid, :mcc)",
            uid=uid,
            mcc=mcc,
        )


async def test_applicable_skips_categories_the_customer_will_not_see(stack):
    e = stack.engine
    both = await _campaign(e, mccs=("5411", "5812"))
    await _campaign(e, mccs=("5812",))
    await _campaign(e, mccs=("5921",))  # алкоголь: не предлагается никому
    uid, other = await _user(e), await _user(e)
    await _exclude(e, uid, "5812")
    await _exclude(e, other, "5411")

    r = await stack.client.get(f"/campaigns/applicable/{uid}")
    assert [(c["campaign_id"], c["mcc_codes"]) for c in r.json()] == [(str(both), ["5411"])]


# ── Охват ─────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("rfm", [(None, None), (1, 5), (3, None), (None, 2), (2, 4)])
@pytest.mark.parametrize("segs", [(5,), (5, 6), ()])
async def test_audience_estimate_counts_exactly_who_can_get_an_offer(stack, segs, rfm):
    """Оценка охвата = число клиентов, которым eligible_campaigns даёт кампанию
    хотя бы по одной категории, от которой они не отказались."""
    e = stack.engine
    mccs = ("5411", "5812")
    await _campaign(e, segs=segs, rfm=rfm, mccs=mccs)
    for score in (None, 1, 2, 3, 4, 5):
        await _user(e, segment=5, rfm=score)
    await _user(e, segment=6)
    await _user(e, segment=7)
    await _user(e, segment=None)
    await _user(e, consents=())
    # отозвали двое, вернул один: при равном числе первое согласие вместо
    # последнего дало бы тот же итог
    await _user(e, consents=("GRANTED", "REVOKED"))
    await _user(e, consents=("GRANTED", "REVOKED"))
    await _user(e, consents=("REVOKED", "GRANTED"))
    await _user(e, rfm=None, consents=())  # две причины — учтён один раз
    await _exclude(e, await _user(e), "5411")
    await _exclude(e, await _user(e), "5411", "5812", "7011")
    await _exclude(e, await _user(e, consents=()), "5411", "5812")

    params: list[tuple[str, str]] = [("segment_ids", str(s)) for s in segs]
    params += [("mcc_codes", m) for m in (*mccs, "5411")]
    params += [(k, str(v)) for k, v in zip(("rfm_min", "rfm_max"), rfm, strict=True) if v]
    r = await stack.client.get("/campaigns/audience/estimate", params=params)
    assert r.status_code == 200, r.text
    got = r.json()

    [(expected,)] = await _sql(
        e,
        """
        SELECT count(DISTINCT u.user_id)
          FROM users u
         CROSS JOIN unnest(CAST(:mccs AS text[])) AS m(mcc)
         CROSS JOIN LATERAL eligible_campaigns(u.user_id, m.mcc, NULL::numeric, now()) c
         WHERE NOT EXISTS (SELECT 1 FROM user_category_exclusions x
                            WHERE x.user_id = u.user_id AND x.mcc_code = m.mcc)""",
        mccs=list(mccs),
    )
    assert got["estimated_users"] == expected > 0
    assert got["in_segments"] == {(5,): 14, (5, 6): 15, (): 17}[segs]
    assert got["without_consent"] == 5
    # отказался от обеих категорий клиент с RFM 3: вне фильтра он учтён раньше
    assert got["opted_out"] == (0 if rfm == (None, 2) else 1)
    assert got["in_segments"] - expected == sum(
        got[k] for k in ("without_consent", "outside_rfm", "opted_out")
    )


async def test_audience_estimate_without_categories_ignores_exclusions(stack):
    """Шаг «Аудитория» мастера: категории ещё не выбраны."""
    e = stack.engine
    await _exclude(e, await _user(e), "5411")
    r = await stack.client.get("/campaigns/audience/estimate", params={"segment_ids": 5})
    assert r.json() == {
        "estimated_users": 1,
        "in_segments": 1,
        "without_consent": 0,
        "outside_rfm": 0,
        "opted_out": 0,
        "in_control": 0,
    }
    assert (await stack.client.get("/campaigns/audience/estimate?rfm_min=6")).status_code == 422


async def test_reach_counts_customers_and_impressions_count_shows(stack):
    e = stack.engine
    cid = await _campaign(e)
    first, second = await _user(e), await _user(e)
    for uid in (first, first, first, second):
        await _sql(
            e,
            "INSERT INTO recommendations (user_id, campaign_id, mcc_code, model_score, expires_at)"
            " VALUES (:uid, :cid, '5411', 0.5, now() + interval '1 day')",
            uid=uid,
            cid=cid,
        )
    stats = (await stack.client.get(f"/campaigns/{cid}/stats")).json()
    assert (stats["impressions"], stats["reach"]) == (4, 2)


# ── B22: задачи планировщика на схеме head ────────────────────────────────────
async def test_scheduler_jobs_on_head_schema(stack):
    from app.scheduling import CampaignScheduler, run_job
    from prometheus_client import REGISTRY

    from tests.unit.fakes import FakeRedis

    e = stack.engine
    ended = await _campaign(e, start=_now() - timedelta(days=9), end=_now() - timedelta(hours=1))
    ended_paused = await _campaign(
        e, status="PAUSED", start=_now() - timedelta(days=9), end=_now() - timedelta(minutes=5)
    )
    ended_archived = await _campaign(
        e,
        status="PAUSED",
        start=_now() - timedelta(days=9),
        end=_now() - timedelta(minutes=5),
        archived=True,
    )
    capped = await _campaign(e, daily_limit="100")
    uid = await _user(e)
    await _accrual(e, uid, capped, "150.00")  # лимит дня превышен

    def _failures(job):
        return REGISTRY.get_sample_value("scheduler_job_failures_total", {"task": job}) or 0

    sched = CampaignScheduler(e, redis_client=FakeRedis())
    before = {name: _failures(name) for name, _, _ in sched.jobs()}
    for name, job, _ in sched.jobs():
        await run_job(name, job)
    assert {name: _failures(name) for name in before} == before  # SQL верен на head

    assert await _status(e, ended) == "COMPLETED"
    assert await _status(e, ended_paused) == "COMPLETED"
    assert await _status(e, ended_archived) == "PAUSED"  # архив статус не меняет
    assert await _status(e, capped) == "ACTIVE"  # лимит дня — не пауза (B22)
    budget = (await stack.client.get(f"/campaigns/{capped}/budget")).json()
    assert Decimal(budget["remaining_today"]) == 0


async def test_ledger_check_and_unpaid_purchases_metrics(stack):
    from app import scheduling
    from prometheus_client import REGISTRY

    def _drifts() -> dict[str, float]:
        return {
            sample.labels["campaign_id"]: sample.value
            for metric in REGISTRY.collect()
            if metric.name == "campaign_ledger_drift_rub"
            for sample in metric.samples
        }

    e = stack.engine
    # Другие тесты модуля пишут начисления без budget_spent — свести их.
    await _sql(
        e,
        """
        UPDATE cashback_campaigns c SET budget_spent = COALESCE(
            (SELECT sum(cashback_amount) FROM cashback_accruals a
              WHERE a.campaign_id = c.campaign_id), 0)""",
    )
    uid, matched, drifted, unused = (
        await _user(e),
        await _campaign(e),
        await _campaign(e),
        await _campaign(e),
    )
    for cid in (matched, drifted):
        await _accrual(e, uid, cid, "40.00")
        await _accrual(e, uid, cid, "60.50")
    set_spent = "UPDATE cashback_campaigns SET budget_spent = :spent WHERE campaign_id = :cid"
    await _sql(e, set_spent, spent=Decimal("100.50"), cid=matched)
    await _sql(e, set_spent, spent=Decimal("90.00"), cid=drifted)
    await _sql(e, set_spent, spent=Decimal("7.00"), cid=unused)  # начислений нет вовсе

    assert await scheduling.check_budget_ledger(e) == 2
    assert _drifts() == {str(drifted): -10.5, str(unused): 7.0}

    before = await scheduling.export_unpaid_purchases(e)
    await _sql(
        e,
        """
        WITH offer AS (
            INSERT INTO recommendations (user_id, campaign_id, mcc_code, model_score,
                                         response_status, expires_at)
            VALUES (:uid, :cid, '5411', 0.9, 'ACCEPTED', now() + interval '1 day')
            RETURNING recommendation_id)
        INSERT INTO unpaid_purchases (transaction_id, recommendation_id, amount, cashback,
                                      transaction_at)
        SELECT 'tx-unpaid', recommendation_id, 1000, 50, now() FROM offer""",
        uid=uid,
        cid=matched,
    )
    assert await scheduling.export_unpaid_purchases(e) == before + 1
    assert REGISTRY.get_sample_value("unpaid_purchases_open") == before + 1


async def test_etl_quarantine_metric_follows_the_table(stack):
    from app import scheduling
    from prometheus_client import REGISTRY

    def _open(kind: str) -> float | None:
        return REGISTRY.get_sample_value("etl_quarantine_open", {"kind": kind})

    e = stack.engine
    await _sql(
        e,
        "INSERT INTO etl_quarantine_open (kind, entries) VALUES ('rejected', 3), ('dead_letter', 0)",
    )
    assert await scheduling.export_etl_quarantine(e) == 3
    assert (_open("rejected"), _open("dead_letter")) == (3, 0)

    await _sql(e, "UPDATE etl_quarantine_open SET entries = 0")
    assert await scheduling.export_etl_quarantine(e) == 0
    assert _open("rejected") == 0  # алерт гаснет


async def test_etl_stage_metric_is_the_time_of_the_last_success(stack):
    from app import scheduling
    from prometheus_client import REGISTRY

    def _at(stage: str) -> float | None:
        return REGISTRY.get_sample_value(
            "etl_stage_last_success_timestamp_seconds", {"stage": stage}
        )

    e = stack.engine
    # ETL ещё не запускался: отсчёт идёт от миграции, а не с пустого места.
    assert await scheduling.export_etl_stages(e) == 9
    assert time.time() - 3600 < _at("load") <= time.time() + 60

    await _sql(
        e,
        "UPDATE etl_stage_success SET succeeded_at = '2026-05-20 02:10:00+00' WHERE stage = 'load'",
    )
    await scheduling.export_etl_stages(e)
    assert _at("load") == datetime(2026, 5, 20, 2, 10, tzinfo=UTC).timestamp()
    assert _at("reconcile") > _at("load")


async def test_backup_metric_is_the_moment_of_the_last_verified_copy(stack):
    from app import scheduling
    from prometheus_client import REGISTRY

    def _at() -> float | None:
        return REGISTRY.get_sample_value("postgres_backup_last_success_timestamp_seconds")

    e = stack.engine
    # Копии не включены: сравнение с NaN в алерте ложно.
    assert await scheduling.export_postgres_backup(e) == 0
    assert math.isnan(_at())

    # Копии включены, но ни одна не удалась: отсчёт от первой попытки.
    await _sql(
        e, "INSERT INTO postgres_backup (first_attempt_at) VALUES ('2026-05-20 01:00:00+00')"
    )
    assert await scheduling.export_postgres_backup(e) == 1
    assert _at() == datetime(2026, 5, 20, 1, tzinfo=UTC).timestamp()

    await _sql(e, "UPDATE postgres_backup SET succeeded_at = '2026-05-21 01:00:00+00'")
    await scheduling.export_postgres_backup(e)
    assert _at() == datetime(2026, 5, 21, 1, tzinfo=UTC).timestamp()

    await _sql(e, "DELETE FROM postgres_backup")  # копии выключили
    await scheduling.export_postgres_backup(e)
    assert math.isnan(_at())


async def test_ml_training_metrics_show_the_last_training_and_its_rejection(stack):
    from app import scheduling
    from prometheus_client import REGISTRY

    def _rejected(reason: str) -> float | None:
        return REGISTRY.get_sample_value("ml_training_rejected", {"reason": reason})

    def _trained_at() -> float | None:
        return REGISTRY.get_sample_value("ml_training_last_timestamp_seconds")

    e = stack.engine
    # Модель ещё не обучали: отсчёт идёт от миграции.
    assert await scheduling.export_ml_training(e) == 1
    assert time.time() - 3600 < _trained_at() <= time.time() + 60

    await _sql(
        e,
        "UPDATE ml_training_status SET trained_at = '2026-05-18 03:20:00+00', "
        "outcome = 'below_auc_floor', rejected = true",
    )
    await scheduling.export_ml_training(e)
    assert _trained_at() == datetime(2026, 5, 18, 3, 20, tzinfo=UTC).timestamp()
    assert _rejected("below_auc_floor") == 1

    await _sql(e, "UPDATE ml_training_status SET outcome = 'promoted', rejected = false")
    await scheduling.export_ml_training(e)
    assert _rejected("below_auc_floor") is None  # алерт гаснет
    assert _rejected("promoted") is None


async def _payouts(engine, uid) -> list[tuple]:
    rows = await _sql(
        engine,
        """
        SELECT cashback_amount, status::text, paid_at IS NOT NULL FROM cashback_accruals
         WHERE user_id = :uid ORDER BY cashback_amount""",
        uid=uid,
    )
    return [(str(amount), status, dated) for amount, status, dated in rows]


async def test_cashback_is_paid_on_the_first_of_the_month_after_the_purchase(stack):
    """Считается месяц покупки по Москве, а не начисления; выплата — PAID со
    временем, пачками. Кампания уже не работает, согласие отозвано —
    начисленное всё равно выплачивают."""
    from app import scheduling

    e = stack.engine
    uid, cid = await _user(e, consents=("GRANTED", "REVOKED")), await _campaign(e, status="PAUSED")

    def msk(*date) -> datetime:
        return datetime(*date, tzinfo=ZoneInfo("Europe/Moscow"))

    async def _bought(amount: str, at: datetime, *, accrued: datetime | None = None) -> None:
        await _accrual(e, uid, cid, amount, at=accrued or at, bought=at)

    async def _pay(now: datetime, **kw):
        return await scheduling.pay_due_cashback(e, tz=ZoneInfo("Europe/Moscow"), now=now, **kw)

    await _bought("1.00", msk(2026, 1, 1))
    await _bought("2.00", msk(2026, 1, 31, 23, 59, 59))
    await _bought("3.00", msk(2026, 1, 20), accrued=msk(2026, 2, 3))  # запоздала
    await _bought("4.00", msk(2026, 2, 1))  # в UTC ещё 31 января
    await _accrual(e, uid, cid, "5.00", at=msk(2026, 1, 15))  # до 015: покупка неизвестна

    assert await _pay(msk(2026, 1, 31, 23, 59)) == (0, Decimal("0"))  # месяц не кончился
    assert await _pay(msk(2026, 2, 1), batch=2) == (4, Decimal("11.00"))
    assert await _payouts(e, uid) == [
        ("1.00", "PAID", True),
        ("2.00", "PAID", True),
        ("3.00", "PAID", True),
        ("4.00", "PENDING", False),
        ("5.00", "PAID", True),
    ]
    # Повтор ничего не меняет: ни статусы, ни время выплаты.
    times = "SELECT paid_at FROM cashback_accruals WHERE user_id = :uid ORDER BY cashback_amount"
    before = await _sql(e, times, uid=uid)
    assert await _pay(msk(2026, 2, 28, 23, 59)) == (0, Decimal("0"))
    assert await _sql(e, times, uid=uid) == before
    assert await _pay(msk(2026, 3, 1)) == (1, Decimal("4.00"))


async def _refunded_after_payout(e, uid, cid, paid: str, left: str = "0.00") -> None:
    """Выплатили ``paid``, потом покупку вернули: положено только ``left``."""
    await _accrual(e, uid, cid, left, at=_now() - timedelta(days=90))
    await _sql(
        e,
        "UPDATE cashback_accruals SET status = 'PAID', paid_at = now(), paid_amount = :paid, "
        "refunded_amount = 500 "
        "WHERE user_id = :uid AND paid_amount IS NULL AND cashback_amount = :left",
        paid=Decimal(paid),
        uid=uid,
        left=Decimal(left),
    )


async def _paid_rows(e, uid) -> list[tuple]:
    rows = await _sql(
        e,
        "SELECT cashback_amount, status::text, paid_amount FROM cashback_accruals "
        "WHERE user_id = :uid ORDER BY accrued_at, cashback_amount",
        uid=uid,
    )
    return [
        (str(amount), status, None if paid is None else str(paid)) for amount, status, paid in rows
    ]


async def test_refunded_cashback_is_held_back_from_the_next_payouts(stack):
    """Долг 12.00 гасится выплатами самого клиента, остаток ждёт следующих;
    чужие выплаты он не трогает, нулевой кэшбэк не выплачивается."""
    from app import scheduling

    e = stack.engine
    cid = await _campaign(e)
    uid, other = await _user(e), await _user(e)
    await _refunded_after_payout(e, uid, cid, "20.00", left="8.00")
    await _accrual(e, uid, cid, "5.00", at=_now() - timedelta(days=60))
    await _accrual(e, uid, cid, "0.00", at=_now() - timedelta(days=61))  # возвращена до выплаты
    await _accrual(e, other, cid, "3.00", at=_now() - timedelta(days=60))

    assert await scheduling.pay_due_cashback(e, tz=UTC) == (2, Decimal("3.00"))
    assert await _paid_rows(e, uid) == [
        ("8.00", "PAID", "20.00"),
        ("0.00", "PENDING", None),
        ("5.00", "PAID", "0.00"),
    ]
    assert await _paid_rows(e, other) == [("3.00", "PAID", None)]

    # Осталось удержать 7.00: первая из двух выплат — часть, вторая — целиком.
    for days, amount in ((50, "10.00"), (45, "4.00")):
        await _accrual(e, uid, cid, amount, at=_now() - timedelta(days=days))
    assert await scheduling.pay_due_cashback(e, tz=UTC) == (2, Decimal("7.00"))
    [(received, due)] = await _sql(
        e,
        "SELECT sum(COALESCE(paid_amount, cashback_amount)), sum(cashback_amount) "
        "FROM cashback_accruals WHERE user_id = :uid AND status = 'PAID'",
        uid=uid,
    )
    assert received == due == Decimal("27.00")  # получил ровно положенное

    await _accrual(e, uid, cid, "6.00", at=_now() - timedelta(days=40))
    assert await scheduling.pay_due_cashback(e, tz=UTC) == (1, Decimal("6.00"))


async def test_two_replicas_hold_the_same_debt_once(stack):
    from app import scheduling

    e = stack.engine
    uid, cid = await _user(e), await _campaign(e)
    await _refunded_after_payout(e, uid, cid, "5.00")
    for days, amount in ((60, "4.00"), (50, "2.00"), (40, "1.00")):  # всё — прошлые месяцы
        await _accrual(e, uid, cid, amount, at=_now() - timedelta(days=days))
    due = {"month_start": _now() - timedelta(days=31), "batch": 1}
    async with e.connect() as conn:  # другая реплика взяла самое старое и не закончила
        await conn.execute(scheduling.PAYOUT_LOCK_SQL)
        first = (await conn.execute(scheduling.PAY_DUE_SQL, due)).one()
        assert (first.n, first.amount, first.held) == (1, Decimal("0.00"), Decimal("4.00"))
        second = asyncio.create_task(scheduling.pay_due_cashback(e, tz=UTC))
        await asyncio.sleep(0.3)
        assert not second.done()
        await conn.commit()
    assert await asyncio.wait_for(second, timeout=5) == (2, Decimal("2.00"))
    rows = await _paid_rows(e, uid)
    received = sum(Decimal(amount if paid is None else paid) for amount, _, paid in rows)
    assert received == sum(Decimal(amount) for amount, _, _ in rows) == 7


async def test_returned_purchases_are_not_revenue(stack):
    """Возвращённая целиком — не покупка, частично — покупка на остаток."""
    e = stack.engine
    uid, cid = await _user(e), await _campaign(e)
    for amount in ("50.00", "30.00", "0.00"):
        await _accrual(e, uid, cid, amount)
    await _accrual(e, await _user(e), cid, "0.00")  # вернул единственную покупку
    await _sql(
        e,
        "UPDATE cashback_accruals SET refunded_amount = 1000 - cashback_amount * 20 "
        "WHERE campaign_id = :cid",
        cid=cid,
    )
    stats = (await stack.client.get(f"/campaigns/{cid}/stats")).json()
    assert stats["transactions"] == 2
    assert Decimal(str(stats["cashback_paid"])) == 80
    assert Decimal(str(stats["revenue"])) == 1600
    funnel = (await stack.client.get("/analytics/funnel", params={"campaign_id": str(cid)})).json()
    assert {step["name"]: step["count"] for step in funnel["steps"]}["transacted"] == 1  # из двух


async def test_kpis_do_not_count_archived_campaigns(stack):
    """Архивная кампания скрыта из списков и в работу не вернётся — KPI
    «кампании / бюджет» по умолчанию её тоже не считают."""
    e = stack.engine
    await _campaign(e, status="PAUSED", budget="100000")
    await _campaign(e, status="ACTIVE", budget="30000")
    archived = await _campaign(e, status="PAUSED", budget="100000")
    assert (await stack.client.post(f"/campaigns/{archived}/archive")).status_code == 200

    r = await stack.client.get("/analytics/kpis")
    assert r.status_code == 200, r.text
    assert (r.json()["campaigns_count"], Decimal(r.json()["budget"])) == (2, Decimal("130000"))
    # конкретную архивную кампанию по-прежнему можно запросить явно
    r = await stack.client.get("/analytics/kpis", params={"campaign_id": str(archived)})
    assert (r.json()["campaigns_count"], Decimal(r.json()["budget"])) == (1, Decimal("100000"))


# ── B39: ML-лимиты при лежащем Redis ──────────────────────────────────────────
@pytest.fixture(scope="module")
def redis_url():
    url = os.environ.get("CM_IT_REDIS_URL")
    if url:
        yield url
        return
    pytest.importorskip("testcontainers")
    from testcontainers.redis import RedisContainer

    with RedisContainer("redis:7.2-alpine") as r:
        yield f"redis://{r.get_container_host_ip()}:{r.get_exposed_port(6379)}/0"


def _dead_redis_url() -> str:
    with socket.socket() as s:  # свободный порт — никто не слушает
        s.bind(("127.0.0.1", 0))
        return f"redis://127.0.0.1:{s.getsockname()[1]}/0"


async def test_ml_limits_put_with_redis_down_is_503_then_republished(stack, redis_url):
    from app.api.ml_limits import SNAPSHOT_KEY
    from app.scheduling import CampaignScheduler
    from prometheus_client import REGISTRY
    from redis.asyncio import Redis

    live = Redis.from_url(redis_url, decode_responses=True)
    dead = Redis.from_url(_dead_redis_url(), decode_responses=True)
    await live.delete(SNAPSHOT_KEY)
    stack.app.state.redis = dead  # Redis «упал» после логина
    try:
        r = await stack.client.put(
            "/ml-limits",
            json={
                "global_enabled": False,
                "limits": [
                    {
                        "segment_bucket": "premium",
                        "min_rate": "4",
                        "max_rate": "11",
                        "daily_budget": "180000",
                    }
                ],
            },
        )
        assert r.status_code == 503, r.text
        assert r.json() == {
            "detail": "saved but not published to the serving path; " "it will be retried"
        }
        stored = (await stack.client.get("/ml-limits")).json()  # БД сохранила
        assert stored["global_enabled"] is False
        premium = next(x for x in stored["limits"] if x["segment_bucket"] == "premium")
        assert Decimal(premium["max_rate"]) == Decimal("11")

        def _failures():
            return (
                REGISTRY.get_sample_value(
                    "scheduler_job_failures_total", {"task": "republish-ml-limits"}
                )
                or 0
            )

        # планировщик с тем же лежащим Redis: задача падает, считается, живёт
        before = _failures()
        sched = CampaignScheduler(stack.engine, redis_client=dead, republish_seconds=1)
        sched.start()
        try:
            for _ in range(100):
                if _failures() >= before + 2:
                    break
                await asyncio.sleep(0.05)
        finally:
            sched.shutdown()
        assert _failures() >= before + 2  # повторяется, а не умирает
        assert await live.get(SNAPSHOT_KEY) is None

        # Redis вернулся — задача republish-ml-limits доставляет сохранённое
        sched = CampaignScheduler(stack.engine, redis_client=live, republish_seconds=1)
        sched.start()
        try:
            raw = None
            for _ in range(100):
                raw = await live.get(SNAPSHOT_KEY)
                if raw:
                    break
                await asyncio.sleep(0.05)
        finally:
            sched.shutdown()
        snap = json.loads(raw)
        assert snap["global_enabled"] is False
        assert snap["buckets"]["premium"] == {"min_rate": 4.0, "max_rate": 11.0, "enabled": True}
        assert 0 < await live.ttl(SNAPSHOT_KEY) <= 24 * 3600
    finally:
        await live.delete(SNAPSHOT_KEY)
        await live.aclose()
        await dead.aclose()


# ── эффект кампании: контрольная группа (миграция 028) ───────────────────────
async def _measured(engine, cid, *, buyers=(900, 100), extra="1000.00", margin="400.00") -> None:
    """Строка, какую пишет ночной ETL (services/etl/app/effect.py)."""
    await _sql(
        engine,
        "UPDATE cashback_campaigns SET control_share = 0.1 WHERE campaign_id = :cid",
        cid=cid,
    )
    await _sql(
        engine,
        """
        INSERT INTO campaign_effects (campaign_id, since, until, offered_clients, offered_buyers,
               offered_avg, control_clients, control_buyers, control_avg, extra_amount,
               extra_margin, cashback)
        VALUES (:cid, now() - interval '9 days', now(), 1800, :offered, 101, 200, :control, 100,
                :extra, :margin, 250)""",
        cid=cid,
        offered=buyers[0],
        control=buyers[1],
        extra=Decimal(extra),
        margin=Decimal(margin),
    )


async def _effect(stack, cid) -> dict:
    r = await stack.client.get(f"/campaigns/{cid}/stats")
    assert r.status_code == 200, r.text
    return r.json()["effect"]


async def test_effect_says_what_cashback_added(stack):
    e = stack.engine
    grew, no_control, just_launched = [await _campaign(e) for _ in range(3)]
    await _measured(e, grew)
    await _sql(
        e,
        "UPDATE cashback_campaigns SET control_share = 0.2 WHERE campaign_id = :cid",
        cid=just_launched,
    )

    effect = await _effect(stack, grew)
    assert effect["state"] == "positive"
    assert [Decimal(effect[k]) for k in ("extra_low", "extra_amount", "extra_high")] == [
        600,
        1000,
        1400,
    ]
    assert (effect["extra_per_ruble"], effect["break_even_pct"]) == (4.0, 25.0)  # 1000 на 250 ₽
    assert (effect["offered_clients"], effect["control_clients"]) == (1800, 200)

    assert (await _effect(stack, no_control))["state"] == "no_control"
    waiting = await _effect(stack, just_launched)
    assert (waiting["state"], Decimal(waiting["control_share"])) == ("collecting", Decimal("0.2"))
    missing = await stack.client.get(f"/campaigns/{uuid.uuid4()}/stats")
    assert missing.status_code == 404


@pytest.mark.parametrize(
    ("row", "state", "shown"),
    [
        ({"extra": "300.00"}, "unclear", True),  # меньше погрешности
        ({"extra": "-900.00"}, "negative", True),
        ({"buyers": (900, 49)}, "collecting", False),
        ({"buyers": (49, 900)}, "collecting", False),
    ],
)
async def test_effect_is_not_claimed_without_proof(stack, row, state, shown):
    e = stack.engine
    cid = await _campaign(e)
    await _measured(e, cid, **row)
    effect = await _effect(stack, cid)
    assert effect["state"] == state
    assert (effect["extra_amount"] is not None) is shown
    assert effect["extra_per_ruble"] is None and effect["break_even_pct"] is None


async def test_top_campaigns_ranks_only_proven_effects(stack):
    e = stack.engine
    good, best, unproven, unmeasured = [await _campaign(e) for _ in range(4)]
    await _measured(e, good)
    await _measured(e, best, extra="2000.00")
    await _measured(e, unproven, extra="300.00")
    top = await stack.client.get("/analytics/top-campaigns", params={"limit": 50})
    assert top.status_code == 200, top.text
    mine = {str(c) for c in (good, best, unproven, unmeasured)}
    ranked = [(r["campaign_id"], r["metric"]) for r in top.json() if r["campaign_id"] in mine]
    assert ranked == [(str(best), 8.0), (str(good), 4.0)]


async def test_control_share_is_set_before_the_launch(stack, launch):
    now = _now()
    body = {
        "name": "control",
        "target_segment_ids": [5],
        "cashback_rate": "5",
        "budget_total": "1000",
        "start_date": now.isoformat(),
        "end_date": (now + timedelta(days=5)).isoformat(),
        "mcc_codes": ["5411"],
    }
    created = await stack.client.post("/campaigns", json=body)
    assert created.status_code == 201, created.text
    url = f"/campaigns/{created.json()['campaign_id']}"
    assert created.json()["control_share"] == "0.10"  # по умолчанию эффект измеряется
    changed = await stack.client.patch(url, json={"control_share": "0.25"})
    assert (changed.status_code, changed.json()["control_share"]) == (200, "0.25")
    renamed = await stack.client.patch(url, json={"name": "still control"})
    assert renamed.json()["control_share"] == "0.25"
    for bad in ("0.51", "-0.1", "0.125"):
        r = await stack.client.patch(url, json={"control_share": bad})
        assert r.status_code == 422, r.text
    await launch(created.json()["campaign_id"])
    r = await stack.client.patch(url, json={"control_share": "0"})
    assert r.status_code == 409, r.text  # группы работающей кампании не меняются


async def test_audience_estimate_leaves_out_the_control_group(stack):
    e = stack.engine
    for _ in range(20):
        await _user(e, segment=77)
    r = await stack.client.get(
        "/campaigns/audience/estimate", params={"segment_ids": 77, "control_share": "0.1"}
    )
    assert r.status_code == 200, r.text
    assert (r.json()["in_control"], r.json()["estimated_users"]) == (2, 18)
    r = await stack.client.get("/campaigns/audience/estimate?control_share=0.6")
    assert r.status_code == 422
