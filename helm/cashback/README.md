# cashback Helm chart

Personalised cashback recommendation platform — Kubernetes-native deployment
of all microservices from chapter 3.3 of the dissertation.

```text
helm/cashback/
├── Chart.yaml
├── values.yaml              production defaults (table 27)
├── values-demo.yaml         one-node cluster with its own datastores
├── values-prod.example.yaml what a production install has to override
├── values-yandex.yaml       managed datastores of Yandex Cloud
└── templates/
    ├── _helpers.tpl         image refs, shared pod settings, datastore addresses
    ├── configmap.yaml, secret.yaml, serviceaccount.yaml
    ├── job-migrate.yaml     Postgres (Alembic) + ClickHouse schema
    ├── deployment-*.yaml, service-*.yaml, hpa-*.yaml
    ├── deployment-etl-worker.yaml   Airflow scheduler + webserver
    ├── cronjob-ml-retrain.yaml
    ├── ingress.yaml, networkpolicy.yaml
    └── demo-datastores.yaml
```

## Try it on a laptop

```bash
make k8s-smoke        # kind + images + Traefik + release, then checks it all
make k8s-smoke-down
```

Needs docker, kind, kubectl, helm, ~8 GB of memory and
`pip install -r tests/requirements-integration.txt`. The script installs the
chart with `values-demo.yaml` and random secrets, seeds demo data, trains the
first model, runs the e2e money path, upgrades the release and checks the UI,
the API and the event stream through the ingress. Last it turns HTTPS on with
a certificate from a test CA. CI runs the same script
(`.github/workflows/k8s-smoke.yml`).

## Prerequisites (production)

The first production install step by step, from empty databases to the first
cashback — [`docs/DEPLOYMENT.md`](../../docs/DEPLOYMENT.md) (in Russian). In
Yandex Cloud, Terraform creates the cluster and the databases first —
[`docs/YANDEX_CLOUD.md`](../../docs/YANDEX_CLOUD.md). This file is the reference.

* Kubernetes 1.27+, `helm` 3.13+.
* **Images.** CI pushes them from the default branch to
  `ghcr.io/<owner>/<repo>/<component>:<commit sha>`. Pass `image.repository`
  and `image.tag`; private packages also need `global.imagePullSecrets`.
* **Postgres 16** with a database and a role for each of: `config.postgresDb`
  (`secrets.postgresUser`; the migrations create the extensions `uuid-ossp`
  and `pgcrypto`, so the role needs `CREATE` on the database),
  `config.airflowPostgresDb` (`config.airflowPostgresUser`, owner of its
  database) and, with `mlflow.enabled`, `config.mlflowPostgresDb`
  (`config.mlflowPostgresUser`, owner too).
* **Redis, Kafka, Schema Registry, ClickHouse** at the addresses in
  `config.*`, with or without TLS — see “Encrypted connections”.
* **MLflow**: the chart runs it with `mlflow.enabled` and an S3 bucket, see
  “MLflow”; or your own 3.19 server at `config.mlflowTrackingUri`.
* **Traefik 3.8** installed with `infrastructure/traefik/values.yaml` (its
  chart needs Kubernetes 1.30+). It reads the `nginx.ingress.kubernetes.io/*`
  annotations of this chart; other controllers that do are untested. What the
  chart expects from one is listed under “Routing”.
