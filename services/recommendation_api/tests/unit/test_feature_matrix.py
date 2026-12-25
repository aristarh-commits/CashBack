"""Матрица признаков выдачи: те же числа, что прежний расчёт через pandas."""

from __future__ import annotations

from decimal import Decimal

import numpy as np
import pandas as pd
import pytest
from app.api.recommendations import _build_feature_matrix

COLUMNS = ["recency_days", "mcc_code_int", "top_category", "is_active", "avg_amount", "absent"]
MCCS = ["5411", "5812", "не код"]


def _with_pandas(features: dict, mccs: list[str], columns: list[str]) -> np.ndarray:
    """Прежний расчёт: так же готовит признаки обучение (to_numeric, NaN → 0)."""
    rows = [{**{c: features.get(c, 0) for c in columns}, "mcc_code_int": mcc} for mcc in mccs]
    frame = pd.DataFrame(rows).reindex(columns=columns, fill_value=0)
    return frame.apply(pd.to_numeric, errors="coerce").fillna(0.0).astype("float32").to_numpy()


@pytest.mark.parametrize(
    "features",
    [
        {"recency_days": 3, "avg_amount": 1234.56, "is_active": True, "top_category": "5411"},
        {"recency_days": None, "avg_amount": float("nan"), "is_active": False},
        # Так числа выглядят в Redis после json.dumps(default=str).
        {"recency_days": "17", "avg_amount": "99.90", "top_category": "Продукты"},
        {"avg_amount": Decimal("10.25"), "recency_days": -1},
        {},
    ],
)
def test_same_numbers_as_before(features):
    matrix = _build_feature_matrix(features, MCCS, COLUMNS)
    assert matrix.dtype == np.float32
    expected = _with_pandas({k: _plain(v) for k, v in features.items()}, MCCS, COLUMNS)
    np.testing.assert_array_equal(matrix, expected)


def _plain(value):
    return float(value) if isinstance(value, Decimal) else value


def test_shape_without_a_model_and_without_the_category_column():
    assert _build_feature_matrix({"a": 1}, MCCS, []).shape == (3, 0)
    assert _build_feature_matrix({"a": 1}, MCCS, ["a"]).tolist() == [[1.0]] * 3
