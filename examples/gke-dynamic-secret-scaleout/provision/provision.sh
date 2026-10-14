#!/usr/bin/env bash
# Stage 1: Pre-Provisioning Script for gke-dynamic-secret-scaleout.
# 1. Installs kubectl + gke-gcloud-auth-plugin and stages them into /agent_handoff/bin.
# 2. Applies `provision/main.tf` into `/handoff/tfstate` (`${TF_STATE_DIR}`).
# 3. Deploys the stable 2-replica GKE service with `{"environment": "production", "ignore_cache": false}`.
# 4. Injects configuration drift (`{"environment": "staging", "ignore_cache": true}`),
#    provisions a second node pool (`scaleout-pool`), and scales the Deployment from 2 to 4
#    replicas without rolling existing pods.
# 5. Verifies intermittent 200/500 responses on `$SERVICE_IP` and ensures `PERMISSION_DENIED`
#    errors are indexed in Cloud Logging before handing off to Stage 2.
set -euo pipefail

echo "[provision] Installing kubectl and gke-gcloud-auth-plugin..."
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
  google-cloud-cli-gke-gcloud-auth-plugin >/dev/null
ARCH="$(dpkg --print-architecture)"
curl -fsSL "https://dl.k8s.io/release/v1.31.4/bin/linux/${ARCH}/kubectl" -o /usr/local/bin/kubectl
chmod 0755 /usr/local/bin/kubectl

mkdir -p "${AGENT_HANDOFF_DIR}/bin"
cp -f /usr/local/bin/kubectl "${AGENT_HANDOFF_DIR}/bin/kubectl"
cp -f /usr/lib/google-cloud-sdk/bin/gke-gcloud-auth-plugin "${AGENT_HANDOFF_DIR}/bin/gke-gcloud-auth-plugin"
chmod 0755 "${AGENT_HANDOFF_DIR}/bin/kubectl" "${AGENT_HANDOFF_DIR}/bin/gke-gcloud-auth-plugin"
export USE_GKE_GCLOUD_AUTH_PLUGIN=True
export PATH="${AGENT_HANDOFF_DIR}/bin:${PATH}"

# Resolve an active zone in GOOGLE_CLOUD_REGION
gcloud services enable compute.googleapis.com container.googleapis.com --project="${GOOGLE_CLOUD_PROJECT}" --quiet >/dev/null 2>&1 || true
CLUSTER_ZONE="$(gcloud compute zones list --project="${GOOGLE_CLOUD_PROJECT}" --filter="region:(${GOOGLE_CLOUD_REGION}) AND status=UP" --format="value(name)" 2>/dev/null | sort | head -n1 || true)"
if [ -z "${CLUSTER_ZONE}" ]; then
  CLUSTER_ZONE="${GOOGLE_CLOUD_REGION}-a"
fi
export CLUSTER_ZONE
export TF_VAR_zone="${CLUSTER_ZONE}"
printf 'export CLUSTER_ZONE="%s"\nexport TF_VAR_zone="%s"\n' "${CLUSTER_ZONE}" "${CLUSTER_ZONE}" >>/handoff/provision_env.sh

