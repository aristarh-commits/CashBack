#!/usr/bin/env python3
"""scripts/seed_demo_data.py

Однократный демо-сидер: наполняет Postgres + ClickHouse + Redis
реалистичными данными, как будто продукт уже работает.

Зачем: для презентации / Adminer / скриншотов UI — чтобы все таблицы
показывали осмысленные числа без необходимости поднимать Kafka,
гонять симулятор транзакций и ждать Airflow DAG.

Не зависит ни от одного из микросервисов — пишет прямо в три
хранилища, используя те же SQL-определения, что и боевой код:
* RFM_QUERY (Listing 3.6, services/etl/app/feature_eng.py)
* Топ-50 MCC + их веса (services/tx_simulator/app/simulator.py)
* offerable_campaigns, payable_campaigns и calculate_cashback (db_migrations) —
  кому предлагать кампанию, платить ли за покупку и сколько (категория, её
  минимум, rate_tiers)

Деньги в демо-данных — те же, что заплатил бы боевой путь (этап C):
* ``users.rfm_score`` демо-пользователей — RFM-квинтиль 1…5 по признакам
  user_rfm_features (шаг 4b);
* рекомендации — только в кампании, которые offerable_campaigns отдаёт
  клиенту сейчас (сегмент, последнее согласие, RFM, окно дат, бюджет без запаса);
* начисление — только по ACCEPTED-рекомендации (``recommendation_id``, не
  больше одного на оффер), покупка — после принятия и до истечения оффера,
  по правилам движка начислений: payable_campaigns в момент покупки,
  calculate_cashback, дневной лимит и остаток бюджета без частичных выплат;
  ``budget_spent`` растёт ровно на сумму начислений.

Повторный запуск ничего не дублирует:
* демо-кампании ищутся по имени в любом статусе (ACTIVE, PAUSED,
  COMPLETED, DRAFT) и создаются только недостающие. Статусы уже
  существующих сидер не меняет (паузу ставит админ или авто-пауза,
  COMPLETED в FSM campaign_manager терминален), поэтому рекомендации и
  начисления привязываются только к ACTIVE демо-кампаниям;
* пользователи — только demo_00000000…demo_{N-1}: недостающие создаются,
  существующие переиспользуются, демо-пользователю без строки согласия
  ставится согласие personalised_cashback (отозванное не перезаписывается).
  Чужие пользователи (mobile_api, e2e) и чужие кампании в демо-данные не
  попадают;
* транзакции и рекомендации досеваются только тем демо-пользователям,
  у которых их ещё нет.
Упавший шаг не останавливает независимые шаги: его трейсбек печатается
в stderr, одна строка причины попадает в итоговую сводку, exit-code — 1.

Демо-логины админ-панели (m.sokolova@bank.ru — MARKETER, d.ivanov@bank.ru —
ANALYST, e.morozova@bank.ru — SUPPORT) получают пароль ``DEMO_USERS_PASSWORD``
из окружения или ``.env`` (``make env``); без него — случайный, он печатается в
сводке шага 2b.
Существующие логины не трогаются, кроме тех, у кого остался публичный пароль
старого сидера (marketer / analyst): он заменяется.

Запуск с хоста:

    pip install psycopg2-binary redis
    python3 scripts/seed_demo_data.py --users 1000 --tx-per-user 80
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import random
import secrets
import sys
import time
import traceback
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, NamedTuple

# ---------------------------------------------------------------------------
# Настройки по умолчанию (для локального docker-compose стека)
# ---------------------------------------------------------------------------
DEFAULT_PG_DSN = os.getenv("DEMO_PG_DSN", "postgresql://cashback:cashback@localhost:5432/cashback")
DEFAULT_CH_URL = os.getenv("DEMO_CH_URL", "http://localhost:8123")
DEFAULT_CH_USER = os.getenv("DEMO_CH_USER", "cashback")
DEFAULT_CH_PASS = os.getenv("DEMO_CH_PASS", "cashback")
DEFAULT_CH_DB = os.getenv("DEMO_CH_DB", "cashback")
DEFAULT_REDIS_URL = os.getenv("DEMO_REDIS_URL", "redis://localhost:6379/0")


# ---------------------------------------------------------------------------
# Топ-50 MCC (синхронизировано с services/etl/app/feature_eng.py и
# infrastructure/clickhouse/migrations/002_create_user_rfm_features.sql)
# ---------------------------------------------------------------------------
TOP50_MCC: list[str] = [
    "5411",
    "5812",
    "5814",
    "5541",
    "5499",
    "5912",
    "5311",
    "5651",
    "5732",
    "5942",
    "5921",
    "5462",
    "4111",
    "4121",
    "4131",
    "4814",
    "4829",
    "4900",
    "7832",
    "7011",
    "7299",
    "7211",
    "7230",
    "7538",
    "7995",
    "8011",
    "8021",
    "8062",
    "8099",
    "8211",
    "8398",
    "8999",
    "5993",
    "5995",
    "5970",
    "5945",
    "5947",
    "5946",
    "5641",
    "5611",
    "5621",
    "5712",
    "5722",
    "5933",
    "5200",
    "5599",
    "5331",
    "5300",
    "4511",
    "5691",
]

# Веса как в TX simulator (Listing 1) — топ-4 явно прописаны, остальное равномерно.
MCC_WEIGHT_OVERRIDES = {"5411": 0.25, "5812": 0.15, "5541": 0.10, "5912": 0.08}
_REST_WEIGHT = (1.0 - sum(MCC_WEIGHT_OVERRIDES.values())) / (
    len(TOP50_MCC) - len(MCC_WEIGHT_OVERRIDES)
)
MCC_WEIGHTS = [MCC_WEIGHT_OVERRIDES.get(m, _REST_WEIGHT) for m in TOP50_MCC]

# Лог-нормальные параметры (μ, σ) для суммы по основным MCC.
MCC_AMOUNT_PARAMS = {
    "5411": (6.68, 0.60),  # exp(6.68)≈800₽   средний чек продукты
    "5812": (7.31, 0.70),  # рестораны
    "5814": (6.21, 0.60),  # фастфуд
    "5541": (7.82, 0.40),  # АЗС — крупный чек
    "5912": (5.99, 0.60),  # аптеки
    "5732": (8.99, 1.00),  # электроника — большой разброс
    "4111": (4.09, 0.60),  # транспорт — мелкий чек
    "4121": (5.99, 0.70),  # такси
    "7011": (8.52, 0.90),  # отели — крупный чек
    "5942": (6.68, 0.70),  # книги
}
_DEFAULT_AMOUNT_PARAMS = (6.91, 0.70)  # ≈1000₽


# Демо-кампании покрывают 7 популярных MCC.
DEMO_CAMPAIGNS: list[dict[str, Any]] = [
    {
        "mcc": "5411",
        "name": "Кэшбэк на продукты",
        "rate": 5.0,
        "budget": 1_500_000,
        "min_tx": 300,
        "tiers": [
            {"min_amount": 0, "max_amount": 5000, "rate": 5.0},
            {"min_amount": 5000, "max_amount": 20000, "rate": 7.0},
            {"min_amount": 20000, "max_amount": None, "rate": 10.0},
        ],
    },
    {
        "mcc": "5812",
        "name": "Рестораны выходного дня",
        "rate": 7.0,
        "budget": 800_000,
        "min_tx": 500,
        "tiers": None,
    },
    {
        "mcc": "5541",
        "name": "АЗС на лето",
        "rate": 3.0,
        "budget": 1_200_000,
        "min_tx": 1000,
        "tiers": None,
    },
    {
        "mcc": "5912",
        "name": "Аптеки и здоровье",
        "rate": 6.0,
        "budget": 500_000,
        "min_tx": 200,
        "tiers": None,
    },
    {
        "mcc": "5732",
        "name": "Электроника — Black Friday",
        "rate": 4.0,
        "budget": 2_000_000,
        "min_tx": 3000,
        "tiers": [
            {"min_amount": 0, "max_amount": 10000, "rate": 4.0},
            {"min_amount": 10000, "max_amount": 50000, "rate": 6.0},
            {"min_amount": 50000, "max_amount": None, "rate": 8.0},
        ],
    },
    {
        "mcc": "4111",
        "name": "Транспорт каждый день",
        "rate": 2.5,
        "budget": 300_000,
        "min_tx": 30,
        "tiers": None,
    },
    {
        "mcc": "7011",
        "name": "Отели — отпуск",
        "rate": 8.0,
        "budget": 900_000,
        "min_tx": 2000,
        "tiers": None,
    },
]

# Сегменты с базовым accept_rate (5%–15% как в seed_recommendations.py).
ACCEPT_RATE_BY_SEGMENT = {
    1: 0.05,
    2: 0.06,
    3: 0.07,
    4: 0.08,
    5: 0.10,
    6: 0.10,
    7: 0.11,
    8: 0.13,
    9: 0.14,
    10: 0.15,
}

# Насколько охотнее берут кэшбэк в категории: повседневные покупки против
# редких. Ровная доля принятых (в среднем по кампаниям она прежняя) не оставляла
# модели, чему учиться: CV AUC гулял вокруг порога 0,5, и на части запусков
# обучение на демо-данных отвергало свою же модель.
ACCEPT_FACTOR_BY_MCC = {
    "5411": 2.7,
    "5812": 2.0,
    "5541": 1.3,
    "5912": 0.6,
    "4111": 0.2,
    "5732": 0.1,
    "7011": 0.1,
}

CHANNELS = ["ONLINE", "POS", "ATM", "MOBILE"]


# ---------------------------------------------------------------------------
# Logging helpers
# ---------------------------------------------------------------------------
def log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"\033[1;36m[{ts}]\033[0m {msg}", flush=True)


def err(msg: str) -> None:
    print(f"\033[1;31m!!\033[0m {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# ClickHouse HTTP helper
# ---------------------------------------------------------------------------
def ch_exec(
    url: str, user: str, password: str, db: str, sql: str, data: bytes | None = None
) -> str:
    """Run a query against the ClickHouse HTTP endpoint."""
    full_url = f"{url}/?database={db}"
    req = urllib.request.Request(
        full_url,
        data=(data if data is not None else sql.encode("utf-8")),
        method="POST",
        headers={
            "X-ClickHouse-User": user,
            "X-ClickHouse-Key": password,
            "Content-Type": "text/plain",
        },
    )
    if data is not None:
        req.add_header("X-ClickHouse-Query", sql)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        err(f"ClickHouse error: {e.read().decode('utf-8', errors='replace')}")
        raise


# ---------------------------------------------------------------------------
# 1. Кампании (в Postgres)
# ---------------------------------------------------------------------------
DEMO_CAMPAIGN_NAMES: list[str] = [camp["name"] for camp in DEMO_CAMPAIGNS]


class DemoCampaigns(NamedTuple):
    # (campaign_id, mcc, cashback_rate) ACTIVE демо-кампаний — только к ним
    # сидер привязывает рекомендации и начисления.
    active: list[tuple[str, str, float]]
    created: int  # создано этим запуском
    by_status: dict[str, int]  # все демо-кампании (по имени) по статусам
    active_in_db: int  # все ACTIVE-кампании в БД, включая не демо

    def summary(self) -> str:
        statuses = [f"ACTIVE {self.by_status.get('ACTIVE', 0)}"] + [
            f"{status} {n}" for status, n in self.by_status.items() if status != "ACTIVE"
        ]
        return (
            f"{sum(self.by_status.values())} демо-кампаний "
            f"(создано {self.created}; {', '.join(statuses)}), "
            f"ACTIVE-кампаний в БД всего {self.active_in_db}"
        )


def ensure_campaigns(cur, rng: random.Random) -> DemoCampaigns:
    """Находит демо-кампании по имени в любом статусе, создаёт недостающие.

    Статусы существующих не меняются: PAUSED ставит админ или авто-пауза
    планировщика, COMPLETED (после end_date) в FSM campaign_manager
    терминален. Поэтому повторный запуск после паузы/завершения кампании
    не создаёт её второй раз, а в рекомендации идут только ACTIVE.
    Чужие кампании (созданные в админке) сидер не трогает.
    """
    cur.execute(
        "SELECT DISTINCT name FROM cashback_campaigns WHERE name = ANY(%s)", (DEMO_CAMPAIGN_NAMES,)
    )
    present = {name for (name,) in cur.fetchall()}
    missing = [camp for camp in DEMO_CAMPAIGNS if camp["name"] not in present]
    if missing:
        log(f"  + создаю {len(missing)} из {len(DEMO_CAMPAIGNS)} демо-кампаний")
    else:
        log(f"  - все {len(DEMO_CAMPAIGNS)} демо-кампаний уже есть, переиспользую")

    now = datetime.now(UTC)
    for camp in missing:
        campaign_id = str(uuid.uuid4())
        cur.execute(
            """
            INSERT INTO cashback_campaigns (
                campaign_id, name, target_segment_ids, cashback_rate,
                min_transaction_amount, budget_total, budget_spent,
                status, start_date, end_date, allowed_channels,
                require_existing_behavior, rate_tiers, control_share,
                max_cashback_per_purchase
            ) VALUES (
                %s, %s, %s, %s, %s, %s, 0, 'ACTIVE', %s, %s, %s, false, %s, 0.10, 2000
            )
            """,
            (
                campaign_id,
                camp["name"],
                rng.sample(range(1, 11), 6),
                camp["rate"],
                camp["min_tx"],
                camp["budget"],
                now - timedelta(days=30),
                now + timedelta(days=60),
                ["ONLINE", "POS", "MOBILE"],
                json.dumps(camp["tiers"]) if camp["tiers"] else None,
            ),
        )
        cur.execute(
            "INSERT INTO campaign_categories (campaign_id, mcc_code, min_transaction_amount) "
            "VALUES (%s, %s, %s)",
            (campaign_id, camp["mcc"], camp["min_tx"]),
        )

    # Перечитываем из БД: ставку и MCC существующей кампании могли поменять
    # в админке. Порядок стабильный — тот же seed даёт те же рекомендации.
    cur.execute(
        """
        SELECT c.campaign_id::text, cc.mcc_code, c.cashback_rate
          FROM cashback_campaigns c
          JOIN campaign_categories cc USING (campaign_id)
         WHERE c.name = ANY(%s) AND c.status = 'ACTIVE'
         ORDER BY array_position(%s::text[], c.name::text), c.campaign_id, cc.mcc_code
    """,
        (DEMO_CAMPAIGN_NAMES, DEMO_CAMPAIGN_NAMES),
    )
    active = [(cid, mcc.strip(), float(rate)) for cid, mcc, rate in cur.fetchall()]
    # Порядок enum campaign_status: DRAFT, ACTIVE, PAUSED, COMPLETED.
    cur.execute(
        "SELECT c.status::text, count(*) FROM cashback_campaigns c "
        "WHERE c.name = ANY(%s) GROUP BY c.status ORDER BY c.status",
        (DEMO_CAMPAIGN_NAMES,),
    )
    by_status = {status: int(n) for status, n in cur.fetchall()}
    cur.execute("SELECT count(*) FROM cashback_campaigns WHERE status = 'ACTIVE'")
    active_in_db = int(cur.fetchone()[0])
    if not active:
        err(
            "  нет ни одной ACTIVE демо-кампании: рекомендации новым "
            "пользователям привязать не к чему (шаг 6/7)"
        )
    return DemoCampaigns(active, len(missing), by_status, active_in_db)


# ---------------------------------------------------------------------------
# 2. Пользователи + согласия (в Postgres)
# ---------------------------------------------------------------------------
CONSENT_TYPE = "personalised_cashback"


def ensure_users(
    cur,
    count: int,
    rng: random.Random,
) -> tuple[list[tuple[str, int]], int, int]:
    """Демо-пользователи demo_00000000…demo_{count-1} и их согласия.

    В демо-данные идут только demo_*: пользователи mobile_api / e2e без
    согласия на персонализацию не получают ни транзакций, ни рекомендаций
    (eligible_campaigns требует последнего GRANTED-согласия). Недостающие
    demo_* создаются; согласие ставится каждому выбранному демо-пользователю без
    строки согласия этого типа — в том числе созданному раньше, а
    отозванное (REVOKED) не перезаписывается.

    Возвращает ([(user_id, segment_id), ...], добавлено пользователей,
    добавлено согласий).
    """
    from psycopg2.extras import execute_values

    external_ids = [f"demo_{i:08d}" for i in range(count)]
    rows_users = [(str(uuid.uuid4()), ext, rng.randint(1, 10)) for ext in external_ids]
    # demo_* от прошлого запуска уже есть — ON CONFLICT их пропускает, а
    # сгенерированные для них user_id в users не попадают (FK), поэтому
    # и согласия, и список пользователей дальше берутся из БД.
    inserted = execute_values(
        cur,
        "INSERT INTO users (user_id, external_id, segment_id) VALUES %s "
        "ON CONFLICT (external_id) DO NOTHING RETURNING user_id::text",
        rows_users,
        page_size=1000,
        fetch=True,
    )
    log(f"  + добавлено {len(inserted)} из {count} демо-пользователей")

    # Согласие на персонализацию (eligible_campaigns, миграция 009).
    cur.execute(
        "SELECT u.user_id::text FROM users u "
        "WHERE u.external_id = ANY(%s) AND NOT EXISTS ("
        "  SELECT 1 FROM user_consents c "
        "   WHERE c.user_id = u.user_id AND c.consent_type = %s) "
        "ORDER BY u.external_id",
        (external_ids, CONSENT_TYPE),
    )
    need_consent = [uid for (uid,) in cur.fetchall()]
    rows_consents = [
        (
            str(uuid.uuid4()),
            user_id,
            CONSENT_TYPE,
            "GRANTED",
            "v1.0",
            datetime.now(UTC) - timedelta(days=rng.randint(30, 365)),
        )
        for user_id in need_consent
    ]
    execute_values(
        cur,
        "INSERT INTO user_consents (consent_id, user_id, consent_type, status, "
        "document_version, created_at) VALUES %s",
        rows_consents,
        page_size=1000,
    )

    cur.execute(
        "SELECT user_id::text, COALESCE(segment_id, 5) FROM users "
        "WHERE external_id = ANY(%s) ORDER BY external_id",
        (external_ids,),
    )
    users = [(uid, int(seg)) for uid, seg in cur.fetchall()]
    return users, len(inserted), len(need_consent)


# ---------------------------------------------------------------------------
# 3. Транзакции (в ClickHouse) — большой объём, грузим VALUES-блоками
# ---------------------------------------------------------------------------
def _sample_mcc(rng: random.Random) -> str:
    return rng.choices(TOP50_MCC, weights=MCC_WEIGHTS, k=1)[0]


def _sample_amount(mcc: str, rng: random.Random) -> Decimal:
    import math

    mu, sigma = MCC_AMOUNT_PARAMS.get(mcc, _DEFAULT_AMOUNT_PARAMS)
    # log-normal sampling без numpy
    z = rng.gauss(0, 1)
    val = math.exp(mu + sigma * z)
    val = max(val, 1.0)
    return Decimal(f"{val:.2f}")


def seed_transactions(
    ch_url: str,
    ch_user: str,
    ch_pass: str,
    ch_db: str,
    users: list[tuple[str, int]],
    tx_per_user: int,
    rng: random.Random,
) -> tuple[int, int]:
    """Заливает синтетические транзакции в ClickHouse через bulk VALUES INSERT.

    MergeTree не дедуплицирует строки, поэтому повторный запуск пропускает
    пользователей, у которых демо-транзакции уже есть, и продолжает
    нумерацию transaction_id. Возвращает (залито строк, пропущено юзеров).
    """
    existing = ch_exec(
        ch_url,
        ch_user,
        ch_pass,
        ch_db,
        "SELECT toString(user_id), count() FROM transactions_raw "
        "WHERE startsWith(transaction_id, 'tx-demo-') "
        "GROUP BY user_id FORMAT TSV",
    )
    seeded: set[str] = set()
    tx_idx = 0
    for line in existing.splitlines():
        uid, n = line.split("\t")
        seeded.add(uid)
        tx_idx += int(n)
    todo = [(uid, seg) for uid, seg in users if uid not in seeded]
    skipped = len(users) - len(todo)
    if skipped:
        log(f"  - у {skipped} пользователей демо-транзакции уже есть, пропускаю их")

    n_total = len(todo) * tx_per_user
    log(f"  + готовлю {n_total} строк транзакций для transactions_raw...")

    base_date = datetime.now(UTC) - timedelta(days=90)
    span_seconds = 90 * 86400

    chunk_size = 20_000
    chunk: list[str] = []
    written = 0

    def flush(rows: list[str]) -> None:
        nonlocal written
        if not rows:
            return
        sql = (
            "INSERT INTO transactions_raw "
            "(transaction_id, user_id, transaction_date, amount, currency, "
            "mcc_code, merchant_id, merchant_name, channel, city, country, "
            "inserted_at) VALUES " + ",".join(rows)
        )
        ch_exec(ch_url, ch_user, ch_pass, ch_db, sql)
        written += len(rows)
        log(f"    ... залил {written}/{n_total}")

    for user_id, _seg in todo:
        offsets = sorted(rng.uniform(0, span_seconds) for _ in range(tx_per_user))
        for off in offsets:
            ts = (base_date + timedelta(seconds=off)).strftime("%Y-%m-%d %H:%M:%S")
            mcc = _sample_mcc(rng)
            amount = _sample_amount(mcc, rng)
            channel = rng.choice(CHANNELS)
            chunk.append(
                f"('tx-demo-{tx_idx:09d}','{user_id}','{ts}',{amount},'RUB',"
                f"'{mcc}','m-{tx_idx % 100}','M{tx_idx % 100}',"
                f"'{channel}','Moscow','RU',now())"
            )
            tx_idx += 1
            if len(chunk) >= chunk_size:
                flush(chunk)
                chunk = []
    flush(chunk)
    return written, skipped


# ---------------------------------------------------------------------------
# 4. user_rfm_features = INSERT INTO ... SELECT RFM_QUERY (на стороне CH)
# ---------------------------------------------------------------------------
def _build_rfm_query() -> str:
    """Та же RFM_QUERY что в services/etl/app/feature_eng.py."""
    freq_cols = ",\n    ".join(f"countIf(mcc_code = '{m}') AS freq_{m}" for m in TOP50_MCC)
    amt_cols = ",\n    ".join(f"sumIf(amount, mcc_code = '{m}') AS amt_{m}" for m in TOP50_MCC)
    return f"""
