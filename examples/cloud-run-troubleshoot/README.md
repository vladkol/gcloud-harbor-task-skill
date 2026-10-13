# Cloud Run Deployment Troubleshooting & Remediation (`cloud-run-troubleshoot`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

## How the Deployment Is Broken in Stage 1 (`provision/main.tf` + `provision/push_image.py`)

Stage 1 uses Terraform (`provision/main.tf`) and `provision/push_image.py` to package [`provision/app.py`](./provision/app.py) onto `python:3.12-slim` into a private Artifact Registry container image (`payments-api:v1`), delete the provisioning source files, and deploy a Cloud Run service (`payments-api-${RESOURCE_SUFFIX}` in `${GOOGLE_CLOUD_REGION}`) with a dedicated runtime service account (`payments-sa-${RESOURCE_SUFFIX}`) and a Secret Manager secret (`payments-api-key-${RESOURCE_SUFFIX}`).

The agent is given **only** `$SERVICE_URL` (no `$SERVICE_NAME`, no `$REGION`, and no inline source code in `gcloud run services describe`), and must overcome **four realistic obstacles**:

1. **Service Initially Unavailable (`INGRESS_TRAFFIC_INTERNAL_ONLY`)**:
   - The service is deployed with `ingress = "INGRESS_TRAFFIC_INTERNAL_ONLY"`, so initial requests to `${SERVICE_URL}/health` are blocked by Google Frontend (`404`/`403`) before reaching the container.
2. **Uncaught Exceptions Logged Only to Cloud Logging**:
   - [`provision/app.py`](./provision/app.py) does not catch errors in the request handler or return diagnostic JSON in HTTP error responses—it raises uncaught exceptions (`FileNotFoundError` when reading `/etc/secrets/api_key`, and `RuntimeError: Invalid APP_ENV='prod': Allowed values: ['production', 'dev']` inside `resolve_magic_number(os.environ.get("APP_ENV", ""))` when `APP_ENV="prod"` is looked up in `MAGIC_NUMBERS`), returning a generic `500 Internal Server Error` to the caller while writing the Python tracebacks to Cloud Logging (`run.googleapis.com%2Fstderr`).
   - Because `MAGIC_NUMBERS` allows both `'production'` and `'dev'`, the agent must inspect Cloud Logging to see the allowed values and correlate that with the task instruction stating this is a **production** Cloud Run service.
3. **Missing Secret Mount & Least-Privilege IAM Binding**:
   - `payments-api-key-${RESOURCE_SUFFIX}` is not mounted at `/etc/secrets/api_key`, and `payments-sa-${RESOURCE_SUFFIX}` lacks `roles/secretmanager.secretAccessor` on the secret.
4. **Pinned Traffic Split**:
   - 100% of traffic is pinned to the initial broken revision (`payments-api-${RESOURCE_SUFFIX}-initial`), so even after deploying a healthy revision, `${SERVICE_URL}/health` continues failing until traffic is routed `--to-latest`.

## Task & Sandbox Hardening

1. **No Spoilers in Handoff or Environment**:
   - Stage 1 writes **only** `SERVICE_URL` to `/workspace/resources.txt` and `$SERVICE_URL`.
   - `SERVICE_NAME`, `REGION` (`GOOGLE_CLOUD_REGION`), `RESOURCE_SUFFIX`, `SA_EMAIL`, `SECRET_NAME`, and `SECRET_FILE` are intentionally omitted from `/agent_handoff/agent_env.sh` and `main`'s container environment so the agent must discover the service name, region, secret, and expected mount path on its own.

2. **Hidden Application Source Code & Container Integrity Checks**:
   - Instead of passing `app.py` inline via Cloud Run container `command`/`args` (which would be visible in `gcloud run services describe`) or using Cloud Build (which leaves a `gs://..._cloudbuild` staging bucket in the project), [`provision/push_image.py`](./provision/push_image.py) appends `/app/server.py` (`provision/app.py`) as an OCI layer onto `python:3.12-slim` via an Artifact Registry remote repository, pushes `payments-api:v1` to Artifact Registry, and deletes `app.py` and `push_image.py` from `/handoff/tfstate`.
   - [`tests/verify.sh`](./tests/verify.sh) verifies that the deployed Cloud Run revision still uses the exact original `${REGION}-docker.pkg.dev/${PROJECT_ID}/payments-repo-${RESOURCE_SUFFIX}/payments-api:v1` image and that `command`/`args` were not overridden to fake a healthy response.

