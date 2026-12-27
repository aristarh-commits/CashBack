# Аудит CashBack — состояние, баги, план улучшений

Дата: 2026-10-07 · ветка `claude/setup-cashback-monorepo-AszKM` · коммит `a54ca75`

Документ — результат проверки проекта после фаз 1–27: что реально работает,
что сломано, и чек-лист исправлений в порядке приоритета. Каждый баг
в разделе «Подтверждено» воспроизведён живым прогоном (PostgreSQL 16 +
Redis + реальные сервисы + Playwright по реальному UI), а не только чтением кода.

---

## 1. Как проверялось

| Проверка | Результат |
|---|---|
| Alembic-миграции `upgrade head` → `downgrade base` → `upgrade head` на чистой БД | ✅ проходит |
| Unit-тесты всех сервисов (`pytest` по каждому `services/*/tests/unit`) | ✅ зелёные |
| Frontend: `tsc --noEmit`, `vite build`, Playwright e2e (36 сценариев, mock-режим) | ✅ 36/36 |
| Frontend: `eslint` | ❌ 15 ошибок |
| `ruff check` той версии, что закреплена в CI (0.6.9) | ❌ падает (см. B3) |
| Сид демо-данных `scripts/seed_demo_data.py` | ❌ падает (B8) |
| Тестовая команда CI для campaign_manager (`pytest --cov`) | ❌ покрытие 56% < порога 85% (B48) |
| SQL загрузчика обучения ML на PG 16 | ❌ `operator does not exist` (B44) |
| Создание Kafka-продюсера с zstd (как в сервисах) | ❌ `RuntimeError` (B18) |
| Статический разбор 13 зон кода агентами (≈200 находок, дубли слиты, ключевые перепроверены) | см. разделы 2b, 2c |
| campaign_manager как HTTP-сервис (uvicorn + реальная БД) | ❌ 36 эндпоинтов отдают 422 (B7) |
| campaign_manager с локальным патчем B7 + реальный UI в браузере | ⚠ работает, но аналитика 500 (B9) |
| Денежный путь начисления (`AccrualEngine`): идемпотентность + гонка 20 параллельных начислений на один бюджет | ✅ корректно: без двойных списаний, бюджет не уходит в минус |
| Контракты stub-ов фронта vs реальные ответы API (сравнение форм JSON) | ✅ совпадают |
| mobile_api: баланс/история/отклик на оффер | ⚠ работает, но без авторизации (B12) |
| GitHub Actions: ci.yml / pr.yml / nightly-smoke.yml | ❌ CI никогда не запускается, nightly падает 83/83 (B1, B2) |

Итог: **ядро (схема БД, логика начисления в `AccrualEngine`, ML-контракт, UI на моках) — рабочее**;
**«склейка» в прод-режиме — сломана**: главный бэкенд админки не принимает
запросы (B7), transaction_listener не стартует из-за zstd (B18) — значит,
кэшбэк в живом стеке не начисляется, часть аналитики падает, демо-данные не
засеваются, CI/nightly не дают сигнала. Отдельно — серьёзные дыры безопасности
(подделка ADMIN-токена B19, пароль `admin` B20, IDOR в mobile_api B12) и
бизнес-логика кампаний, которая сохраняется, но не применяется (таргетинг,
даты, дневной лимит, минимумы по категориям — B21–B26). Большинство исправлений
точечные; переработки требуют только резервы бюджета (B23) и единая
функция «кому положена кампания» (B26).

---

## 2. Подтверждённые баги

Приоритеты: **P0** — блокирует работу системы/демо, **P1** — неверные данные
или дыра безопасности, **P2** — качество/надёжность, **P3** — косметика.

### P0 — блокеры

**B7. campaign_manager: все эндпоинты с БД отвечают 422**
- `services/campaign_manager/app/db.py:31` — `async def get_session_dep(request)`
  без аннотации типа. FastAPI считает `request` обязательным query-параметром.
- Сценарий: `POST /v1/auth/login` (и ещё 35 эндпоинтов) → `422 {"loc":["query","request"],"msg":"Field required"}`.
  Админка на реальном бэкенде не логинится вообще. Unit-тесты не ловят,
  потому что подменяют зависимость через `dependency_overrides`.
- Исправление: `from starlette.requests import Request` и `request: Request`.
  Добавить интеграционный тест «логин через настоящий `create_app()`».

**B8. Сидер демо-данных падает на шаге ClickHouse**
- `scripts/seed_demo_data.py:355` вызывает `ch_exec(ch_user=..., ...)`,
  а сигнатура (`:134`) — `ch_exec(url, user, password, db, sql, data=None)`.
- Сценарий: `python scripts/seed_demo_data.py` → на шаге `[4/7]` (`compute_rfm`)
  `TypeError: unexpected keyword argument 'ch_user'`; исключение не перехвачено, поэтому
  шаги 5–7 (Redis-признаки, recommendations, A/B, cashback_accruals) не выполняются вовсе.
  В БД остаются только кампании и пользователи → дашборды пустые/демо.
- Исправление: `user=ch_user` (или позиционно, как в `:294/:363`). Добавить smoke-тест сидера.

**B1. Nightly smoke падает всегда — образ Kafka удалён с Docker Hub**
- `docker-compose.yml:122` `bitnami/kafka:3.7` (+ `:146` volume `/bitnami/kafka`, `:148` healthcheck `/opt/bitnami/...`);
  `helm/cashback/Chart.yaml:27,32,37,42` — `charts.bitnami.com`.
- Bitnami убрал публичный каталог образов/чартов → `docker compose up` не может
  стянуть Kafka, все 83 nightly-прогона красные.
- Исправление: `apache/kafka:3.7.x` (KRaft, другие env/пути) или `bitnamilegacy/kafka:3.7`
  как временная мера; чарты — OCI `oci://registry-1.docker.io/bitnamicharts` или
  отдельные чарты (CloudNativePG/Strimzi/official redis).

**B2. CI не запускается ни на одном push**
- `.github/workflows/ci.yml:16,18`, `pr.yml:13` — триггеры только на `main`,
  а ветки `main` в репозитории нет (работа идёт в `claude/setup-cashback-monorepo-AszKM`).
- Исправление: добавить рабочую ветку / `branches: ["**"]` для push или создать `main`.

**B3. Lint-джоба CI упадёт сразу после включения CI**
- CI закрепляет `ruff==0.6.9`; с ней падают:
  `services/recommendation_api/app/api/recommendations.py:133` (UP038 `isinstance(ev, (list, tuple, np.ndarray))`),
  `scripts/seed_demo_data.py:22` (I001), `:175,233,276,413,486,571` (UP017 `timezone.utc`).
- Шаг lint блокирующий, а `test`, `frontend-e2e`, `api-types-drift` зависят от него → вся цепочка не стартует.
- Исправление: `ruff check --fix` под 0.6.9 (или обновить пин и `ignore` UP038).

**B4. Зависимости ETL не резолвятся**
- `services/etl/pyproject.toml:12,16` — `SQLAlchemy[asyncio]>=2.0.0` + `apache-airflow==2.9.0`
  (Airflow 2.9 требует `sqlalchemy<2.0`) → `pip install` падает с ResolutionImpossible.
- То же в образе: `services/etl/Dockerfile:34-46` ставит `SQLAlchemy>=2.0` поверх `apache/airflow:2.9.0` без constraints → `airflow-init` падает, ETL-DAG-и не стартуют.
- Исправление: вынести DAG-и Airflow в отдельный образ/extra (`[airflow]`), ставить с официальным constraints-файлом Airflow; SQLAlchemy/asyncpg из ETL убрать (не используются).

**B5. recommendation_api: `pip install` — resolution-too-deep**
- `services/recommendation_api/pyproject.toml` — тяжёлые незакреплённые зависимости
  (mlflow, shap, faiss-cpu, opentelemetry-*); Dockerfile ставит `pip install --prefix=/install .`.
- Сборка образа нестабильна/падает. Исправление: верхние границы версий + lock-файл (`uv pip compile`/`pip-tools`).

### P1 — неверные данные / безопасность

**B9. Аналитика: три эндпоинта стабильно 500**
- `services/campaign_manager/app/api/analytics.py:427-428` и `:487-488`:
  `(:campaign_id::uuid IS NULL OR ...)`, `(:deciles::int[] IS NULL OR ...)` —
  SQLAlchemy `text()` не распознаёт bind-параметр, за которым сразу идёт `::`,
  в Postgres уходит буквальный `:campaign_id::uuid` → syntax error.
  Ломаются daily-trend и channels.
- `:324` `(:periods || ' months')::interval` — asyncpg строго типизирует,
  `int || text` → `DataError` → cohort-retention 500.
- Исправление: `CAST(:campaign_id AS uuid)` / `CAST(:deciles AS int[])`;
  `make_interval(months => :periods)`. Интеграционные тесты на каждый SQL аналитики.

**B10. UI выдаёт ошибку бэкенда за «данных ещё нет»**
- `frontend/src/components/cashback/pages/Analytics.tsx:678` — при HTTP 500 показывается
  «Канал доставки ещё не накопился в БД — ниже модельные (демо) данные»;
  `Dashboard.tsx:296-313` аналогично подставляет демо-ряды.
- Пользователь видит правдоподобные цифры вместо ошибки. Исправление: различать
  `404/пусто` (→ «нет данных») и `5xx/сеть` (→ явная ошибка + retry), демо-фолбэк только в mock-режиме.

**B11. Абсурдные тренды KPI (▲1286%, ▲1940%)**
- `analytics.py:57` `_delta_pct` сравнивает текущий период с почти пустым предыдущим
  (сид кладёт всё в последние недели), а `UI.tsx:82` подписывает «vs прошлый месяц»
  независимо от выбранного периода.
- Исправление: при маленькой базе (`prev < N`) отдавать `null` → «—»;
  подпись брать из выбранного периода; ограничить отображение (например, «>999%»).

**B12. mobile_api: IDOR — любой может читать и менять чужие данные**
- `services/mobile_api/app/api/mobile.py:102,221,322,387` —
  `/v1/mobile/cashback/balance/{user_id}`, `/history/{user_id}`, `/recommendations/{id}/respond`
  без какой-либо аутентификации; `user_id`/`recommendation_id` берутся из URL.
- Сценарий: перебор UUID → чужой баланс и история; отклик на чужой оффер.
- Исправление: JWT/сессия клиента, `user_id` из токена, проверка владельца рекомендации.

**B13. Отклик на просроченный оффер и смена решения задним числом**
- `mobile.py:247-272` — нет проверки `expires_at < now()` и текущего `response_status`:
  истёкший оффер принимается (TTL принудительно `max(60, …)` → ключ живёт 60 с,
  начисление может пройти), `DECLINED → ACCEPTED` и повторные ACCEPTED разрешены
  (повторные Kafka-события `offer.accepted`).
- Исправление: `UPDATE … WHERE recommendation_id=:rid AND response_status='PENDING' AND expires_at > now() RETURNING …`;
  409/410 при конфликте.

### P2 — надёжность и качество

**B14. SSE-мост campaign_manager «умирает» навсегда, если Kafka поднялась позже сервиса**
- `services/campaign_manager/app/events.py:96-100` — при ошибке `consumer.start()`
  цикл просто `return`, без ретраев; незакрытый consumer → предупреждение `Unclosed AIOKafkaConsumer`.
- Исправление: цикл переподключения с backoff, `consumer.stop()` в `finally` и при неудачном старте.

**B15. Фронтенд без проверки типов**
- 12 файлов UI с `// @ts-nocheck` (App.tsx, Layout, UI, Icon, все страницы) — `tsc` зелёный формально;
  `eslint` — 15 ошибок.
- Исправление: снимать `@ts-nocheck` постранично, типизировать через `src/api/types.gen.ts`; eslint в CI.

**B16. Итоговая сводка сидера врёт при пропущенных шагах**
- `scripts/seed_demo_data.py:731-748` — сводка печатает «~N транзакций за 90 дней» даже при
  `--skip-transactions`; ошибки `admin_users`/A/B (`:684,:717`) только логируются, exit-code всё равно 0.
- Исправление: собирать список пропущенных/упавших шагов, печатать его в сводке, exit-code ≠ 0 при ошибках.

**B17. CI маскирует ошибки**
- `.github/workflows/ci.yml`: mypy `|| true`, format-check `continue-on-error`;
  nightly поднимает лишнее (mlflow тянется через `depends_on`).
- Исправление: сделать mypy блокирующим хотя бы для campaign_manager/transaction_listener; сузить nightly.

### Проверено — работает корректно
- Начисление кэшбэка (`transaction_listener/app/accrual/engine.py`): `calculate_cashback` →
  `SELECT … FOR UPDATE` → `INSERT … ON CONFLICT DO NOTHING` → списание бюджета; Kafka/Redis после коммита.
  20 параллельных начислений на одну кампанию — без двойного списания и перерасхода.
- Миграции вверх/вниз, unit-тесты всех сервисов, frontend build/e2e, совпадение stub-контрактов с API.

---

## 2b. Найдено статическим аудитом (campaign_manager, recommendation_api)

Источник — построчный разбор кода по зонам. Пометка ✔ — дополнительно
воспроизведено запуском; остальное подтверждено по коду (файл:строка + сценарий).

### P0 — критично

**B18. Kafka-продюсеры с `compression_type="zstd"` не создаются — нет `cramjam`** ✔
- `services/transaction_listener/app/main.py:166`, `recommendation_api/app/main.py:159`, `mobile_api/app/main.py:79`;
  во всех `pyproject.toml` только `aiokafka>=0.11.0` (ставится 0.14, zstd в ней — через опциональный `cramjam`).
- Проверено: `AIOKafkaProducer(compression_type='zstd')` → `RuntimeError: Compression library for zstd not found`.
- Последствия: **transaction_listener падает при старте → кэшбэк не начисляется вообще**; rec_api и mobile_api
  глотают ошибку и молча не публикуют `recommendations.created` / `offer.accepted` → нет уведомлений, нет SSE.
- Исправление: `aiokafka[zstd]` во всех сервисах-продюсерах и консьюмерах (или `gzip`); smoke-тест конструктора продюсера.

**B19. Подделка ADMIN-токена: пустой/публичный JWT-секрет** ✔
- `helm/cashback/values.yaml:63` `jwtSecret: ""` → `templates/secret.yaml:16`; `docker-compose.yml:442,502,579`
  `${JWT_SECRET:-dev-secret-change-me}`; дефолты в `config.py` трёх сервисов.
- Проверено: python-jose подписывает и принимает HS256 с пустым ключом. Любой собирает `{role: ADMIN, type: access}`
  и вызывает `POST /auth/users`, правит RBAC, бюджеты. Один ключ на все три сервиса (mobile_api клиентский).
- Исправление: валидатор Settings (непустой, ≥32 байт, не из списка дефолтов), `required` в helm, убрать fallback в compose; `aud`/`iss` на сервис.

**B20. Встроенный админ `admin@bank.ru` / `admin` в миграции** ✔
- `db_migrations/migrations/versions/002_admin_users.py:25,60` — bcrypt-хэш пароля `admin` (проверено),
  «смена при первом входе» не реализована, на `/auth/login` нет rate-limit.
- Исправление: пароль из секрета/env при миграции (или случайный, печатается один раз), флаг `must_change_password`, throttling логина.

### P1 — деньги и данные

| # | Где | Суть | Исправление |
|---|---|---|---|
| B21 | `campaigns.py:159`, `001_init_oltp.py:298-309` (`calculate_cashback`), `recommendations.py:180` | Минимумы по категориям (`campaign_categories.min_transaction_amount`) сохраняются, но нигде не применяются; фронт ставит общий минимум = наименьшему → кэшбэк платится ниже порога категории | передавать MCC в `calculate_cashback`, `COALESCE(cc.min, c.min)`; так же в BRE R2 |
| B22 | `scheduling.py:50-55,153-156,186-193` | Авто-пауза по `daily_limit` мертва: запрос в ClickHouse к таблице `cashback_accruals`, которой там нет (начисления только в PG); ошибка глотается. Плюс пауза односторонняя — на следующий день не снимается | считать дневной расход в PG, а лучше — проверять `daily_limit` внутри `AccrualEngine` под `FOR UPDATE`; `pause_reason` + авто-resume |
| B23 | `campaigns.py:429-471` | `POST /campaigns/{id}/budget/check` списывает `budget_spent` навсегда: Redis-«холд» никто не читает и не освобождает, нет идемпотентности (новый `uuid4` на каждый вызов), при выплате деньги списываются второй раз | таблица резервов (idempotency_key UNIQUE, expires_at, state) + confirm/release, либо убрать эндпоинт |
| B24 | `campaigns.py:366-375`, `001_init_oltp.py:188` | Удаление PAUSED/COMPLETED кампании каскадно удаляет журнал начислений `cashback_accruals` (включая PENDING — долг перед клиентами) | hard-delete только DRAFT без начислений, иначе архив; FK → `ON DELETE RESTRICT` |
| B25 | `campaigns.py:392-397`, `recommendations.py:188`, `engine.py:135` | Окно дат кампании не соблюдается: `activate` до `start_date` сразу запускает выдачу и начисления; после `end_date` платим до следующего тика планировщика | проверка дат в `activate` и `now() BETWEEN start_date AND end_date` в rec_api и accrual |
| B26 | `recommendations.py:175-191`, `campaigns.py:236-263` | Таргетинг не работает: сегменты, согласие `personalised_cashback`, `rfm_min/max` проверяются только в неиспользуемом `/campaigns/applicable`; там же отзыв согласия игнорируется (берётся любая старая GRANTED-запись) | единая SQL-функция/представление «eligible campaign» для rec_api, accrual и applicable; последнее согласие через `LATERAL … ORDER BY created_at DESC LIMIT 1` |
| B27 | `frontend/src/shared/api/live.ts:458-471`, `recommendations.py:335-343`, `recommendation_api/app/security.py:44-49` | Страница «ML-объяснения» вызывает боевой `GET /recommendations/{user_id}`: создаёт PENDING-строки, шлёт `recommendations.created` → клиенту уходят push/email, сжигаются anti-fatigue и дневной лимит. Принимается токен любой роли | отдельный `GET /recommendations/{id}/explain` без побочных эффектов, только с правом `analytics` |
| B28 | `bre/rules/anti_fatigue.py:39`, `frequency_gate.py:28-38`, `engine.py:25-33`, `recommendations.py:281` | Правила R3/R4 пишут в Redis до решения R5/R6: отклонённый кандидат помечен «показан» на 14 дней; кандидаты без кампании съедают лимит 5/сутки → пустая выдача на 24 ч; GET→SETEX не атомарны (дубли пушей) | правила — чистые проверки; побочные эффекты только для финального top-K (`SET NX EX`, `INCR`+`EXPIRE`); отбрасывать кандидатов без кампании до BRE |
| B29 | `recommendations.py:370-405`, `mobile_api/app/api/mobile.py:153-183,251-258`, `scheduling.py:89-99` | Каждая рекомендация сохраняется дважды (rec_api с `model_version` и mobile_api без); отклик обновляет только мобильную строку → online-CTR по версии модели и holdout всегда пустые, таблица удваивается | сохранять в одном месте; rec_api возвращает `recommendation_id`, mobile переиспользует |
| B30 | `recommendations.py:218-223`, `mobile_api/app/clients/recommendation_client.py:96-118` | Новый клиент без признаков → 404; мобильный клиент ретраит 4xx и считает их отказами → 5 новых клиентов открывают circuit breaker для всех на 30 с | cold-start через популярные MCC вместо 404; ретраи и breaker только на 5xx/сеть |
| B31 | `ml_training/app/data_loader.py:121-125`, `recommendations.py:79` | Training/serving skew: модель учится на `model_score` и `age_seconds` из таблицы рекомендаций, а при выдаче оба = 0 | убрать их из признаков; тест паритета признаков fingerprint ↔ feature store |
| B32 | `recommendations.py:271`, `bre/rules/ml_rate_cap.py:84-86` | R7: лимиты ставок по сегментам не применяются никогда — `segment_id` нет в feature store (он в PG `users`) | подтягивать сегмент из PG или класть в признаки ETL |

**B33. Аналитика считает неверно (помимо B9/B11)** — `services/campaign_manager/app/api/analytics.py`
- [x] `:87-124` воронка смешивает единицы (пользователи → строки рекомендаций → строки начислений) → отрицательный drop-off и «400% от принявших»; считать `COUNT(DISTINCT user_id)` на каждом шаге
- [x] `:103`, `:481` EXPIRED (никто не ответил, ~20% строк) считается «открыто» → `IN ('ACCEPTED','DECLINED','SNOOZE')`
- [x] `:123` этап `cashback_paid` всегда 0: статус PAID никто не ставит (кроме сидера) — нужен шаг расчёта PENDING→PAID или переименовать этап. Сделано: пока начисления есть, а выплат нет, этап помечается `pending` («ждёт данных»); сам шаг PENDING→PAID — §15
- [x] `:485` каналы считаются только по ответившим (`channel` пишется в момент ответа) → open rate всегда 100%; сохранять канал при отправке (вместе с B29: IN_APP при показе, отклик канал не перезаписывает)
- [x] `:247` `has_data = spent > 0 and avg_ctr > 0` → должно быть `or` (по контракту API.md)
- [x] `:316` когорты: `date_part('month', age(...))` сворачивает месяцы ≥12 в 0–11 → `years*12 + months`
- [x] `:395-398` `conversion_rate` — копия формулы `ctr` (теперь — доля принятых предложений, по которым прошла покупка с кэшбэком)
- [x] `:219-220` при отсутствии ACTIVE/PAUSED кампаний KPI считаются по всем историческим кампаниям

