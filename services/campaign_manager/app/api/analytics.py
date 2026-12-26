"""Analytics endpoints — funnel, segment×MCC matrix, cohorts, top campaigns."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import false, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session_dep
from app.effects import load_effects
from app.models import (
    CampaignCategory,
    CashbackAccrual,
    CashbackCampaign,
    Recommendation,
    User,
)
from app.rbac import require_permission
from app.schemas import (
    ChannelStats,
    CohortRetentionCell,
    DailyTrendPoint,
    DailyTrendResponse,
    FunnelResponse,
    FunnelStep,
    KpiResponse,
    KpiTrends,
    SegmentMatrixCell,
    TopCampaignItem,
)
from app.segments import SEGMENT_BUCKETS, bucket_of

# Право analytics (B35): раньше хватало логина — MARKETER без analytics
# получал все отчёты и UUID клиентов.
router = APIRouter(
    prefix="/analytics",
    tags=["analytics"],
    dependencies=[Depends(require_permission("analytics"))],
)

# Валидный сегмент-фильтр — витринная корзина (фаза 24).
_SEGMENT_PATTERN = "^(premium|mass|young|senior|business)$"


def _deciles_for(segment_id: str | None) -> list[int] | None:
    """Корзина (premium/…) → её децили, либо None (без фильтра)."""
    if not segment_id:
        return None
    return SEGMENT_BUCKETS.get(segment_id)


def _safe_pct(child: int, parent: int) -> float:
    if parent == 0:
        return 0.0
    return round((parent - child) / parent * 100.0, 2)


# Минимум наблюдений (показов / начислений) в КАЖДОМ из двух периодов, чтобы
# дельта что-то значила (B11): сид кладёт почти всё в последние недели, и
# сравнение с почти пустым прошлым периодом давало ▲1286 %.
MIN_TREND_BASE = 30


def _delta_pct(now: float, prev: float, *, n_now: int, n_prev: int) -> float | None:
    """Дельта текущего периода к предыдущему, % — или None («—» в UI), если
    в любом из периодов меньше ``MIN_TREND_BASE`` наблюдений или базы нет."""
    if min(n_now, n_prev) < MIN_TREND_BASE or prev <= 0:
        return None
    return round((now - prev) / prev * 100.0, 1)


# ---------------------------------------------------------------------------
# Funnel:
#   target_audience → received → opened → accepted → transacted → cashback_paid
#
# Единица каждого шага — клиент (COUNT DISTINCT user_id, B33): раньше шаги
# смешивали клиентов, строки рекомендаций и строки начислений — отсюда
# отрицательный drop-off и «400 % от принявших». Шаги вложены друг в друга:
#   received      — клиенты с предложением за период;
#   opened        — из них ответившие (ACCEPTED / DECLINED / SNOOZE);
#                   EXPIRED — никто не ответил, это не «открыто»;
#   accepted      — принявшие;
#   transacted    — получившие начисление по принятому предложению
#                   (cashback_accruals.recommendation_id, этап C);
#   cashback_paid — то же, начисление в статусе PAID.
# PAID начисление становится, когда сотрудник подтвердил зачисление по реестру
# (страница «Выплаты»); в реестр оно входит с 1-го числа месяца, следующего за
# месяцем покупки. Пока не выплачено ни одно, последний шаг помечается pending
# («ждёт данных»), а не рисуется провалом до нуля.
# ---------------------------------------------------------------------------
_FUNNEL_SQL = text(
    """
    WITH recs AS (
        SELECT r.recommendation_id, r.user_id, r.response_status
          FROM recommendations r
         WHERE r.generated_at >= :cutoff
           AND (CAST(:campaign_id AS uuid) IS NULL
                OR r.campaign_id = CAST(:campaign_id AS uuid))
           AND (CAST(:deciles AS int[]) IS NULL
                OR r.user_id IN (SELECT u.user_id FROM users u
                                  WHERE u.segment_id = ANY(CAST(:deciles AS int[]))))
    )
    SELECT count(DISTINCT r.user_id) AS received,
           count(DISTINCT r.user_id) FILTER (
               WHERE r.response_status IN ('ACCEPTED', 'DECLINED', 'SNOOZE')) AS opened,
           count(DISTINCT r.user_id) FILTER (
               WHERE r.response_status = 'ACCEPTED')                         AS accepted,
           count(DISTINCT a.user_id) FILTER (
               WHERE r.response_status = 'ACCEPTED')                         AS transacted,
           count(DISTINCT a.user_id) FILTER (
               WHERE r.response_status = 'ACCEPTED' AND a.status = 'PAID')   AS cashback_paid
      FROM recs r
      -- recommendation_id в журнале UNIQUE (миграция 009): строки не множатся.
      -- Покупка, возвращённая целиком, не считается (миграция 021).
      LEFT JOIN cashback_accruals a ON a.recommendation_id = r.recommendation_id
                                   AND a.refunded_amount < a.transaction_amount
    """
)

FUNNEL_STAGES = ("target_audience", "received", "opened", "accepted", "transacted", "cashback_paid")


def _funnel_steps(counts: dict[str, int]) -> list[FunnelStep]:
    """Шаги воронки с drop-off и pending-контрактом (фаза 24).

    * доставлено, но откликов нет (received > 0, opened == 0) — стадии после
      доставки «ждут данных»;
    * начисления есть, но ни одно ещё не выплачено (transacted > 0,
      cashback_paid == 0) — последняя стадия «ждёт данных».
    """
    received, opened = counts["received"], counts["opened"]
    delivered_no_response = received > 0 and opened == 0
    not_settled = counts["transacted"] > 0 and counts["cashback_paid"] == 0
    steps: list[FunnelStep] = []
    prev = counts[FUNNEL_STAGES[0]]
    for idx, name in enumerate(FUNNEL_STAGES):
        value = int(counts[name])
        pending = (idx >= 2 and delivered_no_response) or (name == "cashback_paid" and not_settled)
        steps.append(
            FunnelStep(
                name=name,
                count=value,
                pending=pending,
                drop_off_pct=_safe_pct(value, prev) if idx > 0 else 0.0,
            )
        )
        prev = value
    return steps


@router.get("/funnel", response_model=FunnelResponse)
async def funnel(
    campaign_id: uuid.UUID | None = Query(default=None),
    period: int = Query(default=30, ge=1, le=365, description="period in days"),
    segment_id: str | None = Query(default=None, pattern=_SEGMENT_PATTERN),
    session: AsyncSession = Depends(get_session_dep),
) -> FunnelResponse:
    cutoff = datetime.now(UTC) - timedelta(days=period)
    deciles = _deciles_for(segment_id)  # фильтр по корзине (фаза 24)

    # 1. Target audience — клиенты целевых сегментов кампании (пустой список
    #    сегментов — все клиенты, как в eligible_campaigns) или все клиенты
    #    без кампании, сужение по сегмент-фильтру. Неизвестная кампания — 0.
    target_q = select(func.count(User.user_id)).where(User.anonymised_at.is_(None))
    if campaign_id is not None:
        camp = await session.get(CashbackCampaign, campaign_id)
        if camp is None:
            target_q = target_q.where(false())
        elif camp.target_segment_ids:
            target_q = target_q.where(User.segment_id.in_(list(camp.target_segment_ids)))
    if deciles is not None:
        target_q = target_q.where(User.segment_id.in_(deciles))
    target = (await session.execute(target_q)).scalar_one() or 0

    row = (
        (
            await session.execute(
                _FUNNEL_SQL,
                {
                    "cutoff": cutoff,
                    "campaign_id": str(campaign_id) if campaign_id else None,
                    "deciles": deciles,
                },
            )
        )
        .mappings()
        .one()
    )
    counts = {"target_audience": int(target)}
    counts.update({name: int(row[name] or 0) for name in FUNNEL_STAGES[1:]})
    return FunnelResponse(campaign_id=campaign_id, period_days=period, steps=_funnel_steps(counts))


# ---------------------------------------------------------------------------
# Aggregated KPIs (фаза 24) — единый источник для дашборда и аналитики.
# ---------------------------------------------------------------------------
async def _rec_count(session, *, since, until, campaign_ids, deciles, accepted=False) -> int:
    q = (
        select(func.count())
        .select_from(Recommendation)
        .where(
            Recommendation.generated_at >= since,
            Recommendation.generated_at < until,
        )
    )
    if campaign_ids is not None:
        q = q.where(Recommendation.campaign_id.in_(campaign_ids))
    if accepted:
        q = q.where(Recommendation.response_status == "ACCEPTED")
    if deciles is not None:
        q = q.where(
            Recommendation.user_id.in_(select(User.user_id).where(User.segment_id.in_(deciles)))
        )
    return int((await session.execute(q)).scalar_one() or 0)


async def _accrual_sum(session, *, since, until, campaign_ids, deciles) -> tuple[float, int]:
    """Сумма начислений за период и их число (база тренда)."""
    q = select(func.coalesce(func.sum(CashbackAccrual.cashback_amount), 0), func.count()).where(
        CashbackAccrual.accrued_at >= since,
        CashbackAccrual.accrued_at < until,
    )
    if campaign_ids is not None:
        q = q.where(CashbackAccrual.campaign_id.in_(campaign_ids))
    if deciles is not None:
        q = q.where(
            CashbackAccrual.user_id.in_(select(User.user_id).where(User.segment_id.in_(deciles)))
        )
    total, n = (await session.execute(q)).one()
    return float(total or 0), int(n or 0)


@router.get("/kpis", response_model=KpiResponse)
async def kpis(
    campaign_id: uuid.UUID | None = Query(default=None),
    period: int = Query(default=30, ge=1, le=365, description="period in days"),
    segment_id: str | None = Query(default=None, pattern=_SEGMENT_PATTERN),
    session: AsyncSession = Depends(get_session_dep),
) -> KpiResponse:
    now = datetime.now(UTC)
    cur_since = now - timedelta(days=period)
    prev_since = now - timedelta(days=2 * period)
    deciles = _deciles_for(segment_id)

    # ---- Выборка кампаний: конкретная или активные+приостановленные --------
    # (без архивных: в работу они не вернутся и в списках скрыты)
    camp_q = select(CashbackCampaign)
    if campaign_id is not None:
        camp_q = camp_q.where(CashbackCampaign.campaign_id == campaign_id)
    else:
        camp_q = camp_q.where(
            CashbackCampaign.status.in_(["ACTIVE", "PAUSED"]),
            CashbackCampaign.archived_at.is_(None),
        )
    campaigns = (await session.execute(camp_q)).scalars().all()
    campaign_ids = [c.campaign_id for c in campaigns]

    budget = sum((c.budget_total for c in campaigns), Decimal("0"))
    spent = sum((c.budget_spent for c in campaigns), Decimal("0"))

    # ---- Reach: уникальные пользователи целевых сегментов ∩ фильтра --------
    # Кампания без целевых сегментов адресована всем (как в
    # eligible_campaigns); нет кампаний — нет и охвата (B33).
    reach = 0
    if campaigns:
        reach_q = select(func.count(User.user_id)).where(User.anonymised_at.is_(None))
        if all(c.target_segment_ids for c in campaigns):
            seg_union = {s for c in campaigns for s in c.target_segment_ids}
            reach_q = reach_q.where(User.segment_id.in_(sorted(seg_union)))
        if deciles is not None:
            reach_q = reach_q.where(User.segment_id.in_(deciles))
        reach = int((await session.execute(reach_q)).scalar_one() or 0)

    # ---- CTR + тренды: текущий период vs предыдущий ------------------------
    # Только выбранные кампании: без активных счётчики — нули, а не история
    # всех кампаний (B33; пустой IN — ложь).
    ids_filter = [campaign_id] if campaign_id is not None else campaign_ids
    recv_now = await _rec_count(
        session, since=cur_since, until=now, campaign_ids=ids_filter, deciles=deciles
    )
    acc_now = await _rec_count(
        session, since=cur_since, until=now, campaign_ids=ids_filter, deciles=deciles, accepted=True
    )
    recv_prev = await _rec_count(
        session, since=prev_since, until=cur_since, campaign_ids=ids_filter, deciles=deciles
    )
    acc_prev = await _rec_count(
        session,
        since=prev_since,
        until=cur_since,
        campaign_ids=ids_filter,
        deciles=deciles,
        accepted=True,
    )
    spent_now, n_acc_now = await _accrual_sum(
        session, since=cur_since, until=now, campaign_ids=ids_filter, deciles=deciles
    )
    spent_prev, n_acc_prev = await _accrual_sum(
        session, since=prev_since, until=cur_since, campaign_ids=ids_filter, deciles=deciles
    )

    avg_ctr = round(acc_now / recv_now, 6) if recv_now else 0.0
    ctr_prev = acc_prev / recv_prev if recv_prev else 0.0
    trends = KpiTrends(
        reach=_delta_pct(recv_now, recv_prev, n_now=recv_now, n_prev=recv_prev),
        spent=_delta_pct(spent_now, spent_prev, n_now=n_acc_now, n_prev=n_acc_prev),
        ctr=_delta_pct(avg_ctr, ctr_prev, n_now=recv_now, n_prev=recv_prev),
    )
    return KpiResponse(
        campaigns_count=len(campaigns),
        reach=reach,
        spent=spent,
        budget=budget,
        avg_ctr=avg_ctr,
        trends=trends,
        accrued=Decimal(str(spent_now)),
        # Контракт фазы 24: есть расход ИЛИ отклики (B33: было «и» — кампания
        # с откликами, но без начислений, считалась пустой).
        has_data=(spent > 0 or avg_ctr > 0),
    )


# ---------------------------------------------------------------------------
# Segment × MCC matrix with CTR
# ---------------------------------------------------------------------------
@router.get("/segment-matrix", response_model=list[SegmentMatrixCell])
async def segment_matrix(
    period: int = Query(default=30, ge=1, le=365),
    segment_id: str | None = Query(default=None, pattern=_SEGMENT_PATTERN),
    session: AsyncSession = Depends(get_session_dep),
) -> list[SegmentMatrixCell]:
    cutoff = datetime.now(UTC) - timedelta(days=period)
    deciles = _deciles_for(segment_id)
    params: dict = {"cutoff": cutoff}
    seg_clause = ""
    if deciles is not None:
        seg_clause = "AND u.segment_id = ANY(:deciles)"
        params["deciles"] = deciles
    sql = text(
        f"""
        SELECT u.segment_id::int               AS segment_id,
               r.mcc_code                      AS mcc_code,
               COUNT(*)                        AS impressions,
               SUM(CASE WHEN r.response_status = 'ACCEPTED' THEN 1 ELSE 0 END)
                                               AS accepted,
               -- recommendation_id в журнале UNIQUE: строки не множатся
               COUNT(a.recommendation_id)      AS converted
          FROM recommendations r
          JOIN users u USING (user_id)
          LEFT JOIN cashback_accruals a ON a.recommendation_id = r.recommendation_id
                                       AND a.refunded_amount < a.transaction_amount
         WHERE r.generated_at >= :cutoff
           AND u.segment_id IS NOT NULL
           {seg_clause}
         GROUP BY u.segment_id, r.mcc_code
         ORDER BY segment_id, mcc_code
        """
    )
    rows = (await session.execute(sql, params)).mappings().all()
    out: list[SegmentMatrixCell] = []
    for r in rows:
        impressions = int(r["impressions"])
        accepted = int(r["accepted"] or 0)
        ctr = float(accepted) / impressions if impressions else 0.0
        out.append(
            SegmentMatrixCell(
                segment_id=int(r["segment_id"]),
                mcc_code=str(r["mcc_code"]).strip(),
                impressions=impressions,
                accepted=accepted,
                ctr=round(ctr, 6),
                converted=int(r["converted"] or 0),
            )
        )
    return out


# ---------------------------------------------------------------------------
# Cohort retention grid
# ---------------------------------------------------------------------------
@router.get("/cohort-retention", response_model=list[CohortRetentionCell])
async def cohort_retention(
    cohort_month: str = Query(..., pattern=r"^\d{4}-\d{2}$"),
    periods: int = Query(default=6, ge=1, le=24, description="months out"),
    session: AsyncSession = Depends(get_session_dep),
) -> list[CohortRetentionCell]:
    sql = text(
        """
        WITH cohort AS (
            SELECT user_id::text AS user_id
              FROM users
             WHERE date_trunc('month', created_at) =
                   date_trunc('month', to_date(:cohort_month, 'YYYY-MM'))
               AND anonymised_at IS NULL
        ),
        cohort_size AS (SELECT count(*) AS n FROM cohort),
        activity AS (
            -- Полных месяцев от начала когорты: age() даёт «годы + месяцы»,
            -- одно поле month сворачивало 12+ в 0–11 (B33).
            SELECT (date_part('year',  age(date_trunc('month', a.accrued_at),
                                           to_date(:cohort_month, 'YYYY-MM'))) * 12
                  + date_part('month', age(date_trunc('month', a.accrued_at),
                                           to_date(:cohort_month, 'YYYY-MM'))))::int
                   AS period,
                   COUNT(DISTINCT a.user_id::text) AS active_users
              FROM cashback_accruals a
              JOIN cohort c ON c.user_id = a.user_id::text
             WHERE a.accrued_at >=  to_date(:cohort_month, 'YYYY-MM')
               AND a.accrued_at <   to_date(:cohort_month, 'YYYY-MM')
                                    + make_interval(months => :periods)
             GROUP BY 1
        )
        SELECT period, active_users,
               (SELECT n FROM cohort_size) AS cohort_n
          FROM activity
         ORDER BY period
        """
    )
    rows = (
        (
            await session.execute(
                sql,
                {"cohort_month": cohort_month, "periods": periods},
            )
        )
        .mappings()
        .all()
    )
    out: list[CohortRetentionCell] = []
    for r in rows:
        n = int(r["cohort_n"] or 0)
        active = int(r["active_users"] or 0)
        retention = float(active) / n if n else 0.0
        out.append(
            CohortRetentionCell(
                cohort_month=cohort_month,
                period=int(r["period"]),
                active_users=active,
                retention=round(retention, 6),
            )
        )
    return out


# ---------------------------------------------------------------------------
# Top campaigns by metric
# ---------------------------------------------------------------------------
@router.get("/top-campaigns", response_model=list[TopCampaignItem])
async def top_campaigns(
    metric: str = Query(
        default="extra_per_ruble",
        pattern="^(extra_per_ruble|ctr|conversion_rate|cashback_paid)$",
        description="extra_per_ruble — только кампании с доказанным приростом покупок",
    ),
    limit: int = Query(default=5, ge=1, le=50),
    session: AsyncSession = Depends(get_session_dep),
) -> list[TopCampaignItem]:
    if metric == "extra_per_ruble":
        measured = [
            (m, m.effect.extra_per_ruble)
            for m in await load_effects(session)
            if m.effect.extra_per_ruble is not None
        ]
        measured.sort(key=lambda pair: pair[1], reverse=True)
        return [
            TopCampaignItem(campaign_id=m.campaign_id, name=m.name, metric=value)
            for m, value in measured[:limit]
        ]

    # Aggregate per-campaign accruals + recommendations into a single query.
    sql = text(
        """
        WITH recs AS (
            SELECT campaign_id,
                   COUNT(*) AS impressions,
                   SUM(CASE WHEN response_status = 'ACCEPTED' THEN 1 ELSE 0 END) AS accepted
              FROM recommendations
             GROUP BY campaign_id
        ),
        accruals AS (
            SELECT campaign_id,
                   COUNT(*)            AS transactions,
                   -- оплаченные предложения: начисление с recommendation_id
                   -- (UNIQUE — не больше одного на предложение, этап C)
                   COUNT(recommendation_id) AS converted,
                   SUM(cashback_amount)    AS cashback_paid
              FROM cashback_accruals
             WHERE refunded_amount < transaction_amount  -- не возвращена целиком
             GROUP BY campaign_id
        )
        SELECT c.campaign_id::text     AS campaign_id,
               c.name                  AS name,
               COALESCE(r.impressions, 0)   AS impressions,
               COALESCE(r.accepted,    0)   AS accepted,
               COALESCE(a.transactions, 0)  AS transactions,
               COALESCE(a.converted,    0)  AS converted,
               COALESCE(a.cashback_paid, 0) AS cashback_paid
          FROM cashback_campaigns c
     LEFT JOIN recs     r USING (campaign_id)
     LEFT JOIN accruals a USING (campaign_id)
        """
    )
    rows = (await session.execute(sql)).mappings().all()
    items: list[tuple[str, str, float]] = []
    for r in rows:
        impressions = int(r["impressions"])
        accepted = int(r["accepted"])
        converted = int(r["converted"])
        cashback_paid = Decimal(r["cashback_paid"] or 0)
        if metric == "ctr":
            value = (float(accepted) / impressions) if impressions else 0.0
        elif metric == "conversion_rate":
            # Доля принятых предложений, по которым прошла покупка с
            # кэшбэком (B33: была копия формулы ctr).
            value = (float(converted) / accepted) if accepted else 0.0
        else:
            value = float(cashback_paid)
        items.append((r["campaign_id"], r["name"], value))
    items.sort(key=lambda kv: kv[2], reverse=True)
    return [
        TopCampaignItem(campaign_id=uuid.UUID(cid), name=name, metric=round(v, 4))
        for cid, name, v in items[:limit]
    ]


# ---------------------------------------------------------------------------
# Daily trend — принятые предложения по дням и сегментным корзинам (фаза 16).
# Источник: recommendations.responded_at (миграция 003), а не generated_at —
# кривая отражает момент реакции клиента, не момент генерации.
# ---------------------------------------------------------------------------
_DAILY_TREND_SQL = text(
    """
    SELECT date_trunc('day', r.responded_at)::date AS day,
           u.segment_id                            AS segment_id,
           count(*)                                AS accepted
      FROM recommendations r
      JOIN users u ON u.user_id = r.user_id
     WHERE r.response_status = 'ACCEPTED'
       AND r.responded_at IS NOT NULL
       AND r.responded_at >= :cutoff
       AND (CAST(:campaign_id AS uuid) IS NULL
            OR r.campaign_id = CAST(:campaign_id AS uuid))
       AND (CAST(:deciles AS int[]) IS NULL
            OR u.segment_id = ANY(CAST(:deciles AS int[])))
     GROUP BY 1, 2
     ORDER BY 1
    """
)


@router.get("/daily-trend", response_model=DailyTrendResponse)
async def daily_trend(
    campaign_id: uuid.UUID | None = Query(default=None),
    period: int = Query(default=30, ge=1, le=365, description="period in days"),
    segment_id: str | None = Query(default=None, pattern=_SEGMENT_PATTERN),
    session: AsyncSession = Depends(get_session_dep),
) -> DailyTrendResponse:
    cutoff = datetime.now(UTC) - timedelta(days=period)
    rows = (
        await session.execute(
            _DAILY_TREND_SQL,
            {
                "cutoff": cutoff,
                "campaign_id": str(campaign_id) if campaign_id else None,
                "deciles": _deciles_for(segment_id),
            },
        )
    ).all()

    # Свёртка децилей в 5 корзин на стороне API — фронтенд получает готовые
    # группы и не знает о децилях.
    agg: dict[tuple[str, str], int] = {}
    for r in rows:
        bucket = bucket_of(r.segment_id)
        if bucket is None:
            continue
        key = (r.day.isoformat(), bucket)
        agg[key] = agg.get(key, 0) + int(r.accepted)

    points = [
        DailyTrendPoint(date=d, segment_bucket=b, accepted=n) for (d, b), n in sorted(agg.items())
    ]
    return DailyTrendResponse(
        campaign_id=campaign_id,
        period_days=period,
        points=points,
    )


# ---------------------------------------------------------------------------
# Channels — эффективность каналов доставки (фаза 16).
# sent: все рекомендации канала; opened: клиент ответил (ACCEPTED / DECLINED /
# SNOOZE — EXPIRED значит «никто не ответил», B33); converted: принял. Семантика «opened» для push-канала — факт реакции,
# delivery-receipt в контуре не моделируется.
# ---------------------------------------------------------------------------
_CHANNELS_SQL = text(
    """
    SELECT r.channel::text AS channel,
           count(*)        AS sent,
           count(*) FILTER (WHERE r.response_status IN ('ACCEPTED', 'DECLINED',
                                                        'SNOOZE')) AS opened,
           count(*) FILTER (WHERE r.response_status = 'ACCEPTED') AS converted
      FROM recommendations r
      JOIN users u ON u.user_id = r.user_id
     WHERE r.channel IS NOT NULL
       AND r.generated_at >= :cutoff
       AND (CAST(:campaign_id AS uuid) IS NULL
            OR r.campaign_id = CAST(:campaign_id AS uuid))
       AND (CAST(:deciles AS int[]) IS NULL
            OR u.segment_id = ANY(CAST(:deciles AS int[])))
     GROUP BY r.channel
     ORDER BY sent DESC
    """
)


@router.get("/channels", response_model=list[ChannelStats])
async def channels(
    campaign_id: uuid.UUID | None = Query(default=None),
    period: int = Query(default=30, ge=1, le=365, description="period in days"),
    segment_id: str | None = Query(default=None, pattern=_SEGMENT_PATTERN),
    session: AsyncSession = Depends(get_session_dep),
) -> list[ChannelStats]:
    cutoff = datetime.now(UTC) - timedelta(days=period)
    rows = (
        await session.execute(
            _CHANNELS_SQL,
            {
                "cutoff": cutoff,
                "campaign_id": str(campaign_id) if campaign_id else None,
                "deciles": _deciles_for(segment_id),
            },
        )
    ).all()
    # pending (фаза 24): канал доставил, но откликов ещё нет.
    return [
        ChannelStats(
            channel=r.channel,
            sent=r.sent,
            opened=r.opened,
            converted=r.converted,
            pending=r.sent > 0 and r.opened == 0,
        )
        for r in rows
    ]
