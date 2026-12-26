"""A/B testing endpoints — chapter 3.2, table 20.

CRUD for experiments + variants, deterministic user assignment via
hash bucketing, and a two-proportion z-test for results.

The variants take effect in recommendation_api (app/experiments.py): it assigns
the customers it serves, orders their offers by the variant's strategy and
records the impressions; mobile_api records the acceptances.
"""

from __future__ import annotations

import hashlib
import math
import uuid
from datetime import UTC, datetime, timezone
from decimal import Decimal
from typing import NamedTuple

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import ValidationError
from scipy.stats import norm
from sqlalchemy import func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import journal
from app.config import get_settings
from app.db import get_session_dep
from app.models import (
    ABAssignment,
    ABEvent,
    ABExperiment,
    ABVariant,
)
from app.rbac import require_permission
from app.schemas import (
    ABAssignmentResponse,
    ABExperimentCreate,
    ABExperimentResponse,
    ABResults,
    ABVariantCreate,
    ABVariantResponse,
    ABVariantStats,
)
from app.security import AuthUser, get_current_user

router = APIRouter(
    prefix="/experiments",
    tags=["ab-testing"],
    dependencies=[Depends(get_current_user)],
)

# B35: чтение экспериментов — право analytics, изменения (создание, статус,
# назначение пользователя) — campaigns_edit; раньше assign был доступен
# любому залогиненному.
_can_view = require_permission("analytics")
_can_mutate = require_permission("campaigns_edit")


# ---------------------------------------------------------------------------
# Hashing — deterministic, uniform bucketing of (user, experiment).
# ---------------------------------------------------------------------------
def deterministic_bucket(user_id: str, experiment_id: str) -> float:
    """Return a stable [0, 1) bucket for ``(user_id, experiment_id)``."""
    digest = hashlib.md5(f"{experiment_id}:{user_id}".encode()).hexdigest()
    return int(digest[:8], 16) / 0x100000000


def pick_variant(bucket: float, variants: list[ABVariant]) -> ABVariant:
    """Walk the cumulative weight axis and return the matching variant."""
    cumulative = 0.0
    for v in variants:
        cumulative += float(v.traffic_weight)
        if bucket < cumulative:
            return v
    return variants[-1]


# ---------------------------------------------------------------------------
# Two-proportion z-test
# ---------------------------------------------------------------------------
class ZTestResult(NamedTuple):
    z: float
    p_value: float
    diff: float
    ci: tuple[float, float]


def two_proportion_z_test(
    successes_a: int,
    n_a: int,
    successes_b: int,
    n_b: int,
    alpha: float = 0.05,
) -> ZTestResult | None:
    if n_a == 0 or n_b == 0:
        return None
    p_a = successes_a / n_a
    p_b = successes_b / n_b
    p_pool = (successes_a + successes_b) / (n_a + n_b)
    se_pool = math.sqrt(p_pool * (1 - p_pool) * (1 / n_a + 1 / n_b))
    if se_pool == 0:
        return None
    z = (p_b - p_a) / se_pool
    p_value = 2.0 * (1.0 - norm.cdf(abs(z)))
    se_diff = math.sqrt(p_a * (1 - p_a) / n_a + p_b * (1 - p_b) / n_b)
    z_alpha = norm.ppf(1 - alpha / 2)
    diff = p_b - p_a
    ci = (diff - z_alpha * se_diff, diff + z_alpha * se_diff)
    return ZTestResult(z=z, p_value=p_value, diff=diff, ci=ci)


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------
@router.post("", response_model=ABExperimentResponse, status_code=201)
async def create_experiment(
    payload: ABExperimentCreate,
    current: AuthUser = Depends(_can_mutate),
    session: AsyncSession = Depends(get_session_dep),
) -> ABExperimentResponse:
    exp = ABExperiment(
        experiment_id=uuid.uuid4(),
        name=payload.name,
        status="DRAFT",
        target_metric=payload.target_metric,
        start_date=payload.start_date,
        end_date=payload.end_date,
        variants=[v.model_dump() for v in payload.variants],
    )
    session.add(exp)
    variants_orm: list[ABVariant] = []
    for v in payload.variants:
        orm = ABVariant(
            variant_id=uuid.uuid4(),
            experiment_id=exp.experiment_id,
            name=v.name,
            traffic_weight=v.traffic_weight,
            strategy_class=v.strategy_class,
            strategy_params=(
                v.strategy_params.model_dump(exclude_none=True) if v.strategy_params else None
            ),
            is_control=v.is_control,
        )
        session.add(orm)
        variants_orm.append(orm)
    journal.record(session, current, "experiment.created", exp.name, target_id=exp.experiment_id)
    try:
        await session.commit()
    except IntegrityError as exc:
        # ab_experiments.name UNIQUE (001): дубль имени — 409, а не 500 (B34).
        await session.rollback()
        raise HTTPException(
            status_code=409, detail="experiment with this name already exists"
        ) from exc
    return ABExperimentResponse(
        experiment_id=exp.experiment_id,
        name=exp.name,
        status=str(exp.status),
        target_metric=exp.target_metric,
        start_date=exp.start_date,
        end_date=exp.end_date,
        variants=[ABVariantResponse.model_validate(v) for v in variants_orm],
    )


