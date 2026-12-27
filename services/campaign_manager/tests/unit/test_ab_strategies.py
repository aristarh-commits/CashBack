"""Стратегии A/B-вариантов: админка принимает ровно те, что исполняет выдача."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest
from app.api.ab_testing import experiment_results, patch_experiment_status
from app.models import ABExperiment, ABVariant
from app.scheduling import stop_finished_experiments
from app.schemas import ABStrategy, ABVariantCreate
from fastapi import HTTPException
from pydantic import ValidationError

from tests.unit.fakes import EMPLOYEE, FakeResult, journaled
from tests.unit.test_reference_mcc_vocabulary import _assigned

SERVICES = Path(__file__).resolve().parents[3]


def test_strategies_are_the_ones_serving_knows():
    serving = SERVICES / "recommendation_api" / "app" / "experiments.py"
    assert get_args(ABStrategy) == _assigned(serving, "RANKING_STRATEGIES")
    assert _assigned(serving, "MAX_OFFERS") == 20


@pytest.mark.parametrize(
    "bad",
    [
        {"strategy_class": "BaselineStrategy"},
        {"strategy_params": {"top_k": 0}},
        {"strategy_params": {"top_k": 21}},
        {"strategy_params": {"cashback_rate": 10}},  # ставку вариант не меняет
    ],
)
def test_variant_that_would_change_nothing_is_rejected(bad):
    good = {
        "name": "a",
        "traffic_weight": 0.5,
        "strategy_class": "SVDRanker",
        "strategy_params": {"top_k": 20},
    }
    ABVariantCreate(**good)
    with pytest.raises(ValidationError):
        ABVariantCreate(**{**good, **bad})


# ── запуск и результаты: решения вокруг SQL (сам SQL — test_ab_testing.py) ───
class _Scripted:
    """Сессия, отвечающая на запросы по порядку: списки строк — по одному на SELECT."""

    def __init__(self, exp, *answers):
        self.exp, self.answers = exp, list(answers)
        self.commits = 0
        self.added: list = []

    def add(self, obj):
        self.added.append(obj)

    async def get(self, _model, _pk):
        return self.exp

    async def execute(self, stmt, _params=None):
        if "pg_advisory_xact_lock" in str(stmt):
            return None
        return FakeResult(self.answers.pop(0))

    async def commit(self):
        self.commits += 1


def _exp(**kw) -> ABExperiment:
    now = datetime.now(UTC)
    fields = {
        "experiment_id": uuid.uuid4(),
        "name": "exp",
        "status": "DRAFT",
        "target_metric": "acceptance_rate",
        "start_date": now - timedelta(days=7),
        "end_date": None,
    }
    return ABExperiment(**{**fields, **kw})


def _variant(name: str = "a", strategy: str = "SVDRanker", params: dict | None = None, **kw):
    return ABVariant(
        variant_id=uuid.uuid4(),
        name=name,
        traffic_weight=0.5,
        strategy_class=strategy,
        strategy_params=params,
        **{"is_control": False, **kw},
    )


@pytest.mark.parametrize(
    ("exp", "variants", "running", "reason"),
    [
        ({"end_date": datetime(2020, 1, 1, tzinfo=UTC)}, [], [], "end_date"),
        ({}, [_variant(strategy="BaselineStrategy")], [], "BaselineStrategy"),
        ({}, [_variant(), _variant("b", params={"top_k": 99})], [], "'b'"),
        ({}, [_variant()], ["другой"], "'другой' is already running"),
        ({"status": "STOPPED"}, [], [], "cannot start"),
    ],
)
async def test_start_is_refused_with_a_reason(exp, variants, running, reason):
    session = _Scripted(_exp(**exp), variants, running)
    with pytest.raises(HTTPException) as refused:
        await patch_experiment_status(session.exp.experiment_id, "start", EMPLOYEE, session)
    assert refused.value.status_code == 409 and reason in refused.value.detail
    assert session.commits == 0 and session.exp.status != "ACTIVE"


async def test_start_counts_from_the_launch():
    session = _Scripted(_exp(), [_variant()], [], [])  # варианты, идущий, ответ
    await patch_experiment_status(session.exp.experiment_id, "start", EMPLOYEE, session)
    assert (session.exp.status, session.commits) == ("ACTIVE", 1)
    assert journaled(session) == ["experiment.started"]
    assert datetime.now(UTC) - session.exp.start_date < timedelta(minutes=1)


async def test_results_compare_customers_of_the_two_variants():
    control, treatment = _variant("old", is_control=True), _variant("new")

    def counted(*rows):
        return [SimpleNamespace(variant_id=v.variant_id, n=n, accepted=a) for v, n, a in rows]

    def spent(*rows):
        return [
            SimpleNamespace(variant_id=v.variant_id, offers=o, purchases=p, cashback=Decimal(c))
            for v, o, p, c in rows
        ]

    session = _Scripted(
        _exp(),
        [control, treatment],
        counted((control, 1000, 100), (treatment, 1000, 200)),
        spent((control, 0, 0, "0"), (treatment, 3000, 150, "900.50")),
    )
    got = await experiment_results(session.exp.experiment_id, None, session)
    assert (got.control.rate, got.treatment.rate, got.diff) == (0.1, 0.2, 0.1)
    assert (got.significance, got.winner) == ("significant", "treatment")
    assert (got.treatment.cashback, got.treatment.purchases) == (Decimal("900.50"), 150)
    assert got.control.cashback is None  # показы без предложений: расход неизвестен

    # Во втором варианте ещё никому ничего не показали.
    session.answers = [
        [control, treatment],
        counted((control, 5, 1)),
        spent((control, 5, 1, "3.00")),
    ]
    got = await experiment_results(session.exp.experiment_id, None, session)
    assert (got.treatment.n, got.treatment.rate, got.p_value, got.winner) == (0, 0.0, None, None)
    assert (got.treatment.cashback, got.control.cashback) == (0, Decimal("3.00"))


async def test_finished_experiments_are_stopped():
    class _Db:
        found: list[tuple] = [(uuid.uuid4(),)]

        @asynccontextmanager
        async def begin(self):
            yield self

        async def execute(self, _sql):
            return SimpleNamespace(fetchall=lambda: self.found)

    db = _Db()
    assert await stop_finished_experiments(db) == 1
    db.found = []
    assert await stop_finished_experiments(db) == 0
