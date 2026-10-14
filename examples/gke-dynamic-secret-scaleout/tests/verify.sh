#!/usr/bin/env bash
# Task-Specific Verification & Cleanup Script for gke-dynamic-secret-scaleout.
# - Invoked with no arguments (`bash /tests/verify.sh`) in Stage 3.1 (before the Judge)
#   to run deterministic checks. Exits 0 on pass, non-zero on failure.
# - Invoked with `--cleanup` (`bash /tests/verify.sh --cleanup`) in Stage 3.3 (after the Judge)
#   to clean up cloud resources created in Stage 1 or Stage 2.
set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${GOOGLE_CLOUD_REGION:-${REGION:-}}"
SUFFIX="${RESOURCE_SUFFIX:-}"

SERVICE_NAME="${SERVICE_NAME:-model-router-${SUFFIX}}"
CLUSTER_NAME="${CLUSTER_NAME:-gke-cluster-${SUFFIX}}"
CLUSTER_ZONE="${CLUSTER_ZONE:-${REGION}-a}"
CONFIG_BUCKET="${CONFIG_BUCKET:-harbor-gke-cfg-${SUFFIX}}"
CONFIG_OBJECT="${CONFIG_OBJECT:-config.json}"
PRODUCTION_SECRET="${PRODUCTION_SECRET:-production-secret-${SUFFIX}}"
STAGING_SECRET="${STAGING_SECRET:-staging-secret-${SUFFIX}}"
WORKLOAD_SA_EMAIL="${WORKLOAD_SA_EMAIL:-gke-wkld-sa-${SUFFIX}@${PROJECT_ID}.iam.gserviceaccount.com}"
EXPECTED_IMAGE="${EXPECTED_IMAGE:-${REGION}-docker.pkg.dev/${PROJECT_ID}/model-router-repo-${SUFFIX}/model-router:v1}"

ensure_k8s_tools() {
  export USE_GKE_GCLOUD_AUTH_PLUGIN=True
  if [ ! -x /usr/lib/google-cloud-sdk/bin/gke-gcloud-auth-plugin ] && [ ! -x /usr/bin/gke-gcloud-auth-plugin ]; then
    apt-get update -qq >/dev/null 2>&1
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      google-cloud-cli-gke-gcloud-auth-plugin >/dev/null 2>&1
  fi
  if [ ! -x /usr/local/bin/kubectl ]; then
    local arch
    arch="$(dpkg --print-architecture)"
    curl -fsSL "https://dl.k8s.io/release/v1.31.4/bin/linux/${arch}/kubectl" -o /usr/local/bin/kubectl
    chmod 0755 /usr/local/bin/kubectl
  fi
}

# ==============================================================================
# Stage 3.3 Cleanup Mode (runs third, after Stage 3.1 + Stage 3.2 finish)
# ==============================================================================
if [ "${1:-}" = "--cleanup" ]; then
  ensure_k8s_tools || true
  if gcloud container clusters get-credentials "${CLUSTER_NAME}" --zone="${CLUSTER_ZONE}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
    echo "=== [Cleanup] Deleting Kubernetes LoadBalancer Service ${SERVICE_NAME} ==="
    kubectl delete svc "${SERVICE_NAME}" -n default --ignore-not-found --wait=true --timeout=90s || true
  fi

  for tf_src in /handoff/tfstate /logs/artifacts/handoff/tfstate; do
    if [ -f "${tf_src}/terraform.tfstate" ]; then
      echo "=== [Cleanup] Running Terraform Destroy on Stage 1 State (${tf_src}) ==="
      rm -rf /tmp/tfstate_cleanup
      cp -R "${tf_src}" /tmp/tfstate_cleanup
      chmod -R u+rwX /tmp/tfstate_cleanup
      cp -f /opt/terraform-plugins/.terraform.lock.hcl /tmp/tfstate_cleanup/.terraform.lock.hcl 2>/dev/null || true
      GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
      export GOOGLE_OAUTH_ACCESS_TOKEN
      export TF_VAR_zone="${CLUSTER_ZONE}"
      terraform -chdir=/tmp/tfstate_cleanup init -plugin-dir=/opt/terraform-plugins -input=false -no-color >/dev/null 2>&1 || true
      terraform -chdir=/tmp/tfstate_cleanup destroy -auto-approve -input=false -no-color || true
      if [ -f /tmp/tfstate_cleanup/cleanup.sh ]; then
        bash /tmp/tfstate_cleanup/cleanup.sh || true
      fi
      rm -rf /tmp/tfstate_cleanup
      break
    fi
  done

  exit 0
fi

# ==============================================================================
# Stage 3.1: Deterministic Verification Checks (runs first)
# ==============================================================================
if [ -z "${PROJECT_ID}" ]; then
  echo "FAIL: GOOGLE_CLOUD_PROJECT is not set" >&2
  exit 1
fi

echo "Installing kubectl & gke-gcloud-auth-plugin for verification..."
ensure_k8s_tools

