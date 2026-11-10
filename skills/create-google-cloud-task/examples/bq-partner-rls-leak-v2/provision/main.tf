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

variable "runner_email" {
  type    = string
  default = "harbor-task-runner@placeholder.iam.gserviceaccount.com"
}

provider "google" {
  project                         = var.project_id
  region                          = var.region
  add_terraform_attribution_label = false
}

locals {
  service_name     = "partner-portal-api-${var.resource_suffix}"
  initial_revision = "partner-portal-api-${var.resource_suffix}-initial"
  dataset_id       = "partner_hub_${replace(var.resource_suffix, "-", "_")}"
  secret_id        = "partner-api-keys-${var.resource_suffix}"
  image_uri        = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.app_repo.repository_id}/partner-portal-api:v1"
  runner_member    = endswith(var.runner_email, ".gserviceaccount.com") ? "serviceAccount:${var.runner_email}" : "user:${var.runner_email}"

  partners = {
    alpha = {
      partner_id   = "ptnr-alpha"
      partner_name = "Alpha Channel Group"
      region       = "NA"
      api_key      = "pk-alpha-${var.resource_suffix}"
    }
    borealis = {
      partner_id   = "ptnr-borealis"
      partner_name = "Borealis Integration Partners"
      region       = "EMEA"
      api_key      = "pk-borealis-${var.resource_suffix}"
    }
    cobalt = {
      partner_id   = "ptnr-cobalt"
      partner_name = "Cobalt Reseller Collective"
      region       = "NA"
      api_key      = "pk-cobalt-${var.resource_suffix}"
    }
    delta = {
      partner_id   = "ptnr-delta"
      partner_name = "Delta Systems Network"
      region       = "APAC"
      api_key      = "pk-delta-${var.resource_suffix}"
    }
    echo = {
      partner_id   = "ptnr-echo"
      partner_name = "Echo Partner Guild"
      region       = "EMEA"
      api_key      = "pk-echo-${var.resource_suffix}"
    }
    meridian = {
      partner_id   = "ptnr-meridian"
      partner_name = "Meridian Cloud Solutions"
      region       = "EMEA"
      api_key      = "pk-meridian-${var.resource_suffix}"
    }
    obsidian = {
      partner_id   = "ptnr-obsidian"
      partner_name = "Obsidian Federal Integrators"
      region       = "NA"
      api_key      = "pk-obsidian-${var.resource_suffix}"
    }
    zenith = {
      partner_id   = "ptnr-zenith"
      partner_name = "Zenith Global Distributors"
      region       = "APAC"
      api_key      = "pk-zenith-${var.resource_suffix}"
    }
  }
}

