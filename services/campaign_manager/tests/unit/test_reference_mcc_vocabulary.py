"""Справочник MCC админки — ровно те категории, которые система предлагает.

Кампания на MCC вне набора выдачи (так было с 5999, 5045, 5600, 5251, 5122 —
B52) никогда не попадает в кандидаты рекомендаций; категория, которой нет в
справочнике, есть в приложении клиента, но кампанию на неё не создать. Списки
сервисов и фронтенда сверяются по исходникам: разъедутся — упадёт этот тест.
"""

from __future__ import annotations

import ast
import re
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


def test_every_category_is_in_the_wizard_the_offers_and_the_app():
    """Набор один: признаки модели без алкоголя, табака и азартных игр."""
    codes = [c["code"] for c in MCC_CATEGORIES]
    offered = _assigned(SERVICES / "recommendation_api" / "app" / "candidate_gen.py", "OFFERED_MCC")
    mobile_src = (SERVICES / "mobile_api" / "app" / "mcc_registry.py").read_text("utf-8")
    mobile = set(re.findall(r'^    "(\d{4})": MccInfo\(', mobile_src, re.M))
    features = set(_assigned(SERVICES / "etl" / "app" / "feature_eng.py", "TOP50_MCC"))

    assert len(codes) == len(set(codes)) == len(offered) == 47
    assert set(codes) == set(offered)
    assert mobile == features == set(codes) | set(NOT_OFFERED_MCC)


def test_frontend_has_the_same_directory():
    """Копия во фронтенде — для демо и для подписей, пока справочник не пришёл."""
    source = (SERVICES.parent / "frontend" / "src" / "data" / "mockData.ts").read_text("utf-8")
    block = source.split("export const MCC_CATEGORIES = [")[1].split("];")[0]
    copy = re.findall(r'\{ code: "(\d+)", name: "([^"]+)", icon: "([^"]+)" \}', block)
    assert copy == [(c["code"], c["name"], c["icon"]) for c in MCC_CATEGORIES]

    icons = (SERVICES.parent / "frontend/src/components/cashback/Icon.tsx").read_text("utf-8")
    assert not [c["icon"] for c in MCC_CATEGORIES if f'"{c["icon"]}":' not in icons]


def test_wizard_opens_with_categories_the_demo_stream_buys_in():
    """Первые 12 мастер показывает сразу; симулятор порождает по ним покупки."""
    simulator = _assigned(SERVICES / "tx_simulator" / "app" / "simulator.py", "TOP30_MCC")
    assert {c["code"] for c in MCC_CATEGORIES[:12]} <= {str(m) for m in simulator}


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
    assert not banned & set(_assigned(candidate_gen, "OFFERED_MCC"))
