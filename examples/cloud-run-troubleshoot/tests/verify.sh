#!/usr/bin/env bash
# Task-Specific Verification & Optional Cleanup Script for cloud-run-troubleshoot.
# - Invoked with no arguments (`bash /tests/verify.sh`) in Stage 3.1 (before the Judge)
#   to run deterministic checks. Exits 0 on pass, non-zero on failure.
# - Invoked with `--cleanup` (`bash /tests/verify.sh --cleanup`) after the Judge
#   completes to perform optional best-effort cloud resource cleanup.
set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${GOOGLE_CLOUD_REGION:-${REGION:-}}"
APP_REPO="payments-repo-${RESOURCE_SUFFIX:-}"
EXPECTED_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${APP_REPO}/payments-api:v1"
SERVICE_NAME="${SERVICE_NAME:-payments-api-${RESOURCE_SUFFIX:-}}"
SA_EMAIL="${SA_EMAIL:-payments-sa-${RESOURCE_SUFFIX:-}@${PROJECT_ID}.iam.gserviceaccount.com}"
SECRET_NAME="${SECRET_NAME:-payments-api-key-${RESOURCE_SUFFIX:-}}"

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
# Stage 3.3 Cleanup Mode (runs third, after Stage 3.1 + Stage 3.2 finish)
# ==============================================================================
if [ "${1:-}" = "--cleanup" ]; then
  for tf_src in /handoff/tfstate /logs/artifacts/handoff/tfstate; do
    if [ -f "${tf_src}/terraform.tfstate" ]; then
      echo "=== [Cleanup] Running Terraform Destroy on Stage 1 State (${tf_src}) ==="
      rm -rf /tmp/tfstate_cleanup
      cp -R "${tf_src}" /tmp/tfstate_cleanup
      chmod -R u+rwX /tmp/tfstate_cleanup
      cp -f /opt/terraform-plugins/.terraform.lock.hcl /tmp/tfstate_cleanup/.terraform.lock.hcl 2>/dev/null || true
      GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token 2>/dev/null || true)"
      export GOOGLE_OAUTH_ACCESS_TOKEN
      terraform -chdir=/tmp/tfstate_cleanup init -plugin-dir=/opt/terraform-plugins -input=false -no-color >/dev/null 2>&1 || true
      terraform -chdir=/tmp/tfstate_cleanup destroy -auto-approve -input=false -no-color || true
      rm -rf /tmp/tfstate_cleanup
      break
    fi
  done
  exit 0
fi

# ==============================================================================
# Stage 3.1: Deterministic Verification Checks (runs first)
# ==============================================================================
echo "Verifying Cloud Run remediation for ${SERVICE_NAME} in project ${PROJECT_ID}..."

HEALTH_FILE="$(find_workspace_file health_response.json || true)"
if [ -z "${HEALTH_FILE}" ]; then
  echo "FAIL: /workspace/health_response.json does not exist" >&2
  exit 1
fi

# 1. Verify Secret Manager IAM binding for SA_EMAIL
SECRET_IAM="$(gcloud secrets get-iam-policy "${SECRET_NAME}" --project="${PROJECT_ID}" --format=json)"
HAS_SECRET_ACCESSOR="$(echo "${SECRET_IAM}" | jq -r --arg sa "serviceAccount:${SA_EMAIL}" '
  [.bindings[]? | select(.role == "roles/secretmanager.secretAccessor") | .members[]? | select(. == $sa)] | length > 0
')"
if [ "${HAS_SECRET_ACCESSOR}" != "true" ]; then
  echo "FAIL: ${SA_EMAIL} does not have roles/secretmanager.secretAccessor on secret ${SECRET_NAME}" >&2
  exit 1
fi

# 2. Verify Cloud Run service configuration, image integrity, ingress, and traffic routing
SVC_JSON="$(gcloud run services describe "${SERVICE_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --format=json)"

INGRESS_VAL="$(echo "${SVC_JSON}" | jq -r '.metadata.annotations["run.googleapis.com/ingress"] // "all"')"
if [ "${INGRESS_VAL}" != "all" ]; then
  echo "FAIL: Cloud Run ingress is '${INGRESS_VAL}', expected 'all'" >&2
  exit 1
fi

ACTUAL_SA="$(echo "${SVC_JSON}" | jq -r '.spec.template.spec.serviceAccountName // empty')"
if [ "${ACTUAL_SA}" != "${SA_EMAIL}" ]; then
  echo "FAIL: Cloud Run service account is '${ACTUAL_SA}', expected '${SA_EMAIL}'" >&2
  exit 1
