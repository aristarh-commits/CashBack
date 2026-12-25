"""Recommendation endpoints — chapter 3.1, listing 3.9.

Three-stage pipeline:

    1. Retrieve ~20 candidates via the ALS index (CandidateGenerator).
    2. Rank them with the LGBM ranker.
    3. Filter through the BRE; keep only candidates that PASS.

SHAP top-5 factors are attached on the explain route only.

Два маршрута над одним конвейером (B27):

* ``GET /recommendations/{user_id}`` — боевая выдача (вызывает только
  mobile_api): BRE с побочными эффектами (R3/R4 помечают показ в Redis),
  запись в ``recommendations`` и событие ``recommendations.created``
  (→ push/email клиенту).
* ``GET /recommendations/{user_id}/explain`` — те же предложения с SHAP для
  страницы «ML-объяснения» (вызывает только campaign_manager), строго read-only:
  без записи, без Kafka, BRE — ``EXPLAIN_RULES`` (см. ниже).

Идущий A/B-эксперимент (app/experiments.py) меняет порядок и число предложений
только в боевой выдаче; explain показывает решение самой модели.

Кампанию кандидату оба маршрута берут одинаково — из SQL-функции
``eligible_campaigns`` (миграция 009, stage C): кандидат без положенной
клиенту кампании отбрасывается до BRE.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import numpy as np
import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import text

from app import experiments
from app.bre.engine import BusinessRulesEngine, RuleFn
from app.bre.models import RuleContext, RuleOutcome
from app.bre.rules import (
    budget_reservation,
    category_exclusion,
    channel_applicability,
    min_transaction,
    ml_rate_cap,
)
from app.security import require_campaign_manager, require_mobile_api

log = structlog.get_logger("api.recommendations")

# Service-to-service auth (B27): у каждого маршрута свой список издателей
# service-токена (app/security.py); маршрута без проверки здесь нет —
# это проверяет tests/unit/test_routes_auth.py.
router = APIRouter(prefix="/recommendations", tags=["recommendations"])


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------
class RecommendationItem(BaseModel):
    mcc_code: str = Field(..., examples=["5411"])
    score: float
    campaign_id: str | None = None
    # Топ-5 вкладов SHAP. Только /explain: клиенту их не показывают, а расчёт
    # дороже всей остальной выдачи. В боевом ответе — пусто.
    top_factors: dict[str, float] = Field(default_factory=dict)
    # Фаза 18: сырые значения тех же топ-5 признаков — чтобы waterfall
    # в UI показывал не только вклад, но и «12 транзакций», «₽42 800».
    feature_values: dict[str, float] = Field(default_factory=dict)
    # B29: строка ``recommendations`` этого показа — её пишет боевая выдача
    # (с model_version), mobile_api отвечает на неё же. None — explain (без
    # записи), кандидат без кампании или запись не удалась.
    recommendation_id: str | None = None
    expires_at: datetime | None = None


class RecommendationResponse(BaseModel):
    user_id: str
    recommendations: list[RecommendationItem]
    # None — порядок задала не модель (вариант A/B-эксперимента).
    model_version: str | None = None
    # Сколько предложений запрошено — с учётом варианта эксперимента.
    top_k: int = 5
    candidates_considered: int = 0
    # Holdout-сплит (beyond-plan): "prod" | "holdout" — какая модель
    # обслужила запрос. mobile_api это поле не проксирует (внутреннее).
    serving_group: str = "prod"
    # Фаза 25: расширенный контракт для страницы ML-объяснений — описывает
    # ТОП-рекомендацию (первую в списке); заполняют /explain и cold-start.
    # base_value — популяционная база
    # модели (sigmoid expected_value); confidence — из зазора топ-2 score;
    # alt_recs/feature_interpretations помогают строить force plot/waterfall.
    base_value: float = 0.0
    confidence: float = 0.0
    expected_roi: float | None = None
    rationale: str = ""
    alt_recs: list[str] = Field(default_factory=list)
    feature_interpretations: dict[str, str] = Field(default_factory=dict)
    # B30: признаков клиента ещё нет (новый клиент до прогона ETL или feature
    # store недоступен) — популярные категории с базовой вероятностью модели
    # вместо 404.
    cold_start: bool = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
# B31: признак, которого модель ждёт, а выдача не знает, молча становится 0
# (так model_score/age_seconds из обучения были нулями при выдаче). Паритет
# держат тесты ml_training/etl против DDL user_rfm_features; здесь — сигнал
# в лог, если в проде всё же разошлось (раз на версию модели).
_feature_gap_reported: set[str] = set()


def _warn_feature_gap(version: str, columns: list[str], features: dict) -> None:
    if version in _feature_gap_reported:
        return
    missing = [c for c in columns if c != "mcc_code_int" and c not in features]
    if missing:
        _feature_gap_reported.add(version)
        log.warning(
            "feature_parity_gap",
            model_version=version,
            n_missing=len(missing),
            missing=missing[:20],
        )


def _user_segment(campaign: dict, features: dict) -> int | None:
    """Сегмент (дециль 1–10) клиента для R7 (B32).

    Источник — ``users.segment_id`` (столбец user_segment_id запроса
    кампаний): ETL не кладёт сегмент в features:*, и R7 раньше всегда
    получал None → SKIP — лимиты по сегментам не применялись. ``segment_id``
    из признаков — запасной путь, если он там всё же есть."""
    for raw in (campaign.get("user_segment_id"), features.get("segment_id")):
        if raw is not None:
            try:
                return int(raw)
            except (TypeError, ValueError):
                continue
    return None


def _number(value: Any) -> float:
    """Значение признака числом; пусто, NaN и не-число — 0, как при обучении."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if number != number else number