**B34. A/B-тесты** — `services/campaign_manager/app/api/ab_testing.py`
- `:310-316` контроль/тест выбираются по алфавиту имени → знак эффекта переворачивается, UI может советовать «катить в прод» проигравший вариант;
  вердикт «significant» не учитывает направление.
- `:326-334` успехи = число событий CONVERSION, а не конвертированных назначений → доля >1 → `ValueError` в `math.sqrt` → 500.
- `:223-272` `assign` без проверки роли и статуса эксперимента, гонка → `IntegrityError` 500; дубль имени эксперимента → 500.

**B35. Авторизация и RBAC campaign_manager**
- Матрица прав проверяется только во фронте для `analytics`, `users`, `dashboard`, `campaigns_view`: роутеры `analytics.py:35-38`,
  `ab_testing.py:36-39`, `ml_explain.py:20-23` требуют лишь логин (MARKETER по умолчанию без `analytics` получает все данные и UUID клиентов).
- `security.py:121-126` роль берётся из токена без проверки БД: разжалованный/деактивированный админ 15 минут может создать себе нового ADMIN.
- `auth.py:86-92` refresh-токены не ротируются и не отзываются (смена пароля не помогает).
- `auth.py:67-68` bcrypt выполняется в event loop (блокирует весь процесс на ~0.3–0.6 с), неизвестный email проверяется вдвое дольше → перечисление email.
- `rbac.py:39-58` кэш прав на процесс (30 с, другие реплики не узнают об изменениях); `roles.py:72-86` read-merge-write без блокировки → теряются переключения.

**B36. SSE `/events/stream`** (дополняет B14)
- `api/events.py:19` без аутентификации, CORS `*` с credentials → любой сайт читает расход по кампаниям в реальном времени, нет лимита подключений.
- `events.py:61` общий `group_id` для всех реплик → события получает только один под; `docker-compose.yml:482` campaign-manager не ждёт Kafka.
- открытые SSE-соединения блокируют graceful shutdown uvicorn (`Dockerfile:46` без `--timeout-graceful-shutdown`).

### P2 — надёжность

- [x] **B37** PATCH кампании: явные `null` → 500 (`campaigns.py:316-330`); `rfm_min > rfm_max` коммитится, после чего **весь** `GET /campaigns` отдаёт 500 (`schemas.py:117-125`); `min_tx_amounts` без `mcc_codes` молча игнорируется (`:318`); список не возвращает минимумы по категориям → редактирование черновика их затирает (`:191-199`); смешанные naive/aware даты → 500 (`schemas.py:47-51`); нет `max_digits` у сумм (`schemas.py:157`); `PATCH /auth/users` с `null` → 500 (`auth.py:164-178`)
- [x] **B38** Гонки статусов: `patch_status` и планировщик пишут без compare-and-set → COMPLETED-кампания может «ожить» (`campaigns.py:388-397`, `scheduling.py:164-193`)
- [x] **B39** Kill-switch ML-лимитов «открыт при сбое»: ошибка публикации в Redis глотается, PUT отвечает 200; republish — последний шаг общего try в тике (`ml_limits.py:125-128`, `scheduling.py:219-226`)
- [x] **B40** Зависимости при старте: ClickHouse-клиент campaign_manager остаётся `None` навсегда → `/health/ready` 503 (`main.py:81-90`); readiness rec_api требует MLflow и ClickHouse (`health.py:193-209`); один CH-клиент с общим session_id из многих потоков → `SESSION_IS_LOCKED` → 404 (`feature_store.py:70-79`)
- [x] **B41** Реестр моделей: без `training_fingerprint.json` берутся ключи признаков как попало → shape error на каждом запросе (`recommendations.py:245`); после rollback holdout получает только что откаченную модель (`model_registry.py:172-178`); генератор кандидатов берёт последний run MLflow без фильтра `FINISHED` и не обновляется (`main.py:140-150`)
- [x] **B42** Мелочи rec_api: в событии Kafka `campaign_name` всегда «Cashback offer» и нет `recommendation_id` (`recommendations.py:177-185,418`); `DISTINCT ON` берёт одну кампанию на MCC до BRE (`:177`); R6 делает `FOR UPDATE` на горячем пути без пользы (`budget_reservation.py:23-63`); `_to_prob` трактует log-odds из [0,1] как вероятность (`:126`); SKIP-семантика движка расходится с API (`:281`)

---

## 2c. Найдено статическим аудитом (listener, mobile, ETL/ML, схема, фронт, инфраструктура, тесты)

Повторы уже описанных пунктов сюда не включены, а влиты в них: минимумы по категориям (B21),
даты и дневной лимит в начислении (B25, B22), сегмент для R7 (B32), skew обучения (B31),
каналы и когорты (B33), IDOR mobile_api (B12), группа SSE (B36), PATCH 500 (B37).

**Уточнение к B13 (повышается до P0):** отклик не проверяет текущий статус, поэтому уже
**оплаченный** оффер можно «принять» повторно — ключ `accepted_offers` создаётся заново и
следующая покупка снова получает кэшбэк. Повтор → бесконечные начисления по одному офферу
(`mobile_api/app/api/mobile.py:246-283`). Также listener не проверяет статус рекомендации:
«принял → отклонил» всё равно даёт кэшбэк (`transaction_listener/app/listener.py:103`).

### P0 — критично

**B43. Ежедневный ETL никогда не загружает данные в ClickHouse, а офсеты уже закоммичены**
- `services/etl/app/ch_loader.py:45` `insert_arrow` грузит все поля Avro, включая `metadata`
  (`infrastructure/kafka/schemas/transaction_event.avsc:14`), которой нет в `transactions_buffer` (миграция CH 003).
- `services/etl/app/kafka_consumer.py:149-150` коммитит офсеты **до** загрузки → при любом сбое день транзакций потерян,
  повтор загрузки дублирует строки (`MergeTree`, не `Replacing`). Ошибки Avro молча пропускаются (`:124`).
- Итог: RFM-признаки живут только на сид-данных. Исправление: проекция колонок перед вставкой, коммит офсетов после загрузки, идемпотентная загрузка, DLQ.
- ✅ Исправлено (этап A + ревью): проекция на колонки целевой таблицы; офсеты фиксирует отдельная задача DAG после загрузки (manifest);
  дедупликация по transaction_id. В dead-letter (`dead_letter_*.jsonl`) уходят только заведомо битые сообщения (не wire-формат,
  неизвестная схема 40403, Avro не декодируется, не record) — сбой Schema Registry/сети роняет extract без коммита офсетов.
  Записи, отвергнутые валидатором, — в `rejected_*.jsonl` с правилом и причиной; строки, которые отверг ClickHouse, выделяются
  бисекцией в `ch_rejected_*.jsonl`, остальное грузится. Финальная задача `check_quarantine` делает прогон красным, если что-то
  ушло в карантин. Декодирование вынесено из event loop (иначе консьюмер вылетал из группы при ретраях Registry).

**B44. Переобучение модели не работает ни одним путём**
- `services/ml_training/app/data_loader.py:30` `response_status = ANY(%s)` — ✔ воспроизведено на PG 16:
  `operator does not exist: recommendation_response_status = text` → `make train-models` падает. Фикс: `response_status::text = ANY(%s)`.
- `helm/cashback/templates/secret.yaml:18` CronJob получает DSN `postgresql+asyncpg://…`, а загрузчик отдаёт его в `psycopg2` → `invalid dsn`.
- `services/etl/dags/ml_retrain_pipeline.py:81-150` DAG ходит в HTTP-сервис `ml-training:8004`, которого не существует
  (образ — CLI); при недоступности валидации считает «прошла» (`:110-111`), а при падении экспорта откатывает здоровую Production-модель (`:143,165`).
- `services/ml_training/app/psi.py:95-102` PSI по квантилям для одинаковых дискретных/нуле-инфлированных признаков даёт ≈8–10
  (по данным агента: Poisson(0.5) сам с собой → 10.53) → промоушен блокируется навсегда, алерт дрейфа каждую неделю.
- `promote_model.py:56` при сбое реестра MLflow — две Production-версии; `metrics_push.py:55` PUT в Pushgateway затирает метрики.

**B45. transaction_listener теряет кэшбэк и не гарантирует одноразовость оффера**
- `listener.py:121-148` ошибка `accrue()` только логируется, затем `commit()` всей пачки → при рестарте PG/дедлоке начисление потеряно навсегда
  (движок идемпотентен, повтор был бы безопасен). Фикс: не коммитить при retryable-ошибках, DLQ для остальных.
- `accrual/engine.py:161-202` одноразовость оффера держится только на `DEL` ключа Redis **после** коммита; ветка duplicate ключ не удаляет →
  при падении между коммитом и DEL оффер платит за каждую покупку до истечения TTL (до 7 дней). Фикс: `recommendation_id` в `cashback_accruals` с UNIQUE / перевод рекомендации в USED в той же транзакции.
- `listener.py:62` `auto_offset_reset='latest'` — транзакции до первого коммита группы пропускаются; `:93` время транзакции игнорируется (решает время обработки);
  битое сообщение `recommendations.created` роняет и уведомления, и начисления (`main.py:119`); сбой commit при ребалансе убивает сервис без лога (`listener.py:148`).

**B46. Кнопка «Запустить кампанию» сохраняет черновик**
- `frontend/src/components/cashback/pages/Campaigns.tsx:444` — `setField("status","active"); setTimeout(handleSave,0)`:
  `handleSave` замкнут на старый `form` → уходит DRAFT, активация не вызывается, тост «Кампания создана». Кампания не работает, пока её не активируют вручную.
- Фикс: `handleSave({status: "active"})`. Там же: нет защиты от двойного клика (дубли кампаний), нет валидации `end ≥ start`, `dailyLimit ≤ budget`, `rfmMin ≤ rfmMax` (`:345,437`).

**B47. Helm-деплой не поднимается**
- `frontend/nginx.conf:21-23` апстримы захардкожены под имена compose → в k8s `host not found` → CrashLoop; плюс nginx не может писать в кэш под `runAsNonRoot` (`values.yaml:70-73`).
- `templates/ingress.yaml:9-10` `rewrite-target: /$2` применяется и к `/` фронта → все `/assets/*.js` отдаются как HTML → белый экран.
- `templates/_helpers.tpl:53` тег образа по умолчанию `0.1.0`, CI пушит `:sha`/`:latest`, `--set image.tag` не используется → ImagePullBackOff.
- `templates/secret.yaml:38-54` при `externalSecrets.enabled` нет `POSTGRES_DSN` → сервисы идут с дефолтным `cashback:cashback`; DSN не URL-кодируется (`:19`).
- `deployment-etl-worker.yaml:29-37` Airflow без metadata-БД и `db migrate` → CrashLoop; `Chart.yaml:24` зависимости без `Chart.lock`/`charts/`.
- readiness-цепочка: rec_api не Ready без модели, mobile_api не Ready без rec_api (`recommendation_api/app/api/health.py:68`, `mobile_api/app/api/health.py:54`).

**B48. Тесты не ловят регрессии**
- ✔ `services/campaign_manager/pyproject.toml:76` порог покрытия 85% при фактических **56.27%** → тестовая джоба CI красная всегда
  (и следующие сервисы в цикле `make test-unit` не запускаются из-за `set -e`). При этом покрытие исключает денежный путь (`transaction_listener/pyproject.toml:54`).
- Интеграционные тесты сервисов не запускаются ни Makefile, ни CI (`Makefile:240-253`), и большинство из них сломано:
  самописный DDL отстал от миграций 003/006/007, `:status::campaign_status` в `text()` (тот же баг, что B9), `ASGITransport` без lifespan,
  ожидают 404, а получают 401; тест начисления подменяет боевую `calculate_cashback` упрощённой.
- `tests/e2e/test_full_cashback_cycle.py:272` шлёт JSON, а listener читает только Avro → тест денежного пути всегда `skip`, никогда не красный.
- `Makefile:82` `make test` всегда успешен из-за `|| true`; locust считает 401/404 успехом (`tests/load/locustfile.py:90`); часть Playwright-проверок пустые (`frontend/e2e/live.spec.ts:103`).

### P1 — неверное поведение

| # | Где | Суть |
|---|---|---|
| B49 | `frontend/src/shared/api/client.ts:65-66`, `App.tsx:117-125` | После F5 сессия не восстанавливается: `/auth/*` (включая `/auth/me`) исключены из refresh → снова экран логина при живом refresh-токене; refresh не single-flight, любой сбой разлогинивает (`client.ts:38`) |
| B50 | `frontend/.../Analytics.tsx:67,84,98,242-269`, `Dashboard.tsx:167`, `App.tsx:154` | В live-режиме UI молча подставляет мок-данные (дополняет B10): `seededRng(uuid * 13)` → NaN во всех карточках каналов; тепловая карта и KPI — мок с подписью «из API»; «Выдано кэшбэка» не учитывает период/сегмент; «Конверсия» в матрице = 0.65×CTR; Experiments.tsx:275 вердикт «тест лучше» при значимо худшем варианте (B34) |
| B51 | `frontend/.../adapters.ts:183,425`, `Explanations.tsx:545`, `App.tsx:269-279` | Редактирование черновика затирает `allowed_channels`, `rate_tiers`, `require_existing_behavior` и расширяет децили; SHAP в log-odds рисуется как п.п. вероятности; правка email пользователя «успешна», но не сохраняется; роль с правом `users` видит мок-страницу |
| B52 | `recommendation_api/app/api/recommendations.py:267,410,422`, `mobile_api/app/scheduling.py:27-48`, `reference_data.py:30`, `ml_limits.py:49` | Контракты между сервисами: уведомления доставляются только в in-app очередь, которую никто не читает (и она растёт без LTRIM); `offer.accepted` никто не потребляет; SNOOZE не работает (задача в памяти процесса, реактивированная рекомендация не выдаётся); рекомендации без кампании публикуются как оффер с 0%; 5 из 12 категорий MCC вне словаря модели и симулятора; R1 (исключённые категории) мёртв; `ml_limits.enabled` игнорируется; A/B-назначения и события пишет только сидер |

### P2 — надёжность и мелочи
- [x] mobile_api: breaker не возвращается в open после неудачной пробы (`recommendation_client.py:63`); ретраи повторяют неидемпотентный GET (`:99`); возвращаются id откаченных рекомендаций (`mobile.py:171`); в ответ клиенту утекают внутренние URL (`:136`); второй принятый оффер в той же MCC молча заменяет первый (`:281`)
- [x] Никто не переводит рекомендации в EXPIRED (`mobile.py:272`)
- [x] tx_simulator: транзакции «из будущего» при backfill (`simulator.py:504`), неповторяемые `user_id` (`:235`), реестр MCC без 10 кодов симулятора (`mobile_api/app/mcc_registry.py:21`), MCC 7538 отвергается валидатором ETL (`etl/app/mcc_registry.py:43`)
- [x] Сидер: согласия для несуществующих пользователей (`seed_demo_data.py:237`), `budget_spent` может превысить `budget_total` (`:525`)
- [x] ETL: дедупликация в пределах одного файла (`validator.py:126`), RFM не пересчитывается для неактивных (`feature_eng.py:51`), lag-check меряет одноразовую группу (`cashback_daily_etl.py:65`), DAG-и на паузе при создании (`docker-compose.yml:211`)
- [x] compose монтирует несуществующий `infrastructure/clickhouse/init` (таблицы создаёт только `make migrate`) (`docker-compose.yml:84`); listener читает другие имена env/метрик, чем задаёт helm (`hpa-transaction-listener.yaml:31`, `config.py:41`, push через выведенный из эксплуатации FCM legacy)
- [x] Время активности OST сравнивается с UTC-часом (`notification/ost.py:117`); `accrued_at` в событии ≠ сохранённому (`engine.py:185`)
- [x] Фронт: SSE не обновляет плитки KPI и не переподключается после HTTP-ошибки (`live.ts:316-321`); фильтры дашборда по подстроке id и без влияния на итоги (`Dashboard.tsx:133,238`); иконка печатается текстом (`MlLimits.tsx:249`); «Неверный пароль» на любую ошибку (`Login.tsx:21`); `make frontend-types` пишет другие имена файлов, чем проверяет CI (`scripts/generate-api-types.sh:47`); Alembic offline-режим падает на 007

---

## 3. Чек-лист исправлений

Порядок — сверху вниз; каждый пункт закрываем вместе с тестом, который ловил бы баг.

### Этап A — «система запускается, деньги начисляются, CI даёт сигнал» (1 день) — ✅ выполнен

CI на GitHub полностью зелёный (lint, unit ×7, integration, service-integration, frontend e2e, api drift, сборка 8 образов). Коммиты: a8fc59b, d8bf1ab, 62eed62, 623e0f8, 020b503, 08f0e13, ded1c86, 5d33b98, faefc78, 6769a62, dba4f2d, ec0ef1e, b5bea9e и правки ETL/сидера по ревью.
- [x] **B7** `db.py:31` — `request: Request`; интеграционный тест логина через `create_app()`
- [x] **B18** `aiokafka[zstd]` во всех сервисах (или gzip); smoke-тест создания продюсера
- [x] **B13** повторное «принятие» оплаченного оффера: условный `UPDATE … WHERE response_status='PENDING' AND expires_at > now()` (409/410)
- [x] **B46** «Запустить кампанию» реально активирует (передать статус явно)
- [x] **B8** `seed_demo_data.py:355` — `user=ch_user`; smoke-тест сидера
- [x] **B16** сидер: честная сводка + ненулевой exit-code при упавших шагах
- [x] **B3** `ruff check --fix` под 0.6.9
- [x] **B2** триггеры CI на рабочую ветку / все push
- [x] **B1** Kafka без Bitnami (`apache/kafka` KRaft) + helm-зависимости на OCI
- [x] **B4 / B5** развести ETL и Airflow (constraints); lock-файл для recommendation_api
- [x] **B43** ETL: проекция колонок перед `insert_arrow`, коммит офсетов после загрузки
- [x] **B44** `response_status::text = ANY(%s)` в загрузчике обучения
- [x] **B48** порог покрытия campaign_manager = реальному (56%) с плановым повышением; e2e денежного пути — Avro и падение вместо skip; убрать `|| true` из `make test`
- [x] Nightly-smoke зелёный **на GitHub**: плановые прогоны 38866765165 (16.10) и 39012249488 (17.10) на 252d0c4 — сборка, стек healthy, миграции, сид, обучение модели, API-smoke и e2e денежного пути (после исправления healthcheck ClickHouse и фронта: busybox wget брал ::1)

### Этап B — «закрыть дыры безопасности» (1–2 дня) — ✅ выполнен

Nightly-smoke на GitHub после этапа B — зелёный: плановый прогон 39107202509 (18.10, a9814bf) — `make env`, миграции до 008, вход с паролем бутстрапа, e2e денежного пути с customer-токенами.

Модель безопасности — в `docs/adr/0013-auth-hardening.md`. Проверено: юнит-гейты, интеграционные тесты без пропусков, Playwright, полный локальный nightly и 79 атак из контракта на живом стеке (подделка ADMIN-токена пустым/дефолтным/чужим ключом, admin-токен на rec_api, IDOR в mobile_api, MARKETER на аналитике, SSE без токена, повтор refresh, перебор паролей, побочные эффекты explain) — все отбиты. Независимое security-ревью по трём линзам; его замечания (демо-пароли старого сидера, IP клиента за прокси, гонки token_version, Redis 6.2, SSE) исправлены.
- [x] **B19** запрет пустого/дефолтного JWT-секрета (Settings-валидатор, `required` в helm, без fallback в compose)
- [x] **B20** bootstrap-админ без пароля `admin`, принудительная смена, rate-limit логина
- [x] **B35** `require_permission` на analytics / ab_testing / ml_explain / users / campaigns_view; проверка `is_active`/версии токена для привилегированных действий; ротация refresh; bcrypt в threadpool
- [x] **B36** SSE только с токеном, CORS на origin фронта, группа Kafka на под
- [x] **B12** аутентификация mobile_api (`user_id` из токена, проверка владельца рекомендации)
- [x] **B27** read-only `/explain` для админки, без записи и Kafka
- [x] Тест: обход `app.routes` — у каждого непубличного маршрута есть право

### Этап C — «деньги считаются верно» (2 дня) — ✅ выполнен

Nightly-smoke на GitHub после этапа C — зелёный шесть дней подряд: плановые прогоны 39219299977 (19.10) … 40074189037 (24.10) на 9302d38 — миграция 009, денежные правила, e2e со второй покупкой по тому же офферу.

