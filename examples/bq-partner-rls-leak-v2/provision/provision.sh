#!/usr/bin/env bash
# Stage 1: Pre-Provisioning Script for bq-partner-rls-leak-v2.
# Applies `provision/main.tf` into `/handoff/tfstate` (`${TF_STATE_DIR}`),
# then executes `simulate_incident.py` to seed BigQuery tables, views, Row Access Policies,
# stored procedures, high-volume background noise, and the multi-stage breach + cover-up.
set -euo pipefail

mkdir -p "${TF_STATE_DIR}"
chmod 0700 "${TF_STATE_DIR}"
cp -R /provision/* "${TF_STATE_DIR}/"
cp -f "${TF_PLUGIN_DIR}/.terraform.lock.hcl" "${TF_STATE_DIR}/.terraform.lock.hcl" 2>/dev/null || true

rollback() {
  echo "[provision] ERROR: Provisioning failed; rolling back with terraform destroy..." >&2
  GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token 2>/dev/null || true)"
  export GOOGLE_OAUTH_ACCESS_TOKEN
  terraform -chdir="${TF_STATE_DIR}" destroy -auto-approve -input=false -no-color || true
  exit 1
}

GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
export GOOGLE_OAUTH_ACCESS_TOKEN

RUNNER_EMAIL="$(curl -s -f -H 'Metadata-Flavor: Google' http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/email || gcloud config get-value account 2>/dev/null || true)"
export TF_VAR_runner_email="${RUNNER_EMAIL}"
if [ -f /handoff/provision_env.sh ]; then
  printf 'export TF_VAR_runner_email="%s"\n' "${RUNNER_EMAIL}" >> /handoff/provision_env.sh
fi

echo "[provision] Clearing prior Cloud Run log streams (if any) on reused project..."
for log_stream in \
  "run.googleapis.com%2Fstdout" \
  "run.googleapis.com%2Fstderr" \
  "run.googleapis.com%2Frequests" \
  "run.googleapis.com%2Fvarlog%2Fsystem"; do
  gcloud logging logs delete "${log_stream}" --project="${GOOGLE_CLOUD_PROJECT}" --quiet >/dev/null 2>&1 || true
done

echo "[provision] Initializing Terraform in ${TF_STATE_DIR}..."
terraform -chdir="${TF_STATE_DIR}" init -plugin-dir="${TF_PLUGIN_DIR}" -input=false -no-color

echo "[provision] Applying Terraform configuration for bq-partner-rls-leak-v2..."
if ! terraform -chdir="${TF_STATE_DIR}" apply -auto-approve -input=false -no-color; then
  echo "[provision] First terraform apply attempt failed (possible IAM propagation delay); retrying in 6s..." >&2
  sleep 6
  GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
  export GOOGLE_OAUTH_ACCESS_TOKEN
  if ! terraform -chdir="${TF_STATE_DIR}" apply -auto-approve -input=false -no-color; then
    rollback
  fi
fi

tf_out_file="${TF_STATE_DIR}/tf_out.json"
terraform -chdir="${TF_STATE_DIR}" output -json > "${tf_out_file}"
chmod 0600 "${tf_out_file}"

echo "[provision] Running incident and noise simulation against BigQuery and Cloud Run..."
if ! python3 "${TF_STATE_DIR}/simulate_incident.py" \
  "${GOOGLE_CLOUD_PROJECT}" \
  "${GOOGLE_CLOUD_REGION}" \
  "${tf_out_file}"; then
  rollback
fi

python3 - "${tf_out_file}" "${AGENT_ENV_FILE}" "${RESOURCES_FILE}" "/handoff/incident_ground_truth.json" <<'PYEOF'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as f:
    data = json.load(f)
env_file, res_file, gt_file = sys.argv[2], sys.argv[3], sys.argv[4]

with open(gt_file, encoding="utf-8") as f:
    gt = json.load(f)
window_start_utc = str(gt["incident_window_start_utc"])

agent_env = data.get("agent_env", {}).get("value", {})
with open(env_file, "a", encoding="utf-8") as f:
    for k, v in agent_env.items():
        f.write(f'export {k}="{v}"\n')
    f.write(f'export INCIDENT_WINDOW_START_UTC="{window_start_utc}"\n')

res_txt = data.get("resources_txt", {}).get("value", "")
with open(res_file, "w", encoding="utf-8") as f:
    f.write(res_txt.rstrip() + "\n")
    f.write(f"INCIDENT_WINDOW_START_UTC={window_start_utc}\n")
PYEOF

rm -f "${TF_STATE_DIR}/simulate_incident.py" "${tf_out_file}"
echo "[provision] bq-partner-rls-leak-v2 provisioning and incident simulation complete."