@router.get("", response_model=list[ABExperimentResponse], dependencies=[Depends(_can_view)])
async def list_experiments(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_session_dep),
) -> list[ABExperimentResponse]:
    """Список экспериментов для админ-панели (новые сверху) — фаза 16.

    Раньше эндпоинта не было: фронтовый ``abApi.list()`` получал 405."""
    exps = (
        (
            await session.execute(
                select(ABExperiment)
                .order_by(ABExperiment.start_date.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    if not exps:
        return []
    variants = (
        (
            await session.execute(
                select(ABVariant)
                .where(ABVariant.experiment_id.in_([e.experiment_id for e in exps]))
                .order_by(ABVariant.is_control.desc(), ABVariant.name)
            )
        )
        .scalars()
        .all()
    )
    by_exp: dict[uuid.UUID, list[ABVariant]] = {}
    for v in variants:
        by_exp.setdefault(v.experiment_id, []).append(v)
    return [
        ABExperimentResponse(
            experiment_id=e.experiment_id,
            name=e.name,
            status=str(e.status),
            target_metric=e.target_metric,
            start_date=e.start_date,
            end_date=e.end_date,
            variants=[ABVariantResponse.model_validate(v) for v in by_exp.get(e.experiment_id, [])],
        )
        for e in exps
    ]


@router.get(
    "/{experiment_id}", response_model=ABExperimentResponse, dependencies=[Depends(_can_view)]
)
async def get_experiment(
    experiment_id: uuid.UUID,
    session: AsyncSession = Depends(get_session_dep),
) -> ABExperimentResponse:
    exp = await session.get(ABExperiment, experiment_id)
    if exp is None:
        raise HTTPException(status_code=404, detail="experiment not found")
    variants = (
        (
            await session.execute(
                select(ABVariant)
                .where(ABVariant.experiment_id == experiment_id)
                .order_by(ABVariant.is_control.desc(), ABVariant.name)
            )
        )
        .scalars()
        .all()
    )
    return ABExperimentResponse(
        experiment_id=exp.experiment_id,
        name=exp.name,
        status=str(exp.status),
        target_metric=exp.target_metric,
        start_date=exp.start_date,
        end_date=exp.end_date,
        variants=[ABVariantResponse.model_validate(v) for v in variants],
    )


# Один эксперимент за раз: два меняли бы порядок одной и той же выдачи.
# Блокировка — чтобы два одновременных запуска не прошли оба.
_START_LOCK_SQL = text("SELECT pg_advisory_xact_lock(hashtext('ab-experiment-start'))")


async def _check_can_start(session: AsyncSession, exp: ABExperiment) -> None:
    now = datetime.now(UTC)
    if exp.end_date is not None and exp.end_date <= now:
        raise HTTPException(status_code=409, detail="end_date has passed")
    # Черновики до фазы 32 создавались с любым именем стратегии.
    variants = await session.execute(
        select(ABVariant.name, ABVariant.strategy_class, ABVariant.strategy_params).where(
            ABVariant.experiment_id == exp.experiment_id
        )
    )
    for row in variants.all():
        name, strategy, params = row.name, row.strategy_class, row.strategy_params
        try:
            ABVariantCreate.model_validate(
                {
                    "name": name,
                    "traffic_weight": 0,
                    "strategy_class": strategy,
                    "strategy_params": params,
                }
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=409,
                detail=f"variant {name!r}: strategy {strategy!r} with params {params!r} "
                "is not supported, create a new experiment",
            ) from exc
    await session.execute(_START_LOCK_SQL)
    running = (
        await session.execute(
            select(ABExperiment.name)
            .where(
                ABExperiment.status == "ACTIVE",
                or_(ABExperiment.end_date.is_(None), ABExperiment.end_date > now),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if running is not None:
        raise HTTPException(
            status_code=409, detail=f"experiment {running!r} is already running, stop it first"
        )


_FSM_AB = {
    ("DRAFT", "start"): "ACTIVE",
    ("ACTIVE", "stop"): "STOPPED",
}


@router.patch("/{experiment_id}/status", response_model=ABExperimentResponse)
async def patch_experiment_status(
    experiment_id: uuid.UUID,
    action: str = Query(..., pattern="^(start|stop)$"),
    current: AuthUser = Depends(_can_mutate),
    session: AsyncSession = Depends(get_session_dep),
) -> ABExperimentResponse:
    exp = await session.get(ABExperiment, experiment_id)
    if exp is None:
        raise HTTPException(status_code=404, detail="experiment not found")
    key = (str(exp.status), action)
    if key not in _FSM_AB:
        raise HTTPException(
            status_code=409,
            detail=f"cannot {action} experiment in state {exp.status!r}",
        )
    if action == "start":
        await _check_can_start(session, exp)
        # Черновик мог пролежать неделю: началом считается запуск.
        exp.start_date = max(exp.start_date, datetime.now(UTC))
    exp.status = _FSM_AB[key]
    journal.record(
        session,
        current,
        "experiment.started" if action == "start" else "experiment.stopped",
        exp.name,
        target_id=experiment_id,
    )
    await session.commit()
    return await get_experiment(experiment_id, session)


# ---------------------------------------------------------------------------
# Assignment
# ---------------------------------------------------------------------------
@router.post(
    "/{experiment_id}/assign/{user_id}",
    response_model=ABAssignmentResponse,
    dependencies=[Depends(_can_mutate)],
)
async def assign_user(
    experiment_id: uuid.UUID,
    user_id: uuid.UUID,
    session: AsyncSession = Depends(get_session_dep),
) -> ABAssignmentResponse:
    exp = await session.get(ABExperiment, experiment_id)
    if exp is None:
        raise HTTPException(status_code=404, detail="experiment not found")

    existing = await _assignment_of(session, user_id, experiment_id)
    if existing is not None:
        return existing
    # Новых участников набирает только идущий эксперимент (B34): назначение в
    # черновик или остановленный искажало бы выборку.
    if str(exp.status) != "ACTIVE":
        raise HTTPException(
            status_code=409,
            detail=f"experiment is {exp.status}: new assignments need ACTIVE",
        )

    variants = (
        (
            await session.execute(
                select(ABVariant)
                .where(ABVariant.experiment_id == experiment_id)
                .order_by(ABVariant.name)
            )
        )
        .scalars()
        .all()
    )
    if not variants:
        raise HTTPException(status_code=409, detail="experiment has no variants")

    bucket = deterministic_bucket(str(user_id), str(experiment_id))
    chosen = pick_variant(bucket, list(variants))

    # Параллельные assign одного клиента (B34): uq_user_experiment решает, чья
    # вставка прошла; проигравший читает победителя вместо IntegrityError → 500.
    assigned_at = datetime.now(UTC)
    inserted = (
        await session.execute(
            pg_insert(ABAssignment)
            .values(
                assignment_id=uuid.uuid4(),
                user_id=user_id,
                experiment_id=experiment_id,
                variant_id=chosen.variant_id,
                assigned_at=assigned_at,
            )
            .on_conflict_do_nothing(index_elements=["user_id", "experiment_id"])
            .returning(ABAssignment.assignment_id)
        )
    ).scalar_one_or_none()
    await session.commit()
    if inserted is None:
        existing = await _assignment_of(session, user_id, experiment_id)
        if existing is not None:
            return existing
        raise HTTPException(status_code=409, detail="assignment changed concurrently, retry")
    return ABAssignmentResponse(
        user_id=user_id,
        experiment_id=experiment_id,
        variant_id=chosen.variant_id,
        variant_name=chosen.name,
        assigned_at=assigned_at,
    )


async def _assignment_of(
    session: AsyncSession, user_id: uuid.UUID, experiment_id: uuid.UUID
) -> ABAssignmentResponse | None:
    row = (
        await session.execute(
            select(ABAssignment, ABVariant.name)
            .join(ABVariant, ABVariant.variant_id == ABAssignment.variant_id)
            .where(ABAssignment.user_id == user_id, ABAssignment.experiment_id == experiment_id)
        )
    ).one_or_none()
    if row is None:
        return None
    assignment, variant_name = row
    return ABAssignmentResponse(
        user_id=assignment.user_id,
        experiment_id=assignment.experiment_id,
        variant_id=assignment.variant_id,
        variant_name=str(variant_name),
        assigned_at=assignment.assigned_at,
    )


# ---------------------------------------------------------------------------
# Results — z-test + significance badge
# ---------------------------------------------------------------------------
# Предложение показано одним вариантом и один раз (uq_ab_events_offer), платят по
# нему тоже один раз (uq_accrual_recommendation): суммы не двоятся.
_SPENT_SQL = text(
    """
    SELECT a.variant_id, count(e.recommendation_id) AS offers,
           count(*) FILTER (WHERE c.cashback_amount > 0) AS purchases,
           COALESCE(sum(c.cashback_amount), 0) AS cashback
      FROM ab_assignments a
      JOIN ab_events e ON e.assignment_id = a.assignment_id AND e.event_type = 'IMPRESSION'
      LEFT JOIN cashback_accruals c ON c.recommendation_id = e.recommendation_id
     WHERE a.experiment_id = :experiment_id
     GROUP BY a.variant_id
    """
)


def _significance_badge(
    p_value: float | None,
    n_total: int,
    *,
    alpha_sig: float,
    alpha_trend: float,
    min_n: int,
) -> str:
    if p_value is None or n_total < min_n:
        return "no_data"
    if p_value < alpha_sig:
        return "significant"
    if p_value < alpha_trend:
        return "trending"
    return "no_data"


def _winner(significance: str, diff: float) -> str | None:
    """Какой вариант значимо лучше: знак разницы treatment − control (B34)."""
    if significance != "significant" or diff == 0:
        return None
    return "treatment" if diff > 0 else "control"


@router.get("/{experiment_id}/results", response_model=ABResults, dependencies=[Depends(_can_view)])
async def experiment_results(
    experiment_id: uuid.UUID,
    treatment_id: uuid.UUID | None = Query(
        default=None,
        description="variant to compare with the control "
        "(default: the first non-control by name)",
    ),
    session: AsyncSession = Depends(get_session_dep),
) -> ABResults:
    cfg = get_settings()
    exp = await session.get(ABExperiment, experiment_id)
    if exp is None:
        raise HTTPException(status_code=404, detail="experiment not found")

    variants = (
        (
            await session.execute(
                select(ABVariant)
                .where(ABVariant.experiment_id == experiment_id)
                .order_by(ABVariant.is_control.desc(), ABVariant.name)
            )
        )
        .scalars()
        .all()
    )
    if len(variants) < 2:
        raise HTTPException(status_code=409, detail="need ≥2 variants for results")

    # Контроль — явная роль (миграция 010), а не первый по алфавиту (B34).
    control = next((v for v in variants if v.is_control), None)
    if control is None:
        raise HTTPException(status_code=409, detail="experiment has no control variant")
    others = [v for v in variants if not v.is_control]
    if treatment_id is not None:
        others = [v for v in others if v.variant_id == treatment_id]
        if not others:
            raise HTTPException(
                status_code=404, detail="treatment variant not found in this experiment"
            )
    treatment = others[0]

    # Участник — клиент, которому показали хотя бы одно предложение; успех —
    # участник, принявший хотя бы одно. Считаются клиенты, а не события (B34:
    # повторные CONVERSION давали долю > 1 и ValueError в sqrt → 500).
    seen = func.bool_or(ABEvent.event_type == "IMPRESSION")
    accepted = func.bool_or(ABEvent.event_type == "CONVERSION").label("accepted")
    participants = (
        select(ABAssignment.variant_id, accepted)
        .join(ABEvent, ABEvent.assignment_id == ABAssignment.assignment_id)
        .where(ABAssignment.experiment_id == experiment_id)
        .group_by(ABAssignment.assignment_id, ABAssignment.variant_id)
        .having(seen)
        .subquery()
    )
    rows = await session.execute(
        select(
            participants.c.variant_id,
            func.count().label("n"),
            func.count().filter(participants.c.accepted).label("accepted"),
        ).group_by(participants.c.variant_id)
    )
    counted = {row.variant_id: (row.n, row.accepted) for row in rows.all()}
    spent = {
        row.variant_id: row
        for row in (await session.execute(_SPENT_SQL, {"experiment_id": experiment_id})).all()
    }
    stats: dict[uuid.UUID, ABVariantStats] = {}
    for v in (control, treatment):
        n_count, success_count = counted.get(v.variant_id, (0, 0))
        cost = spent.get(v.variant_id)
        stats[v.variant_id] = ABVariantStats(
            variant_id=v.variant_id,
            name=v.name,
            n=n_count,
            successes=success_count,
            rate=round(success_count / n_count, 6) if n_count else 0.0,
            cashback=Decimal("0") if cost is None else cost.cashback if cost.offers else None,
            purchases=0 if cost is None else cost.purchases,
        )
    total_n = sum(st.n for st in stats.values())

    z_res = two_proportion_z_test(
        stats[control.variant_id].successes,
        stats[control.variant_id].n,
        stats[treatment.variant_id].successes,
        stats[treatment.variant_id].n,
        alpha=cfg.ab_significance_alpha,
    )
    if z_res is None:
        diff = stats[treatment.variant_id].rate - stats[control.variant_id].rate
        z = p = ci = None
    else:
        diff, z, p = float(z_res.diff), float(z_res.z), float(z_res.p_value)
        ci = (round(z_res.ci[0], 6), round(z_res.ci[1], 6))

    badge = _significance_badge(
        p,
        total_n,
        alpha_sig=cfg.ab_significance_alpha,
        alpha_trend=cfg.ab_trending_alpha,
        min_n=cfg.ab_min_observations,
    )

    return ABResults(
        experiment_id=experiment_id,
        target_metric=exp.target_metric,
        control=stats[control.variant_id],
        treatment=stats[treatment.variant_id],
        diff=round(diff, 6),
        z=z,
        p_value=p,
        confidence_interval=ci,
        significance=badge,
        winner=_winner(badge, diff),
    )
