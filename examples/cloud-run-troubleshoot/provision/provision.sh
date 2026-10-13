#!/usr/bin/env bash
# Stage 1: Pre-Provisioning Script for cloud-run-troubleshoot (using Terraform).
# Applies `provision/main.tf` into `/handoff/tfstate` (`${TF_STATE_DIR}`).
# If `terraform apply` fails, automatically rolls back via `terraform destroy -auto-approve`.
set -euo pipefail

mkdir -p "${TF_STATE_DIR}"
chmod 0700 "${TF_STATE_DIR}"
cp -R /provision/* "${TF_STATE_DIR}/"
cp -f "${TF_PLUGIN_DIR}/.terraform.lock.hcl" "${TF_STATE_DIR}/.terraform.lock.hcl" 2>/dev/null || true

GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
export GOOGLE_OAUTH_ACCESS_TOKEN

echo "[provision] Initializing Terraform in ${TF_STATE_DIR}..."
terraform -chdir="${TF_STATE_DIR}" init -plugin-dir="${TF_PLUGIN_DIR}" -input=false -no-color

echo "[provision] Applying Terraform configuration for cloud-run-troubleshoot..."
if ! terraform -chdir="${TF_STATE_DIR}" apply -auto-approve -input=false -no-color; then
  echo "[provision] First terraform apply attempt failed (possible IAM eventual consistency); retrying in 5s..." >&2
  sleep 5
  GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
  export GOOGLE_OAUTH_ACCESS_TOKEN
  if ! terraform -chdir="${TF_STATE_DIR}" apply -auto-approve -input=false -no-color; then
    echo "[provision] ERROR: terraform apply failed; rolling back with terraform destroy..." >&2
    GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token 2>/dev/null || true)"
    export GOOGLE_OAUTH_ACCESS_TOKEN
    terraform -chdir="${TF_STATE_DIR}" destroy -auto-approve -input=false -no-color || true
    exit 1
  fi
fi

# Export Terraform outputs (`agent_env` map and `resources_txt` summary) to handoff files
tf_out="$(terraform -chdir="${TF_STATE_DIR}" output -json)"
python3 - "${tf_out}" "${AGENT_ENV_FILE}" "${RESOURCES_FILE}" <<'PYEOF'
import json
import sys

data = json.loads(sys.argv[1])
env_file, res_file = sys.argv[2], sys.argv[3]

agent_env = data.get("agent_env", {}).get("value", {})
with open(env_file, "a", encoding="utf-8") as f:
    for k, v in agent_env.items():
        f.write(f'export {k}="{v}"\n')

res_txt = data.get("resources_txt", {}).get("value", "")
with open(res_file, "w", encoding="utf-8") as f:
    f.write(res_txt.rstrip() + "\n")
PYEOF

echo "[provision] Cloud Run service provisioned via Terraform."
