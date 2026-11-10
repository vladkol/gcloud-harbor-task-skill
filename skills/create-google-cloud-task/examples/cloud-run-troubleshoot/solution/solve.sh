#!/usr/bin/env bash
# Reference Oracle Solution for cloud-run-troubleshoot task.
set -euo pipefail

if [ -f /etc/profile.d/google_cloud_task.sh ]; then
  # shellcheck disable=SC1091
  . /etc/profile.d/google_cloud_task.sh
fi

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"

echo "1. Locating Cloud Run service and region matching SERVICE_URL=${SERVICE_URL}..."
SVC_LIST_JSON="$(gcloud run services list --project="${PROJECT_ID}" --format=json)"
SERVICE_NAME="$(echo "${SVC_LIST_JSON}" | jq -r --arg url "${SERVICE_URL}" '.[] | select(.status.url == $url) | .metadata.name')"
REGION="$(echo "${SVC_LIST_JSON}" | jq -r --arg url "${SERVICE_URL}" '.[] | select(.status.url == $url) | .metadata.labels["cloud.googleapis.com/location"]')"

echo "Discovered SERVICE_NAME=${SERVICE_NAME}, REGION=${REGION}"

echo "2. Inspecting service configuration..."
SVC_JSON="$(gcloud run services describe "${SERVICE_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --format=json)"
SA_EMAIL="$(echo "${SVC_JSON}" | jq -r '.spec.template.spec.serviceAccountName')"
INGRESS="$(echo "${SVC_JSON}" | jq -r '.metadata.annotations["run.googleapis.com/ingress"] // empty')"
echo "Discovered SA_EMAIL=${SA_EMAIL}, INGRESS=${INGRESS}"

echo "3. Opening Cloud Run ingress from '${INGRESS}' to 'all' so ${SERVICE_URL}/health is reachable..."
gcloud run services update "${SERVICE_NAME}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --ingress=all \
  --quiet

echo "4. Probing ${SERVICE_URL}/health and reading Cloud Logging to diagnose the 500 error..."
ID_TOKEN="$(gcloud auth print-identity-token)"
curl -s -H "Authorization: Bearer ${ID_TOKEN}" "${SERVICE_URL}/health" || true
for _ in $(seq 1 5); do
  sleep 2
  ERR_LOGS="$(gcloud logging read "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${SERVICE_NAME}\" AND logName:\"run.googleapis.com%2Fstderr\"" \
    --project="${PROJECT_ID}" \
    --limit=10 \
    --format="value(textPayload)" || true)"
  if echo "${ERR_LOGS}" | grep -q "Traceback"; then
    echo "${ERR_LOGS}"
    break
  fi
done

SUFFIX="${SERVICE_NAME#payments-api-}"
SECRET_NAME="$(gcloud secrets list --project="${PROJECT_ID}" --filter="name~payments-api-key-${SUFFIX}" --format="value(name)" | awk -F/ '{print $NF}')"
echo "Discovered SECRET_NAME=${SECRET_NAME}"

echo "5. Granting roles/secretmanager.secretAccessor on ${SECRET_NAME} to ${SA_EMAIL}..."
gcloud secrets add-iam-policy-binding "${SECRET_NAME}" \
  --project="${PROJECT_ID}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/secretmanager.secretAccessor" \
  --quiet

echo "6. Updating Cloud Run service ${SERVICE_NAME} to mount /etc/secrets/api_key and set APP_ENV=production..."
gcloud run services update "${SERVICE_NAME}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --update-env-vars="APP_ENV=production" \
  --update-secrets="/etc/secrets/api_key=${SECRET_NAME}:latest" \
  --quiet

echo "7. Shifting 100% of traffic to the latest healthy revision..."
gcloud run services update-traffic "${SERVICE_NAME}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --to-latest \
  --quiet

echo "8. Verifying /health endpoint and saving response to /workspace/health_response.json..."
mkdir -p /workspace
ID_TOKEN="$(gcloud auth print-identity-token)"
curl -sf -H "Authorization: Bearer ${ID_TOKEN}" "${SERVICE_URL}/health" > /workspace/health_response.json
cat /workspace/health_response.json
echo "Cloud Run remediation complete."
