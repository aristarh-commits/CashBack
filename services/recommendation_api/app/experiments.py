"""A/B-эксперимент в боевой выдаче: вариант клиента и что он меняет.

Вариант меняет порядок категорий и число предложений. Ставка кэшбэка, правила
BRE и то, какие кампании положены клиенту, от него не зависят.

* Идёт один эксперимент (второй campaign_manager не запустит). Вариант клиента —
  по хэшу (эксперимент, клиент) и долям трафика, тем же расчётом, что
  ``POST /experiments/{id}/assign`` в campaign_manager; уже назначенный вариант
  не меняется.
* Участник — тот, кому показали хотя бы одно предложение: назначение и события
  IMPRESSION пишутся вместе, после записи показа. CONVERSION по тому же
  предложению пишет mobile_api, когда клиент его принимает.
* Эксперимент не должен мешать выдаче: любая ошибка здесь — предупреждение в
  логе и обычная выдача.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np
import structlog
from sqlalchemy import text

log = structlog.get_logger("experiments")

MODEL_STRATEGY = "LightGBMRanker"  # обычная выдача: по оценке модели
# Тот же список принимает campaign_manager (schemas.ABStrategy), сверяет его
# test_ab_strategies.py.
RANKING_STRATEGIES = (
    "LightGBMRanker",
    "SVDRanker",  # порядок отбора кандидатов, без ранжирующей модели
    "PopularityRanker",  # одинаковый для всех: популярные категории первыми
    "CashbackRateRanker",  # самая высокая ставка первой
)
MAX_OFFERS = 20


@dataclass(frozen=True)
class Variant:
    experiment_id: str
    variant_id: str
    strategy: str
    top_k: int | None = None  # None — сколько обычно


def deterministic_bucket(user_id: str, experiment_id: str) -> float:
    """Постоянное число [0, 1) для пары (клиент, эксперимент)."""
    digest = hashlib.md5(f"{experiment_id}:{user_id}".encode()).hexdigest()
    return int(digest[:8], 16) / 0x100000000


def _parse(row: Any) -> Variant:
    if row["strategy_class"] not in RANKING_STRATEGIES:
        raise ValueError(f"unknown strategy {row['strategy_class']!r}")
    top_k = (row["strategy_params"] or {}).get("top_k")
    if top_k is not None and not (isinstance(top_k, int) and 1 <= top_k <= MAX_OFFERS):
        raise ValueError(f"top_k must be 1..{MAX_OFFERS}, got {top_k!r}")
    return Variant(row["experiment_id"], row["variant_id"], row["strategy_class"], top_k)


# Варианты — по имени: доли трафика откладываются в этом порядке (как в assign).
_ACTIVE_SQL = text(
    """
    SELECT e.experiment_id::text AS experiment_id,
           v.variant_id::text    AS variant_id,
           v.traffic_weight,
           v.strategy_class,
           v.strategy_params,
           EXISTS (SELECT 1 FROM ab_assignments a
                    WHERE a.user_id = CAST(:uid AS uuid)
                      AND a.experiment_id = e.experiment_id
                      AND a.variant_id = v.variant_id) AS assigned
      FROM (SELECT experiment_id
              FROM ab_experiments
             WHERE status = 'ACTIVE'
               AND start_date <= now()
               AND (end_date IS NULL OR end_date > now())
             ORDER BY start_date, experiment_id
             LIMIT 1) e
      JOIN ab_variants v ON v.experiment_id = e.experiment_id
     ORDER BY v.name
    """
)

# Эксперименты, о которых уже предупредили: иначе запись на каждый запрос.
_reported: set[str] = set()


async def variant_for(db_engine: Any, user_id: str) -> Variant | None:
    """Вариант клиента в идущем эксперименте; None — эксперимента нет."""
    try:
        uid = str(uuid.UUID(str(user_id)))
        async with db_engine.connect() as conn:
            rows = (await conn.execute(_ACTIVE_SQL, {"uid": uid})).mappings().all()
    except Exception as exc:  # noqa: BLE001
        log.warning("experiment_lookup_failed", error=str(exc))
        return None
    if not rows:
        return None
    experiment_id = rows[0]["experiment_id"]
    try:
        # Все варианты, а не только выбранный: если работает лишь один из них,
        # сравнивать не с чем, и эксперимент не идёт совсем.
        variants = [_parse(row) for row in rows]
    except ValueError as exc:
        if experiment_id not in _reported:
            _reported.add(experiment_id)
            log.warning("experiment_not_servable", experiment_id=experiment_id, error=str(exc))
        return None

    for row, variant in zip(rows, variants, strict=True):
        if row["assigned"]:
            return variant
    bucket, cumulative = deterministic_bucket(uid, experiment_id), 0.0
    for row, variant in zip(rows, variants, strict=True):
        cumulative += float(row["traffic_weight"])
        if bucket < cumulative:
            return variant
    return variants[-1]


def ranked(
    strategy: str,
    candidates: Sequence[str],
    proba: np.ndarray,
    campaigns: dict[str, dict],
    popular: Sequence[str],
) -> list[int]:
    """Индексы ``candidates`` в порядке показа. При равенстве — по модели."""
    by_model = [int(i) for i in np.argsort(-proba, kind="stable")]
    if strategy == "SVDRanker":
        return list(range(len(candidates)))
    if strategy == "PopularityRanker":
        place = {mcc: i for i, mcc in enumerate(popular)}
        return sorted(by_model, key=lambda i: place.get(candidates[i], len(place)))
    if strategy == "CashbackRateRanker":

        def rate(i: int) -> float:
            return float((campaigns.get(candidates[i]) or {}).get("cashback_rate") or 0)

        return sorted(by_model, key=rate, reverse=True)
    return by_model


_ASSIGN_SQL = text(
    """
    INSERT INTO ab_assignments (user_id, experiment_id, variant_id)
    VALUES (:uid, :eid, :vid)
    ON CONFLICT (user_id, experiment_id) DO NOTHING
    """
)
_IMPRESSIONS_SQL = text(
    """
    INSERT INTO ab_events (assignment_id, event_type, event_at, recommendation_id)
    SELECT a.assignment_id, 'IMPRESSION', :at, r.recommendation_id
      FROM ab_assignments a
     CROSS JOIN unnest(CAST(:rids AS uuid[])) AS r(recommendation_id)
     WHERE a.user_id = :uid AND a.experiment_id = :eid AND a.variant_id = :vid
    """
)


async def record_impressions(
    db_engine: Any, user_id: str, variant: Variant, recommendation_ids: list[str], at: datetime
) -> None:
    """Назначение клиента (если его ещё нет) и показ каждого предложения."""
    key = {
        "uid": uuid.UUID(str(user_id)),
        "eid": uuid.UUID(variant.experiment_id),
        "vid": uuid.UUID(variant.variant_id),
    }
    rids = [uuid.UUID(rid) for rid in recommendation_ids]
    try:
        async with db_engine.begin() as conn:
            await conn.execute(_ASSIGN_SQL, key)
            await conn.execute(_IMPRESSIONS_SQL, {**key, "at": at, "rids": rids})
    except Exception as exc:  # noqa: BLE001
        log.warning("experiment_impressions_failed", error=str(exc))
