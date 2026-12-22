"""PSI по выборкам (compute_psi / по признакам): сдвиг виден, шум — нет."""
from __future__ import annotations

import numpy as np
import pandas as pd
from app.psi import compute_psi, compute_psi_per_feature

RNG = np.random.default_rng(1)


def test_same_distribution_is_near_zero_and_shift_is_large():
    ref = RNG.normal(0, 1, 5000)
    assert compute_psi(ref, RNG.normal(0, 1, 5000)) < 0.02
    assert compute_psi(ref, RNG.normal(1.5, 1, 5000)) > 0.25


def test_degenerate_samples_give_zero():
    assert compute_psi(np.array([]), np.array([1.0])) == 0.0
    assert compute_psi(np.array([np.nan]), np.array([1.0])) == 0.0
    assert compute_psi(np.full(10, 3.0), np.full(10, 3.0)) == 0.0


def test_per_feature_covers_common_numeric_columns():
    ref = pd.DataFrame({"x": RNG.normal(0, 1, 2000), "text": ["a"] * 2000, "only_ref": 1.0})
    cur = pd.DataFrame({"x": RNG.normal(2, 1, 2000), "text": ["b"] * 2000})
    psi = compute_psi_per_feature(ref, cur)
    assert set(psi) == {"x", "text"}
    assert psi["x"] > 0.25 and psi["text"] == 0.0           # нечисловая колонка — не дрейф