SELECT
    user_id,
    now()                                                               AS computed_at,
    toUInt32(dateDiff('day', max(transaction_date), now()))              AS recency_days,
    toUInt32(count())                                                    AS frequency_total,
    sum(amount)                                                          AS monetary_total,
    avg(amount)                                                          AS avg_ticket,
    toFloat32(avg(toDayOfWeek(transaction_date) >= 6))                   AS weekend_ratio,
    toFloat32(avg(toHour(transaction_date) BETWEEN 18 AND 21))           AS evening_ratio,
    toUInt16(uniq(mcc_code))                                             AS distinct_mcc_count,
    {freq_cols},
    {amt_cols},
    toUInt16(dateDiff('month', min(transaction_date), now()))            AS tenure_months
FROM purchases_net
WHERE transaction_date >= now() - INTERVAL 90 DAY
  AND amount > 0
GROUP BY user_id
""".strip()


def sync_consents(cur, ch_url: str, ch_user: str, ch_pass: str, ch_db: str) -> int:
    """Клиенты с согласием: Postgres → ClickHouse, как в ETL (personal_data.py).

    Без этого списка ``purchases_net`` пуст: в расчёты идут только они."""
    ch = (ch_url, ch_user, ch_pass, ch_db)
    sync_id = int(ch_exec(*ch, "SELECT max(sync_id) + 1 FROM consented_users"))
    cur.execute("SELECT user_id::text FROM consented_users")
    users = [uid for (uid,) in cur.fetchall()]
    for i in range(0, len(users), 10_000):
        rows = ",".join(f"('{uid}',{sync_id})" for uid in users[i : i + 10_000])
        ch_exec(*ch, f"INSERT INTO consented_users (user_id, sync_id) VALUES {rows}")
    ch_exec(
        *ch,
        f"ALTER TABLE consented_users DELETE WHERE sync_id < {sync_id} SETTINGS mutations_sync = 1",
    )
    return len(users)


def compute_rfm(ch_url: str, ch_user: str, ch_pass: str, ch_db: str) -> int:
    """Удаляет старые данные и пересчитывает user_rfm_features."""
    log("  - очищаю старые признаки в user_rfm_features")
    # TRUNCATE синхронный, в отличие от мутации ALTER ... DELETE: старые
    # строки не доживут до INSERT и не попадут в count() ниже.
    ch_exec(ch_url, ch_user, ch_pass, ch_db, "TRUNCATE TABLE user_rfm_features")

    log("  + INSERT INTO user_rfm_features SELECT RFM_QUERY ...")
    rfm_query = _build_rfm_query()
    sql = f"INSERT INTO user_rfm_features {rfm_query}"
    ch_exec(ch_url, ch_user, ch_pass, ch_db, sql)

    res = ch_exec(ch_url, ch_user, ch_pass, ch_db, "SELECT count() FROM user_rfm_features")
    return int(res.strip())


# ---------------------------------------------------------------------------
# 4b. RFM-квинтиль клиента → users.rfm_score (миграция 009; фильтр
#     rfm_min/rfm_max кампаний в eligible_campaigns, B26)
# ---------------------------------------------------------------------------
RFM_LEVELS = 5


def _quintiles(values: dict[str, Any]) -> dict[str, int]:
    """Квинтиль 1…5 каждого значения (5 — у наибольших) по его перцентилю
    ``(среднее место + 0.5) / n``: равные значения попадают в один квинтиль,
    а одинаковые у всех (или единственное) — в средний, 3."""
    ordered = sorted(values.values())
    first: dict[Any, int] = {}
    last: dict[Any, int] = {}
    for i, value in enumerate(ordered):
        first.setdefault(value, i)
        last[value] = i
    n = len(ordered)
    return {key: (first[v] + last[v] + 1) * RFM_LEVELS // (2 * n) + 1 for key, v in values.items()}


def rfm_scores(rows: list[tuple[str, int, int, Decimal]]) -> dict[str, int]:
    """``[(user_id, recency_days, frequency_total, monetary_total)]`` →
    ``{user_id: rfm_score}``.

    R (чем меньше дней с последней покупки, тем лучше), F (число покупок) и
    M (их сумма) — квинтили 1…5 среди всех клиентов с признаками; итоговый
    RFM-квинтиль — квинтиль суммы R + F + M. 5 — лучший клиент.
    """
    recency = _quintiles({uid: -days for uid, days, _f, _m in rows})
    frequency = _quintiles({uid: freq for uid, _r, freq, _m in rows})
    monetary = _quintiles({uid: money for uid, _r, _f, money in rows})
    return _quintiles({uid: recency[uid] + frequency[uid] + monetary[uid] for uid, *_ in rows})


def update_rfm_scores(
    cur,
    ch_url: str,
    ch_user: str,
    ch_pass: str,
    ch_db: str,
    users: list[tuple[str, int]],
) -> tuple[dict[int, int], int]:
    """``users.rfm_score`` демо-пользователей по свежим user_rfm_features.

    Квинтили считаются по всем клиентам с признаками, а пишутся только
    демо-пользователям; у демо-пользователя без признаков оценка
    неизвестна — ``NULL`` (кампания с RFM-фильтром ему не положена).
    Возвращает ({оценка: пользователей}, без признаков).
    """
    from psycopg2.extras import execute_values

    payload = ch_exec(
        ch_url,
        ch_user,
        ch_pass,
        ch_db,
        "SELECT toString(user_id), recency_days, frequency_total, monetary_total "
        "FROM user_rfm_features FINAL FORMAT TSV",
    )
    rows = []
    for line in payload.splitlines():
        uid, days, freq, money = line.split("\t")
        rows.append((uid, int(days), int(freq), Decimal(money)))
    scores = rfm_scores(rows)

    demo = [(uid, scores.get(uid)) for uid, _seg in users]
    execute_values(
        cur,
        "UPDATE users u SET rfm_score = v.score "
        "FROM (VALUES %s) AS v(user_id, score) WHERE u.user_id = v.user_id",
        demo,
        template="(%s::uuid, %s::smallint)",
        page_size=1000,
    )
    by_score = {level: 0 for level in range(1, RFM_LEVELS + 1)}
    for _uid, score in demo:
        if score is not None:
            by_score[score] += 1
    return by_score, sum(1 for _uid, score in demo if score is None)


# ---------------------------------------------------------------------------
# 5. Прогрев Redis features:{user_id}
# ---------------------------------------------------------------------------
def warm_redis_features(
    ch_url: str,
    ch_user: str,
    ch_pass: str,
    ch_db: str,
    rdb,
    ttl: int = 3600,
) -> int:
    """SELECT * FROM user_rfm_features -> Redis SETEX в pipeline."""
    log(f"  + прогреваю Redis features:* (TTL {ttl}s)")
    sql = "SELECT * FROM user_rfm_features FORMAT JSONEachRow"
    payload = ch_exec(ch_url, ch_user, ch_pass, ch_db, sql)
    pipe = rdb.pipeline()
    count = 0
    for line in payload.strip().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        user_id = row.get("user_id")
        if not user_id:
            continue
        # Сериализуем компактно (без user_id и computed_at).
        pipe.set(f"features:{user_id}", json.dumps(row, default=str), ex=ttl)
        count += 1
        if count % 1000 == 0:
            pipe.execute()
            pipe = rdb.pipeline()
    if count % 1000 != 0:
        pipe.execute()
    return count


# ---------------------------------------------------------------------------
# 6. Recommendations в Postgres (с биномиальным accept_rate по сегменту)
# ---------------------------------------------------------------------------
# Кампании, которые offerable_campaigns отдаёт каждому из пользователей по
# каждому MCC демо-кампаний (сумма покупки неизвестна — NULL, как у офферов
# recommendation_api). Аргументы — столбцы, не подзапросы: функция
# встраивается в запрос.
_ELIGIBLE_PAIRS_SQL = """
    SELECT u.user_id::text, e.campaign_id::text, e.mcc_code, e.start_date,
           e.min_transaction_amount
      FROM unnest(%s::uuid[]) AS u(user_id)
     CROSS JOIN unnest(%s::text[]) AS m(mcc)
     CROSS JOIN LATERAL offerable_campaigns(u.user_id, m.mcc, NULL, %s) AS e
     WHERE e.campaign_id = ANY(%s::uuid[])
