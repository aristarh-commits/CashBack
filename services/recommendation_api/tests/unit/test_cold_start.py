"""B30: клиент без признаков — cold-start, а не 404.

Раньше боевая выдача отвечала 404 новому клиенту (до первого прогона ETL
признаков нет), mobile_api повторял запрос и считал его отказом — пять
новых клиентов открывали circuit breaker для всех на 30 с. Теперь выдача
отдаёт популярные категории (порядок популярности, score — базовая
вероятность модели, без SHAP), через тот же BRE и с той же записью показа.
Explain по-прежнему 404: объяснять нечего.
"""

from __future__ import annotations

import math
from unittest.mock import AsyncMock

import pytest

from tests.unit.fakes import CANDIDATES, POPULAR

NEW_USER = "22222222-2222-2222-2222-222222222222"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _serve(rec_app, mint, uid: str = NEW_USER, **params):
    return await rec_app.client.get(
        f"/recommendations/{uid}", params=params, headers=_auth(mint(iss="mobile-api"))
    )


async def test_new_user_gets_popular_offers_instead_of_404(rec_app, mint):
    resp = await _serve(rec_app, mint, top_k=5)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["cold_start"] is True
    assert [it["mcc_code"] for it in body["recommendations"]] == POPULAR
    base = 1.0 / (1.0 + math.exp(1.5))  # sigmoid(FakeExplainer.expected_value)
    for it in body["recommendations"]:
        assert math.isclose(it["score"], base)
        assert it["top_factors"] == {} and it["feature_values"] == {}
        assert it["recommendation_id"]  # показ записан, /respond найдёт строку
    assert math.isclose(body["base_value"], base)
    assert body["feature_interpretations"] == {}
    assert "Новый клиент" in body["rationale"]
    assert len(rec_app.db.inserted) == len(POPULAR)
    assert len(rec_app.producer.sent) == len(POPULAR)


async def test_cold_start_respects_top_k_and_bre(rec_app, mint):
    resp = await _serve(rec_app, mint, top_k=1)
    assert [it["mcc_code"] for it in resp.json()["recommendations"]] == POPULAR[:1]

    # Тот же оффер повторно не показывается — R3 работает и для cold-start.
    again = await _serve(rec_app, mint, top_k=1)
    assert [it["mcc_code"] for it in again.json()["recommendations"]] == POPULAR[1:2]


async def test_known_user_is_not_cold_start(rec_app, mint):
    from tests.unit.fakes import USER_ID

    body = (await _serve(rec_app, mint, uid=USER_ID)).json()
    assert body["cold_start"] is False
    # Оценки модели, а не одна базовая вероятность на всех.
    assert len({it["score"] for it in body["recommendations"]}) == len(CANDIDATES)


async def test_explain_stays_404_for_user_without_features(rec_app, mint):
    resp = await rec_app.client.get(
        f"/recommendations/{NEW_USER}/explain", headers=_auth(mint(iss="campaign-manager"))
    )
    assert resp.status_code == 404


async def test_feature_gap_is_reported_once_per_model_version(rec_app, mint, monkeypatch):
    """B31: модель ждёт признак, которого нет в feature store, — warning."""
    from app.api import recommendations as rec

    from tests.unit.fakes import USER_ID

    events: list[dict] = []
    monkeypatch.setattr(
        rec.log, "warning", lambda event, **kw: events.append({"event": event, **kw})
    )
    monkeypatch.setattr(rec, "_feature_gap_reported", set())
    loaded, _ = await rec_app.app.state.model_watcher.get_for_user(USER_ID)
    monkeypatch.setattr(loaded, "feature_columns", [*loaded.feature_columns, "model_score"])

    for _ in range(2):
        await _serve(rec_app, mint, uid=USER_ID)

    gaps = [e for e in events if e["event"] == "feature_parity_gap"]
    assert len(gaps) == 1 and gaps[0]["missing"] == ["model_score"]


# ── первый запуск: модели ещё нет ни у кого ─────────────────────────────────
@pytest.fixture()
def without_model(rec_app):
    def _set(*, first_launch: bool) -> None:
        watcher = rec_app.app.state.model_watcher
        watcher.version, watcher.no_model_yet = None, first_launch
        watcher.get_for_user = AsyncMock(return_value=(None, "prod"))

    return _set


async def test_first_launch_serves_offers_without_a_model(rec_app, mint, without_model):
    """Модель учится на ответах клиентов: без первых предложений её не будет."""
    from tests.unit.fakes import USER_ID

    without_model(first_launch=True)
    for uid, order in ((NEW_USER, POPULAR), (USER_ID, CANDIDATES)):
        resp = await _serve(rec_app, mint, uid=uid)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert [it["mcc_code"] for it in body["recommendations"]] == order
        assert {it["score"] for it in body["recommendations"]} == {0.0}
        assert all(it["recommendation_id"] for it in body["recommendations"])
        assert (body["model_version"], body["rationale"]) == (None, "")
    # Показ записан без версии: онлайн-CTR модели такие показы не считает.
    assert {row["model_version"] for row in rec_app.db.inserted} == {None}

    explain = await rec_app.client.get(
        f"/recommendations/{USER_ID}/explain", headers=_auth(mint(iss="campaign-manager"))
    )
    assert explain.status_code == 503


async def test_a_model_that_failed_to_load_is_not_a_first_launch(rec_app, mint, without_model):
    without_model(first_launch=False)
    assert (await _serve(rec_app, mint)).status_code == 503
    assert rec_app.db.inserted == []