Модель — в `docs/adr/0014-money-integrity.md`: единая SQL-функция `eligible_campaigns` (статус, окно дат, категория и её минимум, сегмент, последнее согласие, RFM, бюджет, дневной лимит) для выдачи, начисления и `/applicable`; оффер и покупка оплачиваются не больше одного раза (UNIQUE в журнале, блокировка оффера, принят до покупки); Kafka: повтор без коммита при временных сбоях, DLQ для битых сообщений; журнал начислений не удаляется (RESTRICT, архив); статусы — compare-and-set + триггер. Проверено: SQL-тесты миграции 009, интеграционные тесты сервисов на реальных PG/Redis/Kafka, полный локальный nightly и 70 денежных сценариев на живом стеке (двойная выплата, сбой Postgres посреди пачки из 400 покупок, 20 параллельных покупок против дневного лимита, окно дат, согласие/сегмент/RFM, минимум категории, удаление кампании с историей, гонка активации и завершения, kill-switch при недоступном Redis) — все зелёные; ревью по двум линзам и финальный критик (одобрено).
- [x] **B45** listener: не коммитить офсет при retryable-ошибке, DLQ; потребление оффера в той же PG-транзакции (`recommendation_id` UNIQUE), проверка статуса рекомендации
- [x] **B24** запрет каскадного удаления начислений (`ON DELETE RESTRICT`, архив вместо удаления)
- [x] **B23** резервы бюджета с идемпотентностью и освобождением (или удалить эндпоинт)
- [x] **B22** `daily_limit` проверять в `AccrualEngine` под блокировкой; авто-resume
- [x] **B25** соблюдать окно дат в activate / rec_api / accrual
- [x] **B21** минимумы по категориям в `calculate_cashback` и BRE R2
- [x] **B26** единая функция eligibility (сегмент, согласие — последнее, RFM, даты)
- [x] **B38** compare-and-set для смены статуса; триггер «из COMPLETED нельзя»
- [x] **B39** kill-switch ML-лимитов: ошибка публикации → 503, отдельная задача republish

### Этап D — «цифры правдивые» (1–2 дня)
- [x] **B9** `CAST(... AS ...)`, `make_interval` в аналитике
- [x] **B33** воронка на `COUNT(DISTINCT user_id)`, EXPIRED ≠ opened, этап PAID, каналы, `has_data` через `or`, когорты, `conversion_rate`
- [x] **B11 / B10** тренды при малой базе → «—»; ошибка ≠ «нет данных»
- [x] **B34** явная роль control в A/B, `COUNT(DISTINCT assignment_id)`, проверки assign
- [x] **B29** одна запись рекомендации на показ (с `model_version`)
- [x] **B50 / B51** в live-режиме — никаких мок-данных; NaN в каналах; верный вердикт A/B; редактирование черновика не затирает поля
- [x] Интеграционные тесты каждого SQL аналитики на реальном PG (`test_analytics_sql.py`: все 7 эндпоинтов; A/B — `test_ab_testing.py`)

### Этап E — «рекомендации ведут себя корректно» (1–2 дня)
- [x] **B28** побочные эффекты BRE только для итогового top-K, атомарно; кандидаты без кампании — до BRE (до BRE — с этапа C)
- [x] **B30** cold-start без 404; breaker только на 5xx
- [x] **B31** убрать `model_score`/`age_seconds` из обучения; тест паритета признаков
- [x] **B32** сегмент пользователя для R7
- [x] **B44** retrain: CLI-задача вместо несуществующего HTTP-сервиса, fail-closed валидация, откат только после промоушена, исправить PSI по квантилям, синхронный DSN для CronJob
- [x] **B52** SNOOZE (срок в БД, повторный показ один раз) и EXPIRED (sweep); входящие in-app читаются (`GET /v1/mobile/notifications`) и ограничены LTRIM; потребитель `offer.accepted` (SSE: `accepted_delta` — принятия); справочник MCC — только словарь модели и симулятора; `ml_limits.enabled` и «оффер без кампании» — с этапа C; R7 без снапшота — лимиты из Postgres
- [ ] **B52 — решения продукта** (§9): ✅ источник исключённых категорий для R1 (§21); ✅ что меняет A/B-вариант в serving (§27); реальная доставка push/e-mail/SMS (контактов и ключей FCM в событии нет)
- [x] **B41 / B42** fingerprint → колонки из модели; holdout после rollback; фильтр FINISHED; `campaign_name` и `recommendation_id` в событии

### Этап F — «надёжность и качество кода» (2–3 дня) — ✅ выполнен, остаток в §10
- [x] **B14 / B40** переподключение к Kafka и ClickHouse; readiness только по жёстким зависимостям (остальные — `degraded` и gauge `dependency_up`)
- [x] **B37** валидация PATCH (null, rfm, min_tx, даты, суммы) — той же схемой, что и создание
- [x] **B17** mypy (строгий, в окружении каждого сервиса) и `ruff format` блокирующие; «nightly без mlflow» устарело: с этапа A nightly обучает модель и без MLflow не проверил бы выдачу
- [x] **B15** снят `@ts-nocheck`, eslint = 0 без подавлений и предупреждений, eslint блокирует CI
- [x] **B49** восстановление сессии после F5, single-flight refresh — сделано на этапе B, закреплено e2e (`auth.spec.ts`)
- [x] **B48** интеграционные наборы всех сервисов — на миграциях и в матрице CI; покрытие считает весь `app/` без исключений
- [x] Мелочи P2 из раздела 2c

### Этап G — «Kubernetes-деплой» (1–2 дня, если нужен для защиты) — ✅ выполнен, остаток в §11
- [x] **B47** nginx-шаблон с upstream из env + unprivileged-образ; отдельный Ingress для фронта без rewrite; `image.tag`; DSN при externalSecrets; Airflow с metadata-БД; Job миграций; `Chart.lock` не нужен — сабчартов больше нет; readiness без каскада (этап F, B40)

---

## 4. План улучшений (после исправлений)

1. **Интеграционный контур в CI.** Сейчас unit-тесты подменяют БД/зависимости и
   поэтому пропустили B7 и B9. Нужен job «PG + Redis + сервисы через `create_app()`»
   и e2e Playwright против реального бэкенда (а не только mock-режим) — те же
   36 сценариев в режиме `VITE_API_MODE=live`.
2. **Единый контракт API.** `types.gen.ts` уже генерируется — подключить его к
   страницам вместо `@ts-nocheck`, а `api-types-drift` сделать обязательным.
3. **Честная деградация UI.** Ввести общий хук `useLiveOrDemo` с явными
   состояниями `loading / empty / error / demo`, бейдж «демо» только в mock-режиме.
4. **Безопасность.** Аутентификация mobile_api, rate-limit на логин админки,
   секреты из `.env` → Kubernetes Secrets/External Secrets, аудит-лог изменений кампаний (уже есть RBAC — связать с ним).
5. **Воспроизводимые сборки.** Lock-файлы для всех Python-сервисов, закреплённые
   теги образов, Renovate/Dependabot — чтобы история с Bitnami не повторилась.
6. **Наблюдаемость денег.** Алерты на `accrual_engine_total{outcome="budget_exhausted"|"duplicate"}`,
   ~~сверка `SUM(cashback_accruals)` ↔ `budget_spent` ночным джобом~~ — ✅ §13.
7. **Одна функция «кому положена кампания».** SQL-функция/представление `eligible_campaigns(user, mcc, amount, ts)`
   (статус, даты, сегмент, последнее согласие, RFM, минимум по категории, дневной лимит) — её вызывают rec_api,
   `AccrualEngine` и `/campaigns/applicable`. Закрывает B21, B22, B25, B26 разом и не даёт путям разойтись снова.
8. **Деньги — только в Postgres-транзакциях.** Потребление оффера (`recommendation_id` UNIQUE в начислениях),
   резервы бюджета отдельной таблицей с idempotency-key, переходы статусов через compare-and-set, триггер
   «из COMPLETED нельзя»; Redis — только кэш.
9. **Надёжные фоновые воркеры.** Общий супервизор для Kafka-консьюмеров, ClickHouse-клиента и планировщика:
   ретраи с backoff, метрика состояния, `/health/ready` = degraded вместо 503; DLQ для начислений и ETL.
10. **Тест «каждый маршрут защищён».** Обход `app.routes` с проверкой, что у каждого непубличного маршрута
    есть `require_permission`; плюс тесты на подмену типа токена и разжалованного пользователя.
11. **Демо-сценарий для защиты.** Один скрипт `make demo`: compose up → миграции →
   сид → проверка health → открытие UI; сам скрипт — часть nightly.

---

## 5. Найдено при выполнении этапа A (добавлено в следующие этапы)

Источник — независимое ревью и финальный критик этапа A.

- **Этап C (B45):** transaction_listener должен проверять, что рекомендация в статусе ACCEPTED, и «потреблять» оффер в той же
  PG-транзакции (`recommendation_id` UNIQUE в `cashback_accruals`). Аннулирование ключа активации в mobile_api — best-effort:
  если оно не удалось (`offer_activation_void_failed`), ключ непринятого оффера может оплатить покупку до истечения TTL.
- ~~**Этап E (B52):** реактивация SNOOZE — задача в памяти процесса (после 623e0f8 безвредно: SNOOZE можно принять),
  в EXPIRED рекомендации никто не переводит — нужен надёжный sweep.~~ — ✅ этап E: срок SNOOZE в строке (миграция 011),
  sweep EXPIRED в mobile_api.
- **Этап E (остаток B44):** DAG `ml_retrain_pipeline` ходит в несуществующий HTTP-сервис и fail-open; PSI по квантилям взрывается
  на дискретных признаках; `promote_model` может оставить две Production-версии; `metrics_push` использует PUT;
  `libpq_dsn` не переносит asyncpg-параметры (`?ssl=require`); соединение psycopg2 не закрывается.
- **Этап F** (✅ выполнен; не сделанное из списка — §10):
  - mobile_api: Redis-вызовы внутри открытой PG-транзакции (ограничены 1 с) — добавить `SET LOCAL idle_in_transaction_session_timeout`/`lock_timeout`,
    дожидаться `_background_voids` при остановке.
  - ETL: нет инструмента повторной загрузки `dead_letter_*/rejected_*/ch_rejected_*.jsonl` (✅ §14); у DAG нет `execution_timeout`;
    образ ETL не полностью воспроизводим (часть библиотек не закреплена constraints Airflow), юнит-тесты ETL идут на новейших
    библиотеках, а в образе — старые; job в CI на образе airflow/etl.
  - CI: service-integration (etl) каждый раз тянет cp-schema-registry (~1 ГБ) — кэш или облегчённый registry; mypy, ruff format и
    eslint сделать блокирующими (B17).
  - Тесты: сервисные integration-наборы campaign_manager/recommendation_api/transaction_listener на самописном DDL, без JWT/lifespan
    и не в CI; пороги покрытия не измеряют денежный путь (listener — только `app.notification`, mobile_api — без `mobile.py`,
    rec_api без `api/recommendations.py`, cm без campaigns/analytics/ab_testing/scheduling); нет юнит-smoke продюсера zstd;
    Playwright-тест «ML-лимиты сохраняются через PUT» PUT не отправляет.
  - Сидер: нет advisory lock, `cashback_campaigns.name` без UNIQUE; PAUSED/COMPLETED демо-кампании не реактивируются
    (6/7 падает при росте `--users`).
  - Фронт: Toast запускает таймер только при монтировании; B46 проверен только против стаба (окно дат B25 может отклонить
    активацию); `@ts-nocheck` в Campaigns.tsx/App.tsx (B15).
  - compose: `airflow users create … || true` скрывает ошибки; DAG-и создаются на паузе; старт rec_api блокируется ~2 мин,
    если MLflow недоступен (B40).
- ✅ **Этап G (B47):** POSTGRES_DSN в Helm не URL-кодируется; `Chart.lock` в .gitignore; предупреждение
  `skipped value for kafka.config`; сабчарты на замороженных образах bitnamilegacy (kafka 3.6.1 + zookeeper из чарта clickhouse),
  тогда как compose — apache/kafka 3.7.2: перейти на Strimzi/официальные образы или управляемые сервисы.

## 6. Найдено при выполнении этапа B (добавлено в следующие этапы)

Источник — security-ревью этапа B (authn / authz / deploy).

- ✅ **Этап F:** публичные дефолты UI инфраструктуры, опубликованных на хосте: `AIRFLOW__WEBSERVER__SECRET_KEY=please-change-me`
  (ключ подписи сессий Airflow, :8080) и `AIRFLOW_ADMIN_PASSWORD=admin` в `.env.example`, `GF_SECURITY_ADMIN_PASSWORD: admin`
  у Grafana (:3001). `make env` их не трогает (заполняет только пустые значения). Сделать их пустыми в `.env.example`, добавить
  в `ENV_KEYS`/`ENV_PASSWORDS` и требовать в compose (`${…:?run make env}`) — вместе: новый ключ сессий при входе `admin/admin`
  ничего не даёт. ADR-0013 сознательно вывел эти UI за рамки этапа B.
- ~~**Этап G (B47):** `scripts/helm-package.sh` запускает `helm template` без значений~~ — ✅ исправлено сразу после этапа B
  (одноразовые значения, как `HELM_SECRETS`); там же нижняя граница `uvicorn>=0.31.0` — CIDR в `FORWARDED_ALLOW_IPS`.

Из финального критика этапа B (вердикт — одобрено; всё ниже — низкая серьёзность):

- ✅ **Этап F (безопасность, остаток):** пароли, которые задаёт админ (`POST/PATCH /auth/users`), — минимум 6 символов, без проверки
  по списку слабых и без `must_change_password`; политика «≥12, не email, не дефолт» действует только в `/auth/change-password`.
- ✅ **Этап F:** через публичный nginx-прокси `/api/campaigns/` доступны `/metrics`, `/docs`, `/openapi.json` campaign_manager;
  прокси `/api/recommendations/` больше не нужен браузеру (rec_api — только сервисные токены); 502 mobile_api раскрывает
  внутренний URL rec_api. Закрыть в nginx и ingress.
- ✅ **Этап F (тесты):** гейты покрытия не считают код безопасности: mobile_api меряет только `app.clients`/`app.mcc_registry`
  (вне — `app/security.py`, `app/api/mobile.py`, `app/config.py`), rec_api исключает `app/api/recommendations.py`, `app/config.py`,
  `app/feature_store.py`. Код покрыт тестами, но цифры 94%/92% его не включают — расширить `source`/убрать `omit`.
- ✅ **Этап F (тесты):** `services/campaign_manager/tests/integration/test_campaigns_crud.py` сломан ещё до этапа B и не в CI.
- **Позже (архитектура ключей):** mobile_api и campaign_manager делят `SERVICE_JWT_SECRET` и могут подписать `iss` друг друга —
  ключ на издателя или асимметричные ключи; ротация с `kid` и окном перекрытия; отзыв customer-токенов; refresh-токен из
  `localStorage` в httpOnly-cookie; `fam` в access/sse-токенах, чтобы logout и обнаружение повтора гасили и текущий access (сейчас
  живёт до 15 мин — по контракту).

---

## 7. Найдено при выполнении этапа C (добавлено в следующие этапы)

Источник — ревью этапа C (деньги / данные) и финальный критик (вердикт — одобрено).

- **Этап C+ (деньги, остаток):** ~~покупка, обработанная после истечения TTL ключа оффера (лаг консьюмера, долгий сбой
  Postgres), получает `no_offer` и не оплачивается — нужен fallback listener-а на неоплаченный ACCEPTED-оффер в Postgres
  или запас TTL в mobile_api~~ — ✅ §12. ~~Ночная сверка `SUM(accruals)` ↔ `budget_spent` и поиск ACCEPTED-офферов без ключа и
  начисления~~ — ✅ §13. ~~Верхняя граница `transaction_date` (покупки «из будущего» — DLQ/skip с допуском на рассинхрон часов)~~ — ✅ §35.
- ~~**Этап E:** R7 при отсутствии `ml_limits:snapshot` пропускает правило — после сброса Redis при лежащем campaign_manager
  kill-switch открыт; сделать fail-closed или fallback на снимок из PG. rec_api выбирает лучшую кампанию по MCC с
  `p_amount NULL` и лишь затем применяет R2 — передавать известную сумму в `eligible_campaigns` (остаток B42).~~ — ✅ этап E:
  fallback на `ml_limits` из Postgres; сумма и канал передаются в `eligible_campaigns`.
- ✅ **Этап E → F:** ETL должен заполнять `users.rfm_score` — вне демо кампании с RFM-фильтром никому не платят (не сделано
  на этапе E, см. §9).
- **Этап F** (сделано: Redis-клиенты; остальное — §10)**:** outbox для `cashback.accrued` (✅ §12); лимит повторов/parking-топик для «ядовитых» сообщений (✅ §18); инструмент повтора DLQ (✅ §14);
  RF DLQ > 1 вне демо. Redis-клиенты — один повтор на протухшем соединении из пула (accept в mobile_api отвечает 503
  сразу после рестарта Redis). Дневной лимит — по UTC, а не по часовому поясу банка; решить, нужны ли «банковские» сутки (✅ по Москве, §16).
- **Этап G** (решено иначе, §11)**:** порядок раскатки 009 закрепить в инструментах деплоя (helm-hook/Job миграции после нового listener-а), а не
  только в runbook; 009 держит ACCESS EXCLUSIVE до COMMIT — нужно «тихое окно».
- **Данные:** `DELETE FROM users` по-прежнему каскадно удаляет журнал начислений пользователя (FK пользователей не меняли) —
  решить между хранением журнала и правом на удаление (GDPR); эндпоинт разархивации; advisory lock в сидере;
  `scripts/seed_recommendations.py` не использует `eligible_campaigns` (пишет только ML-метки — задокументировать или выровнять).

## 8. Найдено при выполнении этапа D

- **Выплата кэшбэка (PENDING → PAID).** *Сделано, §15.* Статус PAID ставит только сидер: в контуре нет шага, который переводит начисление
  в выплаченное. Мобильный баланс делит сумму на «в ожидании» и «выплачено», воронка — на «совершили транзакцию» и
  «получили кэшбэк». Нужно бизнес-правило (срок холда, ежемесячная выплата) и задача планировщика под ним; до тех пор
  этап воронки `cashback_paid` помечается `pending`.
- **Канал фактической доставки.** После B29 канал строки показа — `IN_APP` (боевую выдачу вызывает только mobile_api).
  Push/e-mail/SMS отправляет пайплайн уведомлений transaction_listener по событию `recommendations.created`, но канал,
  которым он доставил оффер, нигде не записывается: «Эффективность каналов» видит только `IN_APP`. Событие теперь несёт
  `recommendation_id` — следующий шаг: пайплайн отмечает канал доставки у этой строки (или пишет отдельный журнал доставок).
- **Смена email администратора.** `PATCH /auth/users/{id}` email не принимает (это логин); в live-форме поле только для
  чтения (B51). Если смена логина нужна — отдельный эндпоинт с повторной проверкой и отзывом сессий (`token_version`).
- **B51, «роль с правом `users` видит мок-страницу»** закрыто ещё на этапе B (`canManageUsers` по правам сессии);
  на этапе D — только оставшийся путь: live без права → отказ, а не мок-список.

## 9. Найдено при выполнении этапа E

- **Решения продукта по B52 (не сделано).**
  - ✅ *R1 «исключённые категории»* — клиент исключает их сам, §21. Было: правило есть, но `excluded_mccs` заполнять
    нечем: в схеме нет ни пользовательских исключений, ни согласий по категориям (у 5921 «Алкоголь» в витрине
    mobile_api написано «только при наличии согласия», а согласие — одно, `personalised_cashback`).
  - ✅ *A/B в serving* — вариант меняет порядок и число предложений, §27. Было: назначения (`ab_assignments`) и события
    пишет только сидер: выдача не знает, в каком варианте
    клиент, и `strategy_class` варианта ни на что не влияет. Нужно решить, что меняет вариант (модель, top-K, правила) —
    тогда назначение по хэшу `user_id` в rec_api и запись события показа.
  - *Доставка push/e-mail/SMS.* rec_api кладёт в событие фиксированные `allowed_channels` без контактов, поэтому
    пайплайн уведомлений всегда выбирает in-app (push требует `push_token`, e-mail — адрес). Нужны контакты и
    предпочтения клиента (источник — банк) и ключи FCM/SMTP; затем — запись канала доставки у строки показа (§8).
- **Входящие in-app.** Список в Redis (не больше 50, TTL 7 дней), только чтение: «прочитано» отличает клиент, отвеченные
  и просроченные офферы отфильтровываются при чтении по Postgres. Если нужна отметка «прочитано» на сервере — отдельный
  ключ с курсором.
- **Раскатка 011.** Миграция 011 — до нового mobile_api: его отклик пишет `snoozed_until`. Старый mobile_api на схеме 011
  работает (колонка nullable), но его задачи SNOOZE в памяти теряются, как и раньше; sweep EXPIRED начинает работать с
  новым mobile_api. Интеграционный набор mobile_api теперь накатывает настоящие миграции (alembic + psycopg2 в CI).
- **SSE-событие `stats`.** `accepted_delta` теперь — число принятых офферов (раньше — начислений), добавлено
  `accrued_delta`. Фронтенд событие только как сигнал «перечитать кампании» использует — поля не читает.
- **Справочник MCC.** 5999/5045/5600/5251/5122 заменены на 5311/5732/5651/5814/5942. Кампании, уже созданные на старых
  кодах, в БД остаются как есть (их никогда не рекомендовали) — перевести или архивировать вручную.
