# CashBack — Система персонализированного кэшбэка

[![CI](https://github.com/aristarkhpanin-ctrl/CashBack/actions/workflows/ci.yml/badge.svg)](https://github.com/aristarkhpanin-ctrl/CashBack/actions/workflows/ci.yml)
[![nightly-smoke](https://github.com/aristarkhpanin-ctrl/CashBack/actions/workflows/nightly-smoke.yml/badge.svg)](https://github.com/aristarkhpanin-ctrl/CashBack/actions/workflows/nightly-smoke.yml)
[![codecov](https://codecov.io/gh/aristarkhpanin-ctrl/CashBack/branch/main/graph/badge.svg)](https://codecov.io/gh/aristarkhpanin-ctrl/CashBack)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue)](https://www.python.org/)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Pre-commit](https://img.shields.io/badge/pre--commit-enabled-brightgreen?logo=pre-commit)](https://pre-commit.com/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

> Реализация магистерской диссертации **«Система персонализированного кэшбэка
> на основе истории транзакций клиента»**. Каждый листинг и таблица из текста
> работы имеют конкретные файлы в этом репозитории — см. [Соответствие
> диссертации](#соответствие-диссертации) и [`docs/THESIS_MAPPING.md`](docs/THESIS_MAPPING.md).

## О проекте

Цель работы — построить production-ready систему, которая в реальном времени
рекомендует клиенту банка категории повышенного кэшбэка, основываясь на его
поведенческом профиле. Под капотом — двухступенчатая гибридная модель:
SVD++ для retrieval и LightGBM для ranking, обогащённая Business Rules
Engine с шестью бизнес-правилами и оптимизированным Optimal Send Time.
Стек **полностью соответствует таблице 13** диссертации; pipeline собран
через Airflow + Kafka + ClickHouse + Postgres + Redis + MLflow.

---

## Содержание

- [Архитектура](#архитектура)
- [Технологический стек](#технологический-стек-таблица-13)
- [Быстрый старт за 5 минут](#быстрый-старт-за-5-минут)
- [Скриншоты](#скриншоты)
- [Соответствие диссертации](#соответствие-диссертации)
- [Структура репозитория](#структура-репозитория)
- [Тестирование](#тестирование)
- [Развёртывание](#развёртывание)
- [Эффект кампании](#эффект-кампании)
- [A/B-эксперименты](#ab-эксперименты)
- [Документация и ADR](#документация)
- [Лицензия](#лицензия)

---

## Архитектура

```text
                   +------------------+
                   |  Web / Mobile    |
                   |   (frontend +    |
                   |    mobile-api)   |
                   +--------+---------+
                            | JSON / REST
        +-------------------+---------------------+
        v                   v                     v
 +-------------+   +----------------+   +----------------+
 | recommend.  |   | campaign-mgr   |   | mobile-bff     |
 | api (8001)  |   | api  (8002)    |   | api  (8003)    |
 |             |   |                |   |                |
 | retrieve -> |   | campaigns +    |   | trim model_    |
 | rank ->     |   | A/B + analytics|   | score, add     |
 | BRE filter  |   |                |   | category info  |
 +--+--------+-+   +-----+----------+   +--------+-------+
    |        |          |                        |
    v        v          v                        |
 Redis    MLflow ---> candidate-gen + LGBM       |
 (feat-     |         (model registry)           |
  store)    |                                    |
            |                                    |
 PostgreSQL OLTP <--------+         <------------+
   * users / campaigns    |  eligible_campaigns()
   * recommendations      |  payable_campaigns()
   * cashback_accruals    |
                          |
            +-------------+--------------+
            | transaction-listener (9100)|
            |  Kafka -> AccrualEngine -> |
            |  notification pipeline     |
            +-------------+--------------+
                          |
                          v
        Kafka cashback.accrued + recommendations.created
                          |
                          v
 ClickHouse (transactions_raw, user_rfm_features) <-- ETL/Airflow
```

* Полные **C4-диаграммы** (Context / Container / Component) и
  **IDEF0 / BPMN / UML** — в [`docs/architecture/`](docs/architecture/)
  как PlantUML-исходники + готовые PNG.
* Бизнес-логика BRE — 6 правил из таблицы 19 в порядке возрастания
  стоимости (cheap-checks first, FOR UPDATE last) — реализована в
  [`services/recommendation_api/app/bre/`](services/recommendation_api/app/bre/).

---

## Технологический стек (таблица 13)

| Слой               | Технология                          | Версия    | Где в репо |
|--------------------|-------------------------------------|-----------|------------|
| Язык backend       | Python                              | 3.11      | `services/*/pyproject.toml` |
| Web framework      | FastAPI                             | 0.168     | `services/*/app/main.py` |
| Async I/O          | asyncio + uvloop (uvicorn)          | 0.30      | `services/*/Dockerfile` |
| OLTP               | PostgreSQL                          | 16        | `db_migrations/`, `infrastructure/postgres/` |
| OLAP               | ClickHouse                          | 24.3      | `infrastructure/clickhouse/migrations/` |
| Cache & feature store | Redis                            | 7.2       | `services/*/app/feature_store.py` |
| Streaming          | Apache Kafka (KRaft)                | 3.7       | `infrastructure/kafka/schemas/`, `services/transaction_listener/` |
| Schema registry    | Confluent Schema Registry           | 7.6       | `docker-compose.yml` |
| Workflow           | Apache Airflow                      | 2.11      | `services/etl/dags/` |
| ML lifecycle       | MLflow                              | 3.19      | `services/ml_training/` |
| Ranking model      | LightGBM                            | 4.7       | `services/ml_training/app/trainer.py` |
| Retrieval model    | implicit (ALS)                      | 0.7       | `services/ml_training/app/svd_trainer.py` |
| Vector search      | FAISS                               | 1.15      | `services/recommendation_api/app/candidate_gen.py` |
| ORM                | SQLAlchemy 2.0 (async)              | 2.0       | `services/campaign_manager/app/models.py` |
| Frontend           | React + TypeScript + Vite           | 19 / 5    | `frontend/` |
| UI library         | Cashback2 design system + Recharts  | latest    | `frontend/src/components/cashback/` |
| State / data       | TanStack Query (live API + demo fallback) | 5   | `frontend/src/shared/api/` |
| Container          | Docker (multi-stage) + nginx        | 27 / 1.30 | `services/*/Dockerfile`, `frontend/Dockerfile` |
| Orchestration      | Kubernetes + Helm                   | 1.27 / 3.13 | `helm/cashback/` |
| CI/CD              | GitHub Actions + GHCR               | -         | `.github/workflows/` |
| Observability      | Prometheus + OpenTelemetry          | -         | `services/*/app/main.py` |
| Lint / Format      | ruff + mypy + prettier              | 0.6 / 1.11 / 3.3 | `ruff.toml`, `mypy.ini`, `.pre-commit-config.yaml` |

---

## Быстрый старт за 5 минут

```bash
git clone https://github.com/aristarkhpanin-ctrl/CashBack.git
cd CashBack

make env && make up          # .env со случайными секретами; Postgres + Redis + Kafka + ClickHouse + MLflow + Airflow
make migrate                 # alembic upgrade head + ClickHouse SQL; создаёт admin@bank.ru
make seed-users              # 10 000 синтетических users + профили (Avro)
make seed-history            # 90 дней истории транзакций -> Kafka transactions.raw
make trigger-etl             # cashback_daily_etl -> user_rfm_features
make seed-recommendations    # синтетические recommendations с accept_rate 5-15%
make train-models            # SVD++ -> LightGBM -> MLflow Production
```

После этого:

| URL                                    | Что внутри                                         |
|----------------------------------------|----------------------------------------------------|
| http://localhost:3000                  | **Frontend** — Dashboard / Campaigns / Analytics / ML-объяснения |
| http://localhost:3000/client/          | **Страница клиента** — предложения, начисления и выплаты глазами клиента ([вход](#страница-клиента)) |
| http://localhost:8001/docs             | Recommendation API — Swagger                       |
| http://localhost:8002/docs             | Campaign Manager API — Swagger                     |
| http://localhost:8003/docs             | Mobile BFF — Swagger                               |
| http://localhost:8080                  | Airflow UI (`admin` / `AIRFLOW_ADMIN_PASSWORD` из `.env`) |
| http://localhost:5000                  | MLflow Tracking + Model Registry                   |
| http://localhost:8085                  | Kafka UI (топики + сообщения)                      |
| http://localhost:8090                  | Adminer (Postgres + ClickHouse)                    |
| http://localhost:9090                  | Prometheus + алерты (`make up-obs`)                |
| http://localhost:3001                  | Grafana, дашборд CashBack Overview (`make up-obs`) |
| http://localhost:9091                  | Pushgateway — метрики batch-джобов ML (`make up-obs`) |

Полный набор make-целей: `make help`.

> **Секреты и первый вход.** Встроенных секретов нет: без `.env` docker compose
> не стартует (`required variable …_JWT_SECRET is missing a value: run make env` —
> с именем первого отсутствующего ключа),
> сервисы отказываются запускаться с пустым, коротким (< 32 байт) или публичным
> ключом. `make env` создаёт `.env` из `.env.example` (mode 600) и заполняет
> пустые значения: ключи `JWT_SECRET` / `SERVICE_JWT_SECRET` / `MOBILE_JWT_SECRET` —
> `openssl rand -hex 32`, пароли `ADMIN_BOOTSTRAP_PASSWORD` / `DEMO_USERS_PASSWORD` —
> `openssl rand -base64 18`; существующий `.env` не перезаписывает никогда.
> Вход в админ-панель (http://localhost:3000): **admin@bank.ru** с паролем
> `ADMIN_BOOTSTRAP_PASSWORD` из `.env` — его применяет миграция, создающая
> админа (`make migrate` на пустой БД; на старой БД со встроенным `admin/admin`
> миграция 008 заменяет им старый пароль и требует сменить его при первом
> входе; уже существующий другой пароль не меняется). Если `ADMIN_BOOTSTRAP_PASSWORD` пуст,
> миграция 002 (новая БД) или 008 (старая БД с `admin/admin`) один раз печатает
> строку `bootstrap admin password: …`, и этот пароль нужно сменить при первом
> входе (экран «Смена пароля»). Демо-логины `make seed-demo` — пароль
> `DEMO_USERS_PASSWORD` (пуст — случайный, печатается в сводке сидера); их
> старые публичные пароли (`marketer` / `analyst`) на старой БД заменяет уже
> `make migrate` (008): на `DEMO_USERS_PASSWORD` или на случайный, напечатанный
> один раз строкой `demo users password: …`, со сменой при первом входе.
> Подробнее — [«Аутентификация и авторизация»](#аутентификация-и-авторизация-stage-b).

> **Live / демо-режим фронтенда.** В шапке интерфейса показан бейдж источника данных:
> `LIVE API` — страницы читают кампании, воронку, матрицу отклика, динамику принятых
> предложений, канальную аналитику, A/B-эксперименты и SHAP-объяснения
> из backend-сервисов (создание/редактирование/статусы кампаний тоже пишутся в БД);
> `ДЕМО-ДАННЫЕ` — backend недоступен, интерфейс работает на встроенных mock-данных,
> так что UI можно демонстрировать и без docker-стека (`cd frontend && npm run dev`).
> Наполнить БД демо-данными: `make seed-demo`.
>
> **Realtime (SSE).** В live-режиме дашборд слушает `/events/stream`
> (агрегаты начислений из топика `cashback.accrued`): KPI обновляются
> без перезагрузки, в шапке — индикатор «обновлено N с назад». Запустите
> симулятор (`make stream-on`), чтобы увидеть движение цифр вживую.

---

## Скриншоты

> **Примечание.** Скриншоты делаются вручную после первого запуска
> (Claude Code не имеет доступа к браузеру). После `make up` сделайте
> 5 скриншотов и положите их в `docs/screenshots/` под указанными ниже
> именами — комментарии с `<!-- ![...] -->` ниже автоматически подхватят
> файлы, как только вы их добавите и удалите HTML-комментарии.

| Имя файла                                   | Что снять                                      |
|---------------------------------------------|-----------------------------------------------|
| `docs/screenshots/01_dashboard.png`         | http://localhost:3000 — KPI + heatmap + top-5 |
| `docs/screenshots/02_campaigns_wizard.png`  | http://localhost:3000/campaigns — Step 2 (AudiencePreview) |
| `docs/screenshots/03_analytics_funnel.png`  | http://localhost:3000/analytics — funnel + segment matrix  |
| `docs/screenshots/04_experiments.png`       | http://localhost:3000/experiments — z-test calculator |
| `docs/screenshots/05_mlflow.png`            | http://localhost:5000 — experiment + Production-tag модели |

<!-- ![Dashboard](docs/screenshots/01_dashboard.png) -->
<!-- ![Campaign Wizard](docs/screenshots/02_campaigns_wizard.png) -->
<!-- ![Analytics](docs/screenshots/03_analytics_funnel.png) -->
<!-- ![Experiments](docs/screenshots/04_experiments.png) -->
<!-- ![MLflow](docs/screenshots/05_mlflow.png) -->

---

## Соответствие диссертации

Полный mapping — в [`docs/THESIS_MAPPING.md`](docs/THESIS_MAPPING.md).
Краткий обзор главных артефактов:

| Пункт диссертации                            | Файл / папка |
|----------------------------------------------|--------------|
| **Глава 2.1** — сравнение алгоритмов          | `docs/adr/0007-lightgbm-as-ranker.md`, `docs/adr/0008-svdpp-as-retrieval.md` |
| **Глава 2.2** — IDEF0 / BPMN / C4 / UML      | `docs/architecture/*.puml` (+ PNG) |
| **Глава 2.2** таблица 9 — логическая схема   | `db_migrations/migrations/versions/001_init_oltp.py` |
| **Глава 2.3** — обоснование стека             | `docs/adr/0001`-`0012` |
| **Глава 3.1** листинг 1 — Avro-схема         | `infrastructure/kafka/schemas/transaction_event.avsc` |
| **Глава 3.1** листинг 3.2 — Kafka Consumer   | `services/etl/app/kafka_consumer.py` |
| **Глава 3.1** листинг 3.3 — Daily ETL DAG    | `services/etl/dags/cashback_daily_etl.py` |
| **Глава 3.1** листинг 3.4 — DataValidator    | `services/etl/app/validator.py` |
| **Глава 3.1** листинг 3.5 — DDL ClickHouse   | `infrastructure/clickhouse/migrations/001_create_transactions_raw.sql` |
| **Глава 3.1** листинг 3.6 — RFMComputer      | `services/etl/app/feature_eng.py` |
| **Глава 3.1** листинг 3.7 — LightGBM trainer | `services/ml_training/app/trainer.py` |
| **Глава 3.1** листинг 3.8 — promote_model    | `services/ml_training/app/promote_model.py` |
| **Глава 3.1** листинг 3.9 — Recommendation API | `services/recommendation_api/app/api/recommendations.py` |
| **Глава 3.2** листинг 3.10 — applicable filter | `services/campaign_manager/app/api/campaigns.py` (`APPLICABLE_SQL`) |
| **Глава 3.2** листинг 3.11 — TransactionListener | `services/transaction_listener/app/listener.py` |
| **Глава 3.2** листинг 3.12 — NotificationPipeline | `services/transaction_listener/app/notification/pipeline.py` |
| **Глава 3.2** листинг 3.13 — AudiencePreview | `frontend/src/components/cashback/pages/Campaigns.tsx` (StepAudience) |
| **Глава 3.2** листинг 3.14 — BRE_CASES test  | `services/recommendation_api/tests/unit/test_bre.py` |
| **Глава 3.2** таблица 18 — Campaign API      | `services/campaign_manager/app/api/campaigns.py` |
| **Глава 3.2** таблица 19 — 6 правил BRE      | `services/recommendation_api/app/bre/rules/` |
| **Глава 3.2** таблица 20 — A/B testing       | `services/campaign_manager/app/api/ab_testing.py` |
| **Глава 3.2** таблица 22 — Mobile API        | `services/mobile_api/app/api/mobile.py` |
| **Глава 3.3** таблица 23 — пирамида тестов   | `tests/`, `services/*/tests/`, `tests/load/locustfile.py` |
| **Глава 3.3** листинг 3.15 — testcontainers  | `tests/conftest.py` |
| **Глава 3.3** листинг 3.16 — CI/CD           | `.github/workflows/ci.yml` |
| **Глава 3.3** таблица 27 — ресурсы / HPA     | `helm/cashback/values.yaml` |

---

## Структура репозитория

```text
CashBack/
├── .github/                      # GitHub Actions, Dependabot, CODEOWNERS
│   ├── workflows/
│   │   ├── ci.yml                # 4 stages: lint -> test -> build -> deploy
│   │   ├── audit.yml             # known vulnerabilities in pinned packages, daily
│   │   └── nightly-smoke.yml     # full compose stack + seed + model + e2e
│   ├── dependabot.yml
│   └── CODEOWNERS
├── db_migrations/                # Alembic OLTP schema (chapter 2.2)
│   ├── alembic.ini
│   ├── migrations/versions/      # 001_init_oltp.py … 010_ab_control_variant.py
│   └── tests/                    # SQL money rules of 009 on a real Postgres
├── docs/
│   ├── DEPLOYMENT.md             # первая рабочая установка по шагам
│   ├── YANDEX_CLOUD.md           # то же в Yandex Cloud: облако создаёт Terraform
│   ├── BACKUP.md                 # резервные копии Postgres и восстановление
│   ├── architecture/             # PlantUML diagrams (rendered to PNG)
│   ├── adr/                      # 14 Architecture Decision Records (Nygard)
│   ├── screenshots/              # UI screenshots (manual)
│   └── THESIS_MAPPING.md         # full thesis to code mapping
├── frontend/                     # React 19 + Vite (Cashback2 design)
│   └── src/
│       ├── components/cashback/  # Layout, UI-примитивы, 6 страниц
│       ├── shared/api/           # axios-клиенты, адаптеры, live-хуки
│       ├── features/             # campaigns, analytics, ab-testing, recommendations
│       ├── pages/                # Dashboard / Campaigns / Analytics / Experiments
│       ├── client/               # страница клиента /client/ (отдельный бандл)
│       ├── shared/api/           # axios client, types, generated/
│       └── store/                # zustand wizardStore
├── helm/cashback/                # Helm chart (chapter 3.3, table 27)
│   ├── Chart.yaml
│   ├── values.yaml
│   ├── README.md
│   └── templates/                # Deployment / Service / HPA per service
├── infrastructure/
│   ├── postgres/init/01-init-databases.sh
│   ├── clickhouse/migrations/    # transactions_raw, user_rfm_features, buffer, refunds
│   └── kafka/schemas/transaction_event.avsc  # listing 1
├── scripts/
│   ├── init_db.sh                # idempotent PG + CH migrations
│   ├── load_customers.sql        # клиенты и согласия банка: CSV → Postgres
│   ├── trigger_etl.sh            # Airflow API trigger
│   ├── seed_recommendations.py   # binomial accept_rate by segment
│   ├── run_load_test.sh          # Locust headless
│   ├── helm-package.sh           # build dist/cashback-X.Y.Z.tgz
│   ├── k8s-smoke.sh              # чарт на kind: установка, модель, e2e, ingress
│   └── generate-api-types.sh     # openapi-typescript
├── services/
│   ├── recommendation_api/       # listing 3.9 — 3-stage pipeline + BRE
│   ├── campaign_manager/         # table 18 + 20 + analytics
│   ├── mobile_api/               # table 22 — BFF
│   ├── transaction_listener/     # listings 3.11 + 3.12
│   ├── etl/                      # listings 3.2 / 3.3 / 3.4 / 3.6
│   ├── ml_training/              # listings 3.7 + 3.8
│   └── tx_simulator/             # listing 1 — Avro generator
├── shared/python/cashback_shared/
├── tests/
│   ├── conftest.py               # testcontainers fixtures (listing 3.15)
│   ├── integration/              # 99 tests in 10 modules
│   ├── e2e/test_full_cashback_cycle.py  # 9-step cycle + stage C money checks
│   ├── load/locustfile.py        # 70/20/10 traffic mix
│   └── README.md
├── docker-compose.yml            # full local stack
├── Makefile                      # 35+ targets, see `make help`
├── ruff.toml
├── .pre-commit-config.yaml
├── README.md                     # this file
├── CHANGELOG.md
├── CONTRIBUTING.md
├── LICENSE                       # MIT
└── SECURITY.md
```

---

## Тестирование

Полная пирамида (chapter 3.3, table 23):

| Слой           | Где                              | Метрика                                             |
|----------------|----------------------------------|-----------------------------------------------------|
| **Unit**       | `services/*/tests/unit/`         | покрытие **>= 85 %** всего `app/` каждого сервиса, без исключений (tx_simulator — 55 %) |
| **Integration**| `tests/integration/`             | **119 тестов** в 10 модулях (Kafka loader, FeatureStore, Campaigns CRUD, BRE, Notifications, Recommendation flow, Avro → listener → начисление, демо-сидер, секреты стека, Helm) |
| **Integration (сервисы)** | `services/*/tests/integration/`, `db_migrations/tests/` | CI-джоб `service-integration`: mobile_api, ml_training, etl, recommendation_api, campaign_manager, transaction_listener (одноразовый оффер, retry/DLQ, сбой Postgres посреди пачки) и тесты миграции 009 (`db_migrations/tests/`) — каждое денежное правило в SQL |
| **E2E (stack)**| `tests/e2e/`                     | 9-шаговый «Полный цикл персонализированного кэшбэка» + шаг 10 этапа C: покупка ниже минимума категории и вторая покупка по тому же офферу не оплачиваются |
| **E2E (UI)**   | `frontend/e2e/`                  | **26 Playwright-тестов**: продакшен-бандл в демо- и live-режимах (логин, CRUD, SHAP, A/B, 0 console-ошибок) |
| **Contract**   | `services/campaign_manager/tests/unit/test_stub_contract.py` | payload'ы E2E-стаба валидируются Pydantic-схемами сервиса — расхождение контракта роняет CI |
| **API types**  | `frontend/src/shared/api/generated/` | TS-типы из OpenAPI всех трёх сервисов (faiss/tenacity застаблены в дампере); CI-джоб `api-types-drift` регенерирует и сверяет `git diff` — правка схем без `make gen-api-types` роняет сборку |
| **Load**       | `tests/load/locustfile.py`       | 1 000 задач в секунду / 5 мин — `GET /recommendations` 70 %, `POST /respond` 20 %, `GET /applicable` 10 %. Замеры — [AUDIT §42](docs/AUDIT.md) |

```bash
make test-unit          # gate >=85% per service
make test-integration   # tests/integration, по процессу pytest на модуль
make test-migrations    # db_migrations/tests (Docker или MIGRATIONS_IT_POSTGRES_DSN)
make test-e2e           # 1 test, ~3 s
make test-load          # -> test-reports/load-<ts>.html
make test-all           # последовательно
cd frontend && npm run test:e2e   # Playwright: demo + live против стаба
```

В CI E2E-джоб (`frontend-e2e`) собирает продакшен-бандл, поднимает его
через `vite preview` и гоняет оба режима; live — против
`frontend/e2e/stub_backend.py`, чей контракт закреплён Pydantic-тестами.
Джоб `api-types-drift` регенерирует TS-типы из OpenAPI и падает при
рассинхроне контракта.
Раз в сутки `nightly-smoke.yml` создаёт `.env` (`make env`), поднимает
полный docker-стек, прогоняет миграции, сид и API-smoke (вход паролем
bootstrap-админа из `.env`, `admin/admin` → 401, SSE / mobile BFF /
recommendation_api без токена → 401), обучает и продвигает в Production
ранжирующую модель (`make train-models`), ждёт её загрузки
в recommendation-api и гоняет e2e денежного пути (`make test-e2e`:
customer-токен демо-IdP, чужой токен → 403 / 404, ML-объяснение без
побочных эффектов; покупка ниже минимума категории не оплачивается,
вторая покупка по тому же офферу — тоже, даже если ключ оффера в Redis
остался). Интеграционные джобы CI генерируют случайные
`JWT_SECRET` / `SERVICE_JWT_SECRET` / `MOBILE_JWT_SECRET` на каждый прогон.

Текущие coverage-цифры (на момент тегирования v1.0.0):
`etl 96.7%` · `recommendation_api 91.5%` · `campaign_manager 98.3%` ·
`transaction_listener 94.9%` · `mobile_api 94.2%` · `ml_training 86.1%` ·
`tx_simulator 47.5%` (gate 40 %; orchestration исключена).

---

### Уязвимые пакеты

Каждый день и при каждой правке версий GitHub Actions (`dependency-audit`) сверяет закреплённые пакеты с базами известных
уязвимостей. То же самое вручную:

```bash
pip install pip-audit && python scripts/audit_dependencies.py
```

Если проверка покраснела, обновите пакет: для Python команда — в `pyproject.toml` сервиса, добавьте к ней
`-P <пакет>`; для фронтенда — `npm audit fix`. Когда исправления ещё нет, разберите, грозит ли уязвимость нам, и запишите её
с причиной в `ACCEPTED` в самом скрипте.

## Развёртывание

### Локально (Docker Compose)

```bash
make env        # один раз: .env со случайными секретами
make up
make migrate
```

### Kubernetes (Helm)

Рабочая установка по шагам, от пустых баз до первого кэшбэка, —
[`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md); в Yandex Cloud, вместе с базами, —
[`docs/YANDEX_CLOUD.md`](docs/YANDEX_CLOUD.md). Коротко:

```bash
make k8s-smoke      # чарт целиком на локальном kind: установка, модель, e2e

helm install cashback helm/cashback \
    --namespace cashback --create-namespace \
    --set image.repository=<owner>/<repo> --set image.tag=<sha коммита> \
    -f prod-values.yaml     # из helm/cashback/values-prod.example.yaml
```

Образы собирает и публикует CI с тегом-sha; `image.tag` обязателен. Миграции
накатывает Job чарта, поды сервисов ждут свою схему. Чарт не рендерится без
секретов (ключи сервисов, пароли Postgres, bootstrap-админа и Airflow) —
либо `externalSecrets.enabled=true`.
См. [`helm/cashback/README.md`](helm/cashback/README.md) — таблица всех
параметров `values.yaml` (replicas / resources / HPA), описание
NetworkPolicy, варианты secrets (inline vs `external-secrets-operator`) и
какой Deployment какой ключ получает.

### CI/CD

`.github/workflows/ci.yml` запускает 4-стадийный pipeline:
**lint-and-type -> test -> build -> deploy** на push в любую ветку и на
PR из форков (PR из веток репозитория уже проверены push-прогоном);
build/deploy — только push в default-ветку: образы публикуются в
`ghcr.io/aristarkhpanin-ctrl/cashback/<service>`.
Подробнее — листинг 3.16 диссертации.

---

## Наблюдаемость

Observability-стек вынесен в `docker-compose.observability.yml`, чтобы не
утяжелять базовый `make up`:

```bash
make up-obs     # основной стек + Prometheus, Alertmanager, Grafana, kafka-exporter
make down-obs
```

| Компонент | URL | Что смотреть |
|-----------|-----|--------------|
| Prometheus | http://localhost:9090 | вкладка **Alerts** — 15 правил: потоки данных, задержка, деньги, ETL, модель, живость сервисов |
| Alertmanager | http://localhost:9093 | маршрутизация; сработавшие алерты дублируются в `docker logs cashback-alert-logger` |
| Grafana | http://localhost:3001 (`admin` / `GRAFANA_ADMIN_PASSWORD` из `.env`) | provisioned-дашборд **CashBack Overview**: RPS, p95, consumer lag, освоение бюджетов, исходы начислений, PSI |

Правила алертинга — `infrastructure/prometheus/alerts.yml`:

| Алерт | Условие | Смысл |
|-------|---------|-------|
| `KafkaConsumerLagHigh` | lag > 10 000 за 5 мин | ETL/listener не успевает за потоком транзакций |
| `RecommendationLatencyHigh` | p95 > 100 мс за 5 мин | нарушен бюджет задержки горячего пути (гл. 3.1) |
| `CampaignBudgetNearlyExhausted` | освоение > 85 % | на 90 % кампания перестанет делать новые предложения, остаток — для уже принятых |
| `OperationRequestStuck` | действие со страницы «Операции» ждёт > 30 мин | исполнитель стоит, см. [«Страница „Операции“»](#страница-операции) |
| `OutboxStuck` | событие о начислении ждёт отправки > 5 мин | Kafka недоступна или цикл outbox стоит; начисления при этом идут |
| `UnpaidPurchasesFound` | ночная сверка нашла покупки без положенного кэшбэка | разобрать `unpaid_purchases_open`, см. [«Ночная сверка»](#ночная-сверка) |
| `PurchasesDeadLettered` | за час сервис начислений отложил сообщения в DLQ | разобрать на странице «Операции», см. [«Отложенные покупки»](#отложенные-покупки) |
| `EtlRecordsSetAside` | в карантине ETL есть записи, кроме повторных доставок | разобрать на странице «Операции», см. [«Отложенные покупки»](#отложенные-покупки) |
| `PostgresBackupOverdue` | проверенной копии Postgres нет больше 26 часов | копия не сделана или не восстановилась, см. [`docs/BACKUP.md`](docs/BACKUP.md#алерт) |
| `EtlStageOverdue` | этап ночного ETL не проходил больше 26 часов | запуск упал или его не было, см. [«Ночной запуск ETL»](#ночной-запуск-etl) |
| `BudgetLedgerMismatch` | `budget_spent` ≠ сумме начислений кампании | начисления или бюджет правили в обход движка |
| `ModelDriftDetected` | PSI > 0.2 за 10 мин | дрейф признаков, авто-продвижение заблокировано |
| `ModelTrainingOverdue` | модель не обучалась больше 8 дней | обучение упало или его не было, см. [«Переобучение модели»](#переобучение-модели) |
| `ModelRejected` | новую модель забраковала проверка качества | в работе осталась прежняя, см. [«Переобучение модели»](#переобучение-модели) |
| `ProductionModelMissing` | модель работала, а версии Production в MLflow больше нет | вернуть версию до перезапуска подов, см. [«Переобучение модели»](#переобучение-модели) |
| `CashbackPayoutOverdue` | кэшбэк пора выплатить больше 3 дней, а реестра нет или он не подтверждён | клиенты ждут деньги, см. [«Выплата»](#выплата) |
| `SchedulerJobOverdue` | задача планировщика campaign_manager или mobile_api пропустила два запуска | другие алерты смотрят на старые числа, а закончившиеся кампании числятся активными, см. [«Планировщики сервисов»](#планировщики-сервисов) |
| `ServiceDown` | up == 0 за 2 мин | сервис перестал отвечать на scrape |

Метрики `campaign_budget_utilization_ratio` и `ml_online_ctr{model_version}`
экспортируются планировщиком campaign_manager (`app/scheduling.py`) на каждом
тике; batch-метрики обучения (`ml_last_psi`, `ml_last_promotion_result`)
ml_training пушит в **Pushgateway** (:9091, поднимается `make up-obs`); идемпотентность
денежного контура закреплена интеграционными тестами
(`services/transaction_listener/tests/integration/test_accrual_engine_pg.py` и
`test_listener_kafka.py` — одноразовость оффера, повторная доставка, сбой
Postgres посреди пачки, DLQ, дневной лимит при 20 параллельных покупках;
`services/campaign_manager/tests/integration/test_money_integrity.py` —
архив вместо удаления, гонка activate ↔ планировщик). Исходы начислений —
`accrual_engine_total{outcome}`, повторы после сбоя или ошибки —
`transaction_listener_retries_total`, сбои задач планировщика —
`scheduler_job_failures_total{task}`, время последнего успеха —
`scheduler_job_last_success_timestamp_seconds{task}`.

---

## Аутентификация и авторизация (stage B)

Модель угроз, решения и остаточные риски — [ADR-0013](docs/adr/0013-auth-hardening.md).

**Три ключа — три назначения** (утечка одного не даёт подделать остальные):

| Переменная | Подписывает / проверяет | Для чего |
|------------|-------------------------|----------|
| `JWT_SECRET` | campaign_manager | access / refresh / SSE-токены админ-панели |
| `SERVICE_JWT_SECRET` | mobile_api и campaign_manager подписывают, recommendation_api проверяет | service-токены в recommendation_api |
| `MOBILE_JWT_SECRET` | mobile_api проверяет; IdP банка (в демо — `scripts/mint_customer_token.py`) подписывает | customer-токены мобильного BFF |

Каждый сервис получает только свои ключи (docker-compose, Helm): ни
mobile_api, ни recommendation_api не знают `JWT_SECRET`. Все токены — HS256
с `iss` / `aud` / `type` / `exp`, чужой тип или аудитория — 401.

**Админ-панель (campaign_manager).** `POST /auth/login` → access (15 мин) +
refresh (7 дней); 5 неудачных попыток на (email, IP) и 30 попыток на IP за
15 мин → 429 с `Retry-After` (Redis; если он недоступен — вход без лимита
и ошибка в логе). IP клиента за прокси uvicorn берёт из `X-Forwarded-For`
только от `FORWARDED_ALLOW_IPS`: в compose это закреплённый адрес nginx
фронта (`172.28.0.10`), в Helm — обязательный при ingress
`campaignManager.forwardedAllowIps`. Refresh-токены одноразовые: повторное предъявление
отзывает всю цепочку (`POST /auth/refresh`), `POST /auth/logout` отзывает её
явно. Роль и активность читаются из БД на каждом запросе: смена роли,
деактивация или смена пароля (`token_version`) сразу отзывают все токены
пользователя. Сгенерированный миграцией пароль админа требует смены
(`POST /auth/change-password`, ≥ 12 символов): до неё токен годится только
для `/auth/me` и смены пароля (403 `password change required`).

**Одноразовый код.** Одного пароля для входа мало: при первом входе сотрудник сканирует
QR-код приложением-аутентификатором (подойдёт любое с TOTP), а дальше вводит код из него
каждый раз. Пока код не настроен, токен годится только для этого и `/auth/me`
(403 `one-time code setup required`).

- Код действует один раз. После 10 попыток за 15 минут учётка ждёт (429).
- **Телефон потерян** — код сбрасывает другой сотрудник с правом `users` на странице
  «Пользователи», администратору — только администратор. Сеансы при этом завершаются. Свой код
  сбросить нельзя. Если сбросить некому:
  ```bash
  docker compose exec campaign-manager python -m app.login_code reset admin@bank.ru
  ```
- Ключи лежат в базе зашифрованными, шифр выводится из `JWT_SECRET`. Сменили его — все
  настроят код заново.
- `LOGIN_CODE_REQUIRED=false` выключает код. Так работают demo-значения Helm и docker compose
  (`.env`), во всех остальных установках код обязателен.

Права — ключи `dashboard`, `campaigns_view`, `campaigns_create`,
`campaigns_edit`, `campaigns_approve`, `campaigns_delete`, `analytics`, `customers`, `payouts`, `users` на каждом
маршруте (полная таблица — контракт в ADR-0013; тест
`test_route_permissions.py` падает на маршруте без права). Значения по
умолчанию (ADMIN меняет матрицу в UI, `PATCH /roles/{role}/permissions`):

| Право | ADMIN | MARKETER | ANALYST | SUPPORT |
|-------|:-----:|:--------:|:-------:|:-------:|
| `dashboard`, `campaigns_view` | ✅ | ✅ | ✅ | ❌ |
| `campaigns_create`, `campaigns_edit` (в т.ч. мутации A/B) | ✅ | ✅ | ❌ | ❌ |
| `campaigns_approve` ([запуск чужого черновика](#запуск-кампании), [пополнение и продление](#пополнение-и-продление)) | ✅ | ✅ | ❌ | ❌ |
| `campaigns_delete` | ✅ | ❌ | ❌ | ❌ |
| `analytics` (аналитика, эксперименты, ML, ML-лимиты на чтение) | ✅ | ❌ | ✅ | ❌ |
| `customers` ([карточка клиента](#карточка-клиента)) | ✅ | ❌ | ❌ | ✅ |
| `payouts` ([реестры выплат](#выплата)) | ✅ | ❌ | ❌ | ❌ |
| `users` (`/auth/users`, чтение матрицы прав) | ✅ | ❌ | ❌ | ❌ |

Только ADMIN, без делегирования: правка матрицы прав, `PUT /ml-limits`
(kill switch), создание / повышение до ADMIN и правка ADMIN-аккаунтов.
Удаления пользователей нет — только деактивация (`is_active=false`), ради
аудит-следа.

**Журнал действий сотрудников** — страница «Журнал» (`GET /journal`), только роль ADMIN. Видно, кто,
когда, что сделал и что изменилось: учётки и права, кампании от черновика до удаления, эксперименты,
ML-лимиты, выплаты, решения на странице «Операции», просмотры карточек клиентов и входы. Ищут по
сотруднику, названию кампании и номеру клиента.

- Запись сохраняется вместе с самим действием, одной транзакцией: либо есть оба, либо ни одного.
- Изменить или удалить запись нельзя, это не даёт база (`staff_actions`, миграция 036). Владелец базы
  может снять запрет сам, поэтому права на неё выдавайте отдельно.
- Паролей и ключей в журнале нет. Клиент записан внутренним номером: после
  [обезличивания](#личные-данные) его банковский номер исчезает и отсюда.
- Сброс кода командой на сервере записан как «командой»: кто её выполнил, система не знает.
- Неудачных входов здесь нет, они в логах сервиса: `login_failed`.
- Записи начинаются с установки этой версии, более ранние действия — только в логах. Срока хранения нет.

Демо-доступы: **admin@bank.ru** — пароль `ADMIN_BOOTSTRAP_PASSWORD` из `.env`
(см. [«Быстрый старт»](#быстрый-старт-за-5-минут)); после `make seed-demo` —
m.sokolova@bank.ru (MARKETER), d.ivanov@bank.ru (ANALYST) и
e.morozova@bank.ru (SUPPORT) с паролем `DEMO_USERS_PASSWORD`. Старые публичные пароли демо-логинов (`marketer` /
`analyst`) заменяет миграция 008 (и сидер). Фронтенд в live-режиме не
показывает учётных данных.

**Realtime (SSE).** `GET /events/stream` требует короткий одноразовый
SSE-токен (`POST /events/token`, право `dashboard`, 60 с) в `?token=`; без
него или повторно — 401. Право `dashboard` проверяется и при подключении, и
раз в минуту у открытого потока (отключённый или лишённый права
пользователь теряет поток); на пользователя — не больше
`SSE_MAX_SUBSCRIBERS_PER_USER` (5) потоков на процесс, сверх — 429.

**Мобильный BFF (mobile_api).** Каждый `/v1/mobile/*` требует customer-токен
(`aud cashback-mobile`, `iss` = `MOBILE_JWT_ISSUER`); `{user_id}` в пути
должен совпадать с `sub` (иначе 403), отклик на чужую рекомендацию — 404.
В проде токены выпускает IdP банка; в демо — скрипт:

```bash
USER_ID=$(docker exec cashback-postgres psql -U cashback -Atc "SELECT user_id FROM users LIMIT 1")
TOKEN=$(python3 scripts/mint_customer_token.py --user-id "$USER_ID" --ttl 3600)   # MOBILE_JWT_SECRET из .env
curl -H "Authorization: Bearer $TOKEN" "http://localhost:8003/v1/mobile/recommendations/$USER_ID"
```

Что ещё нужно приложению, кроме подбора новых предложений:

| Запрос | Что отдаёт |
|--------|------------|
| `GET /v1/mobile/offers/{user_id}` | предложения клиента: `accepted` — принятые, по которым ещё можно купить, `open` — ждут ответа. Только чтение: дневной предел показов не расходуется |
| `POST /v1/mobile/recommendations/{id}/respond` | принять, отложить, отказаться |

**Отказ от категорий.** Клиент сам решает, по каким категориям кэшбэк ему не
предлагать:

| Запрос | Что делает |
|--------|------------|
| `GET /v1/mobile/categories/{user_id}` | все категории с отметкой `excluded` |
| `PUT /v1/mobile/categories/{user_id}/excluded/{mcc}` | больше не предлагать категорию |
| `DELETE /v1/mobile/categories/{user_id}/excluded/{mcc}` | снова предлагать |

Отказ действует со следующего запроса рекомендаций; напоминания и уведомления по
категории скрываются, пока клиент её не вернёт. Принятое до отказа предложение
остаётся в силе: кэшбэк по нему начислится.

**Алкоголь, табак и азартные игры** (MCC 5921, 5993, 7995) не предлагаются
никому. В списке категорий их нет, а создание кампании с такой категорией
отвечает 422. Список — `NOT_OFFERED_MCC` в трёх сервисах, менять его нужно
везде сразу: `recommendation_api/app/candidate_gen.py`,
`mobile_api/app/mcc_registry.py`, `campaign_manager/app/reference_data.py`.

**recommendation_api** принимает только service-токены (`SERVICE_JWT_SECRET`,
`aud recommendation-api`): боевую выдачу `GET /recommendations/{user_id}` —
только от `iss mobile-api`, read-only `GET /recommendations/{user_id}/explain`
(страница «ML-объяснения» через campaign_manager `GET /ml/explain/{user_id}`,
право `analytics`) — только от `iss campaign-manager`. Админский токен там
— 401, токен не того сервиса — 403; выключателя проверки нет.

**CORS.** `CORS_ORIGINS` — явный список (запятые или JSON); `*` сервисы не
принимают. UI ходит same-origin через nginx, compose разрешает
`http://localhost:3000,http://localhost:5173`.

> Компромисс демо-стенда: refresh-токен хранится в localStorage
> (нет httpOnly-cookie сессий); в проде — BFF-cookie или IdP. Остальные
> известные ограничения — раздел «Residual risks» ADR-0013.

---

## Деньги: начисления и кампании (stage C)

Решения и остаточные риски — [ADR-0014](docs/adr/0014-money-integrity.md).

* **За что кампания платит** — SQL-функция `payable_campaigns(user, mcc, amount, at)`
  (миграция 037): статус и архив, окно дат `start_date <= at < end_date`,
  категория и её минимум, **последнее** согласие `personalised_cashback`, остаток
  бюджета, дневной лимит (сутки — по Москве) и предел клиента за месяц. По ней
  платит transaction_listener, её же берут ночная сверка и сидер.
* **Кому кампанию предлагают** — `eligible_campaigns` с теми же аргументами: те же
  кампании, но только если клиент подходит по сегменту, RFM (неизвестная оценка —
  не подходит) и не в контрольной группе. Это проверяют, когда он получает и
  принимает предложение. Ночной пересчёт может вывести его из сегмента, но за
  принятое заплатят: обещание уже дано.
* **Запас бюджета для принятых предложений** (миграция 033). Последние 10 %
  бюджета платят только за то, что клиент уже принял. Предлагают кампанию по
  `offerable_campaigns` — это `eligible_campaigns` без кампаний, у которых остался
  только запас. Её зовут recommendation_api, приём предложения в `mobile_api` и
  `GET /campaigns/applicable/{user_id}`; своих условий нет ни у кого. Бюджет не
  превышается, поэтому при очень крупных покупках запаса может не хватить: тогда
  клиент увидит причину на своей странице.
* **Сумма кэшбэка** — `calculate_cashback(campaign, mcc, amount)`: 0 вне категорий и
  ниже минимума категории (а без него — минимума кампании).
* **Потолок кэшбэка** — два необязательных предела кампании (миграция 029): за
  одну покупку и на клиента за покупки одного месяца (по Москве). Покупка сверх
  предела не отклоняется, за неё платят до предела. Клиенту, который свой месяц
  выбрал, кампанию до следующего месяца не предлагают. Возврат освобождает место
  в месяце, но прежние начисления не пересчитывает. Сумму с обоими пределами
  считает `purchase_cashback(campaign, user, mcc, amount, at)`: её зовут
  начисление, ночная сверка и сидер. `mobile_api` отдаёт пределы вместе с
  предложением: `max_cashback_per_purchase` и `max_cashback_per_month`.
* **Оффер и покупка оплачиваются один раз.** Начисление — одна транзакция
  Postgres: блокировка рекомендации (`ACCEPTED` не позже покупки, не истекла
  к моменту покупки) и кампании, `payable_campaigns` на время покупки,
  дневной лимит (расход за покупки того же дня) и бюджет без
  частичных выплат, `UNIQUE (recommendation_id)` и частичный `UNIQUE (transaction_id)` для начислений с оффером
  в `cashback_accruals` — повтор покупки из Kafka не платит её второй раз и
  по офферу другой кампании. Ключ `accepted_offers:*` в Redis снимается после
  COMMIT только если в нём всё ещё этот оффер; потерянный DEL безопасен.
* **Kafka:** офсет не коммитится при временной ошибке (seek назад, backoff
  1 → 30 с); сообщение, которое обработать нельзя (не Avro, нет полей), уходит
  в `transactions.accrual.dlq` с ошибкой в заголовках; группа начислений
  стартует с `earliest`.
* **Журнал начислений не удаляется.** `DELETE /campaigns/{id}` — только
  черновик без истории (иначе 409 «archive it instead»), остальное —
  `POST /campaigns/{id}/archive` (PAUSED / COMPLETED); архив скрыт из списков
  (`?include_archived=true`) и KPI дашборда, его статус больше не меняется.
  FK на кампанию — `ON DELETE RESTRICT`.
* **Статусы** меняются compare-and-set; триггер `trg_campaign_status_guard`
  не пускает переходы вне FSM — COMPLETED не «оживает». `activate` после
  `end_date` → 409, до `start_date` — можно (`starts_in_future`).
* **Бюджет тратит только начисление**: «резерв» `POST …/budget/check` убран,
  вместо него `GET /campaigns/{id}/budget` (остаток, расход за сутки).
* **Kill switch ML-лимитов** закрыт при сбое: `PUT /ml-limits` при
  недоступном Redis → 503 (изменение сохранено), отдельная задача
  планировщика переиздаёт снапшот каждые 60 с.
* **Демо-данные** (`make seed-demo`) подчиняются тем же правилам:
  `rfm_score` демо-клиентов — RFM-квинтиль, офферы — только в положенные
  кампании, начисление — только по своей ACCEPTED-рекомендации.
* **Обновление работающей системы до 009 — в таком порядке:**
  1. выкатить новый `transaction_listener` и дождаться, пока старые поды
     уйдут (на схеме 008 новый listener не начисляет, а повторяет — offset
     стоит, покупки ждут в Kafka);
  2. `make migrate` (`alembic upgrade head`) — в тихое окно: 009 держит
     ACCESS EXCLUSIVE на users / campaigns / recommendations / accruals /
     consents до COMMIT (секунды на миллион строк), блокировки берёт сразу и
     ждёт не дольше `lock_timeout` 5 с (не дождалась — откат, повторить);
  3. выкатить `campaign_manager` и `recommendation_api` (им нужна 009).

  Обратный порядок теряет деньги: listener до этапа C зовёт удалённую
  2-аргументную `calculate_cashback`, логирует ошибку и всё равно сдвигает
  offset. Начисления, сделанные до 009, миграция привязывает к офферам,
  которые они оплатили, — второй раз эти офферы не платят.

### Запуск кампании

Кампанию запускают двое: автор отправляет черновик, другой сотрудник проверяет условия и запускает его
или возвращает с причиной. Черновики, которые ждут решения, — на вкладке «Ждут решения».

| Действие | Запрос | Право |
|----------|--------|-------|
| Отправить на запуск | `POST /campaigns/{id}/submit` | `campaigns_edit` |
| Запустить | `POST /campaigns/{id}/approve` | `campaigns_approve` |
| Вернуть на доработку | `POST /campaigns/{id}/return` | `campaigns_approve` |

* **Ни автор, ни отправивший запустить не могут,** даже администратор: 403, то же держит ограничение
  `ck_campaign_two_people` в базе. Поэтому сотрудников с этим правом нужно хотя бы двое.
* **Запускают то, что видели.** Правка отзывает отправку, а запуск и возврат передают `submitted_at`
  открытой версии: если черновик успели изменить, ответ — 409.
* **Пауза, продолжение и завершение** второго сотрудника не требуют: условий запущенной кампании они
  не меняют. Бюджет и срок меняют вдвоём — [ниже](#пополнение-и-продление).
* Кто запустил и когда, видно в карточке кампании. У запущенных до миграции 032 этих сведений нет.

### Пополнение и продление

У запущенной кампании бюджет можно только увеличить, а срок — только продлить: ставка, категории и
остальное клиентам уже обещаны. В карточке кампании — кнопка «Бюджет и срок»; решает другой сотрудник,
запрос ждёт его на вкладке «Ждут решения».

| Действие | Запрос | Право |
|----------|--------|-------|
| Попросить денег или дней | `POST /campaigns/{id}/changes` — `budget_total`, `end_date` или оба | `campaigns_edit` |
| Подтвердить | `POST /campaigns/{id}/changes/{change_id}/approve` | `campaigns_approve` |
| Отклонить с причиной | `POST /campaigns/{id}/changes/{change_id}/reject` | `campaigns_approve` |
| Отозвать запрос | `DELETE /campaigns/{id}/changes/{change_id}` | `campaigns_edit` |

* **Свой запрос не подтвердить,** даже администратору: 403 и `ck_campaign_change_two_people` в базе.
  Автор кампании подтвердить чужой запрос может.
* **До решения кампания работает по-прежнему,** после — новые бюджет и срок действуют сразу. Если
  предложения остановились из-за бюджета, они появятся снова.
* **Меняют только работающую или приостановленную.** Завершённую не вернуть: создайте новую. Кампания
  завершается сама в день окончания, поэтому продлевать нужно заранее.
* **Уже выданные предложения** действуют до даты, которую клиент видел: продление её не сдвигает.
* Кто просил, кто решил и что изменилось — в таблице `campaign_changes` (миграция 034) и в карточке
  кампании.

### Выплата

Кэшбэк выплачивается **с 1-го числа месяца, следующего за месяцем покупки**. Деньги
переводит банк, система со счётом клиента не связана. Поэтому выплату проводит
сотрудник с правом `payouts` (по умолчанию — администратор) на странице «Выплаты»:

1. **Сформировать реестр.** В него входит всё начисленное за покупки прошлых месяцев.
   Суммы с этого момента не меняются.
2. **Скачать файл и передать банку.** CSV: `customer` — номер клиента в банке
   (`users.external_id`), `amount` — сумма, `currency`. Одна строка на клиента.
3. **Подтвердить зачисление,** когда банк о нём сообщит. Кому банк отказал — перечислить:
   их кэшбэк останется к выплате и войдёт в следующий реестр.

Только после подтверждения начисление становится `PAID`, а клиент видит «Выплачено» и
сообщение о пришедшем кэшбэке. До этого на его странице — «Переводим».

* **Открытый реестр один.** Новый можно сформировать, когда прежний подтверждён или
  отменён. Отменяйте, только если банк файл не получил: иначе за те же покупки заплатят
  дважды.
* **Подтвердить назад нельзя.** База не даёт отправить в банк одно начисление второй
  раз, если по нему не было отказа.
* **О забытой выплате** сообщает алерт `CashbackPayoutOverdue`: срок наступил больше
  трёх дней назад, а реестра нет или он не подтверждён.
* **Долг после возврата** удерживается при формировании реестра. Если он забрал всё,
  клиента в файле нет, а реестр всё равно нужно подтвердить: этим долг закрывается.
* **Покупку вернули, пока реестр у банка** — сумма в файле прежняя, разница станет
  долгом клиента.
* Считается месяц покупки (`transaction_at`), а не начисления. Месяц начинается
  в полночь по Москве; другой часовой пояс — `CASHBACK_PAYOUT_TIMEZONE` в `.env`
  (compose) или `config.cashbackPayoutTimezone` (Helm). Сутки дневного лимита от
  неё не зависят: они московские, пояс задан в SQL-функции `cashback_day_start`.
* Пауза кампании и отзыв согласия начисленное не отменяют, возврат покупки —
  отменяет.

**Что видит клиент.** `upcoming_payouts` в `GET /v1/mobile/cashback/balance/{user_id}` —
суммы по датам, ближайшая первой (вместе — `pending_amount`), а `payout_date` в истории —
дата по каждой покупке. Дата уже наступила, а начисление ещё `PENDING` — деньги
переводят. Покупку прошлого месяца, начисленную после 1-го числа, обещают к следующему
1-му: реестр к этому времени могли отправить.

О выплате сообщает приложение: `GET /v1/mobile/notifications/{user_id}` отдаёт рядом с
офферами (`type: "offer"`) сообщение `type: "cashback_paid"` — одно на месяц выплаты,
общей суммой, за текущий и прошлый месяц. Оно собирается из журнала начислений, поэтому
не теряется и не повторяется. Push, e-mail и SMS о выплате не отправляются.

### Возврат покупки

О возврате сообщает источник покупок: событие в топике `transactions.refunds`
(схема `infrastructure/kafka/schemas/refund_event.avsc`: свой id возврата, id
покупки, клиент, сумма). Обрабатывает его `transaction_listener`.

* **Кэшбэк уменьшается пропорционально.** Вернули 400 из 1000 ₽ — остаётся 60 %
  кэшбэка, вернули всё — ноль. Отменённое возвращается в бюджет кампании и в
  дневной лимит дня покупки.
* **Кэшбэк уже выплачен** — лишнее удержат из следующих выплат этого клиента,
  начиная с ближайшей. Если выплат больше нет, долг просто ждёт: деньги с клиента
  никто не списывает.
* **В приложении.** Баланс отдаёт `refund_debt` (сколько удержат) и
  `upcoming_payouts` уже за его вычетом, история — `refunded_amount`; покупка,
  возвращённая целиком, видна со статусом `CANCELLED`. Почему кэшбэка стало
  меньше, объясняет сообщение `type: "cashback_refund"` в
  `GET /v1/mobile/notifications/{user_id}`: сколько вернули, сколько кэшбэка
  отменено, сколько осталось и сколько удержат (`to_withhold`), если он уже
  выплачен. Одно на покупку, за текущий и прошлый месяц; следующий частичный
  возврат меняет суммы в нём же. Push, e-mail и SMS не отправляются.
* **Возврат пришёл раньше покупки** — кэшбэк начислят сразу за вычетом
  возвращённого. Если вернули всё, оффер остаётся клиенту для следующей покупки.
  Возврат уже оплаченной покупки оффер не возвращает.
* **Повтор** возврата с тем же `refund_id` ничего не меняет. Возврат с битыми
  полями или чужой покупки попадает в «Отложенные покупки».

Проверить на стенде: `docker exec cashback-tx-simulator python -m app.simulator
refund <transaction_id> <user_id> <сумма>`.

**Признаки клиента.** Ночной ETL забирает возвраты в ClickHouse и считает
RFM-признаки, а по ним `users.rfm_score` и рекомендации, только по тому, что
клиент оставил себе. Частично возвращённая покупка входит оставшейся суммой,
возвращённая целиком — не входит вовсе. Клиент, вернувший всё, выглядит как тот,
кто ничего не купил. Сами покупки в `transactions_raw` не меняются. За вычетом
возвратов и только [у клиентов с согласием](#личные-данные) их показывает
представление `purchases_net`: все расчёты читают его.

### Ночной запуск ETL

DAG `cashback_daily_etl` идёт раз в сутки, в 02:00 UTC. Каждый этап, закончившись,
отмечает время в таблице `etl_stage_success`. Алерт `EtlStageOverdue` срабатывает,
когда отметке больше 26 часов: этап упал, до него не дошла очередь или запуска не
было вовсе. Пока ETL не запустился ни разу, отсчёт идёт от миграции 018.

| Этап | Что отстаёт, пока он не прошёл |
|------|--------------------------------|
| `personal_data` | запросы на обезличивание ждут, список согласий вчерашний, новые покупки не загружаются |
| `load` | новых покупок нет в ClickHouse: отстают аналитика, признаки и сверка |
| `features` | возвраты в признаках, RFM-признаки модели и `users.rfm_score`, по которому кампании отбирают клиентов |
| `popularity` | порядок категорий для новых клиентов остаётся вчерашним |
| `effect` | эффект кампаний в админке остаётся вчерашним |
| `reconcile` | покупки без кэшбэка не ищутся, `UnpaidPurchasesFound` молчит |
| `quarantine` | число отложенных записей старое, `EtlRecordsSetAside` может молчать |
| `cleanup` | старые файлы не удаляются, том ETL заполняется |
| `history` | история Airflow не удаляется, растут его база и журналы |

Просрочены обычно и все этапы после упавшего — начинайте с верхнего.

1. Найдите упавшую задачу и причину в Airflow (http://localhost:8080). Запусков
   нет — проверьте, что scheduler работает, а DAG не на паузе.
2. Устраните причину и запустите заново: `make trigger-etl`. Непрочитанное ETL
   возьмёт из Kafka, повторно ничего не загрузится.
3. Не откладывайте: Kafka хранит `transactions.raw` ограниченное время (в demo —
   7 дней), и более старые покупки ETL уже не прочитает.

Алерт гаснет в течение 15 минут после успешного запуска. Красный прогон с одной
упавшей задачей `check_quarantine` просрочкой не считается: покупки загружены, об
отложенных сообщает `EtlRecordsSetAside`.

**Популярность категорий.** Клиенту без признаков — новому или ещё ничего не
купившему — и всем, пока нет модели, предложения показывают по популярности
категорий. Этап `popularity` считает, сколько клиентов покупали в каждой за
последние 90 дней, без возвращённых целиком покупок, и пишет в
`category_popularity`. `recommendation_api` перечитывает таблицу раз в минуту.
Меняется только порядок: такой клиент видит кампании во всех 47 категориях
(`OFFERED_MCC` в `candidate_gen.py`; алкоголь, табак и азартные игры не
предлагаются никому). Таблица пуста — действует порядок оттуда же. Новая
категория добавляется сразу в четыре списка: выдачи, мастера кампаний,
приложения и фронтенда — за их совпадением следит
`test_reference_mcc_vocabulary`.

**История Airflow.** Запуски DAG'ов старше 30 дней (`AIRFLOW_HISTORY_DAYS`) этап
`history` удаляет вместе с задачами и журналами: `cashback_operations` идёт
каждые 5 минут, и сам Airflow ничего не удаляет. Остаются последний запуск
каждого DAG'а по расписанию и записи о действиях людей в интерфейсе. Причину
сбоя старше этого срока в Airflow уже не найти. В Kubernetes срок задаётся в
`etlWorker.env`.

### Планировщики сервисов

Фоновые задачи `campaign_manager` выполняет сам: завершает кампании и считает числа, по которым срабатывают другие алерты. У `mobile_api`
задача одна — закрывать истёкшие предложения. Каждая задача отмечает время
последнего успеха. **`SchedulerJobOverdue`** срабатывает, если задача пропустила
два запуска подряд: упала, зависла или планировщик не запустился. Сервис и имя
задачи — в подписи алерта:

| Задача | Как часто | Что не работает |
|--------|-----------|-----------------|
| `complete-expired-campaigns`, `stop-finished-experiments` | 15 минут | закончившиеся кампании и A/B-тесты числятся активными, хотя клиентам уже не показываются |
| `republish-ml-limits` | минута | лимиты ML, сохранённые при сбое Redis, не доходят до рекомендаций |
| `check-budget-ledger` | раз в час | никто не проверяет, сходятся ли бюджеты с начислениями |
| `expire-offers` (`mobile_api`) | 5 минут | истёкшие предложения числятся неотвеченными: воронка и отклик в отчётах занижены. Принять их клиент всё равно не может |
| `export-*` | 15 минут | числа застыли: алерты о невыплаченном кэшбэке, покупках без кэшбэка, карантине, ночном ETL, «Операциях», модели и бюджетах молчат или горят зря |

1. Найдите в журнале сервиса `scheduler_job_failed` с этим именем (у `mobile_api`
   — `offer_sweep_failed`): там причина, чаще всего недоступны Postgres или Redis.
   После починки задача пойдёт сама.
2. Таких записей нет — задача зависла или планировщик не запустился (в журнале
   `scheduler_start_failed`). Перезапустите сервис:
   `docker compose restart campaign-manager` или
   `kubectl -n cashback rollout restart deploy/cashback-cashback-campaign-manager`
   (для `mobile_api` — `mobile-api`).

Алерт смотрит на каждую реплику отдельно: кампании завершит и одна, но числа у
остановившейся застынут. Интервал 15 минут меняет `SCHEDULING_INTERVAL_MINUTES`,
порог алерта следует за ним сам.

### Переобучение модели

В Kubernetes модель переобучает CronJob `ml-training` раз в неделю, в понедельник
в 03:00 UTC. В docker-compose расписания нет, обучение запускают вручную:
`make train-models`. Закончив, обучение отмечает время и исход в таблице
`ml_training_status`. Пока модель не обучали ни разу, отсчёт идёт от миграции 020.

**`ModelTrainingOverdue`** — отметке больше восьми дней. Рекомендации работают на
старой модели.

1. Посмотрите последний Job и его журнал:
   `kubectl -n cashback get jobs`, затем `kubectl -n cashback logs job/<имя>`.
   Job нет — проверьте, что CronJob не приостановлен.
2. Обучение прошло, а в журнале есть `training_status_not_saved` — не записалась
   только отметка: проверьте Postgres и миграцию 020.
3. Устраните причину и запустите обучение, не дожидаясь понедельника:
   `kubectl -n cashback create job --from=cronjob/cashback-cashback-ml-training retrain`.

**`ModelRejected`** — обучение прошло, но проверка качества не пустила модель в
работу. Причина — в подписи алерта:

| Причина | Что значит | Что делать |
|---------|------------|------------|
| `below_auc_floor` | модель угадывает хуже порога `ML_MIN_CV_AUC` | проверить данные: сколько ответов клиентов накоплено, прошёл ли ночной ETL |
| `psi_above_threshold` | признаки клиентов сильно изменились | если изменение настоящее, а не сбой данных, продвинуть модель вручную в MLflow |
| `production_baseline_incomplete` | у действующей модели нет метрики или сводки признаков, сравнить не с чем | продвинуть новую модель вручную в MLflow |
| `missing_metric`, `candidate_quantiles_missing`, `no_registered_version` | обучение не сохранило часть результатов | искать ошибку MLflow в журнале Job |

`auc_delta_too_small` — не брак и алерта не вызывает: новая модель не лучше
действующей, поэтому в работе остаётся прежняя. Оба алерта гаснут в течение
15 минут после удачного обучения. Продвижение в интерфейсе MLflow отметку не
меняет: до следующего обучения заглушите `ModelRejected` в Alertmanager.

**`ProductionModelMissing`** — модель уже показывала предложения, а версии
Production в реестре MLflow больше нет: её убрали вручную или потеряна база
MLflow. Работающие копии `recommendation_api` держат модель в памяти, но каждая
после перезапуска перейдёт на популярные категории.

1. Не перезапускайте и не обновляйте `recommendation_api`, пока версия не вернётся.
2. Откройте в MLflow модель `cashback_lgbm_ranker` и переведите последнюю рабочую
   версию в Production. Какая работала, видно в `recommendations.model_version`.
   Сервис подхватит её за минуту.
3. Версий нет вовсе — проверьте адрес и базу MLflow. Восстановить нечего —
   обучите модель заново, командой из пункта 3 выше: первая модель в пустом
   реестре сравнивать не с чем, от неё требуется только `ML_MIN_CV_AUC`.

До самой первой модели алерт молчит.

### Страница «Операции»

То, что не решается без человека, и ночные задачи — в админке, раздел «Операции».
Он есть только у роли «Администратор»: действия начисляют деньги, поэтому правом
из матрицы их не выдать.

* **Ночные задачи** — когда каждая прошла в последний раз; «Просрочено» — по тем
  же порогам, что у алертов `EtlStageOverdue` и `ModelTrainingOverdue`.
* **Покупки без кэшбэка** — находки [ночной сверки](#ночная-сверка).
* **Отложенные покупки** — [DLQ начислений и карантин ETL](#отложенные-покупки).
* **Долги после возвратов** — кому выплатили кэшбэк, а потом клиент вернул
  покупку. Только показывает: долг сам удерживается из следующих выплат клиента.
  «Удержим из начисленного» — сколько покроют уже начисленные, но ещё не
  выплаченные суммы. «Пока не с чего удержать» — остаток: он ждёт новых покупок.
  Сверху те, у кого этот остаток больше.
* **Журнал** — кто, что, когда, почему и чем кончилось. Хранится в
  `operation_requests`, строки не удаляются.

**Закрыли по ошибке** — «Отменить закрытие» у этой записи в журнале. Находка,
сообщение или файл вернутся в список, как были, и с ними можно сделать всё то же
самое. Кнопки нет, если отменять уже поздно: по предложению клиента начислили
или нашли другую покупку. Файл ETL можно вернуть, пока его не удалила очистка
(30 дней после закрытия). Закрытое командой отменяется так же. Закрытое
SQL-запросом в журнал не попадает, и отменить его здесь нельзя.

Страница не исполняет действия сама, а ставит их в очередь `operation_requests`.
Находки и сообщения DLQ обрабатывает transaction_listener, обычно за несколько
секунд. Файлы ETL — DAG `cashback_operations`, раз в 5 минут. Закрытие находок и
сообщений и его отмена выполняются сразу.

Если исполнитель стоит, действие остаётся в журнале со статусом «Ждёт» и
выполнится, когда он поднимется. Через полчаса срабатывает алерт
`OperationRequestStuck`, а журнал показывает «Ждёт слишком долго». Проверьте:

* `object="unpaid"` или `"dead_letter"` — работает ли `transaction_listener` и
  доступны ли ему Postgres и Redis: при их сбое он ждёт и повторяет сам;
* `object="quarantine"` — в Airflow (http://localhost:8080) работает ли scheduler,
  не на паузе ли DAG `cashback_operations` и не идёт ли его прошлый запуск.

Команды в контейнерах (ниже) остаются запасным путём, когда исполнитель или
админка не работают. Они делают то же самое и сразу пишут итог в журнал. Имя из
`--by` обязательно: команда не знает, кто её запустил, и никто его не проверяет,
поэтому в журнале оно с пометкой «командой». Повтор сообщения DLQ, прерванный
сбоем Postgres, Kafka или Schema Registry, в журнал не попадает: сообщение
осталось как было.

### Страница клиента

`/client/` на том же адресе, что и админка, — кэшбэк глазами клиента. Её можно
встроить в приложение банка или показывать саму по себе, она рассчитана и на
телефон, и на широкий экран.

- **Предложения:** когда и сколько придёт, что действует сейчас, что предлагают.
  Предложение можно принять, отложить или отклонить; пределы и срок видны сразу.
  Принятое, которое сейчас не сработает (кончился бюджет, акцию остановили, выбран
  предел), стоит отдельно с причиной.
- **История:** начисления за 90 дней с датой выплаты, возвраты, покупки без кэшбэка
  с причиной, сообщения о пришедшем кэшбэке.
- **Категории:** переключатели, о чём больше не предлагать.

**Как войти.** Своего входа у страницы нет: клиента узнаёт банк.

- *Рабочая система.* Приложение банка открывает `https://<домен>/client/#token=<токен клиента>`
  (токен — тот же, что для `mobile_api`). Часть адреса после `#` на сервер не
  уходит, страница сразу убирает её из адресной строки и хранит токен до закрытия
  вкладки. Токен истёк — страница просит открыть её из приложения заново.
- *Стенд.* При `DEMO_LOGIN=true` страница сама предлагает выбрать клиента. Войти можно
  только придуманным клиентом из демо-данных (`external_id` начинается с `demo_`),
  настоящего этот вход не знает. Включён в docker compose и demo-значениях Helm, по
  умолчанию выключен.

Новые предложения подбираются один раз за открытие страницы: каждый подбор расходует
дневной предел показов. Код — `frontend/src/client/`, отдельный от админки бандл.

### Карточка клиента

Раздел «Клиенты» отвечает на вопрос «почему мне не пришёл кэшбэк». Введите номер
клиента в банке (`external_id`; на демо-данных — например, `demo_00000000`) или
его UUID в системе. В карточке:

* **согласие, отключённые категории, сегмент** — что сейчас известно о клиенте;
* **деньги** — сколько ждёт выплаты, сколько выплачено и сколько удержим после
  возвратов;
* **покупки без кэшбэка** — на них было предложение, но начисление отказало:
  причина и какие условия кампании не выполнены. Там же — что ждёт решения
  администратора на странице «Операции»;
* **начисления и выплаты** — с датой выплаты, номером реестра и возвратами;
* **предложения** — когда показали, принял ли клиент, до какого срока и на какую
  покупку потрачено;
* **действующие кампании** — какие клиенту положены, а какие нет и почему.

**Покупки нет ни в начислениях, ни в отказах** — значит, подходящего предложения
на неё не было. Проверьте список предложений: кэшбэк положен за покупку,
сделанную после принятия и до конца срока, и одно предложение оплачивает одну
покупку. Сами такие покупки система не хранит: это почти весь поток банка.

Отказы записывает `transaction_listener` в `accrual_refusals`, начиная с миграции
030: причин более ранних отказов там нет. Причина остаётся первой, даже если
покупку потом обработали ещё раз. Покупка, которую в итоге оплатили, из отказов
пропадает.

Здесь личные данные, поэтому раздел закрыт правом `customers`. По умолчанию оно
есть у администратора и у роли «Поддержка» (`SUPPORT`), которой не видно ничего
другого; остальным его выдают в матрице прав. Каждый просмотр попадает в
[журнал действий](#аутентификация-и-авторизация-stage-b). Менять из карточки ничего
нельзя, кроме одного: администратор может [обезличить клиента](#личные-данные).

### Личные данные

**В анализ идут только клиенты с согласием.** Ночной ETL загружает покупки тех, у
кого последнее согласие `personalised_cashback` — `GRANTED`. Остальные покупки банка
он пропускает: в ClickHouse, признаки модели и оценку эффекта они не попадают. Клиент
отозвал согласие — ближайшей ночью исчезают его признаки и `users.rfm_score`, а уже
загруженные покупки перестают участвовать в расчётах. Вернул — старые покупки снова
учитываются, а сделанных без согласия в анализе не будет.

**Обезличить клиента** по его заявлению может только администратор: «Клиенты» →
карточка → «Обезличить по заявлению». Нужно повторить номер клиента и указать
основание — номер заявления, без имени: эта запись останется.

1. Согласие отзывается сразу: новых предложений и кэшбэка не будет.
2. Запрос ждёт, пока клиент получит уже начисленный кэшбэк (реестр подтверждён) и пока не решены его покупки на странице «Операции». До исполнения запрос можно
   отменить; согласие при этом не возвращается, его снова присылает банк.
3. Ближайшей ночью ETL удаляет клиента: номер, сегмент, оценку, отключённые категории,
   отказы, покупки и признаки. **Вернуть их нельзя.**
4. Начисления, выплаты, возвраты и предложения остаются под случайным номером
   `anon-…`: по ним сходятся бюджеты и считаются отчёты. Возврат, который придёт позже,
   уменьшит начисление под этим номером. Долг после возврата удержать уже не из чего.

Запросы и их состояние видны в «Клиентах», пока не открыта карточка.

**Уберите клиента и из выгрузки банка** ([`load_customers.sql`](docs/DEPLOYMENT.md#6-клиенты-и-согласия)):
система его больше не узнает и заведёт заново.

Следы с номером клиента, без имени, остаются и вне баз. Сами исчезают:

| Где | Когда исчезнет |
|-----|----------------|
| Redis: признаки, принятые предложения, уведомления | до 14 дней |
| Топики Kafka с покупками и предложениями | срок хранения топика: в инструкциях 7–14 дней |
| Файлы загрузки ETL | 30 дней, неразобранный карантин — после разбора |
| Резервные копии Postgres | `backup.retentionDays`, по умолчанию 14 дней; [после восстановления запрос нужно повторить](docs/BACKUP.md#восстановление) |
| Логи сервисов | сколько их хранит кластер |

Сами не исчезают: топик `transactions.accrual.dlq`, если он бессрочный, и старые версии
вспомогательной модели SVD++ в MLflow (`user_ids.txt`). Удалите старые запуски обучения
и сообщения топика, если этого требуют ваши правила.

### Ночная сверка

Сама ничего не платит и не исправляет — находит и поднимает алерт. Платить ли,
решает человек.

* **Покупки без кэшбэка.** Задача `find_unpaid_purchases` DAG
  `cashback_daily_etl` (02:00 UTC) сопоставляет покупки за 30 дней из ClickHouse
  с принятыми неоплаченными офферами. Находка — покупка, которую движок
  оплатил бы сейчас; так видны потери после сброса Redis. Покупки моложе часа
  не проверяются. Окна — `RECONCILE_LOOKBACK_DAYS` и `RECONCILE_SETTLE_MINUTES`.
* **Бюджет и журнал.** Планировщик campaign_manager раз в час сравнивает
  `budget_spent` каждой кампании с суммой её начислений.

Разбор находок (алерт `UnpaidPurchasesFound`) — на странице
[«Операции»](#страница-операции):

1. Проверьте, что кэшбэк действительно положен. Статус кампании и согласие сверка
   знает только нынешние: если в момент покупки кампания стояла на паузе, находка
   ложная.
2. Положен — «Начислить». Начисляет тот же движок и по тем же правилам, один
   раз; если правила не позволяют, причина видна у находки и в журнале.
   Покупка сверяется с дневным лимитом того дня, когда она сделана, а не
   сегодняшнего. Оплаченная находка закрывается сама.
3. Не положен — «Закрыть» с причиной.

То же командой (`list`, `pay <transaction_id> … --by <кто>`, `pay --all --by <кто>`;
отказ — код возврата 1):

```bash
docker exec cashback-transaction-listener python -m app.unpaid list
```

В Kubernetes — `kubectl exec deploy/<релиз>-transaction-listener -- python -m app.unpaid list`.

Сверка не видит покупок, которых нет в ClickHouse (карантин ETL — ниже), и не
сообщает о покупке, если выбран бюджет кампании, её дневной лимит на день
покупки или месячный предел клиента.

### Отложенные покупки

Сообщение, которое нельзя обработать, не останавливает поток: его откладывают
вместе с причиной. Начисления и ETL читают `transactions.raw` независимо,
поэтому одно и то же битое сообщение обычно отложено дважды — разбирать нужно
оба места. Оба видны на странице [«Операции»](#страница-операции), команды ниже
делают то же самое.

**Начисления** — топик `transactions.accrual.dlq` (алерт `PurchasesDeadLettered`),
туда же попадают возвраты из `transactions.refunds`:

```bash
docker exec cashback-transaction-listener python -m app.dlq list
```

**ETL** — файлы `dead_letter_*` (не расшифровалось), `rejected_*` (не прошло
проверку) и `ch_rejected_*` (не принял ClickHouse) в `/data/staging` (алерт
`EtlRecordsSetAside`; первый и третий вид ещё и делают прогон DAG красным на
задаче `check_quarantine`):

```bash
docker exec cashback-airflow-scheduler python -m app.quarantine list
```

В Kubernetes — `kubectl exec deploy/<релиз>-transaction-listener -- …` и
`kubectl exec deploy/<релиз>-etl-scheduler -c scheduler -- …`.

1. Причина не в самом сообщении (пропала схема в Registry, MCC не было в
   справочнике, ошибка в коде) — устраните её и повторите: «Обработать снова»
   и «Загрузить снова» либо `python -m app.dlq replay <partition:offset> … --by <кто>`
   и `python -m app.quarantine replay <файл> … --by <кто>`, вместо списка можно
   `--all`. Начисляет обычный
   движок по обычным правилам; дважды покупка не оплачивается и не загружается.
2. Дата покупки в будущем (`transaction_date is in the future`) — у отправителя
   спешат часы или время передано без часового пояса. Ошибку до 5 минут сервисы
   прощают (`FUTURE_PURCHASE_TOLERANCE_S` у начислений). Если дата верна,
   повторите, когда она наступит. Если нет, действуйте по следующему пункту.
3. Испорчены сами данные — источник должен прислать исправленную покупку, а
   отложенное закройте с причиной: `… close <id или файл> --reason "…" --by <кто>`.

Пометка `unexpected, gave up after 5 attempts` у начислений — ошибка в коде, на
которой споткнулась одна покупка: traceback есть в логе сервиса (`dead_lettered`).
Пять попыток занимают около 15 секунд, и ждёт только её партиция; число
попыток — `UNEXPECTED_ERROR_ATTEMPTS`. Сбой Postgres, Redis, Kafka или Schema
Registry покупки не откладывает: сервис повторяет, пока сбой не кончится.

Повторную доставку (`R5_deduplication`) ETL тоже пишет в `rejected_*`, но
разбирать её не нужно: покупка уже загружена, алерт её не считает.

Покупку клиента без согласия карантин ETL не загружает, а считает разобранной:
«без согласия клиента 1» ([«Личные данные»](#личные-данные)).

Что не прошло снова, остаётся отложенным, код возврата — 1. Разобранное помнят
таблица `dead_letters_closed` и файлы `resolved_*.jsonl`. Алерт ETL гаснет в
течение 15 минут после разбора.

**Старые файлы ETL** удаляет задача `clean_staging` при каждом запуске DAG, через
30 дней (`STAGING_RETENTION_DAYS`): загруженные пачки, `resolved_*` и
`rejected_*` из одних повторов. Неразобранное остаётся навсегда, пачки запусков,
которые не дошли до конца, — тоже: если ETL стоял дольше срока хранения
`transactions.raw`, это единственная копия покупок. Их число — в логе задачи
(`staging_unfinished_batches_kept`).

Пачки, загруженные до этой версии, неотличимы от незаконченных, и сами не
удалятся. Их можно убрать один раз вручную, если последний запуск DAG прошёл до
конца, а ETL ни разу не стоял дольше срока хранения `transactions.raw` (в demo —
7 дней):

```bash
docker exec cashback-airflow-scheduler find /data/staging \( -name 'batch_*.parquet' -o -name 'manifest_*.json' \) -mtime +30 -delete
```

Топик DLQ создаётся бессрочным. Если он появился раньше этой версии, срок —
по умолчанию брокера (7 дней); снимите его один раз:

```bash
docker exec cashback-kafka /opt/kafka/bin/kafka-configs.sh --bootstrap-server localhost:9092 --alter --topic transactions.accrual.dlq --add-config retention.ms=-1
```

---

## Эффект кампании

Главный вопрос к кампании — сколько покупок добавил кэшбэк. Сумма покупок по предложениям на него не отвечает: часть
из них клиенты сделали бы и так.

**Контрольная группа.** Часть подходящих клиентов не получает предложений кампании. Группы выбраны случайно, поэтому
разница их трат — действие кэшбэка.
- Долю задают в мастере на шаге «Аудитория»: от 0 до 50 %, у новой кампании — 10 %. После запуска она не меняется.
- Клиент попадает в группу по хэшу и остаётся в ней до конца кампании. В другой кампании он может оказаться в обычной
  группе.
- У кампаний, созданных до миграции 028, контрольной группы нет, и эффект у них не считается.

**Как считается.** Каждую ночь, этап `effect` ночного ETL:
- Берутся все клиенты сегментов кампании с согласием, а не только принявшие предложение: принявшие и без кэшбэка тратят
  больше.
- Складываются их покупки в категориях кампании без возвратов — от первого показанного предложения до конца кампании.
- Разница средних трат, умноженная на число клиентов с предложениями, и есть дополнительные покупки. Рядом — границы,
  в которых они лежат с вероятностью 95 %.
- Законченная кампания пересчитывается ещё 60 дней: доходят опоздавшие покупки и возвраты.

**Что показывает карточка кампании**

| Состояние | Что значит |
|-----------|------------|
| `+3,6 ₽ на 1 ₽` | прирост доказан: на рубль кэшбэка пришлось 3,6 ₽ покупок, которых иначе не было бы |
| «не доказан» | разница меньше погрешности; кэшбэк мог и помочь, и нет |
| «покупок меньше» | клиенты с предложениями тратят меньше контрольной группы |
| «копим данные» | в одной из групп меньше 50 покупателей |
| «—» | контрольной группы нет |

У доказанного прироста есть порог окупаемости: сколько процентов с покупки банк должен зарабатывать, чтобы кэшбэк
вернулся. На 100 ₽ дополнительных покупок ушло 28 ₽ кэшбэка — порог 28 %. Комиссию банка система не знает.

**Сколько нужно клиентов.** Траты людей различаются сильно, поэтому небольшой прирост виден только на большой группе.
Если стандартное отклонение трат вдвое больше среднего, прирост на 10 % заметен примерно при 35 тысячах клиентов в
кампании и 10 % в контроле, а на 5 % — при 140 тысячах. Когда клиентов меньше, увеличьте долю контрольной группы.

---

## A/B-эксперименты

Эксперимент сравнивает два варианта выдачи. Создаётся и запускается на странице «Эксперименты» в админке.

**Что меняет вариант**

| Стратегия (`strategy_class`) | Порядок предложений |
|------------------------------|---------------------|
| `LightGBMRanker`             | по оценке модели, как обычно |
| `SVDRanker`                  | как отобрал SVD, без ранжирующей модели |
| `PopularityRanker`           | популярные категории первыми, одинаково для всех; порядок обновляется каждую ночь |
| `CashbackRateRanker`         | высокая ставка первой |

Ещё вариант может задать число предложений: `strategy_params: {"top_k": 1–20}`. Если приложение само просит меньше, оно
меньше и получит. Ставка кэшбэка, правила отбора и кампании у всех вариантов одни.

**Как считается**
- Клиент попадает в вариант по хэшу и остаётся в нём до конца эксперимента.
- Участник — клиент, которому показали хотя бы одно предложение. Успех — он принял хотя бы одно.
- Результат — разница долей и z-тест, `GET /experiments/{id}/results`.
- Там же — во сколько обошёлся вариант: кэшбэк по предложениям, которые он показал, за вычетом возвратов. Сравнивайте
  сумму на клиента: группы бывают разного размера. Значимость этой разницы не считается.
- После остановки расход ещё растёт: показанные предложения действуют до 7 дней.

**Правила запуска**
- Одновременно идёт один эксперимент. Второй не запустится (`409`), пока первый не остановлен.
- Эксперимент со сроком (`end_date`) останавливается сам, остановленный снова не запустить.
- Сбой эксперимента не мешает выдаче: клиент получает обычные предложения, в логе `recommendation_api` —
  предупреждение `experiment_…`.

## Документация

* [`docs/THESIS_MAPPING.md`](docs/THESIS_MAPPING.md) — полная привязка
  пунктов плана диссертации к коду.
* [`docs/ROADMAP.md`](docs/ROADMAP.md) — дорожная карта развития
  (фазы 15–20): auth/RBAC, достройка аналитики, надёжность,
  ML-контур 2.0, realtime, E2E в CI.
* [`docs/architecture/`](docs/architecture/) — диаграммы (PlantUML +
  PNG): C4 Context / Container / Component, IDEF0 (A0 / A1 / A3),
  BPMN cashback flow, UML class diagram.
* [`docs/adr/`](docs/adr/) — 14 ADR в формате Майкла Найгарда:
  - 0001 Python as backend language
  - 0002 FastAPI as web framework
  - 0003 Kafka as message broker
  - 0004 PostgreSQL as OLTP
  - 0005 ClickHouse as OLAP
  - 0006 Redis as cache & feature store
  - 0007 LightGBM as ranker
  - 0008 SVD++ as retrieval
  - 0009 MLflow for ML lifecycle
  - 0010 Airflow for orchestration
  - 0011 Docker / Kubernetes / Helm
  - 0012 Feature-Sliced Design (frontend)
  - 0013 Auth hardening (stage B: секреты, сессии, RBAC, SSE, customer- и service-токены)
  - 0014 Money integrity (stage C: eligibility, одноразовые офферы, дневной лимит, архив, FSM, retry/DLQ)
* [`tests/README.md`](tests/README.md) — пирамида тестирования.
* [`helm/cashback/README.md`](helm/cashback/README.md) — Helm-chart руководство.
* [`db_migrations/README.md`](db_migrations/README.md) — Alembic CRUD.
* [`CHANGELOG.md`](CHANGELOG.md) — Keep-a-Changelog по фазам разработки.
* [`CONTRIBUTING.md`](CONTRIBUTING.md) — Conventional Commits, git flow.
* [`SECURITY.md`](SECURITY.md) — coordinated disclosure.

---

## Лицензия

[MIT](LICENSE) © 2026 Aristarkh Panin.

Этот репозиторий — академический артефакт магистерской диссертации.
В коммерческой эксплуатации потребуется адаптация: production-grade
secret management, обновление дефолтных пользователей и паролей,
обработка персональных данных по 152-ФЗ, мониторинг (Grafana / Loki /
Tempo), distributed tracing.