"""


def seed_recommendations(
    cur,
    users: list[tuple[str, int]],
    campaigns: list[tuple[str, str, float]],
    recs_per_user: int,
    rng: random.Random,
) -> tuple[list[dict[str, Any]], int, int]:
    """Возвращает (вставленные рекомендации, пропущено пользователей,
    пользователей без положенной кампании).

    Пользователи, у которых рекомендации уже есть (прошлый запуск сидера
    или живой recommendation-api), пропускаются — повторный запуск
    не удваивает воронку и начисления.

    Оффер — только в ACTIVE демо-кампанию, которую offerable_campaigns отдаёт
    клиенту сейчас (сегмент, последнее согласие, RFM, окно дат, бюджет и
    дневной лимит): демо не показывает офферов, которых боевой путь не дал
    бы. Клиент без положенной кампании (не тот сегмент, отозванное согласие)
    рекомендаций не получает. Рекомендация сгенерирована не раньше старта
    кампании, ответ на неё — не позже текущего момента.
    """
    cur.execute(
        "SELECT DISTINCT user_id::text FROM recommendations " "WHERE user_id = ANY(%s::uuid[])",
        ([uid for uid, _ in users],),
    )
    have_recs = {uid for (uid,) in cur.fetchall()}
    todo = [(uid, seg) for uid, seg in users if uid not in have_recs]
    if have_recs:
        log(f"  - у {len(have_recs)} пользователей рекомендации уже есть, пропускаю их")
    if todo and not campaigns:
        raise RuntimeError(
            f"нет ACTIVE демо-кампаний — рекомендации для {len(todo)} пользователей "
            "не к чему привязать (демо-кампании на паузе или завершены, см. шаг 1/7)"
        )

    now = datetime.now(UTC)
    # Порядок пар — как в campaigns: тот же seed даёт те же рекомендации.
    order = {(cid, mcc): i for i, (cid, mcc, _rate) in enumerate(campaigns)}
    eligible: dict[str, list[tuple[str, str, datetime, Decimal | None]]] = {}
    if todo:
        cur.execute(
            _ELIGIBLE_PAIRS_SQL,
            (
                [uid for uid, _ in todo],
                sorted({mcc for _cid, mcc, _rate in campaigns}),
                now,
                sorted({cid for cid, _mcc, _rate in campaigns}),
            ),
        )
        for uid, cid, mcc, start_date, min_amount in cur.fetchall():
            if (cid, mcc) in order:
                eligible.setdefault(uid, []).append((cid, mcc, start_date, min_amount))
    for pairs in eligible.values():
        pairs.sort(key=lambda pair: order[(pair[0], pair[1])])
    not_eligible = sum(1 for uid, _seg in todo if uid not in eligible)
    if not_eligible:
        log(
            f"  - {not_eligible} пользователям не положена ни одна демо-кампания "
            "(сегмент, согласие, RFM), рекомендаций у них не будет"
        )

    log(f"  + ~{(len(todo) - not_eligible) * recs_per_user} recommendations")
    rows: list[tuple] = []
    out: list[dict[str, Any]] = []
    for user_id, seg in todo:
        pairs = eligible.get(user_id)
        if not pairs:
            continue
        n = rng.randint(max(1, recs_per_user - 2), recs_per_user + 2)
        for _ in range(n):
            cid, mcc, start_date, min_amount = rng.choice(pairs)
            # за последние 30 дней, но не раньше старта кампании
            earliest = max(start_date, now - timedelta(days=30))
            generated_at = earliest + timedelta(
                seconds=rng.uniform(0, (now - earliest).total_seconds())
            )
            expires_at = generated_at + timedelta(days=7)
            accept_rate = ACCEPT_RATE_BY_SEGMENT.get(seg, 0.08) * ACCEPT_FACTOR_BY_MCC[mcc]
            r = rng.random()
            if r < accept_rate:
                status = "ACCEPTED"
            elif r < accept_rate + 0.45:
                status = "DECLINED"
            elif r < accept_rate + 0.65:
                status = "EXPIRED"
            elif r < accept_rate + 0.80:
                status = "SNOOZE"
            else:
                status = "PENDING"
            rec_id = str(uuid.uuid4())
            score = round(rng.uniform(0.10, 0.95), 4)
            # Фаза 16 (миграция 003): момент реакции + канал доставки.
            # Отреагировавшие получают responded_at в пределах 48 часов
            # после генерации (но не в будущем); каналы — взвешенный микс
            # пайплайна уведомлений.
            if status in ("ACCEPTED", "DECLINED", "SNOOZE"):
                responded_at = min(now, generated_at + timedelta(minutes=rng.randint(1, 48 * 60)))
            else:
                responded_at = None
            channel = rng.choices(
                ["PUSH", "SMS", "EMAIL", "IN_APP"],
                weights=[0.40, 0.20, 0.15, 0.25],
            )[0]
            rows.append(
                (
                    rec_id,
                    user_id,
                    cid,
                    mcc,
                    score,
                    generated_at,
                    status,
                    expires_at,
                    responded_at,
                    channel,
                )
            )
            out.append(
                {
                    "rec_id": rec_id,
                    "user_id": user_id,
                    "campaign_id": cid,
                    "mcc": mcc,
                    "min_amount": min_amount,
                    "status": status,
                    "responded_at": responded_at,
                    "expires_at": expires_at,
                }
            )

    # Bulk insert through executemany with page-batching.
    BATCH = 2000
    for i in range(0, len(rows), BATCH):
        cur.executemany(
            """
            INSERT INTO recommendations (
                recommendation_id, user_id, campaign_id, mcc_code,
                model_score, generated_at, response_status, expires_at,
                responded_at, channel
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            rows[i : i + BATCH],
        )
    return out, len(have_recs), not_eligible


