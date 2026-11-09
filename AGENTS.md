# AGENTS.md: working in `gcloud-harbor-task-skill`

Instructions for coding agents (and humans) changing this repository. Read the user-facing [`README.md`](README.md) first; the deep technical reference is [`skills/create-google-cloud-task/references/architecture.md`](skills/create-google-cloud-task/references/architecture.md).

## What lives where

| Path | Role | Edit? |
|---|---|---|
| `skills/create-google-cloud-task/template/` | Source of truth for **all shared infrastructure** and the task skeleton | yes, then sync |
| `examples/<task>/` | Complete runnable tasks: template + task-specific files | task-specific files only |
| `skills/create-google-cloud-task/examples/<task>.patch` | **Generated** unified diff that turns `template/` into `examples/<task>` (agent-facing; shared infrastructure excluded) | never by hand; run `scripts/make-example-patches.sh` |
| `skills/create-google-cloud-task/SKILL.md`, `references/*.md` | Skill documentation | yes; keep them consistent with the code |

Shared infrastructure, which must be byte-identical in the template and every example:
- `environment/**`: `Dockerfile`, `docker-compose.yaml`, `metadata/`, `scripts/`, `mcp/`
- `tests/docker-compose.yaml`
- `tests/resources/**`: `test.sh`, `judge.py`, `Dockerfile`

## Workflow for any change

1. **Shared infrastructure:** edit `template/`, then `rsync -a --delete --exclude __pycache__ template/<path>/ examples/<task>/<path>/` for every example. Run `scripts/check-shared-infra.sh`.
2. **A task:** edit `examples/<task>/`, then run `scripts/make-example-patches.sh`, and run `--check` before finishing. The check also confirms that each patch round-trips to the full task.
3. **Docs:** update `SKILL.md` and the relevant `references/*.md` together with the code. If behavior changes, the docs must say so.
4. **Lint, type check, test:** `bash -n` every shell script you touched. Run `uv sync` once, then `uv run ruff check`, `uv run ruff format --check`, `uv run ty check` and `uv run pytest` (the root `pyproject.toml` is development tooling only). The `metadata/server.py`, `scripts/*.py` and `tests/resources/judge.py` scripts run on the container's system `python3` (3.13) with **stdlib + the Cloud SDK's `third_party` libraries only** (on `PYTHONPATH`), such as `google-auth` and `requests`; the SDK's bundled `yaml` is broken under Python 3. Never add runtime dependencies for them to `pyproject.toml`.
5. **Validate end to end** (section "Testing").

## Invariants: do not break these

