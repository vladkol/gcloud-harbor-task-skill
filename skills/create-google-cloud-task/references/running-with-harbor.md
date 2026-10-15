# Running tasks with Harbor

## Prerequisites

- **Harbor:** [harbor-framework/harbor](https://github.com/harbor-framework/harbor). Install it with `uv tool install harbor`, or run `uv run harbor …` from a Harbor checkout. It must support `--mcp-config`, separate verifier environments (`[verifier] environment_mode = "separate"`), and service-scoped artifacts (`{ source, service }`).
- **A local container runtime with Compose:** Docker Engine plus the Compose v2 plugin, or Podman 5 plus a compose provider (see below).
- **Application Default Credentials:** `gcloud auth application-default login`. The identity needs `roles/editor` + `roles/iam.securityAdmin` (and `roles/iap.tunnelResourceAccessor` for SSH tasks) on the project for the default `ADMIN_AVAILABLE_ROLES`. No `roles/owner` is needed anywhere. With `GOOGLE_TASK_RUNNER_SA=auto` the ADC identity also needs to create service accounts and set IAM policies (editor + security admin cover both).
- **A disposable Google Cloud project.** Tasks create and delete real resources there.

## Environment variables (exported in the shell that runs `harbor run`)

| Variable | Required | Purpose |
|---|---|---|
| `GOOGLE_ADC_JSON` | yes | `"$(cat ~/.config/gcloud/application_default_credentials.json)"`. Only the `metadata`, `google-mcp-proxy` and `cleanup` containers receive it |
| `GOOGLE_CLOUD_PROJECT` | yes | Target project; one per concurrent trial |
| `GOOGLE_CLOUD_REGION` | yes | For example `us-central1` |
| `GOOGLE_CLOUD_LOCATION` | no | Default `global` |
| `GOOGLE_TASK_RUNNER_SA` | no | Trial identity. Empty (default): every token is minted from the host ADC. `auto`: the `metadata` sidecar creates (if missing) `harbor-task-runner@<project>.iam.gserviceaccount.com`, grants it `roles/editor`, `roles/iam.securityAdmin` and `roles/iap.tunnelResourceAccessor`, grants the ADC principal `roles/iam.serviceAccountTokenCreator` on it, and then mints **all** tokens (every stage, cleanup, MCP proxy) by impersonating it. They are still downscoped per stage. An email uses an existing service account without bootstrapping it. Use it when the ADC principal is outside the project's organization: OS Login (Cloud Run / Compute SSH) rejects such users without an org-level `roles/compute.osLoginExternalUser` grant. The first trial in a project waits for IAM propagation (about 1 to 2 minutes). The account is persistent: task cleanup never deletes it |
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
# Optional: run trials as a project-local service account (needed for SSH tasks when your
# ADC user is outside the project's organization)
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

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `HealthcheckError … test -f /tmp/.google_cloud_task_ready` | `main` exited. Check `docker logs <trial>-main-1` and `/handoff/provision.log` in the artifacts. Common causes: Stage 1 failed; a missing `GOOGLE_ADC_JSON` / `GOOGLE_CLOUD_PROJECT` / `GOOGLE_CLOUD_REGION`; gcloud can't get a token from the metadata sidecar |
| `gcloud crashed (MetadataServerException): The request is rejected` | Something returned 403 to gcloud's ID-token fetch. The current template returns 404 when identity tokens are disabled; make sure the task's `environment/` is in sync with the template |
| `Agent install failed: '>>>> Executing external compose provider…'` | Podman's compose banner. Export `PODMAN_COMPOSE_WARNING_LOGS=false` |
| An MCP call returns 403 from the proxy | The server isn't in `GOOGLE_MCP_SERVERS`, or its `url` doesn't match its `httpUrl` (see the proxy's startup log) |
| An MCP call returns 401 from the proxy | `credentials: agent` with `AGENT_AVAILABLE_ROLES = "none"`, or the metadata sidecar refused the token |
| `agy`: `PERMISSION_DENIED … 'aiplatform.endpoints.predict' denied` | `AGENT_GEMINI_PLATFORM_INFERENCE` resolved to false: `AGY_ADC_AUTH` wasn't exported in the shell running `harbor run` (passing it with `--ae` doesn't reach Compose), or the task hard-codes `"false"` |
| `agy`: `--model gemini-3.8-flash requires --effort` | Add `--ak reasoning_effort=low\|medium\|high` |
| `agy` asks for an API key / `GEMINI_API_KEY` not set | `AGY_ADC_AUTH` isn't set for the Harbor process (a value in `task.toml` doesn't reach the harness) |
| Resources left in the project | The trial was killed without stopping its containers. Stop them (`docker compose -p <project> down`) so the `cleanup` service runs, or recover with the Terraform state in the `metadata` container's `/handoff/tfstate`, or with `terraform import` (see `architecture.md` §7) |
