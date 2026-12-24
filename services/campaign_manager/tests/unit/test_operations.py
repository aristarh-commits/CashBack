"""Страница «Операции»: пороги «просрочено» — те же, что у алертов."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

from app.api.operations import ETL_STAGE_OVERDUE, ML_TRAINING_OVERDUE, REQUEST_STUCK

ALERTS = Path(__file__).resolve().parents[4] / "infrastructure" / "prometheus" / "alerts.yml"


def _threshold(alert: str) -> timedelta:
    expr = re.search(
        rf"alert: {alert}\n(?:\s+#.*\n)*\s+expr: .*> (\d+) \* (\d+)\n", ALERTS.read_text("utf-8")
    )
    assert expr, f"порог {alert} не найден"
    return timedelta(seconds=int(expr[1]) * int(expr[2]))


def test_the_page_and_the_alerts_agree_on_what_is_overdue():
    assert _threshold("EtlStageOverdue") == ETL_STAGE_OVERDUE
    assert _threshold("ModelTrainingOverdue") == ML_TRAINING_OVERDUE
    assert _threshold("OperationRequestStuck") == REQUEST_STUCK
