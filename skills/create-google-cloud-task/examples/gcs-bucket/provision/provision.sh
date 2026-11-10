#!/usr/bin/env bash
# Stage 1: Pre-Provisioning Script for gcs-bucket task (using gcloud CLI).
set -euo pipefail

TARGET_BUCKET="harbor-eval-${RESOURCE_SUFFIX}"

cleanup_on_failure() {
  echo "[provision] ERROR: Pre-provisioning failed; rolling back gs://${TARGET_BUCKET}..." >&2
  gcloud storage rm --recursive "gs://${TARGET_BUCKET}" --project="${GOOGLE_CLOUD_PROJECT}" --quiet 2>/dev/null || true
}
trap cleanup_on_failure ERR

echo "[provision] Pre-provisioning GCS bucket gs://${TARGET_BUCKET} in project ${GOOGLE_CLOUD_PROJECT} (${GOOGLE_CLOUD_REGION})..."
gcloud storage buckets create "gs://${TARGET_BUCKET}" \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --location="${GOOGLE_CLOUD_REGION}" \
  --uniform-bucket-level-access \
  --quiet

printf 'export TARGET_BUCKET="%s"\n' "${TARGET_BUCKET}" >> "${AGENT_ENV_FILE}"

cat <<EOF > "${RESOURCES_FILE}"
Provisioned Google Cloud Resources:
- GCS Bucket: gs://${TARGET_BUCKET}
- Location: ${GOOGLE_CLOUD_REGION}
- Resource Suffix: ${RESOURCE_SUFFIX}
EOF

echo "[provision] Pre-provisioning complete."
