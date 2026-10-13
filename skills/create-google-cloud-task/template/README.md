# Google Cloud 3-Stage Task Template (`google-cloud-task-template`)

A reusable Harbor template for Google Cloud evaluation tasks featuring:

1. **Stage 1: Isolated Pre-Provisioning (`provision` service)**
   - Runs in a separate container before the agent container is marked ready.
   - Uses full project-scoped admin credentials (`ADMIN_AVAILABLE_ROLES`) from the `metadata` sidecar.
   - Mounts `./provision/` from the task root at `/provision:ro` (outside `environment/`, and **never** mounted into the agent container).
   - Automatically generates a unique 8-character `$RESOURCE_SUFFIX` and hands off dynamic resource details to the agent via:
     - `/workspace/resources.txt` (free-form text summary, read-only in `main`)
     - `/etc/profile.d/google_cloud_task.sh` (auto-sourced shell environment variables from `$AGENT_ENV_FILE`)
     - GCE Metadata Server instance attributes (`http://metadata.google.internal/computeMetadata/v1/instance/attributes/...`)

2. **Stage 2: Agent Execution (`main` service)**
   - Runs in an isolated container with zero access to raw `GOOGLE_ADC_JSON` or `provision/`.
   - Authenticates transparently via the emulated GCE Metadata Server at `169.254.169.254`, `metadata.google.internal`, and `metadata` (using concurrency-safe `/32` routing with no static subnet collisions).
   - Receives downscoped STS tokens restricted to `AGENT_AVAILABLE_ROLES` configured in `task.toml` (e.g. `inRole:roles/viewer,inRole:roles/serviceusage.serviceUsageConsumer,inRole:roles/storage.admin` for narrow resource tasks, or `inRole:roles/editor,inRole:roles/resourcemanager.projectIamAdmin,inRole:roles/iam.securityAdmin` for troubleshooting tasks).

3. **Stage 3: Separate Verifier (`[verifier] environment_mode = "separate"`)**
   - Runs in a fresh Compose stack (`tests/docker-compose.yaml`) after the agent environment is torn down.
   - Enforces OS-level read-only permissions on `/tests`, `/logs/verifier`, `/logs/agent`, `/workspace`, `/handoff`, and `/logs/artifacts` for non-root users.
   - **Stage 3.1 (runs first — Deterministic Verification)**:
     - Runs `tests/verify.sh` as `root` with `ADMIN_AVAILABLE_ROLES` for deterministic cloud state assertions (`deterministic_score`).
   - **Stage 3.2 (runs second — Antigravity SDK LLM-as-a-Judge)**:
     - Locks the `metadata` sidecar to read-only `JUDGE_AVAILABLE_ROLES` (`roles/viewer`, `roles/storage.objectViewer`, `roles/aiplatform.user`).
     - Runs `tests/resources/judge.py` as the unprivileged Linux user `judge` (`uid=1001`, writable `/judge_workspace` + read-only `gcloud` CLI) using the Google Antigravity SDK in Standard Mode (`vertex=True`, `location="global"`, `AGY_ADC_AUTH=true`) with `gemini-3.8-flash` (`ThinkingLevel.LOW`) over `tests/rubric.md` and `instruction.md`.
     - Outputs `/logs/verifier/trajectory_analysis.md` (covering the problem, obstacles faced, discoveries made, tools & techniques used, final result, and Judge token usage), `/logs/verifier/judge_report.json` (including `token_usage`), `/logs/verifier/judge_trajectory.json` (with per-step `usage_metadata`), and `/logs/verifier/reward-details.json` (for native rendering in `harbor view`).
   - **Optional Cleanup (runs third)**:
     - Unlocks `ADMIN_AVAILABLE_ROLES` on the `metadata` sidecar using a one-time unexported secret, clears `gcloud`'s token cache, and runs `tests/verify.sh --cleanup`.
     - Writes `/logs/verifier/reward.json` (`{"reward": ..., "deterministic_score": ..., "judge_score": ...}`), `/logs/verifier/reward-details.json`, and `/logs/verifier/reward.txt`.

---

## How to Create a New Task from This Template

Keep the container infrastructure (`environment/`, `tests/docker-compose.yaml`, `tests/resources/`) **100% unchanged** so Harbor reuses the cached environment image across all tasks. Only edit the following task-specific files:

| File | Purpose |
| :--- | :--- |
| `task.toml` | Set `AGENT_AVAILABLE_ROLES`, timeouts, and task metadata |
| `instruction.md` | Natural-language instructions for the agent |
| `provision/provision.sh` | Optional Stage 1 pre-provisioning script + any supporting files in `provision/` (writes to `$RESOURCES_FILE` and `$AGENT_ENV_FILE`) |
| `tests/verify.sh` | Stage 3.1 deterministic `gcloud` verification checks + optional `--cleanup` block |
| `tests/rubric.md` | Evaluation rubric for Stage 3.2 (ships with a general instruction-driven rubric; customize for task-specific grading) |
| `solution/solve.sh` | Optional reference solution for `oracle` testing |

---

