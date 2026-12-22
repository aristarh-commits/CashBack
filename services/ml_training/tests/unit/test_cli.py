"""CLI: коды выхода и JSON промоушена/отката (B44)."""
from __future__ import annotations

import json

from app import cli, promote_model
from click.testing import CliRunner


def test_promote_reports_reason_and_exits_2_when_refused(monkeypatch):
    seen: dict = {}

    def fake(run_id, **kw):
        seen.update(kw, run_id=run_id)
        return promote_model.PromotionDecision(False, "auc_delta_too_small")

    monkeypatch.setattr(promote_model, "evaluate_and_promote", fake)
    monkeypatch.setenv("ML_MIN_CV_AUC", "0.7")
    res = CliRunner().invoke(cli.cli, ["promote", "--run-id", "r9"])
    assert res.exit_code == 2
    assert json.loads(res.output) == {"run_id": "r9", "promoted": False,
                                      "reason": "auc_delta_too_small", "version": None}
    assert seen["min_auc"] == 0.7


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