def _build_feature_matrix(
    user_features: dict,
    mcc_codes: list[str],
    feature_columns: list[str],
) -> np.ndarray:
    """Build one row per candidate, aligned with the model's training schema.

    Строки отличаются только категорией, поэтому признаки клиента разбираются
    один раз: столбец за столбцом средствами pandas это занимало 15 мс. Массив,
    а не DataFrame: LightGBM всё равно переводит таблицу обратно в массив."""
    row = [_number(user_features.get(name)) for name in feature_columns]
    matrix = np.tile(np.asarray(row, dtype=np.float32), (len(mcc_codes), 1))
    if "mcc_code_int" in feature_columns:
        matrix[:, feature_columns.index("mcc_code_int")] = [_number(mcc) for mcc in mcc_codes]
    return matrix


def _shap_matrix(explainer: Any, X: np.ndarray) -> np.ndarray:
    """Вклады признаков в оценку класса 1 (принятие), строка на строку ``X``."""
    values = explainer.shap_values(X)
    if isinstance(values, list):
        values = values[1]
    return np.asarray(values)


def _shap_top5(shap_row: np.ndarray, columns: list[str]) -> dict[str, float]:
    pairs = sorted(
        zip(columns, shap_row.tolist()),
        key=lambda kv: abs(kv[1]),
        reverse=True,
    )
    return {k: round(float(v), 6) for k, v in pairs[:5]}


def _feature_values_for(
    factors: dict[str, float], row: np.ndarray, columns: list[str]
) -> dict[str, float]:
    """Сырые значения признаков из строки матрицы X для топ-факторов."""
    values = dict(zip(columns, row.tolist(), strict=True))
    return {name: round(values[name], 4) for name in factors}


