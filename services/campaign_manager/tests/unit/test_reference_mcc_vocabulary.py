"""Справочник MCC админки — только категории, которые система умеет
рекомендовать (B52).

Кампания на MCC вне словаря модели и симулятора (так было с 5999, 5045,
5600, 5251, 5122) никогда не попадает в кандидаты рекомендаций, а симулятор
не порождает по ней транзакций. Словари сервисов сверяются по исходникам:
разъедутся — упадёт этот тест.
"""

from __future__ import annotations

import ast
from pathlib import Path

from app.reference_data import MCC_CATEGORIES, NOT_OFFERED_MCC

SERVICES = Path(__file__).resolve().parents[3]


def _assigned(path: Path, name: str):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        targets = (
            node.targets
            if isinstance(node, ast.Assign)
            else [node.target]
            if isinstance(node, ast.AnnAssign)
            else []
        )
        if any(getattr(t, "id", None) == name for t in targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {path}")


def test_reference_mccs_are_known_to_model_simulator_and_mobile():
    codes = {c["code"] for c in MCC_CATEGORIES}
    simulator = {
        str(m) for m in _assigned(SERVICES / "tx_simulator" / "app" / "simulator.py", "TOP30_MCC")
    }
    candidates = set(
        _assigned(SERVICES / "recommendation_api" / "app" / "candidate_gen.py", "POPULAR_FALLBACK")
    )
    mobile_src = (SERVICES / "mobile_api" / "app" / "mcc_registry.py").read_text("utf-8")

    assert len(MCC_CATEGORIES) == 12 and len(codes) == 12
    assert codes <= simulator, codes - simulator
    assert codes <= candidates, codes - candidates
    assert not [c for c in codes if f'"{c}": MccInfo(' not in mobile_src]


def test_categories_offered_to_nobody_are_the_same_everywhere():
    """Алкоголь, табак, азартные игры: разойдись списки — кампанию можно было бы
    создать, но не показать, или показать, но скрыть в приложении."""
    candidate_gen = SERVICES / "recommendation_api" / "app" / "candidate_gen.py"
    banned = set(NOT_OFFERED_MCC)
    assert banned == {"5921", "5993", "7995"}
    assert set(_assigned(candidate_gen, "NOT_OFFERED_MCC")) == banned
    mobile = SERVICES / "mobile_api" / "app" / "mcc_registry.py"
    assert set(_assigned(mobile, "NOT_OFFERED_MCC")) == banned
    assert not banned & {c["code"] for c in MCC_CATEGORIES}
    assert not banned & set(_assigned(candidate_gen, "POPULAR_FALLBACK"))
