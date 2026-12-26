"""Ночная сверка: покупки, по которым положен кэшбэк, а начисления нет.

transaction_listener узнаёт об оффере по ключу Redis. Потерянный ключ (сброс
Redis) или потерянное сообщение — и клиент молча остаётся без кэшбэка. Сверка
сопоставляет покупки из ClickHouse с принятыми неоплаченными офферами и пишет
находки в ``unpaid_purchases`` (миграция 013). Сама она ничего не платит.

Находка — покупка, которую ``AccrualEngine`` оплатил бы, обработай он её сейчас:

* оффер — принятый и действовавший в момент покупки, последний по времени
  принятия (как ``AccrualEngine.find_offer``); ни он, ни покупка не оплачены;
* кампания положена клиенту на момент покупки (``eligible_campaigns``),
  ``purchase_cashback`` > 0, дневной лимит и остаток бюджета позволяют;
* покупку не вернули целиком; за возвращённую частично положена часть кэшбэка;
* на оффер — одна находка, самая ранняя такая покупка.

Сегмент, согласие, RFM, статус кампании и бюджет известны только нынешние.
Поэтому находка — повод разобраться, а не долг: кампания, которая в момент
покупки стояла на паузе, а потом возобновлена, тоже попадёт сюда. И наоборот:
если выбран бюджет кампании или её дневной лимит на день покупки, находки не
будет — платить не из чего. Разобранную находку закрывают ``dismissed_at`` +
``dismiss_reason``; оплаченная уходит из ``unpaid_purchases_open`` сама.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import islice
from typing import Any, Optional

import structlog

from app.rfm_score import libpq_dsn

log = structlog.get_logger("etl.reconcile")

PAIRS_PER_QUERY = 1000  # текст запроса ClickHouse — до 256 КиБ (max_query_size)
PURCHASES_PER_INSERT = 1000

# Клиент × категория принятых неоплаченных офферов, действовавших в окне сверки.
PAIRS_SQL = """
SELECT DISTINCT r.user_id::text, r.mcc_code::text
  FROM recommendations r
 WHERE r.response_status = 'ACCEPTED'
   AND r.expires_at > %(since)s
   AND r.responded_at < %(until)s
   AND NOT EXISTS (SELECT 1 FROM cashback_accruals a
                    WHERE a.recommendation_id = r.recommendation_id)
"""

# Время — числом: DateTime без пояса ClickHouse показал бы в поясе сервера.
PURCHASES_SQL = """
SELECT transaction_id, toString(user_id), toString(mcc_code), toString(amount),
       toUnixTimestamp(transaction_date)
  FROM transactions_raw
 WHERE (user_id, mcc_code) IN %(pairs)s
   AND transaction_date >= toDateTime(%(since)s)
   AND transaction_date < toDateTime(%(until)s)
"""

# Правила — те же функции и условия, что у AccrualEngine.accrue.
FINDINGS_SQL = """
WITH candidate AS (
    SELECT p.transaction_id, o.recommendation_id, p.amount, p.transaction_at,
           round(purchase_cashback(e.campaign_id, p.user_id, p.mcc_code, p.amount,
                                   p.transaction_at)
                 * (p.amount - back.refunded) / p.amount, 2) AS cashback,
           e.budget_total - e.budget_spent AS remaining,
           e.daily_limit - e.spent_today   AS remaining_today
      FROM (VALUES %s) AS p(transaction_id, user_id, mcc_code, amount, transaction_at)
     CROSS JOIN LATERAL (
            SELECT COALESCE(sum(f.amount), 0) AS refunded
              FROM purchase_refunds f
             WHERE f.transaction_id = p.transaction_id AND f.user_id = p.user_id
     ) back
     CROSS JOIN LATERAL (
            SELECT r.recommendation_id, r.campaign_id
              FROM recommendations r
             WHERE r.user_id = p.user_id
               AND r.mcc_code = p.mcc_code::bpchar
               AND r.response_status = 'ACCEPTED'
               AND date_trunc('second', r.responded_at) <= p.transaction_at
               AND r.expires_at > p.transaction_at
             ORDER BY r.responded_at DESC, r.recommendation_id DESC
             LIMIT 1
     ) o
     CROSS JOIN LATERAL eligible_campaigns(
            p.user_id, p.mcc_code, p.amount, p.transaction_at) e
     WHERE e.campaign_id = o.campaign_id
       AND p.amount > back.refunded
       AND NOT EXISTS (SELECT 1 FROM cashback_accruals a
                        WHERE a.recommendation_id = o.recommendation_id
                           OR a.transaction_id = p.transaction_id)
       -- разобрана раньше: оффер может закрыть следующая покупка
       AND NOT EXISTS (SELECT 1 FROM unpaid_purchases u
                        WHERE u.transaction_id = p.transaction_id)
)
INSERT INTO unpaid_purchases (
       transaction_id, recommendation_id, amount, cashback, transaction_at)
SELECT DISTINCT ON (recommendation_id)
       transaction_id, recommendation_id, amount, cashback, transaction_at
  FROM candidate
 WHERE cashback > 0
   AND cashback <= remaining
   AND (remaining_today IS NULL OR cashback <= remaining_today)
 ORDER BY recommendation_id, transaction_at, transaction_id
ON CONFLICT DO NOTHING
RETURNING transaction_id, recommendation_id::text, cashback
"""
_PURCHASE_TEMPLATE = "(%s::text, %s::uuid, %s::text, %s::numeric, to_timestamp(%s))"


def find_unpaid_purchases(
    ch: Any,
    postgres_dsn: str,
    *,
    lookback: timedelta,
    settle: timedelta,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Записывает новые находки; возвращает сводку (JSON — для XCom).

    ``settle`` — сколько ждать transaction_listener: покупка моложе может быть
    ещё не обработана. ``lookback`` — насколько давние покупки проверять."""
    import psycopg2
    from psycopg2.extras import execute_values

    now = now or datetime.now(UTC)
    since, until = now - lookback, now - settle
    window = {"since": int(since.timestamp()), "until": int(until.timestamp())}
    checked, found = 0, []
    conn = psycopg2.connect(libpq_dsn(postgres_dsn))
    try:
        # Одна транзакция: упавшая сверка не оставит половину находок.
        with conn, conn.cursor() as cur:
            cur.execute(PAIRS_SQL, {"since": since, "until": until})
            pairs = cur.fetchall()
            rest = iter(pairs)
            while chunk := tuple(islice(rest, PAIRS_PER_QUERY)):
                rows = ch.query(PURCHASES_SQL, parameters={"pairs": chunk, **window}).result_rows
                checked += len(rows)
                # По времени: первая находка по офферу — самая ранняя покупка,
                # даже если его покупки попали в разные порции.
                rows = sorted(rows, key=lambda row: (row[4], row[0]))
                if rows:
                    found += execute_values(
                        cur,
                        FINDINGS_SQL,
                        rows,
                        template=_PURCHASE_TEMPLATE,
                        page_size=PURCHASES_PER_INSERT,
                        fetch=True,
                    )
            cur.execute("SELECT count(*) FROM unpaid_purchases_open")
            still_open = cur.fetchone()[0]
    finally:
        conn.close()

    summary = {
        "pairs": len(pairs),
        "purchases_checked": checked,
        "found": len(found),
        "cashback": str(sum((row[2] for row in found), Decimal("0"))),
        "open": still_open,
    }
    for transaction_id, recommendation_id, cashback in found:
        log.warning(
            "unpaid_purchase",
            transaction_id=transaction_id,
            recommendation_id=recommendation_id,
            cashback=str(cashback),
        )
    log.info("reconcile_done", **summary)
    return summary
