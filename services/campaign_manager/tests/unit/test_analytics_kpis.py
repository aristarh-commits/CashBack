"""Unit tests for phase-24 analytics (kpis / segment_id / pending).

Полные агрегаты требуют БД (integration). Здесь — чистая логика: маппинг
корзина→децили, дельта-тренд и pending-контракт воронки (доставлено, но нет
откликов → пост-доставочные стадии «ждут данных»).
"""

from __future__ import annotations

from app.api.analytics import (
    FUNNEL_STAGES,
    MIN_TREND_BASE,
    _deciles_for,
    _delta_pct,
    _funnel_steps,
)


# ── helpers ───────────────────────────────────────────────────────────────────
def test_deciles_for_maps_buckets():
    assert _deciles_for("premium") == [9, 10]
    assert _deciles_for("mass") == [5, 6, 7, 8]
    assert _deciles_for("business") == [1]


def test_deciles_for_none_without_filter():
    assert _deciles_for(None) is None
    assert _deciles_for("") is None


def test_delta_pct():
    assert _delta_pct(110, 100, n_now=110, n_prev=100) == 10.0
    assert _delta_pct(80, 100, n_now=80, n_prev=100) == -20.0
    assert _delta_pct(5, 0, n_now=50, n_prev=50) is None  # нет базы


def test_delta_pct_is_none_on_small_base():
    # B11: 194 показа против 14 — не «▲1286 %», а «—».
    assert _delta_pct(194, 14, n_now=194, n_prev=14) is None
    assert _delta_pct(14, 194, n_now=14, n_prev=194) is None
    n = MIN_TREND_BASE
    assert _delta_pct(0.2, 0.1, n_now=n, n_prev=n) == 100.0  # CTR: база — показы


# ── funnel pending contract ───────────────────────────────────────────────────
def _steps(target, received, opened, accepted, transacted, paid):
    return _funnel_steps(
        dict(
            zip(FUNNEL_STAGES, (target, received, opened, accepted, transacted, paid), strict=True)
        )
    )


def test_funnel_marks_post_delivery_pending_when_no_response():
    steps = _steps(2000, 1000, 0, 0, 0, 0)
    pending = {s.name: s.pending for s in steps}
    assert pending["target_audience"] is False
    assert pending["received"] is False
    # доставлено (received=1000), откликов нет (opened=0) → стадии 3–6 pending
    assert pending["opened"] is True
    assert pending["accepted"] is True
    assert pending["transacted"] is True
    assert pending["cashback_paid"] is True


def test_funnel_not_pending_when_responses_exist():
    assert all(s.pending is False for s in _steps(2000, 1000, 500, 200, 100, 90))


def test_funnel_not_pending_when_nothing_delivered():
    # received=0 → это «нет доставки», а не «ждём отклика»; pending не ставим.
    assert all(s.pending is False for s in _steps(2000, 0, 0, 0, 0, 0))


def test_funnel_paid_stage_pending_until_settled():
    # Начисления есть, выплат нет (PENDING → PAID в контуре не моделируется):
    # последняя стадия «ждёт данных», а не провал воронки.
    pending = {s.name: s.pending for s in _steps(2000, 1000, 500, 200, 100, 0)}
    assert pending == {
        "target_audience": False,
        "received": False,
        "opened": False,
        "accepted": False,
        "transacted": False,
        "cashback_paid": True,
    }


def test_funnel_drop_off_is_share_of_previous_step():
    steps = _steps(2000, 1000, 500, 200, 100, 90)
    assert [s.drop_off_pct for s in steps] == [0.0, 50.0, 50.0, 60.0, 50.0, 10.0]