- **No unrestricted credential reaches `main`.** `GOOGLE_ADC_JSON` goes only to `metadata`, `google-mcp-proxy` and `cleanup`. Only trial-scoped API keys restricted to a single non-project API (such as `DEVELOPERKNOWLEDGE_API_KEY` restricted to `developerknowledge.googleapis.com`) may be provisioned into `agent_env.sh`, and they must be recorded in `/handoff/api_keys.txt` and deleted in Stage 3.3 and `cleanup`. The one exception is `GEMINI_API_KEY=auto`: the project-level `HARBOR_GEMINI_API_KEY_AUTO` key, restricted to `generativelanguage.googleapis.com`, is reused across trials and deliberately **not** recorded in `api_keys.txt`. No secrets in `--ae`.
- **One trial identity.** `GOOGLE_TASK_RUNNER_SA` (`auto` by default, `none` for raw host ADC, or an email) decides whose tokens every container gets; `metadata`, `cleanup` and `google-mcp-proxy` all go through `environment/metadata/task_identity.py`. Never mint a token from `GOOGLE_ADC_JSON` directly in new code, never create service account keys, never grant `roles/owner`, and never put a trial suffix on the runner account (suffix-keyed cleanup must not delete it).
- **Downscoping everywhere.** The agent's power is exactly `AGENT_AVAILABLE_ROLES` (plus the predict-only role when `AGENT_GEMINI_PLATFORM_INFERENCE` is on). Every non-`metadata` container keeps `unreachable 169.254.169.254/32` on `eth0` and forwards `169.254.169.254:80` on `lo` over the intra-subnet bridge (`${META_IP}:80`, avoiding Podman `netavark` MASQUERADE SNAT). Admin tokens in Stage 1 exist only before `.provision_done`, require `provision`'s cryptographic `X-Metadata-Stage-Cap` capability (registered via `/handoff/.provision_ip` on the isolated `task-handoff` volume), and are wiped from memory afterwards; `cleanup` uses its own cryptographic capability registered via `/handoff/.cleanup_ip` (proactively ingested into memory and unlinked).
- **The identity endpoint returns 404 (not 403) when disabled.** gcloud fetches an ID token on every credential refresh and crashes on 403.
- **Never put boolean or config values under env names matching `KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|AUTH`.** Harbor (`is_sensitive_env_key`) redacts those values throughout trial files. That is why the identity-token switch is `IDENTITY_ENDPOINT_ENABLED` (no `TOKEN` substring).
- **`[environment.env]` beats the shell.** Switchable values must be written `KEY = "${KEY:-default}"`.
- **`AGY_ADC_AUTH` is exported, never passed with `--ae`.** Its name matches `AUTH`, so `--ae` would make Harbor redact every literal `true` in the trial files. `task.toml` can't set it either: `[environment.env]` reaches Compose, not the harness. For `antigravity-cli` and `antigravity-sdk`, `cloud_build_runner.py` resolves `AGY_ADC_AUTH` and `GOOGLE_GENAI_USE_ENTERPRISE` together (if `GOOGLE_GENAI_USE_ENTERPRISE` is set, `AGY_ADC_AUTH` takes its value; if `AGY_ADC_AUTH` is unset and `GEMINI_API_KEY` is unset/empty, `AGY_ADC_AUTH=true`; if `GOOGLE_GENAI_USE_ENTERPRISE` is unset, it takes `AGY_ADC_AUTH`), and `docker-compose.yaml` + `provision` pair them inside the containers. Judges always use `AGY_ADC_AUTH=true` and `GOOGLE_GENAI_USE_ENTERPRISE=true`.
- **Agent model inference is one switch.** `AGENT_GEMINI_PLATFORM_INFERENCE` (Compose default: the host's `GOOGLE_GENAI_USE_ENTERPRISE`, falling back to `AGY_ADC_AUTH`) makes `metadata` append the predict-only role and makes `provision` enable `aiplatform.googleapis.com`. Don't add inference roles to tasks' `AGENT_AVAILABLE_ROLES`, and keep the template's `task.toml` default empty so the fallback works.
- **In `main`, `metadata.google.internal` resolves to `169.254.169.254`, and `GCE_METADATA_HOST` is set.** Go clients (Antigravity CLI) detect the metadata server through both; without them, ADC detection is a race.
- **Cleanup must stay idempotent,** and the `cleanup` service must only act when `/lifecycle/main_stopped` is absent. Harbor stops the whole agent environment **before** the separate verifier runs; unconditional cleanup there would delete resources before verification.
- **Logs must not contain secrets.** `/handoff/provision.log` is a collected artifact. Redirect anything that may echo credentials away from it.
- **Naming & instruction style:** say "Google Cloud" (`google-cloud`, `google_cloud`), never "GCP". Say `Gemini platform (f.k.a. "Vertex AI")` on first mention in a document or instruction, and `Gemini platform` (lowercase "p") thereafter. `instruction.md` must read like a realistic user issue (stating the problem, important starting data points, requirements/restrictions, and expected deliverables), must never give away clues or parts of the solution unless requested by the task author, and must never mention the metadata server or credential plumbing.

## Google remote MCP & Plugins

- **`environment/mcp/<name>.json` serves two readers.**
  - **Harbor** reads `type`/`url`; the `url` is the proxied address `http://google-mcp-proxy:9099/<host>/<path>`. Harbor drops every other field (`load_mcp_servers` keeps only `name`, `type`/`transport`, `url`, `command`, `args`).
  - The **proxy** and the **provision entrypoint** read the extra fields (`httpUrl`, `credentials`, `api_key_env`, `required_apis`, `required_roles`) from the copy baked into the image at `/etc/google-cloud-task/mcp/`.
- **Invariants for those files:**
  - The file name, the `mcpServers` key, and the `GOOGLE_MCP_SERVERS` entry are the same `<name>`.
  - `url == "http://google-mcp-proxy:9099/" + httpUrl.removeprefix("https://")`; the proxy ignores a server that breaks this.
  - `httpUrl` must be `https://*.googleapis.com/...`.
  - `credentials` defaults to `agent` (uses the agent's downscoped access token; requires `roles/mcp.toolUser` and `roles/serviceusage.serviceUsageConsumer` in `AGENT_AVAILABLE_ROLES`). Use `api_key` with `api_key_env` for public servers that reject downscoped tokens (such as `google-developer-knowledge` with `DEVELOPERKNOWLEDGE_API_KEY`), which makes Stage 1 provision a trial-scoped API key restricted to `required_apis`. Use `host_adc` only for 1P user-bound servers that require the caller's own Google user OAuth token (such as `autocloud`, paired with `user_project_env` / `force_project_arg_env: "OPERATOR_AGENT_PROJECT"` and `timeout_seconds: 1200` for local Docker/Podman runs).
- **Standalone vs. plugin-bundled MCP:** for standalone MCP (no plugin), both switches are needed: `--mcp-config` for the agent, and `GOOGLE_MCP_SERVERS` for provisioning (API enablement + restricted API key creation) and the proxy allow-list. Don't "simplify" either away. When no plugin is staged and `GOOGLE_MCP_SERVERS` is unset, all MCP servers are off by default (403).
- **Skills and plugins:** standalone skills use Harbor's `--skill` (per job) or `provision/skills/` (per task), delivered through `skills_dir = "/etc/google-cloud-task/skills"`. Plugins come from `provision/plugins/` (per task) and `HARBOR_PLUGINS_DIR` (per job; `cloud_build_runner.py --plugin`). Provision stages them as the local marketplace `/agent_handoff/plugins` (`harbor-local`), rewrites any plugin MCP server URLs matching `environment/mcp/*.json` to `http://google-mcp-proxy:9099/...` (recording them in `plugins.json` `mcp_servers` so `google-mcp-proxy` allow-lists them after `.provision_done` without pre-enabling non-`api_key` sandbox APIs), and `main` writes each harness's installed-plugin files (agy `~/.gemini/config`, Claude Code `/logs/agent/sessions`, Codex `/tmp/codex-home` + `--ak config`). Don't add plugin-specific switches; API keys for plugin-bundled `api_key` servers are detected from `plugins.json` and `environment/mcp/*.json` `api_key_env` names.
- **Agent-specific MCP config must never be written in `main`.** Harbor renders `--mcp-config` for every agent, and plugin MCP configs live inside the staged plugin directory.
- **The proxy** strips client `Authorization` / `X-Goog-User-Project` / `X-Goog-Api-Key`, injects its own (honoring `user_project_env`, `force_project_arg_env`, and `timeout_seconds` when configured), refuses anything not allow-listed (403), and streams responses with chunked encoding.

## Testing

- **Use a disposable project** for every validation. Export `GOOGLE_ADC_JSON`, `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_REGION`, and `PODMAN_COMPOSE_WARNING_LOGS=false` when using Podman's shim. Validate shared-infrastructure changes with the default `GOOGLE_TASK_RUNNER_SA=auto` (and `GOOGLE_TASK_RUNNER_SA=none` when testing raw host ADC).
- **Oracle runs** of all examples: `uv run harbor run -p examples/<task> -e docker -a oracle -y --force-build`. Expect `reward = 1.0`.
- **Agent run** (Antigravity CLI over ADC): `export AGY_ADC_AUTH=true`, then `uv run harbor run -p examples/<task> -e docker -a antigravity-cli -m google/gemini-4-argon-medium -y`. Check that `/handoff/provision.log` says `aiplatform.googleapis.com` was enabled, `agent/trajectory.json` has model steps (no `PERMISSION_DENIED`), and `grep -rl '\[REDACTED\]' jobs/<job>` doesn't hit JSON booleans.
- **After each run,** confirm nothing is left: `gcloud run services list`, `gcloud artifacts repositories list`, `gcloud iam service-accounts list`, `gcloud secrets list`, `gcloud storage buckets list`, filtered by the task's resource prefixes.
- **Shutdown safety net:** force a failure after provisioning (for example, leave `PODMAN_COMPOSE_WARNING_LOGS` unset so the agent install fails). Then confirm the `cleanup` service deleted everything.
- **MCP:**
  - Run a task with `GOOGLE_MCP_SERVERS` plus `--mcp-config`.
  - Check `agent/trajectory.json` for successful `mcp__google_developer_knowledge__*` calls.
  - Check that `grep -rl 'ya29\.' jobs/<job>` finds nothing.
- **Concurrency:** use one project per concurrent trial, and start each `harbor run` as its own process. Never background several of them inside one shell that then exits; that kills the trials and leaves resources behind.
- **Recovering leftovers:** stop the containers so `cleanup` runs. Otherwise, use the `metadata` container's `/handoff/tfstate`, or `terraform import` + `destroy`. Imported Cloud Run services carry `deletion_protection = true`; delete those with `gcloud`.

## Git

Don't run destructive git commands (commit, reset, checkout, push, rebase). Leave version control to the maintainer.
