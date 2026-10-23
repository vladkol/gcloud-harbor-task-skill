# Running tasks with Harbor

## Prerequisites

- **Harbor:** [harbor-framework/harbor](https://github.com/harbor-framework/harbor). Install it with `uv tool install harbor`, or run `uv run harbor …` from a Harbor checkout. It must support `--mcp-config`, separate verifier environments (`[verifier] environment_mode = "separate"`), and service-scoped artifacts (`{ source, service }`).
- **A local container runtime with Compose:** Docker Engine plus the Compose v2 plugin, or Podman 5 plus a compose provider (see below).
- **Application Default Credentials:** `gcloud auth application-default login`. The identity needs `roles/editor` + `roles/iam.securityAdmin` (and `roles/iap.tunnelResourceAccessor` for SSH tasks) on the project for the default `ADMIN_AVAILABLE_ROLES` and `GOOGLE_TASK_RUNNER_SA=auto` bootstrap. No `roles/owner` is needed anywhere.
- **A disposable Google Cloud project.** Tasks create and delete real resources there.

## Environment variables (exported in the shell that runs `harbor run`)

| Variable | Required | Purpose |
|---|---|---|
| `GOOGLE_ADC_JSON` | yes (local); optional on GCE / Cloud Build | `"$(cat ~/.config/gcloud/application_default_credentials.json)"`. Only the `metadata`, `google-mcp-proxy` and `cleanup` containers receive it; when omitted on GCE / Cloud Build, `metadata` uses the host VM's attached service account via the GCE metadata server while all other containers are blocked from reaching the host metadata server |
| `GOOGLE_CLOUD_PROJECT` | yes | Target project; one per concurrent trial |
| `GOOGLE_CLOUD_REGION` | yes | For example `us-central1` |
| `GOOGLE_CLOUD_LOCATION` | no | Default `global` |
| `GOOGLE_TASK_RUNNER_SA` | no | Trial identity. Defaults to `auto`: the `metadata` sidecar creates (if missing) `harbor-task-runner@<project>.iam.gserviceaccount.com`, grants it `roles/editor`, `roles/iam.securityAdmin`, `roles/storage.admin`, `roles/iap.tunnelResourceAccessor` and `roles/aiplatform.user`, grants the ADC principal `roles/iam.serviceAccountTokenCreator` on it, waits for newly added project permissions to propagate, and then mints **all** tokens (every stage, cleanup, MCP proxy) by impersonating it. They are still downscoped per stage. An email uses an existing service account without bootstrapping it; `none` uses the host ADC directly. Because `auto` runs as a project-local service account, OS Login (Cloud Run / Compute SSH) and `apikeys.googleapis.com` work even when the host ADC user is outside the project's organization or uses `gcloud`'s shared OAuth client. The account is persistent: task cleanup never deletes it |
| `GOOGLE_MCP_SERVERS` | no | Enables Google remote MCP servers; use it together with `--mcp-config` (see `google-mcp.md`) |
| `GOOGLE_CLOUD_DEVELOPER_PLUGIN` | no | Enables the `google-cloud-developer` plugin (`true` for the official repo, or a custom GitHub tree URL / fork). Also provisions a restricted `DEVELOPERKNOWLEDGE_API_KEY` |
| `HARBOR_MORE_INSTRUCTIONS` | no | Extra instructions passed to the agent via `$HARBOR_MORE_INSTRUCTIONS` and `/workspace/resources.txt` (e.g. `"Always use the retrieving-developer-knowledge skill."`) |
| `AGY_ADC_AUTH=true` | for `-a antigravity-cli` | Read by Harbor's Antigravity CLI harness on the host: `agy` authenticates with ADC, which inside `main` is the agent's own downscoped token from the metadata sidecar. No API key involved. Also the default for `AGENT_GEMINI_PLATFORM_INFERENCE` |
| `AGENT_GEMINI_PLATFORM_INFERENCE` | no | Defaults to `AGY_ADC_AUTH`, else `false`. When true, Stage 1 enables `aiplatform.googleapis.com` and the agent's token gets `inRole:roles/aiplatform.rapidevalServiceAgent` (only `aiplatform.endpoints.predict`). Set it explicitly for other agents that call Gemini Enterprise Agent Platform (Vertex AI) with ADC. Can't be combined with `AGENT_AVAILABLE_ROLES=none` |
| `JUDGE_MODEL` / `JUDGE_THINKING_LEVEL` | no | Judge model (default `gemini-3.8-flash`) and thinking level (default `low`) |
| `JUDGE_RETRY_MAX_WAIT_SEC` | no | Total seconds the judge may spend waiting between retries of transient model-API failures, such as an HTTP/2 GOAWAY or `UNAVAILABLE` (default `180`). Each retry starts a fresh judge session; `0` disables retries |
| `PODMAN_COMPOSE_WARNING_LOGS=false` | with Podman's `docker` shim | Silences Podman's compose banner, which otherwise corrupts Harbor's stdout parsing |
| Agent keys | other agents | As documented by Harbor and the `harbor-cli` skill |

Keep secrets in the shell environment, **not** in `--ae` / `--ve`. Harbor redacts env values whose keys match `KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|AUTH` throughout the trial directory, but values that never pass through Harbor never land in trial files in the first place.

The same rule applies to `AGY_ADC_AUTH`: **export it, never pass it with `--ae`.** Its name matches `AUTH`, so `--ae AGY_ADC_AUTH=true` makes Harbor replace every literal `true` in every text file of the trial (`result.json`, trajectories, …) with `[REDACTED]`. Exported, the harness still reads it (`--ae` first, then the host environment), and Harbor doesn't scrub it.

## Examples

```bash
export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
export GOOGLE_CLOUD_PROJECT=my-sandbox-project
export GOOGLE_CLOUD_REGION=my-region
# Optional: defaults to `auto` (`harbor-task-runner@<project>`). Set `none` to use host ADC directly.
export GOOGLE_TASK_RUNNER_SA=auto

# Reference solution (expect reward 1.0)
uv run harbor run -p examples/cloud-run-troubleshoot -e docker -a oracle -y

# An agent: Antigravity CLI with ADC through the metadata sidecar
export AGY_ADC_AUTH=true
uv run harbor run -p examples/cloud-run-troubleshoot -e docker \
  -a antigravity-cli -m google/gemini-3.8-flash --ak reasoning_effort=medium -y

# The same, with Developer Knowledge MCP
export GOOGLE_MCP_SERVERS=google-developer-knowledge
uv run harbor run -p examples/cloud-run-troubleshoot -e docker \
  -a antigravity-cli -m google/gemini-3.8-flash --ak reasoning_effort=medium -y \
  --mcp-config examples/cloud-run-troubleshoot/environment/mcp/google-developer-knowledge.json
```

`--ak reasoning_effort=<low|medium|high>` is required: in ADC mode `agy` only knows `gemini-3.8-flash-{low,medium,high}` and rejects the bare model without `--effort`.

Add `--force-build` after changing anything under `environment/`. Inspect results with `harbor view jobs`, or under `jobs/<ts>/<task>__<id>/` (`result.json`, `agent/trajectory.json`, `verifier/reward-details.json`, `verifier/trajectory_analysis.md`).

## Supported environments

These tasks need multi-service Compose, `NET_ADMIN`, sidecar artifacts, and SIGTERM on shutdown, so **only Harbor's local Compose environments are supported**:

| Harbor environment | Runtime | Status |
|---|---|---|
| `-e docker` | Docker Engine + Compose v2 | supported |
| `-e docker` | Podman through its `docker` CLI shim (`docker compose` runs an external compose provider) | supported; requires `PODMAN_COMPOSE_WARNING_LOGS=false` |
| `-e podman` | Harbor's native Podman runtime (`podman compose`, falling back to `podman-compose`) | supported; keep `PODMAN_COMPOSE_WARNING_LOGS=false` set. `compose cp failed; retrying … with engine cp` log lines are Harbor's normal fallback |
| Daytona, Modal, E2B, GKE, … | remote sandboxes | not supported |

## Concurrency

- Use **one Google Cloud project per concurrent trial**. `RESOURCE_SUFFIX` keeps names unique, but quotas and IAM changes are shared per project.
- Start each `harbor run` as its own process. Backgrounding several `harbor run … &` inside one shell that then exits kills them, which leaves provisioned resources behind.

## Running in Google Cloud Build (`scripts/cloud_build_runner.py`)

For remote or multi-trial execution across a pool of disposable sandbox projects, use [`../scripts/cloud_build_runner.py`](../scripts/cloud_build_runner.py) (zero external dependencies; uses Python 3.10+ stdlib and `gcloud`).

```bash
# Bootstrap the worker project + sandbox projects and run 4 trials across 2 sandbox projects
uv run python skills/create-google-cloud-task/scripts/cloud_build_runner.py \
  --project my-worker-project \
  --region us-central1 \
  --sandbox-project my-sandbox-1 \
  --sandbox-project my-sandbox-2 \
  -p examples/cloud-run-troubleshoot \
  -n 4 \
  --plugin .local/google-cloud-developer \
  --mcp-config examples/cloud-run-troubleshoot/environment/mcp/google-developer-knowledge.json \
  -y \
  -a antigravity-cli -m google/gemini-3.8-flash --ak reasoning_effort=medium
```

- **Worker project & region resolution:**
  - Reads `./.env` from the current directory if present.
  - `--project` falls back to `GOOGLE_CLOUD_PROJECT`, then `gcloud config get-value project` (fails if unset).
  - `--region` falls back to `gcloud config get-value compute/region` (prints a prominent warning banner), or prompts interactively with default `us-central1` (auto-selected with `-y`/`--yes`).
- **Bootstrap:**
  - Ensures the Cloud Build Service Account (`--service-account`, default `harbor-cloud-build-runner@<worker-project>.iam.gserviceaccount.com`) exists with minimal worker-project roles (`roles/logging.logWriter`, `roles/serviceusage.serviceUsageConsumer`), write access to the jobs bucket (`--bucket`, default `harbor-jobs-<worker-project>`), and `roles/editor` + `roles/iam.securityAdmin` on every `--sandbox-project`.
  - Grants the launching user `roles/iam.serviceAccountTokenCreator` and `roles/iam.serviceAccountUser` on the Cloud Build SA. Prompts for confirmation before modifying an existing bucket's IAM or granting user roles on a custom SA (unless `-y`/`--yes`).
- **Full-repo staging with `.gitignore`/`.gcloudignore` & explicit includes:**
  - Stages the workspace preserving all relative paths into a deterministic, content-addressed archive (`gs://<bucket>/staging/<sha256>.tar.gz`) while honoring `.gitignore` and `.gcloudignore` rules (including `#!include:.gitignore`).
  - Automatically force-includes any relative folder or file specified via `-p`/`--path`, `--skill`, `--plugin`, `--plugin-host-path`, `--mcp-config`, or `--include` (even when located inside an ignored directory such as `.local/`).
  - Folders passed via `--skill` or `--plugin` can contain standalone skills (`SKILL.md` or `skills/*/SKILL.md`) or full plugins (`plugin.json` or `plugins/*/plugin.json`, `rules/`) at any nesting depth and are automatically wired into the agent configuration.
  - Harbor's `metadata` sidecar authenticates against the Cloud Build VM's ambient GCE metadata server (`169.254.169.254`, with host-relay fallback) when `GOOGLE_ADC_JSON` is omitted, while policy routing and `unreachable` routes ensure no other container (`provision`, `main`, `google-mcp-proxy`, `cleanup`, or the verifier's `main`) can ever reach the host GCE metadata server. Requires **zero service account keys** and **no user credentials** on the worker.
- **Project pool rotation & multi-trial assembly:**
  - Runs up to `len(--sandbox-project)` Cloud Build builds concurrently, polling build status every `>= 30s` locally while each Cloud Build step streams its Harbor `job.log` to Cloud Build stdout in real time, and rotates freed sandbox projects across remaining trials.
  - Always copies each build's `jobs/$JOB_ID` to `gs://<bucket>/jobs/$BUILD_ID` (even on failure), and assembles multi-trial runs into a single unified Harbor job directory (`jobs/<job-name>/` locally, defaulting to `YYYY-MM-DD__HH-MM-SS`, and `gs://<bucket>/jobs/<job-name>__<short-id>/` in GCS so concurrent users never collide) with merged `result.json` stats (`metrics`, `pass_at_k`, `reward_stats`, `exception_stats`, token/cost totals) and per-trial `environment.kwargs` tags (`sandbox_project`, `worker_project`, `region`, `cloud_build_id`) in `config.json` and `result.json` ready for `uv run harbor view jobs`.

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `HealthcheckError … /tmp/.google_cloud_task_ready` | `main` exited or Stage 1 failed (`.provision_rc != 0`). Check `docker logs <trial>-main-1` and `/handoff/provision.log` in the artifacts. Common causes: Stage 1 failed; a missing `GOOGLE_ADC_JSON` / `GOOGLE_CLOUD_PROJECT` / `GOOGLE_CLOUD_REGION`; gcloud can't get a token from the metadata sidecar |
| `gcloud crashed (MetadataServerException): The request is rejected` | Something returned 403 to gcloud's ID-token fetch. The current template returns 404 when identity tokens are disabled; make sure the task's `environment/` is in sync with the template |
| `Agent install failed: '>>>> Executing external compose provider…'` | Podman's compose banner. Export `PODMAN_COMPOSE_WARNING_LOGS=false` |
| An MCP call returns 403 from the proxy | The server isn't in `GOOGLE_MCP_SERVERS`, or its `url` doesn't match its `httpUrl` (see the proxy's startup log) |
| An MCP call returns 401 from the proxy | `credentials: agent` with `AGENT_AVAILABLE_ROLES = "none"`, or the metadata sidecar refused the token |
| `agy`: `PERMISSION_DENIED … 'aiplatform.endpoints.predict' denied` | `AGENT_GEMINI_PLATFORM_INFERENCE` resolved to false: `AGY_ADC_AUTH` wasn't exported in the shell running `harbor run` (passing it with `--ae` doesn't reach Compose), or the task hard-codes `"false"` |
| `agy`: `--model gemini-3.8-flash requires --effort` | Add `--ak reasoning_effort=low\|medium\|high` |
| `agy` asks for an API key / `GEMINI_API_KEY` not set | `AGY_ADC_AUTH` isn't set for the Harbor process (a value in `task.toml` doesn't reach the harness) |
| Resources left in the project | The trial was killed without stopping its containers. Stop them (`docker compose -p <project> down`) so the `cleanup` service runs, or recover with the Terraform state in the `metadata` container's `/handoff/tfstate`, or with `terraform import` (see `architecture.md` §7) |