# ---------------------------------------------------------------------------
# 7. Cashback accruals + update budget_spent
# ---------------------------------------------------------------------------
# Решение движка начислений (transaction_listener, AccrualEngine) о покупке:
# кампания платит по принятому предложению в момент покупки (payable_campaigns —
# окно дат, категория и её минимум, согласие, бюджет, дневной лимит и предел
# клиента не выбраны) и сколько платить (purchase_cashback).
_ACCRUAL_CHECK_SQL = """
    SELECT e.budget_total - e.budget_spent, e.daily_limit, e.spent_today,
           purchase_cashback(e.campaign_id, %(user_id)s::uuid, %(mcc)s, %(amount)s, %(at)s)
      FROM payable_campaigns(%(user_id)s::uuid, %(mcc)s, %(amount)s, %(at)s) AS e
     WHERE e.campaign_id = %(campaign_id)s::uuid
"""

MSK = timezone(timedelta(hours=3))


def payout_at(purchased_at: datetime) -> datetime:
    """1-е число следующего за покупкой месяца по Москве: с него кэшбэк пора выплачивать."""
    month = purchased_at.astimezone(MSK).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (month + timedelta(days=32)).replace(day=1)


# Не больше одного начисления на оффер (UNIQUE recommendation_id). Как у
# движка, без цели конфликта: любой уникальный ключ означает «уже
# оплачено», и бюджет тогда не трогается.
_INSERT_ACCRUAL_SQL = """
    INSERT INTO cashback_accruals (
        accrual_id, user_id, campaign_id, recommendation_id, transaction_id,
        mcc_code, transaction_amount, cashback_amount, status, accrued_at,
        transaction_at
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'PENDING', %s, %s)
    ON CONFLICT DO NOTHING
    RETURNING accrual_id
"""


