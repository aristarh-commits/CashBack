"""B44: promote_if_better — fail-closed, без двух Production-версий,
откат только после неудачного промоушена.

MLflow-реестр подменён in-memory двойником (стадии версий, артефакты,
теги, инъекция сбоев) — проверяется итоговое состояние реестра, а не
только аргументы вызовов.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from app import promote_model as pm

MODEL = pm.MODEL_NAME
GRID = np.linspace(0.0, 1.0, 101)


def _q(sample) -> list[float]:
    return [float(v) for v in np.quantile(sample, GRID)]


RNG = np.random.default_rng(3)
STABLE = {
    "recency_days": _q(RNG.poisson(5, 5000)),
    "freq_5411": _q(RNG.poisson(0.4, 5000)),  # дискретный, много нулей
    "amt_5411": _q(np.where(RNG.random(5000) < 0.8, 0, RNG.normal(900, 200, 5000))),
}
SAME = {
    "recency_days": _q(RNG.poisson(5, 5000)),
    "freq_5411": _q(RNG.poisson(0.4, 5000)),
    "amt_5411": _q(np.where(RNG.random(5000) < 0.8, 0, RNG.normal(900, 200, 5000))),
}
DRIFTED = {**SAME, "recency_days": _q(RNG.poisson(25, 5000))}


@dataclass
class Version:
    name: str
    version: str
    run_id: str
    current_stage: str = "None"
    tags: dict = field(default_factory=dict)


class FakeRegistry:
    """MlflowClient-двойник с семантикой archive_existing_versions."""

    def __init__(self) -> None:
        self.runs: dict[str, dict] = {}
        self.versions: list[Version] = []
        self.fail_transition_of: set[str] = set()
        self.fail_search = False
        self.leave_old_production = False  # сбой: архивирование не сработало
        self.transitions: list[tuple[str, str]] = []

    # --- setup ----------------------------------------------------------
    def add(
        self,
        run_id: str,
        *,
        auc: float | None,
        quantiles: dict | None,
        stage: str = "None",
        name: str = MODEL,
    ) -> Version:
        self.runs[run_id] = {
            "metrics": {} if auc is None else {"cv_roc_auc": auc},
            "quantiles": quantiles,
        }
        v = Version(name, str(len(self.versions) + 1), run_id, stage)
        self.versions.append(v)
        return v

    def stage_of(self, version: str) -> str:
        return next(v.current_stage for v in self.versions if v.version == version)

    def production(self) -> list[str]:
        return [
            v.version for v in self.versions if v.name == MODEL and v.current_stage == "Production"
        ]

    # --- MlflowClient API ------------------------------------------------
    def get_run(self, run_id: str):
        return SimpleNamespace(data=SimpleNamespace(metrics=self.runs[run_id]["metrics"]))

    def search_model_versions(self, flt: str):
        if self.fail_search:
            raise ConnectionError("mlflow registry unavailable")
        key, _, value = flt.partition("=")
        value = value.strip("'")
        attr = "run_id" if key == "run_id" else "name"
        return [v for v in self.versions if getattr(v, attr) == value]

    def download_artifacts(self, run_id: str, path: str, dst: str) -> str:
        q = self.runs[run_id]["quantiles"]
        if q is None:
            raise FileNotFoundError(path)
        out = Path(dst) / path
        out.write_text(json.dumps(q))
        return str(out)

    def set_model_version_tag(self, name, version, key, value):
        next(v for v in self.versions if v.version == str(version)).tags[key] = value

    def transition_model_version_stage(self, name, version, stage, archive_existing_versions=False):
        version = str(version)
        self.transitions.append((version, stage))
        if version in self.fail_transition_of and stage == "Production":
            self.fail_transition_of.discard(version)
            raise ConnectionError("registry write failed")
        for v in self.versions:
            if v.name != name:
                continue
            if v.version == version:
                v.current_stage = stage
            elif (
                archive_existing_versions
                and v.current_stage == stage
                and not self.leave_old_production
            ):
                v.current_stage = "Archived"


@pytest.fixture()
def reg(monkeypatch):
    registry = FakeRegistry()
    monkeypatch.setattr(pm, "MlflowClient", lambda: registry)
    pushed: list[dict] = []
    monkeypatch.setattr(pm, "push_ml_metrics", lambda **kw: pushed.append(kw) or True)
    registry.pushed = pushed
    return registry


# ---------------------------------------------------------------------------
def test_first_model_is_promoted_and_archives_any_stray_production(reg):
    new = reg.add("r1", auc=0.74, quantiles=STABLE)
    d = pm.evaluate_and_promote("r1")
    assert (d.promoted, d.reason, d.version) == (True, "promoted", new.version)
    assert reg.production() == [new.version]
    assert reg.pushed[-1] == {"max_psi": None, "promoted": True, "model_version": "1"}


def test_better_candidate_replaces_production(reg):
    old = reg.add("r-old", auc=0.75, quantiles=STABLE, stage="Production")
    new = reg.add("r-new", auc=0.78, quantiles=SAME)
    d = pm.evaluate_and_promote("r-new")
    assert d.promoted and d.previous_version == old.version
    assert reg.production() == [new.version]
    assert reg.stage_of(old.version) == "Archived"
    assert new.tags[pm.PREVIOUS_TAG] == old.version
    assert d.max_psi is not None and d.max_psi < pm.PSI_THRESHOLD


def test_identical_discrete_features_do_not_block_promotion(reg):
    """Раньше PSI по квантилям давал ≈10 для одинаковых дискретных
    признаков (freq_*, amt_*) — промоушен блокировался навсегда."""
    reg.add("r-old", auc=0.75, quantiles=STABLE, stage="Production")
    reg.add("r-new", auc=0.79, quantiles=SAME)
    assert pm.evaluate_and_promote("r-new").promoted


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        (lambda r: r.add("r-new", auc=None, quantiles=SAME), "missing_metric"),
        (lambda r: r.add("r-new", auc=0.49, quantiles=SAME), "below_auc_floor"),
        (lambda r: r.add("r-new", auc=0.8, quantiles=None), "candidate_quantiles_missing"),
        (
            lambda r: r.add("r-new", auc=0.8, quantiles=SAME, name="other_model"),
            "no_registered_version",
        ),
    ],
    ids=["no-metric", "auc-floor", "no-quantiles", "other-model-version"],
)
def test_candidate_that_cannot_be_validated_is_refused(reg, setup, reason):
    old = reg.add("r-old", auc=0.6, quantiles=STABLE, stage="Production")
    setup(reg)
    d = pm.evaluate_and_promote("r-new")
    assert (d.promoted, d.reason) == (False, reason)
    assert reg.production() == [old.version]
    assert reg.pushed[-1]["promoted"] is False


@pytest.mark.parametrize("missing", ["auc", "quantiles"])
def test_production_without_baseline_is_not_replaced_blindly(reg, missing):
    """Раньше: нет квантилей у Production → PSI-гейт пропускался (fail-open)."""
    old = reg.add(
        "r-old",
        auc=None if missing == "auc" else 0.7,
        quantiles=None if missing == "quantiles" else STABLE,
        stage="Production",
    )
    reg.add("r-new", auc=0.9, quantiles=SAME)
    d = pm.evaluate_and_promote("r-new")
    assert (d.promoted, d.reason) == (False, "production_baseline_incomplete")
    assert reg.production() == [old.version]


def test_auc_gate_still_reports_psi(reg):
    reg.add("r-old", auc=0.75, quantiles=STABLE, stage="Production")
    reg.add("r-new", auc=0.751, quantiles=DRIFTED)
    d = pm.evaluate_and_promote("r-new")
    assert (d.promoted, d.reason) == (False, "auc_delta_too_small")
    assert d.max_psi > pm.PSI_THRESHOLD
    assert reg.pushed[-1] == {"max_psi": d.max_psi, "promoted": False}


def test_drifted_candidate_is_refused(reg):
    old = reg.add("r-old", auc=0.75, quantiles=STABLE, stage="Production")
    reg.add("r-new", auc=0.80, quantiles=DRIFTED)
    d = pm.evaluate_and_promote("r-new")
    assert (d.promoted, d.reason) == (False, "psi_above_threshold")
    assert reg.production() == [old.version]


def test_registry_error_is_raised_not_read_as_no_production(reg):
    """Раньше сбой поиска Production → «моделей ещё нет» → перевод с
    archive_existing_versions=False → две Production-версии."""
    reg.add("r-old", auc=0.75, quantiles=STABLE, stage="Production")
    reg.add("r-new", auc=0.80, quantiles=SAME)
    reg.fail_search = True
    with pytest.raises(ConnectionError):
        pm.evaluate_and_promote("r-new")
    reg.fail_search = False
    assert reg.production() == ["1"]
    assert reg.transitions == []


def test_failed_transition_restores_previous_production(reg):
    old = reg.add("r-old", auc=0.75, quantiles=STABLE, stage="Production")
    new = reg.add("r-new", auc=0.80, quantiles=SAME)
    reg.fail_transition_of = {new.version}
    with pytest.raises(pm.PromotionError):
        pm.evaluate_and_promote("r-new")
    assert reg.production() == [old.version]


def test_inconsistent_registry_after_promotion_is_rolled_back(reg):
    """Архивирование не сработало — в Production две версии: проверка
    после перевода ловит это и возвращает прежнюю."""
    old = reg.add("r-old", auc=0.75, quantiles=STABLE, stage="Production")
    new = reg.add("r-new", auc=0.80, quantiles=SAME)
    reg.leave_old_production = True
    with pytest.raises(pm.PromotionError, match="expected"):
        pm.evaluate_and_promote("r-new")
    reg.leave_old_production = False
    assert reg.production() == [old.version]
    assert reg.stage_of(new.version) == "Archived"


def test_two_production_versions_are_collapsed_by_the_next_promotion(reg):
    reg.add("r-a", auc=0.70, quantiles=STABLE, stage="Production")
    b = reg.add("r-b", auc=0.72, quantiles=STABLE, stage="Production")
    new = reg.add("r-new", auc=0.80, quantiles=SAME)
    d = pm.evaluate_and_promote("r-new")
    assert d.promoted and d.previous_version == b.version  # базой — новейшая
    assert reg.production() == [new.version]


def test_rollback_returns_to_the_tagged_previous_version(reg):
    v1 = reg.add("r1", auc=0.70, quantiles=STABLE)
    assert pm.evaluate_and_promote("r1").promoted
    reg.add("r2", auc=0.75, quantiles=SAME)
    assert pm.evaluate_and_promote("r2").promoted
    v3 = reg.add("r3", auc=0.80, quantiles=SAME)
    assert pm.evaluate_and_promote("r3").promoted
    # v1 → v2 → v3: откат ведёт по тегу предшественника — к v2, затем к v1
    # (а не к «новейшей Archived», которой после первого отката стала v3).
    assert pm.rollback_to_previous() == "2"
    assert reg.production() == ["2"]
    assert pm.rollback_to_previous() == v1.version
    assert reg.production() == [v1.version]
    assert reg.stage_of(v3.version) == "Archived"


def test_rollback_without_target_changes_nothing(reg):
    reg.add("r1", auc=0.7, quantiles=STABLE, stage="Production")
    assert pm.rollback_to_previous() is None
    assert reg.production() == ["1"]


def test_promote_if_better_wrapper_returns_bool(reg):
    reg.add("r1", auc=0.74, quantiles=STABLE)
    assert pm.promote_if_better("r1") is True


def test_floor_is_configurable(reg):
    reg.add("r1", auc=0.62, quantiles=STABLE)
    d = pm.evaluate_and_promote("r1", min_auc=0.7)
    assert (d.promoted, d.reason) == (False, "below_auc_floor")
    assert reg.production() == []