* **[cert-manager](https://cert-manager.io)**, if the chart is to request the
  certificate (`ingress.tls.clusterIssuer`). Not needed with your own one.
* For the `kafka_consumergroup_lag` HPA on `transaction-listener`: a working
  `prometheus-adapter` (or KEDA) exposing the metric to the
  `external.metrics.k8s.io` API.

### Kafka topics

Create them up front unless the broker auto-creates topics:
`transactions.raw` (partitions = the most listener replicas you want; the
listener's HPA goes up to 8), `cashback.accrued`, `recommendations.created`
and `offer.accepted`. The listener itself creates `transactions.refunds` (the
returns of purchases, published by the source of the purchases) and its
dead-letter topic `transactions.accrual.dlq` — with one replica, so on a real
cluster create these two up front as well, the dead-letter topic with
`retention.ms=-1`.

## Install

```bash
helm install cashback helm/cashback \
  --namespace cashback --create-namespace \
  --set image.repository=<owner>/<repo> --set image.tag=<commit sha> \
  -f my-values.yaml --wait --timeout 15m
```

Start `my-values.yaml` from `values-prod.example.yaml`.

There is no model yet, and none is needed: until MLflow has a Production one,
offers go out in the order of category popularity. The model learns from the
customers' answers to them, so train the first one when there are some:

```bash
kubectl -n cashback create job --from=cronjob/cashback-cashback-ml-training first-train
```

With an MLflow that does not answer recommendation-api is not Ready: a model
may well exist, and serving something else instead of it would be silent.

`--atomic` on the first install would delete everything on a failure, the logs
included. Later upgrades can and should be atomic:

```bash
helm upgrade cashback helm/cashback \
  --namespace cashback --set image.repository=<owner>/<repo> --set image.tag=<commit sha> \
  -f my-values.yaml --atomic --timeout 10m
```

Uninstall (keeps the ETL volume with the quarantined records and the demo
datastores' volumes; delete the PVCs yourself):

```bash
helm uninstall cashback --namespace cashback
```

## Migrations

Every release revision runs a Job (`<release>-cashback-migrate-<revision>`,
image `db-migrations`) that brings Postgres to the Alembic head of its image
and applies the ClickHouse SQL. Pods of the four services hold in an
initContainer until the schema is not older than their release, so a rolling
upgrade is: new schema → new pods, while the old pods keep serving. Hence
migrations must stay compatible with the previous release.

* An upgrade is not visible from outside: a stopping pod keeps answering for
  5 s, until the ingress controller has stopped sending it requests.
* A rollback does not downgrade the schema: the older image leaves a newer
  schema alone.
* Database unreachable or migration failed — the Job retries
  (`migrations.retries`), the new pods stay in `Init`, `--atomic` rolls back.
* `migrations.enabled=false` — apply `db_migrations/` before each upgrade
  yourself.

Airflow's own metadata DB is migrated by the scheduler pod
(`airflow db migrate`), which also creates the UI user `admin`.

## Key parameters (table 27)

| Path                                          | Default                  | Notes |
|-----------------------------------------------|--------------------------|-------|
| `image.registry`                              | `ghcr.io`                | a non-empty `global.imageRegistry` (a mirror) replaces it |
| `image.repository`                            | `aristarkhpanin-ctrl/cashback` | image = `{registry}/{repository}/<component>:<tag>`; a fork uses its own |
| `image.tag`                                   | — (required)             | commit sha; `<component>.image.tag` overrides it |
| `migrations.enabled`                          | `true`                   | Job + initContainers, see “Migrations” |
| `demoDatastores.enabled`                      | `false`                  | in-release Postgres, Redis, Kafka, Schema Registry, ClickHouse, MLflow |
| `recommendationApi.replicas`                  | `2`                      | scale-to-zero is **off** (HPA min = 2) |
| `recommendationApi.resources.requests.cpu`    | `500m`                   | per pod |
| `recommendationApi.resources.limits.cpu`      | `1000m`                  | per pod |
| `recommendationApi.resources.requests.memory` | `512Mi`                  |       |
| `recommendationApi.resources.limits.memory`   | `1Gi`                    |       |
| `recommendationApi.hpa.minReplicas`           | `2`                      |       |
| `recommendationApi.hpa.maxReplicas`           | `10`                     |       |
| `recommendationApi.hpa.targetCpuUtilizationPercentage` | `70`            |       |
| `campaignManager.hpa.{min,max}Replicas`       | `2 / 6`                  |       |
| `mobileApi.hpa.{min,max}Replicas`             | `2 / 8`                  |       |
| `transactionListener.hpa.kafkaConsumerLagThreshold` | `5000`             | scales out when avg lag > 5k records |
| `mlTraining.schedule`                         | `0 3 * * 1` (Mon 03:00)  | `concurrencyPolicy: Forbid` |
| `mlflow.enabled`                              | `false`                  | the model registry inside the release, see “MLflow” |
| `mlflow.artifactsDestination`                 | — (required with it)     | `s3://<bucket>/<path>`; the bucket must exist |
| `webFrontend.hpa.{min,max}Replicas`           | `2 / 6`                  |       |
| `ingress.host`                                | `cashback.example.com`   | the only public host: UI and API |
| `ingress.tls.secretName`                      | `cashback-tls`           | Secret with the certificate |
| `ingress.tls.clusterIssuer`                   | empty                    | cert-manager's ClusterIssuer that fills that Secret and renews it; empty — you create the Secret |
| `networkPolicy.enabled`                       | `true`                   | default-deny baseline + scrape allow |
| `networkPolicy.egress.{cidrs,ports}`          | any address, known ports | narrow the CIDRs to your datastores; add their ports if they differ |
| `etlWorker.env`                               | `{}`                     | extra Airflow variables, e.g. `AIRFLOW_HISTORY_DAYS` (runs and task logs older than 30 days are deleted) |
| `etlWorker.persistence`                       | `5Gi`                    | staging (loaded files are deleted after 30 days) and quarantine of the ETL |

The full list lives in [`values.yaml`](./values.yaml).

## MLflow

`mlflow.enabled` runs the model registry inside the release. Experiments and
model versions live in Postgres (`config.mlflowPostgresDb`), the models
themselves in the bucket of `mlflow.artifactsDestination`; the pod keeps
nothing. `mlflow.s3.endpointUrl` is for storage other than AWS.

Only the server holds the S3 key: training and recommendation-api send and get
models through it. The key needs to list the bucket and to read, write and
delete its objects.

The server has no login, and anyone who reaches it can replace the working
model. It therefore gets no Ingress, and with `networkPolicy.enabled` only the
pods of the release and of the ingress and monitoring namespaces can connect.
Open its UI through the API server:

```bash
kubectl -n cashback port-forward svc/cashback-cashback-mlflow 5000
```

The server answers only to its Service name and to `localhost`. For any other
address set `MLFLOW_SERVER_ALLOWED_HOSTS` in `mlflow.env` to the whole list.

It runs the `ml-training` image, so the version that writes the models is the
one that stores them. On start it brings its database to its own version; an
older MLflow no longer opens it afterwards. While it restarts customers keep getting offers: the
running pods hold the model in memory, only new ones wait for the server.

## Postgres backups

`backup.enabled` adds a nightly CronJob: it dumps the application's database,
restores the dump into a scratch Postgres inside the pod, compares every table
with the original, and only then keeps it. A second, suspended CronJob is the
template of a restore. Both need a volume of yours (`backup.existingClaim`)
that outlives the database server. Turning it on, restoring and the
`PostgresBackupOverdue` alert — [`docs/BACKUP.md`](../../docs/BACKUP.md) (in
Russian). A managed Postgres with point-in-time recovery does better; leave
this off there.

## Datastores

Production points `config.*` at managed or operator-run services.
`demoDatastores.enabled=true` adds single-replica ones to the release, on the
images of `docker-compose.yml`: no replication or backups. Each can be
switched off separately (`demoDatastores.kafka.enabled=false`), its address
then comes from `config.*`. The Bitnami subcharts used before are gone: their
images were moved to the frozen `bitnamilegacy` archive in 2025.

Outside the cluster the demo Kafka answers on `localhost:9094`:
`kubectl -n cashback port-forward svc/cashback-cashback-kafka 9094`.

### Encrypted connections

| Datastore       | Values |
|-----------------|--------|
| Kafka           | `config.kafkaSecurityProtocol` (`SASL_SSL`, `SSL`, `SASL_PLAINTEXT`; default `PLAINTEXT`), `config.kafkaSaslMechanism` (`SCRAM-SHA-512`, `SCRAM-SHA-256`, `PLAIN`), `secrets.kafkaUsername`, `secrets.kafkaPassword` |
| Schema Registry | `https://` in `config.schemaRegistryUrl`, `secrets.schemaRegistryUsername`, `secrets.schemaRegistryPassword` |
| ClickHouse      | `config.clickhouseSecure: true` with the HTTPS port in `config.clickhouseHttpPort` (8443) |
| Redis           | `config.redisTls: true` |
| Postgres        | `config.postgresSslMode`: `require` encrypts, `verify-full` also verifies the server |

Certificates signed by your own CA: `--set-file config.datastoreCaCert=ca.crt`
— one PEM file for all of the above, mounted into every pod that connects. It
does not apply to MLflow and the Pushgateway. There is no switch that turns
verification off. Client certificates, Kerberos and OAuth for Kafka are not
supported.

To encrypt a running installation, open the new ports next to the old ones and
change the values: pods of both kinds work side by side during the rollout.

The demo Kafka and ClickHouse get encrypted ports (9095 with `PLAIN`, 8443)
from `demoDatastores.tlsSecret`, a Secret with `tls.crt` and `tls.key`
(PKCS#8) for the names of their Services; `scripts/k8s-smoke.sh` shows how.

## Routing

One host, four Ingress objects, because annotations apply to a whole object:

| Ingress    | Path | Goes to | Special |
|------------|------|---------|---------|
| `…-closed` | `/api/{campaigns,mobile}/{metrics,docs,redoc,openapi.json}` | the same service | prefix left on: no such route, 404 |
| `…-api`    | `/api/campaigns/*`, `/api/mobile/*` | campaign-manager, mobile-api | prefix cut off, 30 s read timeout |
| `…-events` | `/api/campaigns/events/*` | campaign-manager | 1 h read timeout, no buffering, no access log (token in the URL) |
| `…`        | `/`  | frontend | no rewrite: with one, `/assets/*.js` returned `index.html` |

`/api/recommendations/` ends up in the frontend's nginx, which answers 404:
recommendation-api is internal on purpose.

What the chart expects from the controller:

* **the longest matching path wins across all four objects** — otherwise closed
  paths open up and the event stream gets the API's timeout and access log;
* paths are regular expressions **without lookahead** (`(?!…)`): Traefik drops
  a route it cannot compile, and requests silently go to the UI;
* `proxy-body-size` is enforced — in Traefik only together with
  `proxy-request-buffering: "on"`;
* the client's address reaches the services: `externalTrafficPolicy: Local` on
  the controller's Service and `campaignManager.forwardedAllowIps`.

The Certificate is an object of its own. Do not add the
`cert-manager.io/cluster-issuer` annotation: the four Ingress objects share a
Secret, and each would claim it.

## Secrets

The chart has no built-in secrets (stage B, `docs/adr/0013-auth-hardening.md`).
`secret.yaml` renders three Secrets:

| Secret                       | Keys | Read by |
|------------------------------|------|---------|
| `<release>-cashback-secrets` | `POSTGRES_DSN`, `REDIS_URL`, `CLICKHOUSE_USER`, `CLICKHOUSE_PASSWORD`, `FCM_TOKEN`; when used, `KAFKA_USERNAME`, `KAFKA_PASSWORD`, `SCHEMA_REGISTRY_USERNAME`, `SCHEMA_REGISTRY_PASSWORD` | every backend workload (`envFrom`) |
| `<release>-cashback-auth`    | `JWT_SECRET`, `SERVICE_JWT_SECRET`, `MOBILE_JWT_SECRET`, `ADMIN_BOOTSTRAP_PASSWORD` | key by key (`secretKeyRef`), see below |
| `<release>-cashback-airflow` | `AIRFLOW__DATABASE__SQL_ALCHEMY_CONN`, `AIRFLOW__WEBSERVER__SECRET_KEY`, `AIRFLOW_ADMIN_PASSWORD` | Airflow pods |

Passwords may contain any characters: the chart encodes them for the URLs.

Each Deployment gets only the keys it needs: campaign-manager —
`JWT_SECRET` + `SERVICE_JWT_SECRET`; recommendation-api —
`SERVICE_JWT_SECRET`; mobile-api — `SERVICE_JWT_SECRET` +
`MOBILE_JWT_SECRET` (+ `config.mobileJwtIssuer`). A compromised mobile-api
or recommendation-api pod therefore cannot sign admin tokens.

Two modes:

1. **Inline (dev)** — set the values (`--set` or a values file kept out of
   git). `helm install` fails until all of them are set; known placeholders
   such as `please-change-me` are refused:

   ```bash
   helm install cashback helm/cashback -n cashback --create-namespace \
     --set image.repository=<owner>/<repo> --set image.tag=<commit sha> \
     --set secrets.jwtSecret=$(openssl rand -hex 32) \
     --set secrets.serviceJwtSecret=$(openssl rand -hex 32) \
     --set secrets.mobileJwtSecret=$(openssl rand -hex 32) \
     --set secrets.adminBootstrapPassword=$(openssl rand -hex 12) \
     --set secrets.postgresPassword=<…> \
     --set secrets.airflowPostgresPassword=<…> \
     --set secrets.airflowSecretKey=$(openssl rand -hex 32) \
     --set secrets.airflowAdminPassword=$(openssl rand -hex 12) \
     --set campaignManager.forwardedAllowIps=<ingress controller pod CIDR>
   ```

   The three JWT keys are ≥ 32 bytes and all different. `etlWorker.enabled=false`
   makes the Airflow values unnecessary.
2. **External-Secrets (prod)** — `externalSecrets.enabled=true` renders
   `kind: ExternalSecret` resources with the same target names and keys; the
   operator builds the URLs itself. Provide a `ClusterSecretStore` (AWS
   Secrets Manager, Vault, …) named via `externalSecrets.secretStoreRef`
   holding `cashback/postgres.password`, `cashback/redis.password` (may be
   empty), `cashback/clickhouse.password`, `cashback/fcm.token`,
   `cashback/kafka.password` (with `SASL_*`), `cashback/schema-registry.password`
   (with `secrets.schemaRegistryUsername`),
   `cashback/mlflow.{db_password,s3_access_key,s3_secret_key}` (with
   `mlflow.enabled`),
   `cashback/jwt.secret`, `cashback/service-jwt.secret`,
   `cashback/mobile-jwt.secret`, `cashback/admin-bootstrap.password` and
   `cashback/airflow.{db_password,secret_key,admin_password}`. The three keys
   must all differ — the chart checks that only for values it renders itself,
   and no service holds both `JWT_SECRET` and `MOBILE_JWT_SECRET`. Pods do
   not restart by themselves when the store changes a value.

`ADMIN_BOOTSTRAP_PASSWORD` is read by the migration Job only. The migration
that creates `admin@bank.ru` uses it; later changes of the value do not touch
an existing account.

Behind the ingress every client reaches campaign-manager from a controller
pod, so the login throttle (5 failures per e-mail and client IP, 30 attempts
per IP, 15 min) would count all clients as one: 5 wrong passwords would lock
an e-mail for everybody. `campaignManager.forwardedAllowIps` — the ingress
controller's pod CIDR, rendered as `FORWARDED_ALLOW_IPS` — is therefore
required while `ingress.enabled=true` (rendering fails without it and on
`*`); uvicorn then takes the client from that controller's
`X-Forwarded-For`. Nothing wider: any pod in a trusted range can forge the
client IP.

With `config.loginCodeRequired` (`LOGIN_CODE_REQUIRED`, on by default) the
password is not enough: at the first sign-in every employee, `admin@bank.ru`
included, links an authenticator app and from then on enters its code. The
keys are stored encrypted with a key derived from `JWT_SECRET`, so a new
`JWT_SECRET` makes everybody link the app again. A lost phone: another
employee resets the code on the «Пользователи» page; if there is nobody,

```bash
kubectl -n cashback exec deploy/cashback-campaign-manager -- python -m app.login_code reset admin@bank.ru
```

`values-demo.yaml` turns the codes off.

`/client/` is the customer's page. In production the bank's app opens it as
`/client/#token=<customer token>` (the token mobile-api accepts, `iss` =
`config.mobileJwtIssuer`). `config.demoLogin` (`DEMO_LOGIN`, off by default, on
in `values-demo.yaml`) lets anyone pick a made-up customer instead; it knows
only customers whose `external_id` starts with `demo_`.

`config.corsOrigins` (`CORS_ORIGINS`, comma-separated) is empty by default:
the UI is same-origin through the ingress; `*` is refused by the services.

## Verifying the chart

```bash
make helm-lint        # helm lint with throwaway random secrets
make helm-template
make k8s-smoke        # the real thing, on kind
cd tests && python -m pytest integration/test_helm_chart.py -m integration -c pyproject.toml
```

Package for distribution:

```bash
APP_VERSION=<commit sha> bash scripts/helm-package.sh   # the sha becomes the default image.tag
```

## Auto-scaling

| Service                | Trigger                                     | Range |
|------------------------|---------------------------------------------|-------|
| recommendation-api     | CPU 70 %                                    | 2 → 10 |
| campaign-manager       | CPU 70 %                                    | 2 → 6  |
| mobile-api             | CPU 70 %                                    | 2 → 8  |
| transaction-listener   | CPU 70 % **+** kafka_consumergroup_lag > 5 000   | 2 → 8  |
| frontend               | CPU 60 %                                    | 2 → 6  |

Scale-up policy: `Pods=2 / 30 s` (aggressive); scale-down:
`Pods=1 / 120-300 s` (conservative).

## Day-2

* `kubectl get hpa -n cashback`
* `kubectl describe networkpolicy -n cashback`
* `kubectl logs deploy/cashback-cashback-recommendation-api -n cashback`
* Airflow UI: `kubectl -n cashback port-forward svc/cashback-cashback-etl-webserver 8080`
* `cashback_daily_etl` is switched on as soon as Airflow starts.