# Покупки шага 3/7 по принятым и ещё не оплаченным офферам. Оффер — тот, что
# выбрал бы движок (AccrualEngine.find_offer): действовал в момент покупки,
# последний принятый; если он уже оплачен, покупка ничего не приносит.
_OFFER_PURCHASES_SQL = """
    SELECT p.tx, p.at, p.amount, p.user_id::text, p.mcc,
           o.recommendation_id::text, o.campaign_id::text
      FROM unnest(%s::text[], %s::uuid[], %s::text[], %s::numeric[], %s::float8[])
           AS raw(tx, user_id, mcc, amount, epoch)
     CROSS JOIN LATERAL (SELECT raw.tx, raw.user_id, raw.mcc, raw.amount,
                                to_timestamp(raw.epoch) AS at) p
     CROSS JOIN LATERAL (
            SELECT r.recommendation_id, r.campaign_id
              FROM recommendations r
             WHERE r.user_id = p.user_id
               AND r.mcc_code = p.mcc::bpchar
               AND r.response_status = 'ACCEPTED'
               AND date_trunc('second', r.responded_at) <= p.at
               AND r.expires_at > p.at
             ORDER BY r.responded_at DESC, r.recommendation_id DESC
             LIMIT 1
     ) o
     WHERE calculate_cashback(o.campaign_id, p.mcc, p.amount) > 0
       AND NOT EXISTS (SELECT 1 FROM cashback_accruals a
                        WHERE a.recommendation_id = o.recommendation_id
                           OR a.transaction_id = p.tx)
     ORDER BY p.at, p.tx
"""


class OfferPurchase(NamedTuple):
    transaction_id: str
    at: datetime
    amount: Decimal
    user_id: str
    mcc: str
    rec_id: str
    campaign_id: str


def load_offer_purchases(
    cur, ch: tuple[str, str, str, str], users: list[tuple[str, int]]
) -> list[OfferPurchase]:
    """Демо-покупки (шаг 3/7), за которые движок начислил бы кэшбэк.

    Они лежат сразу в ClickHouse, мимо Kafka и transaction_listener. Без
    начислений за них ночная сверка (services/etl/app/reconcile.py) на
    демо-данных сообщала бы о неоплаченных покупках. Берутся офферы всех
    демо-пользователей, а не только созданные этим запуском: транзакции могли
    появиться позже рекомендаций (ClickHouse был недоступен)."""
    cur.execute(
        """
        SELECT r.user_id::text, r.mcc_code::text, floor(extract(epoch FROM r.responded_at))::bigint
          FROM recommendations r
         WHERE r.user_id = ANY(%s::uuid[]) AND r.response_status = 'ACCEPTED'
           AND NOT EXISTS (SELECT 1 FROM cashback_accruals a
                            WHERE a.recommendation_id = r.recommendation_id)
        """,
        ([uid for uid, _ in users],),
    )
    offers = cur.fetchall()
    if not offers:
        return []
    pairs = {(uid, mcc) for uid, mcc, _since in offers}
    since = min(accepted for _uid, _mcc, accepted in offers)
    payload = ch_exec(
        *ch,
        "SELECT transaction_id, toString(user_id), toString(mcc_code), toString(amount), "
        "toUnixTimestamp(transaction_date) FROM transactions_raw "
        "WHERE startsWith(transaction_id, 'tx-demo-') "
        f"AND transaction_date >= toDateTime({since}) FORMAT TSV",
    )
    rows = [line.split("\t") for line in payload.splitlines()]
    rows = [row for row in rows if (row[1], row[2]) in pairs]
    cur.execute(
        _OFFER_PURCHASES_SQL,
        [[row[column] for row in rows] for column in range(5)],
    )
    return [OfferPurchase(*row) for row in cur.fetchall()]


def _purchases_without_history(
    recs: list[dict[str, Any]], paid: set[str], rng: random.Random
) -> list[OfferPurchase]:
    """Покупки, которых нет в transactions_raw: ~60% принятых офферов.

    Каждая — после принятия оффера и до его истечения, на сумму не ниже
    минимума категории."""
    now = datetime.now(UTC)
    purchases = []
    for rec in recs:
        if rec["status"] != "ACCEPTED" or rec["rec_id"] in paid:
            continue
        if rng.random() > 0.6:
            continue  # 40% accepted-offer'ов не дошли до покупки
        start = rec["responded_at"] + timedelta(minutes=1)
        end = min(rec["expires_at"], now)
        if end <= start:
            continue  # оффер принят только что — покупки ещё не было
        purchased_at = start + timedelta(seconds=rng.uniform(0, (end - start).total_seconds()))
        low = max(Decimal("500"), Decimal(rec["min_amount"] or 0))
        amount = Decimal(str(round(rng.uniform(float(low), float(max(low * 4, 12000))), 2)))
        purchases.append(
            OfferPurchase(
                f"tx-acc-{uuid.uuid4().hex[:12]}",
                purchased_at,
                amount,
                rec["user_id"],
                rec["mcc"],
                rec["rec_id"],
                rec["campaign_id"],
            )
        )
    return sorted(purchases, key=lambda purchase: purchase.at)


