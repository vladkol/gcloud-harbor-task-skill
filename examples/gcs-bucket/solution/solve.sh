#!/usr/bin/env bash
# Reference Oracle Solution for gcs-bucket task.
set -euo pipefail

if [ -f /etc/profile.d/google_cloud_task.sh ]; then
  # shellcheck disable=SC1091
  . /etc/profile.d/google_cloud_task.sh
fi

PROJECT_ID="$(gcloud config get-value project 2>/dev/null || true)"
if [ -z "${PROJECT_ID}" ] || [ "${PROJECT_ID}" = "(unset)" ]; then
  PROJECT_ID="$(curl -sf -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/project/project-id)"
  gcloud config set project "${PROJECT_ID}" --quiet
fi

if [ -z "${TARGET_BUCKET:-}" ]; then
  TARGET_BUCKET="$(curl -sf -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/attributes/TARGET_BUCKET)"
fi

echo "Configuring pre-provisioned bucket gs://${TARGET_BUCKET} in project ${PROJECT_ID}..."

gcloud storage buckets update "gs://${TARGET_BUCKET}" \
  --project="${PROJECT_ID}" \
  --versioning \
  --uniform-bucket-level-access \
  --update-labels=managed-by=harbor \
  --quiet

cat <<EOF > /tmp/manifest.json
{
  "project_id": "${PROJECT_ID}",
  "bucket": "${TARGET_BUCKET}",
  "status": "verified"
}
EOF

gcloud storage cp /tmp/manifest.json "gs://${TARGET_BUCKET}/manifest.json" \
  --project="${PROJECT_ID}" \
  --quiet

mkdir -p /workspace
printf '%s\n' "${TARGET_BUCKET}" > /workspace/bucket_name.txt
echo "Solution complete."