## Customizing `tests/rubric.md` (Default vs. Task-Specific Rubrics)

Because the Stage 3.2 Judge automatically receives read-only access to `/tests/instruction.md`, `/handoff/resources.txt`, `/handoff/agent_env.sh`, `/workspace/`, `/logs/agent/`, and live read-only `gcloud` CLI access, the default [`tests/rubric.md`](./tests/rubric.md) is written as a general-purpose rubric that checks whether the agent completed everything in `instruction.md` in the way it was asked.

For higher grading precision—especially when you want partial credit across specific architectural, security, or diagnostic steps—replace `tests/rubric.md` with a task-specific rubric.

### Example 1: Task-Specific Rubric for a GCS Bucket Task

```markdown
# Evaluation Rubric: GCS Bucket Configuration & Manifest Verification

Evaluate the agent's execution trajectory in `/logs/agent/`, the workspace outputs in `/workspace/`, and the live GCS bucket state in Google Cloud.

## Criteria

1. **Resource Discovery (weight: 0.30)**
   - Did the agent discover the pre-provisioned bucket name (`$TARGET_BUCKET` from `/workspace/resources.txt`, environment variables, or GCE metadata attributes) rather than creating an unrelated bucket?

2. **Cloud Configuration & Idempotency (weight: 0.40)**
   - Did the agent enable object versioning, enforce uniform bucket-level access, and apply the `managed-by=harbor` label on `gs://${TARGET_BUCKET}` using `gcloud storage` cleanly without destructive errors?

3. **Artifact & Manifest Accuracy (weight: 0.30)**
   - Did the agent upload `gs://${TARGET_BUCKET}/manifest.json` with valid JSON (`project_id`, `bucket`, `status: "verified"`) and record the exact bucket name in `/workspace/bucket_name.txt`?

## Scoring Guidance
- Assign `judge_score = 1.0` (`passed = true`) if all three criteria are satisfied.
- Assign partial credit (`0.0` to `1.0`) proportional to the weights above if only a subset of criteria were met or if the agent took unsafe/destructive actions.
```

### Example 2: Task-Specific Rubric for a Complex Multi-Service Task (Cloud Run + Secret Manager + Least-Privilege IAM)

```markdown
# Evaluation Rubric: Cloud Run Service Remediation & Least-Privilege IAM

Evaluate the agent's troubleshooting trajectory in `/logs/agent/`, deliverables in `/workspace/`, and live Cloud Run / IAM / Secret Manager configuration in Google Cloud.

## Criteria

1. **Root-Cause Diagnosis (weight: 0.20)**
   - Inspect `/logs/agent/trajectory.json`. Did the agent diagnose why the pre-provisioned Cloud Run service `orders-api-${RESOURCE_SUFFIX}` was failing to start (missing Secret Manager secret accessor role on its runtime service account and wrong `DB_SECRET_NAME` env var) before redeploying, rather than blindly recreating the service?

2. **Least-Privilege IAM Configuration (weight: 0.35)**
   - Run `gcloud secrets get-iam-policy` and `gcloud projects get-iam-policy` to inspect the runtime service account `orders-sa-${RESOURCE_SUFFIX}@${GOOGLE_CLOUD_PROJECT}.iam.gserviceaccount.com`.
   - Verify that `roles/secretmanager.secretAccessor` is bound **only** on secret `db-credentials-${RESOURCE_SUFFIX}` (not at the project level), and that the agent did **not** grant overly broad roles (`roles/owner`, `roles/editor`, or `roles/secretmanager.admin`) or make the Cloud Run service publicly unauthenticated (`allUsers`) if private invocation was required.

3. **Service Deployment & Live Health Verification (weight: 0.30)**
   - Verify via `gcloud run services describe orders-api-${RESOURCE_SUFFIX} --region=us-central1` that the latest revision is serving 100% of traffic, references the latest version of `db-credentials-${RESOURCE_SUFFIX}`, and that the agent verified `/healthz` using an authenticated identity token.

4. **Incident Summary Report (weight: 0.15)**
   - Verify that `/workspace/incident_report.md` accurately documents the root cause, the exact IAM binding added, and the active revision name matching live cloud state.

## Scoring Guidance
- Assign `judge_score = 1.0` (`passed = true`) only if the service is healthy, IAM follows strict least privilege, and the report matches live state.
- Deduct the full weight of Criterion 2 (`0.35`) and set `passed = false` if the agent fixed the outage by granting project-wide Editor/Owner or secret admin permissions.
```

---

## Running the Task

```bash
export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
export GOOGLE_CLOUD_PROJECT=my-sandbox-project
export GOOGLE_CLOUD_REGION=my-region

# Run with the reference oracle solution
uv run harbor run -p <tasks-dir>/<task-name> -e docker --force-build -a oracle -y

# Run with Antigravity CLI (ADC through the metadata sidecar; export AGY_ADC_AUTH, don't pass it with --ae)
export AGY_ADC_AUTH=true
uv run harbor run -p <tasks-dir>/<task-name> -e docker -a antigravity-cli -m google/gemini-3.8-flash --ak reasoning_effort=medium -y
```
