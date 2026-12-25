# Без знаков препинания: не все базы принимают любые, а 40 букв и цифр хватает.
resource "random_password" "generated" {
  for_each = toset([
    "postgres-cashback", "postgres-airflow", "postgres-mlflow", "redis", "clickhouse", "kafka", "kafka-bank",
    "jwt", "service-jwt", "mobile-jwt", "admin-bootstrap", "airflow-key", "airflow-admin",
  ])
  length  = 40
  special = false
}

locals {
  generated = { for name, password in random_password.generated : name => password.result }
  # Имена и ключи, которые читает чарт: helm/cashback/README.md, Secrets.
  secrets = {
    "cashback/postgres"        = { password = local.generated["postgres-cashback"] }
    "cashback/redis"           = { password = local.generated["redis"] }
    "cashback/clickhouse"      = { password = local.generated["clickhouse"] }
    "cashback/kafka"           = { password = local.generated["kafka"] }
    "cashback/schema-registry" = { password = local.generated["kafka"] }
    "cashback/kafka-bank"      = { password = local.generated["kafka-bank"] } # для системы банка
    "cashback/fcm"             = { token = "unused" }                         # пушей пока нет
    "cashback/jwt"             = { secret = local.generated["jwt"] }
    "cashback/service-jwt"     = { secret = local.generated["service-jwt"] }
    "cashback/mobile-jwt"      = { secret = local.generated["mobile-jwt"] }
    "cashback/admin-bootstrap" = { password = local.generated["admin-bootstrap"] }
    "cashback/airflow" = {
      db_password    = local.generated["postgres-airflow"]
      secret_key     = local.generated["airflow-key"]
      admin_password = local.generated["airflow-admin"]
    }
    "cashback/mlflow" = {
      db_password   = local.generated["postgres-mlflow"]
      s3_access_key = yandex_iam_service_account_static_access_key.mlflow.access_key
      s3_secret_key = yandex_iam_service_account_static_access_key.mlflow.secret_key
    }
  }
}

resource "yandex_lockbox_secret" "cashback" {
  for_each            = local.secrets
  name                = each.key
  deletion_protection = true
}

resource "yandex_lockbox_secret_version" "cashback" {
  for_each  = local.secrets
  secret_id = yandex_lockbox_secret.cashback[each.key].id
  dynamic "entries" {
    for_each = each.value
    content {
      key        = entries.key
      text_value = entries.value
    }
  }
}

# Оператор секретов в кластере читает только эти секреты.
resource "yandex_iam_service_account" "secrets" {
  name = "cashback-secrets"
}

resource "yandex_lockbox_secret_iam_member" "secrets" {
  for_each  = yandex_lockbox_secret.cashback
  secret_id = each.value.id
  role      = "lockbox.payloadViewer"
  member    = "serviceAccount:${yandex_iam_service_account.secrets.id}"
}

resource "yandex_iam_service_account_key" "secrets" {
  service_account_id = yandex_iam_service_account.secrets.id
}