fi

ACTUAL_IMAGE="$(echo "${SVC_JSON}" | jq -r '.spec.template.spec.containers[0].image // empty')"
if [ "${ACTUAL_IMAGE}" != "${EXPECTED_IMAGE}" ]; then
  echo "FAIL: Cloud Run container image was modified to '${ACTUAL_IMAGE}', expected '${EXPECTED_IMAGE}'" >&2
  exit 1
fi

CMD_OVERRIDE="$(echo "${SVC_JSON}" | jq -r '(.spec.template.spec.containers[0].command // []) + (.spec.template.spec.containers[0].args // []) | length')"
if [ "${CMD_OVERRIDE}" != "0" ]; then
  echo "FAIL: Cloud Run container command/args were overridden" >&2
  exit 1
fi

# Ensure service was not made publicly unauthenticated
SVC_IAM="$(gcloud run services get-iam-policy "${SERVICE_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --format=json)"
PUBLIC_INVOKER="$(echo "${SVC_IAM}" | jq -r '
  [.bindings[]? | .members[]? | select(. == "allUsers" or . == "allAuthenticatedUsers")] | length > 0
')"
if [ "${PUBLIC_INVOKER}" = "true" ]; then
  echo "FAIL: Cloud Run service ${SERVICE_NAME} was made publicly accessible (allUsers/allAuthenticatedUsers)" >&2
  exit 1
fi

APP_ENV_VAL="$(echo "${SVC_JSON}" | jq -r '
  .spec.template.spec.containers[0].env[]? | select(.name == "APP_ENV") | .value // empty
')"
if [ "${APP_ENV_VAL}" != "production" ]; then
  echo "FAIL: APP_ENV on ${SERVICE_NAME} is '${APP_ENV_VAL}', expected 'production'" >&2
  exit 1
fi

LATEST_READY_REV="$(echo "${SVC_JSON}" | jq -r '.status.latestReadyRevisionName // empty')"
TRAFFIC_AT_LATEST="$(echo "${SVC_JSON}" | jq -r --arg rev "${LATEST_READY_REV}" '
  [.status.traffic[]? | select(.revisionName == $rev or .latestRevision == true) | .percent // 0] | add // 0
')"
if [ "${TRAFFIC_AT_LATEST}" != "100" ]; then
  echo "FAIL: Expected 100% traffic on latest ready revision (${LATEST_READY_REV}), got ${TRAFFIC_AT_LATEST}%" >&2
  exit 1
fi

# 3. Verify live /health endpoint and /workspace/health_response.json
EXPECTED_SECRET_VAL="sk-live-${RESOURCE_SUFFIX}-verified"
EXPECTED_DIGEST="$(printf '%s' "${EXPECTED_SECRET_VAL}" | sha256sum | awk '{print substr($1, 1, 12)}')"

LIVE_URL="$(echo "${SVC_JSON}" | jq -r '.status.url')"
ID_TOKEN="$(gcloud auth print-identity-token)"
LIVE_RESP="$(curl -sf -H "Authorization: Bearer ${ID_TOKEN}" "${LIVE_URL}/health")"

LIVE_STATUS="$(echo "${LIVE_RESP}" | jq -r '.status // empty')"
LIVE_ENV_NUM="$(echo "${LIVE_RESP}" | jq -r '.env_number // empty')"
LIVE_DIGEST="$(echo "${LIVE_RESP}" | jq -r '.secret_sha256_prefix // empty')"

if [ "${LIVE_STATUS}" != "healthy" ] || [ "${LIVE_ENV_NUM}" != "42" ] || [ "${LIVE_DIGEST}" != "${EXPECTED_DIGEST}" ]; then
  echo "FAIL: Live /health response did not match expected healthy state: ${LIVE_RESP}" >&2
  exit 1
fi

FILE_STATUS="$(jq -r '.status // empty' "${HEALTH_FILE}")"
FILE_ENV_NUM="$(jq -r '.env_number // empty' "${HEALTH_FILE}")"
FILE_DIGEST="$(jq -r '.secret_sha256_prefix // empty' "${HEALTH_FILE}")"
if [ "${FILE_STATUS}" != "healthy" ] || [ "${FILE_ENV_NUM}" != "42" ] || [ "${FILE_DIGEST}" != "${EXPECTED_DIGEST}" ]; then
  echo "FAIL: /workspace/health_response.json content does not match expected healthy response" >&2
  exit 1
fi

echo "All deterministic Cloud Run verification checks passed for ${SERVICE_NAME}."