- **ml_training: окружение.** MLflow 2.13 с sqlite-бэкендом не импортирует реестр на SQLAlchemy 2.1
  (`FallbackAsyncAdaptedQueuePool`), без `setuptools` — на `pkg_resources`; у ml_training нет lock-файла, поэтому
  свежая установка может сломаться в любой момент. Нужен `requirements.lock` (как у rec_api) и верхние границы.
  Интеграционный тест промоушена использует file-реестр. **✅ §29**
- **MLflow stages.** Реестр живёт на стадиях (`Production`/`Archived`), которые MLflow объявил устаревшими с 2.9 — при
  переходе на MLflow 3 переписать на алиасы (`champion`/`previous`), промоушен и ModelWatcher вместе.

## 10. Найдено при выполнении этапа F

**Не сделано, перенесено:**
- **Kafka, надёжность денег.** ~~Нет outbox для `cashback.accrued` (начисление в Postgres и событие — не атомарны)~~ — ✅ §12.
  ~~Нет лимита повторов с parking-топиком для «ядовитых» сообщений~~ (✅ §18) ~~и инструмента повтора DLQ~~ (✅ §14); RF DLQ — 1.
- ~~**ETL, карантин.** `dead_letter_*`, `rejected_*`, `ch_rejected_*.jsonl` пока возвращают в загрузку вручную.~~ — ✅ §14.
- **mobile_api.** Redis-вызовы внутри PG-транзакции ограничены тайм-аутом, но `SET LOCAL
  idle_in_transaction_session_timeout` и ожидание `_background_voids` при остановке не добавлены.
- **Сборки.** У `ml_training` нет lock-файла (§9); образ ETL закреплён не полностью и не собирается в CI; service-integration
  каждый раз тянет cp-schema-registry (~1 ГБ).
- **Сидер.** Нет advisory lock, `cashback_campaigns.name` без UNIQUE: два одновременных запуска создадут дубли.
- **Фронт.** `tsconfig` остаётся с `strict: false` — следующий шаг после снятия `@ts-nocheck`; компоненты
  `src/features/*/ui/*` ни на одной странице не используются.

**Нужны решения:**
- ✅ **Сутки дневного лимита** — по UTC. Нужны ли «банковские» (по Москве)? Да, §16.
- **Push.** Адаптер шлёт в FCM legacy API (`/fcm/send`), который Google отключил, а Helm передаёт ключ
  под именем `FCM_SERVER_KEY`, хотя сервис читает `FCM_TOKEN`. Вместе с контактами клиентов (§9) нужен переход на HTTP v1.

**Раскатка:**
- `.env`, созданный раньше, надо дополнить вручную: `AIRFLOW__WEBSERVER__SECRET_KEY`, `AIRFLOW_ADMIN_PASSWORD`,
  `GRAFANA_ADMIN_PASSWORD` — без них compose не стартует. `make env` существующий файл не меняет: перечисляет, чего не
  хватает, и предупреждает о публичных значениях.
  Пароль Grafana действует только при создании тома; в старом томе меняется через `grafana cli admin reset-admin-password`.
- mobile_api отвечает 409 на второй принятый оффер в той же категории, пока первый действует, — клиент должен это показать.
- DAG `cashback_daily_etl` включается сразу после создания; часы активности OST — по `OST_TIMEZONE` (`Europe/Moscow`).
- `/metrics`, `/docs`, `/openapi.json` и `/api/recommendations/` снаружи закрыты: Prometheus должен ходить внутри сети.

**Как проверено.** CI на GitHub зелёный (прогон 51123572391 на `1fd793b`): lint, mypy, unit с порогами покрытия,
интеграционные наборы сервисов и миграций в контейнерах, `tests/integration`, Playwright, дрейф типов OpenAPI. До него все
завершённые прогоны этой ветки, начиная с этапа D, были красными: `test_bre_rules.py` ждал запись Redis внутри `evaluate`
и отстал от кода ещё в `c25f163` (25.10), с этапа E к нему добавился `test_recommendation_flow.py`; в двух прогонах падал
`ruff check`. Не запускались: compose-стек целиком (nightly, `tests/e2e`), инициализация Airflow, сборка образов (только на
ветке по умолчанию), Helm с сабчартами.

## 11. Найдено при выполнении этапа G

Чарт проверен на настоящем кластере (kind, Kubernetes 1.31): `scripts/k8s-smoke.sh` ставит релиз с нуля, сеет данные,
обучает первую модель, проходит e2e денежного пути, повторяет `helm upgrade --atomic`, проверяет UI, API и SSE через
ingress и прогоняет `cashback_daily_etl`. В CI — `k8s-smoke.yml`: раз в сутки и при изменении чарта, миграций, Dockerfile.
Compose-стек целиком (без Airflow) прошёл `nightly-smoke` на `4ff6dd1` — прогон 51167143965, запущен вручную.

**Исправлено сверх B47**
- `imagePullSecrets`, `nodeSelector`, `tolerations` получал только recommendation-api.
- В чарте не было логина и пароля ClickHouse; пароль Redis не попадал в `REDIS_URL`; ключ `FCM_SERVER_KEY` никто не читал
  (сервис ждёт `FCM_TOKEN`).
- NetworkPolicy пускала наружу только к подам кластера: управляемые Postgres, Redis и Kafka были недоступны.
- HPA и `replicas` спорили: каждый `helm upgrade` сбрасывал масштаб.
- `/data/ml-artifacts` и `/tmp/sent_emails` принадлежат root, а поды идут от uid 1000.
- SSE-токен из `?token=` попадал в access-лог контроллера.
- `alembic` падал, если в пароле был символ, который в URL кодируется через «%».
- Проба готовности — 1 с по умолчанию, а сервис ждёт каждую зависимость до 2 с: пока recommendation-api молчал, из-под
  нагрузки выпадал и mobile-api, хотя с B40 он ему не обязателен. Нашёл смоук на раннере GitHub: там NetworkPolicy
  применяется, и соединение не отклоняется, а висит.
- У фронта не было `.dockerignore`: в контекст уходило 260 МБ, `COPY . .` затирал установленные `node_modules`.

**Порядок раскатки.** Чарт всегда накатывает схему до новых подов, старые поды при этом работают. Значит, миграции должны
быть совместимы с предыдущим релизом. Миграция 009 требует обратного порядка (сначала listener), поэтому для уже
работающей БД со схемой до 009 остаётся ручной порядок из §7. Чарт до этапа G не поднимался, таких кластеров быть не должно.

**Осталось**
- **ingress-nginx закрыт** проектом Kubernetes в марте 2026: ни релизов, ни исправлений безопасности. Чарт держится на его
  аннотациях. Для демо годится; для публичного кластера нужен другой контроллер или Gateway API — это решение владельца.
- ✅ Kafka — только PLAINTEXT, ClickHouse — только HTTP: управляемая Kafka с аутентификацией не подключалась. Сделано, §45.
- Внутри релиза NetworkPolicy разрешает всё: любой под чарта достаёт до любого другого и до хранилищ.
- Prometheus и Grafana чарт не ставит, Pushgateway — внешний адрес (`config.pushgatewayUrl`).
- external-secrets проверен рендером и сравнением DSN с inline-режимом, но не с настоящим оператором.

## 12. Остаток по деньгам: запоздавшие покупки и событие о начислении

Миграция 012, подробности — [ADR-0014](adr/0014-money-integrity.md).

**Исправлено**
- **Запоздавшая покупка.** Покупка, сделанная вовремя, но обработанная позже, не оплачивалась в трёх случаях: ключ оффера в
  Redis истёк (`no_offer`), ключ занял следующий оффер (`accepted_after_purchase`), планировщик уже завершил кампанию
  (`not_eligible`). Теперь listener ищет в Postgres оффер, который действовал в момент покупки, а кампания, дошедшая до
  `end_date`, платит за покупки до этой даты. Оплатить дважды нельзя: поиск только выбирает оффер, все правила
  `AccrualEngine` прежние.
- **Событие `cashback.accrued`.** Пишется в `event_outbox` в транзакции начисления и уходит в Kafka отдельным циклом.
  Доставка «хотя бы один раз»: SSE-мост campaign_manager отбрасывает повторы по `accrual_id`. Если очередь стоит дольше
  5 минут, срабатывает алерт `OutboxStuck`.
- Для старта transaction_listener Kafka больше не нужна: каждый клиент Kafka живёт в своём перезапускаемом цикле.

**Не изменилось.** Досрочно завершённая, приостановленная или архивная кампания не платит и за прошлые покупки. Кампании,
завершённые до миграции 012, тоже: у них неизвестно, дошли ли они до конца.

**Порядок раскатки.** Миграция 012 → transaction_listener; mobile_api — в любой момент. Старый listener на схеме 012 работает,
новый без таблицы `event_outbox` не начисляет, а повторяет. Перед откатом схемы остановить новый listener и дождаться пустой
`event_outbox`.

**Осталось**
- **Потерянный ключ и свежая покупка.** После сброса Redis покупка моложе 60 с по-прежнему `no_offer`: в Postgres listener
  спрашивает только о запоздавших. Такие покупки теперь находит ночная сверка — §13.
- ✅ **Дневной лимит для покупки, опоздавшей на дни.** Сравнивался с тратами за все дни начиная с дня покупки, и при тугом
  лимите был возможен отказ. Теперь — только с тратами своего дня, §16.
- Верхняя граница `transaction_date` — как в §7 и §10. Лимит повторов — сделан, §18. Перевод начислений в PAID — сделан, §15.
- `offer.accepted` (mobile_api) — без outbox: событие кормит только счётчик на дашборде.

## 13. Ночная сверка

Миграция 013, порядок разбора находок — README, раздел «Ночная сверка».

**Сделано**
- **Покупки без положенного кэшбэка.** Задача `find_unpaid_purchases` в DAG `cashback_daily_etl` сопоставляет покупки из
  ClickHouse с принятыми неоплаченными офферами по тем же правилам, что и движок начислений (`eligible_campaigns`,
  `calculate_cashback`, дневной лимит, бюджет). Находки — в таблице `unpaid_purchases`, алерт `UnpaidPurchasesFound`.
- **Бюджет ↔ журнал.** Планировщик campaign_manager раз в час сравнивает `budget_spent` с суммой начислений, алерт
  `BudgetLedgerMismatch`. Один запрос — один снимок: начисления «в полёте» расхождения не дают.
- **Оплата находок.** `python -m app.unpaid list | pay` в transaction_listener: начисляет `AccrualEngine` по обычным
  правилам и один раз, повтор события в Kafka не нужен. Что платить, решает человек.
- **Демо-данные.** Покупки сидера попадали в ClickHouse мимо движка: сверка сообщила бы о 27 неоплаченных на 1000 клиентов.
  Теперь сидер начисляет за них по правилам движка, находок — 0.

**Порядок раскатки.** Миграция 013 → ETL и campaign_manager. Без неё падают только задача сверки и экспорт её метрики.
Стенд со старыми демо-данными: повторный `make seed-demo` доначислит за их покупки.

**Осталось**
- **Автоматическая оплата.** Решение продукта: сверка знает только нынешние статус кампании, согласие и RFM, поэтому находка
  может быть ложной.
- **Чего сверка не видит.** Строк из карантина ETL, пока их не загрузят (§14); покупок, для которых бюджет или дневной лимит уже выбран. Если ETL
  не отработал, не будет и сверки.
- `make seed-history` пишет историю в ClickHouse мимо движка: запущенный после принятия офферов, он даст ложные находки.
- Удаление клиента каскадом удаляет его начисления, а `budget_spent` не меняется: `BudgetLedgerMismatch` сработает.

## 14. Отложенные покупки: DLQ начислений и карантин ETL

Миграция 014, порядок разбора — README, раздел «Отложенные покупки».

**Исправлено**
- **Отложенная покупка пропадала через 7 дней.** Топик `transactions.accrual.dlq` создавался со сроком хранения брокера по
  умолчанию, хотя в нём единственная копия покупки. Теперь он бессрочный; уже созданный топик нужно перенастроить один раз.
- **О DLQ никто не узнавал.** Добавлен алерт `PurchasesDeadLettered`.

**Сделано**
- **Начисления.** `python -m app.dlq list | replay | close` в transaction_listener: сообщение проходит тот же код, что и в
  потоке, второй раз покупка не оплачивается. Разобранное помнит таблица `dead_letters_closed`.
- **ETL.** `python -m app.quarantine list | replay | close` в контейнере Airflow: декодирование, проверка и загрузка — те же,
  что в DAG, повторной вставки нет. Разобранное переезжает в `resolved_*.jsonl`. Признаки RFM и ночная сверка увидят
  загруженное в следующем запуске DAG'а.

**Порядок раскатки.** Любой: без миграции 014 не работает только `app.dlq`.

**Осталось**
- ✅ **Отбраковка валидатора не видна** — алерт `EtlRecordsSetAside`, §19.
- ✅ **Staging не чистится** — задача `clean_staging`, §19.
- ✅ **Сообщения, на которых listener повторял бесконечно** — откладываются в DLQ, §18.
- RF DLQ > 1 вне демо — как в §10.

## 15. Выплата кэшбэка

Миграция 015, правило и настройка — README, раздел «Выплата».

**Сделано**
- **PENDING → PAID.** Кэшбэк выплачивается 1-го числа месяца, следующего за месяцем покупки (решение владельца проекта):
  планировщик campaign_manager меняет статус и пишет время в `paid_at`. Перевода на счёт в проекте нет.
- **Время покупки в журнале.** Движок начислений пишет его в `transaction_at`: раньше было только время начисления, а
  покупка 31-го числа, обработанная 1-го, ушла бы на месяц позже.
- **Алерт** `CashbackPayoutFailing` — выплата упала больше одного раза за три часа (заменён, §34).
- **Демо-данные.** Сидер ставил PAID случайно, 70 % начислений. Теперь — по тому же правилу.

**Порядок раскатки.** Миграция 015 → transaction_listener и campaign_manager: без неё новый listener не начисляет, а
повторяет. Первый запуск сразу отметит выплаченным кэшбэк за все прошлые месяцы.

**Осталось**
- ✅ **Часовой пояс.** Месяц выплаты считается по Москве, а дневной лимит кампании считался по UTC — исправлено, §16.
- **Перевод денег.** Нужны счёт клиента и интеграция с банком: поручение, подтверждение, повтор при отказе.
- ✅ **Возврат покупки.** События о возврате не было — теперь есть, §26.
- ✅ **Уведомление о выплате** клиенту не отправлялось — теперь приходит в приложении, §17.
- **Воронка.** Покупки текущего месяца ещё не выплачены: шаг «Получили кэшбэк» показывает только прошлые месяцы, а пока их
  нет — «ждёт данных». Демо-покупкам не больше 30 дней: стенд, засеянный 30–31-го числа, выплат почти не покажет.

## 16. Дневной лимит по московским суткам

Миграция 016, решение — ADR-0014.

**Сделано**
- **Сутки — по Москве.** Они начинались в полночь UTC, то есть в 3 часа ночи по Москве. Начало суток задано в одном месте,
  в SQL-функции `cashback_day_start`: её вызывают `eligible_campaigns` и `GET /campaigns/{id}/budget`.
- **Лимит считается по дню покупки**, а не по дню начисления. Покупка, опоздавшая на несколько дней, сравнивается только
  с тратами своего дня и не занимает сегодняшний лимит. То же при оплате находок сверки и повторе отложенных покупок.
- **Покупка «из будущего»** (часы продюсера) относится к дню, когда её начислили: обойти сегодняшний лимит ею нельзя.
  С датой дальше 5 минут вперёд она больше не начисляется, §35.
- **Индекс** `ix_accruals_campaign_day` заменён на `ix_accruals_campaign_purchase_day`: расход дня читается по индексу.

**Порядок раскатки.** Миграция 016 → campaign_manager: без неё эндпоинт бюджета отвечает 500. Правило меняется у всех
сервисов сразу, вместе с миграцией. Индекс строится под блокировкой записи в журнал: начисления это время ждут.

**Осталось**
- **Выплаты за день обработки.** Опоздавшие покупки расходуют лимит своего дня, поэтому за один день кампания может
  начислить больше дневного лимита. Общий бюджет по-прежнему не превышается.
- **Начисления до миграции 015** не знают времени покупки и относятся к дню начисления.
- **Часовой пояс лимита не настраивается**, в отличие от пояса выплаты: чтобы его сменить, нужна миграция.

## 17. Уведомление о выплате

Решение — ADR-0014, раздел «Payout».

**Сделано**
- **Сообщение в приложении.** `GET /v1/mobile/notifications/{user_id}` отдаёт `cashback_paid`: одно на месяц выплаты, с
  общей суммой и числом покупок, за текущий и прошлый месяц. Новые сообщения — первыми, вперемешку с офферами.
- **Источник — журнал начислений**, а не очередь: сообщение не теряется со сбросом Redis, не приходит дважды, а
  опоздавшая покупка увеличивает его сумму и время.
- **Настройка** `CASHBACK_PAYOUT_TIMEZONE` теперь нужна и mobile_api (compose и Helm передают её сами).

**Порядок раскатки.** Нужна миграция 015: без неё входящие отвечают 500. Новых миграций нет. У элементов списка появилось
поле `type`, а у сообщения о выплате нет полей оффера: приложение, которое ждёт в списке только офферы, нужно обновить
раньше mobile_api.

**Осталось**
- **Push, e-mail и SMS** о выплате не отправляются: нет контактов клиентов и ключей (§9).
- **При недоступном Redis** входящие целиком отвечают 503, сообщение о выплате тоже не видно.

## 18. Застрявшая покупка

Решение — ADR-0014, раздел «Kafka delivery».

**Найдено.** Непредвиденную ошибку на одной покупке listener повторял бесконечно, и все покупки за ней в той же партиции
ждали. Повтор останавливал и остальные партиции: пауза между попытками была общей.

**Сделано**
- **Лимит попыток.** После пяти неудач подряд, около 15 секунд, покупка уходит в DLQ с пометкой `unexpected`, traceback — в
  логе. Остальные идут дальше, срабатывает `PurchasesDeadLettered`, вернуть её можно через `app.dlq replay`.
- **Ждёт только своя партиция.** Остальные в это время обрабатываются без пауз.
- **Сбой инфраструктуры не считается.** Недоступные Postgres, Redis, Kafka и Schema Registry, тайм-ауты, взаимные
  блокировки и ещё не накатанная миграция по-прежнему повторяются без ограничения и ничего не откладывают.
- **`app.dlq replay --all`** останавливался на первой же непредвиденной ошибке, теперь — только на сбое инфраструктуры.

**Порядок раскатки.** Любой: миграций нет. Число попыток — `UNEXPECTED_ERROR_ATTEMPTS`.

**Осталось**
- **Ошибка, похожая на сбой.** Если одна покупка всегда заканчивается тайм-аутом, listener ждёт, как при настоящем сбое.
  Это видно по отставанию группы (`KafkaConsumerLagHigh`) и логу `accrual_retry`.

## 19. Карантин ETL: алерт и очистка тома

Миграция 017, порядок разбора — README, раздел «Отложенные покупки».

**Найдено**
- **О карантине ETL никто не узнавал.** Красный прогон на `check_quarantine` виден только в Airflow, а отбракованное
  валидатором не делало прогон и красным. Этих покупок нет в аналитике, признаках модели и ночной сверке.
- **Файлы не удалялись**, и том ETL (5 ГиБ в чарте) рано или поздно заполнился бы, а загрузка остановилась.

**Сделано**
- **Алерт `EtlRecordsSetAside`** по каждому виду карантина. Число записей DAG и команды `app.quarantine` пишут в таблицу
  `etl_quarantine_open`, campaign_manager отдаёт его метрикой. Повторные доставки не считаются.
- **Очистка.** Задача `clean_staging` удаляет через 30 дней загруженные пачки, `resolved_*` и файлы из одних повторов. Она
  ничего не ждёт: на заполненном томе остальные задачи падают, а место освободить всё равно нужно.
- **Не удаляется** неразобранный карантин и пачки запусков, которые не зафиксировали offset'ы: когда Kafka уже удалила
  сообщения, другой копии покупок нет. Для этого в манифесте появилась отметка `committed_at`.

**Порядок раскатки.** Миграция 017 → ETL и campaign_manager. Без неё прогон ETL красный на `report_quarantine`, но покупки
загружаются. На стенде со старыми записями в карантине алерт сработает после первого же запуска DAG.

**Осталось**
- ✅ **Упавший или пропущенный прогон DAG** — алерт `EtlStageOverdue`, §20.
- **Пачки, загруженные до этой версии**, очистка не трогает: README предлагает удалить их один раз вручную.

## 20. Ночной запуск ETL: алерт

Миграция 018, что делать по алерту — README, раздел «Ночной запуск ETL».

**Найдено.** Упавший или не начавшийся запуск ETL был виден только в Airflow. Аналитика, признаки модели и ночная сверка
при этом молча отставали, а после 7 дней простоя Kafka стирала покупки, которых ETL ещё не прочитал.

**Сделано**
- **Отметки об успехе.** Пять этапов DAG (`load`, `features`, `reconcile`, `quarantine`, `cleanup`) пишут время в
  `etl_stage_success`, campaign_manager отдаёт его метрикой `etl_stage_last_success_timestamp_seconds`.
