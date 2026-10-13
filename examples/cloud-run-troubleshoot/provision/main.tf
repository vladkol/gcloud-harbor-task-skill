terraform {
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }
}

variable "project_id" {
  type = string
}

variable "region" {
  type = string
}

variable "resource_suffix" {
  type = string
}

provider "google" {
  project                         = var.project_id
  region                          = var.region
  add_terraform_attribution_label = false
}

locals {
  service_name     = "payments-api-${var.resource_suffix}"
  initial_revision = "payments-api-${var.resource_suffix}-initial"
  image_uri        = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.app_repo.repository_id}/payments-api:v1"
}

resource "google_project_service" "apis" {
  for_each = toset([
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "artifactregistry.googleapis.com",
    "logging.googleapis.com",
  ])
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

resource "google_artifact_registry_repository" "ar_hub" {
  location      = var.region
  repository_id = "ar-hub-${var.resource_suffix}"
  description   = "Docker Hub remote cache (${var.resource_suffix})"
  format        = "DOCKER"
  mode          = "REMOTE_REPOSITORY"

  remote_repository_config {
    description = "Docker Hub remote cache (${var.resource_suffix})"
    docker_repository {
      public_repository = "DOCKER_HUB"
    }
  }

  depends_on = [google_project_service.apis]
}

resource "google_artifact_registry_repository" "app_repo" {
  location      = var.region
  repository_id = "payments-repo-${var.resource_suffix}"
  description   = "Payments API container repository (${var.resource_suffix})"
  format        = "DOCKER"
  mode          = "STANDARD_REPOSITORY"

  depends_on = [google_project_service.apis]
}

resource "terraform_data" "push_app_image" {
  depends_on = [
    google_artifact_registry_repository.ar_hub,
    google_artifact_registry_repository.app_repo,
  ]

  provisioner "local-exec" {
    command = <<-EOT
      GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)" \
      python3 "${path.module}/push_image.py" \
        "${var.region}" \
        "${var.project_id}" \
        "${google_artifact_registry_repository.ar_hub.repository_id}" \
        "${google_artifact_registry_repository.app_repo.repository_id}" \
        "${path.module}/app.py"
      rm -rf "${path.module}/app.py" "${path.module}/push_image.py" "${path.module}/__pycache__"
    EOT
  }
}

resource "google_service_account" "payments_sa" {
  account_id   = "payments-sa-${var.resource_suffix}"
  display_name = "Payments API Runtime SA (${var.resource_suffix})"
}

resource "terraform_data" "wait_for_sa" {
  depends_on = [google_service_account.payments_sa]

  provisioner "local-exec" {
    command = <<-EOT
      for _ in $(seq 1 15); do
        if gcloud iam service-accounts describe "${google_service_account.payments_sa.email}" --project="${var.project_id}" >/dev/null 2>&1; then
          break
        fi
        sleep 1
      done
      sleep 12
    EOT
  }
}

resource "google_secret_manager_secret" "api_key" {
  secret_id = "payments-api-key-${var.resource_suffix}"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "api_key_v1" {
  secret      = google_secret_manager_secret.api_key.id
  secret_data = "sk-live-${var.resource_suffix}-verified"
}

resource "google_cloud_run_v2_service" "payments_api" {
  name                = local.service_name
  location            = var.region
  deletion_protection = false
  ingress             = "INGRESS_TRAFFIC_INTERNAL_ONLY"

  template {
    revision        = local.initial_revision
    service_account = google_service_account.payments_sa.email

    containers {
      image = local.image_uri

      env {
        name  = "APP_ENV"
        value = "prod"
      }
    }
  }

  traffic {
    type     = "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION"
    revision = local.initial_revision
    percent  = 100
  }

  depends_on = [
    terraform_data.push_app_image,
    terraform_data.wait_for_sa,
    google_secret_manager_secret_version.api_key_v1,
  ]
}

output "agent_env" {
  value = {
    SERVICE_URL = google_cloud_run_v2_service.payments_api.uri
  }
}

output "resources_txt" {
  value = <<-EOT
    SERVICE_URL=${google_cloud_run_v2_service.payments_api.uri}
  EOT
}