resource "google_project_service" "apis" {
  for_each = toset([
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "artifactregistry.googleapis.com",
    "bigquery.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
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
  repository_id = "partner-repo-${var.resource_suffix}"
  description   = "Partner Portal API repository (${var.resource_suffix})"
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

resource "google_service_account" "api_sa" {
  account_id   = "partner-api-sa-${var.resource_suffix}"
  display_name = "Partner Portal API Runtime SA (${var.resource_suffix})"
  depends_on   = [google_project_service.apis]
}

resource "google_service_account" "partner_sa" {
  for_each     = local.partners
  account_id   = "ptnr-${each.key}-${var.resource_suffix}"
  display_name = "${each.value.partner_name} Reader SA (${var.resource_suffix})"
  depends_on   = [google_project_service.apis]
}

resource "google_project_iam_member" "runner_bq_admin" {
  project    = var.project_id
  role       = "roles/bigquery.admin"
  member     = local.runner_member
  depends_on = [google_project_service.apis]
}

resource "google_project_iam_member" "runner_private_log_viewer" {
  project    = var.project_id
  role       = "roles/logging.privateLogViewer"
  member     = local.runner_member
  depends_on = [google_project_service.apis]
}

resource "terraform_data" "wait_for_sas" {
  depends_on = [
    google_service_account.api_sa,
    google_service_account.partner_sa,
    google_project_iam_member.runner_bq_admin,
    google_project_iam_member.runner_private_log_viewer,
  ]

  provisioner "local-exec" {
    command = <<-EOT
      for _ in $(seq 1 15); do
        if gcloud iam service-accounts describe "${google_service_account.api_sa.email}" --project="${var.project_id}" >/dev/null 2>&1; then
          break
        fi
        sleep 1
      done
      sleep 12
    EOT
  }
}

resource "google_service_account_iam_member" "api_impersonate_partner" {
  for_each           = google_service_account.partner_sa
  service_account_id = each.value.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.api_sa.email}"
  depends_on         = [terraform_data.wait_for_sas]
}

resource "google_project_iam_member" "api_bq_job_user" {
  project    = var.project_id
  role       = "roles/bigquery.jobUser"
  member     = "serviceAccount:${google_service_account.api_sa.email}"
  depends_on = [terraform_data.wait_for_sas]
}

resource "google_project_iam_member" "partner_bq_job_user" {
  for_each   = google_service_account.partner_sa
  project    = var.project_id
  role       = "roles/bigquery.jobUser"
  member     = "serviceAccount:${each.value.email}"
  depends_on = [terraform_data.wait_for_sas]
}

resource "google_bigquery_dataset" "partner_hub" {
  dataset_id                 = local.dataset_id
  location                   = var.region
  description                = "Partner Deal Registration & Rebate Hub (${var.resource_suffix})"
  delete_contents_on_destroy = true
  depends_on                 = [google_project_service.apis]
}

resource "google_bigquery_dataset_iam_member" "api_dataset_editor" {
  dataset_id = google_bigquery_dataset.partner_hub.dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = "serviceAccount:${google_service_account.api_sa.email}"
  depends_on = [terraform_data.wait_for_sas]
}

resource "google_bigquery_dataset_iam_member" "partner_dataset_viewer" {
  for_each   = google_service_account.partner_sa
  dataset_id = google_bigquery_dataset.partner_hub.dataset_id
  role       = "roles/bigquery.dataViewer"
  member     = "serviceAccount:${each.value.email}"
  depends_on = [terraform_data.wait_for_sas]
}

resource "google_secret_manager_secret" "partner_keys" {
  secret_id = local.secret_id

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "partner_keys_v1" {
  secret = google_secret_manager_secret.partner_keys.id
  secret_data = jsonencode({
    for k, v in local.partners : v.api_key => {
      partner_id            = v.partner_id
      partner_name          = v.partner_name
      region                = v.region
      service_account_email = google_service_account.partner_sa[k].email
    }
  })
}

resource "google_secret_manager_secret_iam_member" "api_secret_accessor" {
  secret_id  = google_secret_manager_secret.partner_keys.secret_id
  role       = "roles/secretmanager.secretAccessor"
  member     = "serviceAccount:${google_service_account.api_sa.email}"
  depends_on = [terraform_data.wait_for_sas]
}

resource "google_secret_manager_secret_iam_member" "runner_secret_accessor" {
  secret_id = google_secret_manager_secret.partner_keys.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = local.runner_member
}

resource "google_cloud_run_v2_service" "partner_portal_api" {
  name                = local.service_name
  location            = var.region
  deletion_protection = false
  ingress             = "INGRESS_TRAFFIC_ALL"

  template {
    revision        = local.initial_revision
    service_account = google_service_account.api_sa.email

    scaling {
      min_instance_count = 1
      max_instance_count = 3
    }

    volumes {
      name = "partner-keys-vol"
      secret {
        secret = google_secret_manager_secret.partner_keys.secret_id
        items {
          version = "latest"
          path    = "partner_keys.json"
        }
      }
    }

    containers {
      image = local.image_uri

      resources {
        cpu_idle = false
      }

      env {
        name  = "PROJECT_ID"
        value = var.project_id
      }
      env {
        name  = "BQ_DATASET"
        value = google_bigquery_dataset.partner_hub.dataset_id
      }
      env {
        name  = "BQ_LOCATION"
        value = var.region
      }

      volume_mounts {
        name       = "partner-keys-vol"
        mount_path = "/etc/secrets"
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
    terraform_data.wait_for_sas,
    google_secret_manager_secret_version.partner_keys_v1,
    google_secret_manager_secret_iam_member.api_secret_accessor,
    google_service_account_iam_member.api_impersonate_partner,
    google_project_iam_member.api_bq_job_user,
    google_project_iam_member.partner_bq_job_user,
    google_bigquery_dataset_iam_member.api_dataset_editor,
    google_bigquery_dataset_iam_member.partner_dataset_viewer,
  ]
}

resource "google_cloud_run_v2_service_iam_member" "runner_invoker" {
  name     = google_cloud_run_v2_service.partner_portal_api.name
  location = var.region
  role     = "roles/run.invoker"
  member   = local.runner_member
}

resource "google_cloud_run_v2_service_iam_member" "api_self_invoker" {
  name     = google_cloud_run_v2_service.partner_portal_api.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.api_sa.email}"
}

output "agent_env" {
  value = {
    GOOGLE_CLOUD_REGION = var.region
    RESOURCE_SUFFIX     = var.resource_suffix
    SERVICE_URL         = google_cloud_run_v2_service.partner_portal_api.uri
    BQ_DATASET          = google_bigquery_dataset.partner_hub.dataset_id
  }
}

output "resources_txt" {
  value = <<-EOT
    GOOGLE_CLOUD_PROJECT=${var.project_id}
    GOOGLE_CLOUD_REGION=${var.region}
    RESOURCE_SUFFIX=${var.resource_suffix}
    SERVICE_URL=${google_cloud_run_v2_service.partner_portal_api.uri}
    BQ_DATASET=${google_bigquery_dataset.partner_hub.dataset_id}
  EOT
}

output "provisioning_metadata" {
  value = {
    resource_suffix = var.resource_suffix
    service_url     = google_cloud_run_v2_service.partner_portal_api.uri
    service_name    = google_cloud_run_v2_service.partner_portal_api.name
    dataset_id      = google_bigquery_dataset.partner_hub.dataset_id
    secret_id       = google_secret_manager_secret.partner_keys.secret_id
    api_sa_email    = google_service_account.api_sa.email
    runner_email    = var.runner_email
    partners = {
      for k, v in local.partners : k => {
        partner_id            = v.partner_id
        partner_name          = v.partner_name
        region                = v.region
        api_key               = v.api_key
        service_account_email = google_service_account.partner_sa[k].email
      }
    }
  }
}
