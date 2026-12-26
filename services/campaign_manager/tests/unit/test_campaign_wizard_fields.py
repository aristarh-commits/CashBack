"""Unit tests for phase-22 campaign wizard fields.

Валидация схем (rfm_min≤rfm_max, daily_limit≤budget_total). Пауза кампании
по daily_limit из планировщика убрана (этап C, B22): лимит соблюдают
eligible_campaigns и транзакция начисления — см. test_scheduling_jobs.py.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.api.campaigns import merged_draft
from app.schemas import CampaignCreate, CampaignUpdate
from fastapi import HTTPException
from pydantic import ValidationError

_BASE = dict(
    name="Test",
    target_segment_ids=[9, 10],
    cashback_rate="5.0",
    budget_total="1000000",
    start_date="2026-06-01T00:00:00Z",
    end_date="2026-06-30T23:59:59Z",
    allowed_channels=["ONLINE"],
    mcc_codes=["5411"],
)


# ── schema validation ─────────────────────────────────────────────────────────
def test_create_accepts_wizard_fields():
    c = CampaignCreate(
        **_BASE,
        daily_limit="50000",
        auto_pause=False,
        rfm_min=2,
        rfm_max=4,
        min_tx_amounts={"5411": "700"},
    )
    assert c.daily_limit == 50000
    assert c.auto_pause is False
    assert c.min_tx_amounts["5411"] == 700


def test_create_rejects_rfm_inverted():
    with pytest.raises(ValidationError, match="rfm_min must be"):
        CampaignCreate(**_BASE, rfm_min=5, rfm_max=2)


@pytest.mark.parametrize("field", ["max_cashback_per_purchase", "max_cashback_per_month"])
def test_cashback_cap_is_positive_or_absent(field):
    assert getattr(CampaignCreate(**_BASE), field) is None
    assert getattr(CampaignCreate(**_BASE, **{field: "0.01"}), field) == Decimal("0.01")
    with pytest.raises(ValidationError):
        CampaignCreate(**_BASE, **{field: "0"})


def test_create_rejects_purchase_cap_over_the_monthly_one():
    equal = CampaignCreate(**_BASE, max_cashback_per_purchase="500", max_cashback_per_month="500")
    assert equal.max_cashback_per_month == 500
    with pytest.raises(ValidationError, match="must not exceed max_cashback_per_month"):
        CampaignCreate(**_BASE, max_cashback_per_purchase="501", max_cashback_per_month="500")


def test_create_rejects_daily_limit_over_budget():
    with pytest.raises(ValidationError, match="daily_limit must not exceed"):
        CampaignCreate(**_BASE, daily_limit="2000000")  # > budget 1M


def test_create_rejects_rfm_out_of_range():
    with pytest.raises(ValidationError):
        CampaignCreate(**_BASE, rfm_min=0)  # квантили 1..5
    with pytest.raises(ValidationError):
        CampaignCreate(**_BASE, rfm_max=6)


def _draft_row(**over) -> SimpleNamespace:
    draft = CampaignCreate(**{**_BASE, **over}).model_dump()
    return SimpleNamespace(**draft)


def test_patch_is_checked_on_the_merged_draft():
    """B37: rfm_max=1 сам по себе верен, но в черновике уже rfm_min=5."""
    with pytest.raises(HTTPException) as err:
        merged_draft(_draft_row(rfm_min=5), {"5411": None}, CampaignUpdate(rfm_max=1))
    assert err.value.status_code == 422
    assert err.value.detail == "rfm_min must be ≤ rfm_max"
    draft = merged_draft(
        _draft_row(rfm_min=5),
        {"5411": None},
        CampaignUpdate(rfm_min=1, rfm_max=3, daily_limit="10"),
    )
    assert (draft.rfm_min, draft.rfm_max, draft.daily_limit) == (1, 3, 10)


def test_patch_null_in_required_field_is_422():
    with pytest.raises(HTTPException) as err:
        merged_draft(_draft_row(), {"5411": None}, CampaignUpdate(name=None))
    assert err.value.detail.startswith("name: ")


def test_patch_keeps_own_category_minimums():
    row = _draft_row(min_transaction_amount="100")
    draft = merged_draft(
        row,
        {"5411": Decimal("700"), "5812": Decimal("100")},
        CampaignUpdate(min_transaction_amount="50"),
    )
    # у 5812 минимум был общим — он и меняется вслед за общим
    assert draft.min_tx_amounts == {"5411": 700}
    assert draft.min_transaction_amount == 50
