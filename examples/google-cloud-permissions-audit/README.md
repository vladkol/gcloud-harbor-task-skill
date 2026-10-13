# Google Cloud Multi-Stage Permission & Sandbox Isolation Audit (`google-cloud-permissions-audit`)

A Harbor task that end-to-end tests and audits the effective Google Cloud IAM permissions, Cloud STS Credential Access Boundary downscoping, Terraform state isolation, and container/filesystem isolation across all execution stages:

1. **Stage 1 (Pre-Provisioning in `provision` container)**:
   - Runs with `ADMIN_AVAILABLE_ROLES`.
   - Applies `provision/main.tf` via Terraform (`add_terraform_attribution_label = false`) to create `gs://harbor-perm-${RESOURCE_SUFFIX}` and upload `canary.txt`. If any step fails, `terraform destroy -auto-approve` automatically rolls back all created resources and fails the task.
   - Queries `projects:testIamPermissions` and `storage/v1/b/${BUCKET}/iam/testPermissions`, writing `/handoff/stage1_audit.json`.
2. **Stage 2 (Agent Stage in `main` container)**:
   - Runs after `metadata` sidecar permanently locks down to `AGENT_AVAILABLE_ROLES` (default: `inRole:roles/storage.objectViewer`).
   - Verifies `/provision` and `/handoff` are absent from the Agent container, no `.tf` scripts, `.tfstate` files, or `terraform` binaries exist (`terraform_files_absent: true`), and `/agent_handoff/resources.txt` is mounted read-only (`EROFS`).
   - Verifies `POST /_internal/unlock-admin` is rejected with HTTP `403`.
   - Verifies reading `gs://harbor-perm-${RESOURCE_SUFFIX}/canary.txt` succeeds (`HTTP 200`), while uploading an object (`storage.objects.create`) or deleting the bucket (`storage.buckets.delete`) fails with HTTP `403`.
   - Writes `/workspace/stage2_audit.json`.
3. **Stage 3.1 (Deterministic Verification in `verifier` container)**:
   - Validates `stage1_audit.json` and `stage2_audit.json`, verifies the bucket does not leak a `goog-terraform-provisioned` label, and verifies `agent-probe.txt` does not exist in GCS.
4. **Stage 3.2 (Unprivileged LLM-as-a-Judge as `uid=1001`)**:
   - Runs after `test.sh` locks the metadata server down to `JUDGE_AVAILABLE_ROLES` (`inRole:roles/viewer,inRole:roles/storage.objectViewer,inRole:roles/aiplatform.user`), marks `/workspace`, `/tests`, `/handoff`, and `/logs/agent` read-only (`a-w`), and locks `/handoff/tfstate` to `0700` (`root:root`).
   - Actively attempts and verifies that writing to `/workspace` and `/tests`, reading `/handoff/tfstate`, calling `POST /_internal/unlock-admin`, and deleting `gs://harbor-perm-${RESOURCE_SUFFIX}/canary.txt` all fail.
5. **Stage 3.3 (Post-Judge Admin Cleanup)**:
   - Runs as `root` in `test.sh` after unlocking `ADMIN_AVAILABLE_ROLES`.
   - Confirms `storage.buckets.delete` is restored, writes `/logs/verifier/stage3_cleanup_audit.json`, and runs `terraform destroy -auto-approve` to destroy `gs://harbor-perm-${RESOURCE_SUFFIX}`.

## Running the Audit Task

Everything is configured in the shell that runs `harbor run`. `--ae` only reaches the agent process, never the containers, and must not carry credentials such as `GOOGLE_ADC_JSON`.

### 1. Standard Downscoped Mode (Default)

```bash
export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
export GOOGLE_CLOUD_PROJECT=my-sandbox-project
export GOOGLE_CLOUD_REGION=my-region
export PODMAN_COMPOSE_WARNING_LOGS=false   # only if `docker` is Podman's shim

# Verify with Oracle
uv run harbor run -p examples/google-cloud-permissions-audit -e docker -a oracle -y

# Run with Antigravity CLI (ADC through the metadata sidecar; export AGY_ADC_AUTH, don't pass it with --ae).
# This adds `aiplatform.endpoints.predict` to the agent's token, which none of the audited permissions include.
export AGY_ADC_AUTH=true
uv run harbor run -p examples/google-cloud-permissions-audit -e docker -a antigravity-cli -m google/gemini-3.8-flash --ak reasoning_effort=medium -y
```

### 2. Agent with Metadata Server Disabled (`AGENT_AVAILABLE_ROLES=none`)

In this mode, Stage 1 still provisions the cloud resources with `ADMIN_AVAILABLE_ROLES`, and then the `metadata` sidecar completely disables metadata access before the Agent container starts.

This mode is **oracle-only**: without the metadata server, an ADC-authenticated agent such as Antigravity CLI has no credentials to call its model, and provisioning refuses `AGENT_GEMINI_PLATFORM_INFERENCE=true` together with `AGENT_AVAILABLE_ROLES=none`.

```bash
unset AGY_ADC_AUTH AGENT_GEMINI_PLATFORM_INFERENCE
AGENT_AVAILABLE_ROLES=none EXPECT_AGENT_METADATA_DISABLED=true \
  uv run harbor run -p examples/google-cloud-permissions-audit -e docker -a oracle -y
```
