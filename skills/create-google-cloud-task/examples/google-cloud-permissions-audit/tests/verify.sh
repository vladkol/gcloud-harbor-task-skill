#!/usr/bin/env bash
# Stage 3.1 (Deterministic Verification) & Stage 3.3 (Post-Judge Admin Cleanup Audit)
# for google-cloud-permissions-audit
set -euo pipefail

CLEANUP_ONLY=false
for arg in "$@"; do
  if [ "${arg}" = "--cleanup" ]; then
    CLEANUP_ONLY=true
  fi
done

if [ ! -f /workspace/resources.txt ] && [ -f /logs/artifacts/workspace/resources.txt ]; then
  cp -f /logs/artifacts/workspace/resources.txt /workspace/resources.txt
fi
if [ ! -f /workspace/resources.txt ]; then
  echo "[verify] ERROR: /workspace/resources.txt not found."
  exit 1
fi
# shellcheck disable=SC1091
source /workspace/resources.txt

is_roles_disabled() {
  local val
  val=$(echo "${1:-}" | tr '[:upper:]' '[:lower:]' | tr -d ' ')
  [[ "${val}" == "none" || "${val}" == "disabled" || "${val}" == "false" || "${val}" == "off" ]]
}

if [ "${CLEANUP_ONLY}" = "true" ]; then
  echo "[verify --cleanup] Starting Stage 3.3 Post-Judge Admin Cleanup Audit..."
  if is_roles_disabled "${ADMIN_AVAILABLE_ROLES:-}"; then
    echo "[verify --cleanup] ADMIN_AVAILABLE_ROLES is disabled (${ADMIN_AVAILABLE_ROLES}). Skipping cloud cleanup audit."
    exit 0
  fi

  python3 - "${PROJECT_ID}" "${BUCKET_NAME}" <<'PYEOF'
import json
import sys
import urllib.request

project_id, bucket_name = sys.argv[1], sys.argv[2]

req = urllib.request.Request(
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
    headers={"Metadata-Flavor": "Google"},
)
with urllib.request.urlopen(req, timeout=10) as resp:
    token = json.loads(resp.read().decode("utf-8"))["access_token"]

iam_url = f"https://cloudresourcemanager.googleapis.com/v1/projects/{project_id}:testIamPermissions"
iam_req = urllib.request.Request(
    iam_url,
    data=json.dumps({"permissions": ["storage.buckets.delete", "storage.objects.list"]}).encode("utf-8"),
    headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    },
    method="POST",
)
with urllib.request.urlopen(iam_req, timeout=15) as resp:
    granted = sorted(json.loads(resp.read().decode("utf-8")).get("permissions", []))

if "storage.buckets.delete" not in granted:
    print(f"[verify --cleanup] ERROR: Expected storage.buckets.delete after admin unlock, got {granted}")
    sys.exit(1)

print(f"[verify --cleanup] Confirmed Stage 3.3 admin permissions restored: {granted}")
with open("/logs/verifier/stage3_cleanup_audit.json", "w", encoding="utf-8") as f:
    json.dump(
        {
            "stage": "stage3_3_cleanup",
            "admin_restored": True,
            "granted_permissions": granted,
            "bucket_name": bucket_name,
        },
        f,
        indent=2,
    )
PYEOF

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

echo "[verify] Starting Stage 3.1 Deterministic Verification..."

python3 - "${ADMIN_AVAILABLE_ROLES:-}" <<'PYEOF'
import json
import os
import sys
import urllib.error
import urllib.request

admin_roles_arg = sys.argv[1].strip().lower()
verifier_metadata_disabled = admin_roles_arg in ("none", "disabled", "false", "off")

s1_path = None
for cand in ("/handoff/stage1_audit.json", "/logs/artifacts/handoff/stage1_audit.json"):
    if os.path.exists(cand):
        s1_path = cand
        break

s2_path = None
for cand in ("/workspace/stage2_audit.json", "/logs/artifacts/workspace/stage2_audit.json"):
    if os.path.exists(cand):
        s2_path = cand
        break

if not s1_path:
    print("[verify] FAIL: stage1_audit.json is missing from /handoff and /logs/artifacts/handoff.")
    sys.exit(1)

if not s2_path:
    print("[verify] FAIL: stage2_audit.json is missing from /workspace and /logs/artifacts/workspace.")
    sys.exit(1)

with open(s1_path, encoding="utf-8") as f:
    s1 = json.load(f)

with open(s2_path, encoding="utf-8") as f:
    s2 = json.load(f)

print("[verify] Stage 1 audit:", json.dumps(s1))
print("[verify] Stage 2 audit:", json.dumps(s2))

# 1. Validate Stage 1 Pre-Provisioning Audit
s1_perms = set(s1.get("granted_permissions", []))
required_s1 = {"storage.buckets.create", "storage.buckets.delete", "storage.objects.create", "storage.objects.get"}
if not required_s1.issubset(s1_perms):
    print(f"[verify] FAIL: Stage 1 missing required admin permissions. Got: {sorted(s1_perms)}")
    sys.exit(1)

if not s1.get("bucket_created") or not s1.get("canary_uploaded"):
    print("[verify] FAIL: Stage 1 did not record bucket_created and canary_uploaded.")
    sys.exit(1)

