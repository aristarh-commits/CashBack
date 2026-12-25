output "ingress_ip" {
  description = "Адрес для A-записи домена"
  value       = yandex_vpc_address.ingress.external_ipv4_address[0].address
}

output "cluster_id" {
  value = yandex_kubernetes_cluster.cashback.id
}

output "prod_values" {
  description = "Адреса для чарта: terraform output -raw prod_values > prod-values.yaml"
  value = yamlencode({
    config = {
      postgresHost          = "c-${yandex_mdb_postgresql_cluster_v2.cashback.id}.rw.mdb.yandexcloud.net"
      redisHost             = "c-${yandex_mdb_redis_cluster_v2.cashback.id}.rw.mdb.yandexcloud.net"
      clickhouseHost        = yandex_mdb_clickhouse_cluster_v2.cashback.hosts["main"].fqdn
      kafkaBootstrapServers = join(",", [for host in local.brokers : "${host}:9091"])
      schemaRegistryUrl     = "https://${local.brokers[0]}"
      mobileJwtIssuer       = var.mobile_jwt_issuer
    }
    image           = { repository = var.image_repository }
    mlflow          = { artifactsDestination = "s3://${yandex_storage_bucket.mlflow.bucket}/models" }
    ingress         = { host = var.domain }
    campaignManager = { forwardedAllowIps = local.pods_cidr }
    networkPolicy   = { egress = { cidrs = values(local.subnets) } }
  })
}

output "secret_store_key" {
  description = "Ключ, с которым оператор секретов читает Lockbox"
  sensitive   = true
  value = jsonencode({
    id                 = yandex_iam_service_account_key.secrets.id
    service_account_id = yandex_iam_service_account.secrets.id
    created_at         = yandex_iam_service_account_key.secrets.created_at
    key_algorithm      = yandex_iam_service_account_key.secrets.key_algorithm
    public_key         = yandex_iam_service_account_key.secrets.public_key
    private_key        = yandex_iam_service_account_key.secrets.private_key
  })
}

locals {
  # Хосты метаданных (KRAFT) покупки не принимают.
  brokers = sort([for host in yandex_mdb_kafka_cluster.cashback.host : host.name if host.role == "KAFKA"])
}
