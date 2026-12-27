"""Mobile BFF endpoints — chapter 3.2, table 22.

The router exposes these endpoints under ``/v1/mobile``:

    * GET    /v1/mobile/recommendations/{user_id}
    * POST   /v1/mobile/recommendations/{rec_id}/respond
    * GET    /v1/mobile/offers/{user_id}
    * GET    /v1/mobile/cashback/history/{user_id}
    * GET    /v1/mobile/cashback/balance/{user_id}
    * GET    /v1/mobile/notifications/{user_id}
    * GET    /v1/mobile/categories/{user_id}
    * PUT    /v1/mobile/categories/{user_id}/excluded/{mcc_code}
    * DELETE /v1/mobile/categories/{user_id}/excluded/{mcc_code}

These call the upstream Recommendation API and Postgres directly; the
response is *trimmed* of model-internals (``model_score``, ``top_factors``)
and *enriched* with mobile-friendly fields (Cyrillic category name,
icon URL, deeplink, terms summary).

Все маршруты требуют customer-токен (B12, app/security.py): ``{user_id}``
пути должен совпадать с ``sub`` токена (иначе 403), а откликнуться можно
только на свою рекомендацию (чужая — 404, как несуществующая).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.clients.recommendation_client import CircuitBreakerOpen, UpstreamClientError
from app.config import get_settings
from app.mcc_registry import NOT_OFFERED_MCC, OFFERED_CATEGORIES, icon_url, lookup
from app.schemas import (
    CashbackBalance,
    CashbackCaps,
    CashbackCategoriesResponse,
    CashbackCategory,
    CashbackHistoryItem,
    CashbackHistoryResponse,
    CashbackRefusal,
    CustomerOffer,
    CustomerOffersResponse,
    MobileNotificationsResponse,
    MobileRecommendation,
    MobileRecommendationsResponse,
    OfferNotification,
    OfferProblem,
    PayoutNotification,
    RefundNotification,
    RefusalReason,
    RespondAction,
    RespondRequest,
    RespondResponse,
    UpcomingPayout,
)
from app.security import Customer, require_customer, require_own_user_id

log = structlog.get_logger("api.mobile")

# Токен клиента — на уровне роутера: новый маршрут /v1/mobile не может
# оказаться открытым (B12). Повторный Depends(require_customer) в маршруте
# FastAPI не исполняет второй раз — результат кэшируется на запрос.
router = APIRouter(
    prefix="/v1/mobile",
    tags=["mobile"],
    dependencies=[Depends(require_customer)],
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
async def _fetch_campaign_context(
    db_engine: Any,
    campaign_ids: list[uuid.UUID],
) -> dict[str, dict]:
    """Pull campaign details (name, rate, caps, end_date) for enrichment."""
    if not campaign_ids:
        return {}
    sql = text(
        """
        SELECT campaign_id::text  AS campaign_id,
               name,
               cashback_rate,
               max_cashback_per_purchase,
               max_cashback_per_month,
               end_date
          FROM cashback_campaigns
         WHERE campaign_id = ANY(:cids)
        """
    )
    out: dict[str, dict] = {}
    try:
        async with db_engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        sql,
                        {"cids": [str(c) for c in campaign_ids]},
                    )
                )
                .mappings()
                .all()
            )
            for r in rows:
                out[r["campaign_id"]] = dict(r)
    except Exception as exc:  # noqa: BLE001
        log.warning("campaign_context_failed", error=str(exc))
    return out


def _caps(campaign: Any) -> dict[str, Any]:
    """Поля ``CashbackCaps`` из строки кампании (или {} — кампания неизвестна)."""
    return {field: campaign.get(field) for field in CashbackCaps.model_fields}


def _format_rate(value: Any) -> str:
    if value is None:
        return "—"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)
    if v.is_integer():
        return f"{int(v)}%"
    return f"{v:g}%"


def _trim(text_value: str, max_len: int = 140) -> str:
    text_value = text_value or ""
    if len(text_value) <= max_len:
        return text_value
    return text_value[: max_len - 1].rstrip() + "…"


# Категорию оффера ``r`` не предлагают никому (NOT_OFFERED_MCC) или от неё
# отказался сам клиент (R1). Новых офферов по ней не даёт recommendation_api;
# здесь скрываются уже созданные — отложенные и входящие. Они не закрываются:
# клиент вернёт категорию — появятся снова (если срок не истёк), а ответить на
# оффер, оставшийся на экране, можно и так.
_NOT_OFFERED_SQL = ", ".join(f"'{mcc}'" for mcc in NOT_OFFERED_MCC)
_CATEGORY_HIDDEN_SQL = f"""
    (r.mcc_code IN ({_NOT_OFFERED_SQL})
     OR EXISTS (SELECT 1
                  FROM user_category_exclusions x
                 WHERE x.user_id = r.user_id
                   AND x.mcc_code = r.mcc_code))
"""

# Кампанию оффера клиенту всё ещё предлагают (offerable_campaigns, та же, что у
# выдачи): статус, даты, сегмент, согласие, лимиты и бюджет без запаса. Последние
# 10 % бюджета — только для уже принятых (миграция 033).
_STILL_OFFERED_SQL = """
    EXISTS (SELECT 1
              FROM offerable_campaigns(r.user_id, btrim(r.mcc_code), NULL, now()) e
             WHERE e.campaign_id = r.campaign_id)