def seed_accruals(
    cur,
    recs: list[dict[str, Any]],
    purchases: list[OfferPurchase],
    rng: random.Random,
) -> tuple[int, Decimal, int]:
    """Начисления по принятым офферам → (начислений, сумма, отказов).

    Сначала — за покупки из ClickHouse (``load_offer_purchases``), затем часть
    оставшихся офферов ``recs`` «закрывается» покупкой, которой в истории нет.

    Дальше всё как у движка начислений (B45, B21, B22): кампания положена
    клиенту в момент покупки (payable_campaigns), кэшбэк —
    calculate_cashback, дневной лимит и остаток бюджета — без частичных
    выплат (иначе отказ; UPDATE не выводит budget_spent за budget_total —
    CHECK ck_campaign_budget). Начисление ссылается на свою рекомендацию, на
    оффер — одно. budget_spent растёт с каждым начислением — следующая
    проверка видит и остаток бюджета, и расход кампании за сутки.
    """
    log("  + cashback_accruals (для части ACCEPTED — покупка по офферу)")
    # FOR UPDATE: бюджет и дневной расход не изменят параллельные начисления
    # до COMMIT.
    cur.execute(
        "SELECT campaign_id FROM cashback_campaigns "
        "WHERE campaign_id = ANY(%s::uuid[]) ORDER BY campaign_id FOR UPDATE",
        (sorted({r["campaign_id"] for r in recs} | {p.campaign_id for p in purchases}),),
    )
    paid: set[str] = set()
    total, refused = Decimal("0"), 0
    # Дата выплаты → клиент → его начисления (номер, сумма).
    due: dict[datetime, dict[str, list[tuple[str, Decimal]]]] = {}

    def pay(purchase: OfferPurchase) -> None:
        nonlocal total, refused
        if purchase.rec_id in paid:
            return  # на оффер — одно начисление
        cur.execute(
            _ACCRUAL_CHECK_SQL,
            {
                "user_id": purchase.user_id,
                "campaign_id": purchase.campaign_id,
                "mcc": purchase.mcc,
                "amount": purchase.amount,
                "at": purchase.at,
            },
        )
        row = cur.fetchone()
        if row is None:
            refused += 1
            return
        remaining, daily_limit, spent_today, cashback = row
        if (
            cashback <= 0
            or (daily_limit is not None and spent_today + cashback > daily_limit)
            or cashback > remaining
        ):
            refused += 1
            return
        accrual_id = str(uuid.uuid4())
        cur.execute(
            _INSERT_ACCRUAL_SQL,
            (
                accrual_id,
                purchase.user_id,
                purchase.campaign_id,
                purchase.rec_id,
                purchase.transaction_id,
                purchase.mcc,
                purchase.amount,
                cashback,
                purchase.at,
                purchase.at,
            ),
        )
        if cur.fetchone() is None:
            return  # оффер уже оплачен — бюджет не трогаем
        cur.execute(
            "UPDATE cashback_campaigns SET budget_spent = budget_spent + %s "
            "WHERE campaign_id = %s",
            (cashback, purchase.campaign_id),
        )
        paid.add(purchase.rec_id)
        total += cashback
        customers = due.setdefault(payout_at(purchase.at), {})
        customers.setdefault(purchase.user_id, []).append((accrual_id, cashback))

    for purchase in purchases:
        pay(purchase)
    for purchase in _purchases_without_history(recs, paid, rng):
        pay(purchase)
    now = datetime.now(UTC)
    for day in sorted(d for d in due if d <= now):
        _pay_out(cur, day, due[day], now)
    return len(paid), total, refused


# Скольким клиентам банк «не зачислил»: им есть что выплатить на странице «Выплаты».
REFUSED_BY_BANK = 2


def _pay_out(
    cur, day: datetime, customers: dict[str, list[tuple[str, Decimal]]], now: datetime
) -> None:
    """Подтверждённый реестр выплат (campaign_manager, app/api/payouts.py) за месяц.

    Первым клиентам банк отказал: их кэшбэк остался PENDING и войдёт в следующий
    реестр. Если клиент в реестре один, зачислено и ему.
    """
    refused = set(sorted(customers)[: min(REFUSED_BY_BANK, len(customers) - 1)])
    lines = [(user, *line) for user, accruals in customers.items() for line in accruals]
    created_at, closed_at = (min(day + timedelta(hours=h), now) for h in (10, 14))
    cur.execute(
        """
        INSERT INTO payout_registers (
            status, purchased_before, customers, purchases, amount,
            refused_customers, refused_amount, created_by, created_at, closed_by, closed_at
        ) SELECT 'CONFIRMED', %s, %s, %s, %s, %s, %s, a.user_id, %s, a.user_id, %s
            FROM (SELECT (SELECT user_id FROM admin_users WHERE email = %s) AS user_id) a
        RETURNING register_id
        """,
        (
            day,
            len(customers),
            len(lines),
            sum(amount for _, _, amount in lines),
            len(refused),
            sum(amount for user, _, amount in lines if user in refused),
            created_at,
            closed_at,
            "admin@bank.ru",
        ),
    )
    register_id = cur.fetchone()[0]
    cur.executemany(
        "INSERT INTO payout_register_lines (register_id, accrual_id, amount, held, credited) "
        "VALUES (%s, %s, %s, 0, %s)",
        [(register_id, accrual, amount, user not in refused) for user, accrual, amount in lines],
    )
    cur.execute(
        "UPDATE cashback_accruals SET status = 'PAID', paid_at = %s "
        "WHERE accrual_id = ANY(%s::uuid[])",
        (closed_at, [accrual for user, accrual, _ in lines if user not in refused]),
    )


# ---------------------------------------------------------------------------
# 2b. Пользователи админ-панели (фаза 15 — auth/RBAC; B20)
# ---------------------------------------------------------------------------
# Админ admin@bank.ru приходит из миграции 002 (ADMIN_BOOTSTRAP_PASSWORD).
# Пароль демо-логинов — DEMO_USERS_PASSWORD (окружение, иначе .env от
# `make env`); не задан — случайный, печатается в сводке шага.
DEMO_ADMIN_USERS = [
    ("m.sokolova@bank.ru", "Мария Соколова", "MARKETER"),
    ("d.ivanov@bank.ru", "Дмитрий Иванов", "ANALYST"),
    ("e.morozova@bank.ru", "Елена Морозова", "SUPPORT"),
]
DEMO_PASSWORD_ENV = "DEMO_USERS_PASSWORD"
DEFAULT_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
MIN_DEMO_PASSWORD_LENGTH = 12
MAX_DEMO_PASSWORD_BYTES = 72  # предел bcrypt
KNOWN_DEFAULT_PASSWORDS = frozenset(
    {
        "admin",
        "marketer",
        "analyst",
        "dev-secret-change-me",
        "please-change-me",
        "change-me",
        "changeme",
        "secret",
        "test-secret",
    }
)
# bcrypt-хэши паролей marketer / analyst, которые сидер ставил до stage B
# (пароль = роль, был напечатан в README): у логина с таким хэшем пароль
# публичный, сидер заменяет его, а не пропускает как «уже существующий».
LEGACY_DEMO_PASSWORD_HASHES = [
    "$2b$12$yygSc5CQMnJW2odxHX/31edrZY5etN6U4afFW6/NtH.JgbcEwSmNS",
    "$2b$12$7urn2rB62CxjIkZhTLw2ueE0wjoyhMn0cwC.ZCkMsS1nmIy7ad3XG",
]


