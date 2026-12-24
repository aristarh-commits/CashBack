"""Integration: A/B-эксперименты на настоящем Postgres (этап D, B34).

* контроль — явная роль (``ab_variants.is_control``, миграция 010), а не
  первый по алфавиту: у «morning / evening» контролем был «evening», знак
  эффекта переворачивался;
* успех — назначение с конверсией, а не число событий (повторные CONVERSION
  давали долю > 1 → ``math.sqrt`` от отрицательного → 500);
* вердикт с направлением: значимо хуже — ``winner = control``;
* assign: новые участники — только в ACTIVE, параллельные назначения одного
  клиента — без IntegrityError, дубль имени эксперимента — 409;
* запуск: один эксперимент за раз, только со стратегиями, которые исполняет
  выдача; эксперимент со сроком останавливает планировщик.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from tests.integration.test_money_integrity import _accrual, _campaign, _sql, _user

pytestmark = pytest.mark.integration


def _payload(*variants, name: str | None = None) -> dict:
    """``variants`` — имена или (имя, is_control); веса — поровну."""
    out = []
    for v in variants:
        vname, control = (v, None) if isinstance(v, str) else v
        item = {
            "name": vname,
            "traffic_weight": 1 / len(variants),
            "strategy_class": "LightGBMRanker",
        }
        if control is not None:
            item["is_control"] = control
        out.append(item)
    return {
        "name": name or f"exp-{uuid.uuid4().hex[:8]}",
        "target_metric": "acceptance_rate",
        "start_date": datetime.now(UTC).isoformat(),
        "variants": out,
    }


async def _create(stack, *variants, status="ACTIVE", **kw) -> dict:
    r = await stack.client.post("/experiments", json=_payload(*variants, **kw))
    assert r.status_code == 201, r.text
    exp = r.json()
    if status != "DRAFT":
        # Идёт один эксперимент: прежний тест своего не остановил.
        await _sql(
            stack.engine, "UPDATE ab_experiments SET status = 'STOPPED' WHERE status = 'ACTIVE'"
        )
        r = await stack.client.patch(
            f"/experiments/{exp['experiment_id']}/status", params={"action": "start"}
        )
        assert r.status_code == 200, r.text
    if status == "STOPPED":
        r = await stack.client.patch(
            f"/experiments/{exp['experiment_id']}/status", params={"action": "stop"}
        )
        assert r.status_code == 200, r.text
    return exp


def _variant(exp: dict, name: str) -> str:
    return next(v["variant_id"] for v in exp["variants"] if v["name"] == name)


async def _participants(
    stack, exp: dict, variant: str, n: int, converted: int, *, conversions_each: int = 1
) -> None:
    """``n`` назначений варианта (у каждого — показ), у первых ``converted`` —
    по ``conversions_each`` конверсий."""
    await _sql(
        stack.engine,
        """
        WITH a AS (
            INSERT INTO ab_assignments (assignment_id, user_id, experiment_id, variant_id)
            SELECT uuid_generate_v4(), uuid_generate_v4(), CAST(:eid AS uuid),
                   CAST(:vid AS uuid)
              FROM generate_series(1, CAST(:n AS int))
            RETURNING assignment_id
        ), numbered AS (
            SELECT assignment_id, row_number() OVER () AS rn FROM a
        ), impressions AS (
            INSERT INTO ab_events (event_id, assignment_id, event_type, event_at)
            SELECT uuid_generate_v4(), assignment_id, 'IMPRESSION', now() FROM numbered
        )
        INSERT INTO ab_events (event_id, assignment_id, event_type, event_at)
        SELECT uuid_generate_v4(), assignment_id, 'CONVERSION', now()
          FROM numbered CROSS JOIN generate_series(1, CAST(:each AS int))
         WHERE rn <= :conv""",
        eid=exp["experiment_id"],
        vid=_variant(exp, variant),
        n=n,
        each=conversions_each,
        conv=converted,
    )


async def _results(stack, exp: dict, **params):
    return await stack.client.get(f"/experiments/{exp['experiment_id']}/results", params=params)


# ── контроль — явная роль ────────────────────────────────────────────────────
async def test_first_variant_is_the_control_even_against_the_alphabet(stack):
    exp = await _create(stack, "morning", "evening")
    assert [(v["name"], v["is_control"]) for v in exp["variants"]] == [
        ("morning", True),
        ("evening", False),
    ]
    await _participants(stack, exp, "morning", 40, 10)
    await _participants(stack, exp, "evening", 40, 4)
    body = (await _results(stack, exp)).json()
    assert (body["control"]["name"], body["treatment"]["name"]) == ("morning", "evening")
    assert body["diff"] == pytest.approx(-0.15)


async def test_explicit_control_and_listing_put_control_first(stack):
    exp = await _create(stack, "a-new", ("b-base", True))
    body = (await _results(stack, exp)).json()
    assert (body["control"]["name"], body["treatment"]["name"]) == ("b-base", "a-new")
    for got in (
        (await stack.client.get(f"/experiments/{exp['experiment_id']}")).json(),
        next(
            e
            for e in (await stack.client.get("/experiments")).json()
            if e["experiment_id"] == exp["experiment_id"]
        ),
    ):
        assert [v["name"] for v in got["variants"]] == ["b-base", "a-new"]


@pytest.mark.parametrize(
    "variants",
    [
        (("a", True), ("b", True)),  # два контроля
        ("same", "same"),  # одно имя дважды — раньше 500 (UNIQUE)
    ],
)
async def test_ambiguous_variants_are_rejected(stack, variants):
    r = await stack.client.post("/experiments", json=_payload(*variants))
    assert r.status_code == 422, r.text


async def test_duplicate_experiment_name_is_409(stack):
    name = f"dup-{uuid.uuid4().hex[:8]}"
    await _create(stack, "control", "treatment", name=name, status="DRAFT")
    r = await stack.client.post("/experiments", json=_payload("x", "y", name=name))
    assert r.status_code == 409, r.text


async def test_treatment_can_be_chosen_among_several_variants(stack):
    exp = await _create(stack, "control", "b", "c")
    await _participants(stack, exp, "control", 10, 1)
    await _participants(stack, exp, "c", 10, 6)
    by_default = (await _results(stack, exp)).json()
    assert by_default["treatment"]["name"] == "b"
    chosen = (await _results(stack, exp, treatment_id=_variant(exp, "c"))).json()
    assert (chosen["treatment"]["name"], chosen["treatment"]["successes"]) == ("c", 6)
    for wrong in (_variant(exp, "control"), str(uuid.uuid4())):
        assert (await _results(stack, exp, treatment_id=wrong)).status_code == 404


async def test_experiment_without_a_control_is_409_not_a_guess(stack):
    exp = await _create(stack, "control", "treatment")
    await _sql(
        stack.engine,
        "UPDATE ab_variants SET is_control = false " "WHERE experiment_id = :e",
        e=exp["experiment_id"],
    )
    assert (await _results(stack, exp)).status_code == 409


# ── успехи и вердикт ─────────────────────────────────────────────────────────
async def test_repeated_conversions_count_one_success_per_assignment(stack):
    exp = await _create(stack, "control", "treatment")
    await _participants(stack, exp, "control", 4, 3, conversions_each=3)
    await _participants(stack, exp, "treatment", 4, 1, conversions_each=5)
    r = await _results(stack, exp)
    assert r.status_code == 200, r.text  # раньше: rate > 1 → sqrt → 500
    body = r.json()
    assert (body["control"]["successes"], body["control"]["rate"]) == (3, 0.75)
    assert (body["treatment"]["successes"], body["treatment"]["rate"]) == (1, 0.25)


async def test_significantly_worse_treatment_is_not_a_win(stack):
    exp = await _create(stack, "control", "treatment")
    await _participants(stack, exp, "control", 150, 75)  # ≥ ab_min_observations
    await _participants(stack, exp, "treatment", 150, 15)
    body = (await _results(stack, exp)).json()
    assert body["significance"] == "significant"
    assert body["diff"] < 0
    assert body["winner"] == "control"


async def test_significantly_better_treatment_wins(stack):
    exp = await _create(stack, "control", "treatment")
    await _participants(stack, exp, "control", 150, 15)
    await _participants(stack, exp, "treatment", 150, 75)
    body = (await _results(stack, exp)).json()
    assert (body["significance"], body["winner"]) == ("significant", "treatment")


async def test_no_winner_without_significance(stack):
    exp = await _create(stack, "control", "treatment")
    await _participants(stack, exp, "control", 150, 50)
    await _participants(stack, exp, "treatment", 150, 52)
    body = (await _results(stack, exp)).json()
    assert body["significance"] != "significant"
    assert body["winner"] is None


# ── assign ───────────────────────────────────────────────────────────────────
async def _assign(stack, exp: dict, uid: uuid.UUID):
    return await stack.client.post(f"/experiments/{exp['experiment_id']}/assign/{uid}")


async def test_assign_only_into_an_active_experiment(stack):
    draft = await _create(stack, "control", "treatment", status="DRAFT")
    assert (await _assign(stack, draft, uuid.uuid4())).status_code == 409

    exp = await _create(stack, "control", "treatment")
    uid = uuid.uuid4()
    first = await _assign(stack, exp, uid)
    assert first.status_code == 200, first.text
    await stack.client.patch(
        f"/experiments/{exp['experiment_id']}/status", params={"action": "stop"}
    )
    # Уже назначенный клиент по-прежнему узнаёт свой вариант; новый — нет.
    again = await _assign(stack, exp, uid)
    assert (again.status_code, again.json()["variant_id"]) == (200, first.json()["variant_id"])
    assert (await _assign(stack, exp, uuid.uuid4())).status_code == 409


async def test_concurrent_assign_of_one_user_returns_one_variant(stack):
    exp = await _create(stack, "control", "treatment")
    uid = uuid.uuid4()
    answers = await asyncio.gather(*(_assign(stack, exp, uid) for _ in range(8)))
    assert [a.status_code for a in answers] == [200] * 8, [a.text for a in answers]
    assert len({a.json()["variant_id"] for a in answers}) == 1
    rows = await _sql(
        stack.engine,
        "SELECT count(*) FROM ab_assignments " "WHERE experiment_id = :e AND user_id = :u",
        e=exp["experiment_id"],
        u=uid,
    )
    assert rows == [(1,)]


async def test_assign_that_loses_the_race_returns_the_winners_variant(stack, monkeypatch):
    """Детерминированная гонка: чужое назначение появилось между проверкой и
    вставкой — раньше IntegrityError (uq_user_experiment) → 500."""
    from app.api import ab_testing

    exp = await _create(stack, "control", "treatment")
    uid = uuid.uuid4()
    winner = next(
        v["variant_id"] for v in exp["variants"] if v["variant_id"] != _bucketed(exp, uid)
    )
    await _sql(
        stack.engine,
        "INSERT INTO ab_assignments (user_id, experiment_id, variant_id) " "VALUES (:u, :e, :v)",
        u=uid,
        e=exp["experiment_id"],
        v=winner,
    )
    real = ab_testing._assignment_of
    calls = 0

    async def check_before_the_rival_commits(*args):
        nonlocal calls
        calls += 1
        return None if calls == 1 else await real(*args)

    monkeypatch.setattr(ab_testing, "_assignment_of", check_before_the_rival_commits)
    r = await _assign(stack, exp, uid)
    assert r.status_code == 200, r.text
    assert r.json()["variant_id"] == winner


def _bucketed(exp: dict, uid: uuid.UUID) -> str:
    """Вариант, который хэш-бакетинг выбрал бы для клиента."""
    from app.api.ab_testing import deterministic_bucket

    bucket = deterministic_bucket(str(uid), exp["experiment_id"])
    cumulative = 0.0
    for v in sorted(exp["variants"], key=lambda v: v["name"]):
        cumulative += v["traffic_weight"]
        if bucket < cumulative:
            return v["variant_id"]
    return exp["variants"][-1]["variant_id"]


# ── запуск и остановка ───────────────────────────────────────────────────────
async def _start(stack, exp: dict):
    return await stack.client.patch(
        f"/experiments/{exp['experiment_id']}/status", params={"action": "start"}
    )


async def test_only_one_experiment_runs(stack):
    from app.api.ab_testing import _START_LOCK_SQL
    from sqlalchemy import text

    first = await _create(stack, "a", "b")
    drafts = [await _create(stack, "a", "b", status="DRAFT") for _ in range(2)]
    refused = await _start(stack, drafts[0])
    assert refused.status_code == 409 and first["name"] in refused.json()["detail"]

    # Срок первого вышел: он уже не мешает, хотя его ещё не остановили.
    await _sql(
        stack.engine,
        "UPDATE ab_experiments SET end_date = now() WHERE experiment_id = :e",
        e=first["experiment_id"],
    )
    # Второй запуск ждёт, пока первый не закончится, и видит его результат.
    async with stack.engine.begin() as conn:
        await conn.execute(_START_LOCK_SQL)
        waiting = asyncio.create_task(_start(stack, drafts[0]))
        await asyncio.sleep(0.5)
        assert not waiting.done()
        await conn.execute(
            text("UPDATE ab_experiments SET status = 'ACTIVE' WHERE experiment_id = :e"),
            {"e": drafts[1]["experiment_id"]},
        )
    assert (await waiting).status_code == 409


async def test_scheduler_stops_an_experiment_when_its_time_is_over(stack):
    from app.scheduling import stop_finished_experiments

    exp = await _create(stack, "a", "b")
    assert await stop_finished_experiments(stack.engine) == 0  # без срока
    await _sql(
        stack.engine,
        "UPDATE ab_experiments SET end_date = now() WHERE experiment_id = :e",
        e=exp["experiment_id"],
    )
    assert await stop_finished_experiments(stack.engine) == 1
    got = (await stack.client.get(f"/experiments/{exp['experiment_id']}")).json()
    assert got["status"] == "STOPPED"


async def test_start_is_the_start_date_and_needs_time_left(stack):
    exp = await _create(stack, "a", "b", status="DRAFT")
    week_ago = "SET start_date = start_date - interval '7 days'"
    await _sql(
        stack.engine,
        "UPDATE ab_experiments SET status = 'STOPPED' WHERE status = 'ACTIVE'",
    )
    await _sql(
        stack.engine,
        f"UPDATE ab_experiments {week_ago}, end_date = now() WHERE experiment_id = :e",
        e=exp["experiment_id"],
    )
    assert (await _start(stack, exp)).status_code == 409
    await _sql(
        stack.engine,
        "UPDATE ab_experiments SET end_date = NULL WHERE experiment_id = :e",
        e=exp["experiment_id"],
    )
    started = await _start(stack, exp)
    assert started.status_code == 200, started.text
    age = datetime.now(UTC) - datetime.fromisoformat(started.json()["start_date"])
    assert age.total_seconds() < 60


@pytest.mark.parametrize(
    "legacy", ["strategy_class = 'BaselineStrategy'", "strategy_params = '{\"top_k\": 99}'"]
)
async def test_draft_that_serving_cannot_run_does_not_start(stack, legacy):
    exp = await _create(stack, "a", "b", status="DRAFT")
    await _sql(
        stack.engine,
        f"UPDATE ab_variants SET {legacy} WHERE variant_id = CAST(:v AS uuid)",
        v=_variant(exp, "b"),
    )
    refused = await _start(stack, exp)
    assert refused.status_code == 409 and "'b'" in refused.json()["detail"]


async def test_customer_who_saw_nothing_is_not_a_participant(stack):
    exp = await _create(stack, "control", "treatment")
    await _participants(stack, exp, "control", 5, 2)
    for event in (None, "CLICK"):
        uid = uuid.uuid4()
        assert (await _assign(stack, exp, uid)).status_code == 200
        if event:
            await _sql(
                stack.engine,
                "INSERT INTO ab_events (assignment_id, event_type) "
                "SELECT assignment_id, CAST(:t AS ab_event_type) FROM ab_assignments "
                "WHERE user_id = :u",
                t=event,
                u=uid,
            )
    body = (await _results(stack, exp)).json()
    assert body["control"]["n"] + body["treatment"]["n"] == 5


async def test_number_of_offers_is_kept_with_the_variant(stack):
    body = _payload("a", "b")
    body["variants"][1]["strategy_params"] = {"top_k": 3}
    created = await stack.client.post("/experiments", json=body)
    assert created.status_code == 201, created.text
    got = (await stack.client.get(f"/experiments/{created.json()['experiment_id']}")).json()
    assert {v["name"]: v["strategy_params"] for v in got["variants"]} == {
        "a": None,
        "b": {"top_k": 3},
    }


async def _shown(stack, exp: dict, variant: str, cid, *cashback: str | None) -> None:
    """Участник варианта: показ на каждое предложение, по некоторым — покупка."""
    e = stack.engine
    uid, aid = await _user(e), uuid.uuid4()
    await _sql(
        e,
        "INSERT INTO ab_assignments (assignment_id, user_id, experiment_id, variant_id) "
        "VALUES (:aid, :uid, CAST(:eid AS uuid), CAST(:vid AS uuid))",
        aid=aid,
        uid=uid,
        eid=exp["experiment_id"],
        vid=_variant(exp, variant),
    )
    for amount in cashback:
        await _accrual(e, uid, cid, amount or "1.00")
        if amount is None:  # принял, но не купил
            await _sql(
                e,
                "DELETE FROM cashback_accruals WHERE user_id = :uid AND cashback_amount = 1",
                uid=uid,
            )
    await _sql(
        e,
        "INSERT INTO ab_events (assignment_id, event_type, event_at, recommendation_id) "
        "SELECT :aid, CAST(kind AS ab_event_type), now(), recommendation_id "
        "  FROM recommendations, unnest(ARRAY['IMPRESSION', 'CONVERSION']) AS kind "
        " WHERE user_id = :uid",
        aid=aid,
        uid=uid,
    )


async def test_the_cost_of_a_variant_is_the_cashback_of_the_offers_it_showed(stack):
    exp = await _create(stack, "control", "treatment")
    other = await _create(stack, "control", "treatment")
    cid = await _campaign(stack.engine)
    await _shown(stack, exp, "control", cid, "50.00", "20.50", None)
    await _shown(stack, exp, "control", cid, None)
    await _shown(stack, exp, "treatment", cid, "7.00", "0.00")  # вторую вернули целиком
    await _shown(stack, other, "treatment", cid, "900.00")
    await _accrual(stack.engine, await _user(stack.engine), cid, "80.00")  # не участник

    body = (await _results(stack, exp)).json()
    cost = [
        (body[side]["n"], Decimal(body[side]["cashback"]), body[side]["purchases"])
        for side in ("control", "treatment")
    ]
    assert cost == [(2, Decimal("70.50"), 2), (1, Decimal("7.00"), 1)]


async def test_the_cost_is_unknown_when_impressions_have_no_offer(stack):
    """События до миграции 022: ноль здесь был бы неправдой."""
    exp = await _create(stack, "control", "treatment")
    await _participants(stack, exp, "control", 5, 2)
    body = (await _results(stack, exp)).json()
    assert body["control"]["n"] == 5 and body["control"]["cashback"] is None
    assert body["treatment"]["n"] == 0 and Decimal(body["treatment"]["cashback"]) == 0