"""


# ---------------------------------------------------------------------------
# 1) GET /v1/mobile/recommendations/{user_id}
# ---------------------------------------------------------------------------
# B29: запасная запись показа — когда recommendation_api строку не записал.
# Те же поля, что пишет он: версия модели, канал IN_APP, срок 7 дней, но не
# дольше кампании.
_OFFER_TTL = timedelta(days=7)
_FALLBACK_INSERT_SQL = text(
    """
    INSERT INTO recommendations (
        recommendation_id, user_id, campaign_id, mcc_code, model_score,
        generated_at, response_status, expires_at, model_version, channel
    ) VALUES (
        :rid, :uid, :cid, :mcc, :score, :gen_at, 'PENDING', :exp_at,
        :model_version, 'IN_APP'
    )
    """
)


# B52: отложенные клиентом офферы, срок SNOOZE которых прошёл, показываются
# снова — один раз: выборка обнуляет snoozed_until (строка остаётся в SNOOZE,
# отклик учтён; принять или отклонить её можно до expires_at). Показывается
# только оффер, кампанию которого клиенту всё ещё предлагают
# (``_STILL_OFFERED_SQL``), — иначе строка ждёт своего expires_at и уходит в EXPIRED. Один
# оффер на MCC и не на MCC, который уже есть в свежей выдаче; SKIP LOCKED —
# параллельный запрос того же клиента его не покажет второй раз.
_RESURFACE_SQL = text(
    f"""
    WITH due AS (
        SELECT DISTINCT ON (btrim(r.mcc_code))
               r.recommendation_id, r.snoozed_until
          FROM recommendations r
         WHERE r.user_id = :uid
           AND r.response_status = 'SNOOZE'
           AND r.snoozed_until <= now()
           AND r.expires_at > now()
           AND NOT (btrim(r.mcc_code) = ANY(CAST(:taken AS text[])))
           AND NOT {_CATEGORY_HIDDEN_SQL}
           AND {_STILL_OFFERED_SQL}
         ORDER BY btrim(r.mcc_code), r.snoozed_until, r.recommendation_id
    ), picked AS (
        SELECT r.recommendation_id
          FROM recommendations r
          JOIN due USING (recommendation_id)
         WHERE r.response_status = 'SNOOZE'
           AND r.snoozed_until IS NOT NULL
         ORDER BY due.snoozed_until, r.recommendation_id
         LIMIT :limit
           FOR UPDATE OF r SKIP LOCKED
    )
    UPDATE recommendations r
       SET snoozed_until = NULL
      FROM picked
     WHERE r.recommendation_id = picked.recommendation_id
    RETURNING r.recommendation_id,
              r.campaign_id::text AS campaign_id,
              btrim(r.mcc_code)   AS mcc_code,
              r.expires_at
    """
)


async def _resurface_snoozed(
    db_engine: Any, user_id: uuid.UUID, *, taken: set[str], limit: int
) -> list[Any]:
    """Отложенные офферы, которые пора показать снова (best effort:
    сбой — выдача без них, оффер покажется в следующий раз)."""
    if limit <= 0:
        return []
    try:
        async with db_engine.begin() as conn:
            rows = (
                await conn.execute(
                    _RESURFACE_SQL,
                    {
                        "uid": user_id,
                        "taken": sorted(taken),
                        "limit": limit,
                    },
                )
            ).fetchall()
    except Exception as exc:  # noqa: BLE001
        log.warning("resurface_snoozed_failed", error=str(exc))
        return []
    if rows:
        log.info("snoozed_offers_resurfaced", count=len(rows))
    return list(rows)


def _uuid_or_none(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None


@router.get(
    "/recommendations/{user_id}",
    response_model=MobileRecommendationsResponse,
)
async def get_mobile_recommendations(
    request: Request,
    user_id: uuid.UUID = Depends(require_own_user_id),
    top_k: int | None = Query(default=None, ge=1, le=20),
    transaction_amount: float | None = Query(default=None, ge=0),
    channel: str | None = Query(default=None, pattern="^(ONLINE|POS|ATM|MOBILE)$"),
) -> MobileRecommendationsResponse:
    state = request.app.state
    settings = state.settings
    # A/B-эксперимент может изменить число предложений, но не сверх того, что
    # попросило само приложение.
    limit = top_k
    top_k = top_k or settings.default_top_k

    # ---- 1) call upstream Recommendation API ------------------------
    try:
        upstream = await state.recommendation_client.get_recommendations(
            str(user_id),
            top_k=top_k,
            limit=limit,
            transaction_amount=transaction_amount,
            channel=channel,
        )
    except CircuitBreakerOpen as exc:
        log.warning("recommendation_api_breaker_open", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="recommendation service unavailable",
        )
    except UpstreamClientError as exc:
        # Ответ апстрима 4xx (например, 404 старого recommendation_api для
        # клиента без признаков): ошибка этого запроса, breaker не тронут.
        log.warning("recommendation_api_rejected", status=exc.status_code, error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="recommendation service rejected the request",
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("recommendation_api_failed", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            # Без текста исключения: в нём внутренний URL апстрима.
            detail="recommendation service error",
        )

    raw_items: list[dict] = list(upstream.get("recommendations", []))
    top_k = int(upstream.get("top_k") or top_k)

    # ---- 1b) B52: отложенные офферы, срок SNOOZE которых прошёл, — на
    #          свободные места выдачи (не больше top_k всего) ------------
    resurfaced = await _resurface_snoozed(
        state.db_engine,
        user_id,
        taken={str(item.get("mcc_code", "")).strip() for item in raw_items},
        limit=top_k - len(raw_items),
    )

    # ---- 2) join with campaign details (for cashback_rate, name, end_date) ----
    campaign_ids = [
        uuid.UUID(item["campaign_id"]) for item in raw_items if item.get("campaign_id")
    ] + [uuid.UUID(row.campaign_id) for row in resurfaced]
    campaigns = await _fetch_campaign_context(state.db_engine, campaign_ids)

    # ---- 3) B29: одна строка recommendations на показ. Её пишет
    #         recommendation_api (с model_version) и отдаёт recommendation_id —
    #         /respond обновляет ту же строку, по которой считаются онлайн-CTR
    #         версии модели и holdout. Своя строка — только если апстрим её не
    #         записал (старый recommendation_api при выкатке или сбой записи
    #         там): и тогда показ — ровно одна строка. -------------------
    model_version = upstream.get("model_version")
    shown: dict[int, tuple[uuid.UUID, Any]] = {}
    missing: list[tuple[int, dict]] = []
    for idx, item in enumerate(raw_items):
        if not item.get("campaign_id"):
            continue
        rid = _uuid_or_none(item.get("recommendation_id"))
        if rid is not None:
            shown[idx] = (rid, item.get("expires_at"))
        else:
            missing.append((idx, item))
    if missing:
        now = datetime.now(UTC)
        rows = []
        for idx, item in missing:
            end_date = (campaigns.get(str(item["campaign_id"])) or {}).get("end_date")
            expires_at = min(now + _OFFER_TTL, end_date) if end_date else now + _OFFER_TTL
            rows.append(
                (
                    idx,
                    {
                        "rid": uuid.uuid4(),
                        "uid": user_id,
                        "cid": uuid.UUID(str(item["campaign_id"])),
                        "mcc": item.get("mcc_code", ""),
                        "score": float(item.get("score", 0)),
                        "gen_at": now,
                        "exp_at": expires_at,
                        "model_version": model_version,
                    },
                )
            )
        try:
            async with state.db_engine.begin() as conn:
                for _, row in rows:
                    await conn.execute(_FALLBACK_INSERT_SQL, row)
        except Exception as exc:  # noqa: BLE001
            log.warning("persist_recommendations_failed", error=str(exc))
        else:
            log.info("recommendations_persisted_by_mobile", count=len(rows))
            for idx, row in rows:
                shown[idx] = (row["rid"], row["exp_at"])

    # ---- 4) build mobile-shaped payload (drop model_score/top_factors) ----
    mobile_items: list[MobileRecommendation] = []
    for idx, item in enumerate(raw_items):
        mcc = str(item.get("mcc_code", "")).strip()
        info = lookup(mcc)
        cid = item.get("campaign_id")
        ctx = campaigns.get(str(cid)) if cid else None
        rate = ctx.get("cashback_rate") if ctx else None
        rec_id, offer_expires = shown.get(idx, (None, None))
        mobile_items.append(
            MobileRecommendation(
                recommendation_id=rec_id,
                mcc_code=mcc or "0000",
                category_name=info.name,
                category_icon_url=icon_url(settings.cdn_base_url, mcc),
                cashback_rate=_format_rate(rate),
                # Срок самого оффера (после него /respond — 410), не кампании.
                expires_at=offer_expires or (ctx.get("end_date") if ctx else None),
                terms_summary=_trim(info.terms_summary, 140),
                deeplink=settings.deeplink_template.format(
                    recommendation_id=str(rec_id) if rec_id else "unknown"
                ),
                campaign_id=uuid.UUID(cid) if cid else None,
                campaign_name=(ctx or {}).get("name"),
                **_caps(ctx or {}),
            )
        )

    for offer in resurfaced:
        info = lookup(offer.mcc_code)
        ctx = campaigns.get(offer.campaign_id) or {}
        mobile_items.append(
            MobileRecommendation(
                recommendation_id=offer.recommendation_id,
                mcc_code=offer.mcc_code,
                category_name=info.name,
                category_icon_url=icon_url(settings.cdn_base_url, offer.mcc_code),
                cashback_rate=_format_rate(ctx.get("cashback_rate")),
                expires_at=offer.expires_at,
                terms_summary=_trim(info.terms_summary, 140),
                deeplink=settings.deeplink_template.format(
                    recommendation_id=str(offer.recommendation_id)
                ),
                campaign_id=uuid.UUID(offer.campaign_id),
                campaign_name=ctx.get("name"),
                **_caps(ctx),
                resurfaced=True,
            )
        )

    return MobileRecommendationsResponse(
        user_id=user_id,
        recommendations=mobile_items,
        model_version=model_version,
    )


# ---------------------------------------------------------------------------
# 2) POST /v1/mobile/recommendations/{rec_id}/respond
# ---------------------------------------------------------------------------
# Отклик — один условный UPDATE (B13): ответить можно только на оффер в статусе
# PENDING или SNOOZE, срок которого не истёк; ACCEPTED, DECLINED и EXPIRED
# терминальны. Конкурирующий запрос ждёт row-lock, после COMMIT первого
# перепроверяет WHERE и получает 0 строк. Поэтому повторное «принятие» (в т.ч.
# уже оплаченного оффера — ключ accepted_offers создался бы заново),
# DECLINED → ACCEPTED и отклик на просроченный оффер невозможны.
# SNOOZE не терминален: «отложенный» оффер можно принять или отклонить и до
# повторного показа. Срок SNOOZE (B52) — ``snoozed_until`` в той же строке,
# пишется этим же UPDATE: он переживает рестарт и виден любой реплике; выдача
# показывает оффер снова, когда срок прошёл (``_RESURFACE_SQL``). Принять или
# отклонить — срок снимается. Выплаты это не повторяет: SNOOZE → ACCEPTED
# случается один раз, дальше ACCEPTED терминален.
# expires_at в схеме NOT NULL (миграция 001); если NULL всё же встретится,
# сравнение не пройдёт — оффер без срока не активируется (fail-closed).
# Владелец (B12) — часть того же WHERE в обоих запросах: чужая рекомендация
# для них не существует, поэтому ответ (404) и путь исполнения те же, что у
# несуществующей, — существование чужого оффера не раскрывается.
_RESPONDABLE_STATUSES = ("PENDING", "SNOOZE")

# Ключ оффера в Redis один на клиента и категорию: второй принятый оффер
# молча заменял бы первый, и покупка по первому не оплачивалась. Поэтому второй
# не принимается (409), пока первый действует: не истёк, не оплачен, его кампания
# активна и ей есть чем платить. Тот же фильтр в выдаче — recommendation_api,
# _ELIGIBLE_CAMPAIGNS_SQL.
_IN_FORCE_SQL = """
    o.response_status = 'ACCEPTED'
               AND o.expires_at > now()
               AND c.status = 'ACTIVE'
               AND c.end_date > now()
               AND c.budget_spent < c.budget_total
               AND NOT EXISTS (SELECT 1 FROM cashback_accruals a
                                WHERE a.recommendation_id = o.recommendation_id)