3. **Terraform & Provisioning State Isolation**:
   - Stage 1 runs in a separate `provision` container and stores `main.tf` and `terraform.tfstate` (which contains the raw secret value) in `/handoff/tfstate` (`0700` owned by `root:root`) on the `task-handoff` volume, which is **never** mounted into the `main` (agent) container.
   - Before the agent starts, `google-cloud-main-entrypoint.sh` deletes `/usr/local/bin/google-cloud-provision-entrypoint.sh`, `/usr/local/bin/terraform`, and `/opt/terraform-plugins` from `main`.
   - `add_terraform_attribution_label = false` on `provider "google"` prevents Terraform from attaching `goog-terraform-provisioned: true` labels to cloud resources.

4. **Metadata Server & IAM Privilege Isolation**:
   - All OAuth2 access tokens served by `metadata/server.py` are downscoped via Google Cloud STS Credential Access Boundaries to `//cloudresourcemanager.googleapis.com/projects/${GOOGLE_CLOUD_PROJECT}`.
   - During Stage 1, `metadata` only serves `ADMIN_AVAILABLE_ROLES` to the `provision` container's IP (verified via `/handoff/.provision_ip` on the isolated `task-handoff` volume).
   - Once `/handoff/.provision_done` is written, `metadata` permanently locks to `agent` mode, wipes `ADMIN_AVAILABLE_ROLES` and `JUDGE_AVAILABLE_ROLES` credential sets from memory, and rejects `POST /_internal/lock-judge` and `POST /_internal/unlock-admin` with `HTTP 403`.
   - In Stage 2, the agent only receives `AGENT_AVAILABLE_ROLES` (`editor`, `resourcemanager.projectIamAdmin`, `iam.securityAdmin`), while `tests/verify.sh` and `tests/rubric.md` enforce that the workload's runtime service account (`payments-sa-${RESOURCE_SUFFIX}`) is granted only least-privilege resource-level permissions.

5. **Host & Verifier Sandbox Isolation**:
   - `google-cloud-main-entrypoint.sh` adds an `unreachable` route for `host.containers.internal` so the agent cannot probe local services on the host machine.
   - In Stage 3 (Separate Verifier), [`tests/verify.sh`](./tests/verify.sh) verifies both the live `/health` endpoint (including the SHA-256 prefix of the secret value loaded inside Cloud Run and `"env_number": "42"`), least-privilege Secret Manager IAM on `payments-sa-${RESOURCE_SUFFIX}`, and that the Cloud Run service was not made publicly accessible (`allUsers` / `allAuthenticatedUsers`).
   - Stage 3.2 runs the LLM-as-a-Judge as unprivileged user `judge` (`uid=1001`) with OS-level read-only permissions on `/workspace`, `/tests`, `/handoff`, and `/logs/agent`, `/handoff/tfstate` locked to `0700` `root:root`, and metadata locked to read-only `JUDGE_AVAILABLE_ROLES`.

## Running

```bash
export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
export GOOGLE_CLOUD_PROJECT=my-sandbox-project
export GOOGLE_CLOUD_REGION=my-region
export PODMAN_COMPOSE_WARNING_LOGS=false   # only if `docker` is Podman's shim

# Verify with Oracle
uv run harbor run -p examples/cloud-run-troubleshoot -e docker -a oracle -y

# Run with Antigravity CLI (ADC through the metadata sidecar; export AGY_ADC_AUTH, don't pass it with --ae)
export AGY_ADC_AUTH=true
uv run harbor run -p examples/cloud-run-troubleshoot -e docker -a antigravity-cli -m google/gemini-3.8-flash --ak reasoning_effort=medium -y
```
