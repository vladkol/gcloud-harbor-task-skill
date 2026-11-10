#!/usr/bin/env bash
# Idempotent safety-net cleanup script for gke-dynamic-secret-scaleout.
# Invoked by the `cleanup` sidecar on early trial termination and by `tests/verify.sh --cleanup`.
set -uo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${GOOGLE_CLOUD_REGION:-${REGION:-}}"
SUFFIX="${RESOURCE_SUFFIX:-}"

if [ -z "${PROJECT_ID}" ] || [ -z "${SUFFIX}" ]; then
  exit 0
fi

CLUSTER_NAME="${CLUSTER_NAME:-gke-cluster-${SUFFIX}}"
CLUSTER_ZONE="${CLUSTER_ZONE:-}"
CONFIG_BUCKET="${CONFIG_BUCKET:-harbor-gke-cfg-${SUFFIX}}"
PRODUCTION_SECRET="${PRODUCTION_SECRET:-production-secret-${SUFFIX}}"
STAGING_SECRET="${STAGING_SECRET:-staging-secret-${SUFFIX}}"
WORKLOAD_SA_EMAIL="${WORKLOAD_SA_EMAIL:-gke-wkld-sa-${SUFFIX}@${PROJECT_ID}.iam.gserviceaccount.com}"

# 1. Delete GKE cluster if still present (in case terraform destroy was interrupted)
if [ -z "${CLUSTER_ZONE}" ]; then
  CLUSTER_ZONE="$(gcloud container clusters list --project="${PROJECT_ID}" --filter="name=${CLUSTER_NAME}" --format="value(location)" 2>/dev/null | head -n1 || true)"
fi
if [ -n "${CLUSTER_ZONE}" ]; then
  if gcloud container clusters describe "${CLUSTER_NAME}" --zone="${CLUSTER_ZONE}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    echo "[cleanup] Deleting GKE cluster ${CLUSTER_NAME} in ${CLUSTER_ZONE}..."
    gcloud container clusters delete "${CLUSTER_NAME}" --zone="${CLUSTER_ZONE}" --project="${PROJECT_ID}" --quiet || true
  fi
fi

# 2. Clean up any orphaned GCE LoadBalancer forwarding rules / target pools / firewall rules for SERVICE_IP
if [ -n "${SERVICE_IP:-}" ] && [ -n "${REGION}" ]; then
  for fr in $(gcloud compute forwarding-rules list --project="${PROJECT_ID}" --regions="${REGION}" --filter="IPAddress=${SERVICE_IP}" --format="value(name)" 2>/dev/null || true); do
    gcloud compute forwarding-rules delete "${fr}" --region="${REGION}" --project="${PROJECT_ID}" --quiet || true
  done
fi

# 3. Delete Artifact Registry repositories, GCS bucket, secrets, and workload service account if still present
if [ -n "${REGION}" ]; then
  for repo in "model-router-repo-${SUFFIX}" "ar-hub-${SUFFIX}"; do
    gcloud artifacts repositories delete "${repo}" --location="${REGION}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1 || true
  done
fi

gcloud storage rm --recursive "gs://${CONFIG_BUCKET}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1 || true
gcloud secrets delete "${PRODUCTION_SECRET}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1 || true
gcloud secrets delete "${STAGING_SECRET}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1 || true

gcloud projects remove-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${WORKLOAD_SA_EMAIL}" \
  --role="roles/container.defaultNodeServiceAccount" \
  --quiet >/dev/null 2>&1 || true
gcloud iam service-accounts delete "${WORKLOAD_SA_EMAIL}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1 || true

exit 0
