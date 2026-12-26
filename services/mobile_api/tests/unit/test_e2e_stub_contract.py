"""Стаб mobile_api для браузерных тестов отвечает по схемам сервиса.

frontend/e2e/stub_mobile.py заменяет сервис в E2E страницы клиента. Схему
поменяли, а стаб нет — упадёт этот тест, а не страница у клиента. Лишнее поле
тоже расхождение: страница могла бы на него опереться.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from app import schemas
from app.api import demo
from pydantic import BaseModel

_STUB = Path(__file__).resolve().parents[4] / "frontend" / "e2e" / "stub_mobile.py"


@pytest.fixture()
def stub():
    if not _STUB.exists():
        pytest.skip(f"stub not found at {_STUB}")
    spec = importlib.util.spec_from_file_location("e2e_stub_mobile", _STUB)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # сервер стартует только под __main__
    return module


def _same_fields(model: BaseModel, payload: dict) -> None:
    """Все поля схемы на месте и ни одного чужого, во вложенных тоже."""
    assert set(payload) == set(type(model).model_fields), type(model).__name__
    for name, value in payload.items():
        parsed = getattr(model, name)
        for part, raw in zip(parsed, value, strict=True) if isinstance(value, list) else ():
            if isinstance(part, BaseModel):
                _same_fields(part, raw)


@pytest.mark.parametrize(
    ("answer", "schema"),
    [
        ("recommendations", schemas.MobileRecommendationsResponse),
        ("offers", schemas.CustomerOffersResponse),
        ("balance", schemas.CashbackBalance),
        ("history", schemas.CashbackHistoryResponse),
        ("notifications", schemas.MobileNotificationsResponse),
        ("categories", schemas.CashbackCategoriesResponse),
        ("demo_customers", demo.DemoCustomersResponse),
        ("demo_login", demo.DemoLoginResponse),
    ],
)
def test_answers_match_the_service(stub, answer, schema):
    payload = getattr(stub, answer)()
    _same_fields(schema.model_validate(payload), payload)


@pytest.mark.parametrize("action", ["ACCEPTED", "SNOOZE", "DECLINED"])
def test_response_to_an_offer_matches_the_service(stub, action):
    code, payload = stub.respond(stub.OLD_BOOKS, action)
    assert code == 200
    _same_fields(schemas.RespondResponse.model_validate(payload), payload)


def test_categories_are_the_ones_the_service_offers(stub):
    from app.mcc_registry import OFFERED_CATEGORIES

    for mcc, name in stub.CATEGORIES:
        assert OFFERED_CATEGORIES[mcc].name == name
