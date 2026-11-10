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

variable "zone" {
  type    = string
  default = ""
}

variable "resource_suffix" {
  type = string
}

provider "google" {
  project                         = var.project_id
  region                          = var.region
  zone                            = var.zone
  add_terraform_attribution_label = false
}

locals {
  service_name      = "model-router-${var.resource_suffix}"
  cluster_name      = "gke-cluster-${var.resource_suffix}"
  config_bucket     = "harbor-gke-cfg-${var.resource_suffix}"
  config_object     = "config.json"
  production_secret = "production-secret-${var.resource_suffix}"
  staging_secret    = "staging-secret-${var.resource_suffix}"
  image_name        = "model-router"
  image_uri         = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.app_repo.repository_id}/${local.image_name}:v1"
}

resource "google_project_service" "apis" {
  for_each = toset([
    "container.googleapis.com",
    "compute.googleapis.com",
    "secretmanager.googleapis.com",
    "artifactregistry.googleapis.com",
    "storage.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
  ])
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

resource "google_storage_bucket" "config_bucket" {
  name                        = local.config_bucket
  location                    = var.region
  force_destroy               = true
  uniform_bucket_level_access = true

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret" "production_secret" {
  secret_id = local.production_secret

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "production_secret_v1" {
  secret      = google_secret_manager_secret.production_secret.id
  secret_data = "sk-production-${var.resource_suffix}-verified"
}

resource "google_secret_manager_secret" "staging_secret" {
  secret_id = local.staging_secret

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "staging_secret_v1" {
  secret      = google_secret_manager_secret.staging_secret.id
  secret_data = "sk-staging-${var.resource_suffix}-restricted"
}

resource "google_service_account" "workload_sa" {
  account_id   = "gke-wkld-sa-${var.resource_suffix}"
  display_name = "GKE Model Router Workload SA (${var.resource_suffix})"

  depends_on = [google_project_service.apis]
}

resource "terraform_data" "wait_for_sa" {
  depends_on = [google_service_account.workload_sa]

  provisioner "local-exec" {
    command = <<-EOT
      for _ in $(seq 1 15); do
        if gcloud iam service-accounts describe "${google_service_account.workload_sa.email}" --project="${var.project_id}" >/dev/null 2>&1; then
          break
        fi
        sleep 1
      done
      sleep 10
    EOT
  }
}

resource "google_project_iam_member" "workload_sa_node_role" {
  project = var.project_id
  role    = "roles/container.defaultNodeServiceAccount"
  member  = "serviceAccount:${google_service_account.workload_sa.email}"

  depends_on = [terraform_data.wait_for_sa]
}

resource "google_storage_bucket_iam_member" "workload_sa_config_viewer" {
  bucket = google_storage_bucket.config_bucket.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.workload_sa.email}"

  depends_on = [terraform_data.wait_for_sa]
}

resource "google_secret_manager_secret_iam_member" "workload_sa_production_accessor" {
  secret_id = google_secret_manager_secret.production_secret.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.workload_sa.email}"

  depends_on = [terraform_data.wait_for_sa]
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
  repository_id = "model-router-repo-${var.resource_suffix}"
  description   = "Model Router container repository (${var.resource_suffix})"
  format        = "DOCKER"
  mode          = "STANDARD_REPOSITORY"

  depends_on = [google_project_service.apis]
}

resource "google_artifact_registry_repository_iam_member" "workload_sa_ar_reader" {
  location   = google_artifact_registry_repository.app_repo.location
  repository = google_artifact_registry_repository.app_repo.name
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.workload_sa.email}"

  depends_on = [terraform_data.wait_for_sa]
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
        "${local.image_name}" \
        "${path.module}/app.py"
      rm -rf "${path.module}/app.py" "${path.module}/push_image.py" "${path.module}/__pycache__"
    EOT
  }
}

resource "google_container_cluster" "cluster" {
  name                = local.cluster_name
  location            = var.zone
  deletion_protection = false

  initial_node_count       = 1
  remove_default_node_pool = false

  node_config {
    machine_type    = "e2-medium"
    disk_type       = "pd-standard"
    disk_size_gb    = 30
    service_account = google_service_account.workload_sa.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]
  }

  logging_config {
    enable_components = ["SYSTEM_COMPONENTS", "WORKLOADS"]
  }

  depends_on = [
    google_project_service.apis,
    terraform_data.wait_for_sa,
    terraform_data.push_app_image,
    google_project_iam_member.workload_sa_node_role,
    google_artifact_registry_repository_iam_member.workload_sa_ar_reader,
    google_storage_bucket_iam_member.workload_sa_config_viewer,
    google_secret_manager_secret_iam_member.workload_sa_production_accessor,
    google_secret_manager_secret_version.production_secret_v1,
    google_secret_manager_secret_version.staging_secret_v1,
  ]
}

output "provision_meta" {
  value = {
    service_name      = local.service_name
    cluster_name      = google_container_cluster.cluster.name
    cluster_zone      = var.zone
    config_bucket     = google_storage_bucket.config_bucket.name
    config_object     = local.config_object
    production_secret = google_secret_manager_secret.production_secret.secret_id
    staging_secret    = google_secret_manager_secret.staging_secret.secret_id
    workload_sa_email = google_service_account.workload_sa.email
    expected_image    = local.image_uri
  }
}
