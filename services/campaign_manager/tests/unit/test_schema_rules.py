"""Правила схем, которые отвечают 422: шкала ставок, MCC, каналы, A/B, ML-лимиты."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from app.schemas import ABExperimentCreate, AdminUserUpdate, CampaignCreate, MlLimitItem
from pydantic import ValidationError

NOW = datetime(2026, 7, 1, tzinfo=UTC)
CAMPAIGN = {
    "name": "Лето",
    "target_segment_ids": [1],
    "cashback_rate": "5",
    "budget_total": "1000",
    "start_date": NOW,
    "end_date": NOW + timedelta(days=30),
    "mcc_codes": ["5411"],
}


def _tier(lo, hi, rate="5"):
    return {"min_amount": lo, "max_amount": hi, "rate": rate}


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"rate_tiers": [_tier("100", "100")]}, "max_amount must be greater"),
        ({"rate_tiers": [_tier("500", None), _tier("1000", None)]}, "must not overlap"),
        ({"rate_tiers": [_tier("0", "600"), _tier("500", None)]}, "must not overlap"),
        ({"allowed_channels": ["PIGEON"]}, "unknown channel"),
        ({"mcc_codes": ["54"]}, "must be 4 digits"),
        # Алкоголь, табак, азартные игры — и вместе с обычной категорией.
        ({"mcc_codes": ["5921"]}, "not offered for mcc_code '5921'"),
        ({"mcc_codes": ["5411", "5993"]}, "not offered for mcc_code '5993'"),
        ({"mcc_codes": ["7995"]}, "not offered for mcc_code '7995'"),
        ({"end_date": NOW}, "end_date must be strictly after"),
        ({"min_tx_amounts": {"5812": "10"}}, "not in mcc_codes"),
    ],
)
def test_campaign_is_rejected(over, message):
    with pytest.raises(ValidationError, match=message):
        CampaignCreate(**{**CAMPAIGN, **over})


def test_adjacent_tiers_in_any_order_and_repeated_mcc_are_fine():
    c = CampaignCreate(
        **{
            **CAMPAIGN,
            "mcc_codes": ["5411", "5812", "5411"],
            "rate_tiers": [_tier("500", None, "7"), _tier("0", "500")],
        }
    )
    assert c.mcc_codes == ["5411", "5812"]
    assert [t.rate for t in c.rate_tiers] == [7, 5]  # порядок клиента сохранён


def _experiment(*variants, **over):
    return ABExperimentCreate(
        **{
            "name": "e",
            "target_metric": "acceptance_rate",
            "start_date": NOW,
            "variants": [
                {"name": n, "traffic_weight": w, "strategy_class": "SVDRanker", **kw}
                for n, w, kw in variants
            ],
            **over,
        }
    )


def test_ab_first_variant_is_control_unless_told():
    exp = _experiment(("a", 0.5, {}), ("b", 0.5, {}))
    assert [v.is_control for v in exp.variants] == [True, False]
    exp = _experiment(("a", 0.5, {}), ("b", 0.5, {"is_control": True}))
    assert [v.is_control for v in exp.variants] == [False, True]


@pytest.mark.parametrize(
    ("variants", "over", "message"),
    [
        ([("a", 0.5, {}), ("b", 0.4, {})], {}, "sum to 1.0"),
        ([("a", 0.5, {}), ("a", 0.5, {})], {}, "unique"),
        ([("a", 0.5, {"is_control": True}), ("b", 0.5, {"is_control": True})], {}, "at most one"),
        ([("a", 0.5, {}), ("b", 0.5, {})], {"end_date": NOW}, "strictly after"),
        ([("a", 1.0, {})], {}, "at least 2"),
    ],
)
def test_ab_experiment_is_rejected(variants, over, message):
    with pytest.raises(ValidationError, match=message):
        _experiment(*variants, **over)


def test_admin_user_patch_rejects_null_and_unknown_role():
    with pytest.raises(ValidationError, match="must not be null"):
        AdminUserUpdate(role=None)
    with pytest.raises(ValidationError, match="unknown role"):
        AdminUserUpdate(role="ROOT")


def test_ml_limit_rejects_inverted_rates_and_unknown_risk():
    base = {
        "segment_bucket": "mass",
        "min_rate": "1",
        "max_rate": "7",
        "daily_budget": "10",
        "risk_level": "low",
        "auto_approve": True,
    }
    MlLimitItem(**base)
    with pytest.raises(ValidationError, match="must not exceed max_rate"):
        MlLimitItem(**{**base, "min_rate": "9"})
    with pytest.raises(ValidationError, match="unknown segment bucket"):
        MlLimitItem(**{**base, "segment_bucket": "vip"})
    with pytest.raises(ValidationError, match="unknown risk level"):
        MlLimitItem(**{**base, "risk_level": "extreme"})