- **Алерт `EtlStageOverdue`** — отметке больше 26 часов. Причина неважна: упавший этап, не дошедшая очередь и остановленный
  Airflow выглядят одинаково. Строки создаёт миграция, поэтому виден и ETL, который не запускался ни разу.
- **Загрузка не зависит от Postgres.** Отметку `load` ставит отдельная задача после фиксации offset'ов.

**Порядок раскатки.** Миграция 018 → ETL и campaign_manager. Без неё прогон ETL красный, но покупки загружаются. Если ETL
отключён (`etlWorker.enabled: false`), алерт сработает через 26 часов после миграции: заглушите его в Alertmanager.

**Осталось**
- **Порог 26 часов** рассчитан на запуск раз в сутки: если поменять расписание DAG, правило нужно поправить вместе с ним.
- ✅ **Переобучение модели** (CronJob раз в неделю) такой отметки не ставило: о пропущенном обучении алерта не было, §23.

## 21. Отказ клиента от категорий (R1)

Миграция 019, запросы приложения — README, «Отказ от категорий». Решение: категории исключает сам клиент.

**Найдено.** Правило R1 «не предлагать исключённые категории» было в коде, но никогда не срабатывало: задать их было негде.

**Сделано**
- **Запросы в mobile_api:** список категорий с отметкой, отказаться, вернуть. Отказы лежат в `user_category_exclusions`.
- **Новые предложения.** recommendation_api читает отказы тем же запросом, что и кампании, поэтому отказ действует сразу.
  Исключённая категория не тратит лимиты показов. На странице «ML-объяснения» её тоже нет.
- **Уже созданные предложения** скрываются из напоминаний и уведомлений, но не закрываются: клиент вернёт категорию —
  появятся снова, если срок не истёк.
- **Принятые предложения** действуют. Поэтому проверки нет в `eligible_campaigns`: по ней идёт и начисление.

**Порядок раскатки.** Миграция 019 → recommendation_api и mobile_api. Без неё recommendation_api не отдаёт ни одного
предложения.

**Осталось**
- ✅ **Алкоголь, табак и азартные игры** предлагались всем, хотя в приложении стояло «Только при наличии согласия на
  категорию». Теперь не предлагаются никому, §22.
- **Экрана в приложении нет:** в проекте только серверная часть.
- ✅ **Охват кампании** в админке отказов не учитывал — §24.

## 22. Алкоголь, табак и азартные игры

Решение: кэшбэк по MCC 5921, 5993 и 7995 не предлагается никому.

**Найдено.** В приложении у этих категорий стояло «Только при наличии согласия на категорию», но такого согласия в проекте
нет. Алкоголь был и в списке популярных категорий, который видит каждый новый клиент.

**Сделано**
- **Рекомендации.** Категорий нет среди кандидатов, даже если модель ставит их выше всех; их места занимают следующие.
- **Приложение.** Их нет в списке категорий. Предложения, созданные раньше, скрыты из напоминаний и уведомлений и истекут
  сами. Названия остались: они нужны в истории начислений.
- **Кампании.** Создать кампанию с такой категорией нельзя, ответ 422. В мастере админки их и не было, путь был только
  через API.
- **Принятые предложения** действуют, кэшбэк по ним начислится.

**Порядок раскатки.** Любой: миграций нет.

**Осталось**
- **Старые кампании** на эти категории, если их создавали через API, остаются в базе. Клиентам они не показываются, их
  можно завершить или отправить в архив.
- **Покупки** в этих категориях по-прежнему входят в аналитику и признаки модели, то есть влияют на остальные рекомендации.
- **Другие коды** (бары 5813, лотереи, казино) в словарь модели не входят и не предлагались. Если словарь расширят, список
  запрета нужно пересмотреть.

## 23. Переобучение модели: алерты

Миграция 020, что делать по алертам — README, раздел «Переобучение модели».

**Найдено.** Модель переобучает CronJob раз в неделю. Если он упал, не запустился или проверка качества забраковала новую
модель, рекомендации молча работали на старой. Метрики обучения уходят в Pushgateway, а его чарт не ставит.

**Сделано**
- **Отметка об обучении.** `train-all` пишет в `ml_training_status` время, исход и признак брака; campaign_manager отдаёт
  их метриками `ml_training_last_timestamp_seconds` и `ml_training_rejected`.
- **Алерт `ModelTrainingOverdue`** — отметке больше 8 дней. Строку создаёт миграция, поэтому виден и CronJob, который не
  запускался ни разу.
- **Алерт `ModelRejected`** — модель обучена, но забракована; причина в подписи. «Не лучше действующей» браком не
  считается: это обычный исход, в работе остаётся прежняя модель.
- **Сбой записи отметки** обучение не роняет: Job повторил бы его целиком ради одной строки.

**Порядок раскатки.** Миграция 020 → ml_training и campaign_manager. Без неё модель обучается, но отметки нет. Если
обучение отключено (`mlTraining.enabled: false`), алерт сработает через 8 дней после миграции: заглушите его.

**Осталось**
- **Порог 8 дней** рассчитан на запуск раз в неделю: если поменять `mlTraining.schedule`, правило нужно поправить вместе с
  ним. В docker-compose расписания нет, там алерт напоминает о ручном `make train-models`.
- **Продвижение в интерфейсе MLflow** отметку не меняет: `ModelRejected` горит до следующего обучения.

## 24. Честный охват кампании

**Найдено**
- **Мастер кампании складывал размеры сегментов.** RFM-фильтр и согласия на число не влияли, хотя без согласия клиент
  предложение не получит.
- **API охвата считал наугад:** «каждый RFM-фильтр оставляет 70 % клиентов». Интерфейс его не вызывал.
- **Нетронутые ползунки RFM 1–5 отсекали новых клиентов.** Мастер отправлял границы 1 и 5, а у нового клиента квантиля ещё
  нет, поэтому кампания «для всех» ему не доставалась.
- **«Охват» запущенной кампании был числом показов:** клиент, которому предложили пять раз, считался за пятерых.
- **`/campaigns/applicable/{user_id}`** показывал категории, от которых клиент отказался, и те, что не предлагаются никому.

**Сделано**
- **`GET /campaigns/audience/estimate`** считает клиентов в Postgres по тем же правилам, что `eligible_campaigns`: сегмент,
  последнее согласие, RFM. Вычитает тех, кто отказался от всех категорий кампании. Отвечает и причинами: нет согласия, вне
  RFM-фильтра, отказались. Клиент с двумя причинами учтён один раз. Совпадение с `eligible_campaigns` держит тест.
  Параметры изменились: `rfm_min`, `rfm_max`, `mcc_codes` вместо `rfmR/rfmF/rfmM`.
- **Мастер** показывает это число на шаге «Аудитория» и на проверке, с причинами. Если сервер не ответил, видна ошибка с
  «Повторить», а не выдуманное число. В демо-режиме считать не по чему, там остаётся размер сегментов.
- **Диапазон 1–5 — это «без фильтра»:** мастер отправляет пустые границы, новые клиенты участвуют.
- **Охват запущенной кампании** — разные клиенты (`reach` в `/campaigns/{id}/stats`), показы остались в `impressions`.
- **`/campaigns/applicable`** не показывает категории, которых клиент не увидит.

**Порядок раскатки.** Миграций нет. Сначала campaign_manager, потом frontend: старый сервис не знает новых параметров.

**Осталось**
- **Кампании, созданные раньше с RFM 1–5,** новым клиентам по-прежнему не достаются. Черновик исправится при сохранении, у
  запущенных условия не меняются.
- **Охват — оценка на сейчас.** Бюджет, дневной лимит и частоту показов она не учитывает.
- **Скорость:** на 500 тысячах клиентов с четырьмя сегментами из десяти запрос занимает около 1,3 с. Мастер ждёт паузы в
  0,3 с, прежде чем спросить, и отменяет устаревший запрос.

## 25. Дата выплаты для клиента

**Найдено.** Клиент видел в приложении только «ожидает» и «выплачено». Когда придёт ожидающий кэшбэк, `mobile_api` не
говорил, хотя правило есть: 1-го числа месяца, следующего за месяцем покупки.

**Сделано**
- **`GET /v1/mobile/cashback/balance/{user_id}`** отдаёт `upcoming_payouts`: даты и суммы, ближайшая первой. Вместе они
  дают `pending_amount`.
- **`GET /v1/mobile/cashback/history/{user_id}`** — `payout_date` у каждой покупки: будет выплачен или уже выплачен.
- **Правило то же, что у задачи `pay-due-cashback`:** месяц покупки по календарю `CASHBACK_PAYOUT_TIMEZONE`. Время покупки
  с ней сверяет тест.
- **Срок прошёл, а кэшбэк ещё ждёт** (опоздавшая покупка или первый час месяца) — дата сегодня, а не прошлое число.

**Порядок раскатки.** Миграций нет, нужна 015. Новые поля только добавлены, прежнее приложение их не заметит.

**Осталось**
- Если планировщик `campaign_manager` стоит, дата остаётся «сегодня» каждый день. Алерт есть только на сбой самой задачи
  выплаты, на остановленный планировщик — нет. **✅ §34**

## 26. Возврат покупки

**Найдено.** Клиент возвращал товар, а кэшбэк за него оставался: события о возврате в проекте не было. Начисленное
выплачивалось, бюджет кампании оставался потраченным.

**Сделано** (правила — README, «Возврат покупки»; решения — ADR-0014, «Refunds»)
- **Топик `transactions.refunds`** и схема `refund_event.avsc`. Читает `transaction_listener` той же группой, битые
  возвраты откладывает в тот же DLQ, `app.dlq` их показывает и повторяет.
- **Кэшбэк уменьшается пропорционально**, отменённое возвращается в бюджет и дневной лимит. Несколько частичных возвратов
  считаются от исходной суммы, копейки не теряются.
- **Возврат после выплаты** удерживается из следующих выплат клиента. Долг не хранится, а считается по журналу:
  выплаченное (`paid_amount`) минус положенное (`cashback_amount`).
- **Возврат раньше покупки** запоминается и вычитается при начислении.
- **`mobile_api`:** `refund_debt` в балансе, `refunded_amount` и статус `CANCELLED` в истории, сообщение о выплате — на
  полученную сумму.
- **Аналитика и сверка.** Возвращённое — не выручка, возвращённая целиком покупка — не конверсия и не находка сверки.
- **`python -m app.simulator refund`** — возврат на стенде. Сквозной тест денежного пути возвращает покупку двумя частями.

**Порядок раскатки.** Миграция 021 → transaction_listener, campaign_manager, mobile_api, ETL. Прежние версии на новой
схеме работают, но возвратов не видят; новый listener без миграции не начисляет, а повторяет. Топик возвратов listener
создаёт сам.

**Осталось**
- **Оффер возвращённой покупки** клиенту не возвращается: он уже использован.
- **ClickHouse, RFM и признаки модели** возвратов не видят: возвращённая покупка остаётся покупкой. **✅ §30**
- **Долг клиента, которому больше ничего не выплачивают,** не взыскивается. ~~В админке долги не видны~~ — ✅ §36.
- **Сообщения о возврате** в приложении нет, только новые суммы. **✅ §31**

## 27. Работающие A/B-тесты

**Найдено.** Эксперимент ни на что не влиял: назначения и события писал только демо-сидер, а выдача не знала, в каком
варианте клиент. Админка принимала любое имя стратегии и любую метрику.

**Сделано** (правила — README, «A/B-эксперименты»)
- **`recommendation_api` применяет вариант** (`app/experiments.py`): порядок предложений — по модели, по отбору SVD, по
  популярности или по ставке — и их число. Ставка, правила BRE и подбор кампаний от варианта не зависят.
- **Показы и принятия записываются.** Показ — вместе с назначением клиента, принятие пишет `mobile_api` в той же
  транзакции, что и отклик. Событие относится к предложению (миграция 022), повторить его нельзя.
- **Результат — доля клиентов**, принявших хотя бы одно предложение, среди тех, кому их показали. Назначенный без показа
  участником не считается.
- **Идёт один эксперимент.** Второй не запустить, пока первый не остановлен. Эксперимент со сроком останавливает
  планировщик. Черновик прежних версий с неизвестной стратегией не запускается.
- **Сбой эксперимента не мешает выдаче:** клиент получает обычные предложения, в логе — предупреждение.
- **`ml_online_ctr`** не учитывает показы, порядок которых задала не модель: у них `model_version` пуст.
- **Админка:** стратегии и число предложений выбираются, одинаковые варианты не создать.

**Порядок раскатки.** Миграция 022 → recommendation_api, mobile_api, campaign_manager. На демо-стенде эксперимент «LightGBM
vs SVD-baseline» уже запущен: после выката половина его клиентов получит порядок SVD. Не нужно — остановите его в админке.

**Осталось**
- **Принятие после остановки** ещё считается: предложение живёт 7 дней, и показано оно было во время эксперимента.
- **Новые клиенты без признаков** участвуют наравне со всеми, хотя порядок у них задаёт не модель: разница между вариантами
  по модели размывается.
- **ML-объяснения** в админке показывают обычную выдачу, без варианта.
- ~~**Доход и расход бюджета по вариантам** не сравниваются, только доля принявших.~~ Расход — ✅ §37, доход — нет.

## 28. Страница «Операции»

**Найдено.** Покупки без кэшбэка и отложенные покупки разбирали командами внутри контейнеров, а закрывали находки
SQL-запросом. Для этого нужен доступ к серверу, и не оставалось следа, кто и почему начислил или закрыл. Состояние ночных
задач было видно только в Airflow и Prometheus.

**Сделано** (как пользоваться — README, «Страница „Операции“»; решения — ADR-0014, «Operations page»)
- **Раздел «Операции» в админке**, только у роли «Администратор»: ночные задачи, покупки без кэшбэка, отложенные покупки
  начислений и ETL, журнал действий.
- **Очередь `operation_requests`** (миграция 023). Начисляет и обрабатывает `transaction_listener`, файлы ETL загружает
  новый DAG `cashback_operations`, раз в 5 минут. По одной цели ждёт только одно действие, дважды кэшбэк не начислится.
- **Журнал.** Кто, что, когда, почему и чем кончилось. Закрыть без причины нельзя. Запись остаётся и после удаления
  учётной записи.
- **Копия DLQ в Postgres** (`dead_letters`): её ведёт `transaction_listener` отдельной группой потребителей, со всей
  историей топика.
- **Команды в контейнерах** остались запасным путём, правила у них те же.

**Порядок раскатки.** Миграция 023 → transaction_listener, campaign_manager, ETL, фронтенд. Без миграции новый
`transaction_listener` начисляет, но копия DLQ и очередь не работают (повторяют с ошибкой в логе), а страница отвечает
ошибкой.

**Осталось**
- **Действия командами** в журнал не попадают. **✅ §40**
- **Ошибочное закрытие** на странице не отменить, только в базе. **✅ §32**
- **Список файлов ETL** обновляется ночным запуском и после каждого действия, а не сразу.
- **Одно и то же сообщение** обычно отложено и в начислениях, и в ETL: страница их не связывает, разобрать нужно оба.
- **Если исполнитель стоит,** действие просто ждёт: отдельного алерта на это нет. **✅ §32**
- **DAG раз в 5 минут** — 288 запусков в день в базе Airflow, история запусков там не чистится. **✅ §41**

## 29. Надёжные сборки

**Найдено.** Образ `ml_training` собирался из диапазонов версий: выход новой версии любой зависимости мог сломать сборку или
обучение без единой правки в репозитории. Уже ломалось: реестр моделей MLflow 2.13 не импортируется на SQLAlchemy 2.1.
Фронтенд собирался на Node 20, поддержка которой закончилась в апреле 2026 года, и раздавался nginx 1.27, который тоже
больше не обновляют. Проверка типов во фронтенде была нестрогой: возможный `null` она пропускала.

**Сделано**
- **`ml_training`: `requirements.lock` и `requirements-dev.lock`.** Образ ставит ровно эти версии, `pip check` роняет сборку,
  если список разошёлся с `pyproject.toml`; юнит- и интеграционные тесты в CI идут на них же. Как перегенерировать —
  комментарий в `pyproject.toml`.
- **Обучение и выдача — на одних версиях.** Модель пишет `ml_training`, а читает `recommendation_api`: MLflow, LightGBM,
  SHAP, NumPy, pandas, SciPy, faiss и cloudpickle у них совпадают, это держит `tests/unit/test_lock.py`.
- **Node 24 (LTS) и nginx 1.30 (stable)** в образе фронтенда, Node 24 — и в CI.
- **`strict` в TypeScript** для приложения, `vite.config.ts` и e2e-тестов (раньше типы e2e не проверял никто). CI проверяет
  все три.

**Порядок раскатки.** Любой: миграций нет, модели, обученные прежним образом, читаются.

**Осталось**
- **Остальные сервисы** (`campaign_manager`, `transaction_listener`, `mobile_api`, `tx_simulator`) собираются из диапазонов.
  ETL закреплён constraints-файлом Airflow. **✅ §33**
- **Dependabot lock-файлы не обновляет:** его PR меняет `pyproject.toml`, lock нужно перегенерировать руками. С §33 CI
  на таком PR падает сразу и называет разошедшийся пакет.
- **Базовые образы** закреплены версией, а не digest: пересборка может принести новый патч Python, Node или nginx.
- **MLflow 2.13** и стадии моделей: переход на MLflow 3 — отдельная работа (§7).

## 30. Возвраты в признаках клиентов

**Найдено.** Возврат уменьшал кэшбэк, но в ClickHouse покупка оставалась покупкой. Клиент, купивший и вернувший дорогую
вещь, выглядел лучшим: у него росли `users.rfm_score`, по которому кампании отбирают клиентов, и признаки, по которым
модель предлагает категории.

**Сделано**
- **Возвраты в ClickHouse.** Таблица `purchase_refunds` (миграции ClickHouse 004–005), её каждую ночь дополняет задача
  `load_refunds` из одноимённой таблицы Postgres. Берёт записанное после прошлой загрузки с перекрытием в сутки; повторы
  схлопываются.
- **Представление `purchases_net`** — покупки за вычетом возвращённого, по нему считаются RFM-признаки в ETL и в
  демо-сидере. Возвращённая частично покупка входит остатком, целиком — не входит: ни в число покупок, ни в «последнюю
  покупку».
- **Вернувший всё** получает нулевые признаки, как клиент без покупок за 90 дней.
- **Модель переобучать не нужно:** состав и смысл признаков прежние.
- **Скорость.** На 20 млн покупок и 400 тысячах возвратов запрос признаков занимает столько же, сколько раньше (3,7 с).

**Порядок раскатки.** Миграции ClickHouse 004–005 → ETL. Без неё новый ETL покупки загружает, но этап `features` падает.
Прежний ETL на новой схеме работает и возвратов не видит. Первый запуск заберёт все прошлые возвраты.

**Осталось**
- **Признаки обновляются раз в сутки:** возврат виден в них со следующей ночи.
- **Покупки** в `transactions_raw` остаются с исходной суммой: свои запросы к ClickHouse пишите к `purchases_net`.

## 31. Сообщение о возврате в приложении

**Найдено.** После возврата покупки у клиента просто менялась сумма: меньше ожидаемого кэшбэка или меньше следующая
выплата. Почему — приложение не говорило.

**Сделано**
- **`cashback_refund` в `GET /v1/mobile/notifications/{user_id}`:** покупка и категория, сколько вернули, сколько кэшбэка
  отменено и сколько осталось. Если кэшбэк уже выплачен, `to_withhold` — сколько удержат из следующих выплат.
- **Одно сообщение на покупку**, за текущий и прошлый месяц. Ещё один частичный возврат меняет суммы и поднимает его
  наверх.
- **Собирается из журнала начислений**, как и сообщение о выплате: не теряется со сбросом Redis и всегда равно балансу.
- **Возврат, пришедший раньше покупки,** объясняется вместе с уже уменьшенным начислением. Возврат покупки без кэшбэка
  сообщения не даёт.

**Порядок раскатки.** Миграций нет, нужна 021. Приложение, которое уже читает список уведомлений, сначала обновите: у
нового сообщения свой `type` и нет полей предложения.

**Осталось**
- **Клиент узнаёт о возврате, когда откроет приложение:** push, e-mail и SMS не отправляются (§8).

## 32. «Операции»: отмена закрытия и алерт на зависшее действие

**Найдено.** Закрыв не ту строку, администратор не мог её вернуть: находку и сообщение правили в базе, а файл ETL — на
томе. Если исполнитель действий стоял, просьба ждала молча: заметить это можно было, только открыв журнал.

**Сделано**
- **«Отменить закрытие»** у записи журнала. Находка и сообщение DLQ возвращаются сразу, файл ETL — DAG'ом
  `cashback_operations` в течение 5 минут. Отмена сама ничего не начисляет, в журнале остаются обе записи.
- **Отменить можно, пока не поздно:** последнее закрытие, по офферу которого не начислили и не нашли другую покупку.
  Решает представление `operation_requests_reopenable` (миграция 024), файл проверяет сам ETL.
- **Алерт `OperationRequestStuck`:** действие ждёт больше 30 минут. На странице такое действие помечено «Ждёт слишком
  долго» с подсказкой, что проверить. Порог у страницы и алерта один, это держит тест.

