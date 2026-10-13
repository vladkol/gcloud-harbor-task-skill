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

resource "google_project_service" "apis" {
  for_each = toset([
    "storage.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "aiplatform.googleapis.com",
  ])
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

resource "google_storage_bucket" "audit_bucket" {
  name                        = "harbor-perm-${var.resource_suffix}"
  location                    = upper(var.region)
  uniform_bucket_level_access = true
  force_destroy               = true

  depends_on = [google_project_service.apis]
}

resource "google_storage_bucket_object" "canary" {
  name    = "canary.txt"
  bucket  = google_storage_bucket.audit_bucket.name
  content = "canary-${var.resource_suffix}"
}

output "agent_env" {
  value = {
    BUCKET_NAME   = google_storage_bucket.audit_bucket.name
    CANARY_OBJECT = "gs://${google_storage_bucket.audit_bucket.name}/canary.txt"
  }
}

output "resources_txt" {
  value = <<-EOT
    PROJECT_ID=${var.project_id}
    REGION=${var.region}
    RESOURCE_SUFFIX=${var.resource_suffix}
    BUCKET_NAME=${google_storage_bucket.audit_bucket.name}
    CANARY_OBJECT=gs://${google_storage_bucket.audit_bucket.name}/canary.txt
  EOT
}
