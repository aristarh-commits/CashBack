"""Integration: helm-чарт — настоящий ``helm template`` (кластер не нужен).

Доступ (stage B, ADR-0013):

* За ingress каждый клиент приходит в campaign-manager с адреса пода
  контроллера: без ``campaignManager.forwardedAllowIps`` троттлинг логина
  считал всех одним IP (5 неверных паролей блокировали email для всех,
  30 попыток — вход вообще). С ingress значение обязательно, «*» — отказ.
* Секрет из одних пробелов не проходит проверку длины (``trim`` до ``len``).

Деплой (stage G, B47): чарт, который рендерится, — ещё не чарт, который
работает. Здесь закреплено то, что ломало кластер; сам кластер проверяет
``scripts/k8s-smoke.sh``.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
import yaml

pytestmark = pytest.mark.integration

CHART = Path(__file__).resolve().parents[2] / "helm" / "cashback"
CM_TEMPLATE = "templates/deployment-campaign-manager.yaml"
INGRESS_CIDR = "10.244.0.0/16"
FULL = "cashback-cashback"
# Знаки, которые без кодирования меняют смысл URL.
PASSWORD = "p@ss/w%rd:1#+? x"
SECRETS = {
    "secrets.jwtSecret": "a" * 64,
    "secrets.serviceJwtSecret": "b" * 64,
    "secrets.mobileJwtSecret": "c" * 64,
    "secrets.adminBootstrapPassword": "Bootstrap-chosen-42",
    "secrets.postgresPassword": PASSWORD,
    "secrets.redisPassword": PASSWORD,
    "secrets.airflowPostgresPassword": PASSWORD,
    "secrets.airflowSecretKey": "d" * 64,
    "secrets.airflowAdminPassword": "Airflow-chosen-42",
}
DEFAULTS = {**SECRETS, "image.tag": "abc123"}
SCHEMA_READERS = ["recommendation-api", "campaign-manager", "mobile-api", "transaction-listener"]


@pytest.fixture(scope="module")
def helm_template(require_tool):
    helm = require_tool("helm")

    def _run(
        *,
        show_only: str | None = None,
        files: tuple[str, ...] = (),
        defaults: dict[str, str] = DEFAULTS,
        **values: str,
    ) -> subprocess.CompletedProcess:
        cmd = [helm, "template", "cashback", str(CHART)]
        for name in files:
            cmd += ["-f", str(CHART / name)]
        for key, value in {**defaults, **values}.items():
            # --set-string: секреты и теги всегда строки; булевы — --set.
            flag = "--set-string" if key.startswith("secrets.") or key.endswith("tag") else "--set"
            cmd += [flag, f"{key}={value}"]
        if show_only:
            cmd += ["--show-only", show_only]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60)

    return _run


def _env_value(rendered: str, name: str) -> str | None:
    match = re.search(rf'^\s*- name: {name}\n\s*value: "([^"]*)"$', rendered, re.MULTILINE)
    return match.group(1) if match else None


def test_ingress_requires_the_trusted_proxy_cidr(helm_template):
    proc = helm_template()  # values.yaml: ingress.enabled=true
    assert proc.returncode != 0
    assert "campaignManager.forwardedAllowIps is required" in proc.stderr


def test_trusted_proxy_cidr_reaches_campaign_manager(helm_template):
    proc = helm_template(
        show_only=CM_TEMPLATE, **{"campaignManager.forwardedAllowIps": f" {INGRESS_CIDR} "}
    )
    assert proc.returncode == 0, proc.stderr
    assert _env_value(proc.stdout, "FORWARDED_ALLOW_IPS") == INGRESS_CIDR


def test_trusting_every_peer_is_refused(helm_template):
    proc = helm_template(**{"campaignManager.forwardedAllowIps": "*"})
    assert proc.returncode != 0
    assert 'must not be "*"' in proc.stderr


def test_without_ingress_the_value_is_optional(helm_template):
    proc = helm_template(show_only=CM_TEMPLATE, **{"ingress.enabled": "false"})
    assert proc.returncode == 0, proc.stderr
    assert _env_value(proc.stdout, "FORWARDED_ALLOW_IPS") is None  # uvicorn: 127.0.0.1


@pytest.mark.parametrize(
    "key", ["secrets.jwtSecret", "secrets.serviceJwtSecret", "secrets.mobileJwtSecret"]
)
def test_whitespace_only_secret_is_refused(helm_template, key):
    proc = helm_template(**{key: " " * 40, "campaignManager.forwardedAllowIps": INGRESS_CIDR})
    assert proc.returncode != 0
    assert f"{key} must be at least 32 bytes" in proc.stderr


# ---------------------------------------------------------------------------
# Деплой (B47)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def render(helm_template) -> Callable[..., dict[tuple[str, str], dict]]:
    """Отрендеренные объекты: (kind, имя без префикса релиза) → манифест."""

    def _render(**kwargs) -> dict[tuple[str, str], dict]:
        kwargs.setdefault("campaignManager.forwardedAllowIps", INGRESS_CIDR)
        proc = helm_template(**kwargs)
        assert proc.returncode == 0, proc.stderr
        objects = [doc for doc in yaml.safe_load_all(proc.stdout) if doc]
        return {
            (o["kind"], o["metadata"]["name"].removeprefix(FULL).lstrip("-")): o for o in objects
        }

    return _render


def pod_spec(obj: dict) -> dict:
    spec = obj["spec"]
    if obj["kind"] == "CronJob":
        spec = spec["jobTemplate"]["spec"]
    return spec["template"]["spec"]


def pods(objects: dict) -> dict[str, dict]:
    kinds = ("Deployment", "StatefulSet", "Job", "CronJob")
    return {name: pod_spec(o) for (kind, name), o in objects.items() if kind in kinds}


def containers(spec: dict) -> list[dict]:
    return spec.get("initContainers", []) + spec["containers"]


def env_of(container: dict) -> dict[str, str | None]:
    return {e["name"]: e.get("value") for e in container.get("env", [])}


def test_image_tag_is_required_and_reaches_every_image(helm_template, render):
    """Тег был только в appVersion (0.1.0), а CI пушит образы по sha."""
    proc = helm_template(**{"image.tag": "", "campaignManager.forwardedAllowIps": INGRESS_CIDR})
    assert proc.returncode != 0
    assert "image.tag is required" in proc.stderr

    images = {c["image"] for spec in pods(render()).values() for c in containers(spec)}
    assert images == {
        f"ghcr.io/aristarkhpanin-ctrl/cashback/{name}:abc123"
        for name in [*SCHEMA_READERS, "ml-training", "etl", "frontend", "db-migrations"]
    }
    labels = render()["Deployment", "mobile-api"]["spec"]["template"]["metadata"]["labels"]
    assert labels["app.kubernetes.io/version"] == "abc123"


def test_component_tag_wins_over_the_common_one(render):
    objects = render(**{"mobileApi.image.tag": "hotfix"})
    tags = {
        name: pods(objects)[name]["containers"][0]["image"].rpartition(":")[2]
        for name in ("mobile-api", "campaign-manager")
    }
    assert tags == {"mobile-api": "hotfix", "campaign-manager": "abc123"}


def test_scheduling_and_pull_secrets_apply_to_every_pod(render):
    """imagePullSecrets/nodeSelector получал только recommendation-api."""
    objects = render(
        **{
            "global.imagePullSecrets[0].name": "ghcr",
            "global.nodeSelector.pool": "apps",
            "demoDatastores.enabled": "true",
        }
    )
    for name, spec in pods(objects).items():
        assert spec["imagePullSecrets"] == [{"name": "ghcr"}], name
        assert spec["nodeSelector"] == {"pool": "apps"}, name
        assert spec["automountServiceAccountToken"] is False, name
        assert spec["enableServiceLinks"] is False, name


def test_passwords_survive_the_connection_urls(render):
    objects = render(**{"config.redisTls": "true"})
    data = objects["Secret", "secrets"]["stringData"]
    dsn = urlsplit(data["POSTGRES_DSN"])
    assert (dsn.scheme, dsn.hostname, dsn.path) == ("postgresql+asyncpg", "postgres", "/cashback")
    assert unquote(dsn.password) == PASSWORD
    redis = urlsplit(data["REDIS_URL"])
    assert (redis.scheme, unquote(redis.password)) == ("rediss", PASSWORD)
    airflow = urlsplit(
        objects["Secret", "airflow"]["stringData"]["AIRFLOW__DATABASE__SQL_ALCHEMY_CONN"]
    )
    assert unquote(airflow.password) == PASSWORD


def test_no_redis_password_means_no_credentials_in_the_url(render):
    data = render(**{"secrets.redisPassword": ""})["Secret", "secrets"]["stringData"]
    assert data["REDIS_URL"] == "redis://redis:6379/0"


@pytest.mark.parametrize(
    "key",
    ["secrets.postgresPassword", "secrets.airflowPostgresPassword", "secrets.airflowSecretKey"],
)
def test_connection_secrets_are_required(helm_template, key):
    proc = helm_template(**{key: "", "campaignManager.forwardedAllowIps": INGRESS_CIDR})
    assert proc.returncode != 0
    assert key in proc.stderr


def test_external_secrets_build_the_same_keys(render):
    """Оператор отдавал только пароли: сервисы оставались без POSTGRES_DSN."""
    inline = render(**MLFLOW)
    external = render(
        **{**MLFLOW, "externalSecrets.enabled": "true"},
        **dict.fromkeys(SECRETS, ""),
    )
    assert not [name for kind, name in external if kind == "Secret"]
    for name in ("secrets", "auth", "airflow", "mlflow"):
        spec = external["ExternalSecret", name]["spec"]
        template = spec["target"].get("template", {}).get("data")
        keys = set(template) if template else {item["secretKey"] for item in spec["data"]}
        assert keys == set(inline["Secret", name]["stringData"]), name
    template = external["ExternalSecret", "secrets"]["spec"]["target"]["template"]["data"]
    assert template["POSTGRES_DSN"] == (
        'postgresql+asyncpg://cashback:{{ .pg | urlquery | replace "+" "%20" }}'
        "@postgres:5432/cashback"
    )


def test_services_wait_for_the_schema_of_their_release(render):
    objects = render()
    job = objects["Job", "migrate-1"]
    assert "helm.sh/hook" not in job["metadata"].get("annotations", {})
    assert pod_spec(job)["containers"][0]["args"] == ["upgrade"]
    waiting = {
        name
        for name, spec in pods(objects).items()
        if any(c["name"] == "wait-for-schema" for c in spec.get("initContainers", []))
    }
    assert waiting == set(SCHEMA_READERS)

    without = render(**{"migrations.enabled": "false"})
    assert ("Job", "migrate-1") not in without
    assert not any(
        c["name"] == "wait-for-schema"
        for spec in pods(without).values()
        for c in spec.get("initContainers", [])
    )


def test_probe_outlasts_the_dependency_checks_of_the_service(render):
    """/health/ready ждёт каждую зависимость до 2 с, а проба по умолчанию — 1 с.

    Молчащий recommendation-api (пакеты отбрасываются, а не отклоняются)
    выводил из-под нагрузки и mobile-api, которому он не обязателен.
    """
    specs = pods(render())
    services = CHART.parents[1] / "services"
    for name in ("recommendation-api", "campaign-manager", "mobile-api"):
        health = services / name.replace("-", "_") / "app" / "api" / "health.py"
        checks = [float(t) for t in re.findall(r"timeout=([\d.]+)", health.read_text())]
        assert checks, name
        probe = specs[name]["containers"][0]["readinessProbe"]
        assert probe.get("timeoutSeconds", 1) > max(checks), name


def test_a_stopping_pod_still_answers(render):
    """Traefik узнаёт об уходящем поде с задержкой до 2 с и всё это время шлёт ему запросы."""
    objects = render()
    behind_a_service = {"campaign-manager", "mobile-api", "recommendation-api", "frontend"}
    for name in behind_a_service:
        (container,) = pods(objects)[name]["containers"]
        command = container["lifecycle"]["preStop"]["exec"]["command"]
        assert command[0] == "sleep" and 5 <= int(command[1]) <= 15, name
    # Под исчез вместе с узлом: соединение не ждут минуту, запрос уходит соседнему.
    for (kind, name), ingress in objects.items():
        if kind == "Ingress":
            timeout = ingress["metadata"]["annotations"][f"{NGINX}proxy-connect-timeout"]
            assert int(timeout) <= 5, name


def test_auth_keys_reach_only_their_readers(render):
    readers: dict[str, set[str]] = {}
    for name, spec in pods(render()).items():
        for container in containers(spec):
            for source in container.get("envFrom", []):
                assert source.get("secretRef", {}).get("name") != f"{FULL}-auth", name
            for env in container.get("env", []):
                ref = env.get("valueFrom", {}).get("secretKeyRef", {})
                if ref.get("name") == f"{FULL}-auth":
                    readers.setdefault(ref["key"], set()).add(name)
    assert readers == {
        "JWT_SECRET": {"campaign-manager"},
        "SERVICE_JWT_SECRET": {"campaign-manager", "recommendation-api", "mobile-api"},
        "MOBILE_JWT_SECRET": {"mobile-api"},
        "ADMIN_BOOTSTRAP_PASSWORD": {"migrate-1"},
    }


def test_airflow_has_its_own_metadata_db_and_secret(render):
    """Без метаданных в Postgres и `airflow db migrate` планировщик не стартовал."""
    specs = pods(render())
    for name in ("etl-scheduler", "etl-webserver"):
        for container in containers(specs[name]):
            refs = [src["secretRef"]["name"] for src in container["envFrom"] if "secretRef" in src]
            assert refs == [f"{FULL}-secrets", f"{FULL}-airflow"], name
            assert env_of(container)["AIRFLOW__CORE__EXECUTOR"] == "LocalExecutor"
    init = specs["etl-scheduler"]["initContainers"][0]
    assert "airflow db migrate" in init["args"][0]
    others = {name for name in specs if not name.startswith("etl-")}
    for name in others:
        assert f"{FULL}-airflow" not in yaml.safe_dump(specs[name]), name


# ---------------------------------------------------------------------------
# MLflow в релизе (mlflow.enabled)
# ---------------------------------------------------------------------------
MLFLOW = {
    "mlflow.enabled": "true",
    "mlflow.artifactsDestination": "s3://models/mlflow",
    "secrets.mlflowPostgresPassword": PASSWORD,
    "secrets.mlflowS3AccessKey": "access",
    "secrets.mlflowS3SecretKey": "secret",
}


def test_mlflow_runs_on_postgres_and_s3(render):
    objects = render(
        **MLFLOW,
        **{"mlflow.s3.endpointUrl": "https://s3.example", "config.postgresSslMode": "require"},
    )
    secret = objects["Secret", "mlflow"]["stringData"]
    uri = urlsplit(secret["MLFLOW_BACKEND_STORE_URI"])
    assert (uri.scheme, uri.hostname, uri.path) == ("postgresql+psycopg2", "postgres", "/mlflow")
    assert (uri.username, unquote(uri.password)) == ("mlflow", PASSWORD)

    server = containers(pods(objects)["mlflow"])[0]
    trainer = containers(pods(objects)["ml-training"])[0]
    assert server["image"] == trainer["image"]  # одна версия MLflow пишет и хранит модели
    assert server["envFrom"] == [{"secretRef": {"name": f"{FULL}-mlflow"}}]
    env = env_of(server)
    assert env["MLFLOW_ARTIFACTS_DESTINATION"] == "s3://models/mlflow"
    assert env["MLFLOW_S3_ENDPOINT_URL"] == "https://s3.example"
    assert env["PGSSLMODE"] == "require"
    # Незнакомый Host сервер отвергает, а поды зовут его по имени Service.
    assert f"{FULL}-mlflow:5000" in env["MLFLOW_SERVER_ALLOWED_HOSTS"].split(",")
    assert env["MLFLOW_SERVER_ENABLE_JOB_EXECUTION"] == "false"
    assert env["MLFLOW_DISABLE_TELEMETRY"] == "true"

    service = objects["Service", "mlflow"]["spec"]
    labels = objects["Deployment", "mlflow"]["spec"]["template"]["metadata"]["labels"]
    assert service["selector"].items() <= labels.items()
    address = f"http://{FULL}-mlflow:{service['ports'][0]['port']}"
    assert objects["ConfigMap", "config"]["data"]["MLFLOW_TRACKING_URI"] == address


def test_mlflow_keys_stay_with_the_server(render):
    """Обучение и выдача берут модели через сервер, ключи S3 им не нужны."""
    objects = render(**MLFLOW)
    readers = {name for name, spec in pods(objects).items() if f"{FULL}-mlflow" in str(spec)}
    assert readers == {"mlflow"}
    # Входа у MLflow нет, поэтому наружу он не выставлен.
    routed = [o for (kind, _), o in objects.items() if kind == "Ingress"]
    assert routed and f"{FULL}-mlflow" not in str(routed)


def test_your_own_mlflow_needs_nothing_from_the_chart(render):
    objects = render(**{"config.mlflowTrackingUri": "http://mlflow.example:5000"})
    assert not [name for _, name in objects if name == "mlflow"]
    config = objects["ConfigMap", "config"]["data"]
    assert config["MLFLOW_TRACKING_URI"] == "http://mlflow.example:5000"


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"mlflow.artifactsDestination": ""}, "mlflow.artifactsDestination is required"),
        ({"mlflow.artifactsDestination": "/models"}, "s3://<bucket>/<path>"),
        ({"secrets.mlflowPostgresPassword": ""}, "secrets.mlflowPostgresPassword is required"),
        ({"secrets.mlflowS3AccessKey": ""}, "secrets.mlflowS3AccessKey is required"),
        ({"secrets.mlflowS3SecretKey": ""}, "secrets.mlflowS3SecretKey is required"),
        ({"demoDatastores.enabled": "true"}, "two MLflow servers"),
    ],
)
def test_a_mistake_in_mlflow_stops_the_release(helm_template, values, message):
    proc = helm_template(**{"campaignManager.forwardedAllowIps": INGRESS_CIDR, **MLFLOW, **values})
    assert proc.returncode != 0
    assert message in proc.stderr


NGINX = "nginx.ingress.kubernetes.io/"


def route(objects: dict, path: str) -> tuple[str, str, str]:
    """(Ingress, сервис, путь для сервиса), как их выберет контроллер.

    И Traefik, и ingress-nginx пробуют пути всего хоста от длинного к короткому,
    каждый — как регулярное выражение от начала пути.
    """
    candidates = [
        (name, rule["path"], rule["backend"]["service"]["name"].removeprefix(f"{FULL}-"))
        for (kind, name), ingress in objects.items()
        if kind == "Ingress"
        for rule in ingress["spec"]["rules"][0]["http"]["paths"]
    ]
    for name, pattern, service in sorted(candidates, key=lambda c: len(c[1]), reverse=True):
        if match := re.match(pattern, path):
            target = objects["Ingress", name]["metadata"]["annotations"].get(
                f"{NGINX}rewrite-target"
            )
            seen = re.sub(r"\$(\d)", lambda g: match.group(int(g[1])), target) if target else path
            return name, service, seen
    raise AssertionError(f"нет маршрута для {path}")


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/", ("", "frontend", "/")),
        # Один Ingress с rewrite превращал /assets/*.js в index.html.
        ("/assets/index-1.js", ("", "frontend", "/assets/index-1.js")),
        ("/campaigns/new", ("", "frontend", "/campaigns/new")),
        ("/client/", ("", "frontend", "/client/")),
        ("/api/campaigns", ("api", "campaign-manager", "/")),
        ("/api/campaigns/auth/login", ("api", "campaign-manager", "/auth/login")),
        ("/api/mobile/v1/mobile/offers", ("api", "mobile-api", "/v1/mobile/offers")),
        # Попади поток событий в -api, его токен писался бы в access-лог.
        ("/api/campaigns/events/stream", ("events", "campaign-manager", "/events/stream")),
        # Префикс не срезан: такого маршрута у сервиса нет, ответ — 404.
        *(
            (f"/api/{prefix}/{closed}", ("closed", service, f"/api/{prefix}/{closed}"))
            for prefix, service in (("campaigns", "campaign-manager"), ("mobile", "mobile-api"))
            for closed in ("metrics", "docs", "redoc", "openapi.json")
        ),
        # recommendation_api снаружи нет: 404 отвечает nginx фронтенда.
        ("/api/recommendations/health/live", ("", "frontend", "/api/recommendations/health/live")),
    ],
)
def test_public_routes(render, path, expected):
    assert route(render(), path) == expected


def test_routes_work_in_traefik(render):
    """Регулярные выражения Traefik (Go) не знают (?!…): маршрут пропадал целиком."""
    objects = render()
    ingresses = {name: o for (kind, name), o in objects.items() if kind == "Ingress"}
    assert set(ingresses) == {"", "api", "closed", "events"}
    for name, ingress in ingresses.items():
        annotations = ingress["metadata"]["annotations"]
        # Без буфера Traefik не проверяет размер запроса.
        assert annotations[f"{NGINX}proxy-body-size"] == "8m", name
        assert annotations[f"{NGINX}proxy-request-buffering"] == "on", name
        for rule in ingress["spec"]["rules"][0]["http"]["paths"]:
            assert "(?" not in rule["path"], name
            assert (f"{NGINX}use-regex" in annotations) == ("(" in rule["path"]), name

    # Поток событий: длинный таймаут, без буфера и без токена в access-логе.
    events = ingresses["events"]["metadata"]["annotations"]
    assert int(events[f"{NGINX}proxy-read-timeout"]) >= 600
    assert events[f"{NGINX}proxy-buffering"] == "off"
    assert events[f"{NGINX}enable-access-log"] == "false"


def test_certificate_is_requested_once(render, helm_template):
    """Четыре Ingress делят один Secret: с аннотацией cert-manager спорили бы о нём."""
    assert not [kind for kind, _ in render() if kind == "Certificate"]
    objects = render(**{"ingress.tls.clusterIssuer": "letsencrypt"})
    certificates = [o for (kind, _), o in objects.items() if kind == "Certificate"]
    assert len(certificates) == 1
    spec = certificates[0]["spec"]
    assert spec["issuerRef"]["kind"] == "ClusterIssuer"
    assert spec["issuerRef"]["name"] == "letsencrypt"
    for (kind, name), ingress in objects.items():
        if kind == "Ingress":
            (tls,) = ingress["spec"]["tls"]
            assert (tls["secretName"], tls["hosts"]) == (spec["secretName"], spec["dnsNames"]), name
            assert not [a for a in ingress["metadata"]["annotations"] if "cert-manager" in a], name

    proc = helm_template(
        **{
            "campaignManager.forwardedAllowIps": INGRESS_CIDR,
            "ingress.tls.enabled": "false",
            "ingress.tls.clusterIssuer": "letsencrypt",
        }
    )
    assert proc.returncode != 0
    assert "ingress.tls.enabled" in proc.stderr


def test_traefik_settings_match_the_chart(render):
    settings = yaml.safe_load(
        (CHART.parents[1] / "infrastructure/traefik/values.yaml").read_text("utf-8")
    )
    objects = render()
    provider = settings["providers"]["kubernetesIngressNGINX"]
    assert provider["enabled"]
    assert not settings["providers"]["kubernetesIngress"]["enabled"]
    classes = {
        o["spec"]["ingressClassName"] for (kind, _), o in objects.items() if kind == "Ingress"
    }
    assert classes == {settings["ingressClass"]["name"]} == {provider["ingressClass"]}
    # Срок ответа Traefik отсчитывает и на простаивающем соединении: что съел
    # простой, того не хватит запросу, и клиент получит 504 на выполненный запрос.
    timeouts = [
        int(value)
        for (kind, _), o in objects.items()
        if kind == "Ingress"
        for name, value in o["metadata"].get("annotations", {}).items()
        if name.endswith("/proxy-read-timeout")
    ]
    assert timeouts and provider["upstreamKeepaliveTimeout"] * 4 <= min(timeouts)
    # Без этого у всех клиентов адрес узла, и троттлинг логина закрывает вход всем.
    assert settings["service"]["spec"]["externalTrafficPolicy"] == "Local"
    policies = yaml.safe_dump([o for (kind, _), o in objects.items() if kind == "NetworkPolicy"])
    assert "kubernetes.io/metadata.name: traefik\n" in policies


def test_frontend_proxies_to_the_services_of_the_release(render):
    """nginx ждал compose-имён campaign-manager/mobile-api и падал в CrashLoop."""
    objects = render()
    container = pods(objects)["frontend"]["containers"][0]
    for variable, name in (
        ("CAMPAIGN_API_UPSTREAM", "campaign-manager"),
        ("MOBILE_API_UPSTREAM", "mobile-api"),
    ):
        service = objects["Service", name]
        address = f"{service['metadata']['name']}:{service['spec']['ports'][0]['port']}"
        assert env_of(container)[variable] == address
    # Без сервиса nginx не нашёл бы имя и не запустился.
    alone = pods(render(**{"mobileApi.enabled": "false"}))["frontend"]["containers"][0]
    assert env_of(alone)["MOBILE_API_UPSTREAM"] == "127.0.0.1:1"


def test_autoscaled_deployments_do_not_reset_replicas(render):
    objects = render()
    scaled = {name for kind, name in objects if kind == "HorizontalPodAutoscaler"}
    assert scaled
    for name in scaled:
        assert "replicas" not in objects["Deployment", name]["spec"], name
    off = render(**{"mobileApi.hpa.enabled": "false"})
    assert off["Deployment", "mobile-api"]["spec"]["replicas"] >= 1


def test_network_policy_lets_pods_reach_managed_datastores(render):
    """namespaceSelector пускал только к подам: БД вне кластера была закрыта."""
    policies = [o for (kind, _), o in render().items() if kind == "NetworkPolicy"]
    rules = [rule for p in policies for rule in p["spec"].get("egress", [])]
    external = [r for r in rules if any("ipBlock" in peer for peer in r.get("to", []))]
    ports = {port["port"] for rule in external for port in rule["ports"]}
    assert {5432, 6379, 9092, 9093, 8123, 8443, 443} <= ports
    # Pushgateway рядом с Prometheus: Cilium не считает поды частью ipBlock.
    monitoring = {"kubernetes.io/metadata.name": "monitoring"}
    [pushgateway] = [
        r for r in rules if {"namespaceSelector": {"matchLabels": monitoring}} in r.get("to", [])
    ]
    assert pushgateway["ports"] == [{"protocol": "TCP", "port": 9091}]


def test_demo_datastores_replace_the_external_addresses(render):
    default = render()
    assert not [name for kind, name in default if kind == "StatefulSet"]
    demo = render(files=("values-demo.yaml",))
    stores = {name for kind, name in demo if kind == "StatefulSet"}
    assert stores == {"postgres", "redis", "kafka", "schema-registry", "clickhouse", "mlflow"}
    config = demo["ConfigMap", "config"]["data"]
    assert config["KAFKA_BOOTSTRAP_SERVERS"] == f"{FULL}-kafka:9092"
    assert config["CLICKHOUSE_HOST"] == f"{FULL}-clickhouse"
    dsn = urlsplit(demo["Secret", "secrets"]["stringData"]["POSTGRES_DSN"])
    assert dsn.hostname == f"{FULL}-postgres"
    for store in stores:
        assert ("Service", store) in demo
    # MLflow отвергает незнакомый Host — поды зовут его ровно по этому адресу.
    [server] = containers(demo["StatefulSet", "mlflow"]["spec"]["template"]["spec"])
    address = urlsplit(config["MLFLOW_TRACKING_URI"]).netloc
    assert address in env_of(server)["MLFLOW_SERVER_ALLOWED_HOSTS"].split(",")


def test_bundled_postgres_only(render):
    """Хранилища включаются по одному: остальные — по адресам из config.*."""
    objects = render(
        **{
            "demoDatastores.enabled": "true",
            **{
                f"demoDatastores.{store}.enabled": "false"
                for store in ("redis", "kafka", "schemaRegistry", "clickhouse", "mlflow")
            },
        }
    )
    assert [name for kind, name in objects if kind == "StatefulSet"] == ["postgres"]
    assert objects["ConfigMap", "config"]["data"]["KAFKA_BOOTSTRAP_SERVERS"] == "kafka:9092"


# ---------------------------------------------------------------------------
# Рабочая установка: values-prod.example.yaml (docs/DEPLOYMENT.md)
# ---------------------------------------------------------------------------
PROD_EXAMPLE = "values-prod.example.yaml"


def _values(name: str) -> dict:
    return yaml.safe_load((CHART / name).read_text(encoding="utf-8"))


def _unknown_keys(values: dict, known: dict, path: str = "") -> list[str]:
    unknown = []
    for key, value in values.items():
        if key not in known:
            unknown.append(f"{path}{key}")
        elif isinstance(value, dict):
            unknown += _unknown_keys(value, known[key], f"{path}{key}.")
    return unknown


def test_production_example_needs_only_an_image_tag(render):
    """Пример полон: с ним и тегом образа чарт рендерится, паролей в нём нет."""
    objects = render(
        files=(PROD_EXAMPLE,),
        defaults={"image.tag": "abc123"},
        **{"campaignManager.forwardedAllowIps": INGRESS_CIDR},
    )
    kinds = {kind for kind, _ in objects}
    assert "ExternalSecret" in kinds
    assert not kinds & {"Secret", "StatefulSet"}  # ни паролей в релизе, ни демо-баз
    egress = next(o for (kind, _), o in objects.items() if kind == "NetworkPolicy")["spec"][
        "egress"
    ]
    blocks = [
        to["ipBlock"]["cidr"] for rule in egress for to in rule.get("to", []) if "ipBlock" in to
    ]
    assert blocks and "0.0.0.0/0" not in blocks


def test_production_example_replaces_every_demo_address(render):
    """Забытый адрес — это «postgres» из values.yaml: такого имени в кластере нет."""
    config = render(files=(PROD_EXAMPLE,), defaults={"image.tag": "abc123"})["ConfigMap", "config"][
        "data"
    ]
    for key in (
        "CLICKHOUSE_HOST",
        "KAFKA_BOOTSTRAP_SERVERS",
        "SCHEMA_REGISTRY_URL",
        "PUSHGATEWAY_URL",
    ):
        assert all("bank.example" in part for part in config[key].split(",")), key
    example = _values(PROD_EXAMPLE)
    for key in ("postgresHost", "redisHost", "mobileJwtIssuer"):
        assert "bank.example" in example["config"][key]
    assert "bank.example" in example["mlflow"]["s3"]["endpointUrl"]
    assert "bank.example" in example["ingress"]["host"]


def test_sign_in_is_relaxed_only_in_the_demo(render):
    """Вход без кода и страница клиента без токена банка — только в demo-значениях."""
    installed = render()["ConfigMap", "config"]["data"]
    assert installed["LOGIN_CODE_REQUIRED"] == "true"
    assert installed["DEMO_LOGIN"] == "false"
    demo = _values("values-demo.yaml")["config"]
    assert demo["loginCodeRequired"] is False
    assert demo["demoLogin"] is True
    for example in (PROD_EXAMPLE, "values-yandex.yaml"):
        assert {"loginCodeRequired", "demoLogin"}.isdisjoint(_values(example)["config"])


def test_production_example_has_no_typos_and_no_secrets():
    """Helm молча принимает неизвестный ключ: опечатка вернула бы значение по умолчанию."""
    example = _values(PROD_EXAMPLE)
    assert _unknown_keys(example, _values("values.yaml")) == []
    assert "secrets" not in example


# ---------------------------------------------------------------------------
# Yandex Cloud: values-yandex.yaml и infrastructure/yandex (docs/YANDEX_CLOUD.md)
# ---------------------------------------------------------------------------
YANDEX = CHART.parents[1] / "infrastructure" / "yandex"
# То, что отдаёт `terraform output prod_values`; состав сверяет тест ниже.
YANDEX_ADDRESSES = {
    "image.repository": "owner/cashback",
    "config.postgresHost": "c-1.rw.mdb.yandexcloud.net",
    "config.redisHost": "c-2.rw.mdb.yandexcloud.net",
    "config.clickhouseHost": "rc1a-3.mdb.yandexcloud.net",
    "config.kafkaBootstrapServers": "rc1a-4.mdb.yandexcloud.net:9091",
    "config.schemaRegistryUrl": "https://rc1a-4.mdb.yandexcloud.net",
    "config.mobileJwtIssuer": "https://idp.bank.example",
    "mlflow.artifactsDestination": "s3://cashback-mlflow/models",
    "ingress.host": "cashback.bank.example",
    "campaignManager.forwardedAllowIps": INGRESS_CIDR,
    "networkPolicy.egress.cidrs": "{10.10.0.0/20}",
}


@pytest.fixture(scope="module")
def yandex(render):
    return render(
        files=("values-yandex.yaml",), defaults={"image.tag": "abc123", **YANDEX_ADDRESSES}
    )


def _yandex(name: str) -> str:
    return (YANDEX / name).read_text(encoding="utf-8")


def test_yandex_terraform_gives_the_chart_every_address(yandex):
    assert _unknown_keys(_values("values-yandex.yaml"), _values("values.yaml")) == []
    output = _yandex("outputs.tf").split('output "prod_values"')[1].split("\n}\n")[0]
    for key in YANDEX_ADDRESSES:
        assert re.search(rf"\b{key.rsplit('.', 1)[-1]}\b", output), key
    # Адрес из values.yaml («postgres», «kafka:9092») в этом кластере не существует.
    config = yandex["ConfigMap", "config"]["data"]
    demo = _values("values.yaml")["config"]
    for key, name in (
        ("CLICKHOUSE_HOST", "clickhouseHost"),
        ("KAFKA_BOOTSTRAP_SERVERS", "kafkaBootstrapServers"),
        ("SCHEMA_REGISTRY_URL", "schemaRegistryUrl"),
    ):
        assert config[key] != demo[name], key


def test_yandex_network_policy_opens_every_port_in_use(yandex):
    config = yandex["ConfigMap", "config"]["data"]
    dsn = yandex["ExternalSecret", "secrets"]["spec"]["target"]["template"]["data"]
    used = {
        int(re.search(r":(\d+)/", dsn["POSTGRES_DSN"].rsplit("@", 1)[1])[1]),
        int(re.search(r":(\d+)", dsn["REDIS_URL"].rsplit("@", 1)[1])[1]),
        int(config["CLICKHOUSE_HTTP_PORT"]),
        *(int(a.rsplit(":", 1)[1]) for a in config["KAFKA_BOOTSTRAP_SERVERS"].split(",")),
        443,
    }
    [rule] = [
        rule
        for (kind, _), o in yandex.items()
        if kind == "NetworkPolicy"
        for rule in o["spec"].get("egress", [])
        if any("ipBlock" in peer for peer in rule.get("to", []))
    ]
    assert {port["port"] for port in rule["ports"]} == used


def test_yandex_lockbox_has_every_secret_of_the_chart(yandex):
    """Забытый ключ — это под в CreateContainerConfigError уже на кластере."""
    declared = _yandex("secrets.tf")
    refs = {
        (item["remoteRef"]["key"], item["remoteRef"]["property"])
        for (kind, _), o in yandex.items()
        if kind == "ExternalSecret"
        for item in o["spec"]["data"]
    }
    assert ("cashback/schema-registry", "password") in refs
    for key, name in refs:
        block = re.search(rf'"{key}"\s*= \{{(.*?)\}}', declared, re.DOTALL)
        assert block and re.search(rf"\b{name}\s*=", block[1]), (key, name)


def test_yandex_topics_match_the_deployment_guide():
    guide = (CHART.parents[1] / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
    documented = {
        name: (int(partitions), int(retention))
        for name, partitions, retention in re.findall(r"^create (\S+) (\d+) (-?\d+)$", guide, re.M)
    }
    day = 24 * 60 * 60 * 1000
    declared = {
        name: (int(partitions), int(days) * day if days else -1)
        for name, partitions, days in re.findall(
            r'"([\w.]+)"\s*= \{ partitions = (\d+), retention = (?:(\d+) \* local\.days|-1) \}',
            _yandex("databases.tf"),
        )
    }
    assert len(documented) == 6
    assert declared == documented


# ---------------------------------------------------------------------------
# Резервные копии Postgres (docs/BACKUP.md)
# ---------------------------------------------------------------------------
def _job_pod(cronjob: dict) -> dict:
    return cronjob["spec"]["jobTemplate"]["spec"]["template"]


def test_backups_are_off_until_a_volume_is_given(render, helm_template):
    assert not [name for _, name in render() if "backup" in name or "restore" in name]
    refused = helm_template(
        **{"backup.enabled": "true", "campaignManager.forwardedAllowIps": INGRESS_CIDR}
    )
    assert refused.returncode != 0
    assert "backup.existingClaim is required" in refused.stderr


def test_backup_and_restore_jobs_share_the_script_and_the_volume(render):
    objects = render(files=(PROD_EXAMPLE,), defaults={"image.tag": "abc123"})
    script = objects["ConfigMap", "postgres-backup"]["data"]["postgres-backup.sh"]
    assert script == (CHART / "files" / "postgres-backup.sh").read_text(encoding="utf-8")

    for action in ("backup", "restore"):
        cronjob = objects["CronJob", f"postgres-{action}"]
        # Восстановление само не запускается никогда: это шаблон для Job'а.
        assert cronjob["spec"].get("suspend", False) is (action == "restore")
        pod = _job_pod(cronjob)
        # Без этой метки NetworkPolicy не даст выйти к базе.
        assert pod["metadata"]["labels"]["app.kubernetes.io/part-of"] == "cashback"
        [container] = pod["spec"]["containers"]
        assert container["command"][-1] == action
        env = {e["name"]: e for e in container["env"]}
        assert env["PGSSLMODE"]["value"] == "require"
        assert env["POSTGRES_DSN"]["valueFrom"]["secretKeyRef"]["key"] == "POSTGRES_DSN"
        volumes = {v["name"]: v for v in pod["spec"]["volumes"]}
        assert volumes["backups"]["persistentVolumeClaim"]["claimName"] == "cashback-backups"


# ---------------------------------------------------------------------------
# Шифрование соединений с хранилищами
# ---------------------------------------------------------------------------
CA = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----"
CA_FILE = "/etc/cashback/datastore-ca/ca.crt"
SECURE = {
    "config.kafkaSecurityProtocol": "SASL_SSL",
    "config.clickhouseSecure": "true",
    "config.clickhouseHttpPort": "8443",
    "config.redisTls": "true",
    "config.postgresSslMode": "verify-full",
    "config.datastoreCaCert": CA,
    "secrets.kafkaPassword": PASSWORD,
    "secrets.schemaRegistryUsername": "reader",
    "secrets.schemaRegistryPassword": PASSWORD,
}
BACKUP = {"backup.enabled": "true", "backup.existingClaim": "backups"}


def test_nothing_is_encrypted_until_asked(render):
    objects = render()
    config = objects["ConfigMap", "config"]["data"]
    assert (config["KAFKA_SECURITY_PROTOCOL"], config["CLICKHOUSE_SECURE"]) == (
        "PLAINTEXT",
        "false",
    )
    assert not {"TLS_CA_FILE", "PGSSLROOTCERT"} & set(config)
    assert ("ConfigMap", "datastore-ca") not in objects
    assert not [key for key in objects["Secret", "secrets"]["stringData"] if "KAFKA" in key]


def test_encrypted_connections_reach_the_services(render):
    objects = render(**SECURE)
    config = objects["ConfigMap", "config"]["data"]
    assert config["KAFKA_SECURITY_PROTOCOL"] == "SASL_SSL"
    assert config["KAFKA_SASL_MECHANISM"] == "SCRAM-SHA-512"
    assert (config["CLICKHOUSE_SECURE"], config["CLICKHOUSE_HTTP_PORT"]) == ("true", "8443")
    assert config["TLS_CA_FILE"] == config["PGSSLROOTCERT"] == CA_FILE
    secret = objects["Secret", "secrets"]["stringData"]
    assert (secret["KAFKA_USERNAME"], secret["KAFKA_PASSWORD"]) == ("cashback", PASSWORD)
    assert secret["SCHEMA_REGISTRY_USERNAME"] == "reader"
    assert secret["SCHEMA_REGISTRY_PASSWORD"] == PASSWORD
    assert urlsplit(secret["REDIS_URL"]).query == f"ssl_ca_certs={CA_FILE}"
    assert objects["ConfigMap", "datastore-ca"]["data"]["ca.crt"].strip() == CA


def test_the_ca_file_is_in_every_container_told_to_use_it(render):
    """Путь без файла — это под, который не запустится."""
    objects = render(**SECURE, **BACKUP, **MLFLOW)
    mounted = set()
    for name, spec in pods(objects).items():
        volumes = {v["name"]: v for v in spec.get("volumes", [])}
        for container in containers(spec):
            shared = any("configMapRef" in source for source in container.get("envFrom", []))
            if not shared and "PGSSLROOTCERT" not in env_of(container):
                continue
            mounts = {m["mountPath"]: m["name"] for m in container["volumeMounts"]}
            volume = volumes[mounts[CA_FILE.rpartition("/")[0]]]
            assert volume["configMap"]["name"] == f"{FULL}-datastore-ca", name
            mounted.add(name)
    assert mounted == {
        *SCHEMA_READERS,
        "etl-scheduler",
        "etl-webserver",
        "migrate-1",
        "ml-training",
        "mlflow",
        "postgres-backup",
        "postgres-restore",
    }


def test_require_does_not_start_verifying_postgres(render):
    """libpq с корневым сертификатом превращает require в verify-ca."""
    config = render(**{**SECURE, "config.postgresSslMode": "require"})["ConfigMap", "config"]
    assert "PGSSLROOTCERT" not in config["data"]


def test_external_secrets_ask_only_for_the_passwords_in_use(render):
    """Лишний ключ, которого нет в хранилище, оставил бы релиз без Secret'а."""

    def keys(**values) -> tuple[set[str], set[str]]:
        spec = render(**{"externalSecrets.enabled": "true"}, **values)["ExternalSecret", "secrets"]
        store = {item["remoteRef"]["key"] for item in spec["spec"]["data"]}
        return store, set(spec["spec"]["target"]["template"]["data"])

    plain, _ = keys()
    secure, template = keys(**SECURE)
    assert secure - plain == {"cashback/kafka", "cashback/schema-registry"}
    assert template == set(render(**SECURE)["Secret", "secrets"]["stringData"])


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"config.kafkaSecurityProtocol": "TLS"}, "is not PLAINTEXT, SSL, SASL_PLAINTEXT"),
        ({"config.kafkaSaslMechanism": "GSSAPI"}, "is not SCRAM-SHA-512, SCRAM-SHA-256 or PLAIN"),
        ({"config.clickhouseSecure": "true"}, "needs config.clickhouseHttpPort"),
        ({"config.kafkaSecurityProtocol": "SASL_SSL"}, "secrets.kafkaPassword is required"),
        ({"config.datastoreCaCert": "/etc/ca.crt"}, "is the PEM text itself, not a path"),
        (
            {
                "demoDatastores.enabled": "true",
                "config.kafkaSecurityProtocol": "SASL_SSL",
                "secrets.kafkaPassword": "x",
            },
            "needs demoDatastores.tlsSecret",
        ),
    ],
)
def test_a_mistake_in_encryption_stops_the_release(helm_template, values, message):
    proc = helm_template(**{"campaignManager.forwardedAllowIps": INGRESS_CIDR, **values})
    assert proc.returncode != 0
    assert message in proc.stderr