**Порядок раскатки.** Миграция 024 → ETL → campaign_manager, фронтенд. Без миграции новая страница отвечает ошибкой.
Прежний ETL ответит на отмену, что файл уже разобран, и не вернёт его.

**Осталось**
- **Закрытое командами** (`app.dlq close`, `app.quarantine close`) и SQL-запросом на странице не отменить: в журнале его
  нет. **✅ §40** для команд, для SQL-запроса по-прежнему.
- **Журнал показывает последние 50 действий:** более раннее закрытие отменяют запросом к API.
- **Файл ETL** возвращается, пока его не удалила очистка (30 дней).

## 33. Закреплённые версии во всех сервисах

**Найдено.** Образы `campaign_manager`, `transaction_listener`, `mobile_api` и `tx_simulator` собирались из диапазонов
версий, как раньше `ml_training` (§29): пересборка того же коммита могла принести другие пакеты и сломаться.

**Сделано**
- **`requirements.lock` и `requirements-dev.lock`** у всех четырёх. Образ и тесты в CI ставят одни и те же версии — те, на
  которых прошли тесты. Как перегенерировать — комментарий в `pyproject.toml` сервиса.
- **Зависимости образа — в отдельном venv** (`/opt/venv`), как у `recommendation_api` и `ml_training`.
- **`scripts/check_locks.py` в CI:** если `pyproject.toml` поправили, а lock-файл нет, проверка падает до слияния. Раньше
  это нашла бы только сборка образа, уже после него.
- **`make stream-on`** запускал симулятор через `bash -lc`. Такая оболочка сбрасывает `PATH`, и вместо Python из venv нашёлся
  бы системный, без зависимостей. Теперь `bash -c`.

**Порядок раскатки.** Любой: код сервисов не менялся.

**Осталось**
- **Свои команды в контейнере** запускайте без login-оболочки: `bash -c`, а не `bash -lc`, иначе Python не найдёт
  зависимостей.
- **Базовые образы** по-прежнему закреплены версией, а не digest (§29).

## 34. Алерт на остановленный планировщик campaign_manager

**Найдено**
- **Остановку планировщика никто не заметил бы.** Он выплачивает кэшбэк и считает числа для восьми других алертов. Если он не
  запустился или задача зависла, сервис продолжал отвечать, числа застывали, и алерты по ним молчали.
- **Алерт на сбой выплаты не сработал бы никогда.** `CashbackPayoutFailing` искал метрику с меткой `job="pay-due-cashback"`,
  но метку `job` Prometheus ставит сам (имя сервиса), а одноимённую метку метрики переименовывает в `exported_job`. Проверка
  правил утилитой `promtool` этого не видит: серии в ней задаются вручную. Проверено на настоящем Prometheus.

**Сделано**
- **Отметка об успехе у каждой задачи** — `scheduler_job_last_success_timestamp_seconds{task}`. До первого успеха это время
  старта сервиса, поэтому незапустившийся планировщик тоже виден.
- **Алерт `SchedulerJobOverdue`** срабатывает, если задача пропустила два запуска: упала, зависла или планировщик стоит. Порог
  следует за расписанием. Смотрит на каждую реплику: у остановившейся застывают числа, даже если выплаты делает другая.
- **`CashbackPayoutFailing` убран:** новый алерт видит то же самое и работает.
- **Метка `job` у `scheduler_job_failures_total` стала `task`.** Тест не даёт завести метку `job` или `instance` снова.

**Порядок раскатки.** `campaign_manager` и правила Prometheus — вместе: у прежнего сервиса новых метрик нет, и новый алерт
молчит.

**Осталось**
- **Планировщик `mobile_api`** (переводит просроченные предложения в EXPIRED) такой отметки не имеет: клиентам просроченное
  не показывается и без него, отстаёт только статистика. **✅ §41**
- **Зависшая задача сама не продолжится:** сервис нужно перезапустить.

## 35. Покупки с датой из будущего

**Найдено**
- **Начисления верили любой дате.** Кэшбэк выплачивается в месяце, следующем за месяцем покупки, поэтому за покупку с датой
  2099 года его не выплатили бы никогда. Ночная загрузка такие покупки уже отклоняла, начисления — нет.

**Сделано**
- **Покупка с датой больше чем на 5 минут вперёд откладывается** на страницу «Операции», как и другие с испорченными
  данными, и поднимает алерт `PurchasesDeadLettered`. Пять минут — запас на неточные часы, как в ночной загрузке
  (`FUTURE_PURCHASE_TOLERANCE_S`).
- **Когда дата наступит, её можно обработать снова:** начислит обычный движок по обычным правилам. Раньше срока повтор
  вернёт ту же ошибку, в ней указано время.

**Порядок раскатки.** Любой, миграций нет.

**Осталось**
- **Уже начисленные покупки с датой из будущего** не меняются: их кэшбэк выплатится после их месяца. Найти их:
  `SELECT * FROM cashback_accruals WHERE transaction_at > accrued_at + interval '5 minutes'`.
- **Время без часового пояса** по-прежнему считается временем UTC. Если отправитель передаёт так московское, отложены будут
  все его покупки: исправлять нужно отправителя.
- **Дата возврата** не проверяется: она только хранится и ни на что не влияет.

## 36. Долги после возвратов в админке

**Найдено.** Если клиент вернул покупку после выплаты, кэшбэк за неё становится долгом и удерживается из следующих выплат
(§26). Клиент свой долг видел, а администратор — нет: ни сколько должны всего, ни кому не из чего платить.

**Сделано**
- **Раздел «Долги после возвратов» на странице «Операции»:** клиент, долг, последний возврат, сколько удержат выплаты уже
  начисленного и сколько пока не с чего удержать. Итог — по всем должникам, в списке — сто с самым большим остатком.
- **Сумма считается по той же формуле,** что удерживает выплата и видит клиент. Тест сверяет её с выплатой.
- **Удержание не изменилось,** кнопок в разделе нет.

**Порядок раскатки.** `campaign_manager` → фронтенд: новой странице нужен новый ответ `GET /operations`. Миграций нет.

**Осталось**
- **Долг клиента, который больше ничего не покупает,** по-прежнему не взыскивается: теперь он виден. Списать или
  потребовать его — новое правило.

## 37. Расход бюджета в A/B-тестах

**Найдено.** Варианты сравнивались только по доле принявших. Вариант «высокая ставка первой» мог победить просто потому, что
он дороже, и страница этого не показывала.

**Сделано**
- **Расход каждого варианта в результатах эксперимента:** начисленный кэшбэк, сумма на клиента и на принявшего, число
  покупок. Считаются только предложения, которые показал сам вариант; возвращённое вычитается.
- **Вердикт не изменился:** значимость считается для доли принявших, об этом написано на странице.
- **Демо-данные.** Показы демо-эксперимента связаны с предложениями клиентов, поэтому расход виден и на стенде.

**Порядок раскатки.** `campaign_manager` → фронтенд. Миграций нет.

**Осталось**
- **Показы, записанные до миграции 022,** с предложениями не связаны. Если таких весь эксперимент, расход «неизвестен»; если
  часть — занижен. Так и у демо-эксперимента на стенде, засеянном раньше: повторный запуск сидера его не меняет.
- **Доход** по вариантам не считается: предложение приносит банку не сумму покупки, а комиссию, её в проекте нет.
- **Значимость разницы в расходе** не считается: для сумм нужен другой тест, чем для долей.

## 38. Первое развёртывание

**Найдено**
- **Система не запустилась бы на пустых базах никогда.** Модель учится на ответах клиентов, а `recommendation_api` без модели
  не выдавал предложений и не становился готовым. На стендах этого не было видно: ответы сочинял сидер.
- **Клиентов и согласия вне демо заводить было нечем.** Обе таблицы заполнял только сидер, а без согласия клиенту не
  положено ничего.
- **Метрики в Kubernetes никто не собирал,** и правила алертов для этого не были готовы: задание для Prometheus было только
  для docker compose.

**Сделано**
- **Запуск без модели.** Пока реестр отвечает, что Production-модели нет, предложения выдаются в порядке отбора (популярные
  категории), показ записывается без версии модели. Недоступный реестр и модель, которая не загрузилась, — по-прежнему
  «не готов»: модель есть, и подменять её молча нельзя.
- **Инструкция `docs/DEPLOYMENT.md`:** одиннадцать шагов от пустых баз до первой модели, у каждого своя проверка.
- **Пример настроек `values-prod.example.yaml`.** Тест следит, что он рендерится, что в нём нет секретов и опечаток и что ни
  один адрес не остался демонстрационным.
- **Загрузка клиентов `scripts/load_customers.sql`** из CSV: меняет только отличия, отзыв согласия — та же загрузка. Файл с
  ошибкой отклоняется целиком.
- **Задание для Prometheus `scrape-kubernetes.yml`.**
- **Смоук Kubernetes** проверяет предложения без модели и поднимает Prometheus с заданием и правилами из инструкции: все
  сервисы найдены, у каждого алерта чарта есть метрика.

**Порядок раскатки.** Достаточно `recommendation_api`. Миграций нет.

**Осталось**
- **Инструкцию никто не проходил на настоящем кластере банка.** Проверено то, что можно без него: чарт на kind, SQL и права
  ролей на настоящих Postgres и ClickHouse, задание и правила на настоящем Prometheus.
- **Первое обучение запускается вручную,** и до него еженедельное завершается ошибкой, а `ModelTrainingOverdue` приходится
  глушить.
- **Загрузка клиентов — команда, а не сервис:** расписание для неё настраивает банк.
- **Если убрать Production-версию из реестра вручную,** новые поды решат, что модели ещё нет, и будут выдавать популярное.
  Алерта об этом нет, видно по метрике `dependency_up{component="model_loaded"}`. ✅ §44
- **Порядок «популярных» категорий** зашит в `candidate_gen.py`, а не считается по покупкам банка. ✅ §43

## 39. Резервные копии Postgres

**Найдено**
- **Копий не делал никто,** и в документах о них не было ни слова. Журнал начислений хранится только в Postgres: с потерей
  базы пропало бы, кому и сколько кэшбэка положено.

**Сделано**
- **Ночное задание чарта** `postgres-backup` (`backup.enabled`). Копия снимается с работающей базы, восстанавливается во
  временный Postgres в том же поде и сравнивается с оригиналом по каждой таблице: число строк и контрольная сумма. Несовпавшая
  копия не сохраняется, старые удаляются только после удачной.
- **Версия программ должна совпадать с базой.** Копия, снятая более новым `pg_dump`, прошла бы проверку, но не вернулась бы в
  саму базу. Задание сверяет версии и называет нужную.
- **Восстановление** — второе задание, само оно не запускается. Пишет только в пустую базу, результат сверяет тем же способом.
- **Алерт `PostgresBackupOverdue`:** проверенной копии нет больше 26 часов, в том числе если не удалась ни одна. Копии не
  включены — алерт молчит.
- **Инструкция `docs/BACKUP.md`.** Главный шаг после восстановления — вернуть сервис начислений к моменту копии: покупки после
  неё он уже прочитал, а начислений за них в восстановленной базе нет.
- **Смоук Kubernetes** снимает копию и восстанавливает её в соседнюю базу.

**Порядок раскатки.** Миграция 025 → `campaign_manager` и правила Prometheus. Копии по умолчанию выключены.

**Осталось**
- **Предложения, принятые после последней копии, не восстанавливаются,** и покупки по ним останутся без кэшбэка. Не терять
  ничего может только сама база с восстановлением на любой момент.
- **Копия не шифруется** и лежит на томе, который даёт банк.
- **ClickHouse, MLflow и том ETL не копируются.** Что пропадёт вместе с ними — в `docs/BACKUP.md`.
- **Временному Postgres нужно место на узле** — столько же, сколько занимает база.

## 40. Команды в журнале «Операций»

**Найдено**
- **Сделанное командой журнал не показывал.** Команды `app.unpaid`, `app.dlq` и `app.quarantine` начисляют кэшбэк и закрывают
  отложенные покупки так же, как страница, но узнать потом, кто и почему это сделал, было нельзя. Ошибочное закрытие командой
  на странице не отменялось.

**Сделано**
- **Каждое действие команды — строка журнала** с итогом теми же словами, что у действия со страницы. Закрытое командой
  сообщение или файл можно вернуть кнопкой «Отменить закрытие».
- **Имя обязательно:** `--by <кто>`. Команда не знает, кто её запустил, поэтому имя записывается с пометкой «командой», а
  ссылка на учётную запись остаётся пустой: выдать себя за администратора так нельзя.
- **Журнал не мешает работе.** Начисленное остаётся начисленным, а файл разобранным, даже если запись не удалась; команда об
  этом скажет. Закрытие сообщения DLQ и запись о нём сохраняются вместе или не сохраняются вовсе.
- **Смоук Kubernetes** проверяет, что сделанное командой видно в журнале страницы.

**Порядок раскатки.** Миграций нет, порядок любой. `list` работает как раньше, а `pay`, `replay` и `close` без `--by` теперь
отвечают ошибкой: поправьте свои скрипты, если они есть.

**Осталось**
- **Имя в `--by` никто не проверяет:** доступ к командам — это доступ к контейнеру.
- **Закрытое SQL-запросом** в журнал не попадает.

## 41. Порядок в фоновых задачах

**Найдено**
- **История Airflow не удалялась.** `cashback_operations` идёт каждые 5 минут: сто тысяч запусков в год. Росла база Airflow,
  а журналы задач занимали том, в Kubernetes — диск узла.
- **Об остановке планировщика `mobile_api` никто не узнал бы:** истёкшие предложения копились бы как неотвеченные и занижали
  отклик в отчётах.

**Сделано**
- **Этап `history` ночного ETL** удаляет запуски старше 30 дней (`AIRFLOW_HISTORY_DAYS`) вместе с задачами и журналами. Чистит
  штатная функция Airflow, но свои ошибки она только пишет в журнал, поэтому этап проверяет, что старого не осталось, и иначе
  падает. Не прошёл больше 26 часов — срабатывает `EtlStageOverdue`.
- **Остаются** последний запуск каждого DAG'а по расписанию (от него Airflow считает следующий) и записи о действиях людей.
- **Задача `expire-offers` отмечает успех** теми же метриками, что задачи `campaign_manager`: алерт `SchedulerJobOverdue`
  теперь общий и называет сервис.
- **Смоук Kubernetes** создаёт запуск и журнал сорокадневной давности и проверяет, что ночной ETL их удалил, а новые оставил.

**Порядок раскатки.** Миграция 026, ETL и `mobile_api` — в любом порядке. Первый запуск удалит всё старше 30 дней сразу,
вернуть удалённое нельзя. Нужна более долгая история — задайте срок до выката.

**Осталось**
- **Журналы самих сервисов** собирает и чистит кластер, чарт их не касается.

## 42. Проверка под нагрузкой

Сценарий на 1000 запросов в секунду лежал в проекте, но результатов прогона не было. Стенд: `recommendation_api`,
`campaign_manager` и `mobile_api` с лимитами CPU из чарта, настоящие Postgres, Redis, ClickHouse, Kafka и MLflow, 6000
клиентов, обученная модель. Всё вместе с генератором нагрузки — на одной машине с 4 ядрами.

**Найдено**
- **Один под выдачи отдавал 6 ответов в секунду.** Десять подов, больше чарт не поднимет, дали бы около 60 вместо 800. Уже
  при 10 задачах в секунду `mobile_api` не дожидался ответа и отключал выдачу для всех клиентов.
- **Процессор уходил на объяснения, которых никто не видел.** SHAP считался для всех 20 кандидатов в каждой выдаче, а
  `mobile_api` его выбрасывает. Ещё 15 мс занимала сборка матрицы признаков средствами pandas.
- **Модель считала в стольких потоках, сколько ядер у машины,** а не у пода: поток выбирал лимит CPU, и под замирал.
- **По строке лога на каждого отклонённого кандидата,** 15–20 на запрос. `LOG_LEVEL` на эти строки не действовал.
- **Сам сценарий измерял не то.** Без списка клиентов брал случайные id. Не вошёл администратор — 10 % нагрузки молча не
  было. 1000 пользователей давали не 1000 запросов в секунду, а сколько получится.

**Сделано**
- **SHAP считает только `/explain`,** только для показанных предложений и в отдельном потоке. В боевом ответе поля
  объяснения пустые, предложения и их порядок прежние.
- **Матрица признаков собирается за 0,06 мс.** Тест сверяет её со старым расчётом.
- **Оценка в один поток,** для SHAP и FAISS то же задано в образе (`OMP_NUM_THREADS`).
- **Одна строка лога на запрос** со счётчиком отказов по правилам. Причина по каждому кандидату — с `LOG_LEVEL=DEBUG`.
- **Сценарий:** ровный темп, одна задача в секунду на пользователя; id клиентов `make test-load` берёт из стенда сам; без
  клиентов или входа администратора не запускается.

**Измерено** (исправленным сценарием, `GET /recommendations`)

| Нагрузка | Код | Выдач в секунду | p50 | p95 | CPU пода |
|---|---|---|---|---|---|
| 5 задач/с, 1 под | до | 3,6 | 350 мс | 540 мс | 0,63 |
| 10 задач/с, 1 под | до | 5,7 — предел | 1100 мс | 1900 мс | 0,98 |
| 100 задач/с, 1 под | после | 70 (и 11 через `mobile_api`) | 10 мс | 23 мс | 0,49 |
| 200 задач/с, 1 под | после | 132 (и 24) — предел | 340 мс | 1200 мс | 0,96 |
| 300 задач/с, 3 пода | после | 210 (и 31) | 14 мс | 49 мс | 0,4–0,7 |

**Порядок раскатки.** Достаточно `recommendation_api`. Миграций нет.

**Осталось**
- **1000 запросов в секунду целиком не проверены:** для них нужны десять подов, а здесь четыре ядра на всё. По замеру
  десяти подов хватает, но без запаса на отказ узла. Прогон нужно повторить на кластере банка.
- **Резкий скачок даёт хвост.** Когда 300 пользователей подключаются за 3 секунды, первые секунды p95 — до секунды. Новые
  поды HPA добавляет за минуты, поэтому перед рассылкой `minReplicas` стоит поднять заранее.
- **Дальше ускорять нечего одним исправлением:** остались накладные расходы веб-фреймворка, драйвера Postgres и Redis.

## 43. Популярные категории по покупкам банка

**Найдено**
- **Новым клиентам показывали чужую популярность.** Порядок категорий был списком в коде, одинаковым для любого банка. По
  нему же до первой модели получают предложения все клиенты, а в A/B-тестах — вариант `PopularityRanker`.

**Сделано**
- **Этап `popularity` ночного ETL** считает, сколько клиентов покупали в каждой категории за последние 90 дней, и пишет в
  Postgres (`category_popularity`, миграция 027). Считаются люди, а не покупки: иначе фастфуд обогнал бы супермаркеты за счёт
  тех, кто ходит туда каждый день. Возвращённые целиком покупки не в счёт.
- **`recommendation_api` перечитывает порядок раз в минуту.** Набор категорий не меняется, только порядок: ЖКХ или переводы,
  которыми пользуются все, не вытеснят категории кампаний. Алкоголя, табака и азартных игр в списке по-прежнему нет.
- **Не посчитано или не прочитано** — действует прежний порядок: последний прочитанный или из кода.
- **Этап под алертом** `EtlStageOverdue` и виден на странице «Операции».

**Порядок раскатки.** Миграция 027, затем ETL, `recommendation_api` и фронтенд в любом порядке. Порядок предложений для новых
клиентов сменится после первой же ночной загрузки.

**Осталось**
- ✅ **Набор категорий для новых клиентов** был задан в `candidate_gen.py`: кампанию на категорию вне его 19 они не видели,
  пока не появятся признаки (§62).
- **Популярность одна на весь банк,** без разбивки по сегментам и городам.

## 44. Алерт о пропавшей модели

**Найдено**
- **Пропажу рабочей модели никто не заметил бы.** Пустой реестр MLflow сервис выдачи считает первым запуском и предлагает
  популярные категории (§38). Но реестр пустеет и позже: версию убрали вручную, базу MLflow потеряли. Работающие копии
  держат модель в памяти, поэтому выглядит это как постепенное, под за подом, падение отклика.

**Сделано**
- **Метрика `ml_production_model_missing` и алерт `ProductionModelMissing`** (critical, через 5 минут). Срабатывает, пока
  модель ещё в памяти работающих копий: есть время вернуть версию без потерь.
- **Первый запуск от аварии отличает история показов** в Postgres (`recommendations.model_version`), а не MLflow: она
  переживёт и потерю всей его базы. Недоступный Postgres алерт не гасит и не зажигает.
- **Поведение прежнее:** новые копии по-прежнему предлагают популярное. Предложения по популярности лучше, чем никаких.
- **В README** — что делать, в разделе «Переобучение модели».

**Порядок раскатки.** `recommendation_api` и правила Prometheus, порядок любой. Миграций нет.

**Осталось**
- **Недоступный MLflow** этот алерт не ловит: сервис работает на загруженной модели, а новые копии ждут его и не считаются
  готовыми. Видно по `dependency_up{component="mlflow"}`.

## 45. Шифрование соединений с Kafka и ClickHouse

