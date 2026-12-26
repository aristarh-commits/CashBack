"""Эффект кампании: что добавил кэшбэк (миграция 028).

Группы сравнивает ночной ETL (services/etl/app/effect.py) и пишет в
``campaign_effects``; здесь по этим числам решается, что показать в админке."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas import CampaignEffect

# Меньше покупателей в любой из групп — погрешность не посчитать: распределение
# трат скошено, и одна крупная покупка решает всё.
MIN_BUYERS = 50

_EFFECTS_SQL = text(
    """
    SELECT c.campaign_id, c.name, c.control_share,
           e.computed_at, e.since, e.until,
           e.offered_clients, e.offered_buyers, e.offered_avg,
           e.control_clients, e.control_buyers, e.control_avg,
           e.extra_amount, e.extra_margin, e.cashback
      FROM cashback_campaigns c
      LEFT JOIN campaign_effects e USING (campaign_id)
     WHERE CAST(:campaign_id AS uuid) IS NULL
        OR c.campaign_id = CAST(:campaign_id AS uuid)
    """
)


@dataclass(frozen=True)
class MeasuredCampaign:
    campaign_id: uuid.UUID
    name: str
    effect: CampaignEffect


async def load_effects(
    session: AsyncSession, campaign_id: uuid.UUID | None = None
) -> list[MeasuredCampaign]:
    """Эффект одной кампании (нет такой — пустой список) или всех."""
    rows = (await session.execute(_EFFECTS_SQL, {"campaign_id": campaign_id})).mappings().all()
    return [MeasuredCampaign(r["campaign_id"], r["name"], campaign_effect(r)) for r in rows]


def _state(row: RowMapping) -> Literal["collecting", "unclear", "positive", "negative"]:
    if min(row["offered_buyers"], row["control_buyers"]) < MIN_BUYERS:
        return "collecting"
    if abs(row["extra_amount"]) <= row["extra_margin"]:
        return "unclear"
    return "positive" if row["extra_amount"] > 0 else "negative"


def campaign_effect(row: RowMapping) -> CampaignEffect:
    """``row`` — ``control_share`` кампании и её строка ``campaign_effects`` (или NULL'ы)."""
    share = Decimal(row["control_share"])
    if not share:
        return CampaignEffect(state="no_control")
    if row["computed_at"] is None:
        return CampaignEffect(state="collecting", control_share=share)

    effect = CampaignEffect(
        state=_state(row),
        control_share=share,
        **{
            field: row[field]
            for field in (
                "computed_at",
                "since",
                "until",
                "offered_clients",
                "offered_buyers",
                "offered_avg",
                "control_clients",
                "control_buyers",
                "control_avg",
                "cashback",
            )
        },
    )
    if effect.state == "collecting":
        return effect  # числа по горстке покупок только ввели бы в заблуждение
    extra, margin, cashback = row["extra_amount"], row["extra_margin"], row["cashback"]
    effect.extra_amount, effect.extra_low, effect.extra_high = extra, extra - margin, extra + margin
    if effect.state == "positive" and cashback > 0:
        effect.extra_per_ruble = round(float(extra / cashback), 2)
        effect.break_even_pct = round(float(cashback / extra * 100), 1)
    return effect
