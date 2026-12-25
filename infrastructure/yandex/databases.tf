# --- Postgres ---------------------------------------------------------
resource "yandex_mdb_postgresql_cluster_v2" "cashback" {
  name                = "cashback"
  environment         = "PRODUCTION"
  network_id          = yandex_vpc_network.cashback.id
  security_group_ids  = [yandex_vpc_security_group.databases.id]
  deletion_protection = true

  config {
    version = "16"
    resources {
      resource_preset_id = "s3-c2-m8"
      disk_type_id       = "network-ssd"
      disk_size          = 50
    }
    # Сервисы берут сессионные блокировки: другой режим их ломает.
    pooler_config = {
      pooling_mode = "SESSION"
    }
    postgresql_config = {
      max_connections = 400
    }
    # Восстановление на любой момент за этот срок.
    backup_retain_period_days = 14
  }

  hosts = {
    for zone in slice(local.zones, 0, 2) : zone => {
      zone      = zone
      subnet_id = yandex_vpc_subnet.cashback[zone].id
    }
  }
}

locals {
  # База = пользователь = владелец.
  postgres = {
    cashback = { connections = 300, extensions = ["uuid-ossp", "pgcrypto"] }
    airflow  = { connections = 30, extensions = [] }
    mlflow   = { connections = 30, extensions = [] }
  }
}

resource "yandex_mdb_postgresql_user" "cashback" {
  for_each   = local.postgres
  cluster_id = yandex_mdb_postgresql_cluster_v2.cashback.id
  name       = each.key
  password   = random_password.generated["postgres-${each.key}"].result
  conn_limit = each.value.connections
}

resource "yandex_mdb_postgresql_database" "cashback" {
  for_each   = local.postgres
  cluster_id = yandex_mdb_postgresql_cluster_v2.cashback.id
  name       = each.key
  owner      = yandex_mdb_postgresql_user.cashback[each.key].name
  dynamic "extension" {
    for_each = each.value.extensions
    content {
      name = extension.value
    }
  }
}

# --- Redis (Valkey) ---------------------------------------------------
resource "yandex_mdb_redis_cluster_v2" "cashback" {
  name                = "cashback"
  environment         = "PRODUCTION"
  network_id          = yandex_vpc_network.cashback.id
  security_group_ids  = [yandex_vpc_security_group.databases.id]
  deletion_protection = true
  tls_enabled         = true
  persistence_mode    = "ON"

  config = {
    version          = "7.2-valkey"
    password         = random_password.generated["redis"].result
    maxmemory_policy = "NOEVICTION" # вытесненный счётчик — лишний или потерянный кэшбэк
  }

  resources = {
    resource_preset_id = "hm3-c2-m8"
    disk_type_id       = "network-ssd"
    disk_size          = 16
  }

  hosts = {
    for zone in local.zones : zone => {
      zone      = zone
      subnet_id = yandex_vpc_subnet.cashback[zone].id
    }
  }
}

# --- ClickHouse -------------------------------------------------------
# Один узел: таблицы системы не реплицируются. Пока он лежит, стоят аналитика,
# признаки и обучение; покупки, начисления и предложения работают.
resource "yandex_mdb_clickhouse_cluster_v2" "cashback" {
  name                = "cashback"
  environment         = "PRODUCTION"
  network_id          = yandex_vpc_network.cashback.id
  security_group_ids  = [yandex_vpc_security_group.databases.id]
  version             = "26.3" # LTS
  deletion_protection = true

  clickhouse = {
    resources = {
      resource_preset_id = "s3-c2-m8"
      disk_type_id       = "network-ssd"
      disk_size          = 100
    }
  }

  hosts = {
    main = {
      type       = "CLICKHOUSE"
      shard_name = "shard1"
      zone       = local.zones[0]
      subnet_id  = yandex_vpc_subnet.cashback[local.zones[0]].id
    }
  }
  shards = {
    shard1 = {}
  }
}

resource "yandex_mdb_clickhouse_database" "cashback" {
  cluster_id = yandex_mdb_clickhouse_cluster_v2.cashback.id
  name       = "cashback"
}

resource "yandex_mdb_clickhouse_user" "cashback" {
  cluster_id = yandex_mdb_clickhouse_cluster_v2.cashback.id
  name       = "cashback"
  password   = random_password.generated["clickhouse"].result
  permission {
    database_name = yandex_mdb_clickhouse_database.cashback.name
  }
}

# --- Kafka ------------------------------------------------------------
resource "yandex_mdb_kafka_cluster" "cashback" {
  name                = "cashback"
  environment         = "PRODUCTION"
  network_id          = yandex_vpc_network.cashback.id
  security_group_ids  = [yandex_vpc_security_group.databases.id]
  subnet_ids          = [for s in yandex_vpc_subnet.cashback : s.id]
  deletion_protection = true

  config {
    version         = "4.2"
    brokers_count   = 1 # в каждой зоне
    zones           = local.zones
    schema_registry = true
    kafka {
      resources {
        resource_preset_id = "s3-c2-m8"
        disk_type_id       = "network-ssd"
        disk_size          = 100
      }
      kafka_config {
        auto_create_topics_enable = false
        sasl_enabled_mechanisms   = ["SASL_MECHANISM_SCRAM_SHA_512"]
      }
    }
    # Метаданные — на своих хостах: совмещать их с брокерами Kafka для рабочих
    # систем не рекомендует.
    kraft {
      zone_ids = local.zones
      resources {
        resource_preset_id = "s3-c2-m8"
        disk_type_id       = "network-ssd"
        disk_size          = 10
      }
    }
  }
}

locals {
  days = 24 * 60 * 60 * 1000
  topics = {
    "transactions.raw"         = { partitions = 8, retention = 14 * local.days }
    "transactions.refunds"     = { partitions = 3, retention = 14 * local.days }
    "transactions.accrual.dlq" = { partitions = 1, retention = -1 } # другой копии покупки может не быть
    "cashback.accrued"         = { partitions = 3, retention = 7 * local.days }
    "recommendations.created"  = { partitions = 3, retention = 7 * local.days }
    "offer.accepted"           = { partitions = 3, retention = 7 * local.days }
  }
}

resource "yandex_mdb_kafka_topic" "cashback" {
  for_each           = local.topics
  cluster_id         = yandex_mdb_kafka_cluster.cashback.id
  name               = each.key
  partitions         = each.value.partitions
  replication_factor = 3
  topic_config {
    min_insync_replicas = 2
    retention_ms        = each.value.retention
  }
}

# Сервисы системы.
resource "yandex_mdb_kafka_user" "cashback" {
  cluster_id = yandex_mdb_kafka_cluster.cashback.id
  name       = "cashback"
  password   = random_password.generated["kafka"].result
  dynamic "permission" {
    for_each = setproduct(keys(local.topics), ["ACCESS_ROLE_PRODUCER", "ACCESS_ROLE_CONSUMER"])
    content {
      topic_name = permission.value[0]
      role       = permission.value[1]
    }
  }
  depends_on = [yandex_mdb_kafka_topic.cashback]
}

# Система банка, которая присылает покупки и возвраты.
resource "yandex_mdb_kafka_user" "bank" {
  cluster_id = yandex_mdb_kafka_cluster.cashback.id
  name       = "bank"
  password   = random_password.generated["kafka-bank"].result
  dynamic "permission" {
    for_each = ["transactions.raw", "transactions.refunds"]
    content {
      topic_name = permission.value
      role       = "ACCESS_ROLE_PRODUCER"
    }
  }
  depends_on = [yandex_mdb_kafka_topic.cashback]
}