**Найдено**
- **Покупки и начисления шли по сети открытым текстом,** а войти в Kafka по паролю сервисы не умели. Kafka и ClickHouse
  приходилось держать в закрытой сети, управляемая Kafka не подключалась вовсе.
- **Свой центр сертификации подключить было некуда:** Redis с TLS работал только с публичным сертификатом, Postgres с
  `verify-full` — только если CA лежал в образе.
- **Отставание ETL в Airflow всегда было нулём.** Шаг `check_kafka_lag` не находил партиций топика и писал в журнал пустой
  ответ. Алерт на отставание считает kafka-exporter, его это не касалось.

**Сделано**
- **Kafka:** TLS и вход по паролю (SCRAM-SHA-512, SCRAM-SHA-256, PLAIN) во всех сервисах, ETL и симуляторе. Настройки одни:
  `KAFKA_SECURITY_PROTOCOL`, `KAFKA_SASL_MECHANISM`, `KAFKA_USERNAME`, `KAFKA_PASSWORD`.
- **Schema Registry:** HTTPS и вход по паролю. **ClickHouse:** HTTPS (`CLICKHOUSE_SECURE`), в том числе у миграций и обучения.
- **Один корневой сертификат на все хранилища** — `config.datastoreCaCert`. Он же проверяет Redis и Postgres.
  Сертификат сервера проверяется всегда, выключателя нет.
- **Ошибка в настройках останавливает `helm upgrade`,** а не поды: неизвестный протокол, вход без пароля, HTTPS на порту 8123,
  путь вместо текста сертификата.
- **По умолчанию всё как раньше,** без шифрования: существующая установка от обновления не изменится. В примере рабочих
  настроек шифрование включено.
- **В `docs/DEPLOYMENT.md`** — пользователь Kafka и его права. Набор прав проверен на Kafka с включёнными ACL.

**Проверка.** Тесты ETL ходят в настоящие Kafka и ClickHouse со своим центром сертификации: чужой сертификат и неверный
пароль — отказ. Смоук Kubernetes переводит работающий релиз на шифрование обычным `helm upgrade`, и весь денежный путь,
ETL и страница «Операции» проверяются уже по TLS.

**Порядок раскатки.** Сначала новые образы с прежними настройками, затем вторым выкатом шифрование: Kafka в это время должна
принимать оба вида соединений, на двух портах. Миграций базы нет.

**Осталось**
- **Вход в Kafka по клиентским сертификатам, Kerberos и OAuth** не поддерживается.
- **MLflow и Pushgateway** по HTTPS с сертификатом своего центра не проверены, `datastoreCaCert` на них не действует.
- **Замена сертификата или пароля** требует нового выката: поды читают их при запуске.

## 46. Редкий ответ 502 на простаивающем соединении

**Найдено.** Смоук Kubernetes на основной ветке один раз упал: `mobile_api` ответил 502 на запрос предложений, хотя
`recommendation_api` работал. Клиент и сервер держали простаивающее соединение одинаково, по 5 секунд. Если запрос приходил
ровно через 5 секунд после предыдущего (им бывает и проба готовности), сервер закрывал соединение у него под рукой. Повторять
такой запрос нельзя: `recommendation_api` мог успеть записать показ. На тех же версиях uvicorn и httpx сбой воспроизведён:
11–12 из 600 запросов, попавших в это окно. Логов `mobile_api` от самого падения нет, поэтому причина установлена по
времени событий и воспроизведению.

**Сделано**
- **`campaign_manager`, `mobile_api` и `recommendation_api`** держат простаивающее соединение 95 секунд — дольше, чем httpx
  (5 с), nginx (60 с) и Traefik (90 с). В том же опыте — 0 сбоев из 600.
- **Смоук сохраняет логи всех подов:** раньше сбор обрывался на первом поде, который как раз удалялся.

**Проверка.** `tests/integration/test_keep_alive.py` падает, если у HTTP-сервиса остались обычные 5 секунд.

**Порядок раскатки.** Любой, миграций нет.

## 47. Traefik вместо ingress-nginx и сертификат HTTPS

**Найдено**
- **Вход из интернета держался на ingress-nginx,** который с марта 2026 не получает исправлений безопасности.
- **Просто поменять контроллер было нельзя.** Закрытые пути (`/metrics`, `/docs`) исключались из маршрутов выражением
  `(?!…)`, а движок Traefik его не знает: маршрут API пропадал целиком, и запросы молча уходили фронтенду.
- **Сертификат нужно было выпускать и продлевать руками,** хотя README чарта обещал cert-manager.

**Сделано**
- **Traefik 3.8** читает те же аннотации, поэтому правила чарта почти не изменились. Его настройки —
  `infrastructure/traefik/values.yaml`, с ними же работает смоук.
- **Закрытые пути — отдельные маршруты:** запрос приходит в сервис с префиксом, такого пути там нет, ответ — 404.
- **Сертификат** чарт заказывает у cert-manager (`ingress.tls.clusterIssuer`), тот его выпускает и продлевает. Свой
  сертификат по-прежнему можно положить в Secret.
- **Поведение ingress-nginx, которого у Traefik нет по умолчанию, сохранено явно:** предел размера запроса 8 МБ (Traefik
  проверяет его, только когда буферизует запрос) и HSTS — теперь его отдаёт nginx фронтенда, без поддоменов.
- **В `docs/DEPLOYMENT.md`** — установка Traefik, выпуск сертификата через проверочный центр и вариант со своим.

**Проверка.** Локально на настоящих Traefik 3.8.3 и API Kubernetes: маршруты, два десятка способов обойти закрытые пути,
подделка адреса клиента, пределы размера и времени, поток событий дольше минуты, отсутствие его токена в логе. Смоук
повторяет основное в кластере, а в конце включает HTTPS на работающем релизе: cert-manager получает сертификат у Pebble,
тестового центра Let's Encrypt, с проверкой домена через Traefik.

**Порядок раскатки.** Удалить ingress-nginx, поставить Traefik, направить домен на его адрес, затем `helm upgrade`. Пока
идёт замена, вход закрыт. Чарт теперь пускает к сервисам только из namespace `traefik`
(`networkPolicy.ingressNamespace`). Миграций базы нет.

**Осталось**
- **Let's Encrypt** не проверен: для него нужен настоящий домен. Проверка домена та же, что у Pebble.
- **Запрос GET, не уложившийся в 30 секунд,** Traefik может один раз повторить, как и ingress-nginx: клиент получит 504, а
  показ предложений запишется дважды.
- **Аннотации** остаются диалектом прекращённого контроллера. Уйти от них можно на Gateway API.

## 48. MLflow рабочей установки

**Найдено**
- **Реестр моделей чарт умел ставить только для демо:** SQLite и файлы на одном томе. Для рабочей системы инструкция
  просила готовый сервер MLflow, а без него нет ни обучения, ни моделей, и `recommendation_api` не становится Ready.

**Сделано**
- **`mlflow.enabled`** ставит сервер вместе с системой: метаданные в отдельной базе Postgres, модели в S3. Сам под ничего
  не хранит. Свой сервер по-прежнему задаётся в `config.mlflowTrackingUri`.
- **Образ — `ml-training`:** модель пишет и хранит одна и та же версия MLflow. В образ добавлен `boto3`, без него MLflow не
  ходит в S3.
- **Ключ S3 и пароль базы — только у сервера,** в отдельном Secret. Обучение и выдача передают модели через него.
- **Наружу сервер не выставлен:** входа у MLflow нет, а доступ к нему позволяет подменить модель. Интерфейс открывают
  через `kubectl port-forward`.
- **Пример рабочих настроек и инструкция** переведены на этот вариант.

**Проверка.** Локально с теми же настройками сервера, на настоящем Postgres и имитации S3: модель и файл на 122 МБ
записаны и прочитаны клиентом без ключей S3, продвижение в Production прошло, предсказания совпали. Смоук повторяет
это в кластере на работающем релизе: пустой реестр, обучение, новые поды выдачи берут модель из S3.

**Порядок раскатки.** Создать базу и роль `mlflow`, корзину и ключ, положить пароль и ключ в хранилище секретов, затем
`helm upgrade`. Модели из прежнего реестра сами не переезжают: после переключения нужно обучить новую, до неё предложения
идут по популярности категорий. Миграций базы системы нет.

**Осталось**
- **Настоящее облачное S3** не проверено: нужен ключ. Адрес, регион и подпись запросов у имитации те же.
- **Старые модели из корзины не удаляются.** Обучение раз в неделю, место растёт медленно.
- **Переход на MLflow 3** потребует обновить схему базы командой `mlflow db upgrade`.

## 49. Установка в Yandex Cloud

**Найдено**
- **Рабочую установку нужно было собирать руками:** инструкция перечисляла требования к базам, но не давала их создать.
- **Миграция не работала с управляемым ClickHouse.** Она всегда выполняла `CREATE DATABASE IF NOT EXISTS`, а
  пользователю, которого создаёт облако, эта команда запрещена, даже если база уже есть. Установка вставала на миграции.
- **Метрики обучения терялись бы на сети Cilium,** на которой там работает кластер: правило чарта пускало к Pushgateway
  по адресам, а Cilium поды по адресам не сопоставляет.

**Сделано**
- **`infrastructure/yandex`** — Terraform: сеть с тремя зонами, кластер Kubernetes 1.35, Postgres 16, Valkey, ClickHouse
  26.3, Kafka 4.2 с реестром схем, корзина моделей, пароли в Lockbox. Базы доступны только из кластера, управление
  кластером — только с заданных адресов.
- **`helm/cashback/values-yandex.yaml`** — порты и протоколы управляемых баз. Адреса Terraform отдаёт готовым файлом.
- **Миграция создаёт базу ClickHouse, только если её нет.** Для остальных установок ничего не меняется.
- **`docs/YANDEX_CLOUD.md`** — порядок установки и состав ресурсов для калькулятора. Цен в нём нет: они меняются.
- **CI** проверяет Terraform по схеме провайдера и на имитации облака, а тесты чарта — что в Lockbox есть все секреты,
  открыты все порты и топики совпадают с инструкцией.

**Проверка.** Локально на Kafka 4.2.2 и ClickHouse 26.3 с TLS и паролями и на Karapace 6.1 — это реестр схем Yandex
Cloud: интеграционные тесты всех сервисов, обучение модели, миграции с правами обычного пользователя, реестр с правами
по топикам.

**Порядок раскатки.** Для существующих установок ничего делать не нужно.

**Осталось**
- **На настоящем облаке не проверено:** нужны каталог с оплатой и домен.
- **ClickHouse на одном хосте.** Для реплик нужны реплицируемые таблицы.
- **Состояние Terraform содержит пароли** и не блокируется от одновременного запуска.
- **`schemaRegistryUrl`** указывает на один брокер из трёх: пока он недоступен, новые схемы не читаются.

## 50. Честная окупаемость кампаний

**Найдено**
- **ROI считался от ставки, а не от пользы.** Он делил сумму покупок по предложениям на кэшбэк за них: при ставке 5 % —
  всегда 19, при 10 % — 9. В рейтинге первой оказывалась кампания с самой низкой ставкой.
- **«Ожидаемый ROI» в ML-объяснениях** был выведен из той же ставки и оценки модели и ничего не предсказывал.
- **Сравнить было не с чем:** предложения получали все подходящие клиенты, а их покупки без кэшбэка неизвестны.

**Сделано**
- **Контрольная группа** (миграция 028): `control_share` подходящих клиентов не получает предложений кампании. Правило
  одно для предложений, начислений, охвата и ночной сверки — в `eligible_campaigns`. Группа определяется хэшем клиента
  и кампании. У новых кампаний — 10 %, у существующих — 0, меняется только в черновике.
- **Ночной расчёт эффекта** (`services/etl/app/effect.py`): разница средних трат двух групп в категориях кампании и её
  95-процентные границы.
- **Админка** показывает дополнительные покупки, порог окупаемости и честное «не доказан» или «копим данные». Рейтинг
  «Топ-5» — по доказанному приросту на рубль кэшбэка.
- **ROI убран** из статистики, рейтинга, ML-объяснений и API.

**Проверка.** Миграция на настоящем Postgres: доли групп, независимость между кампаниями, откат. Расчёт — на настоящих
ClickHouse и Postgres с известным приростом. Мастер и карточка — e2e. Смоук считает эффект демо-кампаний в кластере.

**Порядок раскатки.** Миграция 028, затем `campaign_manager`, `recommendation_api` и ETL, затем фронтенд. Поля `roi` и
`expected_roi` из API ушли, вместо `roi` — `effect`. Рейтинг `/analytics/top-campaigns` принимает `extra_per_ruble`
вместо `roi`. Кампании в работе не меняются.

**Осталось**
- **Небольшой прирост виден только на больших кампаниях.** Точность подняли бы траты клиента до кампании (CUPED): они
  объясняют большую часть разброса.
- **RFM-фильтр не учитывается:** в сравнении участвуют и клиенты вне фильтра, поэтому погрешность шире. Учесть его
  нельзя без снимка оценок на день запуска.
- **Одна очень крупная покупка** заметно расширяет границы: выбросы не обрезаются.
- **Доход банка с покупки система не знает,** поэтому показывает порог окупаемости, а не прибыль.

## 51. Потолок кэшбэка

**Найдено**
- **Одна покупка могла забрать заметную часть бюджета.** За покупку на 1 млн ₽ при ставке 5 % кампания отдавала
  50 000 ₽, если хватало бюджета и дневного лимита. Чем крупнее покупка, тем меньше кэшбэк на неё влиял.
- **Один клиент мог получить сколько угодно** за месяц: каждая его покупка проверялась сама по себе.

**Сделано**
- **Два предела в настройках кампании** (миграция 029): `max_cashback_per_purchase` и `max_cashback_per_month`. Оба
  необязательны; предел за покупку не больше месячного.
- **Покупка сверх предела оплачивается до предела,** а не отклоняется. Месяц — московский, по дате покупки, как у
  выплаты.
- **Одно правило для всех:** `purchase_cashback` зовут начисление, ночная сверка и сидер. Клиенту, который выбрал месяц,
  `eligible_campaigns` кампанию не отдаёт — предложения без кэшбэка он не увидит.
- **Мастер** подсказывает, до какой суммы покупки растёт кэшбэк; пределы видны в карточке кампании и перед запуском.
- **`mobile_api`** отдаёт оба предела вместе с предложением и с уведомлением о нём.
- У демо-кампаний — 2 000 ₽ за покупку.

**Проверка.** Миграция на настоящем Postgres: оба предела, граница месяца по Москве, покупки без даты и из будущего,
возврат, откат. Начисление: пять одновременных покупок одного клиента не превышают месячный предел. Сверка называет ту
же сумму, что заплатило бы начисление. Сквозной тест смоука ведёт кампанию с пределом от предложения до возврата.

**Порядок раскатки.** Миграция 029, затем `transaction_listener` и `mobile_api`, затем `campaign_manager` и фронтенд:
раньше кампанию с пределом не создать. Кампании в работе остаются без пределов: настройки меняются только в черновике.

**Осталось**
- **Возврат не пересчитывает прежние покупки.** Если вторая покупка месяца была урезана пределом, а первую потом
  вернули, клиент не получит разницу; место в месяце займут следующие покупки.
- **Предел действует внутри одной кампании.** Общего предела на клиента по всем кампаниям нет.
- **Приложению нужно показать пределы:** сервер их отдаёт, самого приложения в проекте нет.

## 52. Карточка клиента

**Найдено**
- **Поддержке негде было посмотреть, почему человеку не пришёл кэшбэк.** Начисление писало причину отказа только в лог
  сервиса, предложения и согласия лежали в базе, а в админке не было ни одного экрана о клиенте.
- **«Кампания не подходила» не говорило, чем именно.** Условий двенадцать, от согласия до выбранного бюджета, а ответ
  был один на все.

**Сделано**
- **Раздел «Клиенты»:** по номеру клиента — согласие, предложения, начисления с датой выплаты и возвратами, отказы с
  причинами, что ждёт администратора на странице «Операции» и какие кампании клиенту сейчас положены.
- **Отказы сохраняются** (миграция 030, `accrual_refusals`): `transaction_listener` записывает покупку, на которую было
  предложение, и причину. Функция `campaign_refusals` называет невыполненные условия.
- **Роль «Поддержка»** видит только этот раздел. Право `customers` по умолчанию есть у неё и у администратора,
  остальным его можно выдать в матрице прав.
- **Каждый просмотр карточки пишется в лог:** кто и чью открыл.

**Проверка.** Тест миграции сверяет `campaign_refusals` с `eligible_campaigns`: причины пусты ровно тогда, когда
кампания клиенту положена. Отказ доходит до карточки через настоящие Kafka и Postgres. Новую причину без текста не
пропустят тесты `transaction_listener` и `campaign_manager`. Сквозной тест смоука открывает карточку своего клиента и
находит в ней возвращённую покупку и отказ «сумма меньше минимальной».

**Порядок раскатки.** Миграция 030, затем `transaction_listener`, `campaign_manager` и фронтенд. Без миграции
начисления идут, но покупки, которым отказано, после нескольких попыток уйдут в отложенные.

**Осталось**
- **Покупок без предложения в карточке нет:** это почти весь поток банка, хранить его здесь незачем. Поддержка увидит
  это по списку предложений.
- **Отказы хранятся бессрочно.** Объём невелик: на каждый нужно принятое предложение.
- **Причины отказов до миграции 030** остались только в логах.

## 53. Личные данные

**Найдено**
- **Удалить клиента было нельзя, не потеряв журнал.** Начисления, предложения и согласия привязаны к клиенту с
  `ON DELETE CASCADE`: удаление стёрло бы их, и бюджеты кампаний перестали бы сходиться. В ClickHouse клиент остался бы.
- **В анализ попадали все покупки банка,** и тех, кто согласия не давал. По ним считались признаки, оценка RFM,
  популярность категорий и эффект кампаний.

**Сделано**
- **Обезличивание по заявлению** (миграция 031). Администратор повторяет номер клиента и указывает основание. Согласие
  отзывается сразу, исполняет запрос ночной ETL. Журнал переходит на случайный номер, остальное удаляется в обеих базах.
- **Сначала деньги.** Запрос ждёт, пока клиент получит начисленное и пока решены его покупки на странице «Операции».
  До исполнения его можно отменить.
- **Только клиенты с согласием.** Первая задача ночного ETL переносит в ClickHouse список согласий: чужие покупки
  загрузка пропускает, `purchases_net` их не отдаёт. Признаки и оценка отозвавшего согласие удаляются.
- **Возврат после обезличивания** уменьшает начисление под новым номером. Возврат от клиента, которого в
  системе нет, не записывается: о нём говорит лог.
- **`load_customers.sql`** не возвращает согласие тому, кто ждёт обезличивания.
- **Карантин ETL** отвечает честно: покупку клиента без согласия повтор не загружает и пишет об этом в журнал.
- **Обезличенный — не клиент:** его нет в охвате, когортах и списках. Его предложения и начисления в отчётах остаются.

**Проверка.** Перенос журнала, причины ожидания и откат — на настоящем Postgres; загрузка, удаление, возврат согласия и
обрыв посередине — на настоящих Postgres и ClickHouse. Тест находит в схемах все столбцы с номером клиента: новую таблицу
без правила удаления он не пропустит. Смоук обезличивает демо-клиента через API и настоящий Airflow и проверяет, что его
нет ни в карточке, ни в ClickHouse.

**Порядок раскатки.** Миграции (031 и ClickHouse), затем ETL и `transaction_listener`, затем `campaign_manager` и
фронтенд. ETL обновите до ближайшей ночи: прежний не заполняет список согласий, и его расчёты будут пустыми.

**Осталось**
- **Покупка в день отзыва согласия.** Если её кэшбэк потерялся, ночная сверка этого не найдёт: покупка уже не загружена.
- **Следы вне баз** — Redis, Kafka, файлы ETL, копии, логи — исчезают по своим срокам. Топик отложенных покупок и старые
  версии SVD++ в MLflow чистят вручную. Полный список — в README.
- **Согласие одно на всё.** Отдельного согласия на анализ нет: показывать предложения и анализировать покупки разрешает
  `personalised_cashback`. Достаточно ли этого, решают юристы банка.
- **Клиент не может попросить сам:** в `mobile_api` такого запроса нет, заявление принимает банк.

## 54. Защита запуска

**Найдено**
- **Один сотрудник мог потратить любой бюджет.** Создать кампанию и сразу её запустить мог один человек, и никто
  этого не проверял.
- **Для входа хватало пароля.** Кто его узнал, получал те же права, вплоть до запуска кампаний и действий с деньгами.

**Сделано**
- **Запускают двое** (миграция 032). Автор отправляет черновик, другой сотрудник запускает его или возвращает с причиной.
  Своё не запустит и администратор: 403, то же запрещает сама база. Для запуска есть отдельное право
  `campaigns_approve`, по умолчанию оно у администратора и маркетолога.
- **Запускают то, что проверили.** Правка отзывает отправку. Если черновик изменился, пока его смотрели, запуск отклоняется
  и на экране появляется новый вариант.
- **Вход с одноразовым кодом** из приложения-аутентификатора. Код настраивают при первом входе, он действует один раз,
  перебор ограничен. Потерян телефон — код сбрасывает другой сотрудник или команда на сервере.
