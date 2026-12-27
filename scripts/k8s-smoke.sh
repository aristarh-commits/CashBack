#!/usr/bin/env bash
# =====================================================================
# scripts/k8s-smoke.sh — чарт helm/cashback на настоящем Kubernetes (kind).
#
#   scripts/k8s-smoke.sh            # up, затем test; кластер остаётся
#   scripts/k8s-smoke.sh up         # кластер, образы, Traefik, релиз
#   scripts/k8s-smoke.sh test       # данные, модель, e2e, upgrade, ingress, ETL;
#                                   # в конце релиз остаётся на HTTPS и на
#                                   # MLflow с Postgres и S3
#   scripts/k8s-smoke.sh down       # удалить кластер и каталог с секретами
#
# Нужны docker, kind, kubectl, helm, python3; для test — ещё
# `pip install -r tests/requirements-integration.txt`. Около 8 ГБ памяти.
# ~/.kube/config не трогается: kubeconfig и случайные секреты прогона
# лежат в $K8S_SMOKE_DIR (по умолчанию — во временном каталоге).
#
# Переменные окружения:
#   K8S_SMOKE_DIR        каталог состояния
#   K8S_SMOKE_CLUSTER    имя кластера kind          (cashback-smoke)
#   K8S_SMOKE_IMAGE_TAG  готовый тег образов: сборка и загрузка пропускаются
#   K8S_SMOKE_VALUES     ещё один values-файл для helm (например, зеркала)
#   K8S_SMOKE_TRAEFIK    чарт Traefik: каталог или архив вместо официального
#   K8S_SMOKE_CERT_MANAGER  манифест cert-manager: URL или файл
# =====================================================================
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

CLUSTER="${K8S_SMOKE_CLUSTER:-cashback-smoke}"
STATE="${K8S_SMOKE_DIR:-${TMPDIR:-/tmp}/cashback-k8s-smoke}"
# Версии — те же, что в docs/DEPLOYMENT.md, шаг 4.
TRAEFIK_CHART_VERSION=43.4.0
CERT_MANAGER_MANIFEST="${K8S_SMOKE_CERT_MANAGER:-https://github.com/cert-manager/cert-manager/releases/download/v1.22.0/cert-manager.yaml}"
NS=cashback
RELEASE=cashback
FULL=cashback-cashback            # <release>-<chart>, как в _helpers.tpl
HOST=cashback.localhost           # ingress.host из values-demo.yaml
export KUBECONFIG="$STATE/kubeconfig"

log() { printf '\033[1;36m>>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m!!\033[0m %s\n' "$*" >&2; exit 1; }
k() { kubectl -n "$NS" "$@"; }

# --- образы -----------------------------------------------------------
# <компонент> <контекст> [Dockerfile]
IMAGES="recommendation-api services/recommendation_api
campaign-manager services/campaign_manager
mobile-api services/mobile_api
transaction-listener services/transaction_listener
ml-training services/ml_training
etl services/etl
frontend frontend
db-migrations . db_migrations/Dockerfile"

build_images() {
    local tag="$1"
    log "сборка образов :$tag"
    # По две сборки сразу; лог каждой — в своём файле, при ошибке — в вывод.
    echo "$IMAGES" | xargs -P 2 -L 1 bash -c '
        state=$0 tag=$1 name=$2 context=$3 dockerfile=${4:-$3/Dockerfile}
        if docker build -t "localhost/cashback/$name:$tag" -f "$dockerfile" "$context" \
            >"$state/build-$name.log" 2>&1; then
            echo "   $name"
        else
            tail -40 "$state/build-$name.log"; echo "!! сборка $name" >&2; exit 255
        fi' "$STATE" "$tag"
    log "загрузка образов в кластер"
    while read -r name _; do
        kind load docker-image --name "$CLUSTER" "localhost/cashback/$name:$tag" >/dev/null
    done <<<"$IMAGES"
}

# --- секреты прогона --------------------------------------------------
# Пароли — со знаками, которые ломают URL без кодирования.
write_secrets() {
    [ -f "$STATE/secrets.yaml" ] && return
    local key
    key() { openssl rand -hex 32; }
    cat >"$STATE/secrets.yaml" <<YAML
secrets:
  postgresPassword: "pg @/%:#?+$(openssl rand -hex 8)"
  redisPassword: "rd @/%:#?+$(openssl rand -hex 8)"
  clickhousePassword: "ch @/%:#?+$(openssl rand -hex 8)"
  airflowPostgresPassword: "af @/%:#?+$(openssl rand -hex 8)"
  jwtSecret: $(key)
  serviceJwtSecret: $(key)
  mobileJwtSecret: $(key)
  adminBootstrapPassword: Admin-$(openssl rand -hex 12)
  airflowSecretKey: $(key)
  airflowAdminPassword: Airflow-$(openssl rand -hex 12)
YAML
}

# secret <суффикс Secret'а> <ключ> — значение, как его видят поды.
secret() { k get secret "$FULL-$1" -o "jsonpath={.data.$2}" | base64 -d; }

helm_release() {
    local args=(-n "$NS" -f helm/cashback/values-demo.yaml -f "$STATE/secrets.yaml"
        -f "$STATE/images.yaml")
    [ -n "${K8S_SMOKE_VALUES:-}" ] && args+=(-f "$K8S_SMOKE_VALUES")
    args+=(--set backup.enabled=true --set backup.existingClaim=backups)
    [ -f "$STATE/tls.yaml" ] && args+=(-f "$STATE/tls.yaml")
    [ -f "$STATE/mlflow.yaml" ] && args+=(-f "$STATE/mlflow.yaml")
    helm upgrade --install "$RELEASE" helm/cashback "${args[@]}" "$@" >/dev/null
}

# Свой центр сертификации, сертификат демо-хранилищ и настройки чарта для
# шифрования. С этого места helm_release ставит релиз с ними.
encrypt_connections() {
    local tls="$STATE/tls"
    if [ ! -f "$STATE/tls.yaml" ]; then
        mkdir -p "$tls"
        openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj "/CN=cashback smoke CA" \
            -addext "keyUsage=critical,keyCertSign,cRLSign" \
            -keyout "$tls/ca.key" -out "$tls/ca.crt" 2>/dev/null
        openssl req -newkey rsa:2048 -nodes -subj "/CN=cashback demo datastores" \
            -keyout "$tls/tls.key" -out "$tls/tls.csr" 2>/dev/null
        printf 'subjectAltName=DNS:%s,DNS:%s\n' "$FULL-kafka" "$FULL-clickhouse" >"$tls/san.cnf"
        openssl x509 -req -in "$tls/tls.csr" -CA "$tls/ca.crt" -CAkey "$tls/ca.key" \
            -CAcreateserial -days 30 -extfile "$tls/san.cnf" -out "$tls/tls.crt" 2>/dev/null
        cat >"$STATE/tls.yaml" <<YAML
demoDatastores: { tlsSecret: demo-tls }
config:
  kafkaSecurityProtocol: SASL_SSL
  kafkaSaslMechanism: PLAIN
  clickhouseSecure: true
  clickhouseHttpPort: "8443"
  datastoreCaCert: |
$(sed 's/^/    /' "$tls/ca.crt")
secrets:
  kafkaPassword: "kf @/%:#?+$(openssl rand -hex 8)"
YAML
    fi
    k create secret generic demo-tls --from-file="$tls/tls.crt" --from-file="$tls/tls.key" \
        --dry-run=client -o yaml | k apply -f - >/dev/null
}

# На этих портах демо-хранилища говорят только по TLS: всё, что проверено
# дальше, прошло по зашифрованным соединениям.
check_encryption() {
    local workload seen
    for workload in campaign-manager mobile-api recommendation-api transaction-listener etl-scheduler; do
        # shellcheck disable=SC2016
        seen=$(k exec "deploy/$FULL-$workload" -- sh -c \
            'echo "$KAFKA_SECURITY_PROTOCOL $KAFKA_BOOTSTRAP_SERVERS $CLICKHOUSE_SECURE $CLICKHOUSE_HTTP_PORT"' \
            2>/dev/null)
        [ "$seen" = "SASL_SSL $FULL-kafka:9095 true 8443" ] ||
            die "$workload работает без шифрования: $seen"
    done
    log "Kafka и ClickHouse: сервисы ходят только по TLS"
}