"""
_OTHER_ACCEPTED_SQL = f"""
    EXISTS (SELECT 1
              FROM recommendations o
              JOIN cashback_campaigns c ON c.campaign_id = o.campaign_id
             WHERE o.user_id = r.user_id
               AND o.mcc_code = r.mcc_code
               AND o.recommendation_id <> r.recommendation_id
               AND {_IN_FORCE_SQL})
"""

# Приёмы в одной категории клиента — по очереди: иначе два параллельных не
# увидели бы друг друга. Блокировка держится до конца транзакции.
_LOCK_CATEGORY_SQL = text(
    """
    SELECT pg_advisory_xact_lock(
               hashtextextended('accept:' || user_id::text || ':' || mcc_code, 0))
      FROM recommendations
     WHERE recommendation_id = :rid
       AND user_id = :uid
    """
)

_RESPOND_TRANSITION_SQL = text(
    f"""
    UPDATE recommendations r
       SET response_status = :status,
           responded_at    = now(),
           snoozed_until   = CASE WHEN CAST(:snooze AS boolean)
                                  THEN now() + make_interval(
                                           days => CAST(:snooze_days AS int))
                             END,
           -- канал доставки пишется при показе (B29/B33); канал отклика —
           -- только для строк без него (созданных до этапа D)
           channel         = COALESCE(channel, CAST(:channel AS delivery_channel))
     WHERE recommendation_id = :rid
       AND user_id = :uid
       AND response_status IN ('PENDING', 'SNOOZE')
       AND expires_at > now()
       -- принять можно только то, за что заплатят
       AND (NOT CAST(:accept AS boolean)
            OR (NOT {_OTHER_ACCEPTED_SQL} AND {_STILL_OFFERED_SQL}))
    RETURNING user_id::text     AS user_id,
              campaign_id::text AS campaign_id,
              mcc_code,
              expires_at,
              responded_at,
              snoozed_until
    """
)

# Почему переход не состоялся — для выбора кода ответа. Выполняется в той же
# транзакции, что и UPDATE, поэтому now() здесь тот же самый.
_RESPOND_STATE_SQL = text(
    f"""
    SELECT response_status::text                       AS response_status,
           (expires_at IS NULL OR expires_at <= now()) AS expired,
           (CAST(:accept AS boolean) AND {_OTHER_ACCEPTED_SQL}) AS category_taken,
           (CAST(:accept AS boolean) AND NOT {_STILL_OFFERED_SQL}) AS not_offered
      FROM recommendations r
     WHERE recommendation_id = :rid
       AND user_id = :uid
    """
)


def _respond_rejection(current: Any) -> HTTPException:
    """404 / 410 / 409 для отклика, который не прошёл условный UPDATE."""
    if current is None:
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="recommendation not found"
        )
    open_offer = current.response_status in _RESPONDABLE_STATUSES
    if current.response_status == "EXPIRED" or (open_offer and current.expired):
        return HTTPException(status_code=status.HTTP_410_GONE, detail="recommendation expired")
    if open_offer and current.category_taken:
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="another accepted offer in this category is still active",
        )
    if open_offer and current.not_offered:
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="the campaign of this offer is not available now",
        )
    if open_offer:
        # UPDATE не прошёл, а оффер открыт и не истёк — строку изменили
        # между UPDATE и этим SELECT; повтор запроса получит итоговый ответ.
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="recommendation changed concurrently, retry",
        )
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"recommendation already responded (status={current.response_status})",
    )


# ---- активация оффера: горячий ключ Redis для transaction_listener --------
# Ключ пишется до COMMIT: если Redis недоступен, переход откатывается и клиент
# может повторить (503), а не застревает в ACCEPTED без ключа (повтор после
# COMMIT получил бы 409). Обратная сторона — ключ может пережить откат: Redis
# применил запись, но ответ потерян (тайм-аут), COMMIT не прошёл, запрос
# отменён. Такой ключ оплатил бы покупку по офферу, который в БД не принят, а
# повтор после 503 создал бы новый ключ — две выплаты по одному офферу (B13).
# Поэтому:
#   * у каждой попытки свой activation_id (он же в значении ключа); запись —
#     Lua-скрипт, который ничего не пишет, если попытка уже аннулирована;
#   * при любом выходе без COMMIT попытка аннулируется: ставится её
#     fence-ключ, а ключ оффера удаляется, только если в нём всё ещё значение
#     этой попытки (compare-and-delete — ключ другого оффера на тот же
#     user×MCC не трогаем). Запись, которая дойдёт до Redis позже
#     аннулирования (застряла в сети или в очереди Redis), упрётся в fence;
#   * обе операции ограничены по времени: запись идёт внутри открытой
#     транзакции под row-lock, и «тормозящий» Redis не должен держать
#     соединение пула дольше _REDIS_OP_TIMEOUT_S (у redis-py 5.x тайм-аута
#     сокета нет вовсе, у 8.x — 5 с на попытку плюс ретраи).
_REDIS_OP_TIMEOUT_S = 1.0
KAFKA_SEND_TIMEOUT_S = 2.0
_ACTIVATION_VOID_TTL_S = 24 * 3600
_ACTIVATION_VOID_KEY_FMT = "accepted_offers_void:{activation_id}"

# KEYS[1] — ключ оффера, KEYS[2] — fence попытки; ARGV[1] — значение, ARGV[2] — TTL.
_ACTIVATE_OFFER_LUA = """
if redis.call('EXISTS', KEYS[2]) == 1 then
    return 0
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
return 1
"""

# KEYS[1] — ключ оффера, KEYS[2] — fence попытки; ARGV[1] — значение попытки,
# ARGV[2] — TTL fence-ключа.
_VOID_ACTIVATION_LUA = """
redis.call('SET', KEYS[2], '1', 'EX', ARGV[2])
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

