"""Integration: A/B-эксперименты на настоящем Postgres (этап D, B34).

* контроль — явная роль (``ab_variants.is_control``, миграция 010), а не
  первый по алфавиту: у «morning / evening» контролем был «evening», знак
  эффекта переворачивался;
* успех — назначение с конверсией, а не число событий (повторные CONVERSION
  давали долю > 1 → ``math.sqrt`` от отрицательного → 500);
* вердикт с направлением: значимо хуже — ``winner = control``;
* assign: новые участники — только в ACTIVE, параллельные назначения одного
  клиента — без IntegrityError, дубль имени эксперимента — 409.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest

from tests.integration.test_money_integrity import _sql

pytestmark = pytest.mark.integration


def _payload(*variants, name: str | None = None) -> dict:
    """``variants`` — имена или (имя, is_control); веса — поровну."""
    out = []
    for v in variants:
        vname, control = (v, None) if isinstance(v, str) else v
        item = {
            "name": vname,
            "traffic_weight": 1 / len(variants),
            "strategy_class": f"{vname.title()}Strategy",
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
