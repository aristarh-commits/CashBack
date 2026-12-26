# Первое развёртывание

Инструкция для рабочей установки в Kubernetes: от пустых баз до первого кэшбэка. Каждый
шаг кончается проверкой: пока она не сошлась, дальше идти рано. Для пробы на ноутбуке
она не нужна, там хватает `make k8s-smoke`.

В Yandex Cloud базы, топики, пароли и настройки создаёт Terraform: начните с
[`YANDEX_CLOUD.md`](YANDEX_CLOUD.md), он заменяет шаги 1–3.

Имена в командах — для релиза `cashback` в namespace `cashback`: объекты чарта начинаются с
`cashback-cashback-`. Параметры чарта — [`helm/cashback/README.md`](../helm/cashback/README.md),
разбор алертов и ежедневная работа — [README](../README.md#наблюдаемость).

1. [Что подготовить](#1-что-подготовить)
2. [Базы и топики](#2-базы-и-топики)
3. [Настройки и секреты](#3-настройки-и-секреты)
4. [Установка](#4-установка)
5. [Мониторинг](#5-мониторинг)
6. [Клиенты и согласия](#6-клиенты-и-согласия)
7. [Первая кампания и мобильное приложение](#7-первая-кампания-и-мобильное-приложение)
8. [Покупки](#8-покупки)
9. [Первая ночь](#9-первая-ночь)
10. [Первая модель](#10-первая-модель)
11. [Первая выплата](#11-первая-выплата)
12. [Если что-то пошло не так](#12-если-что-то-пошло-не-так)

## 1. Что подготовить

| Что | Требования |
|---|---|
| Kubernetes | 1.30+; сеть, которая применяет NetworkPolicy; `helm` 3.13+ |
| Postgres 16 | три базы на одном сервере; `max_connections` от 300: каждый под сервиса держит до 30 соединений, подов от 8 |
| ClickHouse 24.3+ | проверен до 26.3; доступ по HTTPS (порт 8443) или HTTP |
| Redis 7 | `maxmemory-policy noeviction`, сохранение на диск (AOF) |
| Kafka 3.7+ и Schema Registry | проверена до 4.2, реестр — Confluent или Karapace; три брокера; вход по паролю — SCRAM или PLAIN |
| Хранилище S3 | пустая корзина для моделей и ключ, которому в ней можно смотреть список, читать, писать и удалять |
| Хранилище секретов | с [external-secrets operator](https://external-secrets.io) в кластере |
| Домен | A-запись, которую вы направите на адрес системы на шаге 4; порты 80 и 443 открыты из интернета |
| Prometheus и Alertmanager | иначе о потерянных покупках и вставших выплатах никто не узнает |

Реестр моделей MLflow ставит сам чарт: ему нужны корзина S3 и база в Postgres. Если у вас уже есть
MLflow 2.13 с `--serve-artifacts`, вместо блока `mlflow` в настройках задайте `config.mlflowTrackingUri`;
корзина и база `mlflow` тогда не нужны.

**Решите до запуска:**

- **Шифрование.** В примере настроек соединения с базами и Kafka зашифрованы. Если сертификаты
  подписал ваш собственный центр сертификации, понадобится его корневой сертификат. Без шифрования
  Kafka и ClickHouse можно держать только в закрытой сети. Вход в Kafka по клиентским сертификатам,
  Kerberos и OAuth не поддерживается.
- **Сертификат HTTPS.** Проще всего бесплатный от Let's Encrypt: cert-manager сам его выпустит и
  продлит. Центр проверяет домен запросом из интернета на порт 80, поэтому для системы только во
  внутренней сети он не подойдёт. Некоторым организациям и доменам Let's Encrypt отказывает, это
  видно на шаге 4 до выпуска рабочего сертификата. Второй вариант — свой сертификат, тогда следить
  за его сроком нужно самим.
- **Резервные копии Postgres.** Журнал начислений хранится только в нём. Либо копии делает сама база,
  лучше с восстановлением на любой момент, либо задание чарта: ему нужен том не на диске базы. Как
  включить и как восстановиться — [`BACKUP.md`](BACKUP.md).

## 2. Базы и топики

**Postgres.** Прав суперпользователя роли не нужны: расширения `uuid-ossp` и `pgcrypto` создаёт
владелец базы.

```sql
CREATE ROLE cashback LOGIN PASSWORD '…';
CREATE DATABASE cashback OWNER cashback;
CREATE ROLE airflow LOGIN PASSWORD '…';
CREATE DATABASE airflow OWNER airflow;
CREATE ROLE mlflow LOGIN PASSWORD '…';
CREATE DATABASE mlflow OWNER mlflow;
```

**ClickHouse:**

```sql
CREATE DATABASE cashback;
CREATE USER cashback IDENTIFIED WITH sha256_password BY '…';
GRANT ALL ON cashback.* TO cashback;
```

**Топики Kafka.** Созданные заранее лучше созданных сервисами: те получили бы одну копию данных.

| Топик | Партиций | Срок хранения | Что в нём |
|---|---|---|---|
| `transactions.raw` | 8 — столько копий сервиса начислений смогут работать | 14 дней: столько можно чинить ETL без потерь | покупки |
| `transactions.refunds` | 3 | 14 дней | возвраты |
| `transactions.accrual.dlq` | 1 | **бессрочно** (`retention.ms=-1`) | отложенные покупки, другой копии может не быть |
| `cashback.accrued` | 3 | 7 дней | начисления |
| `recommendations.created` | 3 | 7 дней | показанные предложения |
| `offer.accepted` | 3 | 7 дней | принятые предложения |

```bash
KAFKA=kafka-1.bank.example:9093
create() { kafka-topics.sh --bootstrap-server "$KAFKA" --command-config admin.properties --create --if-not-exists --replication-factor 3 --config min.insync.replicas=2 --topic "$1" --partitions "$2" --config retention.ms="$3"; }
create transactions.raw 8 1209600000
create transactions.refunds 3 1209600000
create transactions.accrual.dlq 1 -1
create cashback.accrued 3 604800000
create recommendations.created 3 604800000
create offer.accepted 3 604800000
```

`admin.properties` — вход администратора Kafka с вашей стороны (`security.protocol`,
`sasl.mechanism`, `sasl.jaas.config`). Если Kafka без пароля, уберите `--command-config` из всех команд.

**Проверка:** `kafka-topics.sh --bootstrap-server "$KAFKA" --command-config admin.properties --describe`
показывает шесть топиков, у всех `ReplicationFactor: 3`.

**Пользователь Kafka.** Один на все сервисы, имя — `secrets.kafkaUsername`, по умолчанию `cashback`:

```bash
kafka-configs.sh --bootstrap-server "$KAFKA" --command-config admin.properties --alter --entity-type users --entity-name cashback --add-config 'SCRAM-SHA-512=[password=…]'
```

Если в Kafka включены права доступа (ACL), сервисам хватит чтения и записи своих топиков и чтения
своих групп:

```bash
allow() { kafka-acls.sh --bootstrap-server "$KAFKA" --command-config admin.properties --add --allow-principal User:cashback "$@"; }
allow --operation Read --operation Write --topic transactions.raw --topic transactions.refunds --topic transactions.accrual.dlq --topic cashback.accrued --topic recommendations.created --topic offer.accepted
allow --operation Read --resource-pattern-type prefixed --group cashback- --group campaign-manager-sse-
```

Создавать топики сервисам при этом нельзя, и `transaction_listener` пишет в лог предупреждение
`topic_create_failed`. Если топики созданы командой выше, оно безвредно. Системе, которая присылает
покупки, нужен отдельный пользователь с правом записи в `transactions.raw` и `transactions.refunds`.

## 3. Настройки и секреты

```bash
cp helm/cashback/values-prod.example.yaml prod-values.yaml
```

Замените в `prod-values.yaml` все адреса `*.bank.example`, сеть подов кластера, из которой приходит
Traefik (`campaignManager.forwardedAllowIps`), и сети баз (`networkPolicy.egress.cidrs`). Паролей в этом
файле нет.

**Свой центр сертификации.** Если сертификаты Postgres, Redis, Kafka, Schema Registry или ClickHouse
подписал не публичный центр, добавляйте ко всем командам `helm` ниже
`--set-file config.datastoreCaCert=ca.crt`: это его корневой сертификат в формате PEM, один на все
базы. Если центров несколько, сложите их сертификаты в один файл. Postgres проверяет сертификат
сервера только с `config.postgresSslMode: verify-full`, с `require` он лишь шифрует.

**Секреты** положите в хранилище под именами из README чарта, раздел Secrets: пароли
Postgres, Redis, ClickHouse, Kafka, Airflow и MLflow, ключ S3, четыре ключа и два первых пароля
администраторов.

```bash
openssl rand -hex 32
```

- `jwt`, `service-jwt` и `mobile-jwt` — три **разных** ключа: чарт не видит значений из хранилища и
  одинаковые не заметит.
- `mobile-jwt` получает ещё и сервис банка, который выпускает токены клиентов (шаг 7).

**Проверка.** Первая команда ничего не печатает, вторая не находит ошибок:

```bash
grep -n 'bank.example' prod-values.yaml
```

```bash
helm template cashback helm/cashback -n cashback -f prod-values.yaml --set image.tag=<sha> | kubectl apply --dry-run=server -f -
```

Базы видны из кластера (подставьте все адреса из `prod-values.yaml`):

```bash
kubectl run probe --rm -it --restart=Never --image=busybox:1.36 -- sh -c 'for a in postgres:5432 redis:6379 kafka-1:9093 clickhouse:8443 schema-registry:443 s3:443; do h=${a%:*}.bank.example; nc -z -w 3 $h ${a#*:} && echo "есть $h" || echo "НЕТ $h"; done'
```

## 4. Установка

**Вход из интернета.** Traefik принимает запросы и раздаёт их сервисам:

```bash
helm upgrade --install traefik traefik --repo https://traefik.github.io/charts --version 43.4.0 --skip-crds -n traefik --create-namespace -f infrastructure/traefik/values.yaml
```

```bash
kubectl -n traefik get service traefik
```

Запишите адрес из колонки `EXTERNAL-IP` в A-запись домена: сертификат выпустят, только когда домен
на него указывает. Если в кластере уже работает ingress-nginx, сначала удалите его: Traefik обслуживает
тот же класс `nginx`.

**Сертификат от Let's Encrypt:**

```bash
kubectl apply -f https://github.com/cert-manager/cert-manager/releases/download/v1.22.0/cert-manager.yaml
```

```bash
kubectl apply -f - <<'EOF'
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata: { name: letsencrypt }
spec:
  acme:
    server: https://acme-staging-v02.api.letsencrypt.org/directory
    privateKeySecretRef: { name: letsencrypt-account }
    solvers: [{ http01: { ingress: { ingressClassName: nginx } } }]
EOF
```

Это проверочный центр: неудачные попытки в рабочем ограничены. Браузеры его сертификату не верят, но
видно, что домен проверяется. Когда сертификат выпущен (проверка в конце шага), замените `server` на
`https://acme-v02.api.letsencrypt.org/directory`, повторите команду и удалите проверочный сертификат,
cert-manager выпустит настоящий:

```bash
kubectl -n cashback delete secret cashback-tls
```

**Свой сертификат.** Вместо этого оставьте `ingress.tls.clusterIssuer` пустым и положите сертификат
в Secret, как только создан namespace:

```bash
kubectl -n cashback create secret tls cashback-tls --cert=fullchain.pem --key=privkey.pem
```

**Система.** Тег образа — sha коммита основной ветки, для которого CI прошёл целиком.

```bash
kubectl create namespace cashback
```

```bash
helm upgrade --install cashback helm/cashback -n cashback -f prod-values.yaml --set image.tag=<sha> --wait --timeout 15m
```

Схему баз накатывает Job чарта, поды сервисов ждут её. Модели на этом шаге ещё нет, и это не
мешает: до первой модели предложения выдаются в порядке популярности категорий. После первой ночной
загрузки покупок этот порядок считается по ним, до неё — задан в коде.

**Проверка:**

- `kubectl -n cashback get pods,jobs` — все поды `Running` и готовы, Job `migrate-1` завершён.
- `kubectl -n cashback get certificate` показывает `READY True`, обычно через минуту-две. Если нет,
  причина — в конце вывода `kubectl -n cashback describe challenge,order`. Для своего сертификата
  этой проверки нет.
- `https://<домен>/` открывается, вход — `admin@bank.ru` с паролем из `admin-bootstrap`. При первом
  входе понадобится телефон с приложением-аутентификатором: дальше код из него нужен каждый раз.
- На странице «Пользователи» заведите именные учётные записи: действия с деньгами записываются на
  того, кто вошёл. Нужны хотя бы двое с правом «Кампании — подтверждение запуска и изменений»: свою кампанию
  запустить нельзя. Второй администратор пригодится и для сброса кода, если телефон потерян.

**Сколько выдерживает.** Один под `recommendation_api` с лимитом 1 CPU отдаёт 80 выдач в секунду
при половине ядра, предел — около 130. Чарт сам добавляет поды до десяти, это примерно 800 выдач в
секунду. Нужно больше — поднимите `recommendationApi.hpa.maxReplicas`, а вместе с ним
`max_connections` в Postgres. Числа с тестового стенда ([AUDIT §42](AUDIT.md)); до открытия для всех
клиентов повторите прогон на своём кластере: `tests/README.md`, раздел «Load».

## 5. Мониторинг

Сделайте это до первых покупок. Чарт Prometheus не ставит, но даёт для него всё нужное:

- [`scrape-kubernetes.yml`](../infrastructure/prometheus/scrape-kubernetes.yml) — где собирать метрики;
- [`alerts.yml`](../infrastructure/prometheus/alerts.yml) — алерты. Что делать по каждому, написано в его
  описании и в README.

**Обычный Prometheus:** положите оба файла рядом с его конфигурацией и добавьте в неё

```yaml
rule_files: [alerts.yml]
scrape_config_files: [scrape-kubernetes.yml]
```

**kube-prometheus-stack:** список под `scrape_configs` перенесите в
`prometheus.prometheusSpec.additionalScrapeConfigs`, а правила загрузите так (метка `release` — имя
вашего релиза стека):

```bash
{ printf 'apiVersion: monitoring.coreos.com/v1\nkind: PrometheusRule\nmetadata:\n  name: cashback\n  labels: { release: kube-prometheus-stack }\nspec:\n'; sed 's/^/  /' infrastructure/prometheus/alerts.yml; } | kubectl -n monitoring apply -f -
```

Prometheus должен работать в namespace из `networkPolicy.monitoringNamespace`, иначе сеть его не
пустит. Два алерта зависят от того, чего в чарте нет: `KafkaConsumerLagHigh` — от
[kafka-exporter](https://github.com/danielqsj/kafka_exporter), `ModelDriftDetected` — от Pushgateway.
Под, который не может запуститься, `ServiceDown` не видит: его ловят стандартные алерты
kube-state-metrics (`KubePodNotReady`).

**Проверка:** в Prometheus на странице Targets есть четыре сервиса — `recommendation-api`,
`campaign-manager`, `mobile-api`, `transaction-listener`, — и все `UP`. Пробный алерт дошёл до дежурного.

## 6. Клиенты и согласия

Клиентов система сама не заводит: их присылает банк. Без клиента в таблице и без его согласия
нет ни предложений, ни кэшбэка.

```bash
psql "$POSTGRES_URL" -f scripts/load_customers.sql < customers.csv
```

Формат файла описан в начале [`load_customers.sql`](../scripts/load_customers.sql). Главное:

- **`user_id` один и тот же везде:** в этом файле, в токене клиента (`sub`) и в событиях покупок.
- **Согласия нужно обновлять.** Пока вы не загрузили отзыв, клиент продолжает получать предложения.
  Поставьте загрузку в расписание, хотя бы раз в день: повторно загружаются только отличия.
- **`external_id` видят сотрудники в админке:** это номер клиента, а не имя и не телефон.
- **Обезличенного клиента уберите из выгрузки.** Система его уже не узнает и заведёт заново, с пустой
  историей. Что при этом происходит — в [README](../README.md#личные-данные).
- **Без согласий нет и анализа.** Ночная загрузка берёт покупки только клиентов с согласием, а если
  клиентов в базе нет совсем, останавливается с ошибкой, ничего не потеряв. Покупки, сделанные без
  согласия, в анализ не попадут и после него.

**Проверка:** команда напечатала, сколько клиентов в файле и сколько из них с согласием, и числа
совпали с ожидаемыми.

## 7. Первая кампания и мобильное приложение

Начните с маленькой кампании: небольшой общий бюджет и дневной лимит, один сегмент, одна-две
категории. Мастер кампаний сразу покажет, скольким клиентам она положена. Ноль означает, что нет
согласий или сегмента.

Приложение ходит на `https://<домен>/api/mobile/v1/mobile/…` с токеном клиента:

| Поле токена | Значение |
|---|---|
| алгоритм и ключ | HS256, ключ `mobile-jwt` |
| `iss` | `config.mobileJwtIssuer` |
| `aud` | `cashback-mobile` |
| `type` | `customer` |
| `sub` | UUID клиента, тот же `user_id` |
| `iat`, `exp` | обязательны |

**Своих экранов в приложении ещё нет?** Откройте в нём готовую страницу
`https://<домен>/client/#token=<токен клиента>`: предложения, история и выплаты, отказ от
категорий. `config.demoLogin` в рабочей установке не включайте: этот вход — для стендов.

**Проверка:** тестовый сотрудник видит предложения в приложении и принимает одно из них.

```bash
curl -H "Authorization: Bearer $TOKEN" "https://<домен>/api/mobile/v1/mobile/recommendations/$USER_ID"
```

## 8. Покупки

Банк публикует покупки в `transactions.raw`, возвраты — в `transactions.refunds`, в формате Avro. Схемы:
[`transaction_event.avsc`](../infrastructure/kafka/schemas/transaction_event.avsc) и
[`refund_event.avsc`](../infrastructure/kafka/schemas/refund_event.avsc); регистрирует их издатель.

- **`transaction_date` — с часовым поясом:** `2026-01-15T14:30:00+03:00`. Время без пояса читается как
  UTC, и московская покупка окажется на три часа в будущем: такие покупки откладываются.
- **`transaction_id` уникален** и при повторной отправке не меняется. По нему покупка оплачивается
  один раз.
- **`amount` — строка** с точкой и не более чем двумя знаками: `"1499.90"`.

**Историю можно прислать заранее.** Покупки не старше года, отправленные в тот же топик до запуска
кампании, попадут в аналитику, и у клиентов сразу появится оценка RFM. Кэшбэка за них не будет:
принятых предложений на тот момент не было.

**Проверка.** Тестовый сотрудник, принявший предложение, платит картой в этой категории. В течение
минуты кэшбэк виден в приложении, а страница «Операции» пуста. Если на ней появилась отложенная
покупка, там же написана причина.

После этого включайте поток для всех.

## 9. Первая ночь

ETL запускается в 02:00 UTC, а сразу после установки — ещё один раз. Утром проверьте:

- алерта `EtlStageOverdue` нет, прогон `cashback_daily_etl` в Airflow зелёный:
  `kubectl -n cashback port-forward svc/cashback-cashback-etl-webserver 8080`;
- на странице «Операции» нет покупок без кэшбэка и отложенных покупок;
- алерта `BudgetLedgerMismatch` нет: расход каждой кампании сошёлся с её начислениями.

## 10. Первая модель

Модель учится на ответах клиентов: приняли предложение, отказались или не ответили до конца срока.
Поэтому обучать её сразу после запуска не на чем. Начинайте, когда ответов хотя бы несколько сотен,
из них принятых — несколько десятков:

```sql
SELECT response_status, count(*) FROM recommendations GROUP BY 1;
```

```bash
kubectl -n cashback create job --from=cronjob/cashback-cashback-ml-training first-train
```

До этого еженедельное обучение (понедельник, 03:00 UTC) завершается ошибкой
`no answered or expired recommendations yet`, а через 8 дней после установки сработает
`ModelTrainingOverdue`. Это ожидаемо: заглушите алерт до первого обучения.

**Проверка:** в логе задания `"promoted": true`, а в ответе приложению `model_version` больше не `null`.
Сервис подхватывает модель сам, за минуту.

## 11. Первая выплата

С 1-го числа следующего месяца кэшбэк пора выплачивать, и это делает человек: на странице «Выплаты»
сформируйте реестр, передайте файл банку и, когда деньги придут клиентам, подтвердите зачисление
([порядок](../README.md#выплата)). До этого заранее:

- согласуйте с банком формат файла и канал передачи: в файле номер клиента и сумма;
- решите, кто этим занимается, и выдайте его роли право «Выплаты» в матрице прав. По умолчанию оно
  только у администратора.

Если через три дня реестр не подтверждён, сработает алерт `CashbackPayoutOverdue`.

## 12. Если что-то пошло не так

- **Остановить кампанию:** пауза на странице кампаний. Новых предложений и начислений по ней не
  будет.
- **Остановить все начисления**, не теряя покупок:
  `kubectl -n cashback scale deploy/cashback-cashback-transaction-listener --replicas=0`. Покупки
  дождутся в Kafka и после запуска (`--replicas=2`) будут оплачены по дню покупки, если простой короче
  срока хранения топика. Сами поды не вернутся: HPA не трогает сервис, у которого ноль копий.
- **Вернуть прошлую версию:** `helm -n cashback rollback cashback`. Схема баз назад не откатывается: старая
  версия работает с новой схемой.
- **Под не стартует:** `Init:0/1` — ждёт миграций, смотрите лог `job/cashback-cashback-migrate-<ревизия>`.
  `CreateContainerConfigError` — оператор не принёс секрет: `kubectl -n cashback get externalsecret`.