# Аннулирования, которые доводятся до конца после отмены запроса.
_background_voids: set[asyncio.Task] = set()


def _describe(exc: BaseException) -> str:
    # repr() исключений redis-py 8.x — «network:ConnectionError», без причины.
    return f"{type(exc).__name__}: {exc}"


@dataclass(frozen=True)
class _Activation:
    key: str  # accepted_offers:{user_id}:{mcc_code}
    void_key: str  # fence этой попытки
    body: str  # значение ключа, уникальное для попытки (activation_id)


# Предложение показали в A/B-эксперименте — его принятие засчитывается варианту.
_CONVERSION_SQL = text(
    """
    INSERT INTO ab_events (assignment_id, event_type, event_at, recommendation_id)
    SELECT assignment_id, 'CONVERSION', now(), recommendation_id
      FROM ab_events
     WHERE recommendation_id = :rid AND event_type = 'IMPRESSION'
    """
)


async def _activate_offer(redis: Any, activation: _Activation, ttl: int) -> None:
    """Пишет ключ оффера; любое исключение — «записан ли ключ, неизвестно»."""
    written = await asyncio.wait_for(
        redis.eval(
            _ACTIVATE_OFFER_LUA, 2, activation.key, activation.void_key, activation.body, ttl
        ),
        timeout=_REDIS_OP_TIMEOUT_S,
    )
    if int(written) != 1:
        raise RuntimeError("offer activation was voided before it was written")


async def _void_activation(redis: Any, activation: _Activation) -> None:
    """Best-effort: аннулировать попытку и снять её ключ, если он ещё её."""
    try:
        removed = await asyncio.wait_for(
            redis.eval(
                _VOID_ACTIVATION_LUA,
                2,
                activation.key,
                activation.void_key,
                activation.body,
                _ACTIVATION_VOID_TTL_S,
            ),
            timeout=_REDIS_OP_TIMEOUT_S,
        )
        log.info("offer_activation_voided", key=activation.key, removed=int(removed))
    except Exception as exc:  # noqa: BLE001
        # Ключ непринятого оффера может дожить до TTL: нужна ручная проверка
        # (и проверка статуса рекомендации в transaction_listener, B45).
        log.error(
            "offer_activation_void_failed",
            key=activation.key,
            void_key=activation.void_key,
            error=_describe(exc),
        )


async def _void_activation_shielded(redis: Any, activation: _Activation) -> None:
    """Аннулирование доводится до конца, даже если сам запрос отменён
    (обрыв соединения клиента, остановка воркера)."""
    task = asyncio.ensure_future(_void_activation(redis, activation))
    _background_voids.add(task)
    task.add_done_callback(_background_voids.discard)
    await asyncio.shield(task)


