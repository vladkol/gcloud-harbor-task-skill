# Architecture reference

How a Google Cloud Harbor task built from `template/` works: every container, every stage, where the credentials are, and what Harbor does around them. File paths are relative to a task directory unless noted.

## 1. Containers and volumes

Agent environment (`environment/docker-compose.yaml`, started by Harbor for the trial):

| Service | Image | Purpose | Credentials |
|---|---|---|---|
| `metadata` | `environment/metadata/` | GCE metadata-server emulator on `169.254.169.254`, `metadata.google.internal`, `metadata` | `GOOGLE_ADC_JSON` (host ADC) |
| `provision` | `environment/Dockerfile` | Stage 1 provisioning; exits when done | none of its own |
| `main` | `environment/Dockerfile` | Stage 2: the agent's container | none |
| `google-mcp-proxy` | `environment/Dockerfile` | Optional Google remote MCP servers (see `google-mcp.md`) | `GOOGLE_ADC_JSON` |
| `cleanup` | `environment/Dockerfile` | Shutdown safety net (section 7) | `GOOGLE_ADC_JSON` |

| Volume | Mounted in | Contents |
|---|---|---|
| `task-handoff` → `/handoff` | `metadata`, `provision`, `cleanup` | `resources.txt`, `agent_env.sh`, `provision_env.sh`, `provision.log`, `tfstate/`, `instruction.md`, markers. Collected as a trial artifact (`service = "metadata"`), never mounted in `main` |
| `agent-handoff` → `/agent_handoff` | `provision` (rw), `main` (ro) | Only what the agent may see: `resources.txt`, `agent_env.sh`, `.provision_done`, `.provision_rc` (and `provision.log` on failure) |
| `lifecycle` → `/lifecycle` | `main` (rw), `cleanup` (ro) | `main_stopped` marker (section 7) |

`provision`, `main`, `google-mcp-proxy`, and `cleanup` are built from the same `environment/Dockerfile` (cached once). That image contains:
- the Cloud SDK, system `python3` (with `venv`), `uv` / `uvx`, Terraform 1.9.8, and the pre-cached `hashicorp/google` 6.x provider in `/opt/terraform-plugins`, for offline `terraform init`
- `jq`
- all entrypoint scripts from `environment/scripts/`
- the MCP server files from `environment/mcp/` in `/etc/google-cloud-task/mcp/`

`main` deletes the provision entrypoint, `terraform`, and the plugin cache at startup.

The separate verifier (`tests/docker-compose.yaml`) is another stack: its own `metadata` (same image, `INITIAL_METADATA_MODE=admin`) and a `main` built from `tests/resources/Dockerfile`.

## 2. Credentials model

