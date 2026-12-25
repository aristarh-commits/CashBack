# Модели MLflow.
resource "yandex_iam_service_account" "mlflow" {
  name = "cashback-mlflow"
}

resource "yandex_iam_service_account_static_access_key" "mlflow" {
  service_account_id = yandex_iam_service_account.mlflow.id
}

resource "yandex_storage_bucket" "mlflow" {
  bucket    = "cashback-mlflow-${var.folder_id}" # имя одно на всё облако
  folder_id = var.folder_id
}

resource "yandex_storage_bucket_iam_binding" "mlflow" {
  bucket  = yandex_storage_bucket.mlflow.bucket
  role    = "storage.editor"
  members = ["serviceAccount:${yandex_iam_service_account.mlflow.id}"]
}