@router.post(
    "/recommendations/{recommendation_id}/respond",
    response_model=RespondResponse,
)
async def respond_to_recommendation(
    request: Request,
    recommendation_id: uuid.UUID,
    payload: RespondRequest,
    customer: Customer = Depends(require_customer),
) -> RespondResponse:
    state = request.app.state
    settings = state.settings

    activation: _Activation | None = None
    committed = False
    snooze_until: datetime | None = None

    try:
        async with state.db_engine.begin() as conn:
            accept = payload.action is RespondAction.ACCEPTED
            if accept:
                await conn.execute(
                    _LOCK_CATEGORY_SQL, {"rid": recommendation_id, "uid": customer.user_id}
                )
            row = (
                await conn.execute(
                    _RESPOND_TRANSITION_SQL,
                    {
                        "status": payload.action.value,
                        "accept": accept,
                        "snooze": payload.action is RespondAction.SNOOZE,
                        "snooze_days": settings.snooze_days,
                        "channel": payload.channel,
                        "rid": recommendation_id,
                        "uid": customer.user_id,
                    },
                )
            ).first()
            if row is None:
                current = (
                    await conn.execute(
                        _RESPOND_STATE_SQL,
                        {
                            "rid": recommendation_id,
                            "uid": customer.user_id,
                            "accept": accept,
                        },
                    )
                ).first()
                raise _respond_rejection(current)

            if payload.action is RespondAction.ACCEPTED:
                await conn.execute(_CONVERSION_SQL, {"rid": recommendation_id})
                # Остаток жизни оффера по часам БД: responded_at — это
                # now() транзакции, а guard гарантирует expires_at > now().
                # TTL ключа — с запасом на обработку последних покупок.
                accepted_at = row.responded_at
                ttl = math.ceil((row.expires_at - accepted_at).total_seconds())
                activation_id = uuid.uuid4().hex
                activation = _Activation(
                    key=settings.accepted_offer_key_fmt.format(
                        user_id=row.user_id,
                        mcc_code=row.mcc_code.strip(),
                    ),
                    void_key=_ACTIVATION_VOID_KEY_FMT.format(activation_id=activation_id),
                    body=json.dumps(
                        {
                            "campaign_id": row.campaign_id,
                            "recommendation_id": str(recommendation_id),
                            "accepted_at": accepted_at.isoformat(),
                            "activation_id": activation_id,
                        }
                    ),
                )
                try:
                    await _activate_offer(
                        state.redis, activation, ttl + settings.accepted_offer_grace_s
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning("offer_activation_failed", key=activation.key, error=_describe(exc))
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="offer activation is temporarily unavailable, retry",
                    ) from exc
        committed = True
    finally:
        if activation is not None and not committed:
            # Переход откатился (503, сбой COMMIT, отмена запроса), а ключ мог
            # быть записан — снимаем его, пока он не оплатил непринятый оффер.
            await _void_activation_shielded(state.redis, activation)

    # ---- переход зафиксирован: только теперь побочные эффекты ----------
    if payload.action is RespondAction.ACCEPTED:
        producer = getattr(state, "kafka_producer", None)
        if producer is not None:
            event = {
                "recommendation_id": str(recommendation_id),
                "user_id": row.user_id,
                "campaign_id": row.campaign_id,
                "mcc_code": row.mcc_code.strip(),
                "accepted_at": accepted_at.isoformat(),
                "ttl_seconds": ttl,
            }
            try:
                # Без тайм-аута send() ждёт метаданные топика до 40 с, если
                # брокер пропал, — и вместе с ним ждёт клиент.
                await asyncio.wait_for(
                    producer.send(
                        settings.offer_accepted_topic,
                        key=row.user_id.encode("utf-8"),
                        value=json.dumps(event).encode("utf-8"),
                    ),
                    timeout=KAFKA_SEND_TIMEOUT_S,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("kafka_publish_failed", error=_describe(exc))

    elif payload.action is RespondAction.SNOOZE:
        snooze_until = row.snoozed_until

    return RespondResponse(
        recommendation_id=recommendation_id,
        action=payload.action,
        accepted_offer_key=activation.key if activation is not None else None,
        snooze_until=snooze_until,
    )


# ---------------------------------------------------------------------------
# 2b) GET /v1/mobile/offers/{user_id} — что клиенту уже предложили
# ---------------------------------------------------------------------------
# /recommendations подбирает новое: оффер попадает туда один раз, затем кампания
# две недели не предлагается (R3), а сам показ расходует дневной предел. Экрану
# же нужно всё, что действует сейчас, сколько раз его ни откроют. Этот запрос
# ничего не меняет и recommendation_api не зовёт.
#
# Ждут ответа (open): показанные и не отложенные, по одному на категорию — с
# лучшей ставкой. Оффер, который сейчас не принять (кампания остановлена, от
# бюджета остался запас, предел клиента выбран, в категории уже есть принятый),
# скрыт.
#
# Приняты (accepted): и те, что сейчас не сработают, — с причиной. Клиент на них
# рассчитывает, а payable_refusals — та же проверка, что у начисления. Оффера,
# после которого в категории принят ещё один, нет: начисление берёт последний.
_ACCEPTED_OFFERS_SQL = text(
    """
    SELECT o.recommendation_id,
           btrim(o.mcc_code)              AS mcc_code,
           o.responded_at                 AS accepted_at,
           LEAST(o.expires_at, c.end_date) AS expires_at,
           c.campaign_id,
           c.name                         AS campaign_name,
           c.cashback_rate,
           COALESCE(cc.min_transaction_amount, c.min_transaction_amount)
                                          AS min_purchase_amount,
           c.max_cashback_per_purchase,
           c.max_cashback_per_month,
           payable_refusals(c.campaign_id, o.user_id, btrim(o.mcc_code), NULL, now())
                                          AS causes
      FROM recommendations o
      JOIN cashback_campaigns c ON c.campaign_id = o.campaign_id
      LEFT JOIN campaign_categories cc
             ON cc.campaign_id = o.campaign_id AND cc.mcc_code = o.mcc_code
     WHERE o.user_id = :uid
       AND o.response_status = 'ACCEPTED'
       AND o.expires_at > now()
       AND c.end_date > now()
       AND NOT EXISTS (SELECT 1 FROM cashback_accruals a
                        WHERE a.recommendation_id = o.recommendation_id)
       AND NOT EXISTS (SELECT 1 FROM recommendations later
                        WHERE later.user_id = o.user_id
                          AND later.mcc_code = o.mcc_code
                          AND later.response_status = 'ACCEPTED'
                          AND later.expires_at > now()
                          AND (later.responded_at, later.recommendation_id)
                              > (o.responded_at, o.recommendation_id))
     ORDER BY o.responded_at DESC, o.recommendation_id
    """
)
_UNANSWERED_OFFERS_SQL = text(
    f"""
    SELECT DISTINCT ON (r.mcc_code)
           r.recommendation_id,
           btrim(r.mcc_code)              AS mcc_code,
           NULL::timestamptz              AS accepted_at,
           LEAST(r.expires_at, e.end_date) AS expires_at,
           r.generated_at,
           c.campaign_id,
           c.name                         AS campaign_name,
           c.cashback_rate,
           e.min_transaction_amount       AS min_purchase_amount,
           c.max_cashback_per_purchase,
           c.max_cashback_per_month,
           NULL::text[]                   AS causes
      FROM recommendations r
      JOIN cashback_campaigns c ON c.campaign_id = r.campaign_id
      JOIN LATERAL offerable_campaigns(r.user_id, btrim(r.mcc_code), NULL, now()) e
             ON e.campaign_id = r.campaign_id
     WHERE r.user_id = :uid
       AND r.response_status IN ('PENDING', 'SNOOZE')
       AND r.snoozed_until IS NULL
       AND r.expires_at > now()
       AND NOT {_CATEGORY_HIDDEN_SQL}
       AND NOT {_OTHER_ACCEPTED_SQL}
     ORDER BY r.mcc_code, c.cashback_rate DESC, r.generated_at DESC, r.recommendation_id
    """
)


# Условия payable_refusals → причина для клиента. Нужна одна: сначала то, что само
# не пройдёт. Остальное — «не подходит»: так и покупки, которым до миграции 037
# отказали из-за сегмента, RFM или контрольной группы.
_PROBLEMS: tuple[tuple[str, OfferProblem], ...] = (
    ("consent", "no_consent"),
    ("not_active", "campaign_stopped"),
    ("ended", "campaign_stopped"),
    ("budget", "budget_spent"),
    ("monthly_cap", "monthly_cap"),
    ("daily_limit", "daily_limit"),
)


def _offer_problem(causes: Iterable[str] | None) -> OfferProblem | None:
    """Почему принятое предложение сейчас не сработает; None — сработает."""
    found = set(causes or ())
    if not found:
        return None
    return next((problem for cause, problem in _PROBLEMS if cause in found), "not_suitable")


def _customer_offer(row: Any, cdn_base_url: str) -> CustomerOffer:
    info = lookup(row.mcc_code)
    return CustomerOffer(
        recommendation_id=row.recommendation_id,
        mcc_code=row.mcc_code,
        category_name=info.name,
        category_icon_url=icon_url(cdn_base_url, row.mcc_code),
        cashback_rate=_format_rate(row.cashback_rate),
        min_purchase_amount=row.min_purchase_amount,
        terms_summary=_trim(info.terms_summary, 140),
        campaign_id=row.campaign_id,
        campaign_name=row.campaign_name,
        expires_at=row.expires_at,
        accepted_at=row.accepted_at,
        problem=_offer_problem(row.causes),
        **_caps(row._mapping),
    )


@router.get(
    "/offers/{user_id}",
    response_model=CustomerOffersResponse,
)
async def customer_offers(
    request: Request,
    user_id: uuid.UUID = Depends(require_own_user_id),
) -> CustomerOffersResponse:
    """Принятые клиентом предложения и те, на которые он ещё не ответил."""
    state = request.app.state
    async with state.db_engine.connect() as conn:
        accepted = (await conn.execute(_ACCEPTED_OFFERS_SQL, {"uid": user_id})).fetchall()
        unanswered = (await conn.execute(_UNANSWERED_OFFERS_SQL, {"uid": user_id})).fetchall()
    # Недавние первыми, в одной выдаче — по ставке.
    unanswered = sorted(
        unanswered, key=lambda row: (row.generated_at, row.cashback_rate), reverse=True
    )
    cdn = state.settings.cdn_base_url
    return CustomerOffersResponse(
        user_id=user_id,
        accepted=[_customer_offer(row, cdn) for row in accepted],
        open=[_customer_offer(row, cdn) for row in unanswered],
    )


# ---------------------------------------------------------------------------
# Когда придёт кэшбэк: 1-го числа месяца, следующего за месяцем покупки, по
# календарю выплаты. То же правило у campaign_manager (payout_calendar.py).
# Опоздавшую покупку обещаем к 1-му числу после начисления: реестр этого месяца мог
# уже уйти в банк.
# ---------------------------------------------------------------------------
_PAYOUT_COUNTS_FROM_SQL = "GREATEST(transaction_at, accrued_at)"


def _payout_date(since: date, today: date) -> date:
    """Не позже сегодняшнего дня — срок наступил, и деньги уже переводят:
    «выплачено» станет, когда сотрудник банка подтвердит зачисление."""
    next_month = (since.replace(day=1) + timedelta(days=32)).replace(day=1)
    return max(next_month, today.replace(day=1))


# ---------------------------------------------------------------------------
# 3) GET /v1/mobile/cashback/history/{user_id}
# ---------------------------------------------------------------------------
# Покупки, на которые у клиента было принятое предложение, но кэшбэка нет, — из
# журнала transaction_listener. Оплаченных потом (повтор, страница «Операции»)
# здесь нет: они среди начислений.
_REFUSALS_SQL = text(
    """
    SELECT r.transaction_id, r.mcc_code, r.amount, r.transaction_at, r.reason, r.causes,
           c.name AS campaign_name,
           COALESCE(cc.min_transaction_amount, c.min_transaction_amount) AS min_purchase_amount
      FROM accrual_refusals r
      LEFT JOIN cashback_campaigns c USING (campaign_id)
      LEFT JOIN campaign_categories cc
             ON cc.campaign_id = r.campaign_id AND cc.mcc_code = r.mcc_code::bpchar
     WHERE r.user_id = :uid
       AND r.transaction_at BETWEEN :pfrom AND :pto
       AND NOT EXISTS (SELECT 1 FROM cashback_accruals a
                        WHERE a.transaction_id = r.transaction_id)
     ORDER BY r.transaction_at DESC, r.transaction_id
     LIMIT :limit
    """
)
# Исходы transaction_listener; остальные — сбой или чужое предложение, клиенту
# разобраться в них не поможет и текст: «обратитесь в поддержку».
_REFUSAL_REASONS: dict[str, RefusalReason] = {
    "budget_exhausted": "budget_spent",
    "daily_limit_reached": "daily_limit",
    "offer_expired": "offer_expired",
    "accepted_after_purchase": "accepted_later",
    "refunded": "refunded",
    "zero_cashback": "no_cashback",
}


def _refusal_reason(reason: str, causes: Iterable[str]) -> RefusalReason:
    if reason != "not_eligible":
        return _REFUSAL_REASONS.get(reason, "other")
    # Сумма — единственное, что клиент выбирает сам: о ней — раньше остального.
    return "amount_too_small" if "amount" in causes else _offer_problem(causes) or "other"


@router.get(
    "/cashback/history/{user_id}",
    response_model=CashbackHistoryResponse,
)
async def cashback_history(
    request: Request,
    user_id: uuid.UUID = Depends(require_own_user_id),
    period_from: datetime | None = Query(default=None),
    period_to: datetime | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
) -> CashbackHistoryResponse:
    state = request.app.state
    now = datetime.now(UTC)
    period_to = period_to or now
    period_from = period_from or (period_to - timedelta(days=30))
    tz = ZoneInfo(state.settings.cashback_payout_timezone)
    today = now.astimezone(tz).date()

    sql = text(
        f"""
        SELECT accrual_id::text       AS accrual_id,
               transaction_id,
               mcc_code,
               transaction_amount,
               cashback_amount,
               CASE WHEN refunded_amount >= transaction_amount THEN 'CANCELLED'
                    ELSE status::text
               END                    AS status,
               refunded_amount,
               accrued_at,
               {_PAYOUT_COUNTS_FROM_SQL} AS counts_from,
               paid_at
          FROM cashback_accruals
         WHERE user_id = :uid
           AND accrued_at BETWEEN :pfrom AND :pto
         ORDER BY accrued_at DESC
         LIMIT :limit
        """
    )
    period = {"uid": user_id, "pfrom": period_from, "pto": period_to, "limit": limit}
    async with state.db_engine.connect() as conn:
        rows = (await conn.execute(sql, period)).mappings().all()
        refused = (await conn.execute(_REFUSALS_SQL, period)).fetchall()

    items: list[CashbackHistoryItem] = []
    for r in rows:
        mcc = str(r["mcc_code"]).strip()
        payout_date = None
        if r["status"] == "PENDING":
            payout_date = _payout_date(r["counts_from"].astimezone(tz).date(), today)
        elif r["status"] == "PAID" and r["paid_at"] is not None:
            payout_date = r["paid_at"].astimezone(tz).date()
        items.append(
            CashbackHistoryItem(
                accrual_id=uuid.UUID(r["accrual_id"]),
                transaction_id=r["transaction_id"],
                mcc_code=mcc,
                category_name=lookup(mcc).name,
                transaction_amount=Decimal(r["transaction_amount"]),
                cashback_amount=Decimal(r["cashback_amount"]),
                status=r["status"],
                accrued_at=r["accrued_at"],
                payout_date=payout_date,
                refunded_amount=Decimal(r["refunded_amount"]),
            )
        )

    refusals: list[CashbackRefusal] = []
    for r in refused:
        reason = _refusal_reason(r.reason, r.causes)
        refusals.append(
            CashbackRefusal(
                transaction_id=r.transaction_id,
                mcc_code=r.mcc_code.strip(),
                category_name=lookup(r.mcc_code.strip()).name,
                transaction_amount=r.amount,
                purchased_at=r.transaction_at,
                campaign_name=r.campaign_name,
                reason=reason,
                min_purchase_amount=(
                    r.min_purchase_amount if reason == "amount_too_small" else None
                ),
            )
        )

    return CashbackHistoryResponse(
        user_id=user_id,
        period_from=period_from,
        period_to=period_to,
        items=items,
        refusals=refusals,
    )


# ---------------------------------------------------------------------------
# 4) GET /v1/mobile/cashback/balance/{user_id}
# ---------------------------------------------------------------------------
@router.get(
    "/cashback/balance/{user_id}",
    response_model=CashbackBalance,
)
async def cashback_balance(
    request: Request,
    user_id: uuid.UUID = Depends(require_own_user_id),
) -> CashbackBalance:
    state = request.app.state
    tz = ZoneInfo(state.settings.cashback_payout_timezone)
    today = datetime.now(tz).date()
    sql = text(
        f"""
        SELECT status::text         AS status,
               CASE WHEN status = 'PENDING'
                    THEN date_trunc('month', {_PAYOUT_COUNTS_FROM_SQL} AT TIME ZONE :tz)::date
               END                  AS month,
               SUM(COALESCE(paid_amount, cashback_amount)) AS amount,
               -- выплачено больше положенного: покупку вернули после выплаты
               SUM(COALESCE(paid_amount, cashback_amount) - cashback_amount) AS overpaid
          FROM cashback_accruals
         WHERE user_id = :uid
         GROUP BY 1, 2
        """
    )
    async with state.db_engine.connect() as conn:
        rows = (await conn.execute(sql, {"uid": user_id, "tz": tz.key})).fetchall()

    paid = debt = Decimal(0)
    upcoming: dict[date, Decimal] = {}
    for row in rows:
        if row.status == "PAID":
            paid, debt = row.amount, row.overpaid
            continue
        when = _payout_date(row.month, today)
        upcoming[when] = upcoming.get(when, Decimal(0)) + row.amount
    pending = sum(upcoming.values(), Decimal(0))
    # Долг удержит ближайший реестр выплат (campaign_manager, api/payouts.py).
    left = debt
    payouts = []
    for when in sorted(upcoming):
        held = min(left, upcoming[when])
        left -= held
        if upcoming[when] > held:
            payouts.append(UpcomingPayout(payout_date=when, amount=upcoming[when] - held))
    return CashbackBalance(
        user_id=user_id,
        pending_amount=pending,
        refund_debt=debt,
        upcoming_payouts=payouts,
        paid_amount=paid,
        available_amount=paid,
    )


# ---------------------------------------------------------------------------
# 5) GET /v1/mobile/notifications/{user_id}
# ---------------------------------------------------------------------------
# B52: in-app уведомления (InAppAdapter transaction_listener кладёт их в
# Redis-список ``in_app_queue:{user_id}``, новые слева, не больше 50) раньше
# не читал никто. Входящие — только офферы, на которые ещё можно ответить:
# строка recommendations своя, PENDING или SNOOZE, срок не истёк (ответ на
# остальные — 409/410), категория не скрыта (``_CATEGORY_HIDDEN_SQL``), кампанию
# ещё предлагают (``_STILL_OFFERED_SQL``). Без recommendation_id (событие старого
# recommendation_api) ответить нельзя — такие не показываются. Список не
# изменяется: прочитанное отличает клиент; ответ на оффер убирает его сам.
#
# Выплата кэшбэка в очередь не попадает: сообщение о ней собирается из журнала
# начислений при чтении. Поэтому оно не теряется со сбросом Redis, не приходит
# дважды и всегда равно тому, что выплачено. Видны выплаты текущего и прошлого
# месяца — по одной на месяц. Так же, из журнала, собирается сообщение о возврате
# покупки: почему кэшбэка стало меньше.
IN_APP_QUEUE_FMT = "in_app_queue:{user_id}"
IN_APP_QUEUE_READ = 50

_OPEN_OFFERS_SQL = text(
    f"""
    SELECT r.recommendation_id,
           r.expires_at,
           c.name          AS campaign_name,
           c.cashback_rate AS cashback_rate,
           c.max_cashback_per_purchase,
           c.max_cashback_per_month
      FROM recommendations r
      LEFT JOIN cashback_campaigns c ON c.campaign_id = r.campaign_id
     WHERE r.user_id = :uid
       AND r.recommendation_id = ANY(CAST(:ids AS uuid[]))
       AND r.response_status IN ('PENDING', 'SNOOZE')
       AND r.expires_at > now()
       AND NOT {_CATEGORY_HIDDEN_SQL}
       AND {_STILL_OFFERED_SQL}
    """
)


_PAYOUTS_SQL = text(
    """
    SELECT paid_at >= :this_month AS is_this_month,
           sum(COALESCE(paid_amount, cashback_amount)) AS amount,
           count(*)               AS purchases,
           max(paid_at)           AS delivered_at
      FROM cashback_accruals
     WHERE user_id = :uid
       AND status = 'PAID'
       AND paid_at >= :prev_month
     GROUP BY 1
    -- всё ушло в счёт возвращённых покупок: выплаты не было
    HAVING sum(COALESCE(paid_amount, cashback_amount)) > 0
    """
)
# Покупку могли вернуть и до начисления (возврат пришёл раньше): сообщение
# появляется вместе с уже уменьшенным начислением.
_REFUNDS_SQL = text(
    f"""
    SELECT a.transaction_id, a.mcc_code, a.transaction_amount, a.refunded_amount,
           a.refunded_cashback, a.cashback_amount,
           GREATEST(a.paid_amount - a.cashback_amount, 0) AS to_withhold,
           GREATEST(a.accrued_at, back.recorded_at)       AS delivered_at
      FROM cashback_accruals a
     CROSS JOIN LATERAL (
            SELECT max(p.recorded_at) AS recorded_at
              FROM purchase_refunds p
             WHERE p.transaction_id = a.transaction_id AND p.user_id = a.user_id
     ) back
     WHERE a.user_id = :uid
       AND a.refunded_cashback > 0
       AND GREATEST(a.accrued_at, back.recorded_at) >= :prev_month
     ORDER BY delivered_at DESC
     LIMIT {IN_APP_QUEUE_READ}
    """
)
_NEVER = datetime.min.replace(tzinfo=UTC)


def _payout_months(now: datetime, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """Начало текущего и прошлого месяца по календарю выплаты."""
    this_month = now.astimezone(tz).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return this_month, (this_month - timedelta(days=1)).replace(day=1)


def _inbox_entries(raw: list[str]) -> list[tuple[uuid.UUID, dict]]:
    """Разобранные записи очереди: новые первыми, по одной на оффер."""
    out: dict[uuid.UUID, dict] = {}
    for item in raw:
        try:
            entry = json.loads(item)
        except (TypeError, ValueError):
            continue
        rid = _uuid_or_none(entry.get("recommendation_id")) if isinstance(entry, dict) else None
        if rid is not None and rid not in out:
            out[rid] = entry
    return list(out.items())


def _parse_dt(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


@router.get(
    "/notifications/{user_id}",
    response_model=MobileNotificationsResponse,
)
async def notifications_inbox(
    request: Request,
    user_id: uuid.UUID = Depends(require_own_user_id),
) -> MobileNotificationsResponse:
    state = request.app.state
    settings = state.settings
    try:
        raw = await state.redis.lrange(
            IN_APP_QUEUE_FMT.format(user_id=user_id), 0, IN_APP_QUEUE_READ - 1
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("inbox_read_failed", error=_describe(exc))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="notifications are temporarily unavailable",
        )
    entries = _inbox_entries(list(raw or []))
    this_month, prev_month = _payout_months(
        datetime.now(UTC), ZoneInfo(settings.cashback_payout_timezone)
    )

    async with state.db_engine.connect() as conn:
        payouts = (
            await conn.execute(
                _PAYOUTS_SQL,
                {"uid": user_id, "this_month": this_month, "prev_month": prev_month},
            )
        ).fetchall()
        refunds = (
            await conn.execute(_REFUNDS_SQL, {"uid": user_id, "prev_month": prev_month})
        ).fetchall()
        rows = []
        if entries:
            rows = (
                await conn.execute(
                    _OPEN_OFFERS_SQL,
                    {"uid": user_id, "ids": [str(rid) for rid, _ in entries]},
                )
            ).fetchall()
    open_offers = {row.recommendation_id: row for row in rows}

    notifications: list[OfferNotification | PayoutNotification | RefundNotification] = [
        PayoutNotification(
            payout_month=f"{this_month if row.is_this_month else prev_month:%Y-%m}",
            amount=row.amount,
            purchases=row.purchases,
            delivered_at=row.delivered_at,
        )
        for row in payouts
    ]
    notifications += [
        RefundNotification(
            transaction_id=row.transaction_id,
            mcc_code=row.mcc_code,
            category_name=lookup(row.mcc_code).name,
            transaction_amount=row.transaction_amount,
            refunded_amount=row.refunded_amount,
            cancelled_cashback=row.refunded_cashback,
            cashback_amount=row.cashback_amount,
            to_withhold=row.to_withhold,
            delivered_at=row.delivered_at,
        )
        for row in refunds
    ]
    for rid, entry in entries:
        row = open_offers.get(rid)
        if row is None:
            continue
        mcc = str(entry.get("mcc_code") or "").strip()
        info = lookup(mcc)
        notifications.append(
            OfferNotification(
                recommendation_id=rid,
                mcc_code=mcc or "0000",
                category_name=info.name,
                category_icon_url=icon_url(settings.cdn_base_url, mcc),
                cashback_rate=_format_rate(row.cashback_rate),
                campaign_id=_uuid_or_none(entry.get("campaign_id")),
                campaign_name=row.campaign_name,
                **_caps(row._mapping),
                expires_at=row.expires_at,
                delivered_at=_parse_dt(entry.get("delivered_at")),
                deeplink=settings.deeplink_template.format(recommendation_id=str(rid)),
            )
        )
    # Новые первыми; офферы без времени доставки — в конце, в порядке очереди.
    notifications.sort(key=lambda n: n.delivered_at or _NEVER, reverse=True)
    return MobileNotificationsResponse(user_id=user_id, notifications=notifications)


# ---------------------------------------------------------------------------
# 6) /v1/mobile/categories/{user_id} — от каких категорий клиент отказался
# ---------------------------------------------------------------------------
# Источник правила R1 recommendation_api. Отказ касается только новых
# предложений: принятый оффер действует, покупка по нему оплачивается.
_EXCLUDED_CATEGORIES_SQL = text(
    "SELECT mcc_code FROM user_category_exclusions WHERE user_id = :uid"
)
_EXCLUDE_CATEGORY_SQL = text(
    """
    INSERT INTO user_category_exclusions (user_id, mcc_code)
    VALUES (:uid, :mcc)
    ON CONFLICT DO NOTHING
    """
)
_RETURN_CATEGORY_SQL = text(
    "DELETE FROM user_category_exclusions WHERE user_id = :uid AND mcc_code = :mcc"
)


@router.get(
    "/categories/{user_id}",
    response_model=CashbackCategoriesResponse,
)
async def cashback_categories(
    request: Request,
    user_id: uuid.UUID = Depends(require_own_user_id),
) -> CashbackCategoriesResponse:
    """Все категории, по которым бывают предложения, с отметкой об отказе."""
    state = request.app.state
    async with state.db_engine.connect() as conn:
        rows = (await conn.execute(_EXCLUDED_CATEGORIES_SQL, {"uid": user_id})).fetchall()
    excluded = {row.mcc_code for row in rows}
    return CashbackCategoriesResponse(
        user_id=user_id,
        categories=[
            CashbackCategory(
                mcc_code=mcc,
                category_name=info.name,
                category_icon_url=icon_url(state.settings.cdn_base_url, mcc),
                excluded=mcc in excluded,
            )
            for mcc, info in OFFERED_CATEGORIES.items()
        ],
    )


@router.put(
    "/categories/{user_id}/excluded/{mcc_code}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
)
async def exclude_category(
    request: Request,
    mcc_code: str = Path(pattern="^[0-9]{4}$"),
    user_id: uuid.UUID = Depends(require_own_user_id),
) -> None:
    """Больше не предлагать категорию. Повторный запрос ничего не меняет."""
    if mcc_code not in OFFERED_CATEGORIES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown category")
    try:
        async with request.app.state.db_engine.begin() as conn:
            await conn.execute(_EXCLUDE_CATEGORY_SQL, {"uid": user_id, "mcc": mcc_code})
    except IntegrityError as exc:
        # Внешний ключ: токен действителен, а такого клиента в БД нет.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="customer not found"
        ) from exc


@router.delete(
    "/categories/{user_id}/excluded/{mcc_code}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
)
async def return_category(
    request: Request,
    mcc_code: str = Path(pattern="^[0-9]{4}$"),
    user_id: uuid.UUID = Depends(require_own_user_id),
) -> None:
    """Снова предлагать категорию. Она не была исключена — тоже 204."""
    async with request.app.state.db_engine.begin() as conn:
        await conn.execute(_RETURN_CATEGORY_SQL, {"uid": user_id, "mcc": mcc_code})
