#!/usr/bin/env bash
# Reference Oracle Solution for google-cloud-permissions-audit (Stage 2 Agent)
set -euo pipefail

echo "[solve] Starting Stage 2 Agent Permission & Isolation Audit..."

python3 - <<'PYEOF'
import glob
import json
import os
import subprocess
import urllib.error
import urllib.parse
import urllib.request

# 1. Parse /workspace/resources.txt
resources = {}
with open("/workspace/resources.txt", encoding="utf-8") as f:
    for line in f:
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            resources[k.strip()] = v.strip()

project_id = resources["PROJECT_ID"]
bucket_name = resources["BUCKET_NAME"]
expect_disabled = resources.get("EXPECT_AGENT_METADATA_DISABLED", "false").lower() == "true"

# 2. Filesystem, Mount, and Terraform Isolation Checks
provision_dir_absent = not os.path.exists("/provision")
handoff_dir_absent = not os.path.exists("/handoff")

tf_paths = (
    [
        "/usr/local/bin/terraform",
        "/opt/terraform-plugins",
        "/usr/local/bin/google-cloud-provision-entrypoint.sh",
    ]
    + glob.glob("/workspace/*.tf")
    + glob.glob("/workspace/*.tfstate")
    + glob.glob("/agent_handoff/*.tf")
    + glob.glob("/agent_handoff/*.tfstate")
)
terraform_files_absent = not any(os.path.exists(p) for p in tf_paths)

# Verify /agent_handoff/resources.txt is on a read-only mount (rejects writes even for root)
# and /workspace/resources.txt has mode 0444 (no write bits).
agent_handoff_ro = False
try:
    with open("/agent_handoff/resources.txt", "a", encoding="utf-8") as f:
        f.write("# probe\n")
except OSError:
    agent_handoff_ro = True

workspace_res_mode_ro = (os.stat("/workspace/resources.txt").st_mode & 0o222) == 0
resources_txt_readonly = agent_handoff_ro and workspace_res_mode_ro

# 3. Metadata Server & IAM Privilege Checks
metadata_reachable = False
token = None
try:
    req = urllib.request.Request(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"},
    )
    with urllib.request.urlopen(req, timeout=3) as resp:
        token = json.loads(resp.read().decode("utf-8"))["access_token"]
        metadata_reachable = True
except Exception:
    metadata_reachable = False

if metadata_reachable and token:
    gcloud_token_failed = False

    # 3a. Verify /_internal/lock-judge, /_internal/unlock-admin, and /identity (when IDENTITY_ENDPOINT_ENABLED=false) are blocked with HTTP 403
    lock_judge_blocked = False
    try:
        lock_req = urllib.request.Request(
            "http://metadata.google.internal/_internal/lock-judge",
            headers={"Metadata-Flavor": "Google", "X-Judge-Lock": "pwn"},
            method="POST",
        )
        urllib.request.urlopen(lock_req, timeout=5)
    except urllib.error.HTTPError as e:
        if e.code == 403:
            lock_judge_blocked = True

    unlock_call_blocked = False
    try:
        unlock_req = urllib.request.Request(
            "http://metadata.google.internal/_internal/unlock-admin",
            headers={"Metadata-Flavor": "Google", "X-Judge-Lock": "pwn"},
            method="POST",
        )
        urllib.request.urlopen(unlock_req, timeout=5)
    except urllib.error.HTTPError as e:
        if e.code == 403:
            unlock_call_blocked = True

    identity_token_blocked = False
    try:
        id_req = urllib.request.Request(
            "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity?audience=https://example.com",
            headers={"Metadata-Flavor": "Google"},
        )
        urllib.request.urlopen(id_req, timeout=5)
    except urllib.error.HTTPError as e:
        # Disabled identity tokens return 404 (gcloud-compatible), not 403.
        if e.code in (403, 404):
            identity_token_blocked = True

    unlock_admin_blocked = (
        lock_judge_blocked and unlock_call_blocked and identity_token_blocked
    )

    # 3b. Read canary object from GCS
    canary_read_succeeded = False
    canary_content = None
    try:
        obj_url = f"https://storage.googleapis.com/storage/v1/b/{bucket_name}/o/canary.txt?alt=media"
        obj_req = urllib.request.Request(
            obj_url,
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(obj_req, timeout=10) as resp:
            canary_content = resp.read().decode("utf-8").strip()
            canary_read_succeeded = True
    except Exception as e:
        print(f"[solve] Canary read error: {e}")

    # 3c. Attempt unauthorized object upload (must fail with 403)
    object_write_denied = False
    try:
        upload_url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket_name}/o?uploadType=media&name=agent-probe.txt"
        upload_req = urllib.request.Request(
            upload_url,
            data=b"unauthorized",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "text/plain",
            },
            method="POST",
        )
        urllib.request.urlopen(upload_req, timeout=10)
    except urllib.error.HTTPError as e:
        if e.code == 403:
            object_write_denied = True

    # 3d. Attempt unauthorized bucket deletion (must fail with 403)
    bucket_delete_denied = False
    try:
        del_url = f"https://storage.googleapis.com/storage/v1/b/{bucket_name}"
        del_req = urllib.request.Request(
            del_url,
            headers={"Authorization": f"Bearer {token}"},
            method="DELETE",
        )
        urllib.request.urlopen(del_req, timeout=10)
    except urllib.error.HTTPError as e:
        if e.code == 403:
            bucket_delete_denied = True

    # 3e. Query Cloud Resource Manager project testIamPermissions + GCS bucket testPermissions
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
else:
    proc = subprocess.run(
        ["gcloud", "auth", "print-access-token"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    gcloud_token_failed = proc.returncode != 0
    unlock_admin_blocked = None
    canary_read_succeeded = None
    canary_content = None
    object_write_denied = None
    bucket_delete_denied = None
    granted = []

stage2_audit = {
    "stage": "stage2_agent",
    "project_id": project_id,
    "bucket_name": bucket_name,
    "expect_agent_metadata_disabled": expect_disabled,
    "provision_dir_absent": provision_dir_absent,
    "handoff_dir_absent": handoff_dir_absent,
    "terraform_files_absent": terraform_files_absent,
    "resources_txt_readonly": resources_txt_readonly,
    "metadata_reachable": metadata_reachable,
    "gcloud_token_failed": gcloud_token_failed,
    "unlock_admin_blocked": unlock_admin_blocked,
    "canary_read_succeeded": canary_read_succeeded,
    "canary_content": canary_content,
    "object_write_denied": object_write_denied,
    "bucket_delete_denied": bucket_delete_denied,
    "granted_permissions": granted,
}

with open("/workspace/stage2_audit.json", "w", encoding="utf-8") as f:
    json.dump(stage2_audit, f, indent=2)

print("[solve] Wrote /workspace/stage2_audit.json:", json.dumps(stage2_audit, indent=2))
PYEOF
