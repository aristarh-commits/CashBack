"""GET /v1/mobile/notifications/{user_id} — входящие in-app (B52).

Пишет их transaction_listener (InAppAdapter), читает mobile_api: формат
ключа и полей записи сверяется с исходником писателя — разъедутся, упадёт
этот тест. Сообщения о выплате и о возврате берутся из журнала начислений. Все
выборки — на настоящем Postgres (tests/integration/test_offer_lifecycle.py).
"""

from __future__ import annotations

import ast
import json
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from app.api import mobile

from tests.conftest import bearer, make_token
from tests.unit.fakes import build_app

PIPELINE = (
    Path(__file__).resolve().parents[3]
    / "transaction_listener"
    / "app"
    / "notification"
    / "pipeline.py"
)


def _writer() -> tuple[str, set[str]]:
    """QUEUE_FMT и ключи payload из InAppAdapter.deliver писателя."""
    tree = ast.parse(PIPELINE.read_text(encoding="utf-8"))
    (cls,) = (n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "InAppAdapter")
    fmt = next(
        n.value.value
        for n in cls.body
        if isinstance(n, ast.Assign) and n.targets[0].id == "QUEUE_FMT"
    )
    payload = next(
        n.value
        for n in ast.walk(cls)
        if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", None) == "payload"
    )
    return fmt, {k.value for k in payload.keys}


def test_reader_matches_the_in_app_writer():
    fmt, keys = _writer()
    assert fmt == mobile.IN_APP_QUEUE_FMT
    assert {"recommendation_id", "campaign_id", "mcc_code", "delivered_at"} <= keys


class _Redis:
    def __init__(self, items=None, fail=False):
        self.items = items or []
        self.fail = fail
        self.calls = []

    async def lrange(self, key, start, stop):
        self.calls.append((key, start, stop))
        if self.fail:
            raise ConnectionError("redis down")
        return self.items[start : stop + 1]


@pytest.fixture()
async def inbox():
    built = build_app()
    transport = httpx.ASGITransport(app=built.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield built, client


async def _get(client, uid):
    return await client.get(
        f"/v1/mobile/notifications/{uid}", headers=bearer(make_token(sub=str(uid)))
    )


async def test_queue_without_offers_asks_only_for_own_ledger(inbox):
    built, client = inbox
    me = uuid.uuid4()
    built.app.state.redis = _Redis(items=["{broken", json.dumps({"mcc_code": "5411"})])

    resp = await _get(client, me)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"user_id": str(me), "notifications": []}
    assert built.app.state.redis.calls == [(f"in_app_queue:{me}", 0, 49)]
    [(payouts, params), (refunds, refund_params)] = built.db.calls
    assert "FROM cashback_accruals WHERE user_id = :uid" in payouts
    assert "WHERE a.user_id = :uid AND a.refunded_cashback > 0" in refunds
    assert params["uid"] == refund_params["uid"] == me


@pytest.mark.parametrize(
    ("now", "tz", "this_month", "prev_month"),
    [
        # 1 января по Москве наступает в 21:00 UTC 31 декабря.
        ("2026-12-31T20:59:59+00:00", "Europe/Moscow", "2026-12-01", "2026-11-01"),
        ("2026-12-31T21:00:00+00:00", "Europe/Moscow", "2027-01-01", "2026-12-01"),
        ("2026-12-31T14:00:00+00:00", "Asia/Vladivostok", "2027-01-01", "2026-12-01"),
        ("2027-03-31T12:00:00+00:00", "Europe/Moscow", "2027-03-01", "2027-02-01"),
    ],
)
def test_payout_months_follow_the_payout_calendar(now, tz, this_month, prev_month):
    zone = ZoneInfo(tz)
    assert mobile._payout_months(datetime.fromisoformat(now), zone) == tuple(
        datetime.fromisoformat(day).replace(tzinfo=zone) for day in (this_month, prev_month)
    )


async def test_redis_failure_is_503_not_an_empty_inbox(inbox):
    built, client = inbox
    built.app.state.redis = _Redis(fail=True)

    resp = await _get(client, uuid.uuid4())

    assert resp.status_code == 503, resp.text
    assert built.db.calls == []


async def test_open_offers_are_looked_up_only_for_self(inbox):
    built, client = inbox
    me, rid = uuid.uuid4(), uuid.uuid4()
    built.app.state.redis = _Redis(items=[json.dumps({"recommendation_id": str(rid)})])

    resp = await _get(client, me)

    assert resp.status_code == 200, resp.text
    [params] = built.db.params_of("SELECT r.recommendation_id")
    assert params == {"uid": me, "ids": [str(rid)]}
