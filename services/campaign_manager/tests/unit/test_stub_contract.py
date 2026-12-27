"""Контракт E2E-стаба против реальных Pydantic-схем сервиса (фаза 20).

frontend/e2e/stub_backend.py имитирует wire-формат campaign_manager для
браузерных тестов. Классическая гниль моков: бэкенд меняет схему, стаб
продолжает отдавать старую — E2E зеленеет на несуществующем API. Этот
тест валидирует каждый payload стаба соответствующей response-моделью:
переименование поля в schemas.py уронит CI, пока стаб не обновят.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from app.api.events import SseTokenResponse
from app.journal import ACTIONS, FIELDS, GROUPS
from app.reference_data import MCC_CATEGORIES
from app.schemas import (
    ABExperimentResponse,
    ABResults,
    AdminUserResponse,
    CampaignResponse,
    CampaignStats,
    ChannelStats,
    CustomerCard,
    CustomerErasure,
    DailyTrendResponse,
    FunnelResponse,
    KpiResponse,
    LoginCodeSetup,
    MccCategoryRef,
    MlCustomer,
    MlLimitsResponse,
    OperationRequest,
    OperationsOverview,
    SegmentMatrixCell,
    SegmentRef,
    StaffJournal,
    TokenPairResponse,
)

_STUB_PATH = Path(__file__).resolve().parents[3].parent / "frontend" / "e2e" / "stub_backend.py"


@pytest.fixture(scope="module")
def stub():
    if not _STUB_PATH.exists():
        pytest.skip(f"stub not found at {_STUB_PATH}")
    spec = importlib.util.spec_from_file_location("e2e_stub_backend", _STUB_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # серверы стартуют только под __main__
    return module


def test_campaigns_match_campaign_response(stub):
    for payload in stub.CAMPAIGNS:
        CampaignResponse.model_validate(payload)


def test_stats_match_campaign_stats(stub):
    for payload in stub.STATS.values():
        CampaignStats.model_validate(payload)


def test_funnel_matches_funnel_response(stub):
    FunnelResponse.model_validate(
        {
            "campaign_id": None,
            "period_days": 30,
            "steps": stub.FUNNEL_STEPS,
        }
    )


def test_matrix_matches_segment_matrix_cell(stub):
    for payload in stub.MATRIX:
        SegmentMatrixCell.model_validate(payload)


def test_trend_matches_daily_trend_response(stub):
    DailyTrendResponse.model_validate(
        {
            "campaign_id": None,
            "period_days": 30,
            "points": stub.TREND_POINTS,
        }
    )


def test_channels_match_channel_stats(stub):
    assert len(stub.CHANNELS) == 4
    for payload in stub.CHANNELS:
        ChannelStats.model_validate(payload)


def test_experiments_match_ab_schemas(stub):
    for exp in stub.EXPERIMENTS:
        ABExperimentResponse.model_validate(exp)
        ABResults.model_validate(stub.experiment_results(exp))


def test_admin_users_match_admin_user_response(stub):
    for user in stub.ADMIN_USERS:
        AdminUserResponse.model_validate(stub.public_user(user))


def test_ml_limits_match_ml_limits_response(stub):
    MlLimitsResponse.model_validate(stub.ML_LIMITS)


def test_journal_matches_the_real_words(stub):
    first = StaffJournal.model_validate(stub.staff_journal({}))
    assert first.more and len(first.actions) == 50
    for entry in stub.JOURNAL:
        assert ACTIONS[entry["action"]] == entry["title"]
        assert entry["action"].split(".")[0] in GROUPS[entry["group"]]
        for change in entry["changes"]:
            assert (change["label"], change["kind"]) in FIELDS.values()


def test_operations_match_operations_overview(stub):
    overview = OperationsOverview.model_validate(stub.operations_overview())
    assert overview.unpaid.items and overview.dead_letters.items and overview.quarantine.items
    assert overview.refund_debts.items
    for done in (True, False):
        OperationRequest.model_validate(
            stub.operation_request("unpaid", "close", "tx", "причина", "admin@bank.ru", done)
        )


def test_reference_segments_match_segment_ref(stub):
    assert len(stub.SEGMENTS_REF) == 5
    for payload in stub.SEGMENTS_REF:
        SegmentRef.model_validate(payload)


def test_reference_mcc_match_mcc_category_ref(stub):
    assert stub.MCC_REF == MCC_CATEGORIES
    for payload in stub.MCC_REF:
        MccCategoryRef.model_validate(payload)


def test_kpis_match_kpi_response(stub):
    KpiResponse.model_validate(stub.KPIS)


def test_ml_customers_match_ml_customer(stub):
    assert len(stub.ML_CUSTOMERS) >= 1
    for payload in stub.ML_CUSTOMERS:
        MlCustomer.model_validate(payload)


# Stage B: тела /auth/login|refresh|change-password и POST /events/token.
# Сравнение с model_dump() ловит и лишние/недостающие поля: у моделей есть
# значения по умолчанию, и голый model_validate их бы пропустил.
@pytest.mark.parametrize("must_change", [True, False])
def test_token_pair_matches_token_pair_response(stub, must_change):
    payload = stub.token_pair("access", "refresh", must_change)
    assert TokenPairResponse.model_validate(payload).model_dump() == payload


def test_login_code_setup_matches_its_schema(stub):
    payload = stub.login_code_setup("admin@bank.ru")
    assert LoginCodeSetup.model_validate(payload).model_dump() == payload


def test_sse_token_matches_sse_token_response(stub):
    payload = stub.sse_token_response("sse-token")
    assert SseTokenResponse.model_validate(payload).model_dump() == payload
    assert payload["expires_in"] == 60


def test_customer_card_matches_its_schema(stub):
    CustomerCard.model_validate(stub.CUSTOMER_CARD)
    for erasure in [*stub.ERASURES, stub.erasure_request("заявление", "admin@bank.ru")]:
        CustomerErasure.model_validate(erasure)
