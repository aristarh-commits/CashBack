# Рабочая установка в Yandex Cloud

Terraform из [`infrastructure/yandex`](../infrastructure/yandex) создаёт сеть, кластер Kubernetes,
управляемые базы, пароли и настройки для чарта. Дальше система ставится по
[`DEPLOYMENT.md`](DEPLOYMENT.md); здесь — только то, чем Yandex Cloud отличается.

> На настоящем облаке этот путь ещё никто не прошёл. Terraform проверен по схеме провайдера и на
> имитации облака, сервисы — на тех же версиях баз. Первую установку делайте без клиентов.

- [Что создаётся](#что-создаётся)
- [1. Подготовка](#1-подготовка)
- [2. Облако](#2-облако)
- [3. Кластер](#3-кластер)
- [4. Система](#4-система)
- [5. Клиенты и покупки](#5-клиенты-и-покупки)
- [Обслуживание](#обслуживание)
- [Персональные данные](#персональные-данные)

## Что создаётся

Всё это платное. Стоимость считает [калькулятор](https://yandex.cloud/ru/prices), вот состав для него:
регион Россия, платформа Intel Ice Lake, диски `network-ssd`. Это начальный размер.

| Сервис | Состав |
|---|---|
| Managed Kubernetes | мастер в трёх зонах; 3 узла по 4 vCPU и 16 ГБ, диски по 64 ГБ |
| PostgreSQL 16 | 2 хоста `s3-c2-m8` (2 vCPU, 8 ГБ), диски по 50 ГБ, копии за 14 дней |
| Valkey 7.2 | 3 хоста `hm3-c2-m8` (2 vCPU, 8 ГБ), диски по 16 ГБ |
| ClickHouse 26.3 | 1 хост `s3-c2-m8`, диск 100 ГБ |
| Kafka 4.2 | 3 брокера `s3-c2-m8` с дисками по 100 ГБ и 3 хоста метаданных KRaft `s3-c2-m8` с дисками по 10 ГБ |
| Сеть | балансировщик, статический адрес, NAT-шлюз, сервисное подключение к Object Storage |
| Остальное | корзина моделей, 13 секретов Lockbox, исходящий трафик |

Базам нужно 24 vCPU и 96 ГБ памяти, квот нового облака на это хватает. Проверьте квоту на сети: по
умолчанию их две, и одну обычно занимает сеть `default`.

**ClickHouse стоит на одном хосте:** таблицы системы не реплицируются. Пока он недоступен, стоят
аналитика, ночной ETL и обучение модели; предложения, покупки и начисления работают.

## 1. Подготовка

Нужны каталог в облаке с подключённой оплатой, роль `admin` на него и домен, а на своём компьютере —
[`yc`](https://yandex.cloud/ru/docs/cli/quickstart), Terraform 1.9+, `kubectl` и `helm` 3.13+.
Все команды выполняются из корня репозитория.

**Зеркало провайдеров.** Реестр Terraform из России может не открываться. Запишите в `~/.terraformrc`:

```hcl
provider_installation {
  network_mirror {
    url     = "https://terraform-mirror.yandexcloud.net/"
    include = ["registry.terraform.io/*/*"]
  }
  direct {
    exclude = ["registry.terraform.io/*/*"]
  }
}
```

**Состояние Terraform.** В нём лежат все пароли системы, поэтому оно хранится в закрытой корзине, а не
в файле на компьютере. Имя корзины одно на всё облако, например `cashback-tfstate-<каталог>`:

```bash
yc storage bucket create --name <корзина>
```

```bash
yc storage bucket update --name <корзина> --versioning versioning-enabled
```

```bash
yc iam service-account create --name cashback-terraform
```

```bash
yc resource-manager folder add-access-binding <каталог> --role storage.editor --service-account-id <id аккаунта>
```

```bash
yc iam access-key create --service-account-name cashback-terraform
```

Ключ из последней команды показывают один раз. Доступ к корзине дайте только тем, кому можно знать
пароли рабочих баз.

## 2. Облако

```bash
cp infrastructure/yandex/terraform.tfvars.example infrastructure/yandex/terraform.tfvars
```

| Настройка | Значение |
|---|---|
| `folder_id` | идентификатор каталога |
| `domain` | домен админки и мобильного API |
| `mobile_jwt_issuer` | кто выпускает токены клиентов (поле `iss`) |
| `image_repository` | откуда брать образы: `ghcr.io/<image_repository>/…` |
| `admin_cidrs` | адреса, с которых можно управлять кластером |
| `bank_cidrs` | сеть системы банка, которая присылает покупки; можно задать позже |

```bash
export AWS_ACCESS_KEY_ID=<key_id> AWS_SECRET_ACCESS_KEY=<secret>
```

```bash
export YC_TOKEN=$(yc iam create-token)
```

```bash
terraform -chdir=infrastructure/yandex init -backend-config="bucket=<корзина>"
```

```bash
terraform -chdir=infrastructure/yandex apply
```

Прочитайте план до подтверждения: с этого момента ресурсы платные. Состояние не блокируется, поэтому
не запускайте `apply` с двух компьютеров сразу.

**Настройки для чарта и сертификат баз:**

```bash
terraform -chdir=infrastructure/yandex output -raw prod_values > prod-values.yaml
```

```bash
curl -sSf https://storage.yandexcloud.net/cloud-certs/RootCA.pem https://storage.yandexcloud.net/cloud-certs/IntermediateCA.pem > yandex-ca.crt
```

**A-запись домена** заведите сразу, адрес уже известен:

```bash
terraform -chdir=infrastructure/yandex output -raw ingress_ip
```

## 3. Кластер

```bash
yc managed-kubernetes cluster get-credentials $(terraform -chdir=infrastructure/yandex output -raw cluster_id) --external
```

**Проверка:** `kubectl get nodes` показывает три узла `Ready`. Если ответа нет, вашего адреса нет в
`admin_cidrs`.

**Секреты.** Пароли уже лежат в Lockbox, в кластер их приносит External Secrets Operator:

```bash
terraform -chdir=infrastructure/yandex output -raw secret_store_key > secret-store-key.json
```

```bash
helm upgrade --install external-secrets oci://cr.yandex/yc-marketplace/yandex-cloud/external-secrets/charts/external-secrets --version 2.5.0-2 -n external-secrets --create-namespace --set-file auth.json=secret-store-key.json --wait
```

```bash
kubectl -n external-secrets create secret generic lockbox-key --from-file=key.json=secret-store-key.json
```

```bash
rm secret-store-key.json
```

```bash
kubectl apply -f - <<'EOF'
apiVersion: external-secrets.io/v1
kind: ClusterSecretStore
metadata: { name: cashback }
spec:
  provider:
    yandexlockbox:
      auth:
        authorizedKeySecretRef: { name: lockbox-key, key: key.json, namespace: external-secrets }
      fetching:
        byName: { folderID: <каталог> }
EOF
```

**Проверка:** `kubectl get clustersecretstore cashback` показывает `READY True`.

**Вход из интернета** — Traefik на заранее выделенном адресе:

```bash
helm upgrade --install traefik traefik --repo https://traefik.github.io/charts --version 43.4.0 --skip-crds -n traefik --create-namespace -f infrastructure/traefik/values.yaml --set service.spec.loadBalancerIP=$(terraform -chdir=infrastructure/yandex output -raw ingress_ip)
```

**Сертификат HTTPS** — как в [шаге 4](DEPLOYMENT.md#4-установка): cert-manager и `ClusterIssuer` с
именем `letsencrypt`, сначала проверочный центр, потом рабочий.

**Мониторинг** — как в [шаге 5](DEPLOYMENT.md#5-мониторинг), в namespace `monitoring`. Туда же —
Pushgateway, ему пишет обучение модели:

```bash
helm upgrade --install pushgateway prometheus-pushgateway --repo https://prometheus-community.github.io/helm-charts -n monitoring --create-namespace --set fullnameOverride=pushgateway
```

Состояние самих баз — место на диске, нагрузку, отставание реплик — показывает Yandex Monitoring.
Заведите там алерты хотя бы на заполнение дисков: наши алерты его не видят.

## 4. Система

```bash
kubectl create namespace cashback
```

```bash
helm upgrade --install cashback helm/cashback -n cashback -f helm/cashback/values-yandex.yaml -f prod-values.yaml --set-file config.datastoreCaCert=yandex-ca.crt --set image.tag=<sha> --wait --timeout 15m
```

Те же файлы нужны при каждом обновлении. В `prod-values.yaml` паролей нет.

Пароль первого администратора, `admin@bank.ru`:

```bash
yc lockbox payload get cashback/admin-bootstrap
```

При первом входе понадобится телефон с приложением-аутентификатором. Проверки после установки — в
[шаге 4](DEPLOYMENT.md#4-установка).

## 5. Клиенты и покупки

**Клиенты.** Postgres из интернета не виден, поэтому файл загружают через временный под:

```bash
kubectl -n default run psql --image=postgres:16 --restart=Never --command -- sleep 3600
```

```bash
kubectl -n default cp scripts/load_customers.sql psql:/tmp/load.sql
```

```bash
kubectl -n default cp customers.csv psql:/tmp/customers.csv
```

```bash
kubectl -n default exec -it psql -- sh -c 'psql "host=<postgresHost из prod-values.yaml> port=6432 dbname=cashback user=cashback sslmode=require" -f /tmp/load.sql < /tmp/customers.csv'
```

```bash
kubectl -n default delete pod psql
```

Пароль — в секрете `cashback/postgres`. Последнюю команду не пропускайте: в поде лежит список клиентов.

**Покупки.** Kafka открыта только внутри сети облака. Систему банка подключают к ней через VPN или
Cloud Interconnect, её сеть указывают в `bank_cidrs` и повторяют `apply`. Банку передайте:

- адреса `kafkaBootstrapServers` и `schemaRegistryUrl` из `prod-values.yaml` и файл `yandex-ca.crt`;
- пользователя `bank` с паролем из секрета `cashback/kafka-bank`, протокол `SASL_SSL` и механизм
  `SCRAM-SHA-512`. Он может только писать покупки и возвраты и с тем же паролем регистрирует их схемы;
- ключ `cashback/mobile-jwt` — тому сервису, который подписывает токены клиентов.

Формат событий и токена — в [шагах 7 и 8](DEPLOYMENT.md#7-первая-кампания-и-мобильное-приложение).

## Обслуживание

- **Окна обслуживания.** По умолчанию облако обновляет базы и кластер в любое время. Задайте окна в
  настройках каждого кластера: ночью, но не около 02:00 UTC, когда работает ETL.
- **Версии.** Kubernetes 1.35 и Kafka 4.2 поддерживаются до четвёртого квартала 2027 года. Версии
  меняются в Terraform, Kubernetes обновляют по одной минорной за раз.
- **Восстановление Postgres** — на любой момент за 14 дней. Оно создаёт новый кластер: поменяйте
  `postgresHost`, дальше — [`BACKUP.md`](BACKUP.md#восстановление).
- **Защита от удаления** включена у баз, секретов и адреса. `terraform destroy` остановится на них,
  пока её не снимут.
- **Новый пароль:** `terraform apply -replace='random_password.generated["kafka"]'`. Секрет в кластере
  обновится в течение часа, после этого перезапустите поды: сами они его не перечитывают.

## Персональные данные

Имён и телефонов в системе нет, но есть номера клиентов и их покупки.
[Облако пишет](https://yandex.cloud/ru/docs/security/conform), что его меры защиты соответствуют
первому уровню защищённости по постановлению № 1119 и приказу ФСТЭК № 21, а оператором персональных
данных остаётся клиент облака: он поручает Яндексу их обработку. Достаточно ли этого, решают юристы и
служба безопасности банка — до загрузки клиентов.
