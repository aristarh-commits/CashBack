"""Карточка клиента для поддержки: почему не пришёл кэшбэк.

``GET /customers/card?number=…`` — по номеру клиента в банке (``external_id``)
или по его UUID в системе: согласие, предложения, начисления с возвратами,
отказы с причинами, что ждёт разбора и какие кампании клиенту положены.

Право ``customers`` по умолчанию есть у ролей ADMIN и SUPPORT: здесь личные
данные. Каждый просмотр записывается в лог — кто и чью карточку открыл.

``POST /customers/{user_id}/erasure`` (только ADMIN) — обезличить клиента по его
заявлению: согласие отзывается сразу, остальное исполняет ночной ETL, когда
клиенту выплатят начисленное (миграция 031, services/etl/app/personal_data.py).
До этого запрос можно отменить; согласие при этом не возвращается.

Покупок без предложения в отказах нет: transaction_listener их не хранит
(миграция 030). Поэтому рядом — предложения с датами: одно предложение — одна
покупка, сделанная после того, как его приняли, и до того, как оно истекло.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any
from zoneinfo import ZoneInfo

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app import journal
from app.config import get_settings
from app.db import get_session_dep
from app.payout_calendar import payout_date
from app.rbac import require_permission
from app.reference_data import SEGMENT_NAMES
from app.schemas import (
    CustomerAccrual,
    CustomerCampaign,
    CustomerCard,
    CustomerErasure,
    CustomerErasureCreate,
    CustomerMoney,
    CustomerOffer,
    CustomerRefusal,
    CustomerWaiting,
)
from app.security import AuthUser, require_role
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
    # Не из campaign_refusals: мешает предложить кампанию, но не заплатить по ней.
    "budget_reserve": "остаток бюджета — для уже принятых предложений",
}

_CUSTOMER_SQL = text(
    """
    SELECT u.user_id, u.external_id, u.segment_id, u.rfm_score, u.created_at, u.anonymised_at,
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
           COALESCE(a.transaction_at, a.accrued_at) AS purchased_at, a.accrued_at, a.paid_at,
           p.register_id AS payout_register, p.credited IS FALSE AS payout_refused,
           a.paid_amount, a.refunded_amount, a.refunded_cashback,
           (SELECT max(r.refunded_at) FROM purchase_refunds r
             WHERE r.transaction_id = a.transaction_id) AS last_refund_at
      FROM cashback_accruals a
      JOIN cashback_campaigns c USING (campaign_id)
      LEFT JOIN LATERAL (
            SELECT l.register_id, l.credited
              FROM payout_register_lines l
              JOIN payout_registers r USING (register_id)
             WHERE l.accrual_id = a.accrual_id AND r.status <> 'CANCELLED'
             ORDER BY l.register_id DESC
             LIMIT 1
      ) p ON true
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
           campaign_refusals(campaign_id, :uid, NULL, NULL, now())
           || CASE WHEN budget_spent < budget_total
                    AND campaign_budget_reserved(budget_total, budget_spent)
                   THEN ARRAY['budget_reserve'] ELSE '{}' END AS causes
      FROM cashback_campaigns
     WHERE status = 'ACTIVE' AND archived_at IS NULL
     ORDER BY name, campaign_id
    """
)


ERASURES_SHOWN = 50
_ERASURE_COLUMNS = """
    e.request_id, e.status, COALESCE(u.external_id, e.user_id::text) AS customer, e.reason,
    e.requested_by_email, e.requested_at, e.finished_at,
    CASE WHEN e.status = 'WAITING' THEN erasure_waits_for(e.user_id) ELSE '{}' END AS waits_for
    FROM erasure_requests e LEFT JOIN users u USING (user_id)
