resource "yandex_iam_service_account" "cluster" {
  name = "cashback-cluster"
}

resource "yandex_iam_service_account" "nodes" {
  name = "cashback-nodes"
}

resource "yandex_resourcemanager_folder_iam_member" "cluster" {
  for_each  = toset(["k8s.clusters.agent", "k8s.tunnelClusters.agent", "vpc.publicAdmin", "load-balancer.admin"])
  folder_id = var.folder_id
  role      = each.key
  member    = "serviceAccount:${yandex_iam_service_account.cluster.id}"
}

resource "yandex_kubernetes_cluster" "cashback" {
  name                    = "cashback"
  network_id              = yandex_vpc_network.cashback.id
  cluster_ipv4_ranges     = [local.pods_cidr]
  service_ipv4_range      = local.service_cidr
  service_account_id      = yandex_iam_service_account.cluster.id
  node_service_account_id = yandex_iam_service_account.nodes.id
  release_channel         = "STABLE"

  # Cilium применяет NetworkPolicy чарта.
  network_implementation {
    cilium {}
  }

  master {
    version            = var.kubernetes_version
    public_ip          = true
    security_group_ids = [yandex_vpc_security_group.kubernetes.id, yandex_vpc_security_group.kubernetes_api.id]
    regional {
      region = "ru-central1"
      dynamic "location" {
        for_each = yandex_vpc_subnet.cashback
        content {
          zone      = location.value.zone
          subnet_id = location.value.id
        }
      }
    }
  }

  depends_on = [yandex_resourcemanager_folder_iam_member.cluster]
}

resource "yandex_kubernetes_node_group" "cashback" {
  name       = "cashback"
  cluster_id = yandex_kubernetes_cluster.cashback.id
  version    = var.kubernetes_version

  instance_template {
    platform_id = "standard-v3"
    resources {
      cores  = 4
      memory = 16
    }
    boot_disk {
      type = "network-ssd"
      size = 64
    }
    network_interface {
      nat                = false
      subnet_ids         = [for s in yandex_vpc_subnet.cashback : s.id]
      security_group_ids = [yandex_vpc_security_group.kubernetes.id]
    }
  }

  scale_policy {
    fixed_scale {
      size = var.node_count
    }
  }

  allocation_policy {
    dynamic "location" {
      for_each = local.zones
      content {
        zone = location.value
      }
    }
  }
}
