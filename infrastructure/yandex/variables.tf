variable "folder_id" {
  description = "Каталог Yandex Cloud, в котором создаётся всё ниже"
  type        = string
}

variable "domain" {
  description = "Домен системы, например cashback.bank.ru"
  type        = string
}

variable "mobile_jwt_issuer" {
  description = "Кто выпускает токены клиентов мобильного приложения (клейм iss)"
  type        = string
}

variable "image_repository" {
  description = "Где CI публикует образы: ghcr.io/<owner>/<repo>, строчными буквами"
  type        = string
}

variable "admin_cidrs" {
  description = "Откуда управляют кластером (kubectl, helm): адреса администраторов, например [\"203.0.113.10/32\"]"
  type        = list(string)
}

variable "bank_cidrs" {
  description = "Сеть системы банка, которая присылает покупки в Kafka; пусто — ещё не подключена"
  type        = list(string)
  default     = []
}

variable "kubernetes_version" {
  description = "Версия из канала STABLE; у каждой есть срок поддержки"
  type        = string
  default     = "1.35"
}

variable "node_count" {
  description = "Узлы Kubernetes, 4 ядра и 16 ГБ каждый: три — на старте, пять — на полную нагрузку"
  type        = number
  default     = 3
}
