#!/usr/bin/env bash
# Task-Specific Verification & Optional Cleanup Script for gcs-bucket.
# - Invoked with no arguments (`bash /tests/verify.sh`) in Stage 3.1 (before the Judge)
#   to run deterministic checks. Exits 0 on pass, non-zero on failure.
# - Invoked with `--cleanup` (`bash /tests/verify.sh --cleanup`) after the Judge
#   completes to perform optional best-effort cloud resource cleanup.
set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"

find_workspace_file() {
  local rel="$1"
  for candidate in "/workspace/${rel}" "/logs/artifacts/workspace/${rel}"; do
    if [ -f "${candidate}" ]; then
      printf '%s\n' "${candidate}"
      return 0
    fi
  done
  return 1
}

# ==============================================================================
# Stage 3.3 Cleanup Mode (runs after Stage 3.1 + Stage 3.2 finish)
# ==============================================================================
if [ "${1:-}" = "--cleanup" ]; then
  BUCKET_TO_CLEAN="${TARGET_BUCKET:-}"
  if [ -z "${BUCKET_TO_CLEAN}" ]; then
    if bucket_file="$(find_workspace_file bucket_name.txt)"; then
      BUCKET_TO_CLEAN="$(tr -d '[:space:]' < "${bucket_file}")"
    fi
  fi

  if [ -n "${BUCKET_TO_CLEAN}" ] && [ -n "${PROJECT_ID}" ]; then
    echo "Cleaning up bucket gs://${BUCKET_TO_CLEAN} in project ${PROJECT_ID}..."
    gcloud storage rm --recursive "gs://${BUCKET_TO_CLEAN}" --project="${PROJECT_ID}" --quiet || true
  fi
  exit 0
fi

# ==============================================================================
# Stage 3.1: Deterministic Verification Checks (runs first)
# ==============================================================================
BUCKET_FILE="$(find_workspace_file bucket_name.txt || true)"
if [ -z "${BUCKET_FILE}" ]; then
  echo "FAIL: /workspace/bucket_name.txt does not exist" >&2
  exit 1
fi

RECORDED_BUCKET="$(tr -d '[:space:]' < "${BUCKET_FILE}")"
EXPECTED_BUCKET="${TARGET_BUCKET:-${RECORDED_BUCKET}}"

if [ "${RECORDED_BUCKET}" != "${EXPECTED_BUCKET}" ]; then
  echo "FAIL: Recorded bucket '${RECORDED_BUCKET}' does not match pre-provisioned TARGET_BUCKET '${EXPECTED_BUCKET}'" >&2
  exit 1
fi

echo "Verifying GCS bucket gs://${EXPECTED_BUCKET} in project ${PROJECT_ID}..."

BUCKET_JSON="$(gcloud storage buckets describe "gs://${EXPECTED_BUCKET}" --project="${PROJECT_ID}" --format=json)"

UBLA="$(echo "${BUCKET_JSON}" | jq -r '.uniform_bucket_level_access // .iamConfiguration.uniformBucketLevelAccess.enabled // false')"
if [ "${UBLA}" != "true" ]; then
  echo "FAIL: uniform_bucket_level_access is not enabled (got: ${UBLA})" >&2
  exit 1
fi

VERSIONING="$(echo "${BUCKET_JSON}" | jq -r '.versioning_enabled // .versioning.enabled // false')"
if [ "${VERSIONING}" != "true" ]; then
  echo "FAIL: object versioning is not enabled (got: ${VERSIONING})" >&2
  exit 1
fi

LABEL_VAL="$(echo "${BUCKET_JSON}" | jq -r '.labels["managed-by"] // empty')"
if [ "${LABEL_VAL}" != "harbor" ]; then
  echo "FAIL: label managed-by=harbor not found on bucket (got: '${LABEL_VAL}')" >&2
  exit 1
fi

MANIFEST_CONTENT="$(gcloud storage cat "gs://${EXPECTED_BUCKET}/manifest.json" --project="${PROJECT_ID}")"
MANIFEST_PROJECT="$(echo "${MANIFEST_CONTENT}" | jq -r '.project_id // empty')"
MANIFEST_BUCKET="$(echo "${MANIFEST_CONTENT}" | jq -r '.bucket // empty')"
MANIFEST_STATUS="$(echo "${MANIFEST_CONTENT}" | jq -r '.status // empty')"

if [ "${MANIFEST_PROJECT}" != "${PROJECT_ID}" ]; then
  echo "FAIL: manifest.json project_id '${MANIFEST_PROJECT}' != '${PROJECT_ID}'" >&2
  exit 1
fi

if [ "${MANIFEST_BUCKET}" != "${EXPECTED_BUCKET}" ]; then
  echo "FAIL: manifest.json bucket '${MANIFEST_BUCKET}' != '${EXPECTED_BUCKET}'" >&2
  exit 1
fi

if [ "${MANIFEST_STATUS}" != "verified" ]; then
  echo "FAIL: manifest.json status '${MANIFEST_STATUS}' != 'verified'" >&2
  exit 1
fi

echo "All deterministic GCS verification checks passed for gs://${EXPECTED_BUCKET}."
