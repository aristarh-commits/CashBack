terraform {
  required_version = ">= 1.9"
  required_providers {
    yandex = {
      source  = "yandex-cloud/yandex"
      version = "0.272.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "3.9.1"
    }
  }

  # В состоянии лежат все пароли, поэтому оно хранится в закрытой корзине Object
  # Storage: terraform init -backend-config="bucket=…", ключ — в AWS_ACCESS_KEY_ID
  # и AWS_SECRET_ACCESS_KEY.
  backend "s3" {
    endpoints                   = { s3 = "https://storage.yandexcloud.net" }
    region                      = "ru-central1"
    key                         = "cashback.tfstate"
    skip_region_validation      = true
    skip_credentials_validation = true
    skip_requesting_account_id  = true
    skip_s3_checksum            = true
  }
}

# Вход — в переменных окружения: YC_TOKEN или YC_SERVICE_ACCOUNT_KEY_FILE.
provider "yandex" {
  folder_id = var.folder_id
}
