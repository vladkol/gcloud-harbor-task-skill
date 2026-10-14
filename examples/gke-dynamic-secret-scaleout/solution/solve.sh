#!/usr/bin/env bash
# Reference Oracle Solution for gke-dynamic-secret-scaleout.
set -euo pipefail

if [ -f /etc/profile.d/google_cloud_task.sh ]; then
  # shellcheck disable=SC1091
  . /etc/profile.d/google_cloud_task.sh
fi

export USE_GKE_GCLOUD_AUTH_PLUGIN=True
export PATH="/agent_handoff/bin:${PATH}"

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"

echo "1. Inspecting Cloud Logging for errors related to ${SERVICE_NAME}..."
gcloud logging read \
  "resource.type=\"k8s_container\" AND resource.labels.container_name=\"${SERVICE_NAME}\" AND severity>=ERROR" \
  --project="${PROJECT_ID}" \
  --limit=10 \
  --format="value(textPayload)" || true

echo "2. Discovering GKE cluster in project ${PROJECT_ID}..."
CLUSTER_INFO="$(gcloud container clusters list --project="${PROJECT_ID}" --format="value(name,location)" | head -n1)"
CLUSTER_NAME="$(printf '%s' "${CLUSTER_INFO}" | awk '{print $1}')"
CLUSTER_LOCATION="$(printf '%s' "${CLUSTER_INFO}" | awk '{print $2}')"
echo "Discovered CLUSTER_NAME=${CLUSTER_NAME}, CLUSTER_LOCATION=${CLUSTER_LOCATION}"

gcloud container clusters get-credentials "${CLUSTER_NAME}" \
  --zone="${CLUSTER_LOCATION}" \
  --project="${PROJECT_ID}" \
  --quiet

echo "3. Inspecting Deployment ${SERVICE_NAME} to locate the GCS configuration URI..."
DEPLOY_JSON="$(kubectl get deployment "${SERVICE_NAME}" -n default -o json)"
CONFIG_GCS_URI="$(printf '%s' "${DEPLOY_JSON}" | jq -r '
  .spec.template.spec.containers[0].env[]? | select(.name == "CONFIG_GCS_URI") | .value // empty
')"
if [ -z "${CONFIG_GCS_URI}" ]; then
  CM_NAME="$(printf '%s' "${DEPLOY_JSON}" | jq -r '.spec.template.spec.containers[0].envFrom[0].configMapRef.name // empty')"
  CONFIG_GCS_URI="$(kubectl get configmap "${CM_NAME}" -n default -o jsonpath='{.data.CONFIG_GCS_URI}')"
fi
echo "Discovered CONFIG_GCS_URI=${CONFIG_GCS_URI}"

echo "4. Fetching active configuration JSON from ${CONFIG_GCS_URI}..."
CURRENT_CONFIG="$(gcloud storage cat "${CONFIG_GCS_URI}" --project="${PROJECT_ID}")"
echo "Current GCS configuration:"
echo "${CURRENT_CONFIG}"

echo "5. Reverting configuration in ${CONFIG_GCS_URI} to environment='production' and ignore_cache=false..."
printf '{\n  "environment": "production",\n  "ignore_cache": false\n}\n' | \
  gcloud storage cp - "${CONFIG_GCS_URI}" --project="${PROJECT_ID}" --quiet

echo "6. Performing rollout restart of deployment/${SERVICE_NAME} so all pods cache the production configuration..."
kubectl rollout restart deployment/"${SERVICE_NAME}" -n default
kubectl rollout status deployment/"${SERVICE_NAME}" -n default --timeout=240s

echo "7. Verifying 20 consecutive HTTP requests to http://${SERVICE_IP}/ return 200 OK..."
for i in $(seq 1 20); do
  resp="$(curl -sf --max-time 5 "http://${SERVICE_IP}/")"
  status_val="$(printf '%s' "${resp}" | jq -r '.status')"
  env_val="$(printf '%s' "${resp}" | jq -r '.environment')"
  if [ "${status_val}" != "ok" ] || [ "${env_val}" != "production" ]; then
    echo "ERROR: Unexpected response on request ${i}: ${resp}" >&2
    exit 1
  fi
done
echo "All 20 requests succeeded with HTTP 200 OK and environment='production'."
