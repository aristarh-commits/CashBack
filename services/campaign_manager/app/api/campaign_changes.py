"""Пополнение бюджета и продление срока запущенной кампании (миграция 034).

Остальные её условия не меняются: клиентам уже обещаны ставка и категории. Бюджет
можно только увеличить, срок — только продлить, и делают это вдвоём, как запуск:

* ``POST   /campaigns/{id}/changes`` — запрос (``campaigns_edit``);
* ``POST   …/changes/{change_id}/approve`` и ``…/reject`` — решение другого
  сотрудника (``campaigns_approve``);
* ``DELETE …/changes/{change_id}`` — отозвать запрос (``campaigns_edit``).

Ждать решения может один запрос. Новые значения и отметка о решении записываются
одной транзакцией под блокировкой кампании: начисление, которое идёт в этот момент,
её дождётся.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import journal
from app.api.campaigns import ENDED, aware, load_campaign
from app.db import get_session_dep
from app.models import CampaignChange, CashbackCampaign
from app.rbac import require_permission
from app.schemas import CampaignChangeRejection, CampaignChangeRequest, CampaignResponse
from app.security import AuthUser

log = structlog.get_logger("api.campaign_changes")

router = APIRouter(prefix="/campaigns/{campaign_id}/changes", tags=["campaigns"])

_can_edit = require_permission("campaigns_edit")
_can_approve = require_permission("campaigns_approve")


async def _locked(session: AsyncSession, campaign_id: uuid.UUID) -> CashbackCampaign:
    row = await session.get(
        CashbackCampaign, campaign_id, with_for_update=True, populate_existing=True
    )
    if row is None:
        raise HTTPException(status_code=404, detail="campaign not found")
    return row


def _still_runs(row: CashbackCampaign) -> None:
    """Меняют только кампанию, которая работает или стоит на паузе."""
    if str(row.status) not in ("ACTIVE", "PAUSED") or row.archived_at is not None:
        raise HTTPException(
            status_code=409,
            detail=f"only a running campaign is topped up or extended (status={row.status})",
        )
    if aware(row.end_date) <= datetime.now(UTC):
        raise HTTPException(status_code=409, detail=ENDED)


async def _pending(
    session: AsyncSession, campaign_id: uuid.UUID, change_id: uuid.UUID
) -> CampaignChange:
    """Запрос, по которому ещё нет решения. Кампания уже заблокирована — второе
    решение по нему не проскочит."""
    change = await session.get(CampaignChange, change_id, populate_existing=True)
    if change is None or change.campaign_id != campaign_id:
        raise HTTPException(status_code=404, detail="change not found")
    if change.status != "PENDING":
        raise HTTPException(
            status_code=409, detail=f"the change is already decided (status={change.status})"
        )
    return change


def _record(
    session: AsyncSession,
    current: AuthUser,
    what: str,
    row: CashbackCampaign,
    change: CampaignChange,
    note: str | None = None,
) -> None:
    was = {"budget_total": change.budget_from, "end_date": change.end_from}
    asked = {"budget_total": change.budget_to, "end_date": change.end_to}
    journal.record(
        session,
        current,
        f"campaign.change_{what}",
        row.name,
        target_id=row.campaign_id,
        changes=journal.diff(was, {f: value for f, value in asked.items() if value is not None}),
        note=note,
    )


async def _decide(
    session: AsyncSession,
    row: CashbackCampaign,
    change: CampaignChange,
    status: str,
    current: AuthUser,
    reason: str | None = None,
) -> CampaignResponse:
    change.status = status
    change.decided_by = uuid.UUID(current.user_id)
    change.decided_at = datetime.now(UTC)
    change.reason = reason
    campaign_id = change.campaign_id
    _record(session, current, status.lower(), row, change, reason)
    await session.commit()
    log.info(
        "campaign_change_decided",
        campaign_id=str(campaign_id),
        change_id=str(change.change_id),
        status=status,
        by=current.email,
    )
    return await load_campaign(session, campaign_id)


@router.post("", response_model=CampaignResponse, status_code=201)
async def request_change(
    campaign_id: uuid.UUID,
    payload: CampaignChangeRequest,
    current: AuthUser = Depends(_can_edit),
    session: AsyncSession = Depends(get_session_dep),
) -> CampaignResponse:
    """Запросить пополнение или продление. Кампания пока работает как работала."""
    row = await _locked(session, campaign_id)
    _still_runs(row)
    waiting = await session.execute(
        select(CampaignChange.change_id).where(
            CampaignChange.campaign_id == campaign_id, CampaignChange.status == "PENDING"
        )
    )
    if waiting.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="a change is already waiting for approval")
    if payload.budget_total is not None and payload.budget_total <= row.budget_total:
        raise HTTPException(status_code=422, detail="budget_total can only grow")
    if payload.end_date is not None and payload.end_date <= aware(row.end_date):
        raise HTTPException(status_code=422, detail="end_date can only move later")
    change = CampaignChange(
        campaign_id=campaign_id,
        budget_from=row.budget_total,
        budget_to=payload.budget_total,
        end_from=row.end_date,
        end_to=payload.end_date,
        requested_by=uuid.UUID(current.user_id),
        requested_at=datetime.now(UTC),
    )
    session.add(change)
    _record(session, current, "requested", row, change)
    await session.commit()
    log.info("campaign_change_requested", campaign_id=str(campaign_id), by=current.email)
    return await load_campaign(session, campaign_id)


@router.post("/{change_id}/approve", response_model=CampaignResponse)
async def approve_change(
    campaign_id: uuid.UUID,
    change_id: uuid.UUID,
    current: AuthUser = Depends(_can_approve),
    session: AsyncSession = Depends(get_session_dep),
) -> CampaignResponse:
    """Подтвердить: новый бюджет и срок действуют сразу. Тому, кто запросил, — 403,
    даже администратору; в БД это же держит ``ck_campaign_change_two_people``."""
    row = await _locked(session, campaign_id)
    change = await _pending(session, campaign_id, change_id)
    if change.requested_by == uuid.UUID(current.user_id):
        raise HTTPException(
            status_code=403,
            detail="you requested this change — another employee has to approve it",
        )
    _still_runs(row)
    if change.budget_to is not None:
        row.budget_total = change.budget_to
    if change.end_to is not None:
        row.end_date = change.end_to
    return await _decide(session, row, change, "APPROVED", current)


@router.post("/{change_id}/reject", response_model=CampaignResponse)
async def reject_change(
    campaign_id: uuid.UUID,
    change_id: uuid.UUID,
    payload: CampaignChangeRejection,
    current: AuthUser = Depends(_can_approve),
    session: AsyncSession = Depends(get_session_dep),
) -> CampaignResponse:
    """Отклонить с причиной: бюджет и срок остаются прежними."""
    row = await _locked(session, campaign_id)
    change = await _pending(session, campaign_id, change_id)
    return await _decide(session, row, change, "REJECTED", current, payload.reason)


@router.delete("/{change_id}", response_model=CampaignResponse)
async def withdraw_change(
    campaign_id: uuid.UUID,
    change_id: uuid.UUID,
    current: AuthUser = Depends(_can_edit),
    session: AsyncSession = Depends(get_session_dep),
) -> CampaignResponse:
    """Отозвать запрос, пока по нему нет решения."""
    row = await _locked(session, campaign_id)
    change = await _pending(session, campaign_id, change_id)
    return await _decide(session, row, change, "WITHDRAWN", current)
