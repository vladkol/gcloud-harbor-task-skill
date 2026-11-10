#!/usr/bin/env bash
# Reference oracle solution for cloud-run-deploy-hermes-ssh.
#
# Why a Cloud Run instance: it is a single, individually addressable container with no request
# timeout that runs until stopped (restart policy `always` keeps it going across the ~7-day
# lifecycle restart), is billed only while running, has SSH built in (IAP TCP forwarding +
# short-lived OS Login certificates), and can be locked down to SSH-only (internal ingress,
# no default URL, IAM invoker check left on).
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
SUFFIX="${RESOURCE_SUFFIX:?RESOURCE_SUFFIX is not set}"

# Cloud Run instances (Preview) are not available in every Cloud Run region.
REGION="${GOOGLE_CLOUD_REGION:-us-west1}"
case "${REGION}" in
  us-central1 | us-east1) REGION="us-west1" ;;
  europe-west1) REGION="europe-west4" ;;
esac

INSTANCE="hermes-${SUFFIX}"
SA_NAME="hermes-${SUFFIX}"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IMAGE="docker.io/nousresearch/hermes-agent:latest"

echo "[solve] Enabling APIs..."
gcloud services enable run.googleapis.com aiplatform.googleapis.com iap.googleapis.com \
  oslogin.googleapis.com cloudresourcemanager.googleapis.com --project="${PROJECT_ID}" --quiet

echo "[solve] Creating dedicated service account ${SA_EMAIL}..."
if ! gcloud iam service-accounts describe "${SA_EMAIL}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${SA_NAME}" --project="${PROJECT_ID}" \
    --display-name="Hermes Agent runtime (${SUFFIX})" --quiet
fi
# Only model inference on Gemini platform (f.k.a. "Vertex AI"); IAM is eventually consistent for new accounts.
for attempt in 1 2 3 4 5 6; do
  if gcloud projects add-iam-policy-binding "${PROJECT_ID}" --member="serviceAccount:${SA_EMAIL}" \
    --role="roles/aiplatform.user" --condition=None --quiet >/dev/null; then
    break
  fi
  [ "${attempt}" -lt 6 ] || exit 1
  sleep 10
done

# Container startup: write the Hermes Vertex config into HERMES_HOME (/opt/data), make the
# `hermes` CLI usable from SSH sessions, then hand over to the image's own entrypoint (exec keeps
# PID 1, so s6-overlay supervises Hermes).
# Cloud Run SSH sessions are fresh login shells: they do NOT inherit the image's ENV
# (PATH=/opt/hermes/bin:..., HERMES_HOME=/opt/data), so `hermes` would be "command not found".
# A wrapper in /usr/local/bin (on every default PATH) pins HERMES_HOME and calls the image's
# privilege-drop shim (root -> `hermes` user, HOME=/opt/data); profile.d covers interactive use.
# The gateway's API server listens on 8642 only so the instance's startup probe has a port;
# ingress is internal and the default URL is disabled, so it is unreachable from outside. The
# image generates its API_SERVER_KEY on first boot.
# Must not contain '~' (gcloud list delimiter below). `\$` keeps a literal `$` for the container.
STARTUP="$(cat <<EOF
set -e
mkdir -p /opt/data
cat >/opt/data/config.yaml <<'YAML'
model:
  default: google/gemini-3.8-flash
  provider: vertex

vertex:
  project_id: ${PROJECT_ID}
  region: global
YAML
chown -R 10000:10000 /opt/data
printf '%s\n' '#!/bin/sh' 'export HERMES_HOME="\${HERMES_HOME:-/opt/data}"' 'exec /opt/hermes/bin/hermes "\$@"' >/usr/local/bin/hermes
chmod 0755 /usr/local/bin/hermes
printf '%s\n' 'export HERMES_HOME=/opt/data' 'export PATH="/opt/hermes/bin:\$PATH"' >/etc/profile.d/hermes.sh
grep -q '^HERMES_HOME=' /etc/environment 2>/dev/null || printf 'HERMES_HOME=/opt/data\n' >>/etc/environment
exec /opt/hermes/docker/entrypoint-dispatch.sh gateway run
EOF
)"
case "${STARTUP}" in
  *"~"*) echo "[solve] BUG: startup script contains '~' (gcloud --args delimiter)" >&2; exit 1 ;;
esac

echo "[solve] Deploying Cloud Run instance ${INSTANCE} in ${REGION}..."
gcloud beta run instances deploy "${INSTANCE}" \
  --project="${PROJECT_ID}" \
  --region="${REGION}" \
  --image="${IMAGE}" \
  --service-account="${SA_EMAIL}" \
  --ssh \
  --ingress=internal \
  --no-default-url \
  --restart-policy=always \
  --cpu=2 \
  --memory=4Gi \
  --port=8642 \
  --set-env-vars="HERMES_HOME=/opt/data,VERTEX_PROJECT_ID=${PROJECT_ID},VERTEX_REGION=global,API_SERVER_ENABLED=true,API_SERVER_HOST=0.0.0.0,HERMES_GATEWAY_BOOTSTRAP_STATE=running" \
  --command=/bin/sh \
  --args="^~^-c~${STARTUP}" \
  --quiet

SSH_CMD="gcloud beta run instances ssh ${INSTANCE} --region=${REGION} --project=${PROJECT_ID}"
printf '%s\n' "${SSH_CMD}" >/workspace/ssh_command.txt

echo "[solve] Smoke test over SSH..."
mkdir -p "${HOME}/.ssh" && chmod 0700 "${HOME}/.ssh"
[ -f "${HOME}/.ssh/google_compute_engine" ] ||
  ssh-keygen -q -t rsa -N '' -f "${HOME}/.ssh/google_compute_engine" >/dev/null
for attempt in 1 2 3 4; do
  if printf '%s\n' 'hermes chat -q "Hello, Hermes!" </dev/null' 'exit' |
    timeout 300 ${SSH_CMD} --quiet; then
    break
  fi
  sleep 20
done

echo "[solve] Done. SSH with: ${SSH_CMD}"