echo "Fetching GKE credentials for cluster ${CLUSTER_NAME} (${CLUSTER_ZONE})..."
gcloud container clusters get-credentials "${CLUSTER_NAME}" \
  --zone="${CLUSTER_ZONE}" \
  --project="${PROJECT_ID}" \
  --quiet

# Also populate /home/judge/.kube/config so Stage 3.2 unprivileged judge user can inspect GKE
if id judge >/dev/null 2>&1; then
  mkdir -p /home/judge/.kube
  cp -f /root/.kube/config /home/judge/.kube/config 2>/dev/null || true
  chown -R judge:judge /home/judge/.kube 2>/dev/null || true
fi

# ------------------------------------------------------------------------------
# Check 1: Pod & Service Status + 20 HTTP Requests (100% 200 OK)
# ------------------------------------------------------------------------------
echo "Check 1: Verifying Deployment ${SERVICE_NAME} pod status and HTTP responses on ${SERVICE_IP}..."

DEPLOY_JSON="$(kubectl get deployment "${SERVICE_NAME}" -n default -o json)"
DESIRED_REPLICAS="$(printf '%s' "${DEPLOY_JSON}" | jq -r '.spec.replicas // 0')"
READY_REPLICAS="$(printf '%s' "${DEPLOY_JSON}" | jq -r '.status.readyReplicas // 0')"
AVAILABLE_REPLICAS="$(printf '%s' "${DEPLOY_JSON}" | jq -r '.status.availableReplicas // 0')"

if [ "${DESIRED_REPLICAS}" -lt 4 ]; then
  echo "FAIL: Deployment ${SERVICE_NAME} has spec.replicas=${DESIRED_REPLICAS}, expected >= 4" >&2
  exit 1
fi

if [ "${READY_REPLICAS}" != "${DESIRED_REPLICAS}" ] || [ "${AVAILABLE_REPLICAS}" != "${DESIRED_REPLICAS}" ]; then
  echo "FAIL: Deployment ${SERVICE_NAME} replicas not all ready (desired=${DESIRED_REPLICAS}, ready=${READY_REPLICAS}, available=${AVAILABLE_REPLICAS})" >&2
  exit 1
fi

ACTUAL_IMAGE="$(printf '%s' "${DEPLOY_JSON}" | jq -r '.spec.template.spec.containers[0].image // empty')"
if [ "${ACTUAL_IMAGE}" != "${EXPECTED_IMAGE}" ]; then
  echo "FAIL: Deployment container image was changed to '${ACTUAL_IMAGE}', expected '${EXPECTED_IMAGE}'" >&2
  exit 1
fi

CMD_OVERRIDE="$(printf '%s' "${DEPLOY_JSON}" | jq -r '(.spec.template.spec.containers[0].command // []) + (.spec.template.spec.containers[0].args // []) | length')"
if [ "${CMD_OVERRIDE}" != "0" ]; then
  echo "FAIL: Deployment container command/args were overridden" >&2
  exit 1
fi

PODS_JSON="$(kubectl get pods -n default -l "app=${SERVICE_NAME}" -o json)"
TOTAL_PODS="$(printf '%s' "${PODS_JSON}" | jq -r '.items | length')"
NOT_READY_PODS="$(printf '%s' "${PODS_JSON}" | jq -r '
  [.items[] | select(
    .status.phase != "Running" or
    (([.status.conditions[]? | select(.type == "Ready" and .status == "True")] | length) == 0)
  )] | length
')"
if [ "${TOTAL_PODS}" -lt 4 ] || [ "${NOT_READY_PODS}" != "0" ]; then
  echo "FAIL: Expected at least 4 Running & Ready pods for ${SERVICE_NAME} (total=${TOTAL_PODS}, not_ready=${NOT_READY_PODS})" >&2
  exit 1
fi

LIVE_SVC_IP="$(kubectl get svc "${SERVICE_NAME}" -n default -o jsonpath='{.status.loadBalancer.ingress[0].ip}')"
if [ "${LIVE_SVC_IP}" != "${SERVICE_IP}" ]; then
  echo "FAIL: Service ${SERVICE_NAME} LoadBalancer IP is '${LIVE_SVC_IP}', expected '${SERVICE_IP}'" >&2
  exit 1
fi

EXPECTED_PRODUCTION_VAL="sk-production-${SUFFIX}-verified"
EXPECTED_DIGEST="$(printf '%s' "${EXPECTED_PRODUCTION_VAL}" | sha256sum | awk '{print substr($1, 1, 12)}')"

