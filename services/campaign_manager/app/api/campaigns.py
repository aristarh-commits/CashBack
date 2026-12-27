"""Campaign CRUD + applicability + budget view — chapter 3.2, table 18.

Highlights
~~~~~~~~~~
* ``GET /campaigns/applicable/{user_id}`` lists the campaigns the user is
  eligible for via the SQL function ``eligible_campaigns`` (migration 009) —
  the one definition of eligibility shared with recommendation_api (offers)
  and transaction_listener (accruals), so this list cannot drift from what is
  actually paid (B26).
* ``GET /campaigns/{id}/budget`` is read-only: only the accrual transaction
  spends budget. The former ``POST …/budget/check`` "reservation" debited
  ``budget_spent`` for good — nothing ever released it (B23).
* A DRAFT is launched by two people: one submits it (``POST …/submit``),
  another one — neither its author nor the submitter — approves
  (``POST …/approve``) or returns it (``POST …/return``). An edit withdraws the
  submission, so what goes live is what was submitted (migration 032).
* A running campaign keeps its terms; only its budget can grow and its end move
  later, again by two people — ``campaign_changes.py``.
* Every status change is compare-and-set; the DB trigger
  ``trg_campaign_status_guard`` is the last line of defence (B38).
* ``DELETE`` removes only a DRAFT without history; anything else is archived
  (``POST …/archive``) — the accrual ledger is never deleted (B24).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import ValidationError
from sqlalchemy import delete, exists, func, or_, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app import journal
from app.db import get_session_dep
from app.effects import load_effects
from app.fsm import InvalidTransition, transition
from app.models import (
    AdminUser,
    CampaignCategory,
    CashbackAccrual,
    CashbackCampaign,
    Recommendation,
)
from app.models import CampaignChange as ChangeRow
from app.rbac import require_permission
from app.reference_data import NOT_OFFERED_MCC
from app.schemas import (
    ApplicableCampaign,
    AudienceEstimateResponse,
    CampaignBudget,
    CampaignChange,
    CampaignCreate,
    CampaignLaunch,
    CampaignLaunchVersion,
    CampaignResponse,
    CampaignReturn,
    CampaignStats,
    CampaignSummary,
    CampaignUpdate,
    RateTier,
    StatusActionResponse,
)
from app.security import AuthUser, get_current_user

log = structlog.get_logger("api.campaigns")

# Логин нужен всем маршрутам; конкретное право — у каждого маршрута свой
# (матрица прав, контракт этапа B §4; её фиксирует test_route_permissions).
router = APIRouter(
    prefix="/campaigns",
    tags=["campaigns"],
    dependencies=[Depends(get_current_user)],
)

# Фаза 26: кампании гейтятся правами (динамическая матрица), а не фикс-ролью;
# admin всегда имеет полный доступ. Чтение — campaigns_view (B35: раньше
# хватало логина), удаление и архив — campaigns_delete, запуск чужого
# черновика — campaigns_approve.
_can_view = require_permission("campaigns_view")
_can_create = require_permission("campaigns_create")
_can_edit = require_permission("campaigns_edit")
_can_approve = require_permission("campaigns_approve")
_can_delete = require_permission("campaigns_delete")


# Отказ триггера статусов (миграция 009): SQLSTATE 23514 с этим именем.
STATUS_GUARD = "trg_campaign_status_guard"

_HAS_HISTORY = "campaign has history — archive it instead"
ENDED = "campaign has already ended (end_date has passed)"
_NEEDS_APPROVAL = "a DRAFT is launched by two people: submit it, and another employee approves"
_OWN_LAUNCH = "you created or submitted this campaign — another employee has to approve it"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _tiers_json(tiers: list[RateTier] | None) -> list[dict] | None:
    return None if tiers is None else [t.model_dump(mode="json") for t in tiers]


def _effective_min(draft: CampaignCreate) -> dict[str, Decimal]:
    """Минимум каждой категории: свой, иначе общий (фаза 22)."""
    own = draft.min_tx_amounts or {}
    amounts = {c: own.get(c, draft.min_transaction_amount) for c in draft.mcc_codes}
    return {c: amount for c, amount in amounts.items() if amount is not None}


def _add_categories(session: AsyncSession, campaign_id: uuid.UUID, draft: CampaignCreate) -> None:
    amounts = _effective_min(draft)
    for code in draft.mcc_codes:
        session.add(
            CampaignCategory(
                campaign_id=campaign_id, mcc_code=code, min_transaction_amount=amounts.get(code)
            )
        )


# Условия, которые журнал называет при создании и удалении кампании.
_SUMMARY = ("cashback_rate", "budget_total", "start_date", "end_date")
_GONE = dict.fromkeys(_SUMMARY)
_STATUS_ACTIONS = {"activate": "resumed", "pause": "paused", "complete": "completed"}


def _summary(row: CashbackCampaign) -> dict[str, Any]:
    return {field: getattr(row, field) for field in _SUMMARY}


def _journal(
    session: AsyncSession,
    who: AuthUser,
    what: str,
    row: Any,
    *,
    changes: list[dict[str, Any]] | None = None,
    note: str | None = None,
) -> None:
    """``row`` — кампания или строка ``RETURNING`` с её ``campaign_id`` и ``name``."""
    journal.record(
        session,
        who,
        f"campaign.{what}",
        row.name,
        target_id=row.campaign_id,
        changes=changes,
        note=note,
    )


def _draft_changes(
    row: CashbackCampaign,
    stored: dict[str, Decimal | None],
    draft: CampaignCreate,
    changed: set[str],
) -> list[dict[str, Any]]:
    """Что изменит PATCH: ``changed`` — поля, которые он прислал."""
    plain = changed - {"mcc_codes", "min_tx_amounts", "rate_tiers"}
    was = {field: getattr(row, field) for field in plain}
    now = {field: getattr(draft, field) for field in plain}
    if "rate_tiers" in changed:
        was["rate_tiers"], now["rate_tiers"] = row.rate_tiers, _tiers_json(draft.rate_tiers)
    if "mcc_codes" in changed:
        was["mcc_codes"], now["mcc_codes"] = sorted(stored), sorted(draft.mcc_codes)
    if "min_tx_amounts" in changed:
        was["min_tx_amounts"] = {c: amount for c, amount in stored.items() if amount is not None}
        now["min_tx_amounts"] = _effective_min(draft)
    return journal.diff(was, now)


def merged_draft(
    row: CashbackCampaign, stored: dict[str, Decimal | None], payload: CampaignUpdate
) -> CampaignCreate:
    """Черновик, каким он станет после PATCH, — по правилам создания (B37).

    Раньше PATCH проверял только даты и дневной лимит: ``rfm_min`` больше
    ``rfm_max`` сохранялся и ронял список кампаний, явный ``null`` в
    обязательном поле — 500 от БД. ``stored`` — минимумы категорий в БД:
    они сохраняются у категорий, которые остаются, если патч не прислал
    свои; категория с минимумом, равным общему, следует за общим."""
    merged: dict[str, Any] = {
        field: getattr(row, field)
        for field in CampaignCreate.model_fields
        if field not in ("mcc_codes", "min_tx_amounts")
    }
    merged["mcc_codes"] = list(stored)
    merged.update(payload.model_dump(exclude_unset=True))
    if "min_tx_amounts" not in payload.model_fields_set:
        merged["min_tx_amounts"] = {
            code: amount
            for code, amount in stored.items()
            if code in (merged["mcc_codes"] or [])
            and amount is not None
            and amount != row.min_transaction_amount
        }
    try:
        return CampaignCreate.model_validate(merged)
    except ValidationError as exc:
        # Строка, а не список pydantic: UI показывает её в тосте.
        detail = "; ".join(
            ": ".join(
                filter(None, (".".join(map(str, e["loc"])), e["msg"].removeprefix("Value error, ")))
            )
            for e in exc.errors()
        )
        raise HTTPException(status_code=422, detail=detail) from exc


def status_guard_rejection(exc: DBAPIError) -> str | None:
    """Текст отказа ``trg_campaign_status_guard`` или None для любой другой
    ошибки БД (её не маскируем под 409)."""
    cause = getattr(exc.orig, "__cause__", None) or exc.orig
    if (
        getattr(cause, "sqlstate", None) == "23514"
        and getattr(cause, "constraint_name", None) == STATUS_GUARD
    ):
        return getattr(cause, "message", None) or str(cause)
    return None


async def _names(session: AsyncSession, *rows: CashbackCampaign) -> dict[uuid.UUID, str]:
    """Имена тех, кто создавал, отправлял и запускал эти кампании."""
    ids = {i for c in rows for i in (c.created_by, c.submitted_by, c.approved_by) if i}
    if not ids:
        return {}
    found = await session.execute(
        select(AdminUser.user_id, AdminUser.full_name).where(AdminUser.user_id.in_(ids))
    )
    return {user_id: name for user_id, name in found.all()}


def _launch(c: CashbackCampaign, names: dict[uuid.UUID, str]) -> CampaignLaunch:
    def name(user_id: uuid.UUID | None) -> str | None:
        return names.get(user_id) if user_id else None

    return CampaignLaunch(
        author=name(c.created_by),
        submitted_by=c.submitted_by,
        submitted_by_name=name(c.submitted_by),
        submitted_at=c.submitted_at,
        approved_by_name=name(c.approved_by),
        approved_at=c.approved_at,
        return_reason=c.return_reason,
    )


async def _changes(
    session: AsyncSession, *rows: CashbackCampaign
) -> dict[uuid.UUID, list[CampaignChange]]:
    """Пополнения и продления запущенных кампаний, последнее — первым."""
    ids = [c.campaign_id for c in rows if str(c.status) != "DRAFT"]
    if not ids:
        return {}
    asked, decided = aliased(AdminUser), aliased(AdminUser)
    found = await session.execute(
        select(ChangeRow, asked.full_name, decided.full_name)
        .outerjoin(asked, asked.user_id == ChangeRow.requested_by)
        .outerjoin(decided, decided.user_id == ChangeRow.decided_by)
        .where(ChangeRow.campaign_id.in_(ids))
        .order_by(ChangeRow.requested_at.desc())
    )
    changes: dict[uuid.UUID, list[CampaignChange]] = {}
    for row, requested_by_name, decided_by_name in found.all():
        changes.setdefault(row.campaign_id, []).append(
            CampaignChange.model_validate(row, from_attributes=True).model_copy(
                update={"requested_by_name": requested_by_name, "decided_by_name": decided_by_name}
            )
        )
    return changes


def _to_response(
    c: CashbackCampaign,
    mccs: list[str],
    min_tx_amounts: dict[str, Any] | None,
    names: dict[uuid.UUID, str],
    changes: dict[uuid.UUID, list[CampaignChange]] | None = None,
) -> CampaignResponse:
    return CampaignResponse(
        campaign_id=c.campaign_id,
        name=c.name,
        target_segment_ids=list(c.target_segment_ids or []),
        cashback_rate=c.cashback_rate,
        min_transaction_amount=c.min_transaction_amount,
        budget_total=c.budget_total,
        budget_spent=c.budget_spent,
        offers_stopped=c.offers_stopped,
        status=str(c.status),
        start_date=c.start_date,
        end_date=c.end_date,
        allowed_channels=list(c.allowed_channels or []),
        require_existing_behavior=bool(c.require_existing_behavior),
        rate_tiers=c.rate_tiers,
        mcc_codes=mccs,
        daily_limit=c.daily_limit,
        max_cashback_per_purchase=c.max_cashback_per_purchase,
        max_cashback_per_month=c.max_cashback_per_month,
        auto_pause=bool(c.auto_pause),
        rfm_min=c.rfm_min,
        rfm_max=c.rfm_max,
        control_share=c.control_share,
        created_by=c.created_by,
        min_tx_amounts=min_tx_amounts or {},
        archived_at=c.archived_at,
        launch=_launch(c, names),
        changes=(changes or {}).get(c.campaign_id, []),
    )


async def load_campaign(session: AsyncSession, campaign_id: uuid.UUID) -> CampaignResponse:
    row = await session.get(CashbackCampaign, campaign_id)
    if row is None:
        raise HTTPException(status_code=404, detail="campaign not found")
    cat_rows = (
        await session.execute(
            select(CampaignCategory.mcc_code, CampaignCategory.min_transaction_amount).where(
                CampaignCategory.campaign_id == campaign_id
            )
        )
    ).all()
    mccs = [m.strip() for m, _ in cat_rows]
    min_tx = {m.strip(): amt for m, amt in cat_rows if amt is not None}
    names = await _names(session, row)
    return _to_response(row, mccs, min_tx, names, await _changes(session, row))


async def _locked_draft(
    session: AsyncSession, campaign_id: uuid.UUID, what: str
) -> CashbackCampaign:
    """Черновик под блокировкой (FOR UPDATE) до проверки статуса: параллельный
    запуск либо ждёт, либо уже закоммичен — тогда здесь видно ACTIVE и ответ
    409 (B38), а не правка ставки и категорий работающей кампании."""
    row = await session.get(
        CashbackCampaign, campaign_id, with_for_update=True, populate_existing=True
    )
    if row is None:
        raise HTTPException(status_code=404, detail="campaign not found")
    if str(row.status) != "DRAFT":
        raise HTTPException(
            status_code=409, detail=f"only DRAFT campaigns are {what} (status={row.status})"
        )
    return row


async def _locked_submission(
    session: AsyncSession, campaign_id: uuid.UUID, seen: datetime
) -> CashbackCampaign:
    """Отправленный на запуск черновик — тот самый, который видел сотрудник."""
    row = await _locked_draft(session, campaign_id, "launched")
    if row.submitted_at is None:
        raise HTTPException(status_code=409, detail="campaign is not submitted for launch")
    if aware(row.submitted_at) != seen:
        raise HTTPException(
            status_code=409, detail="campaign changed after you opened it — reload and check it"
        )
    return row


# ---------------------------------------------------------------------------
# Create / read / status
# ---------------------------------------------------------------------------
@router.post(
    "", response_model=CampaignResponse, status_code=201, dependencies=[Depends(_can_create)]
)
async def create_campaign(
    payload: CampaignCreate,
    current=Depends(get_current_user),
    session: AsyncSession = Depends(get_session_dep),
) -> CampaignResponse:
    created_by = None
    try:
        created_by = uuid.UUID(str(current.user_id))
    except (ValueError, TypeError, AttributeError):
        pass  # стаб/сервисный субъект без UUID — created_by остаётся NULL
    campaign = CashbackCampaign(
        campaign_id=uuid.uuid4(),
        name=payload.name,
        target_segment_ids=payload.target_segment_ids,
        cashback_rate=payload.cashback_rate,
        min_transaction_amount=payload.min_transaction_amount,
        budget_total=payload.budget_total,
        budget_spent=Decimal("0"),
        status="DRAFT",
        start_date=payload.start_date,
        end_date=payload.end_date,
        allowed_channels=payload.allowed_channels,
        require_existing_behavior=payload.require_existing_behavior,
        rate_tiers=_tiers_json(payload.rate_tiers),
        daily_limit=payload.daily_limit,
        max_cashback_per_purchase=payload.max_cashback_per_purchase,
        max_cashback_per_month=payload.max_cashback_per_month,
        auto_pause=payload.auto_pause,
        rfm_min=payload.rfm_min,
        rfm_max=payload.rfm_max,
        control_share=payload.control_share,
        created_by=created_by,
    )
    session.add(campaign)
    _add_categories(session, campaign.campaign_id, payload)
    _journal(session, current, "created", campaign, changes=journal.diff({}, _summary(campaign)))
    await session.commit()
    names = await _names(session, campaign)
    return _to_response(campaign, payload.mcc_codes, _effective_min(payload), names)


@router.get("", response_model=list[CampaignResponse], dependencies=[Depends(_can_view)])
async def list_campaigns(
    status_filter: str | None = Query(
        default=None,
        alias="status",
        pattern="^(DRAFT|ACTIVE|PAUSED|COMPLETED)$",
    ),
    limit: int = Query(default=100, ge=1, le=500),
    include_archived: bool = Query(default=False),
    session: AsyncSession = Depends(get_session_dep),
) -> list[CampaignResponse]:
    """Full campaign list for the admin UI (any status, newest first);
    archived campaigns only with ``include_archived=true``."""
    stmt = select(CashbackCampaign).order_by(CashbackCampaign.start_date.desc()).limit(limit)
    if status_filter:
        stmt = stmt.where(CashbackCampaign.status == status_filter)
    if not include_archived:
        stmt = stmt.where(CashbackCampaign.archived_at.is_(None))
    rows = (await session.execute(stmt)).scalars().all()

    mcc_map: dict[uuid.UUID, list[str]] = {}
    min_map: dict[uuid.UUID, dict[str, Decimal]] = {}
    ids = [c.campaign_id for c in rows]
    if ids:
        pairs = (
            await session.execute(
                select(
                    CampaignCategory.campaign_id,
                    CampaignCategory.mcc_code,
                    CampaignCategory.min_transaction_amount,
                ).where(CampaignCategory.campaign_id.in_(ids))
            )
        ).all()
        for cid, code, amount in pairs:
            mcc_map.setdefault(cid, []).append(code.strip())
            if amount is not None:
                # Мастер правит черновик из этого списка: без минимумов
                # категорий он сохранял вместо них общий (B37).
                min_map.setdefault(cid, {})[code.strip()] = amount
    names = await _names(session, *rows)
    changes = await _changes(session, *rows)
    return [
        _to_response(c, mcc_map.get(c.campaign_id, []), min_map.get(c.campaign_id), names, changes)
        for c in rows
    ]


@router.get("/active", response_model=list[CampaignSummary], dependencies=[Depends(_can_view)])
async def list_active_campaigns(
    include_archived: bool = Query(default=False),
    session: AsyncSession = Depends(get_session_dep),
) -> list[CampaignSummary]:
    now = datetime.now(UTC)
    stmt = (
        select(CashbackCampaign)
        .where(
            CashbackCampaign.status == "ACTIVE",
            CashbackCampaign.start_date <= now,
            CashbackCampaign.end_date >= now,
        )
        .order_by(CashbackCampaign.start_date.desc())
    )
    if not include_archived:
        stmt = stmt.where(CashbackCampaign.archived_at.is_(None))
    rows = (await session.execute(stmt)).scalars().all()
    out: list[CampaignSummary] = []
    for c in rows:
        mccs = (
            (
                await session.execute(
                    select(CampaignCategory.mcc_code).where(
                        CampaignCategory.campaign_id == c.campaign_id
                    )
                )
            )
            .scalars()
            .all()
        )
        out.append(
            CampaignSummary(
                campaign_id=c.campaign_id,
                name=c.name,
                status=str(c.status),
                budget_total=c.budget_total,
                budget_spent=c.budget_spent,
                cashback_rate=c.cashback_rate,
                start_date=c.start_date,
                end_date=c.end_date,
                mcc_codes=[m.strip() for m in mccs],
                archived_at=c.archived_at,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Listing 3.10 — applicable campaigns for a user
# ---------------------------------------------------------------------------
# Кому можно предложить кампанию, решает только offerable_campaigns (миграция
# 033): статус и архив, окно дат, сегмент, ПОСЛЕДНЕЕ согласие, RFM, бюджет без
# запаса и дневной лимит. Здесь — обход всех MCC кампаний (сумма покупки ещё не
# известна → NULL) и группировка строк по кампании (B26). Категории, которых
# клиент не увидит, — от которых он отказался (R1) или которые не предлагаются
# никому, — в обход не попадают: в функции им не место, eligible_campaigns под ней
# решает и за уже принятые предложения.
APPLICABLE_SQL = text(
    """
    SELECT e.campaign_id::text AS campaign_id,
           e.name,
           e.cashback_rate,
           e.budget_total - e.budget_spent AS remaining_budget,
           array_agg(e.mcc_code ORDER BY e.mcc_code) AS mcc_codes
      FROM (SELECT DISTINCT mcc_code::text AS mcc_code
              FROM campaign_categories cc
             WHERE cc.mcc_code <> ALL (CAST(:not_offered AS text[])::bpchar[])
               AND NOT EXISTS (SELECT 1
                                 FROM user_category_exclusions x
                                WHERE x.user_id = CAST(:user_id AS uuid)
                                  AND x.mcc_code = cc.mcc_code)) m
     CROSS JOIN LATERAL offerable_campaigns(
                CAST(:user_id AS uuid), m.mcc_code, NULL::numeric, now()) e
     GROUP BY e.campaign_id, e.name, e.cashback_rate,
              e.budget_total, e.budget_spent, e.start_date
     ORDER BY e.cashback_rate DESC, e.start_date DESC, e.campaign_id
     LIMIT :limit
    """
)


@router.get(
    "/applicable/{user_id}",
    response_model=list[ApplicableCampaign],
    dependencies=[Depends(_can_view)],
)
async def applicable_for_user(
    user_id: uuid.UUID,
    limit: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_session_dep),
) -> list[ApplicableCampaign]:
    rows = (
        (
            await session.execute(
                APPLICABLE_SQL,
                {"user_id": user_id, "limit": limit, "not_offered": list(NOT_OFFERED_MCC)},
            )
        )
        .mappings()
        .all()
    )
    return [ApplicableCampaign(**r) for r in rows]


# ---------------------------------------------------------------------------
# Single-campaign reads / FSM
# ---------------------------------------------------------------------------
@router.get("/{campaign_id}", response_model=CampaignResponse, dependencies=[Depends(_can_view)])
async def get_campaign(
    campaign_id: uuid.UUID = Path(...),
    session: AsyncSession = Depends(get_session_dep),
) -> CampaignResponse:
    return await load_campaign(session, campaign_id)


@router.patch("/{campaign_id}", response_model=CampaignResponse)
async def update_campaign(
    campaign_id: uuid.UUID,
    payload: CampaignUpdate,
    current: AuthUser = Depends(_can_edit),
    session: AsyncSession = Depends(get_session_dep),
) -> CampaignResponse:
    """Поля черновика. У запущенной кампании меняется только статус, а бюджет и
    срок — в большую сторону и вдвоём (``POST …/changes``). Отправку на запуск
    правка отменяет: подтверждать будут новый вариант."""
    row = await _locked_draft(session, campaign_id, "editable")
    stored = {
        code.strip(): amount
        for code, amount in (
            await session.execute(
                select(CampaignCategory.mcc_code, CampaignCategory.min_transaction_amount).where(
                    CampaignCategory.campaign_id == campaign_id
                )
            )
        ).all()
    }
    draft = merged_draft(row, stored, payload)
    changed = payload.model_fields_set
    changes = _draft_changes(row, stored, draft, changed)
    if changes or row.submitted_at is not None:  # отправку правка отменяет и без изменений
        _journal(session, current, "edited", row, changes=changes)
    for field in changed - {"mcc_codes", "min_tx_amounts", "rate_tiers"}:
        setattr(row, field, getattr(draft, field))
    if "rate_tiers" in changed:
        row.rate_tiers = _tiers_json(draft.rate_tiers)
    if changed & {"mcc_codes", "min_tx_amounts", "min_transaction_amount"}:
        await session.execute(
            delete(CampaignCategory).where(CampaignCategory.campaign_id == campaign_id)
        )
        _add_categories(session, campaign_id, draft)
    row.submitted_by = row.submitted_at = None
    await session.commit()
    return await load_campaign(session, campaign_id)


@router.delete("/{campaign_id}", status_code=204, response_model=None)
async def delete_campaign(
    campaign_id: uuid.UUID,
    current: AuthUser = Depends(_can_delete),
    session: AsyncSession = Depends(get_session_dep),
):
    """Удалить кампанию (право ``campaigns_delete``) — только черновик без
    истории: ни рекомендаций, ни начислений (B24).

    Журнал начислений — долг перед клиентами, раньше он уходил вместе с
    кампанией по ON DELETE CASCADE. Кампанию с историей (и любую, кроме
    DRAFT) не удаляют, а архивируют — ``POST /campaigns/{id}/archive``.
    Статус и история проверяются под блокировкой строки кампании; FK
    ON DELETE RESTRICT (миграция 009) — страховка, если история появилась
    в обход этой проверки."""
    row = await session.get(
        CashbackCampaign, campaign_id, with_for_update=True, populate_existing=True
    )
    if row is None:
        raise HTTPException(status_code=404, detail="campaign not found")
    has_history = (
        await session.execute(
            select(
                or_(
                    exists().where(Recommendation.campaign_id == campaign_id),
                    exists().where(CashbackAccrual.campaign_id == campaign_id),
                )
            )
        )
    ).scalar_one()
    if str(row.status) != "DRAFT" or has_history:
        await session.rollback()
        raise HTTPException(status_code=409, detail=_HAS_HISTORY)
    # Кампании больше не будет — её условия остаются в журнале.
    _journal(session, current, "deleted", row, changes=journal.diff(_summary(row), _GONE))
    try:
        await session.execute(
            delete(CashbackCampaign).where(CashbackCampaign.campaign_id == campaign_id)
        )
        await session.commit()
    except IntegrityError as exc:  # FK RESTRICT: история всё-таки есть
        await session.rollback()
        raise HTTPException(status_code=409, detail=_HAS_HISTORY) from exc
    log.info("campaign_deleted", campaign_id=str(campaign_id), by=current.email)
    return None


@router.post("/{campaign_id}/archive", response_model=CampaignResponse)
async def archive_campaign(
    campaign_id: uuid.UUID,
    current: AuthUser = Depends(_can_delete),
    session: AsyncSession = Depends(get_session_dep),
) -> CampaignResponse:
    """Отправить в архив PAUSED или COMPLETED кампанию (B24).

    История остаётся; архивная кампания скрыта из списков (показывает её
    ``include_archived=true``), не положена никому (``eligible_campaigns``)
    и статус больше не меняет. Повторный вызов
    ничего не меняет. ACTIVE → 409 (сначала пауза или завершение), DRAFT →
    409 (черновик удаляют). Условие на статус — в самом UPDATE: гонка с
    активацией не оставит активную кампанию в архиве."""
    archived = (
        await session.execute(
            update(CashbackCampaign)
            .where(
                CashbackCampaign.campaign_id == campaign_id,
                CashbackCampaign.status.in_(("PAUSED", "COMPLETED")),
            )
            .values(archived_at=func.coalesce(CashbackCampaign.archived_at, func.now()))
            .returning(
                CashbackCampaign.campaign_id,
                CashbackCampaign.name,
                (CashbackCampaign.archived_at == func.now()).label("just_now"),
            )
            .execution_options(synchronize_session=False)
        )
    ).first()
    if archived is None:
        await session.rollback()
        row = await session.get(CashbackCampaign, campaign_id)
        if row is None:
            raise HTTPException(status_code=404, detail="campaign not found")
        if str(row.status) == "DRAFT":
            raise HTTPException(
                status_code=409,
                detail="a DRAFT campaign is not archived — delete it instead",
            )
        raise HTTPException(status_code=409, detail="pause or complete the campaign first")
    if archived.just_now:
        _journal(session, current, "archived", archived)
    await session.commit()
    log.info("campaign_archived", campaign_id=str(campaign_id), by=current.email)
    return await load_campaign(session, campaign_id)


@router.post("/{campaign_id}/submit", response_model=CampaignResponse)
async def submit_campaign(
    campaign_id: uuid.UUID,
    current: AuthUser = Depends(_can_edit),
    session: AsyncSession = Depends(get_session_dep),
) -> CampaignResponse:
    """Отправить черновик на запуск. Запустит его другой сотрудник —
    ``POST …/approve``."""
    row = await _locked_draft(session, campaign_id, "launched")
    if row.submitted_at is not None:
        raise HTTPException(status_code=409, detail="campaign is already submitted for launch")
    if aware(row.end_date) <= datetime.now(UTC):
        raise HTTPException(status_code=409, detail=ENDED)
    row.submitted_by = uuid.UUID(current.user_id)
    row.submitted_at = datetime.now(UTC)
    row.return_reason = None
    _journal(session, current, "submitted", row)
    await session.commit()
    log.info("campaign_submitted", campaign_id=str(campaign_id), by=current.email)
    return await load_campaign(session, campaign_id)


@router.post("/{campaign_id}/approve", response_model=StatusActionResponse)
async def approve_campaign(
    campaign_id: uuid.UUID,
    payload: CampaignLaunchVersion,
    current: AuthUser = Depends(_can_approve),
    session: AsyncSession = Depends(get_session_dep),
) -> StatusActionResponse:
    """Запустить отправленный черновик (право ``campaigns_approve``).

    Автору кампании и тому, кто её отправил, — 403, даже администратору;
    в БД это же держит ``ck_campaign_two_people``. До ``start_date`` можно:
    платить кампания начнёт со ``start_date`` (``starts_in_future``)."""
    row = await _locked_submission(session, campaign_id, payload.submitted_at)
    me = uuid.UUID(current.user_id)
    if me in (row.created_by, row.submitted_by):
        raise HTTPException(status_code=403, detail=_OWN_LAUNCH)
    now = datetime.now(UTC)
    if aware(row.end_date) <= now:
        raise HTTPException(status_code=409, detail=ENDED)
    row.status = transition("DRAFT", "activate")
    row.approved_by, row.approved_at = me, now
    starts_in_future = aware(row.start_date) > now
    _journal(session, current, "launched", row)
    await session.commit()
    log.info("campaign_approved", campaign_id=str(campaign_id), by=current.email)
    return StatusActionResponse(
        campaign_id=campaign_id,
        previous="DRAFT",
        current="ACTIVE",
        action="activate",
        starts_in_future=starts_in_future,
    )


@router.post("/{campaign_id}/return", response_model=CampaignResponse)
async def return_campaign(
    campaign_id: uuid.UUID,
    payload: CampaignReturn,
    current: AuthUser = Depends(_can_approve),
    session: AsyncSession = Depends(get_session_dep),
) -> CampaignResponse:
    """Вернуть отправленный черновик на доработку с причиной."""
    row = await _locked_submission(session, campaign_id, payload.submitted_at)
    row.submitted_by = row.submitted_at = None
    row.return_reason = payload.reason
    _journal(session, current, "returned", row, note=payload.reason)
    await session.commit()
    log.info("campaign_returned", campaign_id=str(campaign_id), by=current.email)
    return await load_campaign(session, campaign_id)


@router.patch("/{campaign_id}/status", response_model=StatusActionResponse)
async def patch_status(
    campaign_id: uuid.UUID,
    action: str = Query(..., pattern="^(activate|pause|complete)$"),
    current: AuthUser = Depends(_can_edit),
    session: AsyncSession = Depends(get_session_dep),
) -> StatusActionResponse:
    """Сменить статус по FSM — compare-and-set (B38).

    UPDATE пишет, только если статус всё ещё тот, что прочитан (и кампания
    не в архиве): иначе 0 строк → 409, а не «оживление» кампании, которую
    тем временем завершил планировщик. Триггер ``trg_campaign_status_guard``
    — последняя линия обороны, его отказ — тоже 409.

    ``activate`` снимает с паузы: черновик запускают вдвоём — ``…/submit`` и
    ``…/approve``, здесь ему 409. После ``end_date`` → 409 (B25)."""
    row = await session.get(CashbackCampaign, campaign_id)
    if row is None:
        raise HTTPException(status_code=404, detail="campaign not found")
    previous = str(row.status)
    try:
        new_status = transition(previous, action)
    except InvalidTransition as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if (previous, action) == ("DRAFT", "activate"):
        raise HTTPException(status_code=409, detail=_NEEDS_APPROVAL)
    if row.archived_at is not None:
        raise HTTPException(status_code=409, detail="campaign is archived")
    if new_status == "ACTIVE" and aware(row.end_date) <= datetime.now(UTC):
        raise HTTPException(status_code=409, detail=ENDED)

    stmt = (
        update(CashbackCampaign)
        .where(
            CashbackCampaign.campaign_id == campaign_id,
            CashbackCampaign.status == previous,
            CashbackCampaign.archived_at.is_(None),
        )
        .values(status=new_status)
        .returning((CashbackCampaign.start_date > func.now()).label("starts_in_future"))
        .execution_options(synchronize_session=False)
    )
    if new_status == "ACTIVE":
        stmt = stmt.where(CashbackCampaign.end_date > func.now())
    try:
        changed = (await session.execute(stmt)).first()
    except DBAPIError as exc:
        reason = status_guard_rejection(exc)
        if reason is None:
            raise
        await session.rollback()
        raise HTTPException(status_code=409, detail=reason) from exc
    if changed is None:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"campaign changed concurrently (expected status {previous}) "
            "— reload and retry",
        )
    _journal(session, current, _STATUS_ACTIONS[action], row)
    await session.commit()
    return StatusActionResponse(
        campaign_id=campaign_id,
        previous=previous,
        current=new_status,
        action=action,
        starts_in_future=new_status == "ACTIVE" and bool(changed.starts_in_future),
    )


# ---------------------------------------------------------------------------
# Budget — read-only (B23)
# ---------------------------------------------------------------------------
# Расход «за сегодня» — за покупки с полуночи по Москве, ровно как spent_today
# в eligible_campaigns (миграция 016). Верхняя граница не нужна: позже now()
# начислений нет.
_BUDGET_SQL = text(
    """
    SELECT c.budget_total,
           c.budget_spent,
           c.daily_limit,
           (SELECT COALESCE(sum(a.cashback_amount), 0)
              FROM cashback_accruals a
             WHERE a.campaign_id = c.campaign_id
               AND LEAST(a.transaction_at, a.accrued_at) >= cashback_day_start(now())
           ) AS spent_today
      FROM cashback_campaigns c
     WHERE c.campaign_id = :campaign_id
    """
)


@router.get(
    "/{campaign_id}/budget", response_model=CampaignBudget, dependencies=[Depends(_can_view)]
)
async def campaign_budget(
    campaign_id: uuid.UUID,
    session: AsyncSession = Depends(get_session_dep),
) -> CampaignBudget:
    """Бюджет кампании и её расход за текущие московские сутки — только чтение.

    Списывает бюджет только транзакция начисления (transaction_listener):
    прежний ``POST …/budget/check`` «резервировал» сумму навсегда (B23)."""
    row = (await session.execute(_BUDGET_SQL, {"campaign_id": campaign_id})).first()
    if row is None:
        raise HTTPException(status_code=404, detail="campaign not found")
    total, spent = Decimal(row.budget_total), Decimal(row.budget_spent or 0)
    spent_today = Decimal(row.spent_today or 0)
    daily = Decimal(row.daily_limit) if row.daily_limit is not None else None
    return CampaignBudget(
        campaign_id=campaign_id,
        budget_total=total,
        budget_spent=spent,
        remaining=total - spent,
        daily_limit=daily,
        spent_today=spent_today,
        remaining_today=(max(daily - spent_today, Decimal("0")) if daily is not None else None),
    )


# ---------------------------------------------------------------------------
# Campaign stats
# ---------------------------------------------------------------------------
@router.get("/{campaign_id}/stats", response_model=CampaignStats, dependencies=[Depends(_can_view)])
async def campaign_stats(
    campaign_id: uuid.UUID,
    request: Request,
    session: AsyncSession = Depends(get_session_dep),
) -> CampaignStats:
    measured = await load_effects(session, campaign_id)
    if not measured:
        raise HTTPException(status_code=404, detail="campaign not found")

    # Recommendations — impressions, clicks (= non-PENDING), accepted.
    # Показов больше, чем клиентов: одному предлагают не раз. Охват — клиенты.
    impressions, reach = (
        await session.execute(
            select(func.count(), func.count(Recommendation.user_id.distinct())).where(
                Recommendation.campaign_id == campaign_id
            )
        )
    ).one()
    clicks = (
        await session.execute(
            select(func.count())
            .select_from(Recommendation)
            .where(
                Recommendation.campaign_id == campaign_id,
                Recommendation.response_status != "PENDING",
            )
        )
    ).scalar_one() or 0
    accepted = (
        await session.execute(
            select(func.count())
            .select_from(Recommendation)
            .where(
                Recommendation.campaign_id == campaign_id,
                Recommendation.response_status == "ACCEPTED",
            )
        )
    ).scalar_one() or 0

    # Accruals — transactions, cashback paid. Возвращённое — не выручка,
    # покупка, возвращённая целиком, — не покупка.
    accrual = (
        await session.execute(
            select(
                func.count(CashbackAccrual.accrual_id).filter(
                    CashbackAccrual.refunded_amount < CashbackAccrual.transaction_amount
                ),
                func.coalesce(
                    func.sum(CashbackAccrual.transaction_amount - CashbackAccrual.refunded_amount),
                    0,
                ),
                func.coalesce(func.sum(CashbackAccrual.cashback_amount), 0),
            ).where(CashbackAccrual.campaign_id == campaign_id)
        )
    ).one()
    transactions, revenue, cashback_paid = (
        int(accrual[0]),
        Decimal(accrual[1] or 0),
        Decimal(accrual[2] or 0),
    )

    ctr = float(clicks) / impressions if impressions else 0.0
    conv = float(accepted) / impressions if impressions else 0.0

    return CampaignStats(
        campaign_id=campaign_id,
        impressions=impressions,
        reach=reach,
        clicks=clicks,
        accepted=accepted,
        transactions=transactions,
        revenue=revenue,
        cashback_paid=cashback_paid,
        ctr=round(ctr, 6),
        conversion_rate=round(conv, 6),
        effect=measured[0].effect,
    )


# ---------------------------------------------------------------------------
# Audience estimate
# ---------------------------------------------------------------------------
# Сколько клиентов сможет получить предложение по кампании с такими условиями.
# Условия клиента — те же, что в eligible_campaigns (сегмент, последнее
# согласие, RFM), плюс отказ от категорий (R1): совпадение держит
# test_audience_estimate_counts_exactly_who_can_get_an_offer. Клиент,
# который не подходит сразу по нескольким причинам, учтён в первой из них.
AUDIENCE_SQL = text(
    """
    WITH clients AS (
        SELECT u.user_id,
               COALESCE((SELECT uc.status = 'GRANTED'
                           FROM user_consents uc
                          WHERE uc.user_id = u.user_id
                            AND uc.consent_type = 'personalised_cashback'
                          ORDER BY uc.created_at DESC, uc.consent_id DESC
                          LIMIT 1), false) AS consented,
               (CAST(:rfm_min AS int) IS NULL AND CAST(:rfm_max AS int) IS NULL)
               OR (u.rfm_score IS NOT NULL
                   AND u.rfm_score >= COALESCE(CAST(:rfm_min AS int), 1)
                   AND u.rfm_score <= COALESCE(CAST(:rfm_max AS int), 5)) AS in_rfm
          FROM users u
         WHERE u.anonymised_at IS NULL
           AND (cardinality(CAST(:segment_ids AS int[])) = 0
                OR u.segment_id = ANY(CAST(:segment_ids AS int[])))
    ), checked AS (
        SELECT consented, in_rfm,
               consented AND in_rfm AND cardinality(CAST(:mcc_codes AS text[])) > 0
               AND (SELECT count(*)
                      FROM user_category_exclusions x
                     WHERE x.user_id = clients.user_id
                       AND x.mcc_code = ANY(CAST(:mcc_codes AS text[])::bpchar[]))
                   = cardinality(CAST(:mcc_codes AS text[])) AS opted_out
          FROM clients
    )
    SELECT count(*) AS in_segments,
           count(*) FILTER (WHERE NOT consented) AS without_consent,
           count(*) FILTER (WHERE consented AND NOT in_rfm) AS outside_rfm,
           count(*) FILTER (WHERE opted_out) AS opted_out
      FROM checked
    """
)


@router.get(
    "/audience/estimate", response_model=AudienceEstimateResponse, dependencies=[Depends(_can_view)]
)
async def audience_estimate(
    segment_ids: list[int] = Query(default=[], description="пусто — все клиенты"),
    rfm_min: int | None = Query(default=None, ge=1, le=5),
    rfm_max: int | None = Query(default=None, ge=1, le=5),
    mcc_codes: list[str] = Query(default=[], description="категории кампании"),
    control_share: Decimal = Query(default=Decimal("0"), ge=0, le=0.5),
    session: AsyncSession = Depends(get_session_dep),
) -> AudienceEstimateResponse:
    row = (
        await session.execute(
            AUDIENCE_SQL,
            {
                "segment_ids": segment_ids,
                "rfm_min": rfm_min,
                "rfm_max": rfm_max,
                "mcc_codes": sorted(set(mcc_codes)),
            },
        )
    ).one()
    eligible = row.in_segments - row.without_consent - row.outside_rfm - row.opted_out
    in_control = round(eligible * control_share)
    return AudienceEstimateResponse(
        estimated_users=eligible - in_control,
        in_segments=row.in_segments,
        without_consent=row.without_consent,
        outside_rfm=row.outside_rfm,
        opted_out=row.opted_out,
        in_control=in_control,
    )
