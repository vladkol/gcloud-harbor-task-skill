# Running tasks with Harbor

## Prerequisites

- **Harbor:** [harbor-framework/harbor](https://github.com/harbor-framework/harbor). Install it with `uv tool install harbor`, or run `uv run harbor …` from a Harbor checkout. It must support `--mcp-config`, separate verifier environments (`[verifier] environment_mode = "separate"`), and service-scoped artifacts (`{ source, service }`).
- **A local container runtime with Compose v2:** Docker Engine plus the Compose v2 plugin (`docker info && docker compose version`), or Podman 5 plus a compose provider (see below).
- **Application Default Credentials:** `gcloud auth application-default login`. The identity needs `roles/editor` + `roles/iam.securityAdmin` (and `roles/iap.tunnelResourceAccessor` for SSH tasks) on the project for the default `ADMIN_AVAILABLE_ROLES` and `GOOGLE_TASK_RUNNER_SA=auto` bootstrap. No `roles/owner` is needed anywhere. If passing custom `--scopes`, keep the default `userinfo.email` scope so the first-time `GOOGLE_TASK_RUNNER_SA=auto` bootstrap can resolve the caller's email.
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
| `OPERATOR_AGENT_PROJECT` | for `autocloud` MCP | Management project ID (for example `autocloud-1p-management`) enforced as `X-Goog-User-Project` and `arguments.project` (`projects/<id>`) on calls to the Operator Agent (`autocloud`) MCP server, and injected as a prompt rule when the `cloud-operator` skill is installed. Requires the caller's own Google user OAuth credentials in `GOOGLE_ADC_JSON` (`credentials: "host_adc"` in `environment/mcp/autocloud.json`; run locally with `-e docker` / `-e podman`) |
| `HARBOR_PLUGINS_DIR` | no | Host folder with one or more agent plugins (folders with `plugin.json`, `.claude-plugin/plugin.json` or `.codex-plugin/plugin.json`), mounted into `provision` and installed for agy, Claude Code and Codex. Plugin-bundled MCP servers matching `environment/mcp/*.json` are wired through `google-mcp-proxy` automatically, and API keys the plugins reference (e.g. `DEVELOPERKNOWLEDGE_API_KEY`) are provisioned automatically. For `-a codex`, also pass `--ak config=<toml>` enabling `[marketplaces.harbor-local]` (`source = "/agent_handoff/plugins"`) and `[plugins."<name>@harbor-local"]`; `cloud_build_runner.py` does this for you |
| `HARBOR_RUN_CONTEXT` | no | Base64 JSON with the `harbor run` command line and non-secret env, saved to `/handoff/run_context.json`, `/logs/verifier/run_context.json`, and the judge's reports. `cloud_build_runner.py` sets it for every build |
| `HARBOR_MORE_INSTRUCTIONS` | no | Extra instructions passed to the agent via `$HARBOR_MORE_INSTRUCTIONS` and `/workspace/resources.txt` (e.g. `"Always use the retrieving-developer-knowledge skill."`) |
| `AGY_ADC_AUTH=true` / `GOOGLE_GENAI_USE_ENTERPRISE=true` | for `-a antigravity-cli` / `-a antigravity-sdk` | Authenticates `agy` and the Antigravity SDK against Gemini platform (f.k.a. "Vertex AI") using ADC, which inside `main` is the agent's own downscoped token from the metadata sidecar (no API key involved). Precedence is `GOOGLE_GENAI_USE_ENTERPRISE` -> `GOOGLE_GENAI_USE_VERTEXAI` (only when `GOOGLE_GENAI_USE_ENTERPRISE` is unset) -> `AGY_ADC_AUTH`. For `antigravity-cli` and `antigravity-sdk`, `cloud_build_runner.py` resolves them automatically (and `docker-compose.yaml` + `provision` apply the same precedence inside the containers, exporting only truthy values into `agent_env.sh` since `agy` treats disable as unset): (1) if `GOOGLE_GENAI_USE_ENTERPRISE` is set (else `GOOGLE_GENAI_USE_VERTEXAI` if set), `AGY_ADC_AUTH` takes that value; (2) if `AGY_ADC_AUTH` is unset and `GEMINI_API_KEY` is unset or empty, `AGY_ADC_AUTH` defaults to `true`; (3) if neither `GOOGLE_GENAI_USE_ENTERPRISE` nor `GOOGLE_GENAI_USE_VERTEXAI` was set, `GOOGLE_GENAI_USE_ENTERPRISE` takes the effective `AGY_ADC_AUTH` value. When running `harbor run` directly on the host without `GEMINI_API_KEY`, export `AGY_ADC_AUTH=true` in the shell so Harbor's host-side harness enables ADC mode. Note: stock `agy 1.4.6` needs a binary with ADC customization support (`--ak binary_path=/path/to/agy`, see [`running-sxs-experiments.md`](./running-sxs-experiments.md)) or `GEMINI_API_KEY=auto` (with `AGY_ADC_AUTH`, `GOOGLE_GENAI_USE_ENTERPRISE`, and `GOOGLE_GENAI_USE_VERTEXAI` unset) when loading skills, plugins, rules, or MCP servers |
| `GEMINI_API_KEY=auto` | no | Stage 1 enables `generativelanguage.googleapis.com`, reuses the project's API key named `HARBOR_GEMINI_API_KEY_AUTO` (oldest first) or creates it restricted to the Gemini API, and exports it as `GEMINI_API_KEY` in `agent_env.sh`. Harbor forwards the literal `auto` into each agent exec (`docker compose exec -e`); the `BASH_ENV` profile then replaces it with the real key. The key is **persistent** (not deleted by cleanup) and visible to the agent. Compose passes the host value to `provision` as `GEMINI_API_KEY_REQUEST`, and only `auto` is acted on. Unset `AGY_ADC_AUTH`, `GOOGLE_GENAI_USE_ENTERPRISE`, and `GOOGLE_GENAI_USE_VERTEXAI` (or set `AGY_ADC_AUTH=false`) so Harbor selects Gemini API mode |
| `AGENT_GEMINI_PLATFORM_INFERENCE` | no | Defaults to `GOOGLE_GENAI_USE_ENTERPRISE`, else `GOOGLE_GENAI_USE_VERTEXAI`, else `AGY_ADC_AUTH`, else `false`. When true, Stage 1 enables `aiplatform.googleapis.com`, grants the agent's token `inRole:roles/aiplatform.rapidevalServiceAgent` (only `aiplatform.endpoints.predict`), and waits for `aiplatform.googleapis.com` `:countTokens` readiness with the agent's downscoped token before starting Stage 2. Set it explicitly for other agents that call Gemini platform with ADC. Can't be combined with `AGENT_AVAILABLE_ROLES=none` |
| `JUDGE_MODEL` / `JUDGE_THINKING_LEVEL` | no | Judge model (default `gemini-4-argon`) and thinking level (default `low`). The judge always uses Gemini platform ADC (`AGY_ADC_AUTH=true` and `GOOGLE_GENAI_USE_ENTERPRISE=true`) with its read-only token |
| `JUDGE_TIMEOUT_SEC` / `JUDGE_ATTEMPT_TIMEOUT_SEC` | no | Limit for the whole judge stage (default `1800`) and for one judge session (default `1200`). Keep each task's `[verifier].timeout_sec` above `JUDGE_TIMEOUT_SEC` plus the deterministic checks and cleanup |
| `JUDGE_RETRY_MAX_WAIT_SEC` | no | Total seconds the judge may spend waiting between retries of transient model-API failures, such as an HTTP/2 GOAWAY or `UNAVAILABLE` (default `180`). Each retry starts a fresh judge session; `0` disables retries |
| `PODMAN_COMPOSE_WARNING_LOGS=false` | with Podman's `docker` shim | Silences Podman's compose banner, which otherwise corrupts Harbor's stdout parsing |
| Agent keys | other agents | As documented by Harbor and the `harbor-cli` skill |

Keep secrets in the shell environment, **not** in `--ae` / `--ve`. Harbor redacts env values whose keys match `KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|AUTH` throughout the trial directory, but values that never pass through Harbor never land in trial files in the first place.

The same rule applies to `AGY_ADC_AUTH` and `GEMINI_API_KEY=auto`: **export them, never pass them with `--ae`.** Their names match `AUTH` / `KEY`, so `--ae AGY_ADC_AUTH=true` makes Harbor replace every literal `true` (and `--ae GEMINI_API_KEY=auto` every `auto`, even inside words) in every text file of the trial (`result.json`, trajectories, …) with `[REDACTED]`. Exported, the harness still reads them (`--ae` first, then the host environment), and Harbor doesn't scrub them.

## Examples

```bash
# Materialize example tasks into ./examples/ if not already materialized
./skills/create-google-cloud-task/scripts/materialize-examples.sh cloud-run-troubleshoot

export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
export GOOGLE_CLOUD_PROJECT=my-sandbox-project
export GOOGLE_CLOUD_REGION=my-region
# Optional: defaults to `auto` (`harbor-task-runner@<project>`). Set `none` to use host ADC directly.
export GOOGLE_TASK_RUNNER_SA=auto

# Reference solution (expect reward 1.0)
uv run harbor run -p examples/cloud-run-troubleshoot -e docker -a oracle -y

# Antigravity CLI consuming from Gemini platform (ADC through the metadata sidecar)
unset GEMINI_API_KEY GOOGLE_API_KEY
export AGY_ADC_AUTH=true
uv run harbor run -p examples/cloud-run-troubleshoot -e docker \
  -a antigravity-cli -m gemini-4-argon-medium -y

# Antigravity CLI consuming from Gemini API (`generativelanguage.googleapis.com`)
unset AGY_ADC_AUTH GOOGLE_GENAI_USE_ENTERPRISE GOOGLE_GENAI_USE_VERTEXAI
export GEMINI_API_KEY=auto   # or a literal Gemini API key
uv run harbor run -p examples/cloud-run-troubleshoot -e docker \
  -a antigravity-cli -m gemini-4-argon-medium -y

# Optional: pass a custom Linux amd64 agy binary (e.g. with ADC plugin/skill support)
export AGY_ADC_AUTH=true
unset GEMINI_API_KEY GOOGLE_API_KEY
uv run harbor run -p examples/cloud-run-troubleshoot -e docker \
  -a antigravity-cli -m gemini-4-argon-medium \
  --ak binary_path=/path/to/linux-amd64/agy -y

# With Developer Knowledge MCP
export GOOGLE_MCP_SERVERS=google-developer-knowledge
uv run harbor run -p examples/cloud-run-troubleshoot -e docker \
  -a antigravity-cli -m gemini-4-argon-medium -y \
  --mcp-config examples/cloud-run-troubleshoot/environment/mcp/google-developer-knowledge.json
```

For `gemini-4-argon` with `-a antigravity-cli`, select medium reasoning effort via the unprefixed model slug `-m gemini-4-argon-medium` (in ADC mode `agy` registers `gemini-4-argon-{low,medium,high}`, Harbor's `antigravity-cli` harness only accepts `--ak reasoning_effort=medium` when `"flash"` is in the model name, and Harbor `>= 0.25.0` rejects `google/` prefixes because LiteLLM does not recognize `google/` as a provider). Where the model is consumed from is controlled by the environment (`AGY_ADC_AUTH=true` / `GOOGLE_GENAI_USE_ENTERPRISE=true` for Gemini platform vs. unsetting them with `GEMINI_API_KEY=<key|auto>` for Gemini API). For `-a antigravity-sdk`, pass `-m gemini-4-argon --ak reasoning_effort=medium`.

For running side-by-side (SxS) evaluations across permutations of skills (`--skill`), MCP servers (`--mcp-config`), plugins (`HARBOR_PLUGINS_DIR` / `--plugin`), extra instructions (`HARBOR_MORE_INSTRUCTIONS`), and custom binaries (`--ak binary_path=...`), see [`running-sxs-experiments.md`](./running-sxs-experiments.md).

Add `--force-build` after changing anything under `environment/`. Inspect results with `harbor view jobs`, or under `jobs/<ts>/<task>__<id>/` (`result.json`, `agent/trajectory.json`, `verifier/reward-details.json`, `verifier/trajectory_analysis.md`).

## Supported environments

These tasks need multi-service Compose, `NET_ADMIN`, sidecar artifacts, and SIGTERM on shutdown. Supported environments are **local Docker / Podman** and **Docker in Google Cloud Build**:

| Environment | Runtime | Status |
|---|---|---|
| `-e docker` (local) | Docker Engine + Compose v2 | supported |
| `-e docker` (local) | Podman through its `docker` CLI shim (`docker compose` runs an external compose provider) | supported; requires `PODMAN_COMPOSE_WARNING_LOGS=false` |
| `-e podman` (local) | Harbor's native Podman runtime (`podman compose`, falling back to `podman-compose`) | supported; keep `PODMAN_COMPOSE_WARNING_LOGS=false` set. `compose cp failed; retrying … with engine cp` log lines are Harbor's normal fallback |
| `-e docker` in Google Cloud Build | [`scripts/cloud_build_runner.py`](../scripts/cloud_build_runner.py) (Docker Engine + Compose v2 on a Cloud Build worker VM) | supported |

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
  -a antigravity-cli -m gemini-4-argon-medium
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
  - Automatically force-includes any relative folder or file specified via `-p`/`--path`, `--skill`, `--plugin`, `--mcp-config`, `--ak binary_path=<local file>`, or `--include` (even when located inside an ignored directory such as `.local/`).
  - `--skill <dir-or-git-source>` (repeatable) is passed to Harbor's own `--skill`; a folder that contains a plugin manifest is rejected (use `--plugin`).
  - `--plugin <dir>` (repeatable): folders with one or more plugins at any depth. They are merged per build into one folder exported as `HARBOR_PLUGINS_DIR`; for `-a codex` the runner also generates `--ak config=` with the plugin entries.
  - `--ak binary_path=<local file>` (e.g. a custom `agy` binary) is staged and rewritten to the build's path.
  - `GOOGLE_MCP_SERVERS` defaults to the server names declared in the `--mcp-config` files.
  - Every build records the exact `harbor run` command line and the non-secret environment (secret values shown as `[REDACTED]`) as `HARBOR_RUN_CONTEXT` → `/handoff/run_context.json`, `/logs/verifier/run_context.json`, and the judge's `trajectory_analysis.md` / `judge_report.json`.
  - Harbor's `metadata` sidecar authenticates against the Cloud Build VM's ambient GCE metadata server (`169.254.169.254`, with host-relay fallback) when `GOOGLE_ADC_JSON` is omitted, while policy routing and `unreachable` routes ensure no other container (`provision`, `main`, `google-mcp-proxy`, `cleanup`, or the verifier's `main`) can ever reach the host GCE metadata server. Requires **zero service account keys** and **no user credentials** on the worker.
- **Agent model & auth defaults (`AGY_ADC_AUTH` / `GOOGLE_GENAI_USE_ENTERPRISE` / `GOOGLE_GENAI_USE_VERTEXAI`):**
  - When `-m`/`--model` is omitted, `cloud_build_runner.py` defaults `-a antigravity-cli` to `-m gemini-4-argon-medium` and `-a antigravity-sdk` to `-m gemini-4-argon --ak reasoning_effort=medium`.
  - You can also select the consumption backend per build via `-m`: `-m vertex_ai/<model>` selects Gemini platform (strips `vertex_ai/` for Antigravity harnesses, drops ambient `GEMINI_API_KEY`, and sets `AGY_ADC_AUTH=true` + `GOOGLE_GENAI_USE_ENTERPRISE=true`), while `-m gemini/<model>` selects Gemini API (requires `GEMINI_API_KEY` or `GEMINI_API_KEY=auto` and sets `AGY_ADC_AUTH=false` + `GOOGLE_GENAI_USE_ENTERPRISE=false`). Passing `-m google/<model>` is rejected with an actionable error.
  - For unprefixed `-m <model>` with `antigravity-cli` and `antigravity-sdk`, the runner resolves `AGY_ADC_AUTH` and `GOOGLE_GENAI_USE_ENTERPRISE` in the `harbor run` environment of each build as follows: (1) if `GOOGLE_GENAI_USE_ENTERPRISE` is set, `AGY_ADC_AUTH` takes that value (otherwise if `GOOGLE_GENAI_USE_VERTEXAI` is set, `AGY_ADC_AUTH` takes `GOOGLE_GENAI_USE_VERTEXAI`); (2) if `AGY_ADC_AUTH` is unset and `GEMINI_API_KEY` (or its `GOOGLE_API_KEY` alias, in the env or `--ae`) is unset or empty, `AGY_ADC_AUTH=true`; (3) if neither `GOOGLE_GENAI_USE_ENTERPRISE` nor `GOOGLE_GENAI_USE_VERTEXAI` was set, `GOOGLE_GENAI_USE_ENTERPRISE` is set to the effective `AGY_ADC_AUTH` value. `AGENT_GEMINI_PLATFORM_INFERENCE` follows them automatically.
- **Project pool rotation & multi-trial assembly:**
  - Runs up to `len(--sandbox-project)` Cloud Build builds concurrently, polling build status every `>= 30s` locally while each Cloud Build step streams its Harbor `job.log` to Cloud Build stdout in real time, and rotates freed sandbox projects across remaining trials. Every build's Google Cloud console link (`https://console.cloud.google.com/cloud-build/builds;region=<region>/<build-id>?project=<worker-project>`) is printed when it is submitted and when it finishes.
  - Always copies each build's `jobs/$JOB_ID` to `gs://<bucket>/jobs/$BUILD_ID` (even on failure), and assembles multi-trial runs into a single unified Harbor job directory (`jobs/<job-name>/` locally, defaulting to `YYYY-MM-DD__HH-MM-SS`, and `gs://<bucket>/jobs/<job-name>__<short-id>/` in GCS so concurrent users never collide) with merged `result.json` stats (`metrics`, `pass_at_k`, `reward_stats`, `exception_stats`, token/cost totals) and per-trial `environment.kwargs` tags (`sandbox_project`, `worker_project`, `region`, `cloud_build_id`) in `config.json` and `result.json` ready for `uv run harbor view jobs`.

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `HealthcheckError … /tmp/.google_cloud_task_ready` or healthcheck timeout | `main` exited, Stage 1 failed (`.provision_rc != 0`), or `metadata` crashed during startup (DNS, IP-alias, credential, or server initialization). Check `/handoff/provision.log` and `/handoff/metadata_error.log` in the artifacts, or `docker logs <trial>-metadata-1` and `docker logs <trial>-main-1`. Common causes: Stage 1 failure; missing `GOOGLE_ADC_JSON` / `GOOGLE_CLOUD_PROJECT` / `GOOGLE_CLOUD_REGION`; gcloud can't reach the metadata sidecar |
| `could not determine the host ADC principal email (tokeninfo/userinfo returned no email…)` | Host ADC was created with custom `--scopes` that omitted `userinfo.email`, and the caller does not yet hold `roles/iam.serviceAccountTokenCreator` on `harbor-task-runner@<project>`. Re-run `gcloud auth application-default login` with the default scopes, or set `GOOGLE_TASK_RUNNER_SA=<sa-email>\|none` |
| `unknown flag: --project-name` or `Cannot connect to the Docker daemon` | The Compose v2 CLI plugin (`docker compose`) is missing or the container daemon isn't running. Verify with `docker info && docker compose version` |
| `gcloud crashed (MetadataServerException): The request is rejected` | Something returned 403 to gcloud's ID-token fetch. The current template returns 404 when identity tokens are disabled; make sure the task's `environment/` is in sync with the template |
| `Agent install failed: '>>>> Executing external compose provider…'` | Podman's compose banner. Export `PODMAN_COMPOSE_WARNING_LOGS=false` |
| An MCP call returns 403 from the proxy | The server isn't in `GOOGLE_MCP_SERVERS`, or its `url` doesn't match its `httpUrl` (see the proxy's startup log) |
| An MCP call returns 401 from the proxy | `credentials: agent` with `AGENT_AVAILABLE_ROLES = "none"`, or the metadata sidecar refused the token |
| `agy`: `PERMISSION_DENIED … 'aiplatform.endpoints.predict' denied` | `AGENT_GEMINI_PLATFORM_INFERENCE` resolved to false: none of `GOOGLE_GENAI_USE_ENTERPRISE`, `GOOGLE_GENAI_USE_VERTEXAI`, or `AGY_ADC_AUTH` was exported in the shell running `harbor run` (passing them with `--ae` doesn't reach Compose), or the task hard-codes `"false"` |
| `agy`: `invalid model selection` / `does not support reasoning_effort='medium'` / `--model gemini-4-argon requires --effort` | For `-a antigravity-cli`, pass unprefixed `-m gemini-4-argon-medium` (without `google/` and without `--ak reasoning_effort=medium`). For `-a antigravity-sdk`, pass `-m gemini-4-argon --ak reasoning_effort=medium` |
| `agy` asks for an API key / `GEMINI_API_KEY` not set | `AGY_ADC_AUTH` isn't set for the Harbor process (a value in `task.toml` doesn't reach the harness) |
| Resources left in the project | The trial was killed without stopping its containers. Stop them (`docker compose -p <project> down`) so the `cleanup` service runs, or recover with the Terraform state in the `metadata` container's `/handoff/tfstate`, or with `terraform import` (see `architecture.md` §7) |