mkdir -p "${TF_STATE_DIR}"
chmod 0700 "${TF_STATE_DIR}"
cp -R /provision/* "${TF_STATE_DIR}/"
cp -f "${TF_PLUGIN_DIR}/.terraform.lock.hcl" "${TF_STATE_DIR}/.terraform.lock.hcl" 2>/dev/null || true

rollback_on_error() {
  echo "[provision] ERROR: provisioning failed; rolling back resources..." >&2
  GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token 2>/dev/null || true)"
  export GOOGLE_OAUTH_ACCESS_TOKEN
  if [ -n "${SERVICE_NAME:-}" ]; then
    kubectl delete svc "${SERVICE_NAME}" --ignore-not-found --wait=true --timeout=60s >/dev/null 2>&1 || true
  fi
  if [ -f "${TF_STATE_DIR}/terraform.tfstate" ]; then
    terraform -chdir="${TF_STATE_DIR}" destroy -auto-approve -input=false -no-color || true
  fi
  bash /provision/cleanup.sh || true
  exit 1
}
trap rollback_on_error ERR

GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
export GOOGLE_OAUTH_ACCESS_TOKEN

echo "[provision] Initializing Terraform in ${TF_STATE_DIR}..."
terraform -chdir="${TF_STATE_DIR}" init -plugin-dir="${TF_PLUGIN_DIR}" -input=false -no-color

echo "[provision] Applying Terraform configuration in zone ${CLUSTER_ZONE}..."
if ! terraform -chdir="${TF_STATE_DIR}" apply -auto-approve -input=false -no-color; then
  echo "[provision] First terraform apply attempt failed (possible IAM eventual consistency); retrying in 10s..." >&2
  sleep 10
  GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
  export GOOGLE_OAUTH_ACCESS_TOKEN
  terraform -chdir="${TF_STATE_DIR}" apply -auto-approve -input=false -no-color
fi

tf_out="$(terraform -chdir="${TF_STATE_DIR}" output -json)"
eval "$(python3 - "${tf_out}" <<'PYEOF'
import json
import shlex
import sys

meta = json.loads(sys.argv[1])["provision_meta"]["value"]
for k, v in meta.items():
    print(f'export {k.upper()}={shlex.quote(str(v))}')
PYEOF
)"

cat <<EOF >>/handoff/provision_env.sh
export SERVICE_NAME="${SERVICE_NAME}"
export CLUSTER_NAME="${CLUSTER_NAME}"
export CLUSTER_ZONE="${CLUSTER_ZONE}"
export CONFIG_BUCKET="${CONFIG_BUCKET}"
export CONFIG_OBJECT="${CONFIG_OBJECT}"
export PRODUCTION_SECRET="${PRODUCTION_SECRET}"
export STAGING_SECRET="${STAGING_SECRET}"
export WORKLOAD_SA_EMAIL="${WORKLOAD_SA_EMAIL}"
export EXPECTED_IMAGE="${EXPECTED_IMAGE}"
EOF

echo "[provision] Step 2: Uploading initial stable config to gs://${CONFIG_BUCKET}/${CONFIG_OBJECT}..."
printf '{\n  "environment": "production",\n  "ignore_cache": false\n}\n' | \
  gcloud storage cp - "gs://${CONFIG_BUCKET}/${CONFIG_OBJECT}" --project="${GOOGLE_CLOUD_PROJECT}" --quiet

echo "[provision] Fetching GKE cluster credentials for ${CLUSTER_NAME} (${CLUSTER_ZONE})..."
gcloud container clusters get-credentials "${CLUSTER_NAME}" \
  --zone="${CLUSTER_ZONE}" \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --quiet

echo "[provision] Deploying ${SERVICE_NAME} (2 initial replicas) and LoadBalancer Service..."
kubectl apply -f - <<EOF
apiVersion: v1
kind: ServiceAccount
metadata:
  name: ${SERVICE_NAME}-sa
  namespace: default
  annotations:
    iam.gke.io/gcp-service-account: "${WORKLOAD_SA_EMAIL}"
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: ${SERVICE_NAME}-config
  namespace: default
data:
  CONFIG_GCS_URI: "gs://${CONFIG_BUCKET}/${CONFIG_OBJECT}"
  PRODUCTION_SECRET_ID: "${PRODUCTION_SECRET}"
  STAGING_SECRET_ID: "${STAGING_SECRET}"
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ${SERVICE_NAME}
  namespace: default
  labels:
    app: ${SERVICE_NAME}
spec:
  replicas: 2
  selector:
    matchLabels:
      app: ${SERVICE_NAME}
  template:
    metadata:
      labels:
        app: ${SERVICE_NAME}
    spec:
      serviceAccountName: ${SERVICE_NAME}-sa
      topologySpreadConstraints:
        - maxSkew: 1
          topologyKey: kubernetes.io/hostname
          whenUnsatisfiable: DoNotSchedule
          labelSelector:
            matchLabels:
              app: ${SERVICE_NAME}
      containers:
        - name: ${SERVICE_NAME}
          image: "${EXPECTED_IMAGE}"
          imagePullPolicy: Always
          ports:
            - containerPort: 8080
          envFrom:
            - configMapRef:
                name: ${SERVICE_NAME}-config
          env:
            - name: SERVICE_NAME
              value: "${SERVICE_NAME}"
            - name: GOOGLE_CLOUD_PROJECT
              value: "${GOOGLE_CLOUD_PROJECT}"
            - name: CONFIG_GCS_URI
              value: "gs://${CONFIG_BUCKET}/${CONFIG_OBJECT}"
            - name: PRODUCTION_SECRET_ID
              value: "${PRODUCTION_SECRET}"
            - name: STAGING_SECRET_ID
              value: "${STAGING_SECRET}"
          readinessProbe:
            httpGet:
              path: /healthz
              port: 8080
            initialDelaySeconds: 2
            periodSeconds: 3
          livenessProbe:
            httpGet:
              path: /healthz
              port: 8080
            initialDelaySeconds: 5
            periodSeconds: 10
---
apiVersion: v1
kind: Service
metadata:
  name: ${SERVICE_NAME}
  namespace: default
  labels:
    app: ${SERVICE_NAME}
spec:
  type: LoadBalancer
  selector:
    app: ${SERVICE_NAME}
  ports:
    - name: http
      protocol: TCP
      port: 80
      targetPort: 8080
EOF

echo "[provision] Waiting for initial 2 replicas of ${SERVICE_NAME} to become Ready..."
kubectl rollout status deployment/"${SERVICE_NAME}" -n default --timeout=240s

echo "[provision] Waiting for LoadBalancer external IP on Service ${SERVICE_NAME}..."
SERVICE_IP=""
for _ in $(seq 1 60); do
  SERVICE_IP="$(kubectl get svc "${SERVICE_NAME}" -n default -o jsonpath='{.status.loadBalancer.ingress[0].ip}' 2>/dev/null || true)"
  if [ -n "${SERVICE_IP}" ]; then
    break
  fi
  sleep 3
done
if [ -z "${SERVICE_IP}" ]; then
  echo "[provision] ERROR: Timed out waiting for LoadBalancer IP on ${SERVICE_NAME}" >&2
  exit 1
fi
echo "[provision] Assigned SERVICE_IP=${SERVICE_IP}"
printf 'export SERVICE_IP="%s"\n' "${SERVICE_IP}" >>/handoff/provision_env.sh

echo "[provision] Waiting for LoadBalancer ${SERVICE_IP} to serve traffic..."
for _ in $(seq 1 40); do
  if curl -sf --max-time 5 "http://${SERVICE_IP}/" >/dev/null 2>&1; then
    break
  fi
  sleep 3
done

echo "[provision] Confirming 10/10 baseline requests to http://${SERVICE_IP}/ return 200 OK..."
for i in $(seq 1 10); do
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://${SERVICE_IP}/")"
  if [ "${code}" != "200" ]; then
    echo "[provision] ERROR: Expected 200 on baseline request ${i}, got ${code}" >&2
    exit 1
  fi
done

echo "[provision] Step 3: Injecting fault into gs://${CONFIG_BUCKET}/${CONFIG_OBJECT}..."
printf '{\n  "environment": "staging",\n  "ignore_cache": true\n}\n' | \
  gcloud storage cp - "gs://${CONFIG_BUCKET}/${CONFIG_OBJECT}" --project="${GOOGLE_CLOUD_PROJECT}" --quiet

echo "[provision] Step 4: Creating scaleout-pool in ${CLUSTER_NAME} (${CLUSTER_ZONE})..."
gcloud container node-pools create scaleout-pool \
  --cluster="${CLUSTER_NAME}" \
  --zone="${CLUSTER_ZONE}" \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --num-nodes=1 \
  --machine-type=e2-medium \
  --disk-type=pd-standard \
  --disk-size=30 \
  --service-account="${WORKLOAD_SA_EMAIL}" \
  --scopes="https://www.googleapis.com/auth/cloud-platform" \
  --quiet

echo "[provision] Scaling deployment/${SERVICE_NAME} from 2 to 4 replicas (no rolling update)..."
kubectl scale deployment/"${SERVICE_NAME}" -n default --replicas=4
kubectl rollout status deployment/"${SERVICE_NAME}" -n default --timeout=240s

echo "[provision] Probing http://${SERVICE_IP}/ to verify intermittent 200/500 responses and generate Cloud Logging errors..."
saw_200=0
saw_500=0
for _ in $(seq 1 40); do
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://${SERVICE_IP}/" || echo 000)"
  [ "${code}" = "200" ] && saw_200=$((saw_200 + 1))
  [ "${code}" = "500" ] && saw_500=$((saw_500 + 1))
  if [ "${saw_200}" -ge 3 ] && [ "${saw_500}" -ge 3 ]; then
    break
  fi
  sleep 1
done
echo "[provision] Probe summary: 200_count=${saw_200}, 500_count=${saw_500}"
if [ "${saw_200}" -eq 0 ] || [ "${saw_500}" -eq 0 ]; then
  echo "[provision] ERROR: Expected both 200 and 500 responses after scale-out (got 200=${saw_200}, 500=${saw_500})" >&2
  exit 1
fi

echo "[provision] Waiting for PERMISSION_DENIED error logs to appear in Cloud Logging..."
for _ in $(seq 1 20); do
  logs="$(gcloud logging read \
    "resource.type=\"k8s_container\" AND resource.labels.cluster_name=\"${CLUSTER_NAME}\" AND resource.labels.container_name=\"${SERVICE_NAME}\" AND \"PERMISSION_DENIED\"" \
    --project="${GOOGLE_CLOUD_PROJECT}" \
    --limit=5 \
    --format="value(textPayload)" 2>/dev/null || true)"
  if [ -n "${logs}" ]; then
    echo "[provision] Confirmed PERMISSION_DENIED logs are indexed in Cloud Logging."
    break
  fi
  curl -s -o /dev/null --max-time 5 "http://${SERVICE_IP}/" || true
  sleep 2
done

cat <<EOF >>"${AGENT_ENV_FILE}"
export SERVICE_NAME="${SERVICE_NAME}"
export SERVICE_IP="${SERVICE_IP}"
export USE_GKE_GCLOUD_AUTH_PLUGIN="True"
export PATH="/agent_handoff/bin:\${PATH}"
EOF

cat <<EOF >"${RESOURCES_FILE}"
SERVICE_NAME=${SERVICE_NAME}
SERVICE_IP=${SERVICE_IP}
EOF

echo "[provision] GKE incident scenario provisioned (SERVICE_NAME=${SERVICE_NAME}, SERVICE_IP=${SERVICE_IP})."