# --- Фаза 25: расширенный контракт ML-объяснений --------------------------
def _to_prob(x: float) -> float:
    """Число из explainer → вероятность [0.01, 0.99].

    TreeExplainer LightGBM-классификатора всегда отдаёт expected_value в
    лог-оддсах (model_output="raw") → всегда sigmoid. B42: раньше значение
    из [0, 1] считалось уже вероятностью — log-odds 0.3 (p≈0.57) выдавался
    как 0.30."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return 0.18
    v = 1.0 / (1.0 + np.exp(-v))
    return max(0.01, min(0.99, v))


def _base_value(explainer) -> float:
    ev = getattr(explainer, "expected_value", 0.18)
    if isinstance(ev, list | tuple | np.ndarray):
        ev = ev[-1]  # класс 1 (принятие)
    return _to_prob(ev)


def _confidence(items: list[RecommendationItem]) -> float:
    """Уверенность из зазора между топ-1 и топ-2 score."""
    margin = (items[0].score - items[1].score) if len(items) > 1 else 0.2
    return round(max(0.5, min(0.99, 0.5 + margin * 2.0)), 4)


def _expected_roi(score: float, campaign: dict | None) -> float:
    """Прокси ROI: выше вероятность принятия → выше ROI; дороже ставка → ниже."""
    rate = float((campaign or {}).get("cashback_rate") or 5.0)
    base = 1.5 + score * 3.5  # 1.5..5.0 по score
    return round(base * (5.0 / max(rate, 5.0)), 1)


def _interpretation(shap_val: float) -> str:
    mag = abs(shap_val)
    strength = "сильно " if mag >= 0.1 else ("умеренно " if mag >= 0.03 else "слегка ")
    direction = "повышает вероятность" if shap_val >= 0 else "снижает вероятность"
    return strength + direction


def _rationale(top: RecommendationItem) -> str:
    factors = top.top_factors or {}
    pos = sum(1 for v in factors.values() if v > 0)
    neg = len(factors) - pos
    pct = round(top.score * 100)
    lead = (
        "преобладают усиливающие факторы"
        if pos >= neg
        else "есть сдерживающие факторы, но score остаётся высоким"
    )
    return (
        f"Ранжирующая модель оценила вероятность принятия в {pct}%: "
        f"{lead} (топ-{len(factors)} по |SHAP|)."
    )


KAFKA_SEND_TIMEOUT_S = 2.0

# B21/B26: «кому положена кампания» решает только eligible_campaigns
# (статус и архив, окно дат, категория, таргет-сегменты, последнее согласие,
# RFM, остаток бюджета и дневной лимит). Сумма покупки при выдаче неизвестна
# (NULL): минимум проверяет R2 по min_transaction_amount — эффективному
# минимуму категории. На MCC — первая строка функции в её же порядке:
# лучшая ставка, затем более свежая кампания.
_ELIGIBLE_CAMPAIGNS_SQL = text(
    """
    SELECT m.mcc_code,
           e.campaign_id::text AS campaign_id,
           e.name,
           e.cashback_rate,
           e.min_transaction_amount,
           e.allowed_channels,
           e.budget_total,
           e.budget_spent,
           e.daily_limit,
           e.spent_today,
           e.end_date,
           -- B32: сегмент клиента для R7 — из users (в feature store его нет).
           (SELECT u.segment_id FROM users u
             WHERE u.user_id = CAST(:user_id AS uuid)) AS user_segment_id,
           -- R1: от категории клиент отказался в приложении. Тем же запросом:
           -- отказ действует со следующей выдачи, а если его не прочитать,
           -- не будет и кампаний.
           EXISTS (SELECT 1 FROM user_category_exclusions x
                    WHERE x.user_id = CAST(:user_id AS uuid)
                      AND x.mcc_code = m.mcc_code) AS excluded_by_user
      FROM unnest(CAST(:mccs AS text[])) AS m(mcc_code)
     CROSS JOIN LATERAL (
           SELECT ec.*
             FROM eligible_campaigns(CAST(:user_id AS uuid), m.mcc_code,
                                     CAST(:amount AS numeric),
                                     CAST(:at AS timestamptz)) AS ec
            -- B42: лучшая кампания среди подходящих по сумме (p_amount) и
            -- каналу — иначе лучшую по ставке отсекали R2/R5, хотя
            -- подходящая кампания с меньшей ставкой была.
            WHERE (CAST(:channel AS text) IS NULL
                   OR CAST(:channel AS text) = ANY(ec.allowed_channels))
              -- В категории уже есть действующий принятый оффер: второй
              -- mobile_api не примет (409, _OTHER_ACCEPTED_SQL) — не предлагаем.
              AND NOT EXISTS (
                  SELECT 1
                    FROM recommendations o
                    JOIN cashback_campaigns c ON c.campaign_id = o.campaign_id
                   WHERE o.user_id = CAST(:user_id AS uuid)
                     AND o.mcc_code = m.mcc_code
                     AND o.response_status = 'ACCEPTED'
                     AND o.expires_at > now()
                     AND c.status = 'ACTIVE'
                     AND c.end_date > now()
                     AND NOT EXISTS (SELECT 1 FROM cashback_accruals a
                                      WHERE a.recommendation_id = o.recommendation_id))
            ORDER BY ec.cashback_rate DESC, ec.start_date DESC, ec.campaign_id
            LIMIT 1
     ) AS e
    """
)


async def _fetch_campaigns_for_mccs(
    db_engine: Any,
    user_id: str,
    mccs: list[str],
    at: datetime | None = None,
    *,
    amount: float | None = None,
    channel: str | None = None,
) -> dict[str, dict]:
    """Лучшая положенная клиенту кампания на каждый MCC-кандидат.

    MCC без положенной кампании в ответе нет. Обычный SELECT — без
    блокировок: деньги решает начисление (AccrualEngine). Ошибка БД →
    пустой ответ (ни одного оффера), а не оффер без проверки."""
    if not mccs:
        return {}
    params = {
        "user_id": user_id,
        "mccs": mccs,
        "at": at or datetime.now(UTC),
        "amount": amount,
        "channel": channel,
    }
    out: dict[str, dict] = {}
    try:
        async with db_engine.connect() as conn:
            rows = (await conn.execute(_ELIGIBLE_CAMPAIGNS_SQL, params)).mappings().all()
            for r in rows:
                out[str(r["mcc_code"]).strip()] = dict(r)
    except Exception as exc:  # noqa: BLE001
        log.warning("campaign_lookup_failed", error=str(exc))
    return out


# ---------------------------------------------------------------------------
# B27: BRE для /explain — без побочных эффектов.
#
# * R1, R2, R5, R6 — чистые проверки контекста (R6 — по строке кампании из
#   eligible_campaigns, без FOR UPDATE — так же и в боевой выдаче); R7 читает
#   снапшот ML-лимитов (Redis GET + кэш в памяти процесса) — берутся как есть.
# * R3 (anti-fatigue) и R4 (частота за 24 ч) НЕ вычисляются: в боевой
#   цепочке они пишут в Redis (SETEX recent_offer:* / rec_count:*) и задают
#   политику контактов с клиентом, а не решение модели. Объяснение
#   показывает, что модель выбрала бы при прочих допустимых условиях, и не
#   пустеет на сутки после реальной выдачи.
# Вне BRE explain тоже ничего не пишет: при промахе по features:{user_id}
# признаки читаются из ClickHouse без прогрева кэша Redis (warm_cache=False);
# прогревает его только боевая выдача.
# ---------------------------------------------------------------------------
EXPLAIN_RULES: list[tuple[str, RuleFn]] = [
    ("R1_category_exclusion", category_exclusion.evaluate),
    ("R2_min_transaction", min_transaction.evaluate),
    ("R7_ml_rate_cap", ml_rate_cap.evaluate),
    ("R5_channel_applicability", channel_applicability.evaluate),
    ("R6_budget_reservation", budget_reservation.evaluate),
]
_explain_bre = BusinessRulesEngine(EXPLAIN_RULES)


# ---------------------------------------------------------------------------
async def _recommend(
    request: Request,
    user_id: str,
    *,
    top_k: int,
    transaction_amount: float | None,
    channel: str | None,
    bre: BusinessRulesEngine,
    warm_cache: bool,
    cold_start_ok: bool = False,
    explain: bool = False,
    variant: experiments.Variant | None = None,
) -> tuple[RecommendationResponse, dict[str, dict]]:
    """Шаги 0–3 (с ``explain`` — и расширенный контракт); сам ничего не пишет.

    Побочные эффекты — только внутри переданного ``bre`` (и прогрев кэша
    признаков при промахе Redis, если ``warm_cache``). Возвращает ответ и
    кампании по MCC (для события Kafka боевой выдачи)."""
    state = request.app.state
    settings = state.settings

    # ---- 0. Feature lookup ------------------------------------------
    features = await state.feature_store.get(user_id, warm_cache=warm_cache)
    cold_start = features is None
    if cold_start and not cold_start_ok:
        # Объяснять нечего: SHAP без признаков клиента — пустой (explain).
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"user '{user_id}' not found in the feature store",
        )

    # ---- 1. Retrieval ------------------------------------------------
    # B30: без признаков — cold-start, а не 404 (mobile_api считал 404
    # отказом, и пять новых клиентов открывали breaker для всех): популярные
    # MCC по убыванию популярности. Модель не вызывается — нулевые признаки
    # («recency 0 дней») завысили бы score; score — базовая вероятность.
    if cold_start:
        log.info("cold_start", user_id=user_id)
        features = {}
        candidates = state.candidate_gen.popular(k=settings.candidate_top_k)
    else:
        candidates = state.candidate_gen.retrieve(user_id, k=settings.candidate_top_k)
    if not candidates:
        log.info("recommendations_ready", user_id=user_id, candidates=0, shown=0)
        return RecommendationResponse(
            user_id=user_id,
            recommendations=[],
            model_version=state.model_watcher.version,
            top_k=top_k,
        ), {}

    # ---- 2. Ranking --------------------------------------------------
    # Holdout-сплит (beyond-plan): ~5% пользователей детерминированно
    # обслуживаются предыдущей моделью; model_version в ответе отражает
    # реально применённую модель, поэтому онлайн-CTR сравнивает версии.
    # Первый запуск: модели ещё нет, учиться ей не на чем, пока клиенты не
    # ответят на первые предложения. Порядок — отбора (SVD++ или популярное),
    # score — 0. Объяснять здесь нечего: explain — 503, как и при сбое.
    loaded, serving_group = await state.model_watcher.get_for_user(user_id)
    if loaded is None and not (cold_start_ok and state.model_watcher.no_model_yet):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ranking model not loaded yet",
        )

    # B41: порядок признаков — всегда из модели (ModelWatcher не загрузит
    # версию, для которой он неизвестен).
    cols = loaded.feature_columns if loaded else []
    X = _build_feature_matrix(features, candidates, cols)

    if loaded is None:
        log.info("no_model_yet", user_id=user_id)
        proba = np.zeros(len(candidates))
    elif cold_start:
        proba = np.full(len(candidates), _base_value(loaded.explainer))
    else:
        _warn_feature_gap(loaded.version, cols, features)
        proba = loaded.score(X)

    # ---- 3. Campaign join + BRE filtering ---------------------------
    campaigns = await _fetch_campaigns_for_mccs(
        state.db_engine, user_id, candidates, amount=transaction_amount, channel=channel
    )

    excluded_mccs = frozenset(mcc for mcc, c in campaigns.items() if c.get("excluded_by_user"))

    # Порядок показа: по оценке модели, если эксперимент не велит иначе. У
    # cold-start оценки равны — остаётся порядок популярности.
    strategy = variant.strategy if variant else experiments.MODEL_STRATEGY
    order = experiments.ranked(
        strategy,
        candidates,
        proba,
        campaigns,
        state.candidate_gen.popular(k=settings.candidate_top_k),
    )

    accepted: list[RecommendationItem] = []
    accepted_rows: list[int] = []  # строки X показанных предложений
    rejected: Counter[str] = Counter()  # правило → сколько кандидатов отклонило
    considered = 0
    for idx in order:
        considered += 1
        mcc = candidates[idx]
        campaign = campaigns.get(mcc)
        if campaign is None:
            # Нет положенной клиенту кампании — предлагать нечего: в BRE не
            # идёт и не тратит лимит показов R4.
            rejected["eligible_campaigns"] += 1
            continue

        ctx = RuleContext(
            user_id=user_id,
            candidate_mcc=mcc,
            campaign_id=campaign["campaign_id"],
            user_segment_id=_user_segment(campaign, features),
            transaction_amount=transaction_amount,
            channel=channel,
            excluded_mccs=excluded_mccs,
            campaign=campaign,
            redis=state.redis,
            db=state.db_engine,
            settings=settings,
        )
        verdict = await bre.evaluate(ctx)
        if verdict.outcome is not RuleOutcome.PASS:
            rejected[verdict.rule] += 1
            log.debug(
                "candidate_filtered",
                user_id=user_id,
                mcc=mcc,
                rule=verdict.rule,
                reason=verdict.reason,
            )
            continue

        accepted_rows.append(idx)
        accepted.append(
            RecommendationItem(
                mcc_code=str(mcc),
                score=float(proba[idx]),
                campaign_id=campaign["campaign_id"],
            )
        )
        if len(accepted) >= top_k:
            break
    # Одна строка на запрос: строка на каждого кандидата — это тысячи строк в
    # секунду. Причина отказа по каждому кандидату — с LOG_LEVEL=DEBUG.
    log.info(
        "recommendations_ready",
        user_id=user_id,
        candidates=len(candidates),
        shown=len(accepted),
        rejected=dict(rejected),
    )

    # ---- 4. SHAP — только для /explain и только показанные строки ----
    # В потоке: это десятки миллисекунд, и на них встала бы вся выдача пода.
    if explain and accepted and loaded is not None and not cold_start:
        shown = X[accepted_rows]
        shap_values = await asyncio.to_thread(_shap_matrix, loaded.explainer, shown)
        for n, item in enumerate(accepted):
            item.top_factors = _shap_top5(shap_values[n], cols)
            item.feature_values = _feature_values_for(item.top_factors, shown[n], cols)

    # ---- Фаза 25: расширенный контракт для страницы ML-объяснений ----
    base_value = confidence = 0.0
    expected_roi: float | None = None
    rationale = ""
    alt_recs: list[str] = []
    interpretations: dict[str, str] = {}
    if accepted and loaded is not None and (explain or cold_start):
        top = accepted[0]
        base_value = _base_value(loaded.explainer)
        confidence = _confidence(accepted)
        expected_roi = _expected_roi(top.score, campaigns.get(top.mcc_code))
        rationale = (
            "Новый клиент: истории покупок ещё нет — популярные категории, "
            "оценка — базовая вероятность модели."
            if cold_start
            else _rationale(top)
        )
        interpretations = {name: _interpretation(val) for name, val in top.top_factors.items()}
        alt_recs = [f"MCC {it.mcc_code} — score {round(it.score * 100)}%" for it in accepted[1:4]]

    response = RecommendationResponse(
        user_id=user_id,
        recommendations=accepted,
        # Онлайн-CTR версии модели — только по показам, которые упорядочила она.
        model_version=(
            loaded.version if loaded and strategy == experiments.MODEL_STRATEGY else None
        ),
        top_k=top_k,
        candidates_considered=considered,
        serving_group=serving_group,
        base_value=base_value,
        confidence=confidence,
        expected_roi=expected_roi,
        rationale=rationale,
        alt_recs=alt_recs,
        feature_interpretations=interpretations,
        cold_start=cold_start,
    )
    return response, campaigns


@router.get(
    "/{user_id}", response_model=RecommendationResponse, dependencies=[Depends(require_mobile_api)]
)
async def get_recommendations(
    request: Request,
    user_id: str,
    top_k: int = Query(default=5, ge=1, le=20),
    limit: int | None = Query(
        default=None, ge=1, le=20, description="hard cap: an experiment may not exceed it"
    ),
    transaction_amount: float | None = Query(default=None, ge=0),
    channel: str | None = Query(default=None, pattern="^(ONLINE|POS|ATM|MOBILE)$"),
) -> RecommendationResponse:
    """Боевая выдача клиенту (mobile_api)."""
    state = request.app.state
    variant = await experiments.variant_for(state.db_engine, user_id)
    if variant is not None and variant.top_k is not None:
        top_k = min(variant.top_k, limit or variant.top_k)
    response, campaigns = await _recommend(
        request,
        user_id,
        top_k=top_k,
        transaction_amount=transaction_amount,
        channel=channel,
        bre=request.app.state.bre,
        warm_cache=True,
        cold_start_ok=True,
        variant=variant,
    )

    # ---- Side-effects: persist + emit Kafka events --------------------
    await _persist_and_emit(
        request=request,
        user_id=user_id,
        items=response.recommendations,
        campaigns_by_mcc=campaigns,
        model_version=response.model_version,
        variant=variant,
    )
    return response


@router.get(
    "/{user_id}/explain",
    response_model=RecommendationResponse,
    dependencies=[Depends(require_campaign_manager)],
)
async def explain_recommendations(
    request: Request,
    user_id: str,
    top_k: int = Query(default=5, ge=1, le=20),
) -> RecommendationResponse:
    """Объяснение для страницы «ML-объяснения» (campaign_manager, B27).

    Те же предложения, что у боевой выдачи, с объяснением (SHAP, база,
    уверенность — в боевом ответе их нет) и без побочных эффектов: нет
    INSERT в ``recommendations``, нет события Kafka, BRE — ``EXPLAIN_RULES``
    (без записей anti-fatigue/частоты в Redis), признаки — без прогрева
    кэша Redis. Кампании — тем же read-only запросом к
    ``eligible_campaigns``, что и в боевой выдаче."""
    response, _ = await _recommend(
        request,
        user_id,
        top_k=top_k,
        transaction_amount=None,
        channel=None,
        bre=_explain_bre,
        warm_cache=False,
        explain=True,
    )
    return response


# ---------------------------------------------------------------------------
async def _persist_and_emit(
    request: Request,
    user_id: str,
    items: list[RecommendationItem],
    campaigns_by_mcc: dict[str, dict],
    model_version: str | None,
    variant: experiments.Variant | None = None,
) -> None:
    """Persist each accepted recommendation in Postgres and broadcast
    a ``recommendations.created`` event so the Notification Pipeline
    (transaction_listener) can dispatch user-facing channels.
    """
    if not items:
        return

    state = request.app.state
    settings = state.settings
    db_engine = state.db_engine
    producer = getattr(state, "kafka_producer", None)

    now = datetime.now(UTC)
    default_expiry = now + timedelta(days=7)

    # 1) B29: одна строка на показ — здесь, с model_version; её id уходит в
    # ответ, и mobile_api отвечает на эту же строку (раньше mobile писал
    # вторую, без версии модели, и отклики не доходили до строки с версией).
    # Канал — IN_APP: боевую выдачу вызывает только mobile_api, оффер
    # показан в приложении (B33: канал известен при отправке, а не только у
    # ответивших). Срок оффера — 7 дней, но не дольше кампании.
    insert_sql = text(
        """
        INSERT INTO recommendations (
            recommendation_id, user_id, campaign_id, mcc_code,
            model_score, generated_at, response_status, expires_at,
            model_version, channel
        )
        VALUES (
            :rid, :uid, :cid, :mcc, :score, :gen_at, 'PENDING', :exp_at,
            :model_version, 'IN_APP'
        )
        """
    )
    rows: list[tuple[RecommendationItem, dict]] = []
    for item in items:
        if item.campaign_id is None:
            continue
        end_date = (campaigns_by_mcc.get(item.mcc_code) or {}).get("end_date")
        rows.append(
            (
                item,
                {
                    "rid": uuid.uuid4(),
                    "uid": uuid.UUID(str(user_id)),
                    "cid": uuid.UUID(item.campaign_id),
                    "mcc": item.mcc_code,
                    "score": float(item.score),
                    "gen_at": now,
                    "exp_at": min(default_expiry, end_date) if end_date else default_expiry,
                    # Миграция 005: версия модели атрибуцирует онлайн-CTR
                    # (gauge ml_online_ctr в campaign_manager).
                    "model_version": model_version,
                },
            )
        )
    if rows:
        try:
            async with db_engine.begin() as conn:
                for _, row in rows:
                    await conn.execute(insert_sql, row)
        except Exception as exc:  # noqa: BLE001
            # Без id mobile_api запишет строку сам — показ не потеряется.
            log.warning("persist_recommendations_failed", error=str(exc))
        else:
            for item, row in rows:
                item.recommendation_id = str(row["rid"])
                item.expires_at = row["exp_at"]
            if variant is not None:
                await experiments.record_impressions(
                    db_engine, user_id, variant, [str(row["rid"]) for _, row in rows], now
                )

    # 2) Publish recommendations.created events.
    if producer is None:
        return
    for item in items:
        campaign = campaigns_by_mcc.get(item.mcc_code) or {}
        payload = {
            "user_id": str(user_id),
            "mcc_code": item.mcc_code,
            "campaign_id": item.campaign_id,
            "score": float(item.score),
            "cashback_rate": float(campaign.get("cashback_rate") or 0),
            "campaign_name": campaign.get("name", "Cashback offer"),
            "model_version": model_version,
            "recommendation_id": item.recommendation_id,
            "generated_at": now.isoformat(),
            "expires_at": (item.expires_at or default_expiry).isoformat(),
            "preferences": {
                # Default channel mix — production would look this up by user.
                "allowed_channels": ["push", "in_app", "email"],
            },
        }
        try:
            import json as _json

            # Без тайм-аута send() ждёт метаданные топика до 40 с, если
            # брокер пропал, — и вместе с ним ждёт клиент.
            await asyncio.wait_for(
                producer.send(
                    settings.recommendations_topic,
                    key=str(user_id).encode("utf-8"),
                    value=_json.dumps(payload).encode("utf-8"),
                ),
                timeout=KAFKA_SEND_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("recommendations_publish_failed", error=f"{type(exc).__name__}: {exc}")
