"""CLI: коды выхода и JSON промоушена/отката (B44)."""

from __future__ import annotations

import json

import pandas as pd
import pytest
from app import cli, promote_model, status
from click.testing import CliRunner


@pytest.fixture(autouse=True)
def noted(monkeypatch) -> list[tuple]:
    """Отметки в Postgres: (что отмечено, исход)."""
    seen: list[tuple] = []
    for name in ("note_training", "note_manual_promotion"):
        monkeypatch.setattr(
            status, name, lambda decision, dsn, _name=name: seen.append((_name, decision.reason))
        )
    return seen


def test_promote_reports_reason_and_exits_2_when_refused(monkeypatch, noted):
    seen: dict = {}

    def fake(run_id, **kw):
        seen.update(kw, run_id=run_id)
        return promote_model.PromotionDecision(False, "auc_delta_too_small")

    monkeypatch.setattr(promote_model, "evaluate_and_promote", fake)
    monkeypatch.setenv("ML_MIN_CV_AUC", "0.7")
    res = CliRunner().invoke(cli.cli, ["promote", "--run-id", "r9"])
    assert res.exit_code == 2
    assert json.loads(res.output) == {
        "run_id": "r9",
        "promoted": False,
        "reason": "auc_delta_too_small",
        "version": None,
    }
    assert seen["min_auc"] == 0.7
    assert noted == []  # отказ ручного промоушена исход обучения не меняет


def test_manual_promotion_settles_the_rejection(monkeypatch, noted):
    decision = promote_model.PromotionDecision(True, "promoted", version="6")
    monkeypatch.setattr(promote_model, "evaluate_and_promote", lambda run_id, **kw: decision)
    assert CliRunner().invoke(cli.cli, ["promote", "--run-id", "r9"]).exit_code == 0
    assert noted == [("note_manual_promotion", "promoted")]


def test_rollback_command(monkeypatch):
    monkeypatch.setattr(promote_model, "rollback_to_previous", lambda **kw: "4")
    res = CliRunner().invoke(cli.cli, ["rollback"])
    assert res.exit_code == 0 and json.loads(res.output) == {"production_version": "4"}

    monkeypatch.setattr(promote_model, "rollback_to_previous", lambda **kw: None)
    assert CliRunner().invoke(cli.cli, ["rollback"]).exit_code == 2


def test_promotion_error_fails_the_job(monkeypatch):
    def boom(run_id, **kw):
        raise promote_model.PromotionError("restored v3")

    monkeypatch.setattr(promote_model, "evaluate_and_promote", boom)
    res = CliRunner().invoke(cli.cli, ["promote", "--run-id", "r9"])
    assert res.exit_code != 0 and isinstance(res.exception, promote_model.PromotionError)


# ---------------------------------------------------------------------------
# Обучение: загрузчик и тренеры подменены, проверяется сам конвейер
# ---------------------------------------------------------------------------
@pytest.fixture()
def pipeline(monkeypatch):
    """Подделки загрузчика/тренеров; журнал шагов — в ``calls``."""
    from app import data_loader, svd_trainer, trainer

    calls: list = []
    state = {"rfm": pd.DataFrame({"user_id": ["u1"]}), "calls": calls}

    class Loader:
        def __init__(self, **kw):
            calls.append(("loader", kw["rfm_window_days"]))

        def load_rfm_for_svd(self):
            return state["rfm"]

        def build_pairs(self):
            return "X", "y"

    class Svd:
        def __init__(self, factors, iterations, mlflow_tracking_uri):
            calls.append(("svd_init", factors, iterations))

        def train(self, df, experiment="cashback_retrieval"):
            calls.append(("svd_train", len(df), experiment))
            return "svd-run"

    class Lgbm:
        registered_model_name = "ranker"

        def __init__(self, mlflow_tracking_uri):
            pass

        def train(self, X, y, experiment):
            calls.append(("lgbm_train", X, y, experiment))
            return "lgbm-run"

    monkeypatch.setattr(cli, "_ch_client", lambda: object())
    monkeypatch.setattr(data_loader, "TrainingDataLoader", Loader)
    monkeypatch.setattr(svd_trainer, "SVDPPTrainer", Svd)
    monkeypatch.setattr(trainer, "LGBMTrainer", Lgbm)
    monkeypatch.setattr(
        promote_model,
        "evaluate_and_promote",
        lambda run_id, **kw: calls.append(("promote", run_id))
        or promote_model.PromotionDecision(True, "ok", version="5"),
    )
    monkeypatch.setenv("RFM_WINDOW_DAYS", "30")
    monkeypatch.setenv("SVD_FACTORS", "8")
    monkeypatch.setenv("SVD_ITERATIONS", "3")
    return state


def _last_json(output: str) -> dict:
    return json.loads(output.strip().splitlines()[-1])


def test_train_all_promotes_the_run_it_trained(pipeline, noted):
    res = CliRunner().invoke(cli.cli, ["train-all"])
    assert res.exit_code == 0, res.output
    assert pipeline["calls"] == [
        ("loader", 30),
        ("svd_init", 8, 3),
        ("svd_train", 1, "cashback_retrieval"),
        ("lgbm_train", "X", "y", "cashback_ranker"),
        ("promote", "lgbm-run"),
    ]
    assert noted == [("note_training", "ok")]
    out = _last_json(res.output)
    assert (out["svd_run_id"], out["lgbm_run_id"], out["promoted"], out["version"]) == (
        "svd-run",
        "lgbm-run",
        True,
        "5",
    )


def test_train_all_without_rfm_skips_only_the_retrieval(pipeline):
    pipeline["rfm"] = pd.DataFrame()
    res = CliRunner().invoke(cli.cli, ["train-all"])
    assert res.exit_code == 0, res.output
    assert _last_json(res.output)["svd_run_id"] is None
    assert ("promote", "lgbm-run") in pipeline["calls"]


def test_failed_training_is_not_noted(pipeline, noted, monkeypatch):
    """Старая отметка и есть сигнал: алерт сработает по её возрасту."""

    def boom(run_id, **kw):
        raise promote_model.PromotionError("restored v3")

    monkeypatch.setattr(promote_model, "evaluate_and_promote", boom)
    assert CliRunner().invoke(cli.cli, ["train-all"]).exit_code != 0
    assert noted == []


def test_train_svdpp_and_lgbm_commands(pipeline):
    res = CliRunner().invoke(cli.cli, ["train-svdpp", "--experiment", "e1"])
    assert res.exit_code == 0 and _last_json(res.output)["run_id"] == "svd-run"
    assert ("svd_train", 1, "e1") in pipeline["calls"]
    res = CliRunner().invoke(cli.cli, ["train-lgbm"])
    assert res.exit_code == 0
    assert _last_json(res.output) == {"run_id": "lgbm-run", "model": "ranker"}

    pipeline["rfm"] = pd.DataFrame()  # ETL ещё не отработал — ошибка джоба
    assert CliRunner().invoke(cli.cli, ["train-svdpp"]).exit_code == 1


@pytest.mark.parametrize("secure", [False, True])
def test_clickhouse_connection_follows_the_settings(monkeypatch, secure):
    import clickhouse_connect

    seen: dict = {}
    monkeypatch.setattr(clickhouse_connect, "get_client", lambda **kw: seen.update(kw))
    if secure:
        monkeypatch.setenv("CLICKHOUSE_SECURE", "true")
        monkeypatch.setenv("TLS_CA_FILE", "/ca.crt")
    cli._ch_client()
    assert (seen["secure"], seen["ca_cert"]) == ((True, "/ca.crt") if secure else (False, None))