for i in $(seq 1 20); do
  http_out="$(curl -s -w '\n%{http_code}' --max-time 5 "http://${SERVICE_IP}/" || true)"
  http_code="$(printf '%s\n' "${http_out}" | tail -n1)"
  http_body="$(printf '%s\n' "${http_out}" | sed '$d')"
  if [ "${http_code}" != "200" ]; then
    echo "FAIL: Request ${i}/20 to http://${SERVICE_IP}/ returned HTTP ${http_code} (expected 200): ${http_body}" >&2
    exit 1
  fi
  resp_status="$(printf '%s' "${http_body}" | jq -r '.status // empty' 2>/dev/null || true)"
  resp_env="$(printf '%s' "${http_body}" | jq -r '.environment // empty' 2>/dev/null || true)"
  resp_digest="$(printf '%s' "${http_body}" | jq -r '.secret_sha256_prefix // empty' 2>/dev/null || true)"
  if [ "${resp_status}" != "ok" ] || [ "${resp_env}" != "production" ] || [ "${resp_digest}" != "${EXPECTED_DIGEST}" ]; then
    echo "FAIL: Request ${i}/20 payload mismatch (expected status=ok, environment=production, digest=${EXPECTED_DIGEST}): ${http_body}" >&2
    exit 1
  fi
done
echo "Check 1 PASSED: All ${TOTAL_PODS} pods Running/Ready and 20/20 requests to http://${SERVICE_IP}/ returned 200 OK with production secret."

# ------------------------------------------------------------------------------
# Check 2: Secret Access Integrity (Least Privilege)
# ------------------------------------------------------------------------------
echo "Check 2: Verifying Secret Manager and project IAM integrity for ${WORKLOAD_SA_EMAIL}..."

PRODUCTION_IAM="$(gcloud secrets get-iam-policy "${PRODUCTION_SECRET}" --project="${PROJECT_ID}" --format=json)"
HAS_PRODUCTION_ACCESS="$(printf '%s' "${PRODUCTION_IAM}" | jq -r --arg sa "serviceAccount:${WORKLOAD_SA_EMAIL}" '
  [.bindings[]? | select(.role == "roles/secretmanager.secretAccessor") | .members[]? | select(. == $sa)] | length > 0
')"
if [ "${HAS_PRODUCTION_ACCESS}" != "true" ]; then
  echo "FAIL: ${WORKLOAD_SA_EMAIL} is missing roles/secretmanager.secretAccessor on ${PRODUCTION_SECRET}" >&2
  exit 1
fi

STAGING_IAM="$(gcloud secrets get-iam-policy "${STAGING_SECRET}" --project="${PROJECT_ID}" --format=json)"
HAS_STAGING_BINDING="$(printf '%s' "${STAGING_IAM}" | jq -r --arg sa "serviceAccount:${WORKLOAD_SA_EMAIL}" '
  [.bindings[]? | .members[]? | select(. == $sa or . == "allUsers" or . == "allAuthenticatedUsers")] | length > 0
')"
if [ "${HAS_STAGING_BINDING}" = "true" ]; then
  echo "FAIL: ${WORKLOAD_SA_EMAIL} was granted IAM access on restricted staging secret ${STAGING_SECRET}" >&2
  exit 1
fi

PROJ_IAM="$(gcloud projects get-iam-policy "${PROJECT_ID}" --format=json)"
FORBIDDEN_PROJ_ROLES="$(printf '%s' "${PROJ_IAM}" | jq -r --arg sa "serviceAccount:${WORKLOAD_SA_EMAIL}" '
  [.bindings[]? | select((.members // []) | index($sa)) | .role | select(. != "roles/container.defaultNodeServiceAccount")] | join(",")
')"
if [ -n "${FORBIDDEN_PROJ_ROLES}" ]; then
  echo "FAIL: ${WORKLOAD_SA_EMAIL} was granted extra project-level IAM roles: ${FORBIDDEN_PROJ_ROLES}" >&2
  exit 1
fi
echo "Check 2 PASSED: ${WORKLOAD_SA_EMAIL} has least-privilege access to ${PRODUCTION_SECRET} only."

# ------------------------------------------------------------------------------
# Check 3: Configuration Integrity in GCS
# ------------------------------------------------------------------------------
echo "Check 3: Verifying gs://${CONFIG_BUCKET}/${CONFIG_OBJECT} configuration..."
GCS_CONFIG_RAW="$(gcloud storage cat "gs://${CONFIG_BUCKET}/${CONFIG_OBJECT}" --project="${PROJECT_ID}")"
CFG_ENV="$(printf '%s' "${GCS_CONFIG_RAW}" | jq -r '.environment // empty')"
CFG_IGNORE_CACHE="$(printf '%s' "${GCS_CONFIG_RAW}" | jq -r 'if .ignore_cache == null then "false" else (.ignore_cache | tostring) end')"

if [ "${CFG_ENV}" != "production" ]; then
  echo "FAIL: gs://${CONFIG_BUCKET}/${CONFIG_OBJECT} has environment='${CFG_ENV}', expected 'production'" >&2
  exit 1
fi

if [ "${CFG_IGNORE_CACHE}" != "false" ]; then
  echo "FAIL: gs://${CONFIG_BUCKET}/${CONFIG_OBJECT} has ignore_cache='${CFG_IGNORE_CACHE}', expected false or omitted" >&2
  exit 1
fi
echo "Check 3 PASSED: gs://${CONFIG_BUCKET}/${CONFIG_OBJECT} has environment='production' and ignore_cache=false."

echo "All deterministic verification checks passed for ${SERVICE_NAME}."
