"""Карточка клиента для поддержки: почему не пришёл кэшбэк.

``GET /customers/card?number=…`` — по номеру клиента в банке (``external_id``)
или по его UUID в системе: согласие, предложения, начисления с возвратами,
отказы с причинами, что ждёт разбора и какие кампании клиенту положены.

Право ``customers`` по умолчанию есть у ролей ADMIN и SUPPORT: здесь личные
данные. Каждый просмотр записывается в лог — кто и чью карточку открыл.

Покупок без предложения в отказах нет: transaction_listener их не хранит
(миграция 030). Поэтому рядом — предложения с датами: одно предложение — одна
покупка, сделанная после того, как его приняли, и до того, как оно истекло.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from typing import Annotated, Any
from zoneinfo import ZoneInfo

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session_dep
from app.rbac import require_permission
from app.reference_data import SEGMENT_NAMES
from app.schemas import (
    CustomerAccrual,
    CustomerCampaign,
    CustomerCard,
    CustomerMoney,
    CustomerOffer,
    CustomerRefusal,
    CustomerWaiting,
)
from app.security import AuthUser
from app.segments import bucket_of

log = structlog.get_logger("api.customers")

router = APIRouter(prefix="/customers", tags=["customers"])

ROWS_SHOWN = 50

# Исходы transaction_listener, которые он сохраняет в accrual_refusals; полноту
# держит тест.
REASONS = {
    "bad_offer": "Предложение клиента записано с ошибкой",
    "legacy_offer": "Предложение принято в старой версии системы",
    "offer_mismatch": "Предложение не относится к этой покупке",
    "offer_not_accepted": "Клиент не принял предложение",
    "accepted_after_purchase": "Предложение принято после покупки",
    "offer_expired": "К моменту покупки предложение истекло",
    "refunded": "Покупку вернули целиком",
    "not_eligible": "Кампания не подходила клиенту",
    "zero_cashback": "По правилам кампании кэшбэк равен нулю",
    "daily_limit_reached": "Кэшбэк не поместился в дневной лимит кампании",
    "budget_exhausted": "Кэшбэк не поместился в бюджет кампании",
}
# Коды campaign_refusals (миграция 030).
CAUSES = {
    "not_active": "кампания не активна",
    "not_started": "кампания ещё не началась",
    "ended": "кампания закончилась",
    "category": "категории нет в кампании",
    "amount": "сумма меньше минимальной",
    "segment": "сегмент клиента не входит в кампанию",
    "consent": "нет согласия на персональные предложения",
    "rfm": "оценка клиента (RFM) не подходит",
    "control_group": "клиент в контрольной группе кампании",
    "budget": "бюджет кампании выбран",
    "daily_limit": "дневной лимит кампании выбран",
    "monthly_cap": "клиент выбрал свой предел за месяц",
}

_CUSTOMER_SQL = text(
    """
    SELECT u.user_id, u.external_id, u.segment_id, u.rfm_score, u.created_at,
           c.status::text AS consent, c.created_at AS consent_at
      FROM users u
      LEFT JOIN LATERAL (
            SELECT uc.status, uc.created_at
              FROM user_consents uc
             WHERE uc.user_id = u.user_id AND uc.consent_type = 'personalised_cashback'
             ORDER BY uc.created_at DESC, uc.consent_id DESC
             LIMIT 1
      ) c ON true
     WHERE u.external_id = :number OR u.user_id = CAST(:user_id AS uuid)
     ORDER BY u.external_id = :number DESC
     LIMIT 1
    """
)
_EXCLUDED_SQL = text(
    "SELECT mcc_code::text FROM user_category_exclusions WHERE user_id = :uid ORDER BY mcc_code"
)
# Долг — та же сумма, что удерживает выплата и показывает mobile_api.
_MONEY_SQL = text(
    """
    SELECT COALESCE(sum(cashback_amount) FILTER (WHERE status = 'PENDING'), 0) AS pending,
           COALESCE(sum(COALESCE(paid_amount, cashback_amount))
                    FILTER (WHERE status = 'PAID'), 0) AS paid,
           COALESCE(sum(paid_amount - cashback_amount)
                    FILTER (WHERE paid_amount IS NOT NULL), 0) AS refund_debt
      FROM cashback_accruals
     WHERE user_id = :uid
    """
)
_ACCRUALS_SQL = text(
    """
    SELECT a.transaction_id, c.name AS campaign_name, a.mcc_code::text AS mcc_code,
           a.transaction_amount AS amount, a.cashback_amount AS cashback,
           CASE WHEN a.refunded_amount >= a.transaction_amount THEN 'CANCELLED'
                ELSE a.status::text END AS status,
           COALESCE(a.transaction_at, a.accrued_at) AS purchased_at, a.paid_at,
           a.paid_amount, a.refunded_amount, a.refunded_cashback,
           (SELECT max(r.refunded_at) FROM purchase_refunds r
             WHERE r.transaction_id = a.transaction_id) AS last_refund_at
      FROM cashback_accruals a
      JOIN cashback_campaigns c USING (campaign_id)
     WHERE a.user_id = :uid
     ORDER BY a.accrued_at DESC, a.accrual_id
     LIMIT :limit
    """
)
# Отказанную покупку могли оплатить позже: повтором или со страницы «Операции».
_REFUSALS_SQL = text(
    """
    SELECT r.transaction_id, c.name AS campaign_name, r.mcc_code, r.amount,
           r.transaction_at AS purchased_at, r.reason AS code, r.causes
      FROM accrual_refusals r
      LEFT JOIN cashback_campaigns c USING (campaign_id)
     WHERE r.user_id = :uid
       AND NOT EXISTS (SELECT 1 FROM cashback_accruals a
                        WHERE a.transaction_id = r.transaction_id)
     ORDER BY r.transaction_at DESC, r.transaction_id
     LIMIT :limit
    """
)
_WAITING_SQL = text(
    """
    SELECT 'unpaid' AS kind, u.transaction_id, u.found_at AS since
      FROM unpaid_purchases_open u
     WHERE u.user_id = :uid
     UNION ALL
    SELECT 'dead_letter', d.event ->> 'transaction_id', d.message_at
      FROM dead_letters_open d
     WHERE d.event ->> 'user_id' = CAST(:uid AS text)
     ORDER BY since DESC
     LIMIT :limit
    """
)
_OFFERS_SQL = text(
    """
    SELECT r.recommendation_id, c.name AS campaign_name, r.mcc_code::text AS mcc_code,
           c.cashback_rate, r.response_status::text AS status, r.generated_at AS offered_at,
           r.responded_at, r.expires_at, a.transaction_id AS used_by
      FROM recommendations r
      JOIN cashback_campaigns c USING (campaign_id)
      LEFT JOIN cashback_accruals a USING (recommendation_id)
     WHERE r.user_id = :uid
     ORDER BY r.generated_at DESC, r.recommendation_id
     LIMIT :limit
    """
)
_CAMPAIGNS_SQL = text(
    """
    SELECT campaign_id, name,
           campaign_refusals(campaign_id, :uid, NULL, NULL, now()) AS causes
      FROM cashback_campaigns
     WHERE status = 'ACTIVE' AND archived_at IS NULL
     ORDER BY name, campaign_id
    """
)


def _as_uuid(number: str) -> str | None:
    try:
        return str(uuid.UUID(number))
    except ValueError:
        return None


def _payout_date(row: dict[str, Any], tz: ZoneInfo, today: date) -> date | None:
    """Выплата — 1-го числа месяца после покупки, как в scheduling.py; срок
    прошёл, а кэшбэк ещё ждёт — придёт в ближайший час, то есть сегодня."""
    if row["status"] == "PAID":
        paid_at: datetime | None = row["paid_at"]
        return paid_at.astimezone(tz).date() if paid_at else None
    if row["status"] != "PENDING":
        return None
    purchased: date = row["purchased_at"].astimezone(tz).date()
    return max((purchased.replace(day=1) + timedelta(days=32)).replace(day=1), today)


@router.get("/card", response_model=CustomerCard)
async def customer_card(
    number: Annotated[str, Query(min_length=1, max_length=64)],
    session: AsyncSession = Depends(get_session_dep),
    viewer: AuthUser = Depends(require_permission("customers")),
) -> CustomerCard:
    number = number.strip()
    found = (
        (await session.execute(_CUSTOMER_SQL, {"number": number, "user_id": _as_uuid(number)}))
        .mappings()
        .first()
    )
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="customer not found")
    uid = found["user_id"]

    async def rows(sql: Any, **params: Any) -> list[dict[str, Any]]:
        result = await session.execute(sql, {"uid": uid, **params})
        return [dict(row) for row in result.mappings()]

    def causes(row: dict[str, Any]) -> dict[str, Any]:
        return {**row, "causes": [CAUSES.get(cause, cause) for cause in row["causes"]]}

    tz = ZoneInfo(get_settings().cashback_payout_timezone)
    today = datetime.now(tz).date()
    [money] = await rows(_MONEY_SQL)
    bucket = bucket_of(found["segment_id"])
    card = CustomerCard(
        user_id=uid,
        external_id=found["external_id"],
        segment=SEGMENT_NAMES.get(bucket) if bucket else None,
        rfm_score=found["rfm_score"],
        registered_at=found["created_at"],
        consent=found["consent"],
        consent_at=found["consent_at"],
        excluded_mcc=[row["mcc_code"] for row in await rows(_EXCLUDED_SQL)],
        money=CustomerMoney(**money),
        rows_shown=ROWS_SHOWN,
        accruals=[
            CustomerAccrual(**row, payout_date=_payout_date(row, tz, today))
            for row in await rows(_ACCRUALS_SQL, limit=ROWS_SHOWN)
        ],
        refusals=[
            CustomerRefusal(**causes(row), reason=REASONS.get(row["code"], row["code"]))
            for row in await rows(_REFUSALS_SQL, limit=ROWS_SHOWN)
        ],
        waiting=[CustomerWaiting(**row) for row in await rows(_WAITING_SQL, limit=ROWS_SHOWN)],
        offers=[CustomerOffer(**row) for row in await rows(_OFFERS_SQL, limit=ROWS_SHOWN)],
        campaigns=[CustomerCampaign(**causes(row)) for row in await rows(_CAMPAIGNS_SQL)],
    )
    log.info("customer_card_viewed", user_id=str(uid), by=viewer.email)
    return card
