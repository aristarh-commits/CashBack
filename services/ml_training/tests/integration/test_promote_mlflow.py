"""B44: промоушен и откат против настоящего MLflow (файловый реестр).

Unit-тесты (tests/unit/test_promote.py) идут на двойнике реестра; здесь —
что двойник не расходится с API MLflow: фильтры search_model_versions,
стадии, теги версий, archive_existing_versions.
"""

from __future__ import annotations

import numpy as np
import pytest

pytestmark = pytest.mark.integration

GRID = np.linspace(0.0, 1.0, 101)
RNG = np.random.default_rng(11)


def _quantiles() -> dict[str, list[float]]:
    return {
        "recency_days": [float(v) for v in np.quantile(RNG.poisson(5, 4000), GRID)],
        "freq_5411": [float(v) for v in np.quantile(RNG.poisson(0.4, 4000), GRID)],
    }


@pytest.fixture()
def registry(tmp_path, monkeypatch):
    import mlflow
    from app import promote_model as pm

    monkeypatch.chdir(tmp_path)  # артефакты без сервера MLflow пишет в ./mlruns
    uri = f"sqlite:///{tmp_path}/mlflow.db"
    mlflow.set_tracking_uri(uri)
    mlflow.set_experiment("it_promote")
    monkeypatch.setattr(pm, "push_ml_metrics", lambda **kw: True)
    yield uri
    mlflow.set_tracking_uri("")


def _run(auc: float, *, quantiles: bool = True) -> str:
    import mlflow
    from app.promote_model import MODEL_NAME

    with mlflow.start_run() as run:
        mlflow.log_metric("cv_roc_auc", auc)
        if quantiles:
            mlflow.log_dict(_quantiles(), "feature_quantiles.json")
        mlflow.log_text("artifact_path: model\n", "model/MLmodel")
    mlflow.register_model(f"runs:/{run.info.run_id}/model", MODEL_NAME)
    return run.info.run_id


def _production(uri: str) -> list[str]:
    from app.promote_model import MODEL_NAME, _production_versions
    from mlflow.tracking import MlflowClient

    return [str(v.version) for v in _production_versions(MlflowClient(uri), MODEL_NAME)]


def test_promotion_chain_and_rollback_on_real_registry(registry):
    from app.promote_model import evaluate_and_promote, rollback_to_previous

    r1 = _run(0.70)
    assert evaluate_and_promote(r1, tracking_uri=registry).promoted
    assert _production(registry) == ["1"]

    r2 = _run(0.701)  # delta < 0.005
    d = evaluate_and_promote(r2, tracking_uri=registry)
    assert (d.promoted, d.reason) == (False, "auc_delta_too_small")
    assert d.max_psi is not None and d.max_psi < 0.2  # дискретные признаки — не дрейф

    r3 = _run(0.75)
    d = evaluate_and_promote(r3, tracking_uri=registry)
    assert (d.promoted, d.version, d.previous_version) == (True, "3", "1")
    assert _production(registry) == ["3"]  # v1 архивирована

    r4 = _run(0.80, quantiles=False)
    d = evaluate_and_promote(r4, tracking_uri=registry)
    assert (d.promoted, d.reason) == (False, "candidate_quantiles_missing")

    assert rollback_to_previous(tracking_uri=registry) == "1"
    assert _production(registry) == ["1"]


def test_two_production_versions_are_collapsed(registry):
    from app.promote_model import MODEL_NAME, evaluate_and_promote
    from mlflow.tracking import MlflowClient

    client = MlflowClient(registry)
    for run_id in (_run(0.70), _run(0.71)):
        version = client.search_model_versions(f"run_id='{run_id}'")[0].version
        client.transition_model_version_stage(
            MODEL_NAME, version, "Production", archive_existing_versions=False
        )
    assert _production(registry) == ["2", "1"]

    d = evaluate_and_promote(_run(0.80), tracking_uri=registry)
    assert d.promoted and d.previous_version == "2"
    assert _production(registry) == ["3"]
