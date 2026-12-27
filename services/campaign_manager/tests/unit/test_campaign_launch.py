"""Запуск черновика вдвоём: отправить, подтвердить, вернуть (миграция 032).

Правила обработчиков без БД. Те же маршруты на настоящем Postgres, гонка двух
подтверждений и ограничение ``ck_campaign_two_people`` —
tests/integration/test_launch_approval.py.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.api.campaigns import (
    approve_campaign,
    return_campaign,
    submit_campaign,
    update_campaign,
)
from app.models import CashbackCampaign
from app.schemas import CampaignLaunchVersion, CampaignReturn, CampaignUpdate
from fastapi import HTTPException

from tests.unit.fakes import ScriptedSession, journaled

NOW = datetime.now(UTC)
AUTHOR, SENDER, COLLEAGUE = (uuid.uuid4() for _ in range(3))
NAMES = [(AUTHOR, "Ольга Новикова"), (SENDER, "Мария Соколова"), (COLLEAGUE, "Дмитрий Иванов")]
CATEGORIES = [("5411", None), ("5812", Decimal("700"))]


def _campaign(*, submitted: bool, status: str = "DRAFT", **changes) -> CashbackCampaign:
    fields = {
        "campaign_id": uuid.uuid4(),
        "name": "Продукты 5%",
        "target_segment_ids": [5],
        "cashback_rate": Decimal("5"),
        "min_transaction_amount": Decimal("500"),
        "budget_total": Decimal("100000"),
        "budget_spent": Decimal("0"),
        "status": status,
        "start_date": NOW - timedelta(days=1),
        "end_date": NOW + timedelta(days=30),
        "allowed_channels": ["ONLINE"],
        "require_existing_behavior": False,
        "auto_pause": True,
        "control_share": Decimal("0.1"),
        "created_by": AUTHOR,
        "submitted_by": SENDER if submitted else None,
        "submitted_at": NOW if submitted else None,
    }
    return CashbackCampaign(**{**fields, **changes})


def _user(user_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(user_id=str(user_id), email="someone@bank.ru", role="ADMIN")


def _session(row: CashbackCampaign, *before) -> ScriptedSession:
    """``before`` — ответы до чтения готовой кампании: категории и имена."""
    return ScriptedSession(*before, CATEGORIES, NAMES, rows={row.campaign_id: row})


async def _refused(call) -> tuple[int, str]:
    with pytest.raises(HTTPException) as exc:
        await call
    return exc.value.status_code, exc.value.detail


SEEN = CampaignLaunchVersion(submitted_at=NOW)


async def test_submitted_draft_stays_a_draft_and_names_the_sender():
    row = _campaign(submitted=False, return_reason="Бюджет велик")
    session = _session(row)
    answer = await submit_campaign(row.campaign_id, current=_user(SENDER), session=session)
    assert (answer.status, session.commits) == ("DRAFT", 1)
    assert journaled(session) == ["campaign.submitted"]
    assert (answer.launch.author, answer.launch.submitted_by_name) == (
        "Ольга Новикова",
        "Мария Соколова",
    )
    assert answer.launch.submitted_at is not None
    assert answer.launch.return_reason is None  # прежний возврат исправлен
    assert answer.min_tx_amounts == {"5812": Decimal("700")}


@pytest.mark.parametrize(
    ("row", "detail"),
    [
        (_campaign(submitted=True), "campaign is already submitted for launch"),
        (
            _campaign(submitted=False, end_date=NOW - timedelta(hours=1)),
            "campaign has already ended (end_date has passed)",
        ),
        (
            _campaign(submitted=False, status="PAUSED"),
            "only DRAFT campaigns are launched (status=PAUSED)",
        ),
    ],
)
async def test_what_cannot_be_submitted(row, detail):
    session = _session(row)
    call = submit_campaign(row.campaign_id, current=_user(SENDER), session=session)
    assert await _refused(call) == (409, detail)
    assert session.commits == 0


async def test_unknown_campaign_is_404():
    call = submit_campaign(uuid.uuid4(), current=_user(SENDER), session=ScriptedSession())
    assert await _refused(call) == (404, "campaign not found")


@pytest.mark.parametrize("starts_in", [timedelta(days=-1), timedelta(days=3)])
async def test_colleague_launches(starts_in):
    row = _campaign(submitted=True, start_date=NOW + starts_in)
    session = _session(row)
    answer = await approve_campaign(
        row.campaign_id, SEEN, current=_user(COLLEAGUE), session=session
    )
    assert (answer.previous, answer.current) == ("DRAFT", "ACTIVE")
    assert answer.starts_in_future is (starts_in > timedelta(0))
    assert (row.status, row.approved_by, session.commits) == ("ACTIVE", COLLEAGUE, 1)
    assert journaled(session) == ["campaign.launched"]


@pytest.mark.parametrize("who", [AUTHOR, SENDER])
async def test_neither_author_nor_sender_launches(who):
    row = _campaign(submitted=True)
    session = _session(row)
    call = approve_campaign(row.campaign_id, SEEN, current=_user(who), session=session)
    assert (await _refused(call))[0] == 403
    assert (row.status, session.commits, journaled(session)) == ("DRAFT", 0, [])


@pytest.mark.parametrize(
    ("row", "detail"),
    [
        (_campaign(submitted=False), "campaign is not submitted for launch"),
        (
            _campaign(submitted=True, submitted_at=NOW + timedelta(minutes=1)),
            "campaign changed after you opened it — reload and check it",
        ),
        (
            _campaign(submitted=True, end_date=NOW - timedelta(hours=1)),
            "campaign has already ended (end_date has passed)",
        ),
    ],
)
async def test_only_the_version_that_was_seen_is_launched(row, detail):
    session = _session(row)
    call = approve_campaign(row.campaign_id, SEEN, current=_user(COLLEAGUE), session=session)
    assert await _refused(call) == (409, detail)
    assert (row.status, session.commits) == ("DRAFT", 0)


async def test_returned_draft_waits_for_its_author():
    row = _campaign(submitted=True)
    payload = CampaignReturn(submitted_at=NOW, reason="  Бюджет велик ")
    session = _session(row)
    answer = await return_campaign(
        row.campaign_id, payload, current=_user(COLLEAGUE), session=session
    )
    [entry] = session.added
    assert (entry.action, entry.note) == ("campaign.returned", "Бюджет велик")
    assert answer.launch.return_reason == "Бюджет велик"
    assert (answer.launch.submitted_at, answer.launch.submitted_by) == (None, None)


async def test_edit_withdraws_the_submission():
    row = _campaign(submitted=True)
    session = _session(row, CATEGORIES)
    payload = CampaignUpdate(budget_total=Decimal("200000"), cashback_rate=Decimal("5.00"))
    answer = await update_campaign(row.campaign_id, payload, current=_user(AUTHOR), session=session)
    assert answer.budget_total == Decimal("200000")
    assert (row.submitted_by, row.submitted_at) == (None, None)
    [entry] = session.added  # ставка та же — в журнале только бюджет
    assert entry.changes == [{"field": "budget_total", "was": "100000", "now": "200000"}]
