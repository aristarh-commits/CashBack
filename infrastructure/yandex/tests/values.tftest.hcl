# terraform test: без облака и ключей. Настройки, которые Terraform отдаёт
# чарту, собираются из выдуманных адресов.
mock_provider "yandex" {
  mock_resource "yandex_mdb_postgresql_cluster_v2" {
    defaults = { id = "postgres-id" }
  }
  mock_resource "yandex_mdb_redis_cluster_v2" {
    defaults = { id = "redis-id" }
  }
  mock_resource "yandex_mdb_kafka_cluster" {
    defaults = {
      host = [
        { name = "rc1b-kafka", role = "KAFKA" },
        { name = "rc1a-kraft", role = "KRAFT" },
        { name = "rc1a-kafka", role = "KAFKA" },
      ]
    }
  }
}

variables {
  folder_id         = "folder"
  domain            = "cashback.bank.example"
  mobile_jwt_issuer = "https://idp.bank.example"
  image_repository  = "owner/cashback"
  admin_cidrs       = ["203.0.113.10/32"]
}

run "values" {
  assert {
    condition     = yamldecode(output.prod_values).config.postgresHost == "c-postgres-id.rw.mdb.yandexcloud.net"
    error_message = "адрес Postgres"
  }
  assert {
    condition     = yamldecode(output.prod_values).config.kafkaBootstrapServers == "rc1a-kafka:9091,rc1b-kafka:9091"
    error_message = "адреса Kafka"
  }
}
