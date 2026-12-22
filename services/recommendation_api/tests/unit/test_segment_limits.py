"""B32: R7 видит сегмент клиента — из users.segment_id, а не из признаков.

ETL не кладёт segment_id в features:*, поэтому R7 всегда получал None и
пропускал (SKIP) лимиты по сегментам: работал только глобальный
выключатель. Теперь сегмент приходит строкой запроса кампаний.
"""
from __future__ import annotations

import json

from tests.unit.fakes import CANDIDATES, USER_ID

NO_SEGMENT_FEATURES = {"recency_days": 3, "frequency_total": 42}


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _serve(rec_app, mint):
    resp = await rec_app.client.get(
        f"/recommendations/{USER_ID}", params={"top_k": 5},
        headers=_auth(mint(iss="mobile-api")))
    assert resp.status_code == 200, resp.text
    return [it["mcc_code"] for it in resp.json()["recommendations"]]


async def _limits(rec_app, **buckets):
    await rec_app.redis.set("ml_limits:snapshot",
                            json.dumps({"global_enabled": True, "buckets": buckets}))


async def _features_without_segment(rec_app):
    await rec_app.redis.set(f"features:{USER_ID}", json.dumps(NO_SEGMENT_FEATURES))


async def test_bucket_disabled_for_users_segment_rejects_offers(rec_app, mint):
    await _features_without_segment(rec_app)
    rec_app.db.user_segment_id = 9                       # premium
    await _limits(rec_app, premium={"enabled": False})
    assert await _serve(rec_app, mint) == []


async def test_rate_cap_of_users_bucket_applies(rec_app, mint):
    """Ставка кампаний 5% выше потолка 3% корзины young → REJECT; потолок
    другой корзины на клиента не влияет."""
    await _features_without_segment(rec_app)
    rec_app.db.user_segment_id = 3                       # young
    await _limits(rec_app, young={"max_rate": 3}, premium={"max_rate": 50})
    assert await _serve(rec_app, mint) == []


async def test_other_buckets_limits_do_not_touch_the_user(rec_app, mint):
    await _features_without_segment(rec_app)
    rec_app.db.user_segment_id = 5                       # mass
    await _limits(rec_app, premium={"enabled": False}, young={"max_rate": 1})
    assert sorted(await _serve(rec_app, mint)) == sorted(CANDIDATES)


async def test_postgres_segment_wins_over_features(rec_app, mint):
    """В признаках (FEATURES) segment_id 5 — mass, в users — 9: решает users."""
    rec_app.db.user_segment_id = 9
    await _limits(rec_app, premium={"enabled": False})
    assert await _serve(rec_app, mint) == []


async def test_unknown_segment_skips_bucket_limits(rec_app, mint):
    await _features_without_segment(rec_app)
    rec_app.db.user_segment_id = None
    await _limits(rec_app, premium={"enabled": False}, mass={"enabled": False})
    assert sorted(await _serve(rec_app, mint)) == sorted(CANDIDATES)
