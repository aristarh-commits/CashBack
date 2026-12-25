locals {
  subnets = {
    "ru-central1-a" = "10.10.0.0/20"
    "ru-central1-b" = "10.10.16.0/20"
    "ru-central1-d" = "10.10.32.0/20"
  }
  zones        = keys(local.subnets)
  pods_cidr    = "10.112.0.0/16"
  service_cidr = "10.96.0.0/16"
}

resource "yandex_vpc_network" "cashback" {
  name = "cashback"
}

# У узлов и баз нет публичных адресов: наружу — через шлюз.
resource "yandex_vpc_gateway" "egress" {
  name = "cashback-egress"
  shared_egress_gateway {}
}

resource "yandex_vpc_route_table" "egress" {
  name       = "cashback-egress"
  network_id = yandex_vpc_network.cashback.id
  static_route {
    destination_prefix = "0.0.0.0/0"
    gateway_id         = yandex_vpc_gateway.egress.id
  }
}

resource "yandex_vpc_subnet" "cashback" {
  for_each       = local.subnets
  name           = "cashback-${each.key}"
  zone           = each.key
  network_id     = yandex_vpc_network.cashback.id
  v4_cidr_blocks = [each.value]
  route_table_id = yandex_vpc_route_table.egress.id
}

# Адрес системы: он не меняется, если балансировщик пересоздать.
resource "yandex_vpc_address" "ingress" {
  name                = "cashback-ingress"
  deletion_protection = true
  external_ipv4_address {
    zone_id = local.zones[0]
  }
}

# Object Storage изнутри сети: подам не нужен выход в интернет к S3.
resource "yandex_vpc_private_endpoint" "storage" {
  name       = "cashback-storage"
  network_id = yandex_vpc_network.cashback.id
  object_storage {}
  dns_options {
    private_dns_records_enabled = true
  }
  endpoint_address {
    subnet_id = yandex_vpc_subnet.cashback[local.zones[0]].id
  }
}