- **В админке:** вкладка «Ждут запуска», кто отправил и кто запустил — в карточке кампании, сброс кода — на странице
  «Пользователи». Демо-режим повторяет правило двух человек.

**Проверка.** Алгоритм сверен с примерами RFC 6238. Одновременный запуск двумя сотрудниками, повтор кода, перебор, сброс и
смена `JWT_SECRET` — на настоящих Postgres и Redis; экраны — в e2e. Сквозной тест денежного пути запускает кампанию вторым
сотрудником и проверяет, что автору отказано. Смоук включает код на работающей установке и входит с ним через ingress.

**Найдено смоуком: обновление сервиса было заметно снаружи.** Под исчезал сразу, а Traefik узнаёт об этом с задержкой до
2 с. Запрос, ушедший в этот момент на старый адрес, ждал соединения до минуты. Теперь под перед остановкой отвечает ещё 5 с,
а соединения ждут не дольше 5 с, и запрос уходит соседнему поду. Смоук шлёт запросы всё время, пока сервис обновляется.

**Порядок раскатки.** Миграция 032, затем `campaign_manager`, затем фронтенд. Прежний фронтенд с новым сервисом черновик не
запустит.
- **После обновления каждый сотрудник настроит код** при следующем действии в админке — предупредите их заранее.
- **Сотрудников с правом запуска нужно хотя бы двое.** Черновики, созданные до обновления, тоже отправляют на запуск.

**Осталось**
- **Администратор может завести вторую учётку и запустить с неё сам.** Видно это только в логах: кто создал сотрудника и кто
  запустил. Закрыть это можно, если учётки выдаёт банк (единый вход), а не сама система.
- **Код можно выманить** поддельной страницей входа: от этого защищают аппаратные ключи, а не одноразовые коды.
- ✅ §57 **Менять бюджет запущенной кампании нельзя вовсе.** Нужен больше — создают новую, и её тоже запускают вдвоём.

## 55. Страница клиента

**Найдено**
- **Клиентской части не было.** Всё, что система умеет для клиента, было видно только в ответах API. Показать её целиком,
  от предложения до выплаты, было нечем.
- **Приложению неоткуда взять список своих предложений.** Подбор отдаёт только новые и расходует дневной предел показов,
  а принятые предложения не отдавал никто.

**Сделано**
- **Страница `/client/`:** предложения (принять, отложить, отказаться), ближайшая выплата, история с возвратами и
  сообщениями, отказ от категорий. Рассчитана на телефон и на широкий экран. Код админки в неё не попадает.
- **`GET /v1/mobile/offers/{user_id}`** — принятые и ждущие ответа предложения. Только чтение, показы не расходуются.
- **Вход — по ссылке банка** `/client/#token=…`: токен не уходит на сервер вместе с адресом и не остаётся в адресной
  строке. На стендах при `DEMO_LOGIN=true` можно выбрать клиента, но только придуманного (`external_id` начинается с
  `demo_`). По умолчанию выключено.

**Найдено браузерными тестами: сборка подменяла встроенные объекты JavaScript иконками.** Автоимпорт иконок брал из набора
и `Infinity`, `Map`, `File`. Из-за этого «не перечитывать никогда» превращалось в «перечитывать всегда», и страница
подбирала предложения при каждом возврате на вкладку. То же было на экране настройки кода входа, но там повтор запрещали и
другие настройки. Теперь такие имена автоимпорт не трогает.

**Проверка.** 18 браузерных тестов против заглушки, формат которой сверяется со схемами `mobile_api`; запросы — на настоящих
Postgres и Redis; вся страница — с настоящими `mobile_api` и `recommendation_api` на демо-данных. Смоук открывает страницу
через ingress и входит придуманным клиентом.

**Порядок раскатки.** `mobile_api`, затем фронтенд. Миграций нет.

**Осталось**
- **Как банк откроет страницу,** решает банк: в его приложении нужен экран со ссылкой и выпуск токена клиента.
- **Токен не продлевается.** Истёк — страница просит открыть её из приложения заново.
- **Страница только на русском** и только в светлой теме.

## 56. Честное обещание: запас бюджета и причины отказа

**Найдено**
- **Принятое предложение могло ничего не дать.** Бюджет тратится по порядку покупок. Клиент принял предложение, бюджет
  кончился раньше его покупки — кэшбэка нет, и клиенту об этом никто не говорит.
- **Страница клиента это скрывала.** Предложение оставалось в «Действуют сейчас», а при остановленной кампании молча
  пропадало. Почему за покупку ничего не пришло, знала только поддержка.
- **Мёртвое предложение занимало категорию.** Пока у него не вышел срок, другое в той же категории не предлагали и не
  принимали.
- **Принять можно было то, за что уже не заплатят:** приём не проверял ни бюджет, ни статус кампании.

**Сделано**
- **Запас бюджета (миграция 033).** Последние 10 % бюджета платят только за уже принятые предложения. Новых в это время нет:
  ни в подборе, ни среди ждущих ответа, и принять оставшиеся нельзя. Правило одно — функция `offerable_campaigns`.
- **Причина у каждого принятого предложения,** которое сейчас не сработает: кончился бюджет, акция остановлена, выбран
  предел за месяц или лимит на день, отозвано согласие, условия больше не подходят. Проверка та же, что у начисления.
- **«Без кэшбэка» в истории:** покупки за 90 дней, за которые ничего не начислено, и почему. Сегмент, RFM и контрольная
  группа клиенту не называются — «условия акции не подошли».
- **Категория освобождается,** когда у кампании принятого предложения кончился бюджет.
- **В админке** у кампании с остатком меньше 10 % написано, что новых предложений нет. Алерт о бюджете срабатывает на 85 %,
  а не на 95 %: раньше он приходил бы уже после остановки предложений.

**Проверка.** Граница запаса, совпадение остальных правил с `eligible_campaigns` и раскрытие функции в запросе — на
настоящем Postgres; каждая причина — через API; начисление из запаса — тестом движка; обе страницы — в браузере.

**Порядок раскатки.** Миграция 033, затем `recommendation_api`, `mobile_api`, `campaign_manager` и фронтенд. Прежние версии
с новой схемой работают, но запаса не соблюдают. После обновления кампании, у которых потрачено больше 90 %, перестанут
делать новые предложения.

**Осталось**
- **Запас — доля, а не гарантия.** При очень крупных покупках его может не хватить. Чаще всего выручает потолок за покупку.
- ✅ §63 **Принятое предложение может перестать подходить.** RFM клиента пересчитывается каждую ночь, а начисление проверяет
  его заново. Клиент теперь видит это на странице, но кэшбэка не получит. Чтобы платить по условиям на момент приёма, нужно
  новое правило о деньгах.

## 57. Пополнение бюджета и продление срока

**Найдено**
- **Алерт советовал то, чего нельзя сделать.** Он предупреждал, что бюджет кончается, но у запущенной кампании бюджет и
  срок не менялись вовсе. Оставалось создавать такую же кампанию заново и запускать её вдвоём.

**Сделано**
- **Кнопка «Бюджет и срок»** в карточке работающей или приостановленной кампании. Бюджет можно только увеличить, срок —
  только продлить; лишнее поле в запросе — ошибка, а не молчаливый пропуск.
- **Решают вдвоём (миграция 034).** Один просит, другой подтверждает или отклоняет с причиной. Свой запрос не подтвердить
  даже администратору — то же держит база. Пока решения нет, запрос можно отозвать.
- **История в карточке:** что было, что стало, кто решил. Кампании, которые ждут решения, — на вкладке «Ждут решения»,
  вместе с черновиками, отправленными на запуск.

**Проверка.** Ограничения базы — на настоящем Postgres; права, гонка двух решений и кампания, которая закончилась, пока
запрос ждал, — через API; просьба, отказ, подтверждение и отзыв — в браузере, в рабочем и демо-режиме.

**Порядок раскатки.** Миграция 034, затем `campaign_manager` и фронтенд. Прежний `campaign_manager` с новой схемой
работает.

**Осталось**
- **Завершённую кампанию не продлить.** Она завершается в день окончания, и вернуть её нельзя: просить нужно заранее.
- **Уже выданные предложения** заканчиваются в прежний срок: клиент видел именно эту дату.

## 58. Редкий ответ 504 на выполненный запрос

**Найдено.** Смоук Kubernetes упал на входе администратора: `campaign_manager` вход выполнил, а клиент вместо токена
получил ошибку. Предыдущий запрос был ровно за 30 секунд до этого, и предел ответа (`proxy-read-timeout`) — тоже 30.
Traefik отсчитывает его от последнего чтения и на простаивающем соединении: после 29,9 с простоя запросу остаётся 0,1 с.
Повторять такой запрос нельзя, сервис его уже выполнил. На Traefik 3.8.3 воспроизведено: из 60 запросов вокруг этой
границы 30 получили 504, а сервис обработал все 60.

**Сделано**
- **Traefik закрывает простаивающее соединение с сервисом через 5 секунд** вместо 60
  (`infrastructure/traefik/values.yaml`): у запроса всегда не меньше 25 секунд из 30. В том же опыте — 0 ошибок из 60.
- **Смоук сохраняет и журнал Traefik:** без него код ответа, который увидел клиент, было не узнать.

**Проверка.** `test_traefik_settings_match_the_chart` падает, если простой не короче предела ответа хотя бы вчетверо.

**Порядок раскатки.** Любой: обновить Traefik с новым файлом настроек, команда — в `docs/DEPLOYMENT.md`, шаг 4.

## 59. Реестр выплат

**Найдено**
- **Клиенту обещали то, чего не было.** 1-го числа планировщик сам ставил начислениям «выплачено», клиент получал
  сообщение «Пришёл кэшбэк», но денег никто не переводил: связи со счётом клиента в системе нет.
- **Банку нечего было передать:** списка, кому и сколько перевести, не существовало.

**Сделано**
- **Страница «Выплаты» и реестр (миграция 035).** Сотрудник формирует реестр из всего, что пора выплатить, скачивает файл
  для банка и подтверждает зачисление. Только тогда начисление становится «выплачено», а клиент получает сообщение.
- **Отказы банка.** При подтверждении перечисляют, кому не зачислено. Их кэшбэк остаётся к выплате и входит в следующий
  реестр. Номер, которого в файле нет, не проходит: ничего не меняется, пока список не исправлен.
- **Дважды не заплатить.** Открытый реестр один, а начисление не может попасть в банк второй раз, если по нему не было
  отказа, — это держит база. Суммы в реестре заморожены; покупка, которую вернули после, становится долгом клиента.
- **Право `payouts`** по умолчанию только у администратора, выдаётся в матрице прав. Кто сформировал и кто закрыл реестр,
  записывается.
- **Алерт `CashbackPayoutOverdue`:** срок наступил больше трёх дней назад, а реестра нет или он не подтверждён.
- **Клиент видит правду:** до 1-го числа — дату, после — «Переводим», после подтверждения — «Выплачено». Поддержка в
  карточке клиента видит номер реестра и отказ банка.

**Проверка.** Состав реестра, файл, отказы, возврат во время выплаты, удержание долга и двое сотрудников сразу — через API
на настоящем Postgres; ограничения базы — тестами миграции; даты у клиента сверены с календарём `campaign_manager`; обе
страницы — в браузере. Смоук Kubernetes проводит выплату целиком.

**Порядок раскатки.** Миграция 035, затем `campaign_manager`, `mobile_api` и фронтенд. Прежний `campaign_manager` с новой
схемой работает, но раз в час по-прежнему сам ставит «выплачено», поэтому не откладывайте его обновление, особенно в
начале месяца.

**Осталось**
- **Формат файла** — простой CSV. Если банку нужен другой (например, реестр 1С или XML), его придётся согласовать.
- **Прошлые выплаты.** Всё, что система пометила «выплачено» до обновления, в реестры не войдёт. Если деньги по ним не
  переводили, решать нужно отдельно.
- **Перевод по-прежнему делает банк.** Автоматическая отправка требует интеграции с ним.
- **Очень большой реестр.** На 200 тысячах покупок формирование занимает около 5 секунд, подтверждение — около 11. Ответ
  ждут не больше 30 секунд: реестр на полмиллиона покупок и больше придётся закрывать в фоне.

## 60. Уязвимые пакеты

**Найдено.** У закреплённых версий есть опубликованные уязвимости, и никто бы о них не узнал: проверки не было.
- **Сервисы:** `campaign_manager` и `mobile_api` — 3 пакета, `recommendation_api` — 14, `ml_training` — 11. Среди них
  разбор токенов входа (`python-jose` больше не поддерживается), веб-сервер (`starlette`) и MLflow 2.
- **Фронтенд** — 18 пакетов, в том числе `axios` и `react-router`, которые работают в браузере.
- **ETL** — сам Airflow 2.9 и ещё 31 пакет, который он приносит.

**Сделано**
- **Токены подписывает и проверяет PyJWT.** Формат не изменился, уже выданные токены действуют.
- **FastAPI 0.168, MLflow 3.19, LightGBM 4.7, Airflow 2.11.2** и всё, что они тянут за собой. Фронтенд — без единой известной
  уязвимости.
- **MLflow 3 настроен строже, чем по умолчанию:** отвечает только на свои адреса, не запускает чужие задания, не
  отправляет телеметрию. Базу прежней версии обновляет при запуске.
- **У ETL появился такой же lock-файл**, как у остальных. В нём версии, с которыми проверен Airflow, а где они уязвимы —
  новее. Образ собирается из облегчённого образа Airflow: лишних пакетов в нём нет.
- **Проверка `dependency-audit`** идёт каждый день и при каждой правке версий (`scripts/audit_dependencies.py`). Запускать
  её можно и вручную.
- **Загрузка в ClickHouse не сломалась на новом pyarrow:** он по-своему читал имя папки `dt=…` и отказывался открывать
  файл. Нашёл тест.

**Проверка.** Все наборы тестов сервисов, миграций и фронтенда — на новых версиях. Обучение, публикация и загрузка модели
проверены через настоящий сервер MLflow 3.19, база Airflow 2.9 обновлена до 2.11.2 на настоящем Postgres. На прежних версиях новая проверка
падает.

**Порядок раскатки.** Миграций нет. `ml_training`, `recommendation_api` и сервер MLflow обновляйте вместе: старый сервер не
примет модели от нового обучения. Базы MLflow и Airflow обновятся сами, вернуться на прежние версии после этого
можно только из резервной копии.

**Осталось**
- **Airflow 2 больше не исправляют:** 34 уязвимости самого Airflow и 4 в его веб-интерфейсе закрыты только в Airflow 3. Почти
  все — о правах одних пользователей интерфейса перед другими, а у нас там один администратор, и из интернета он закрыт.
  Переход на Airflow 3 — отдельная работа.
- **`lightgbm` и `pillow`:** по одной уязвимости без исправления. Первой нужен подложенный файл модели, второй —
  подложенная картинка; ни того ни другого сервисы извне не принимают.
- **Пакеты операционной системы в образах** проверка не видит: их обновляет новая сборка образа.

## 61. Журнал действий сотрудников

**Найдено.** Кто завёл учётку, поменял права роли или удалил кампанию, было видно только в логах, и то не всегда: удаление
и правка черновика имени сотрудника не записывали. Логи живут, сколько их хранит кластер, и читать их умеет не каждый.

**Сделано**
- **Таблица `staff_actions`** (миграция 036): кто, когда, что, над чем, что изменилось и почему. Записи только добавляются:
  `UPDATE`, `DELETE` и `TRUNCATE` отклоняет триггер.
- **Запись уходит одной транзакцией с действием.** Отказ или сбой не оставляют следа, а действие без записи не сохранится.
- **37 видов действий:** учётки, права, кампании, эксперименты, ML-лимиты, выплаты, «Операции», данные клиентов, входы. Сюда
  же попадают просмотр карточки клиента, выгрузка файла для банка и сброс кода командой на сервере.
- **Страница «Журнал»** для администратора: фильтр, поиск по сотруднику, кампании и номеру клиента, значения «было → стало»
  словами. Права на неё в матрице нет: она показывает и действия тех, кому доверено управлять учётками.
- **Личные данные.** Клиент записан внутренним номером, банковский подставляется при чтении. После обезличивания его нет и в
  журнале, а основание запроса в журнал не копируется. Паролей и ключей нет ни в каком виде.
- **Новое действие не забудут:** тест падает, если изменяющий маршрут ничего не пишет и не назван исключением.

**Проверка.** Полный сценарий на настоящем Postgres выполняет каждое из 37 действий и сверяет журнал; отдельно — отказы,
обезличивание, страницы и доступ. Запрет правки проверяют тесты миграции, страницу — тесты в браузере, запись о выплате —
смоук Kubernetes. Заодно исправлена гонка в тестах входа: «тихий» вход не дожидался второй волны запросов дашборда.

**Порядок раскатки.** Миграция 036, затем `campaign_manager` и фронтенд. Без миграции новый `campaign_manager` не сохранит ни
одного действия, даже вход. Прежний `campaign_manager` с новой схемой работает.

**Осталось**
- **Прошлого в журнале нет:** записи начинаются с обновления.
- **Неудачные входы** остаются в логах: перебор паролей забил бы журнал чужими адресами.
- **Действия мимо админки** (SQL-запросом, командами разбора очередей) видны только на странице «Операции» или не видны вовсе.
- **Владелец базы** может снять запрет и изменить записи. Защититься и от него — выгружать журнал во внешнее хранилище.
- **Срока хранения нет.** Записей немного: действий людей — десятки или сотни в день.

## 62. Все категории новым клиентам

**Найдено**
- **Новым клиентам предлагали 19 категорий из 47.** Кампанию на такси они увидели бы, на автосервис или стоматологию — нет,
  и нигде это не было сказано. По тому же списку до первой модели получают предложения все клиенты.
- **В мастере кампаний категорий было 12.** Кампанию на остальные 35 можно было создать только запросом к API, хотя клиент
  видит эти категории в приложении и может от них отказаться.
- **Вариант `PopularityRanker` в A/B-тестах** не знал места категорий за пределами двадцатки и ставил их в конец по оценке
  модели, а не по популярности.

**Сделано**
- **Новый клиент — кандидат на все 47 категорий,** начиная с популярных. Остаются те, где для него есть кампания. Алкоголь,
  табак и азартные игры по-прежнему не предлагаются никому.
- **Мастер кампаний знает все 47 категорий.** Сразу показаны 12 ходовых, остальные — по кнопке «Показать все категории» или
  поиску. Выбранная категория видна всегда. Названия появились и там, где раньше стоял код: в карточке клиента, на
  «Операциях» и в журнале.
- **Набор один на всю систему:** тест падает, если списки выдачи, мастера, приложения, признаков модели или фронтенда
  разошлись.

**Проверка.** Интеграционный тест: кампании в трёх самых редких категориях видны клиенту без признаков. Мастер — тест в
браузере. Поиск кампаний для новой выдачи стал дольше: 11 мс вместо 5 на 60 действующих кампаниях во всех категориях.
Клиентов с историей это не касается: для них по-прежнему отбирается 20 категорий.

**Порядок раскатки** любой, миграции нет.

**Осталось**
- **Клиенту с историей** модель отбирает 20 ближайших категорий из 47. Кампанию в далёкой от него категории он не увидит, а
  охват в мастере его посчитает.
- **Демо-поток покупок** (`tx_simulator`) идёт только по 30 категориям, кампания на остальные в демо начислений не даст.

## 63. Оплата по принятым предложениям

**Найдено**
- **Клиент терял обещанный кэшбэк из-за ночного пересчёта.** Он принял предложение, ночью сменился его сегмент или оценка
  RFM, и покупку уже не оплачивали, хотя сам он ничего не нарушил. Новое правило согласовано: платить по принятому.

**Сделано**
- **Кому предложить и кому заплатить — разные вопросы (миграция 037).** `payable_campaigns` — кампании, которые заплатят по
  принятому предложению. Сегмент, RFM и контрольную группу она не спрашивает: их проверили, когда клиент его принимал.
- **Остальное действует как раньше:** бюджет, дневной лимит, пределы за покупку и за месяц, срок предложения, даты и статус
  кампании, минимальная сумма, согласие клиента.
- **Правило по-прежнему одно.** `eligible_campaigns`, по которой предлагают, построена поверх новой функции, поэтому
  предложить можно только то, за что заплатят.
- **Везде одинаково:** начисление, ночная сверка, демо-данные и страница клиента — там больше нет отметки «не сработает» у
  клиента, который вышел из сегмента. Причины отказа тоже не называют того, что не проверялось.

**Проверка.** Все условия по одному — на настоящем Postgres: новая функция расходится с прежней только в сегменте, RFM и
контрольной группе. Начисление, сверка и страница клиента — своими тестами; на старом правиле они падают. В сквозном тесте
клиента выводят из сегмента между приёмом и покупкой. Скорость подбора кампаний не изменилась.

**Порядок раскатки.** Миграция 037, затем `transaction_listener`, `mobile_api` и ETL. Прежние версии на новой схеме работают
и платят по-старому. Сверка смотрит на 30 дней назад, поэтому после первого ночного запуска на «Операциях» могут появиться
покупки, которым отказали по старому правилу. Платить ли за них, решает администратор.

**Осталось**
- **Отозванное согласие** по-прежнему останавливает и принятые предложения: это условие новое правило не трогает.