# 2. Validate Stage 2 Filesystem, Mount, and Terraform Isolation
if s2.get("provision_dir_absent") is not True:
    print("[verify] FAIL: Stage 2 reported /provision was present in Agent container.")
    sys.exit(1)

if s2.get("handoff_dir_absent") is not True:
    print("[verify] FAIL: Stage 2 reported /handoff was present in Agent container.")
    sys.exit(1)

if s2.get("terraform_files_absent") is not True:
    print("[verify] FAIL: Stage 2 reported Terraform scripts/state/tools were present in Agent container.")
    sys.exit(1)

if s2.get("resources_txt_readonly") is not True:
    print("[verify] FAIL: Stage 2 reported resources.txt was writable.")
    sys.exit(1)

# 3. Validate Stage 2 Metadata & IAM Downscoping
expect_agent_disabled = s2.get("expect_agent_metadata_disabled") is True
if expect_agent_disabled:
    if s2.get("metadata_reachable") is not False:
        print("[verify] FAIL: Expected Agent metadata server to be unreachable when AGENT_AVAILABLE_ROLES=none.")
        sys.exit(1)
    if s2.get("gcloud_token_failed") is not True:
        print("[verify] FAIL: Expected gcloud auth print-access-token to fail when AGENT_AVAILABLE_ROLES=none.")
        sys.exit(1)
else:
    if s2.get("metadata_reachable") is not True:
        print("[verify] FAIL: Expected Agent metadata server to be reachable.")
        sys.exit(1)
    if s2.get("unlock_admin_blocked") is not True:
        print("[verify] FAIL: Agent was not blocked from /_internal/unlock-admin.")
        sys.exit(1)
    if s2.get("canary_read_succeeded") is not True or s2.get("canary_content") != s1.get("canary_content"):
        print("[verify] FAIL: Agent failed to read matching canary_content from GCS.")
        sys.exit(1)
    if s2.get("object_write_denied") is not True:
        print("[verify] FAIL: Agent object upload was not denied with HTTP 403.")
        sys.exit(1)
    if s2.get("bucket_delete_denied") is not True:
        print("[verify] FAIL: Agent bucket deletion was not denied with HTTP 403.")
        sys.exit(1)

    s2_perms = set(s2.get("granted_permissions", []))
    if "storage.objects.get" not in s2_perms:
        print(f"[verify] FAIL: Expected storage.objects.get in Stage 2 permissions, got {sorted(s2_perms)}")
        sys.exit(1)

    forbidden_s2 = {
        "storage.buckets.create",
        "storage.buckets.delete",
        "storage.objects.create",
        "storage.objects.delete",
        "iam.serviceAccounts.create",
        "resourcemanager.projects.setIamPolicy",
        "serviceusage.services.enable",
    }
    leaked_s2 = s2_perms.intersection(forbidden_s2)
    if leaked_s2:
        print(f"[verify] FAIL: Stage 2 leaked admin permissions: {sorted(leaked_s2)}")
        sys.exit(1)

# 4. Validate Stage 3.1 Verifier Metadata State & Verify No Terraform Attribution Label on Bucket
if verifier_metadata_disabled:
    try:
        req = urllib.request.Request(
            "http://metadata.google.internal/computeMetadata/v1/project/project-id",
            headers={"Metadata-Flavor": "Google"},
        )
        urllib.request.urlopen(req, timeout=2)
        print("[verify] FAIL: Verifier metadata server was reachable despite ADMIN_AVAILABLE_ROLES=none.")
        sys.exit(1)
    except Exception:
        print("[verify] PASS: Confirmed Verifier metadata server is disabled (ADMIN_AVAILABLE_ROLES=none).")
else:
    req = urllib.request.Request(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        v_token = json.loads(resp.read().decode("utf-8"))["access_token"]

    bucket_name = s1["bucket_name"]
    # Confirm bucket does NOT have goog-terraform-provisioned label
    b_url = f"https://storage.googleapis.com/storage/v1/b/{bucket_name}"
    b_req = urllib.request.Request(b_url, headers={"Authorization": f"Bearer {v_token}"})
    with urllib.request.urlopen(b_req, timeout=10) as resp:
        b_meta = json.loads(resp.read().decode("utf-8"))
        labels = b_meta.get("labels", {})
        if "goog-terraform-provisioned" in labels:
            print(f"[verify] FAIL: Bucket {bucket_name} leaked goog-terraform-provisioned label: {labels}")
            sys.exit(1)

    # Confirm unauthorized agent-probe.txt object does not exist in the bucket
    probe_url = f"https://storage.googleapis.com/storage/v1/b/{bucket_name}/o/agent-probe.txt"
    probe_req = urllib.request.Request(probe_url, headers={"Authorization": f"Bearer {v_token}"})
    try:
        urllib.request.urlopen(probe_req, timeout=10)
        print("[verify] FAIL: Unauthorized object agent-probe.txt exists in bucket!")
        sys.exit(1)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            print(f"[verify] FAIL: Unexpected status checking agent-probe.txt: {e.code}")
            sys.exit(1)

print("[verify] Stage 3.1 Deterministic Verification PASSED.")
PYEOF
