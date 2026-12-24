"""A/B-эксперимент в выдаче: порядок, число предложений, участие, отказоустойчивость."""

from __future__ import annotations

import uuid

import numpy as np
import pytest
from app import experiments
from app.experiments import MODEL_STRATEGY, deterministic_bucket, ranked

from tests.unit.fakes import POPULAR, USER_ID

EXPERIMENT = "00000000-0000-0000-0000-0000000000e1"
A, B = "00000000-0000-0000-0000-0000000000a1", "00000000-0000-0000-0000-0000000000b1"
BY_MODEL = ["5411", "5541", "5812"]  # порядок FakeModel


def _variants(strategy: str, params: dict | None = None, *, assigned: bool = True) -> list[dict]:
    """Обычная выдача и ``strategy``; клиент — во втором варианте."""
    return [
        {
            "experiment_id": EXPERIMENT,
            "variant_id": vid,
            "traffic_weight": weight,
            "strategy_class": name,
            "strategy_params": extra,
            "assigned": mine,
        }
        for vid, name, extra, weight, mine in (
            (A, MODEL_STRATEGY, None, 0.0, False),
            (B, strategy, params, 1.0, assigned),
        )
    ]


async def _serve(rec_app, mint, **params) -> dict:
    resp = await rec_app.client.get(
        f"/recommendations/{USER_ID}",
        params=params,
        headers={"Authorization": f"Bearer {mint(iss='mobile-api')}"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _mccs(body: dict) -> list[str]:
    return [it["mcc_code"] for it in body["recommendations"]]


# ── порядок ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("strategy", "expected"),
    [
        ("LightGBMRanker", ["c", "a", "b", "d"]),
        ("SVDRanker", ["a", "b", "c", "d"]),
        ("PopularityRanker", ["d", "b", "c", "a"]),  # нет в списке — в конце, по модели
        ("CashbackRateRanker", ["b", "c", "a", "d"]),  # равные ставки — по модели
    ],
)
def test_strategy_sets_the_order(strategy, expected):
    candidates = ["a", "b", "c", "d"]
    proba = np.array([0.5, 0.4, 0.9, 0.1])
    campaigns = {"a": {"cashback_rate": 5}, "b": {"cashback_rate": 7}, "c": {"cashback_rate": 5}}
    order = ranked(strategy, candidates, proba, campaigns, ["d", "b"])
    assert [candidates[i] for i in order] == expected
    assert strategy in experiments.RANKING_STRATEGIES


def test_bucket_is_the_same_as_in_campaign_manager():
    """То же число проверяет test_ab.py там: иначе assign и выдача назначили бы
    клиенту разные варианты."""
    assert deterministic_bucket(USER_ID, EXPERIMENT) == pytest.approx(0.4226982987020165, abs=1e-9)


# ── выдача ───────────────────────────────────────────────────────────────────
async def test_variant_changes_the_order_and_records_the_show(rec_app, mint):
    assert _mccs(await _serve(rec_app, mint)) == BY_MODEL
    assert rec_app.db.ab_writes == []
    await rec_app.redis.flushall()

    rec_app.db.experiment = _variants("PopularityRanker")
    body = await _serve(rec_app, mint)
    assert _mccs(body) == POPULAR
    # Порядок задала не модель: в её онлайн-CTR показ не идёт.
    assert body["model_version"] is None
    assert {row["model_version"] for row in rec_app.db.inserted[-3:]} == {None}

    [(table, who), (events, shown)] = rec_app.db.ab_writes
    assert (table, events) == ("ab_assignments", "ab_events")
    assert (str(who["uid"]), str(who["eid"]), str(who["vid"])) == (USER_ID, EXPERIMENT, B)
    assert [str(r) for r in shown["rids"]] == [
        it["recommendation_id"] for it in body["recommendations"]
    ]


async def test_new_customer_gets_a_variant_by_the_traffic_split(rec_app, mint):
    rec_app.db.experiment = _variants("PopularityRanker", assigned=False)  # 0 % / 100 %
    assert _mccs(await _serve(rec_app, mint)) == POPULAR


async def test_assigned_variant_outlives_the_split(rec_app, mint):
    rows = _variants("PopularityRanker", assigned=False)
    rows[0]["assigned"] = True  # доля 0 %, но клиент уже там
    rec_app.db.experiment = rows
    body = await _serve(rec_app, mint)
    assert _mccs(body) == BY_MODEL and body["model_version"] is not None
    assert str(rec_app.db.ab_writes[0][1]["vid"]) == A


@pytest.mark.parametrize(
    ("asked", "shown"),
    [
        ({"top_k": 3}, 2),  # вариант вместо обычного числа
        ({"top_k": 1}, 2),
        ({"top_k": 1, "limit": 1}, 1),  # приложению больше не нужно
        ({"top_k": 3, "limit": 3}, 2),
    ],
)
async def test_variant_sets_the_number_of_offers(rec_app, mint, asked, shown):
    rec_app.db.experiment = _variants(MODEL_STRATEGY, {"top_k": 2})
    body = await _serve(rec_app, mint, **asked)
    assert (_mccs(body), body["top_k"]) == (BY_MODEL[:shown], shown)


async def test_nothing_shown_is_not_a_participation(rec_app, mint):
    rec_app.db.experiment = _variants("SVDRanker")
    rec_app.db.campaigns.clear()
    assert _mccs(await _serve(rec_app, mint)) == []
    assert rec_app.db.ab_writes == []


async def test_explain_is_outside_the_experiment(rec_app, mint):
    rec_app.db.experiment = _variants("PopularityRanker")
    resp = await rec_app.client.get(
        f"/recommendations/{USER_ID}/explain",
        headers={"Authorization": f"Bearer {mint(iss='campaign-manager')}"},
    )
    assert _mccs(resp.json()) == BY_MODEL
    assert rec_app.db.ab_writes == []


@pytest.mark.parametrize(
    "broken",
    [
        ConnectionError("postgres is down"),
        _variants("BaselineStrategy"),  # черновик прежних версий
        _variants(MODEL_STRATEGY, {"top_k": 0}),
        _variants(MODEL_STRATEGY, {"top_k": "5"}),
    ],
)
async def test_broken_experiment_does_not_touch_serving(rec_app, mint, broken):
    rec_app.db.experiment = broken
    body = await _serve(rec_app, mint)
    assert _mccs(body) == BY_MODEL and body["model_version"] is not None
    assert rec_app.db.ab_writes == []


async def test_failed_record_does_not_lose_the_offers(rec_app, mint, monkeypatch):
    class _Down:
        def begin(self):
            raise ConnectionError("postgres is down")

    variant = experiments.Variant(EXPERIMENT, B, MODEL_STRATEGY)
    from datetime import UTC, datetime

    await experiments.record_impressions(
        _Down(), USER_ID, variant, [str(uuid.uuid4())], datetime.now(UTC)
    )