"""
_ERASURE_SQL = text(f"SELECT {_ERASURE_COLUMNS} WHERE e.user_id = :uid AND e.status = 'WAITING'")
_ERASURES_SQL = text(
    f"SELECT {_ERASURE_COLUMNS}"
    " ORDER BY e.status = 'WAITING' DESC, COALESCE(e.finished_at, e.requested_at) DESC"
    " LIMIT :limit"
)
_LOCK_CUSTOMER_SQL = text(
    "SELECT external_id, anonymised_at FROM users WHERE user_id = :uid FOR UPDATE"
)
_REQUEST_ERASURE_SQL = text(
    """
    INSERT INTO erasure_requests (user_id, reason, requested_by, requested_by_email)
    VALUES (:uid, :reason, :admin, :email)
    ON CONFLICT DO NOTHING
    RETURNING request_id
    """
)
_REVOKE_CONSENT_SQL = text(
    """
    INSERT INTO user_consents (user_id, consent_type, status, document_version)
    SELECT user_id, 'personalised_cashback', 'REVOKED', 'обезличивание'
      FROM consented_users
     WHERE user_id = :uid
    """
)
_CANCEL_ERASURE_SQL = text(
    """
    UPDATE erasure_requests SET status = 'CANCELLED', finished_at = now()
     WHERE user_id = :uid AND status = 'WAITING'
    RETURNING request_id
    """
)


def _as_uuid(number: str) -> str | None:
    try:
        return str(uuid.UUID(number))
    except ValueError:
        return None


def _payout_date(row: dict[str, Any], tz: ZoneInfo, today: date) -> date | None:
    """Опоздавшую покупку обещают к 1-му числу после начисления: реестр этого
    месяца мог уже уйти в банк. То же видит клиент в mobile_api."""
    if row["status"] == "PAID":
        paid_at: datetime | None = row["paid_at"]
        return paid_at.astimezone(tz).date() if paid_at else None
    if row["status"] != "PENDING":
        return None
    since: datetime = max(row["purchased_at"], row["accrued_at"])
    return payout_date(since.astimezone(tz).date(), today)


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
        anonymised_at=found["anonymised_at"],
        erasure=next((CustomerErasure(**row) for row in await rows(_ERASURE_SQL)), None),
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
    journal.record(session, viewer, "customer.viewed", target_id=uid)
    await session.commit()
    log.info("customer_card_viewed", user_id=str(uid), by=viewer.email)
    return card


@router.get("/erasures", response_model=list[CustomerErasure])
async def list_erasures(
    session: AsyncSession = Depends(get_session_dep),
    _admin: AuthUser = Depends(require_role("ADMIN")),
) -> list[CustomerErasure]:
    """Журнал запросов: сначала те, что ждут."""
    rows = await session.execute(_ERASURES_SQL, {"limit": ERASURES_SHOWN})
    return [CustomerErasure(**row) for row in rows.mappings()]


@router.post(
    "/{user_id}/erasure", response_model=CustomerErasure, status_code=status.HTTP_201_CREATED
)
async def request_erasure(
    user_id: uuid.UUID,
    body: CustomerErasureCreate,
    session: AsyncSession = Depends(get_session_dep),
    admin: AuthUser = Depends(require_role("ADMIN")),
) -> CustomerErasure:
    customer = (await session.execute(_LOCK_CUSTOMER_SQL, {"uid": user_id})).mappings().first()
    if customer is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="customer not found")
    if customer["anonymised_at"] is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="already anonymised")
    if body.number.strip() != customer["external_id"]:
        raise HTTPException(
            status_code=422,
            detail="number does not match the customer",
        )
    created = (
        await session.execute(
            _REQUEST_ERASURE_SQL,
            {
                "uid": user_id,
                "reason": body.reason,
                "admin": admin.user_id,
                "email": admin.email,
            },
        )
    ).scalar_one_or_none()
    if created is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="already requested")
    await session.execute(_REVOKE_CONSENT_SQL, {"uid": user_id})
    row = (await session.execute(_ERASURE_SQL, {"uid": user_id})).mappings().one()
    erasure = CustomerErasure(**row)
    # Без причины: в ней бывают имя и номер заявления, а журнал не обезличить.
    journal.record(session, admin, "customer.erasure_requested", target_id=user_id)
    await session.commit()
    log.info("customer_erasure_requested", request_id=str(created), by=admin.email)
    return erasure


@router.delete(
    "/{user_id}/erasure", status_code=status.HTTP_204_NO_CONTENT, response_class=Response
)
async def cancel_erasure(
    user_id: uuid.UUID,
    session: AsyncSession = Depends(get_session_dep),
    admin: AuthUser = Depends(require_role("ADMIN")),
) -> Response:
    cancelled = (await session.execute(_CANCEL_ERASURE_SQL, {"uid": user_id})).scalar_one_or_none()
    if cancelled is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="nothing to cancel")
    journal.record(session, admin, "customer.erasure_cancelled", target_id=user_id)
    await session.commit()
    log.info("customer_erasure_cancelled", request_id=str(cancelled), by=admin.email)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
