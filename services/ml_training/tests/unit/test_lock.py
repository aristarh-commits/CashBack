"""The model is trained here and loaded by recommendation_api: the packages that
write and read it have the same versions in both lock files."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SERVICES = Path(__file__).resolve().parents[3]
SHARED = ("cloudpickle", "faiss-cpu", "lightgbm", "mlflow", "numpy", "pandas", "scipy", "shap")


def _pins(lock: Path) -> dict[str, str]:
    return dict(re.findall(r"^([a-z0-9-]+)==(\S+)", lock.read_text(encoding="utf-8"), re.M))


@pytest.mark.parametrize("name", SHARED)
def test_training_and_serving_pin_the_same_version(name):
    training = _pins(SERVICES / "ml_training" / "requirements.lock")
    serving = _pins(SERVICES / "recommendation_api" / "requirements.lock")
    assert training[name] == serving[name]


def test_the_tests_run_on_the_versions_of_the_image():
    image = _pins(SERVICES / "ml_training" / "requirements.lock")
    dev = _pins(SERVICES / "ml_training" / "requirements-dev.lock")
    assert image.items() <= dev.items()