# wait_job <имя> <секунды>: ждёт и успеха, и провала (kubectl wait — только одного).
wait_job() {
    local status
    for ((i = 0; i < $2; i += 3)); do
        status=$(k get job "$1" -o 'jsonpath={.status.conditions[?(@.status=="True")].type}')
        case "$status" in
            *Complete*) return 0 ;;
            *Failed*) k logs "job/$1" --tail=60; die "Job $1 завершился ошибкой" ;;
        esac
        sleep 3
    done
    k logs "job/$1" --tail=60 || true
    die "Job $1: не дождались за $2 с"
}

wait_migrations() {
    local revision
    revision=$(helm -n "$NS" history "$RELEASE" --max 1 -o json |
        python3 -c 'import json,sys; print(json.load(sys.stdin)[-1]["revision"])')
    wait_job "$FULL-migrate-$revision" 600
    log "миграции ревизии $revision накатаны"
}

# --- up ---------------------------------------------------------------
up() {
    mkdir -p "$STATE" && chmod 700 "$STATE"
    if ! kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
        log "кластер kind $CLUSTER"
        kind create cluster --name "$CLUSTER" --wait 120s
    fi
    kind export kubeconfig --name "$CLUSTER" 2>/dev/null

    # Новый тег на каждый up: иначе поды остались бы на старом образе.
    local tag="${K8S_SMOKE_IMAGE_TAG:-smoke-$(date +%s)}"
    [ -n "${K8S_SMOKE_IMAGE_TAG:-}" ] || build_images "$tag"
    echo "image: { registry: localhost, repository: cashback, tag: \"$tag\" }" >"$STATE/images.yaml"

    log "Traefik"
    local traefik=(traefik --repo https://traefik.github.io/charts --version "$TRAEFIK_CHART_VERSION")
    [ -n "${K8S_SMOKE_TRAEFIK:-}" ] && traefik=("$K8S_SMOKE_TRAEFIK")
    helm upgrade --install traefik "${traefik[@]}" -n traefik --create-namespace --skip-crds \
        -f infrastructure/traefik/values.yaml >/dev/null
    kubectl -n traefik rollout status deploy/traefik --timeout=300s

    write_secrets
    kubectl create namespace "$NS" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
    # Том для резервных копий даёт не чарт, а тот, кто ставит.
    k apply -f - >/dev/null <<'YAML'
apiVersion: v1
kind: PersistentVolumeClaim
metadata: { name: backups }
spec:
  accessModes: [ReadWriteOnce]
  resources: { requests: { storage: 1Gi } }
YAML
    log "helm upgrade --install $RELEASE"
    helm_release
    wait_migrations
    local workload
    # Модели в MLflow ещё нет, но готовы должны быть все: первые предложения
    # выдаются без неё.
    for workload in $(k get statefulset,deployment -o name); do
        k rollout status "$workload" --timeout=300s
    done
}

# --- test -------------------------------------------------------------
# forward <namespace> <service> <локальный порт>:<порт сервиса>
forward() {
    kubectl -n "$1" port-forward "svc/$2" "$3" >>"$STATE/port-forward.log" 2>&1 &
    FORWARDS+=($!)
    for _ in $(seq 1 30); do
        (exec 3<>"/dev/tcp/127.0.0.1/${3%%:*}") 2>/dev/null && return
        sleep 0.5
    done
    die "port-forward $2 $3 не открылся: $(tail -3 "$STATE/port-forward.log")"
}
stop_forwards() {
    [ ${#FORWARDS[@]} -eq 0 ] || kill "${FORWARDS[@]}" 2>/dev/null || true
    FORWARDS=()
}
FORWARDS=()

# Первый запуск системы: модели ещё нет, учиться ей не на чем, пока клиенты
# не ответят на первые предложения. На повторном test модель уже есть.
check_first_launch() {
    local user token
    user=$(python3 - <<'PY'
import os
import uuid

import psycopg2

with psycopg2.connect(os.environ["DEMO_PG_DSN"]) as conn, conn.cursor() as cur:
    cur.execute("SELECT count(*) FROM ml_training_status WHERE outcome IS NOT NULL")
    if cur.fetchone()[0] == 0:
        user = str(uuid.uuid4())
        cur.execute(
            "INSERT INTO users (user_id, external_id, segment_id) VALUES (%s, %s, 5)",
            (user, f"first_{user[:8]}"),
        )
        cur.execute(
            "INSERT INTO user_consents (user_id, consent_type, status, document_version)"
            " VALUES (%s, 'personalised_cashback', 'GRANTED', 'v1.0')",
            (user,),
        )
        print(user)
PY
    ) || die "клиент для проверки не создан"
    [ -n "$user" ] || return 0
    log "предложения клиенту, пока модели нет"
    forward "$NS" "$FULL-mobile-api" 18004:8003
    token=$(python3 scripts/mint_customer_token.py --user-id "$user")
    curl -sSf -m 20 -H "Authorization: Bearer $token" \
        "http://127.0.0.1:18004/v1/mobile/recommendations/$user" | python3 -c '
import json, sys
body = json.load(sys.stdin)
offers = body["recommendations"]
print("   предложений:", len(offers), "| версия модели:", body["model_version"])
sys.exit(not offers or body["model_version"] is not None)' ||
        die "без модели клиент не получает предложений"
}

seed_and_train() {
    log "демо-данные"
    python3 scripts/seed_demo_data.py --users 200 --tx-per-user 20
    check_first_launch
    train_model
    k rollout status "deploy/$FULL-recommendation-api" --timeout=300s
}

train_model() {
    local job
    job="train-$(date +%s)"
    log "обучение модели (Job $job из CronJob)"
    k create job --from="cronjob/$FULL-ml-training" "$job" >/dev/null
    wait_job "$job" 900
    # На повторном прогоне кандидат может и не обойти действующую модель.
    k logs "job/$job" | grep -E '"promoted": (true|false)' || die "в логе $job нет вердикта промоушена"
    # По этой отметке работают алерты ModelTrainingOverdue и ModelRejected.
    python3 - <<'PY' || die "обучение не отметилось в ml_training_status"
import os

import psycopg2

cur = psycopg2.connect(os.environ["DEMO_PG_DSN"]).cursor()
cur.execute("SELECT outcome FROM ml_training_status")
outcome = cur.fetchone()[0]
print(f"   исход обучения: {outcome}")
raise SystemExit(outcome is None)
PY
}

BASE="http://$HOST:18080"
web() { curl -sS -m 20 --resolve "$HOST:18080:127.0.0.1" "$@"; }
traefik_log() { # строки всех подов Traefik с момента $1
    kubectl -n traefik logs -l app.kubernetes.io/name=traefik --since-time="$1" --tail=-1
}
expect() { # expect <код> <curl args…>; URL — последним
    local code
    code=$(web -o /dev/null -w '%{http_code}' "${@:2}")
    [ "$code" = "$1" ] || die "ожидался HTTP $1, пришёл $code: ${*: -1}"
    printf '   %s %s\n' "$code" "${*: -1}"
}

admin_token() {
    printf '{"email":"admin@bank.ru","password":"%s"}' "$(secret auth ADMIN_BOOTSTRAP_PASSWORD)" |
        web -H 'Content-Type: application/json' -d @- "$BASE/api/campaigns/auth/login" |
        python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])'
}
# Страница «Операции»: operations <токен> [JSON действия]
operations() {
    if [ $# -eq 1 ]; then
        web -f -H "Authorization: Bearer $1" "$BASE/api/campaigns/operations"
    else
        web -f -H "Authorization: Bearer $1" -H 'Content-Type: application/json' -d "$2" \
            "$BASE/api/campaigns/operations/requests"
    fi
}
# operation_done <токен> <цель>: исполнитель — другой сервис, итог ждём в журнале.
operation_done() {
    local found=""
    for _ in $(seq 1 60); do
        found=$(operations "$1" | TARGET="$2" python3 -c 'import json,os,sys
print(next(("{status} {result}".format(**r) for r in json.load(sys.stdin)["requests"]
            if r["target"] == os.environ["TARGET"]), "нет в журнале"))')
        case "$found" in PENDING*) sleep 3 ;; *) break ;; esac
    done
    printf '   %s: %s\n' "$2" "$found"
    [[ $found == "DONE ${3:-}"* ]]
}

# Страница клиента: открывается, пускает придуманного клиента и показывает его
# предложения и деньги. Настоящего (не demo_…) демонстрационный вход не знает.
check_client_page() {
    log "страница клиента"
    local page asset api="$BASE/api/mobile/v1" login token user
    page=$(web "$BASE/client/")
    grep -q '<div id="client-root">' <<<"$page" || die "/client/ — не страница клиента"
    grep -q 'client-root' <<<"$(web "$BASE/client/offers")" || die "/client/… открывает админку"
    asset=$(grep -oE '/assets/client-[^"]+\.js' <<<"$page" | head -1)
    [[ $(web -o /dev/null -w '%{content_type}' "$BASE$asset") == *javascript* ]] ||
        die "$asset — не JavaScript"
    [ "$(web -o /dev/null -w '%{redirect_url}' "$BASE/client")" = "$BASE/client/" ] ||
        die "/client не ведёт на /client/"

    login=$(web -f "$api/demo/customers" | python3 -c '
import json, sys
print(json.dumps({"external_id": json.load(sys.stdin)["customers"][0]["external_id"]}))') ||
        die "демонстрационный вход не предлагает клиентов"
    token=$(web -f -H 'Content-Type: application/json' -d "$login" "$api/demo/login" |
        python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
    user=$(python3 -c '
import base64, json, sys
print(json.loads(base64.urlsafe_b64decode(sys.argv[1].split(".")[1] + "=="))["sub"])' "$token")
    for path in offers cashback/balance cashback/history notifications categories; do
        expect 200 -H "Authorization: Bearer $token" "$api/mobile/$path/$user"
    done
    expect 403 -H "Authorization: Bearer $token" \
        "$api/mobile/offers/00000000-0000-4000-8000-000000000000"
    expect 404 -H 'Content-Type: application/json' -d '{"external_id":"first_00000000"}' \
        "$api/demo/login"
}

check_ingress() {
    log "UI и API через ingress"
    local index asset token stream seen started
    started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    index=$(web "$BASE/")
    grep -q '<div id="root">' <<<"$index" || die "/ — не index.html"
    asset=$(grep -oE '/assets/[^"]+\.js' <<<"$index" | head -1)
    # С rewrite на весь хост ассеты отдавались как index.html.
    [[ $(web -o /dev/null -w '%{content_type}' "$BASE$asset") == *javascript* ]] ||
        die "$asset — не JavaScript"
    expect 200 "$BASE/campaigns/new"
    # Снаружи этих путей нет, как их ни напиши.
    for path in /api/campaigns/metrics /api/campaigns/docs /api/campaigns/openapi.json \
        /api/mobile/metrics /api/recommendations/health/live /api/campaigns//metrics \
        /api/campaigns/%6Detrics /api/campaigns/%2Fmetrics /api/campaigns/x/../metrics \
        /api/campaigns/events/%2e%2e/metrics /api/campaigns/events/..%2Fmetrics; do
        expect 404 --path-as-is "$BASE$path"
    done
    expect 200 "$BASE/api/campaigns/health/live"
    expect 200 "$BASE/api/mobile/health/live"
    expect 401 "$BASE/api/campaigns/campaigns"
    expect 401 "$BASE/api/mobile/v1/mobile/recommendations/00000000-0000-4000-8000-000000000000"
    token=$(admin_token)
    expect 200 -H "Authorization: Bearer $token" "$BASE/api/campaigns/campaigns"
    expect 200 -H "Authorization: Bearer $token" "$BASE/api/campaigns/analytics/funnel?period=30"

    # SSE: первый heartbeat — через 15 с; буферизация задержала бы поток.
    expect 401 "$BASE/api/campaigns/events/stream"
    token=$(web -X POST -H "Authorization: Bearer $token" "$BASE/api/campaigns/events/token" |
        python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
    stream=$(web -N -m 20 "$BASE/api/campaigns/events/stream?token=$token" 2>/dev/null || true)
    [ -n "$stream" ] || die "SSE: за 20 с не пришло ни байта"
    log "SSE: $(head -1 <<<"$stream")"
    # Строка появляется в логе, когда поток закрыт.
    sleep 3
    seen=$(traefik_log "$started")
    grep -q '/api/campaigns/analytics/funnel ' <<<"$seen" || die "Traefik не пишет access-лог"
    ! grep -qF "$token" <<<"$seen" || die "SSE-токен попал в access-лог Traefik"
}

# Под из чужого namespace: до сервисов релиза напрямую не достаёт, а через
# ingress campaign-manager видит его адрес, а не адрес контроллера (по нему
# считается троттлинг логина).
check_network() {
    local ns=cashback-smoke-probe image server output client counted
    log "NetworkPolicy и адрес клиента"
    image=$(k get deploy "$FULL-mobile-api" -o 'jsonpath={.spec.template.spec.initContainers[0].image}')
    kubectl delete namespace "$ns" --ignore-not-found >/dev/null
    kubectl create namespace "$ns" >/dev/null
    # Контроль: под за политикой «запретить всё». Открыт он — значит, CNI
    # политики не применяет, и о политике релиза проверка ничего не скажет.
    kubectl -n "$ns" apply -f - >/dev/null <<YAML
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: { name: deny-all }
spec: { podSelector: { matchLabels: { app: control } }, policyTypes: [Ingress] }
---
apiVersion: v1
kind: Pod
metadata: { name: control, labels: { app: control } }
spec:
  containers:
    - { name: http, image: "$image", command: [python, -m, http.server, "8000"] }
YAML
    kubectl -n "$ns" wait pod/control --for=condition=Ready --timeout=60s >/dev/null
    server=$(kubectl -n "$ns" get pod control -o 'jsonpath={.status.podIP}')
    kubectl -n "$ns" run client --image="$image" --restart=Never --command -- python -c '
import socket, sys, urllib.error, urllib.request
host, *targets = sys.argv[1:]
for target in targets:
    name, _, port = target.rpartition(":")
    try:
        socket.create_connection((name, int(port)), timeout=3).close()
        print("open", target)
    except OSError:
        print("closed", target)
request = urllib.request.Request(
    "http://traefik.traefik.svc/api/campaigns/auth/login",
    data=b"""{"email": "probe@bank.ru", "password": "wrong-password"}""",
    headers={"Host": host, "Content-Type": "application/json"},
)
try:
    urllib.request.urlopen(request, timeout=10)
except urllib.error.HTTPError as exc:
    print("ingress", exc.code)
' "$HOST" "$server:8000" "$FULL-postgres.$NS.svc:5432" "$FULL-redis.$NS.svc:6379" \
        "$FULL-recommendation-api.$NS.svc:8001" "$FULL-campaign-manager.$NS.svc:8002" >/dev/null
    kubectl -n "$ns" wait pod/client --for=jsonpath='{.status.phase}'=Succeeded --timeout=60s >/dev/null
    output=$(kubectl -n "$ns" logs client)
    client=$(kubectl -n "$ns" get pod client -o 'jsonpath={.status.podIP}')
    kubectl delete namespace "$ns" --wait=false >/dev/null
    # shellcheck disable=SC2001
    sed 's/^/   /' <<<"$output"

    if grep -q "^open $server:8000" <<<"$output"; then
        [ -z "${CI:-}" ] || die "CNI кластера не применяет NetworkPolicy"
        log "CNI кластера не применяет NetworkPolicy — политика релиза не проверена"
    elif grep -q '^open ' <<<"$output"; then
        die "под из чужого namespace достаёт до сервисов релиза"
    fi
    grep -q '^ingress 401' <<<"$output" || die "ingress недоступен из кластера"
    # Счётчик попыток входа с этого адреса (app/api/auth.py).
    counted=$(k exec "$FULL-redis-0" -- sh -c \
        "REDISCLI_AUTH=\"\$REDIS_PASSWORD\" redis-cli EXISTS auth:login_ip:$client")
    [ "$counted" = 1 ] ||
        die "campaign-manager не видит адрес клиента $client: проверьте forwardedAllowIps"
}

# Кэшбэк за прошлый месяц: реестр, файл для банка, подтверждение — и только
# тогда «выплачено». Месяц демо-покупки меняем сами: в начале месяца прошлых нет.
check_payouts() {
    log "выплаты: реестр, файл для банка, зачисление"
    local token customer register out
    payouts() { web -f -H "Authorization: Bearer $token" "${@:2}" "$BASE/api/campaigns/payouts$1"; }
    in_postgres() {
        SQL="$1" python3 -c '
import os, psycopg2
pg = psycopg2.connect(os.environ["DEMO_PG_DSN"])
with pg, pg.cursor() as cur:
    cur.execute(os.environ["SQL"])
    print(*cur.fetchone())'
    }
    forward "$NS" "$FULL-postgres" 15432:5432
    customer=$(in_postgres "
        WITH moved AS (
            UPDATE cashback_accruals
               SET transaction_at = transaction_at - interval '1 month',
                   accrued_at = accrued_at - interval '1 month'
             WHERE accrual_id = (SELECT accrual_id FROM cashback_accruals
                                  WHERE status = 'PENDING' AND cashback_amount > 0
                                    AND transaction_at >= date_trunc('month', now(), 'Europe/Moscow')
                                  ORDER BY transaction_id LIMIT 1)
            RETURNING user_id)
        SELECT u.external_id FROM moved JOIN users u USING (user_id)") || die "нет ни одного начисления, ждущего выплаты"

    token=$(admin_token)
    register=$(payouts /registers -X POST | python3 -c 'import json,sys
r = json.load(sys.stdin); print(r["register_id"]) if r["status"] == "OPEN" else sys.exit(1)') ||
        die "реестр не сформирован"
    out=$(payouts "/registers/$register/file" | tr -d '\r')
    [ "$(head -1 <<<"$out")" = customer,amount,currency ] || die "не тот файл: $(head -2 <<<"$out")"
    grep -qE "^$customer,[0-9]+\.[0-9]{2},RUB$" <<<"$out" || die "клиента $customer нет в файле"
    out=$(in_postgres "SELECT count(*) FROM cashback_accruals JOIN payout_register_lines USING (accrual_id)
                        WHERE register_id = $register AND status = 'PAID'")
    [ "$out" = 0 ] || die "кэшбэк выплачен до зачисления"
    payouts "/registers/$register/confirm" -H 'Content-Type: application/json' -d '{"refused":[]}' >/dev/null ||
        die "зачисление не подтверждено"
    out=$(in_postgres "SELECT count(*) FILTER (WHERE status = 'PAID'), count(*)
                         FROM cashback_accruals JOIN payout_register_lines USING (accrual_id)
                        WHERE register_id = $register")
    [ "${out% *}" = "${out#* }" ] || die "после зачисления выплачено ${out% *} из ${out#* }"
    # Кто подтвердил, видно в журнале действий (миграция 036).
    web -f -H "Authorization: Bearer $token" "$BASE/api/campaigns/journal?group=money" |
        python3 -c 'import json, sys
acted = [(a["action"], a["target"]) for a in json.load(sys.stdin)["actions"]]
number = f"№ {sys.argv[1]}"
sys.exit(0 if all((f"payout.{x}", number) in acted for x in ("created", "downloaded", "confirmed")) else 1)
' "$register" || die "выплаты нет в журнале действий"
    printf '   реестр № %s: выплачено %s, действия в журнале\n' "$register" "${out% *}"
}

# Потерянное начисление: по принятому офферу его больше нет, а покупка в
# ClickHouse есть. Печатает transaction_id.
lose_accrual() {
    python3 - <<'PY'
import os
import urllib.request

import psycopg2

pg = psycopg2.connect(os.environ["DEMO_PG_DSN"])
with pg, pg.cursor() as cur:
    cur.execute("""
        WITH lost AS (
            DELETE FROM cashback_accruals WHERE accrual_id = (
                SELECT a.accrual_id FROM cashback_accruals a
                 WHERE a.transaction_id LIKE 'tx-acc-%'
                   AND a.accrued_at BETWEEN now() - interval '29 days' AND now() - interval '2 hours'
                   AND 1 = (SELECT count(*) FROM recommendations r
                             WHERE (r.user_id, r.mcc_code) = (a.user_id, a.mcc_code)
                               AND r.response_status = 'ACCEPTED')
                 ORDER BY a.accrued_at DESC LIMIT 1)
            RETURNING *)
        UPDATE cashback_campaigns c SET budget_spent = c.budget_spent - lost.cashback_amount
          FROM lost WHERE c.campaign_id = lost.campaign_id
        RETURNING lost.transaction_id, lost.user_id::text, lost.transaction_amount,
                  lost.mcc_code, floor(extract(epoch FROM lost.accrued_at))::bigint""")
    tx, user, amount, mcc, at = cur.fetchone()
    request = urllib.request.Request(
        os.environ["DEMO_CH_URL"] + "/?database=cashback",
        data=(
            "INSERT INTO transactions_raw (transaction_id, user_id, transaction_date, amount, "
            f"currency, mcc_code, channel) VALUES ('{tx}', '{user}', {at}, {amount}, 'RUB', "
            f"'{mcc}', 'POS')"
        ).encode(),
        headers={
            "X-ClickHouse-User": os.environ["DEMO_CH_USER"],
            "X-ClickHouse-Key": os.environ["DEMO_CH_PASS"],
        },
    )
    urllib.request.urlopen(request, timeout=30).read()
print(tx)
PY
}

# Демо-клиент с покупками, которому нечего выплачивать: «<UUID> <номер в банке>».
erasable_customer() {
    python3 - <<'PY'
import os

import psycopg2

cur = psycopg2.connect(os.environ["DEMO_PG_DSN"]).cursor()
cur.execute("""
    SELECT u.user_id::text, u.external_id FROM users u JOIN consented_users USING (user_id)
     WHERE u.external_id LIKE 'demo%' AND cardinality(erasure_waits_for(u.user_id)) = 0
       AND NOT EXISTS (SELECT 1 FROM recommendations r
                        WHERE r.user_id = u.user_id AND r.response_status = 'ACCEPTED')
     ORDER BY u.external_id LIMIT 1""")
print(*(cur.fetchone() or ()))
PY
}
# Сколько строк с этим клиентом в ClickHouse.
rows_of() {
    CUSTOMER="$1" python3 - <<'PY'
import os
import urllib.request

tables = ("transactions_raw", "user_rfm_features", "consented_users", "purchase_refunds")
where = f"WHERE user_id = '{os.environ['CUSTOMER']}'"
counts = " + ".join(f"(SELECT count() FROM {table} {where})" for table in tables)
request = urllib.request.Request(
    os.environ["DEMO_CH_URL"] + "/?database=cashback",
    data=f"SELECT {counts}".encode(),
    headers={
        "X-ClickHouse-User": os.environ["DEMO_CH_USER"],
        "X-ClickHouse-Key": os.environ["DEMO_CH_PASS"],
    },
)
print(int(urllib.request.urlopen(request, timeout=30).read()))
PY
}

check_etl() {
    local run state lost findings started overdue token popular customer number
    forward "$NS" "$FULL-postgres" 15432:5432
    forward "$NS" "$FULL-clickhouse" 18123:8123
    lost=$(lose_accrual)
    [ -n "$lost" ] || die "не нашлось начисления, которое можно потерять"
    read -r customer number <<<"$(erasable_customer)"
    [ -n "$number" ] || die "не нашлось клиента, которого можно обезличить"
    [ "$(rows_of "$customer")" -gt 0 ] || die "у клиента $number нет покупок в ClickHouse"
    web -f -H "Authorization: Bearer $(admin_token)" -H 'Content-Type: application/json' \
        -d '{"number":"'"$number"'","reason":"проверка смоука"}' \
        "$BASE/api/campaigns/customers/$customer/erasure" || die "запрос на обезличивание не принят"
    echo
    started=$(date +%s)
    run="smoke-$started"
    airflow() { k exec "deploy/$FULL-etl-scheduler" -c scheduler -- airflow "$@" 2>/dev/null; }
    airflow_python() { k exec -i "deploy/$FULL-etl-scheduler" -c scheduler -- python - 2>/dev/null; }
    # Запуск и журнал сорокадневной давности: их удалит этап history.
    airflow_python <<'PY' || die "старый запуск Airflow не создан"
import datetime as dt
import os
from pathlib import Path

from airflow.configuration import conf
from airflow.models import DagRun
from airflow.utils.session import create_session

old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=40)
with create_session() as session:
    session.add(DagRun(dag_id="cashback_operations", run_id="smoke-old", run_type="manual",
                       execution_date=old, start_date=old, state="success", external_trigger=True))
log = Path(conf.get("logging", "base_log_folder"), "dag_id=cashback_operations/run_id=smoke-old/a.log")
log.parent.mkdir(parents=True)
log.write_text("smoke")
os.utime(log, (old.timestamp(), old.timestamp()))
PY
    log "Airflow: cashback_daily_etl ($run)"
    [ "$(airflow dags list-import-errors -o json | tail -1)" = "[]" ] || die "DAG'и не импортируются"
    airflow dags trigger cashback_daily_etl -r "$run" >/dev/null
    for _ in $(seq 1 60); do
        state=$(airflow dags list-runs -d cashback_daily_etl -o json | tail -1 |
            RUN="$run" python3 -c 'import json,os,sys
print(next((r["state"] for r in json.load(sys.stdin) if r["run_id"] == os.environ["RUN"]), "?"))')
        case "$state" in
            success) break ;;
            failed) die "запуск $run провалился" ;;
        esac
        sleep 5
    done
    [ "$state" = success ] || die "запуск $run не закончился: $state"

    # Каждый этап отметил успех: по этим отметкам работает алерт EtlStageOverdue.
    overdue=$(STARTED="$started" python3 - <<'PY'
import os

import psycopg2

cur = psycopg2.connect(os.environ["DEMO_PG_DSN"]).cursor()
cur.execute(
    "SELECT count(*), string_agg(stage, ', ') FILTER (WHERE succeeded_at < to_timestamp(%s))"
    "  FROM etl_stage_success",
    (int(os.environ["STARTED"]),),
)
total, overdue = cur.fetchone()
print(overdue or ("" if total else "таблица пуста"))
PY
    ) || die "отметки этапов ETL не прочитаны"
    [ -z "$overdue" ] || die "этапы ETL не отметили успех: $overdue"
    # У демо-кампаний есть контрольная группа: их эффект должен быть посчитан.
    python3 - <<'PY' || die "эффект демо-кампаний не измерен"
import os

import psycopg2

cur = psycopg2.connect(os.environ["DEMO_PG_DSN"]).cursor()
cur.execute(
    "SELECT count(*), sum(offered_clients), sum(control_clients) FROM campaign_effects"
    " WHERE computed_at > now() - interval '1 hour'"
)
campaigns, offered, control = cur.fetchone()
print(f"эффект: кампаний {campaigns}, с предложениями {offered}, в контроле {control}")
raise SystemExit(not (campaigns and offered and control))
PY
    airflow_python <<'PY' || die "старая история Airflow не удалена или удалена вместе с новой"
from pathlib import Path

from airflow.configuration import conf
from airflow.models import DagRun
from airflow.utils.session import create_session

logs = Path(conf.get("logging", "base_log_folder"))
with create_session() as session:
    runs = {run_id for (run_id,) in session.query(DagRun.run_id)}
old = "smoke-old" in runs or (logs / "dag_id=cashback_operations/run_id=smoke-old").exists()
raise SystemExit(old or not runs or not any(logs.rglob("attempt=1.log")))
PY

    log "обезличивание: от клиента $number остался только журнал"
    token=$(admin_token)
    web -f -H "Authorization: Bearer $token" "$BASE/api/campaigns/customers/erasures" |
        python3 -c 'import json,sys
[request] = json.load(sys.stdin)
print("  ", request["status"], request["customer"])
raise SystemExit(request["status"] != "DONE" or not request["customer"].startswith("anon-"))' ||
        die "запрос на обезличивание не исполнен"
    for id in "$customer" "$number"; do
        [ "$(web -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $token" \
            "$BASE/api/campaigns/customers/card?number=$id")" = 404 ] || die "клиент $id ещё находится"
    done
    [ "$(rows_of "$customer")" = 0 ] || die "покупки обезличенного клиента остались в ClickHouse"

    # Возвраты сквозного теста дошли до ClickHouse: по ним считаются признаки.
    python3 - <<'PY' || die "возвраты не попали в признаки"
import os
import urllib.request

import psycopg2

cur = psycopg2.connect(os.environ["DEMO_PG_DSN"]).cursor()
cur.execute("SELECT count(*) FROM purchase_refunds")
[recorded] = cur.fetchone()
request = urllib.request.Request(
    os.environ["DEMO_CH_URL"] + "/?database=cashback",
    data=b"SELECT count() FROM purchase_refunds FINAL",
    headers={
        "X-ClickHouse-User": os.environ["DEMO_CH_USER"],
        "X-ClickHouse-Key": os.environ["DEMO_CH_PASS"],
    },
)
loaded = int(urllib.request.urlopen(request, timeout=30).read())
print(f"возвраты: {recorded} в Postgres, {loaded} в ClickHouse")
raise SystemExit(not recorded or recorded != loaded)
PY

    # Порядок категорий для новых клиентов посчитан по покупкам, и сервис выдачи
    # его перечитал (раз в минуту; порядок из кода с демо-покупками не совпадает).
    log "популярность категорий: ETL посчитал, recommendation-api подхватил"
    for _ in $(seq 1 18); do
        popular=$(k logs -l app.kubernetes.io/component=recommendation-api --tail=-1 |
            grep popular_categories_updated | tail -1 || true)
        [ -z "$popular" ] || break
        sleep 5
    done
    [ -n "$popular" ] || die "recommendation-api не подхватил популярность категорий"
    printf '%s\n' "$popular"

    # Ночная сверка — задача этого же DAG'а. Остальные демо-данные начислены по
    # правилам движка: находка — только потерянное начисление, его и платим.
    log "ночная сверка: находка $lost и её оплата со страницы «Операции»"
    unpaid() { k exec "deploy/$FULL-transaction-listener" -- python -m app.unpaid "$@"; }
    findings=$(unpaid list)
    printf '%s\n' "$findings"
    grep -q "^$lost " <<<"$findings" || die "сверка не нашла потерянное начисление $lost"
    grep -q "Открытых находок: 1," <<<"$findings" || die "сверка нашла лишнее"
    token=$(admin_token)
    operations "$token" '{"object":"unpaid","action":"retry","targets":["'"$lost"'"]}' >/dev/null ||
        die "действие с находкой $lost не принято"
    operation_done "$token" "$lost" || die "находка $lost не оплачена"
    grep -q "Открытых находок: 0," <<<"$(unpaid list)" || die "оплаченная находка осталась открытой"
}

# Отложенные покупки: команды разбора в образах чарта, с его настройками и сетью.
check_set_aside() {
    local file=dt=2000-01-01/rejected_smoke.jsonl out before token letter=""
    dlq() { k exec "deploy/$FULL-transaction-listener" -- python -m app.dlq "$@"; }
    quarantine() { k exec "deploy/$FULL-etl-scheduler" -c scheduler -- python -m app.quarantine "$@"; }

    log "DLQ начислений: сообщение отложено, показано и закрыто"
    echo "not a purchase" | k exec -i "$(k get pod -o name | grep -- "$FULL-kafka")" -- \
        /opt/kafka/bin/kafka-console-producer.sh --bootstrap-server localhost:9092 \
        --topic transactions.raw
    for _ in $(seq 1 20); do
        out=$(dlq list)
        grep -q "Отложенных сообщений: 1$" <<<"$out" && break
        sleep 3
    done
    printf '%s\n' "$out"
    grep -q "Отложенных сообщений: 1$" <<<"$out" || die "мусор из transactions.raw не попал в DLQ"
    dlq replay --all --by смоук && die "мусор обработан как покупка"
    # Страница показывает копию топика, её ведёт transaction_listener.
    token=$(admin_token)
    for _ in $(seq 1 20); do
        letter=$(operations "$token" | python3 -c 'import json,sys
print(next((i["letter_id"] for i in json.load(sys.stdin)["dead_letters"]["items"]), ""))')
        [ -n "$letter" ] && break
        sleep 3
    done
    [ -n "$letter" ] || die "отложенное сообщение не видно на странице «Операции»"
    operations "$token" | TARGET="$letter" python3 -c 'import json,os,sys
row = next(r for r in json.load(sys.stdin)["requests"] if r["target"] == os.environ["TARGET"])
print("   журнал:", row["requested_by_email"], row["status"], row["result"])
raise SystemExit((row["requested_by_email"], row["status"]) != ("смоук (командой)", "FAILED"))' ||
        die "сделанное командой не видно в журнале «Операций»"
    operations "$token" '{"object":"dead_letter","action":"close","targets":["'"$letter"'"],
        "reason":"проверка смоука"}' >/dev/null || die "сообщение не закрыто"
    grep -q "Отложенных сообщений: 0$" <<<"$(dlq list)" || die "закрытое сообщение осталось"

    log "карантин ETL: запись видна алерту и загружена повторно"
    # Число пишет ETL, отдаёт campaign_manager (алерт EtlRecordsSetAside).
    quarantine_open() {
        k exec "deploy/$FULL-etl-scheduler" -c scheduler -- python -c '
import psycopg2
from app.rfm_score import libpq_dsn
from app.settings import get_settings
cur = psycopg2.connect(libpq_dsn(get_settings().postgres_dsn)).cursor()
cur.execute("SELECT entries FROM etl_quarantine_open WHERE kind = %s", ("rejected",))
print(cur.fetchone()[0])'
    }
    # Без согласия покупку не загрузили бы.
    customer=$(k exec "deploy/$FULL-etl-scheduler" -c scheduler -- python -c '
import psycopg2
from app.rfm_score import libpq_dsn
from app.settings import get_settings
cur = psycopg2.connect(libpq_dsn(get_settings().postgres_dsn)).cursor()
cur.execute("SELECT user_id::text FROM consented_users ORDER BY 1 LIMIT 1")
print(cur.fetchone()[0])') || die "нет ни одного клиента с согласием"
    before=$(quarantine_open) || die "запуск DAG'а не записал, сколько записей в карантине"
    CUSTOMER="$customer" python3 - <<'PY' | k exec -i "deploy/$FULL-etl-scheduler" -c scheduler -- \
        sh -c "mkdir -p /data/staging/${file%/*} && cat > /data/staging/$file"
import datetime, json, os, uuid
record = {
    "transaction_id": f"smoke-{uuid.uuid4()}", "user_id": os.environ["CUSTOMER"],
    "mcc_code": "5411", "amount": "100.00", "currency": "RUB", "channel": "POS",
    "transaction_date": datetime.datetime.now(datetime.timezone.utc).isoformat(),
}
print(json.dumps({"rule": "R3_mcc_iso18245", "reason": "smoke", "record": record}))
PY
    quarantine list
    # Команда обновляет число и тогда, когда разобрать ничего не удалось.
    quarantine replay dt=2000-01-01/нет.jsonl --by смоук && die "несуществующий файл разобран"
    [ "$(quarantine_open)" = $((before + 1)) ] || die "запись в карантине не видна алерту"
    # Действия с карантином исполняет DAG: сам — раз в 5 минут, здесь — сразу.
    operations "$token" '{"object":"quarantine","action":"retry","targets":["'"$file"'"]}' >/dev/null ||
        die "действие с карантином не принято"
    airflow dags trigger cashback_operations >/dev/null
    operation_done "$token" "$file" "загружено 1," || die "запись из карантина не загружена"
    grep -q "$file" <<<"$(quarantine list)" && die "загруженный файл остался в карантине"
    [ "$(quarantine_open)" = "$before" ] || die "алерт не узнал, что карантин разобран"
    return 0
}

# Prometheus с заданием и правилами из инструкции (docs/DEPLOYMENT.md): находит
# все сервисы, и у каждого алерта есть метрика, по которой он сработает.
# Копия — как ночью, восстановление — по docs/BACKUP.md, в соседнюю базу.
check_backup() {
    local db=restored
    log "резервная копия Postgres и восстановление из неё"
    k create job backup-smoke --from="cronjob/$FULL-postgres-backup" >/dev/null
    wait_job backup-smoke 180
    k logs job/backup-smoke | tail -1
    k exec "statefulset/$FULL-postgres" -- sh -c "createdb -U \"\$POSTGRES_USER\" $db"
    k create job restore-smoke --from="cronjob/$FULL-postgres-restore" --dry-run=client -o yaml |
        kubectl set env --local -f - RESTORE_DB="$db" -o yaml | k apply -f - >/dev/null
    wait_job restore-smoke 180
    k logs job/restore-smoke | tail -1
    # Восстановлено то, что скопировано, и отметка о копии стоит в рабочей базе.
    python3 - "$db" <<'PY'
import os
import sys

import psycopg2

live = psycopg2.connect(os.environ["DEMO_PG_DSN"])
restored = psycopg2.connect(os.environ["DEMO_PG_DSN"].rsplit("/", 1)[0] + "/" + sys.argv[1])
with live, restored, live.cursor() as a, restored.cursor() as b:
    a.execute("SELECT succeeded_at > now() - interval '1 hour', file FROM postgres_backup")
    fresh, file = a.fetchone()
    b.execute("SELECT count(*), sum(cashback_amount) FROM cashback_accruals")
    accruals, cashback = b.fetchone()
if not fresh or not accruals:
    sys.exit(f"!! копия: свежая={fresh}, начислений восстановлено={accruals}")
print(f"   {file}: восстановлено начислений {accruals} на {cashback} ₽")
PY
}

check_monitoring() {
    local ns=monitoring
    log "Prometheus: сервисы и алерты"
    kubectl create namespace "$ns" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
    kubectl -n "$ns" create configmap prometheus --dry-run=client -o yaml \
        --from-file=infrastructure/prometheus/scrape-kubernetes.yml \
        --from-file=infrastructure/prometheus/alerts.yml \
        --from-literal=prometheus.yml='
global: { scrape_interval: 5s, evaluation_interval: 5s }
rule_files: [alerts.yml]
scrape_config_files: [scrape-kubernetes.yml]' | kubectl apply -f - >/dev/null
    kubectl -n "$ns" delete pod prometheus --ignore-not-found >/dev/null
    kubectl apply -f - >/dev/null <<YAML
apiVersion: v1
kind: ServiceAccount
metadata: { name: prometheus, namespace: $ns }
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: { name: prometheus, namespace: $NS }
rules: [{ apiGroups: [""], resources: [pods], verbs: [get, list, watch] }]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: { name: prometheus, namespace: $NS }
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: Role, name: prometheus }
subjects: [{ kind: ServiceAccount, name: prometheus, namespace: $ns }]
---
apiVersion: v1
kind: Pod
metadata: { name: prometheus, namespace: $ns, labels: { app: prometheus } }
spec:
  serviceAccountName: prometheus
  containers:
    - name: prometheus
      image: docker.io/prom/prometheus:v2.53.0
      args: [--config.file=/etc/prometheus/prometheus.yml]
      readinessProbe: { httpGet: { path: /-/ready, port: 9090 } }
      volumeMounts: [{ name: config, mountPath: /etc/prometheus }]
  volumes: [{ name: config, configMap: { name: prometheus } }]
---
apiVersion: v1
kind: Service
metadata: { name: prometheus, namespace: $ns }
spec: { selector: { app: prometheus }, ports: [{ port: 9090 }] }
YAML
    kubectl -n "$ns" wait pod/prometheus --for=condition=Ready --timeout=180s >/dev/null
    forward "$ns" prometheus 19090:9090
    python3 - infrastructure/prometheus/alerts.yml <<'PY' || die "мониторинг из инструкции не работает"
import json
import re
import sys
import time
import urllib.request

import yaml

SERVICES = {"recommendation-api", "campaign-manager", "mobile-api", "transaction-listener"}
# Отдают компоненты вне чарта: kafka-exporter и Pushgateway.
EXTERNAL = {"kafka_consumergroup_lag", "ml_last_psi"}


def family(name):
    return re.sub(r"_(total|bucket)$", "", name)


def metrics(expr):
    expr = re.sub(r"\bby \([^)]*\)|\{[^}]*\}", "", expr)
    return set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b(?!\s*\()", expr))


def api(path):
    with urllib.request.urlopen(f"http://127.0.0.1:19090/api/v1/{path}", timeout=10) as response:
        return json.load(response)["data"]


rules = [r for g in yaml.safe_load(open(sys.argv[1], encoding="utf-8"))["groups"] for r in g["rules"]]
needed = {family(m) for r in rules for m in metrics(r["expr"]) - EXTERNAL}
for _ in range(30):
    targets = api("targets?state=active")["activeTargets"]
    down = [f"{t['labels'].get('pod')}: {t['lastError']}" for t in targets if t["health"] != "up"]
    missing = needed - {family(m) for m in api("metadata")}
    evaluated = [r for g in api("rules")["groups"] for r in g["rules"]]
    broken = [f"{r['name']}: {r.get('lastError', '')}" for r in evaluated if r["health"] != "ok"]
    jobs = {t["labels"]["job"] for t in targets}
    if jobs == SERVICES and len(evaluated) == len(rules) and not (down or missing or broken):
        print(f"   целей: {len(targets)}, алертов: {len(rules)}, метрик под ними: {len(needed)}")
        break
    time.sleep(3)
else:
    raise SystemExit(f"сервисы: {jobs}\nнедоступны: {down}\nнет метрик: {missing}\nправила: {broken}")
PY
}

# HTTPS включают на работающем релизе. Сертификат cert-manager получает у Pebble —
# тестового центра Let's Encrypt: тот проверяет домен запросом через Traefik.
# MLflow рабочей установки (mlflow.enabled) вместо демонстрационного:
# метаданные — в своей базе Postgres, модели — в S3. Реестр пуст, а поды
# выдачи после обучения новые, поэтому их модель прошла весь путь:
# обучение → MLflow → S3 → MLflow → выдача.
check_mlflow() {
    local ns=cashback-smoke-s3 password name pod version
    log "MLflow рабочей установки: Postgres и S3"
    kubectl create namespace "$ns" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
    kubectl -n "$ns" apply -f - >/dev/null <<'YAML'
apiVersion: v1
kind: Pod
metadata: { name: s3, labels: { app: s3 } }
spec:
  containers:
    - name: moto
      image: ghcr.io/getmoto/motoserver:5.2.7
      # Иначе из адреса s3.<namespace>.svc он берёт «s3» за имя корзины.
      env: [{ name: S3_IGNORE_SUBDOMAIN_BUCKETNAME, value: "true" }]
      readinessProbe: { httpGet: { path: /moto-api/, port: 5000 } }
---
apiVersion: v1
kind: Service
metadata: { name: s3 }
spec:
  selector: { app: s3 }
  ports: [{ port: 5000 }]
YAML
    kubectl -n "$ns" wait pod/s3 --for=condition=Ready --timeout=120s >/dev/null
    forward "$ns" s3 15001:5000
    curl -sSf -m 10 -X PUT http://127.0.0.1:15001/models >/dev/null

    if [ ! -f "$STATE/mlflow.yaml" ]; then
        password="ml @/%:#?+$(openssl rand -hex 8)"
        k exec -i "$FULL-postgres-0" -- sh -c 'psql -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" \
            -d "$POSTGRES_DB" -v password="$1"' sh "$password" <<'SQL'
CREATE ROLE mlflow LOGIN PASSWORD :'password';
CREATE DATABASE mlflow OWNER mlflow;
SQL
        cat >"$STATE/mlflow.yaml" <<YAML
demoDatastores: { mlflow: { enabled: false } }
mlflow:
  enabled: true
  artifactsDestination: s3://models/mlflow
  s3: { endpointUrl: "http://s3.$ns.svc:5000", region: ru-central1 }
secrets:
  mlflowPostgresPassword: "$password"
  mlflowS3AccessKey: smoke
  mlflowS3SecretKey: smoke-secret
YAML
    fi
    helm_release --atomic --timeout 10m
    wait_migrations
    forward "$NS" "$FULL-postgres" 15432:5432
    train_model
    # Ключи S3 — только у сервера MLflow: обучению и выдаче они не нужны.
    for name in "cronjob/$FULL-ml-training" "deploy/$FULL-recommendation-api"; do
        k get "$name" -o yaml >"$STATE/workload.yaml"
        ! grep -q "name: $FULL-mlflow\$" "$STATE/workload.yaml" || die "$name получил ключи S3"
    done
    curl -sSf -m 10 "http://127.0.0.1:15001/models?list-type=2&prefix=mlflow/" >"$STATE/s3.xml"
    grep -q '<Key>mlflow/[^<]*/MLmodel</Key>' "$STATE/s3.xml" || die "модели нет в S3"
    k rollout restart "deploy/$FULL-recommendation-api" >/dev/null
    k rollout status "deploy/$FULL-recommendation-api" --timeout=300s
    pod=$(k get pod -l app.kubernetes.io/component=recommendation-api \
        --sort-by=.metadata.creationTimestamp -o name | tail -1)
    for _ in $(seq 1 20); do
        k logs "$pod" -c recommendation-api >"$STATE/reco.log"
        version=$(grep -o 'model_refresh done version=[0-9]*' "$STATE/reco.log" | tail -1) || true
        [ -z "$version" ] || break
        sleep 4
    done
    [ -n "$version" ] || die "recommendation-api не взял модель из нового MLflow"
    printf '   модель в S3, выдача: %s\n' "$version"
}

# Код обязателен, как в рабочей установке: пароля мало, код настраивают при входе.
check_login_code() {
    local codes="$STATE/rollout.codes" requests failed
    log "вход с одноразовым кодом"
    # Заодно: обновление сервиса снаружи незаметно, пока поды меняются, отвечает каждый запрос.
    : >"$codes"
    while :; do
        web -m 5 -o /dev/null -w '%{http_code}\n' "$BASE/api/campaigns/health/live" \
            >>"$codes" 2>/dev/null || true
        sleep 0.05
    done &
    requests=$!
    FORWARDS+=("$requests")    # остановится и при ошибке
    k set env "deploy/$FULL-campaign-manager" LOGIN_CODE_REQUIRED=true >/dev/null
    k rollout status "deploy/$FULL-campaign-manager" --timeout=180s >/dev/null
    sleep 10    # старый под отвечает ещё 5 с и только потом исчезает
    kill "$requests"
    wait "$requests" 2>/dev/null || true
    failed=$(grep -vc '^200$' "$codes") || true
    [ "$(wc -l <"$codes")" -ge 50 ] || die "во время обновления прошло слишком мало запросов"
    [ "$failed" = 0 ] || die "во время обновления не ответили $failed из $(wc -l <"$codes") запросов: $(sort "$codes" | uniq -c | xargs)"
    printf '   обновление под нагрузкой: %s запросов, все с ответом\n' "$(wc -l <"$codes")"
    BASE="$BASE" HOST="$HOST" PASSWORD="$(secret auth ADMIN_BOOTSTRAP_PASSWORD)" python3 - <<'PY' ||
import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request

EMAIL, PASSWORD = "admin@bank.ru", os.environ["PASSWORD"]
API = os.environ["BASE"].replace(os.environ["HOST"], "127.0.0.1") + "/api/campaigns"


def call(method, path, body=None, token=None):
    headers = {"Host": os.environ["HOST"], "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(API + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as answer:
            return answer.status, json.load(answer)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def code(secret, step):  # RFC 6238, как в приложении на телефоне
    digest = hmac.new(base64.b32decode(secret), step.to_bytes(8, "big"), hashlib.sha1).digest()
    at = digest[-1] & 15
    return f"{(int.from_bytes(digest[at:at + 4], 'big') & 0x7FFFFFFF) % 10**6:06d}"


def login(**extra):
    return call("POST", "/auth/login", {"email": EMAIL, "password": PASSWORD, **extra})


status, pair = login()
assert status == 200 and pair["must_set_login_code"], (status, sorted(pair))
status, answer = call("GET", "/campaigns", token=pair["access_token"])
assert (status, answer["detail"]) == (403, "one-time code setup required"), (status, answer)
status, key = call("POST", "/auth/code/setup", token=pair["access_token"])
assert status == 200, status
step = int(time.time()) // 30
status, ready = call(
    "POST", "/auth/code/confirm", {"code": code(key["secret"], step)}, pair["access_token"]
)
assert status == 200, (status, ready.get("detail"))
assert call("GET", "/campaigns", token=ready["access_token"])[0] == 200
print("   код настроен, до этого — 403")

status, answer = login()
assert (status, answer["detail"]) == (401, "one-time code required"), (status, answer)
status, answer = login(code=code(key["secret"], step))
assert (status, answer["detail"]) == (401, "invalid one-time code"), (status, answer)
# Следующий код, как и на телефоне, появится с новым интервалом.
time.sleep(max(0, (step + 1) * 30 - time.time()) + 1)
status, pair = login(code=code(key["secret"], step + 1))
assert status == 200 and not pair["must_set_login_code"], (status, pair.get("detail"))
print("   вход — только с новым кодом, использованный не подошёл")
PY
        die "вход с одноразовым кодом не работает"
    # Телефон потерян, сбросить код некому.
    k exec "deploy/$FULL-campaign-manager" -- python -m app.login_code reset admin@bank.ru
}

check_certificate() {
    local ns=cashback-smoke-acme traefik acme code
    log "сертификат HTTPS: cert-manager и проверка домена"
    traefik=$(kubectl -n traefik get service traefik -o 'jsonpath={.spec.clusterIP}')
    kubectl create namespace "$ns" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
    kubectl -n "$ns" delete pod acme --ignore-not-found >/dev/null
    # dns отвечает адресом Traefik на любое имя: домен стенда есть только здесь.
    kubectl -n "$ns" apply -f - >/dev/null <<YAML
apiVersion: v1
kind: ConfigMap
metadata: { name: pebble }
data:
  config.json: |
    {"pebble": {"listenAddress": "0.0.0.0:14000", "managementListenAddress": "0.0.0.0:15000",
     "certificate": "/test/certs/localhost/cert.pem", "privateKey": "/test/certs/localhost/key.pem",
     "httpPort": 80, "tlsPort": 443}}
---
apiVersion: v1
kind: Pod
metadata: { name: acme, labels: { app: acme } }
spec:
  containers:
    - name: pebble
      image: ghcr.io/letsencrypt/pebble:2.10.3
      args: [-config, /config/config.json, -dnsserver, "127.0.0.1:8053"]
      env: [{ name: PEBBLE_VA_NOSLEEP, value: "1" }]
      readinessProbe: { httpGet: { path: /dir, port: 14000, scheme: HTTPS } }
      volumeMounts: [{ name: config, mountPath: /config }]
    - name: dns
      image: ghcr.io/letsencrypt/pebble-challtestsrv:2.10.3
      args: [-defaultIPv4, "$traefik", -defaultIPv6, "", -http01, "", -https01, "", -tlsalpn01, "", -doh, ""]
  volumes: [{ name: config, configMap: { name: pebble } }]
---
apiVersion: v1
kind: Service
metadata: { name: acme }
spec:
  selector: { app: acme }
  ports:
    - { name: acme, port: 14000 }
    - { name: roots, port: 15000 }
    - { name: dns, port: 8053, protocol: UDP }
    - { name: dns-tcp, port: 8053 }
YAML
    acme=$(kubectl -n "$ns" get service acme -o 'jsonpath={.spec.clusterIP}')
    kubectl apply -f "$CERT_MANAGER_MANIFEST" >/dev/null
    kubectl -n cert-manager patch deployment cert-manager --type=json -p "[{\"op\": \"add\",
        \"path\": \"/spec/template/spec/containers/0/args/-\",
        \"value\": \"--acme-http01-solver-nameservers=$acme:8053\"}]" >/dev/null
    kubectl -n cert-manager rollout status deploy/cert-manager --timeout=180s
    kubectl -n cert-manager rollout status deploy/cert-manager-webhook --timeout=180s
    kubectl -n "$ns" wait pod/acme --for=condition=Ready --timeout=120s >/dev/null
    # Вебхук cert-manager отвечает не сразу после готовности пода.
    local try
    for try in $(seq 1 30); do
        kubectl apply -f - >"$STATE/issuer.log" 2>&1 <<YAML && break
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata: { name: acme }
spec:
  acme:
    server: https://acme.$ns.svc:14000/dir
    skipTLSVerify: true
    privateKeySecretRef: { name: acme-account }
    solvers: [{ http01: { ingress: { ingressClassName: nginx } } }]
YAML
        [ "$try" -lt 30 ] || die "ClusterIssuer не создан: $(cat "$STATE/issuer.log")"
        sleep 2
    done
    helm_release --atomic --timeout 10m \
        --set ingress.tls.enabled=true --set ingress.tls.clusterIssuer=acme
    wait_migrations
    if ! k wait certificate/cashback-tls --for=condition=Ready --timeout=180s >/dev/null; then
        k describe certificate,certificaterequest,order,challenge | tail -80
        die "сертификат не выпущен"
    fi
    forward "$ns" acme 15000:15000
    forward traefik traefik 18443:443
    curl -sSf -m 10 -k https://127.0.0.1:15000/roots/0 >"$STATE/acme-root.pem"
    # Без -k: клиенту хватает корневого сертификата центра, цепочка полная.
    for try in $(seq 1 15); do
        code=$(curl -sS -m 10 --cacert "$STATE/acme-root.pem" -o /dev/null -D "$STATE/https.headers" \
            -w '%{http_code}' --resolve "$HOST:18443:127.0.0.1" "https://$HOST:18443/" \
            2>"$STATE/https.log") || true
        [ "$code" != 200 ] || break
        sleep 2
    done
    [ "$code" = 200 ] || die "HTTPS не отвечает: $code $(cat "$STATE/https.log")"
    grep -qi '^strict-transport-security:' "$STATE/https.headers" || die "HTTPS без HSTS"
    printf '   200 https://%s/ — сертификат выпущен\n' "$HOST"
    expect 308 "$BASE/campaigns"
}

run_tests() {
    [ -f "$STATE/secrets.yaml" ] || die "сначала: $0 up"
    trap stop_forwards EXIT
    # Адреса — из Secret'а релиза: заодно проверяется кодирование паролей.
    local pg redis
    pg=$(secret secrets POSTGRES_DSN | sed -E 's#^postgresql\+asyncpg#postgresql#; s#@[^@/]+/#@127.0.0.1:15432/#')
    redis=$(secret secrets REDIS_URL | sed -E 's#@[^@/]+/#@127.0.0.1:16379/#')
    local ch_user ch_password
    ch_user=$(secret secrets CLICKHOUSE_USER)
    ch_password=$(secret secrets CLICKHOUSE_PASSWORD)
    export DEMO_PG_DSN="$pg" DEMO_REDIS_URL="$redis" DEMO_CH_URL=http://127.0.0.1:18123 \
        DEMO_CH_USER="$ch_user" DEMO_CH_PASS="$ch_password" \
        E2E_POSTGRES_DSN="$pg" E2E_REDIS_URL="$redis" E2E_CLICKHOUSE_URL=http://127.0.0.1:18123 \
        E2E_CLICKHOUSE_USER="$ch_user" E2E_CLICKHOUSE_PASSWORD="$ch_password" \
        E2E_CAMPAIGN_API=http://127.0.0.1:18002 E2E_RECO_API=http://127.0.0.1:18001 \
        E2E_MOBILE_API=http://127.0.0.1:18003 E2E_SCHEMA_REGISTRY_URL=http://127.0.0.1:18081 \
        E2E_KAFKA_BS=localhost:9094
    DEMO_USERS_PASSWORD="Demo-$(openssl rand -hex 12)"
    E2E_ADMIN_PASSWORD=$(secret auth ADMIN_BOOTSTRAP_PASSWORD)
    MOBILE_JWT_SECRET=$(secret auth MOBILE_JWT_SECRET)
    export DEMO_USERS_PASSWORD E2E_ADMIN_PASSWORD MOBILE_JWT_SECRET

    forward "$NS" "$FULL-postgres" 15432:5432
    forward "$NS" "$FULL-redis" 16379:6379
    forward "$NS" "$FULL-clickhouse" 18123:8123
    seed_and_train
    stop_forwards

    # Работающий релиз переводят на шифрование обычным выкатом; e2e и все
    # проверки ниже идут уже по нему.
    log "helm upgrade --atomic: шифрование соединений с Kafka и ClickHouse"
    encrypt_connections
    helm_release --atomic --timeout 10m
    wait_migrations
    check_encryption

    forward "$NS" "$FULL-postgres" 15432:5432
    forward "$NS" "$FULL-redis" 16379:6379
    forward "$NS" "$FULL-clickhouse" 18123:8123
    forward "$NS" "$FULL-kafka" 9094:9094
    forward "$NS" "$FULL-schema-registry" 18081:8081
    forward "$NS" "$FULL-recommendation-api" 18001:8001
    forward "$NS" "$FULL-campaign-manager" 18002:8002
    forward "$NS" "$FULL-mobile-api" 18003:8003
    log "e2e денежного пути"
    (cd tests && python3 -m pytest e2e -q -m e2e -c pyproject.toml --tb=short -rs -s \
        --junitxml="$STATE/e2e-junit.xml")
    python3 - "$STATE/e2e-junit.xml" <<'PY'
import sys
import xml.etree.ElementTree as ET

suites = list(ET.parse(sys.argv[1]).getroot().iter("testsuite"))
total = sum(int(s.get("tests", 0)) for s in suites)
skipped = sum(int(s.get("skipped", 0)) for s in suites)
if not total or skipped:
    sys.exit(f"!! e2e: tests={total}, skipped={skipped} — пропуск здесь тоже провал")
PY
    stop_forwards

    forward traefik traefik 18080:80
    check_ingress
    check_client_page
    check_network
    check_etl
    check_set_aside
    check_payouts
    check_backup
    check_monitoring
    check_mlflow
    check_login_code
    check_certificate
    log "готово: чарт работает"
}

down() {
    kind delete cluster --name "$CLUSTER"
    rm -rf "$STATE"
}

case "${1:-all}" in
    up) up ;;
    test) run_tests ;;
    all) up && run_tests ;;
    down) down ;;
    *) die "использование: $0 [up|test|down]" ;;
esac
