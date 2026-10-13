#!/usr/bin/env bash
# Stage 1: Standardized Pre-Provisioning Entrypoint (Task-Specific).
# Runs in the isolated `provision` container with ADMIN_AVAILABLE_ROLES before the agent starts.
# Supporting files in `provision/` (e.g. `main.tf`, `app.py`, seed files) are mounted at `/provision:ro`.
#
# Pre-populated environment variables:
#   - $GOOGLE_CLOUD_PROJECT (mandatory project ID)
#   - $GOOGLE_CLOUD_REGION  (mandatory region, also available as $REGION)
#   - $RESOURCE_SUFFIX      (auto-generated 8-hex-char unique suffix for concurrency-safe naming)
#   - $RESOURCES_FILE       (/handoff/resources.txt -> copied read-only to /workspace/resources.txt in main)
#   - $AGENT_ENV_FILE       (/handoff/agent_env.sh -> auto-sourced in main's shell and exposed as GCE attributes)
#   - $TF_STATE_DIR         (/handoff/tfstate -> root-only 0700 state directory for Terraform tasks, isolated from Agent)
#   - $TF_PLUGIN_DIR        (/opt/terraform-plugins -> pre-cached offline hashicorp/google provider)
set -euo pipefail

# ==============================================================================
# Option A: Provisioning with `gcloud` CLI (for simple tasks)
# ==============================================================================
# TARGET_BUCKET="harbor-eval-${RESOURCE_SUFFIX}"
# gcloud storage buckets create "gs://${TARGET_BUCKET}" \
#   --project="${GOOGLE_CLOUD_PROJECT}" \
#   --location="${GOOGLE_CLOUD_REGION}" \
#   --uniform-bucket-level-access \
#   --quiet
# printf 'export TARGET_BUCKET="%s"\n' "${TARGET_BUCKET}" >> "${AGENT_ENV_FILE}"

# ==============================================================================
# Option B: Provisioning with Terraform (`provision/main.tf`, with rollback on failure)
# ==============================================================================
# mkdir -p "${TF_STATE_DIR}"
# cp -R /provision/* "${TF_STATE_DIR}/"
# cp -f "${TF_PLUGIN_DIR}/.terraform.lock.hcl" "${TF_STATE_DIR}/.terraform.lock.hcl" 2>/dev/null || true
# GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
# export GOOGLE_OAUTH_ACCESS_TOKEN
# terraform -chdir="${TF_STATE_DIR}" init -plugin-dir="${TF_PLUGIN_DIR}" -input=false -no-color
# if ! terraform -chdir="${TF_STATE_DIR}" apply -auto-approve -input=false -no-color; then
#   echo "[provision] ERROR: terraform apply failed; rolling back with terraform destroy..." >&2
#   terraform -chdir="${TF_STATE_DIR}" destroy -auto-approve -input=false -no-color || true
#   exit 1
# fi

cat <<EOF > "${RESOURCES_FILE}"
Provisioned Google Cloud Resources:
- Project ID: ${GOOGLE_CLOUD_PROJECT}
- Region: ${GOOGLE_CLOUD_REGION}
- Resource Suffix: ${RESOURCE_SUFFIX}
EOF

echo "Pre-provisioning complete."