- **Only three containers ever hold `GOOGLE_ADC_JSON`:** `metadata`, `google-mcp-proxy`, and `cleanup`. The agent never sees it, and no container exposes it over the network.
- **Ambient GCE / Cloud Build metadata & strict host metadata isolation:** when `GOOGLE_ADC_JSON` is omitted on a GCE or Cloud Build VM, `metadata` (`task_identity.py`) falls back to `google.auth.compute_engine.Credentials()`. Inside `metadata`, policy routing (`ip rule add pref 100 lookup local`, `ip rule del pref 0 lookup local`, `ip rule add pref 50 iif lo to 169.254.169.254/32 lookup main`) serves `169.254.169.254/32` to incoming requests while routing `metadata`'s own outbound requests (`iif lo`) out `eth0` to the host VM's GCE metadata server. Every other container (`provision`, `main`, `google-mcp-proxy`, `cleanup`, and the verifier's `main`) permanently keeps `ip route replace unreachable 169.254.169.254/32` in its main routing table (never routing `169.254.169.254/32` across `eth0`, which would expose host metadata if deleted or trigger Podman `netavark` MASQUERADE SNAT) and instead binds `169.254.169.254/32` on `lo` with a local forwarder to `${META_IP}:80` on the intra-subnet bridge.
- **Trial identity (`GOOGLE_TASK_RUNNER_SA`).** Defaults to `auto` (`none` uses the host ADC directly; an email uses an existing service account as-is): `environment/metadata/task_identity.py` impersonates a project-local runner service account from the host ADC (`_ResilientImpersonatedCredentials`), and every token (all stages, `cleanup`, the MCP proxy) belongs to it. On cold projects where the runner account does not yet exist (or `iam.googleapis.com` is disabled), `auto` first batch-enables the core bootstrap APIs (`serviceusage`, `cloudresourcemanager`, `iam`, `iamcredentials`, `sts`, `apikeys`—enabling `serviceusage` without `X-Goog-User-Project` first if needed), creates `harbor-task-runner@<project>`, grants it `roles/editor`, `roles/iam.securityAdmin`, `roles/storage.admin`, `roles/iap.tunnelResourceAccessor` and `roles/aiplatform.user`, checks via `serviceAccounts.testIamPermissions` (`iam.serviceAccounts.getAccessToken`) whether the ADC principal can already mint tokens for it (and only resolves the caller's email via metadata/`tokeninfo`/OIDC `userinfo` and grants `roles/iam.serviceAccountTokenCreator` on the runner SA when that permission is missing), and—whenever project bindings were added—waits via `projects.testIamPermissions` (including `aiplatform.endpoints.predict`) until those roles are active for the runner account (idempotent, safe under concurrent trials). `_ResilientImpersonatedCredentials` reuses fresh runner tokens (`>= 50m` remaining TTL) so `downscoped.Credentials.refresh()` does not re-hit `iamcredentials` immediately after cold-project SA creation, and retries transient IAM replica lag (`404`/`403`/`429`/`5xx`, transport errors) across both access-token and ID-token minting. The emulator then reports the runner's email as the instance identity, and identity tokens are minted for it with the requested audience. Why it exists: tools that act *as the principal* (such as OS Login for Cloud Run / Compute SSH) reject principals outside the project's organization without an org-level `roles/compute.osLoginExternalUser` grant, and APIs like `apikeys.googleapis.com` reject user ADC tokens whose OAuth client quota project is `gcloud`'s shared project (`764086051850`). A service account created in the project is inside the organization and has the project as its native consumer identity. No service account key is ever created; the host ADC remains the root credential and stays in the same three containers.
- **Downscoping.** `metadata` (`environment/metadata/server.py`) mints tokens with a **Credential Access Boundary** over the project:
  - `ADMIN_AVAILABLE_ROLES`, Compose default `inRole:roles/editor,inRole:roles/iam.securityAdmin,inRole:roles/storage.admin,inRole:roles/iap.tunnelResourceAccessor` (`server.py`'s `DEFAULT_ADMIN_ROLES` also includes `viewer` and `aiplatform.user`, which only applies when Compose does not set the variable): Stage 1 and Stage 3.1/3.3. No `roles/owner`: `iam.securityAdmin` covers project and resource-level `setIamPolicy`.
  - `AGENT_AVAILABLE_ROLES`, set per task in `task.toml`: Stage 2. `none` disables the metadata server for the agent, using `unreachable` routes to both `169.254.169.254` and the sidecar IP. For troubleshooting tasks, use `inRole:roles/editor,inRole:roles/resourcemanager.projectIamAdmin,inRole:roles/iam.securityAdmin` (and verify least privilege on the workload's runtime service account in Stage 3); for narrower tasks that omit `roles/editor`, always include `inRole:roles/serviceusage.serviceUsageConsumer` so `--billing-project` / `X-Goog-User-Project` calls succeed.
  - `JUDGE_AVAILABLE_ROLES`, default `viewer` + `storage.objectViewer` + `aiplatform.user`: Stage 3.2.
  - **Effective permissions & ceiling under `GOOGLE_TASK_RUNNER_SA=auto`:** a Credential Access Boundary restricts a token to the intersection of the boundary's roles (`*_AVAILABLE_ROLES`) and **all** of the principal's real grants—both project-level IAM and resource-level grants (BigQuery dataset ACLs, Cloud Storage bucket IAM, service account IAM). Under `GOOGLE_TASK_RUNNER_SA=auto`, `RUNNER_ROLES` (`editor`, `iam.securityAdmin`, `storage.admin`, `iap.tunnelResourceAccessor`, `aiplatform.user`) sets the baseline project-level grants:
    - **Resource-level grants** (for example, `OWNER` on a BigQuery dataset that the runner SA created) are usable whenever the boundary lists a role containing those permissions—such as adding `inRole:roles/bigquery.admin` to `ADMIN_AVAILABLE_ROLES` so `bq show` (`bigquery.tables.get`) and `bq rm` (`bigquery.datasets.delete`) succeed.
    - **Project-level permissions** absent from `RUNNER_ROLES`—such as `bigquery.jobs.listAll` (required for `INFORMATION_SCHEMA.JOBS_BY_PROJECT`) or `logging.privateLogViewer`—are absent by default in `auto` mode. When all queries share one trial identity, query `INFORMATION_SCHEMA.JOBS_BY_USER` (needs only `bigquery.jobs.list`). When multi-SA forensics genuinely requires `JOBS_BY_PROJECT` or `privateLogViewer` (as in `bq-partner-rls-leak*`), bind those roles via a Terraform-managed `google_project_iam_member` in `provision/main.tf` on a dedicated per-trial sandbox project (removed on `terraform destroy`), or run with `GOOGLE_TASK_RUNNER_SA=<email>` / `none`—never via unmanaged `gcloud projects add-iam-policy-binding`.
  - `AGENT_GEMINI_PLATFORM_INFERENCE=true` appends `inRole:roles/aiplatform.rapidevalServiceAgent` to the agent roles (not when they are `none`). That role holds a single permission, `aiplatform.endpoints.predict`, which grants model inference for Antigravity CLI and SDK in ADC mode without allowing resource creation. Compose defaults the switch to the host's `GOOGLE_GENAI_USE_ENTERPRISE`, falling back to `GOOGLE_GENAI_USE_VERTEXAI` (only when `GOOGLE_GENAI_USE_ENTERPRISE` is unset), then `AGY_ADC_AUTH`.
  - **Enforcement outside Cloud Storage:** Google documents Credential Access Boundaries for Cloud Storage only, while Gemini platform (f.k.a. "Vertex AI") enforces our project-wide boundary on direct `aiplatform.googleapis.com` calls (`aiplatform.endpoints.predict` is denied unless a listed role grants it). STS rejects `availabilityCondition` on a project-wide rule, so the permission can't be pinned to Gemini models. In practice, **BigQuery generative AI functions** (`AI.AGG`, `AI.GENERATE`, `AI.CLASSIFY`, `AI.IF`, …) succeed whenever the caller can run BigQuery jobs and the underlying principal (the runner SA in `auto` mode, or the host ADC principal in `none` mode) holds `roles/aiplatform.user`, even when `aiplatform.endpoints.predict` is omitted from `AGENT_AVAILABLE_ROLES`.
- **Stage switching in the agent environment** (`INITIAL_METADATA_MODE=auto`):
  - Before `/handoff/.provision_done` exists, admin tokens go **only** to requests presenting `provision`'s cryptographic `X-Metadata-Stage-Cap` capability (`cap:<hex>`, written by `provision` to `/handoff/.provision_ip` on the isolated `task-handoff` volume and injected automatically by `provision`'s local `169.254.169.254:80` HTTP forwarder). Every other caller gets agent tokens.
  - After `.provision_done`, the admin and judge credential sets are wiped from memory, `.provision_ip` is deleted, and the mode is locked to `agent`.
  - For shutdown cleanup, the `cleanup` container registers a separate cryptographic capability (`cap:<hex>`) via `/handoff/.cleanup_ip` (never mounted in `main`), which `metadata`'s background watcher proactively ingests into memory and unlinks so `google-cloud-admin-token.py` can request a downscoped admin token with `X-Metadata-Stage-Cap` on shutdown even when `GOOGLE_ADC_JSON` is not set.
  - `/_internal/lock-judge` and `/_internal/unlock-admin` are rejected unless `INITIAL_METADATA_MODE=admin`, which only the verifier stack uses.
- **Verifier stack:** starts in admin mode. Stage 3.2 locks it to judge roles with a one-time secret, waits until `aiplatform.googleapis.com` `:countTokens` succeeds with the judge token, and Stage 3.3 unlocks admin with the same secret. The secret is never exported to the judge process.
- **Identity tokens:** `/computeMetadata/v1/instance/service-accounts/*/identity` works only with `IDENTITY_ENDPOINT_ENABLED=true`.
  - When disabled it returns **HTTP 404, not 403**. gcloud fetches an ID token on *every* credential refresh, including `gcloud auth print-access-token`. It tolerates a 404 there, but a 403 makes it raise `MetadataServerException`, which breaks every gcloud command.
  - The variable name avoids `TOKEN` on purpose: Harbor redacts values of env keys that match `KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|AUTH` across the whole trial directory, which would turn `"true"` into `[REDACTED]` inside JSON files.
- **Host gateway:** `main` routes `host.containers.internal` to `unreachable`, so the agent can't reach services on your machine.

## 3. Stage 1: provisioning (`provision` service)

`environment/scripts/google-cloud-provision-entrypoint.sh`:
1. Validates `GOOGLE_CLOUD_PROJECT` and `GOOGLE_CLOUD_REGION`, which are mandatory; it fails fast and writes `.provision_rc=1`.
2. Generates `RESOURCE_SUFFIX` (8 hex characters) for concurrency-safe names, and exports:
   - `HANDOFF_DIR`, `AGENT_HANDOFF_DIR`, `RESOURCES_FILE`, `AGENT_ENV_FILE`
   - `TF_STATE_DIR` (`/handoff/tfstate`), `TF_PLUGIN_DIR`
   - `TF_VAR_project_id`, `TF_VAR_region`, `TF_VAR_resource_suffix`
   - `GOOGLE_CLOUD_LOCATION` (default `global`)
3. Routes to the metadata sidecar (`setup-google-cloud-metadata-route.sh`: caches `metadata` and `google-mcp-proxy` in `/etc/hosts` only after HTTP readiness succeeds, failing immediately if `/handoff/metadata_error.log` was written by `metadata` on a startup error or if `metadata` exits/stops answering) and configures gcloud.
4. Writes `/handoff/provision_env.sh`, with suffix, project and region, for the verifier and the cleanup service. Writes a minimal `AGENT_ENV_FILE`, with the project only (plus `HARBOR_MORE_INSTRUCTIONS` if set, and `AGY_ADC_AUTH=true` / `GOOGLE_GENAI_USE_ENTERPRISE=true` paired when truthy under `GOOGLE_GENAI_USE_ENTERPRISE -> GOOGLE_GENAI_USE_VERTEXAI -> AGY_ADC_AUTH` precedence; falsy values are left unset as documented by `agy`).
5. Stages task skills (`/provision/skills` → `/agent_handoff/task_skills`) and plugins (`/provision/plugins` plus the job-level `HARBOR_PLUGINS_DIR`, mounted at `/host_plugins`) into the local marketplace `/agent_handoff/plugins` (`harbor-local`: one folder per plugin, generated `.claude-plugin/marketplace.json`, `.agents/plugins/marketplace.json` and `plugins.json`), rewriting any plugin Google MCP URLs matching `environment/mcp/*.json` to `http://google-mcp-proxy:9099/...` and recording them in `plugins.json` `mcp_servers`. Saves the run context (`HARBOR_RUN_CONTEXT`: harbor command line + non-secret env from `cloud_build_runner.py`) to `/handoff/run_context.json`, which the verifier copies to `/logs/verifier/run_context.json` and the judge renders in `trajectory_analysis.md` / `judge_report.json`.
6. Enables the `required_apis` of every server in `GOOGLE_MCP_SERVERS`, and for `credentials: "api_key"` servers (in `GOOGLE_MCP_SERVERS`, or whose `api_key_env` is referenced by a staged plugin or skill) enables their `required_apis`, provisions a trial-scoped API key restricted to the server's API (with bounded retry and `api-keys list` deduplication across cold-project `apikeys.googleapis.com` activation lag, keeping `keyString` out of `provision.log`), exports its `api_key_env` in `AGENT_ENV_FILE`, and records its resource name in `/handoff/api_keys.txt`. With `AGENT_GEMINI_PLATFORM_INFERENCE=true` it also enables `aiplatform.googleapis.com`, and fails if `AGENT_AVAILABLE_ROLES=none` or the value is not a boolean. With host `GEMINI_API_KEY=auto` (received as `GEMINI_API_KEY_REQUEST`) it enables `generativelanguage.googleapis.com`, reuses or creates the persistent `HARBOR_GEMINI_API_KEY_AUTO` key (restricted to the Gemini API, with the same cold-project retry, not in `api_keys.txt`), and exports it as `GEMINI_API_KEY` in `AGENT_ENV_FILE`; the `BASH_ENV` profile makes it replace the literal `auto` that Harbor passes to each agent exec.
7. Runs the task's `/provision/provision.sh` (`provision/` is mounted read-only and never in `main`). When `AGENT_GEMINI_PLATFORM_INFERENCE=true` and `/provision/provision.sh` succeeds, probes `aiplatform.googleapis.com` `:countTokens` (`task_identity.py --wait-gemini-platform`) using the agent's downscoped token from `http://metadata/...` (without `X-Metadata-Stage-Cap`) so Stage 2 never starts while cold-project Gemini platform IAM or Service Usage caches are still propagating.
8. Hands off: copies `resources.txt` and `agent_env.sh` to `/agent_handoff` (read-only), locks `tfstate` to `0700`, and writes `.provision_rc` and `.provision_done` to both handoff volumes.

Task patterns:
- **gcloud** (`gcs-bucket`): create resources directly, with an `ERR` trap that rolls back, and ship an idempotent `provision/cleanup.sh`.
- **Terraform** (`cloud-run-troubleshoot`, `google-cloud-permissions-audit`):
  - copy `/provision/*` into `${TF_STATE_DIR}`, then `terraform init -plugin-dir=${TF_PLUGIN_DIR}`, then `apply`
  - retry once for IAM eventual consistency, and `destroy` on failure
  - set `add_terraform_attribution_label = false` on the provider

  `terraform_data` + `local-exec` can run custom steps.
- **Packaging container images in Stage 1** (`cloud-run-troubleshoot`):
  - `push_image.py` appends `/app/server.py` (`provision/app.py`) as a layer onto `python:3.12-slim` via an Artifact Registry remote repository and pushes the image directly to the Registry HTTP v2 API without a Docker daemon or Cloud Build.
  - The source files in `${TF_STATE_DIR}` are deleted after the push.

What the agent may see goes into `RESOURCES_FILE` (copied read-only to `/workspace/resources.txt`) and `AGENT_ENV_FILE`. The latter is sourced by `/etc/profile.d/google_cloud_task.sh` and by `BASH_ENV`, and is served as metadata instance attributes.

## 4. Stage 2: agent (`main` service)

`environment/scripts/google-cloud-main-entrypoint.sh`:
1. Removes provisioning-only tools, and blocks the host gateway.
2. Waits for `/agent_handoff/.provision_done`, and fails the trial (exit 1, healthcheck never passes) if `.provision_rc` isn't 0.
3. Copies `resources.txt` to `/workspace` (appending `HARBOR_MORE_INSTRUCTIONS` if set).
4. Maps `metadata.google.internal` to `169.254.169.254` in `/etc/hosts`, routes `169.254.169.254` to the sidecar and checks that `gcloud auth print-access-token` works, or applies the `none` lockdown.
   - Why the hosts entry: the Compose alias resolves the name to the sidecar's own IP. Off Google Cloud, Go's `metadata.OnGCE()` races an HTTP probe of `169.254.169.254` against a DNS check that the name resolves to `169.254.169.254`, and takes the first answer, so Go clients (Antigravity CLI) would randomly miss ADC. `main` also sets `GCE_METADATA_HOST=metadata.google.internal`, which makes Go skip detection altogether.
5. Copies task skills into `skills_dir` and task rules into each harness's rules files, and installs the staged plugins. Harbor has no plugin support and installs the agent CLIs after this entrypoint, so instead of `<cli> plugin install` it writes the installed-plugin state each CLI's own install writes (verified with agy 1.4.6, Claude Code 2.1.310, codex-cli 0.164.0), in the config directories Harbor's harnesses use:
   - **agy:** `~/.gemini/config/plugins/<name>/`, `config.json` (`plugins.<name>.enabled`), `import_manifest.json` (`imports[]`).
   - **Claude Code:** `CLAUDE_CONFIG_DIR=/logs/agent/sessions`: `plugins/cache/harbor-local/<name>/<version>/`, `plugins/installed_plugins.json`, `plugins/known_marketplaces.json`, and `settings.json` (`enabledPlugins`, `extraKnownMarketplaces`).
   - **Codex:** `CODEX_HOME=/tmp/codex-home`: `plugins/cache/harbor-local/<name>/<version>/`. Harbor writes `config.toml` itself, so the `[marketplaces.harbor-local]` / `[plugins."<name>@harbor-local"]` entries come from `harbor run --ak config=<file>` (generated by `cloud_build_runner.py` for `-a codex`).
6. Touches `/tmp/.google_cloud_task_ready`; Harbor's healthcheck (`task.toml`) waits for it.
7. Waits for SIGTERM, then writes `/lifecycle/main_stopped` (section 7).

No MCP configuration is written here: Harbor writes each agent's native MCP config from `--mcp-config` (see `google-mcp.md`).

## 5. Stage 3: separate verifier

Harbor's lifecycle in separate-verifier mode (`src/harbor/trial/single_step.py`):
1. The agent finishes.
2. Harbor stops **`main` only**.
3. It collects artifacts: `/logs/agent`, `/workspace`, and `/handoff` from `metadata`.
4. It stops the **whole agent environment**.
5. It starts the verifier stack, uploads the artifacts to `/logs/artifacts/...`, and runs `tests/resources/test.sh`.

`tests/resources/test.sh`:
- **Stage 3.1, deterministic checks:** sources `provision_env.sh` and `agent_env.sh`, then runs `bash /tests/verify.sh 2>&1` as root with admin roles (redirecting `verify.sh` stderr into stdout so `FAIL:` diagnostics appear in `test-stdout.txt`). Exit code 0 means `deterministic_score = 1.0`.
- **Stage 3.2, LLM judge:**
  - Enables `aiplatform.googleapis.com` if needed, then locks the metadata sidecar to `JUDGE_AVAILABLE_ROLES`.
  - Makes `/tests`, `/logs/agent`, `/workspace`, `/handoff` and `/logs/artifacts` read-only (`tfstate`, `api_keys.txt`, and `agent_env.sh` stay root-only).
  - Runs `tests/resources/judge.py` (Antigravity SDK against Gemini platform with `AGY_ADC_AUTH=true` and `GOOGLE_GENAI_USE_ENTERPRISE=true`, model `JUDGE_MODEL`, default `gemini-4-argon` with low thinking; up to `JUDGE_TIMEOUT_SEC`=1800 s per judge stage, `JUDGE_ATTEMPT_TIMEOUT_SEC`=1200 s per session) as the unprivileged `judge` user, with the rubric `tests/rubric.md`.
  - Retries transient model-API failures. The SDK's own `RetryConfig` covers 429/503 responses, but a dropped connection (an HTTP/2 GOAWAY with `server_shutting_down`, `UNAVAILABLE`, a connection reset) ends the SDK session with a terminal error. `judge.py` then starts a fresh session with exponential backoff (5 s, doubling, capped at 60 s, with jitter) until `JUDGE_RETRY_MAX_WAIT_SEC` (default 180) seconds of waiting are used up. Non-transient errors, such as an unparseable verdict, fail immediately. `judge_report.json` records `token_usage.n_attempts`, and tokens from failed attempts are included in the totals.
  - Outputs (all `ya29.` OAuth access tokens scrubbed before writing):
    - `judge_report.json` (verdict, criteria, `trajectory_analysis`, `token_usage`)
    - `judge_trajectory.json`
    - `trajectory_analysis.md`: problem, obstacles, discoveries, tools and techniques, result
  - `SKIP_LLM_JUDGE=true`, or judge roles set to `none`, skips the judge and gives `judge_score = 1.0`.
- **Stage 3.3, cleanup:** unlocks admin, runs `bash /tests/verify.sh --cleanup` (which runs `terraform destroy` on the `tfstate` copy), and deletes any trial-scoped API keys listed in `/handoff/api_keys.txt`.
- **Rewards:**
  - `reward.json` / `reward.txt`, where `reward = deterministic_score × judge_score`
  - `reward-details.json`, Harbor's native format, rendered by `harbor view`: the deterministic and judge groups, judge token usage, and `trajectory_analysis.md` as Markdown

## 6. Harbor interactions and gotchas

- **`[environment.env]` overrides the shell environment.** A literal value in `task.toml` always wins over an exported variable. Use `KEY = "${KEY:-default}"` to keep a value switchable from the shell. `--ae` only reaches the agent process, not the containers.
- **Secret redaction:** Harbor redacts the values of agent and verifier env keys that match `KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|AUTH` throughout the trial directory. Never pass boolean flags under such names.
  - That includes Antigravity CLI's `AGY_ADC_AUTH`. `--ae AGY_ADC_AUTH=true` would turn every literal `true` in the trial's text files into `[REDACTED]`. **Export it in the shell instead.** The harness reads `--ae` first, then the Harbor process environment, which Harbor doesn't scrub.
- **`task.toml` can't configure the agent harness.** `[environment.env]` only reaches the `docker compose` processes. Harness switches such as `AGY_ADC_AUTH` must be in the environment of the `harbor run` process. That's why Compose derives `AGENT_GEMINI_PLATFORM_INFERENCE` from the host's `GOOGLE_GENAI_USE_ENTERPRISE` / `GOOGLE_GENAI_USE_VERTEXAI` / `AGY_ADC_AUTH`, and why the template's `task.toml` keeps it empty by default (`"${AGENT_GEMINI_PLATFORM_INFERENCE:-}"`): a resolved `"false"` would block that fallback.
- **Image cache:** images are keyed by the `environment/` content hash. Use `--force-build` after changing shared infrastructure.
- **Podman's `docker` shim:** export `PODMAN_COMPOSE_WARNING_LOGS=false`. Otherwise Harbor's stdout parsing breaks, for example agent install fails with `KeyError: '>>>> Executing external compose provider…apt-get'`.
- **Launching trials:** launch each parallel `harbor run` as its own process (not `cmd &` inside one shell that then exits), or the trials get killed and leave resources behind. Use one Google Cloud project per concurrent trial.

## 7. Shutdown cleanup safety net (`cleanup` service)

If a trial stops before Stage 3.3 (agent install errors, crashes, Ctrl-C, a manual `docker compose down`), provisioned resources would be orphaned. The `cleanup` service idles all trial long and acts on SIGTERM (`stop_grace_period: 5m`). `environment/scripts/google-cloud-cleanup-entrypoint.sh`:

- **Should it run?** Decided by a marker, not by timing:
  - **Normal path:** Harbor stops `main` by itself first (section 5, step 2), and `main` writes `/lifecycle/main_stopped` on SIGTERM. When the environment then stops, `cleanup` sees the marker and **does nothing**; Stage 3.3 owns cleanup.
  - **Early failure:** Harbor stops the whole environment at once. `cleanup` has `depends_on: main`, so Compose stops it **before** `main`; the marker is absent and it deletes everything (unless Stage 1 aborted before writing `/handoff/provision_env.sh` or `/handoff/tfstate`, in which case nothing reached Google Cloud and `cleanup` exits immediately).
  - Stopping `main` alone does not stop `cleanup`.
- **What it deletes:**
  - mints its own admin token (`google-cloud-admin-token.py`: `GOOGLE_ADC_JSON`, or the runner service account impersonated from it, downscoped to `ADMIN_AVAILABLE_ROLES`)
  - runs `terraform destroy` on `/handoff/tfstate`
  - runs `/provision/cleanup.sh` if the task ships one, with `provision_env.sh` and `agent_env.sh` sourced
  - deletes any trial-scoped API keys recorded in `/handoff/api_keys.txt`

  Every step is idempotent.
- **Limits:**
  - Only where Compose services get SIGTERM: the `docker` / `podman` environments, and only if the containers are eventually stopped.
  - Not covered: a verifier crash before Stage 3.3.
  - Recovery when state is lost: rebuild a Terraform state with `terraform import` of the suffixed resources, then `destroy`.
    - Imported `google_cloud_run_v2_service` resources have `deletion_protection = true` in state, so delete those with `gcloud`.

## 8. Security notes

- **The agent's power** equals `AGENT_AVAILABLE_ROLES` on the project (intersected with the principal's real grants—`RUNNER_ROLES` plus any resource-level ACLs in `GOOGLE_TASK_RUNNER_SA=auto` mode), plus the network: unrestricted egress except the host gateway. Everything else (ADC, admin tokens, Terraform state, provisioning sources, the verifier) is out of its reach.
- **Model inference** (`AGENT_GEMINI_PLATFORM_INFERENCE`) adds `aiplatform.endpoints.predict` only for direct `aiplatform.googleapis.com` calls. The agent can't create or deploy anything with it, but it can call any publisher model (including expensive ones such as Imagen, Veo, or enabled partner models) and any endpoint already deployed in the project. In addition, when the agent holds BigQuery job permissions (`roles/bigquery.user` / `roles/bigquery.jobUser`) and `aiplatform.googleapis.com` is enabled with a principal holding Gemini platform permissions, BigQuery generative AI functions (`AI.AGG`, `AI.GENERATE`, `AI.CLASSIFY`, …) can invoke Gemini even when `AGENT_GEMINI_PLATFORM_INFERENCE` is false. The risk is spend, not leftover resources.
- **The agent controls `/lifecycle/main_stopped`.** Writing it early only skips cleanup of its own failed trial; it can't make cleanup run early.
- **MCP:** `google-mcp-proxy` never exceeds the agent's roles for `credentials: agent` servers. `credentials: api_key` is reserved for public documentation/catalog servers such as Developer Knowledge, using a trial-scoped API key restricted to that single API (`DEVELOPERKNOWLEDGE_API_KEY`).
- **Image access:** roles that allow deploying an image (for example `gcloud run services update` needs `artifactregistry.repositories.downloadArtifacts`) also allow pulling it. Keep secrets out of images; host images in a registry the agent can't read if pulling them is a concern.
