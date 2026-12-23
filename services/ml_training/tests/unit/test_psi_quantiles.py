"""Unit tests for quantile-sketch PSI (phase 18)."""

from __future__ import annotations

import numpy as np
import pytest
from app.psi import (
    compute_psi_from_quantiles,
    compute_psi_per_feature_from_quantiles,
)

GRID = np.linspace(0.0, 1.0, 101)


def _quantiles(sample: np.ndarray) -> list[float]:
    return [float(v) for v in np.quantile(sample, GRID)]


def test_identical_distributions_have_near_zero_psi():
    rng = np.random.default_rng(42)
    a = _quantiles(rng.normal(100, 15, 20_000))
    b = _quantiles(rng.normal(100, 15, 20_000))
    assert compute_psi_from_quantiles(a, b) < 0.02


def test_shifted_distribution_exceeds_threshold():
    rng = np.random.default_rng(42)
    ref = _quantiles(rng.normal(100, 15, 20_000))
    cur = _quantiles(rng.normal(140, 15, 20_000))  # сдвиг ~2.7σ
    assert compute_psi_from_quantiles(ref, cur) > 0.2


def test_constant_features_do_not_blow_up():
    const = [5.0] * 101
    assert compute_psi_from_quantiles(const, const) == 0.0


def test_per_feature_uses_common_columns_only():
    rng = np.random.default_rng(7)
    q = _quantiles(rng.normal(0, 1, 5_000))
    shifted = _quantiles(rng.normal(3, 1, 5_000))
    ref = {"a": q, "b": q, "only_ref": q}
    cur = {"a": q, "b": shifted, "only_cur": q}
    psi = compute_psi_per_feature_from_quantiles(ref, cur)
    assert set(psi) == {"a", "b"}
    assert psi["a"] < 0.02
    assert psi["b"] > 0.2


# ---------------------------------------------------------------------------
# B44: дискретные и нуле-инфлированные признаки (freq_*, amt_*)
# ---------------------------------------------------------------------------
def _samples(kind: str, rng, n: int = 20_000, shift: bool = False) -> np.ndarray:
    if kind == "poisson":
        return rng.poisson(1.5 if shift else 0.5, n).astype(float)
    if kind == "zero_inflated":
        zero = rng.random(n) < (0.5 if shift else 0.8)
        return np.where(zero, 0.0, rng.normal(500, 100, n))
    if kind == "binary":
        return (rng.random(n) < (0.6 if shift else 0.3)).astype(float)
    raise AssertionError(kind)


KINDS = ["poisson", "zero_inflated", "binary"]


@pytest.mark.parametrize("kind", KINDS)
def test_same_discrete_distribution_has_near_zero_psi(kind):
    """Раньше: Poisson(0.5) сам с собой → PSI ≈ 10.5 (порог 0.2) —
    промоушен блокировался навсегда, алерт дрейфа каждую неделю."""
    rng = np.random.default_rng(1)
    a = _quantiles(_samples(kind, rng))
    b = _quantiles(_samples(kind, rng))
    assert compute_psi_from_quantiles(a, b) < 0.02


@pytest.mark.parametrize("kind", KINDS)
def test_shift_of_discrete_distribution_is_detected(kind):
    rng = np.random.default_rng(2)
    ref = _quantiles(_samples(kind, rng))
    cur = _quantiles(_samples(kind, rng, shift=True))
    assert compute_psi_from_quantiles(ref, cur) > 0.2


def test_constant_feature_moving_to_another_value_is_drift():
    assert compute_psi_from_quantiles([5.0] * 101, [7.0] * 101) > 0.2


def test_quantile_psi_agrees_with_raw_sample_psi_on_continuous_data():
    """Для непрерывных признаков (все децили различны) — как и раньше."""
    from app.psi import compute_psi

    rng = np.random.default_rng(5)
    ref, cur = rng.normal(100, 15, 50_000), rng.normal(110, 15, 50_000)
    sketch = compute_psi_from_quantiles(_quantiles(ref), _quantiles(cur))
    assert abs(sketch - compute_psi(ref, cur)) < 0.02