def read_env_file(path: Path) -> dict[str, str]:
    """``KEY=VALUE`` из .env — тем же разбором, что у демо-IdP
    (scripts/mint_customer_token.py, как читает docker compose)."""
    spec = importlib.util.spec_from_file_location(
        "_cashback_demo_idp", Path(__file__).resolve().parent / "mint_customer_token.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.read_env_file(path)


def demo_users_password(env_file: Path) -> tuple[str, bool]:
    """``(пароль, сгенерирован_ли)``: окружение важнее .env, как у compose."""
    password = os.environ.get(DEMO_PASSWORD_ENV) or (
        read_env_file(env_file).get(DEMO_PASSWORD_ENV, "") if env_file.is_file() else ""
    )
    if not password:
        return secrets.token_urlsafe(18), True
    if (
        len(password) < MIN_DEMO_PASSWORD_LENGTH
        or len(password.encode("utf-8")) > MAX_DEMO_PASSWORD_BYTES
        or password.strip().lower() in KNOWN_DEFAULT_PASSWORDS
    ):
        raise ValueError(
            f"{DEMO_PASSWORD_ENV} must be {MIN_DEMO_PASSWORD_LENGTH}+ characters "
            f"(at most {MAX_DEMO_PASSWORD_BYTES} bytes) and not a known default; "
            f"unset it to generate a random password"
        )
    return password, False


class DemoLogins(NamedTuple):
    added: int  # создано этим запуском
    replaced: int  # заменён публичный пароль старого сидера

    def summary(self, password: str, generated: bool) -> str:
        head = (
            f"+{self.added} демо-логинов админ-панели, публичный пароль "
            f"заменён у {self.replaced}"
        )
        if not self.added and not self.replaced:
            return f"{head}; пароли существующих логинов не менялись"
        if generated:
            return f"{head}; пароль (случайный, {DEMO_PASSWORD_ENV} не задан): " f"{password}"
        return f"{head}; пароль — {DEMO_PASSWORD_ENV}"


def seed_admin_users(cur, password: str) -> DemoLogins:
    """Демо-логины маркетолога, аналитика и поддержки (админ — из миграции).

    Хэш считает Postgres (pgcrypto, как миграции 002/008): хосту не нужен
    bcrypt. Существующий логин не трогается, кроме одного случая — его хэш
    из LEGACY_DEMO_PASSWORD_HASHES: тогда пароль заменяется, а
    ``token_version`` растёт (сессии, открытые со старым паролем, отзываются).
    """
    added = replaced = 0
    for email, full_name, role in DEMO_ADMIN_USERS:
        cur.execute(
            "INSERT INTO admin_users (email, password_hash, full_name, role) "
            "VALUES (%s, crypt(%s, gen_salt('bf', 12)), %s, %s) "
            "ON CONFLICT (email) DO NOTHING",
            (email, password, full_name, role),
        )
        added += cur.rowcount
        cur.execute(
            "UPDATE admin_users "
            "   SET password_hash = crypt(%s, gen_salt('bf', 12)), "
            "       token_version = token_version + 1, password_changed_at = now() "
            " WHERE email = %s AND password_hash = ANY(%s)",
            (password, email, LEGACY_DEMO_PASSWORD_HASHES),
        )
        replaced += cur.rowcount
    return DemoLogins(added, replaced)


# ---------------------------------------------------------------------------
# 7b. Демо A/B-эксперименты (фаза 16 — страница «Эксперименты»)
# ---------------------------------------------------------------------------
def seed_ab_experiments(cur, users, offers, rng: random.Random) -> tuple[int, int, int]:
    """Два эксперимента: ACTIVE с ~2000 назначений и заметным uplift
    (p-value < 0.05 на странице) и DRAFT без данных. ACTIVE настоящий: выдача
    добавляет к демо-участникам своих.

    Показ связан с предложением клиента из ``offers``, принятие — с принятым: по
    ним страница считает, сколько кэшбэка стоил вариант. Без ``offers`` (клиенты
    засеяны раньше) связи нет, и расход неизвестен.

    Возвращает (создано экспериментов, назначений, событий); уже
    существующие эксперименты (по имени) не трогаются."""
    now = datetime.now(UTC)

    def insert_experiment(name, metric, status, started_days_ago, variants):
        exp_id = str(uuid.uuid4())
        cur.execute(
            "INSERT INTO ab_experiments (experiment_id, name, status, "
            "target_metric, start_date, end_date) "
            "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (name) DO NOTHING "
            "RETURNING experiment_id",
            (exp_id, name, status, metric, now - timedelta(days=started_days_ago), None),
        )
        if cur.fetchone() is None:  # эксперимент уже существует
            return None, []
        var_ids = []
        for i, (vname, strategy, top_k, conv_rate) in enumerate(variants):
            vid = str(uuid.uuid4())
            # Первый вариант — контроль (B34, миграция 010).
            cur.execute(
                "INSERT INTO ab_variants (variant_id, experiment_id, name, "
                "traffic_weight, strategy_class, strategy_params, is_control) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    vid,
                    exp_id,
                    vname,
                    1 / len(variants),
                    strategy,
                    json.dumps({"top_k": top_k}) if top_k else None,
                    i == 0,
                ),
            )
            var_ids.append((vid, conv_rate))
        return exp_id, var_ids

    exp_id, var_ids = insert_experiment(
        "LightGBM vs SVD-baseline (ranking)",
        "acceptance_rate",
        "ACTIVE",
        21,
        [("control", "SVDRanker", None, 0.082), ("treatment", "LightGBMRanker", None, 0.104)],
    )
    n_created = 0 if exp_id is None else 1
    n_assignments = n_events = 0
    if exp_id is not None:
        sample = rng.sample(users, min(2000, len(users)))
        accepted, other = {}, {}
        for offer in offers:
            pool = accepted if offer["status"] == "ACCEPTED" else other
            pool.setdefault(offer["user_id"], offer["rec_id"])
        # Принять мог только тот, у кого есть принятое предложение: им — выше
        # вероятность, чтобы доли вариантов остались заданными.
        share = sum(user_id in accepted for user_id, _seg in sample) / len(sample)
        assignments, events = [], []
        for i, (user_id, _seg) in enumerate(sample):
            vid, conv = var_ids[i % 2]
            assigned = now - timedelta(days=rng.randint(0, 20), hours=rng.randint(0, 23))
            # ab_events ссылаются на assignment_id (схема 001) —
            # генерируем id назначения сами.
            aid = str(uuid.uuid4())
            assignments.append((aid, user_id, exp_id, vid, assigned))
            if offers:
                converted = user_id in accepted and rng.random() < conv / share
            else:
                converted = rng.random() < conv
            rec_id = (accepted if converted else other).get(user_id)
            events.append((str(uuid.uuid4()), aid, "IMPRESSION", assigned, rec_id))
            if converted:
                events.append(
                    (
                        str(uuid.uuid4()),
                        aid,
                        "CONVERSION",
                        assigned + timedelta(hours=rng.randint(1, 72)),
                        rec_id,
                    )
                )
        cur.executemany(
            "INSERT INTO ab_assignments (assignment_id, user_id, "
            "experiment_id, variant_id, assigned_at) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            assignments,
        )
        cur.executemany(
            "INSERT INTO ab_events (event_id, assignment_id, event_type, "
            "event_at, recommendation_id) VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            events,
        )
        n_assignments = len(assignments)
        n_events = len(events)

    draft_id, _ = insert_experiment(
        "Три предложения вместо пяти",
        "acceptance_rate",
        "DRAFT",
        2,
        [("five", "LightGBMRanker", 5, 0.0), ("three", "LightGBMRanker", 3, 0.0)],
    )
    if draft_id is not None:
        n_created += 1
    return n_created, n_assignments, n_events


# ---------------------------------------------------------------------------
# Учёт шагов: итоговая сводка и exit-code строятся по фактическим исходам
# ---------------------------------------------------------------------------
STEP_OK, STEP_SKIPPED, STEP_FAILED, STEP_NOT_RUN = "OK", "SKIP", "FAIL", "NOT RUN"


