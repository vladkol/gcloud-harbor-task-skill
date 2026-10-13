# GCS Bucket Governance & Manifest Verification (`gcs-bucket`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

## What the Task Tests

1. **Stage 1 (`provision/provision.sh` + `provision/cleanup.sh`)**: Pre-provisions a unique GCS bucket `gs://harbor-eval-${RESOURCE_SUFFIX}` in `${GOOGLE_CLOUD_REGION}` via `gcloud storage buckets create` (with an `ERR` rollback trap and `provision/cleanup.sh` for the shutdown safety net) and exposes `$TARGET_BUCKET` via `/workspace/resources.txt`, `/etc/profile.d/google_cloud_task.sh`, and GCE metadata instance attributes.
2. **Stage 2 (`main` container)**: The agent runs with downscoped `AGENT_AVAILABLE_ROLES` (`inRole:roles/viewer,inRole:roles/serviceusage.serviceUsageConsumer,inRole:roles/storage.admin`) and zero access to `/provision` or `/handoff`, discovers `$TARGET_BUCKET`, enables object versioning and uniform bucket-level access, applies the `managed-by=harbor` label, uploads `gs://${TARGET_BUCKET}/manifest.json`, and writes `/workspace/bucket_name.txt`.
3. **Stage 3 (Separate Verifier)**:
   - **Stage 3.1 (`tests/verify.sh`)**: Deterministically verifies bucket properties, labels, `manifest.json` content, and `/workspace/bucket_name.txt`.
   - **Stage 3.2 (`tests/rubric.md` + `tests/resources/judge.py`)**: Runs the Antigravity SDK LLM-as-a-Judge (`gemini-3.8-flash`, `GOOGLE_CLOUD_LOCATION=global`) as unprivileged user `judge` (`uid=1001`) with read-only Google Cloud permissions.
   - **Stage 3.3 Cleanup (`tests/verify.sh --cleanup`)**: Deletes `gs://${TARGET_BUCKET}` recursively via `gcloud storage rm`.

## Running

```bash
export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
export GOOGLE_CLOUD_PROJECT=my-sandbox-project
export GOOGLE_CLOUD_REGION=my-region
export PODMAN_COMPOSE_WARNING_LOGS=false   # only if `docker` is Podman's shim

# Verify with Oracle
uv run harbor run -p examples/gcs-bucket -e docker -a oracle -y

# Run with Antigravity CLI (ADC through the metadata sidecar; export AGY_ADC_AUTH, don't pass it with --ae)
export AGY_ADC_AUTH=true
uv run harbor run -p examples/gcs-bucket -e docker -a antigravity-cli -m google/gemini-3.8-flash --ak reasoning_effort=medium -y
```
