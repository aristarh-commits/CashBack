"""Отметка об обучении: что считается браком и что бывает без Postgres."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from app import promote_model, status
from app.promote_model import PromotionDecision

README = Path(__file__).resolve().parents[4] / "README.md"


def _reasons() -> set[str]:
    source = Path(promote_model.__file__).read_text(encoding="utf-8")
    return set(re.findall(r'_refuse\(\s*"(\w+)"', source))


@pytest.mark.parametrize(
    ("promoted", "reason", "rejected"),
    [
        (True, "promoted", False),
        (False, "auc_delta_too_small", False),
        (False, "already_production", False),
        (False, "below_auc_floor", True),
        (False, "psi_above_threshold", True),
        (False, "production_baseline_incomplete", True),
    ],
)
def test_only_a_bad_model_is_a_rejection(promoted, reason, rejected):
    assert status.is_rejection(PromotionDecision(promoted, reason)) is rejected


def test_every_rejection_is_explained_in_the_readme():
    """Алерт ModelRejected называет причину и отправляет за ней в README."""
    reasons = _reasons()
    assert {"below_auc_floor", "auc_delta_too_small"} <= reasons
    assert set(status.NOT_A_REJECTION) <= reasons
    section = README.read_text(encoding="utf-8").split("### Переобучение модели", 1)[1]
    section = section.split("\n### ", 1)[0]
    explained = set(re.findall(r"`(\w+)`", section))
    assert reasons - {"already_production"} <= explained


def test_unreachable_postgres_does_not_fail_the_training():
    dsn = "postgresql+asyncpg://nobody:x@127.0.0.1:1/none"
    assert status.note_training(PromotionDecision(True, "promoted"), dsn) is False