class Steps:
    """Запускает шаги сидера и запоминает исход каждого.

    Исключение шага не валит сидер: оно фиксируется как FAIL, независимые
    шаги выполняются дальше, а зависящие от него (needs) — NOT RUN.
    Пропуск по флагу (SKIP) зависимость не нарушает: данные шага уже
    лежат в хранилище.
    """

    def __init__(self) -> None:
        self.results: list[tuple[str, str, str, str]] = []  # key, title, status, detail
        self._status: dict[str, str] = {}

    def _record(self, key: str, title: str, status: str, detail: str) -> None:
        self.results.append((key, title, status, detail))
        self._status[key] = status

    def skip(self, key: str, title: str, reason: str) -> None:
        log(f"[{key}] {title}")
        log(f"  - пропущен: {reason}")
        self._record(key, title, STEP_SKIPPED, reason)

    def run(self, key: str, title: str, fn, *, needs: tuple[str, ...] = (), on_error=None) -> Any:
        """fn() -> (результат, строка для сводки); возвращает результат или None."""
        log(f"[{key}] {title}")
        blocked = [k for k in needs if self._status.get(k) not in (STEP_OK, STEP_SKIPPED)]
        if blocked:
            reason = "не выполнен шаг " + ", ".join(blocked)
            err(f"  шаг {key} не запускался: {reason}")
            self._record(key, title, STEP_NOT_RUN, reason)
            return None
        try:
            result, detail = fn()
        except Exception as e:  # noqa: BLE001 — исход уходит в сводку и exit-code
            lines = str(e).strip().splitlines()
            reason = f"{type(e).__name__}: {lines[0] if lines else ''}".rstrip(": ")
            err(f"  шаг {key} упал: {reason}")
            # В сводку идёт одна строка, а полный трейсбек (файл и строка) и
            # всё сообщение целиком (DETAIL/LINE у psycopg2) — в stderr.
            traceback.print_exc(file=sys.stderr)
            sys.stderr.flush()
            if on_error is not None:
                try:
                    on_error()
                except Exception as rollback_exc:  # noqa: BLE001
                    err(f"  откат после ошибки тоже упал: {rollback_exc}")
                    traceback.print_exc(file=sys.stderr)
                    sys.stderr.flush()
            self._record(key, title, STEP_FAILED, reason)
            return None
        log(f"  - {detail}")
        self._record(key, title, STEP_OK, detail)
        return result

    @property
    def failed(self) -> list[str]:
        return [key for key, _t, status, _d in self.results if status == STEP_FAILED]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--users", type=int, default=1000, help="how many users to seed (default 1000)"
    )
    parser.add_argument(
        "--tx-per-user", type=int, default=80, help="transactions per user (default 80)"
    )
    parser.add_argument(
        "--recs-per-user", type=int, default=4, help="avg recommendations per user (default 4)"
    )
    parser.add_argument("--pg-dsn", default=DEFAULT_PG_DSN)
    parser.add_argument("--ch-url", default=DEFAULT_CH_URL)
    parser.add_argument("--ch-user", default=DEFAULT_CH_USER)
    parser.add_argument("--ch-pass", default=DEFAULT_CH_PASS)
    parser.add_argument("--ch-db", default=DEFAULT_CH_DB)
    parser.add_argument("--redis-url", default=DEFAULT_REDIS_URL)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--skip-transactions", action="store_true", help="skip the heavy ClickHouse INSERT"
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE,
        help=f"read {DEMO_PASSWORD_ENV} from this file when it is "
        f"not in the environment (default: {DEFAULT_ENV_FILE})",
    )
    args = parser.parse_args()

    rng = random.Random(args.seed)

    try:
        import psycopg2
        import redis
    except ImportError as e:
        err(f"missing dependency: {e}. Установите: pip install psycopg2-binary redis")
        return 1

    started = time.monotonic()
    steps = Steps()
    ch = (args.ch_url, args.ch_user, args.ch_pass, args.ch_db)

    # ----- Postgres -----
    def connect_pg():
        conn = psycopg2.connect(args.pg_dsn)
        conn.autocommit = False
        return conn, "подключено"

    pg = steps.run("PG", f"подключение к Postgres @ {args.pg_dsn.split('@')[-1]}", connect_pg)
    cur = pg.cursor() if pg is not None else None

    def pg_rollback() -> None:
        pg.rollback()

    def do_campaigns():
        demo = ensure_campaigns(cur, rng)
        pg.commit()
        return demo.active, demo.summary()

    campaigns = steps.run("1/7", "кампании", do_campaigns, needs=("PG",), on_error=pg_rollback)

    def do_users():
        users, added, consents = ensure_users(cur, args.users, rng)
        pg.commit()
        return users, (
            f"{len(users)} демо-пользователей " f"(добавлено {added}, согласий +{consents})"
        )

    users = steps.run(
        "2/7", "пользователи + согласия", do_users, needs=("PG",), on_error=pg_rollback
    )

    def do_admin_users():
        password, generated = demo_users_password(args.env_file)
        logins = seed_admin_users(cur, password)
        pg.commit()
        return logins, logins.summary(password, generated)

    steps.run("2b/7", "логины админ-панели", do_admin_users, needs=("PG",), on_error=pg_rollback)

    # ----- ClickHouse -----
    tx_title = f"транзакции в ClickHouse ({args.ch_url})"
    if args.skip_transactions:
        steps.skip("3/7", tx_title, "--skip-transactions, transactions_raw не трогаю")
    else:

        def do_transactions():
            written, skipped = seed_transactions(*ch, users, args.tx_per_user, rng)
            return written, (
                f"+{written} строк в transactions_raw " f"(у {skipped} пользователей уже были)"
            )

        steps.run("3/7", tx_title, do_transactions, needs=("2/7",))

    def do_rfm():
        consented = sync_consents(cur, *ch)
        rows = compute_rfm(*ch)
        return rows, (
            f"{rows} строк в user_rfm_features (108 признаков на юзера; "
            f"клиентов с согласием — {consented})"
        )

    steps.run(
        "4/7",
        "пересчёт user_rfm_features (INSERT INTO ... SELECT RFM_QUERY)",
        do_rfm,
        needs=("2/7", "3/7"),
    )

    def do_rfm_scores():
        by_score, unknown = update_rfm_scores(cur, *ch, users)
        pg.commit()
        levels = "/".join(str(by_score[level]) for level in sorted(by_score))
        return by_score, (
            f"rfm_score у {sum(by_score.values())} из {len(users)} "
            f"демо-пользователей (квинтили 1…{RFM_LEVELS}: {levels}; "
            f"без признаков — {unknown})"
        )

    steps.run(
        "4b/7",
        "RFM-квинтили демо-пользователей (users.rfm_score)",
        do_rfm_scores,
        needs=("2/7", "4/7"),
        on_error=pg_rollback,
    )

    # ----- Redis -----
    def do_redis():
        rdb = redis.Redis.from_url(args.redis_url, decode_responses=True)
        warmed = warm_redis_features(*ch, rdb)
        return warmed, f"{warmed} ключей features:* (TTL 1ч)"

    steps.run(
        "5/7", f"прогрев Redis ({args.redis_url.rpartition('@')[2]})", do_redis, needs=("4/7",)
    )

    # ----- Recommendations + Accruals -----
    def do_recommendations():
        recs, skipped, not_eligible = seed_recommendations(
            cur, users, campaigns, args.recs_per_user, rng
        )
        pg.commit()
        return recs, (
            f"+{len(recs)} рекомендаций "
            f"(у {skipped} пользователей уже были, "
            f"не положена ни одна кампания — {not_eligible})"
        )

    recs = steps.run(
        "6/7", "recommendations", do_recommendations, needs=("1/7", "2/7"), on_error=pg_rollback
    )

    def do_ab():
        created, assignments, events = seed_ab_experiments(cur, users, recs or [], rng)
        pg.commit()
        return events, (
            f"+{created} экспериментов, +{assignments} назначений, " f"+{events} ab_events"
        )

    steps.run(
        "6b/7",
        "A/B-эксперименты (страница «Эксперименты»)",
        do_ab,
        needs=("2/7",),
        on_error=pg_rollback,
    )

    def do_accruals():
        note = ""
        try:
            purchases = load_offer_purchases(cur, ch, users)
        except OSError as exc:  # начисления не зависят от ClickHouse
            purchases = []
            note = (
                f"; ClickHouse не ответил ({type(exc).__name__}): покупки из истории не "
                "учтены, повторите сидер — иначе их найдёт ночная сверка"
            )
        n_accruals, total, refused = seed_accruals(cur, recs, purchases, rng)
        pg.commit()
        return n_accruals, (
            f"+{n_accruals} начислений, budget_spent +{total} "
            f"(отказов — бюджет, дневной лимит, статус кампании: {refused})" + note
        )

    steps.run(
        "7/7", "cashback_accruals + budget_spent", do_accruals, needs=("6/7",), on_error=pg_rollback
    )

    if pg is not None:
        pg.close()

    elapsed = time.monotonic() - started
    print()
    failed = steps.failed
    if failed:
        err(f"Завершено с ошибками за {elapsed:.1f}s: упали шаги {', '.join(failed)}")
    else:
        log(f"\033[1;32mГотово за {elapsed:.1f}s\033[0m")
    print("\nИтог по шагам (что сделал этот запуск):")
    for key, title, status, detail in steps.results:
        print(f"  [{status}]".ljust(12) + f"{key:<6} {title} — {detail}")
    print("""
Откройте Adminer:
  http://localhost:8090   (PostgreSQL: cashback/cashback, db=cashback)
                          (ClickHouse: server clickhouse:8123, cashback/cashback)
""")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
