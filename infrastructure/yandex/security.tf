# Кто к чему подключается. Без этих групп действует группа по умолчанию, а она
# пускает всех.

# Кластер и его узлы: правила из документации Managed Service for Kubernetes.
resource "yandex_vpc_security_group" "kubernetes" {
  name       = "cashback-kubernetes"
  network_id = yandex_vpc_network.cashback.id

  ingress {
    description       = "Проверки балансировщика"
    protocol          = "TCP"
    predefined_target = "loadbalancer_healthchecks"
    from_port         = 0
    to_port           = 65535
  }
  ingress {
    description       = "Мастер и узлы между собой"
    protocol          = "ANY"
    predefined_target = "self_security_group"
    from_port         = 0
    to_port           = 65535
  }
  ingress {
    description    = "Поды и сервисы"
    protocol       = "ANY"
    v4_cidr_blocks = concat(values(local.subnets), [local.pods_cidr, local.service_cidr])
    from_port      = 0
    to_port        = 65535
  }
  ingress {
    description    = "Проверки узлов"
    protocol       = "ICMP"
    v4_cidr_blocks = values(local.subnets)
  }
  ingress {
    description    = "Клиенты и сотрудники: балансировщик сохраняет их адреса"
    protocol       = "TCP"
    v4_cidr_blocks = ["0.0.0.0/0"]
    from_port      = 30000
    to_port        = 32767
  }
  egress {
    protocol       = "ANY"
    v4_cidr_blocks = ["0.0.0.0/0"]
    from_port      = 0
    to_port        = 65535
  }
}

# Управление кластером: kubectl и helm.
resource "yandex_vpc_security_group" "kubernetes_api" {
  name       = "cashback-kubernetes-api"
  network_id = yandex_vpc_network.cashback.id

  dynamic "ingress" {
    for_each = [443, 6443]
    content {
      protocol       = "TCP"
      v4_cidr_blocks = var.admin_cidrs
      port           = ingress.value
    }
  }
}

# Базы: только из кластера, с адресов узлов и подов.
resource "yandex_vpc_security_group" "databases" {
  name       = "cashback-databases"
  network_id = yandex_vpc_network.cashback.id

  dynamic "ingress" {
    for_each = {
      "Postgres"        = 6432
      "Valkey"          = 6380
      "ClickHouse"      = 8443
      "Kafka"           = 9091
      "Schema Registry" = 443
    }
    content {
      description    = ingress.key
      protocol       = "TCP"
      v4_cidr_blocks = concat(values(local.subnets), [local.pods_cidr])
      port           = ingress.value
    }
  }
  # Система банка, которая присылает покупки.
  dynamic "ingress" {
    for_each = length(var.bank_cidrs) > 0 ? [9091, 443] : []
    content {
      description    = "Покупки банка"
      protocol       = "TCP"
      v4_cidr_blocks = var.bank_cidrs
      port           = ingress.value
    }
  }
  ingress {
    description       = "Хосты баз между собой"
    protocol          = "ANY"
    predefined_target = "self_security_group"
    from_port         = 0
    to_port           = 65535
  }
  egress {
    protocol       = "ANY"
    v4_cidr_blocks = ["0.0.0.0/0"]
    from_port      = 0
    to_port        = 65535
  }
}
