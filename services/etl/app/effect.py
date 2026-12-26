"""Эффект кампаний: сколько покупок добавил кэшбэк.

``control_share`` подходящих клиентов не получает предложений кампании (миграция
028). В группы клиенты попадают случайно, поэтому разница средних трат групп в
категориях кампании и есть действие предложений, а не привычек клиентов.

Сравниваются все клиенты сегментов кампании с согласием, а не только те, кто принял
предложение или хоть что-то купил: принявшие и без кэшбэка тратят больше. По той же
причине RFM-фильтр не учитывается: оценка клиента зависит от покупок, которые
кампания и меняет. Клиенты вне фильтра есть в обеих группах — они не сдвигают
разницу, только расширяют погрешность.

Период — от первого показанного предложения до конца кампании. Законченные кампании
пересчитываются ещё ``REFRESH_AFTER_END``: доходят опоздавшие покупки и возвраты.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from typing import Any, Optional

import structlog

from app.rfm_score import libpq_dsn

log = structlog.get_logger("etl.effect")

REFRESH_AFTER_END = timedelta(days=60)

CAMPAIGNS_SQL = """
WITH measured AS (
    SELECT c.campaign_id,
           (SELECT min(r.generated_at) FROM recommendations r
             WHERE r.campaign_id = c.campaign_id)          AS since,
           LEAST(c.end_date, c.active_until, %(now)s)      AS until
      FROM cashback_campaigns c
     WHERE c.control_share > 0
)
SELECT m.campaign_id::text, extract(epoch FROM m.since)::bigint,
       extract(epoch FROM m.until)::bigint, array_agg(btrim(cc.mcc_code))
  FROM measured m
  JOIN campaign_categories cc USING (campaign_id)
 WHERE m.until > m.since
   AND m.until > %(now)s - %(refresh)s
 GROUP BY m.campaign_id, m.since, m.until
"""

# Время — числом: DateTime без пояса ClickHouse показал бы в поясе сервера.
SPEND_SQL = """
SELECT user_id, sum(amount)
  FROM purchases_net
 WHERE mcc_code IN %(mccs)s
   AND transaction_date >= toDateTime(%(since)s)
   AND transaction_date < toDateTime(%(until)s)
   AND amount > 0
 GROUP BY user_id
"""

# extra_margin — половина 95 % интервала разности средних, на всю группу.
MEASURE_SQL = """
WITH clients AS (
    SELECT in_campaign_control(c.campaign_id, u.user_id, c.control_share) AS control,
           COALESCE(s.amount, 0)::float8 AS amount
      FROM cashback_campaigns c
      JOIN users u
        ON COALESCE(cardinality(c.target_segment_ids), 0) = 0
           OR u.segment_id = ANY (c.target_segment_ids)
      LEFT JOIN campaign_spend s USING (user_id)
     WHERE c.campaign_id = %(campaign_id)s
       AND (SELECT uc.status
              FROM user_consents uc
             WHERE uc.user_id = u.user_id
               AND uc.consent_type = 'personalised_cashback'
             ORDER BY uc.created_at DESC, uc.consent_id DESC
             LIMIT 1) = 'GRANTED'
), sides AS (
    SELECT control, count(*) AS clients, count(*) FILTER (WHERE amount > 0) AS buyers,
           avg(amount) AS mean, var_samp(amount) / count(*) AS mean_var
      FROM clients
     GROUP BY control
)
INSERT INTO campaign_effects AS e (
       campaign_id, since, until, offered_clients, offered_buyers, offered_avg,
       control_clients, control_buyers, control_avg, extra_amount, extra_margin, cashback)
SELECT c.campaign_id, to_timestamp(%(since)s), to_timestamp(%(until)s),
       o.clients, o.buyers, o.mean, k.clients, k.buyers, k.mean,
       o.clients * (o.mean - k.mean),
       1.96 * o.clients * sqrt(o.mean_var + k.mean_var),
       c.budget_spent
  FROM cashback_campaigns c
  JOIN sides o ON NOT o.control AND o.clients > 1
  JOIN sides k ON k.control AND k.clients > 1
 WHERE c.campaign_id = %(campaign_id)s
ON CONFLICT (campaign_id) DO UPDATE SET
       since = EXCLUDED.since, until = EXCLUDED.until,
       offered_clients = EXCLUDED.offered_clients, offered_buyers = EXCLUDED.offered_buyers,
       offered_avg = EXCLUDED.offered_avg,
       control_clients = EXCLUDED.control_clients, control_buyers = EXCLUDED.control_buyers,
       control_avg = EXCLUDED.control_avg,
       extra_amount = EXCLUDED.extra_amount, extra_margin = EXCLUDED.extra_margin,
       cashback = EXCLUDED.cashback, computed_at = now()
"""


def measure(ch: Any, postgres_dsn: str, *, now: Optional[datetime] = None) -> int:
    """Пересчитывает ``campaign_effects``; возвращает число измеренных кампаний."""
    import psycopg2

    measured = 0
    conn = psycopg2.connect(libpq_dsn(postgres_dsn), connect_timeout=10)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                CAMPAIGNS_SQL, {"now": now or datetime.now(UTC), "refresh": REFRESH_AFTER_END}
            )
            campaigns = cur.fetchall()
            cur.execute(
                "CREATE TEMP TABLE campaign_spend (user_id uuid PRIMARY KEY, amount numeric) "
                "ON COMMIT DROP"
            )
            for campaign_id, since, until, mccs in campaigns:
                # Формат выгрузки ClickHouse — тот же, что читает COPY.
                spend = ch.raw_query(
                    SPEND_SQL,
                    parameters={"mccs": tuple(mccs), "since": since, "until": until},
                    fmt="TabSeparated",
                )
                cur.execute("TRUNCATE campaign_spend")
                cur.copy_expert("COPY campaign_spend FROM STDIN", io.BytesIO(spend))
                cur.execute("ANALYZE campaign_spend")
                cur.execute(
                    MEASURE_SQL, {"campaign_id": campaign_id, "since": since, "until": until}
                )
                measured += cur.rowcount
    finally:
        conn.close()
    log.info("campaign_effects_measured", campaigns=len(campaigns), measured=measured)
    return measured