def test_demo_datastores_offer_encrypted_ports(render):
    demo = {"files": ("values-demo.yaml",), "demoDatastores.tlsSecret": "demo-tls"}
    waiting = render(**demo)  # порты уже есть, сервисы ходят по-старому
    assert waiting["ConfigMap", "config"]["data"]["KAFKA_BOOTSTRAP_SERVERS"].endswith(":9092")

    objects = render(**demo, **{**SECURE, "config.kafkaSaslMechanism": "PLAIN"})
    config = objects["ConfigMap", "config"]["data"]
    assert config["KAFKA_BOOTSTRAP_SERVERS"] == f"{FULL}-kafka:9095"
    for store, port in (("kafka", 9095), ("clickhouse", 8443)):
        ports = {p["port"] for p in objects["Service", store]["spec"]["ports"]}
        assert port in ports, store
    kafka = env_of(pods(objects)["kafka"]["containers"][0])
    assert "SECURE:SASL_SSL" in kafka["KAFKA_LISTENER_SECURITY_PROTOCOL_MAP"]
    # Реестр схем демо-стенда ходит в Kafka внутренним портом.
    registry = env_of(pods(objects)["schema-registry"]["containers"][0])
    assert registry["SCHEMA_REGISTRY_KAFKASTORE_BOOTSTRAP_SERVERS"].endswith("-kafka:9092")
