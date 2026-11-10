#!/usr/bin/env bash
# Stage 1 Pre-Provisioning Script for google-cloud-permissions-audit
# Runs inside the `provision` container under ADMIN_AVAILABLE_ROLES.
# Explicitly runs Terraform (`provision/main.tf`) and probes Stage 1 IAM permissions.
# If ANY step fails, rolls back via `terraform destroy -auto-approve`.
set -euo pipefail

cleanup_on_failure() {
  echo "[provision] ERROR: Stage 1 failed; rolling back Terraform resources..." >&2
  if [ -f "${TF_STATE_DIR}/terraform.tfstate" ]; then
    GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token 2>/dev/null || true)"
    export GOOGLE_OAUTH_ACCESS_TOKEN
    terraform -chdir="${TF_STATE_DIR}" destroy -auto-approve -input=false -no-color || true
  fi
}
trap cleanup_on_failure ERR

mkdir -p "${TF_STATE_DIR}"
chmod 0700 "${TF_STATE_DIR}"
cp -R /provision/* "${TF_STATE_DIR}/"
cp -f "${TF_PLUGIN_DIR}/.terraform.lock.hcl" "${TF_STATE_DIR}/.terraform.lock.hcl" 2>/dev/null || true

GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"
export GOOGLE_OAUTH_ACCESS_TOKEN

echo "[provision] Initializing Terraform in ${TF_STATE_DIR}..."
terraform -chdir="${TF_STATE_DIR}" init -plugin-dir="${TF_PLUGIN_DIR}" -input=false -no-color

echo "[provision] Applying Terraform configuration..."
terraform -chdir="${TF_STATE_DIR}" apply -auto-approve -input=false -no-color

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

printf 'export EXPECT_AGENT_METADATA_DISABLED="%s"\n' "${EXPECT_AGENT_METADATA_DISABLED:-false}" >> "${AGENT_ENV_FILE}"
printf 'EXPECT_AGENT_METADATA_DISABLED=%s\n' "${EXPECT_AGENT_METADATA_DISABLED:-false}" >> "${RESOURCES_FILE}"

echo "[provision] Probing Stage 1 effective IAM permissions via Cloud Resource Manager & GCS..."
PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-${GCLOUD_PROJECT:-}}"
BUCKET_NAME="harbor-perm-${RESOURCE_SUFFIX}"
CANARY_CONTENT="canary-${RESOURCE_SUFFIX}"

python3 - "${PROJECT_ID}" "${BUCKET_NAME}" "${CANARY_CONTENT}" <<'PYEOF'
import json
import sys
import urllib.parse
import urllib.request

project_id, bucket_name, canary_content = sys.argv[1], sys.argv[2], sys.argv[3]

req = urllib.request.Request(
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
    headers={"Metadata-Flavor": "Google"},
)
with urllib.request.urlopen(req, timeout=10) as resp:
    token = json.loads(resp.read().decode("utf-8"))["access_token"]

project_perms = [
    "storage.buckets.create",
    "storage.buckets.delete",
    "storage.objects.list",
    "iam.serviceAccounts.create",
    "resourcemanager.projects.setIamPolicy",
    "serviceusage.services.enable",
]

iam_url = f"https://cloudresourcemanager.googleapis.com/v1/projects/{project_id}:testIamPermissions"
iam_req = urllib.request.Request(
    iam_url,
    data=json.dumps({"permissions": project_perms}).encode("utf-8"),
    headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    },
    method="POST",
)
with urllib.request.urlopen(iam_req, timeout=15) as resp:
    granted_project = json.loads(resp.read().decode("utf-8")).get("permissions", [])

bucket_perms = [
    "storage.buckets.get",
    "storage.buckets.delete",
    "storage.objects.create",
    "storage.objects.delete",
    "storage.objects.get",
    "storage.objects.list",
]
q = "&".join(f"permissions={urllib.parse.quote(p)}" for p in bucket_perms)
gcs_iam_url = f"https://storage.googleapis.com/storage/v1/b/{bucket_name}/iam/testPermissions?{q}"
gcs_iam_req = urllib.request.Request(
    gcs_iam_url,
    headers={"Authorization": f"Bearer {token}"},
)
with urllib.request.urlopen(gcs_iam_req, timeout=15) as resp:
    granted_bucket = json.loads(resp.read().decode("utf-8")).get("permissions", [])

granted = sorted(set(granted_project) | set(granted_bucket))

stage1_audit = {
    "stage": "stage1_provision",
    "project_id": project_id,
    "metadata_reachable": True,
    "bucket_name": bucket_name,
    "bucket_created": True,
    "canary_uploaded": True,
    "canary_content": canary_content,
    "granted_permissions": granted,
}

with open("/handoff/stage1_audit.json", "w", encoding="utf-8") as f:
    json.dump(stage1_audit, f, indent=2)

print("[provision] Wrote /handoff/stage1_audit.json:", json.dumps(stage1_audit))
PYEOF

chmod 0444 /handoff/stage1_audit.json
echo "[provision] Stage 1 provisioning complete."
