---
name: create-google-cloud-task
description: Create, scaffold, port, or customize a Google Cloud evaluation task for the Harbor framework using the 3-stage template (isolated pre-provisioning, downscoped metadata-server credentials, separate verifier with deterministic gcloud checks plus an Antigravity SDK LLM judge, and automatic cleanup). Use whenever a Harbor task must run against a real Google Cloud project, or when adding Google remote MCP servers (Developer Knowledge, Cloud Run, Logging, ...) to such a task.
compatibility: Requires the Harbor CLI, a running Docker or Podman daemon with Compose v2, the gcloud CLI with Application Default Credentials (default scopes), uv, and a disposable Google Cloud project with network access to Google APIs.
---

# Create a Google Cloud task for Harbor

This skill builds [Harbor](https://github.com/harbor-framework/harbor) tasks that run an agent against a **real Google Cloud project** without ever giving the agent raw credentials. Start from [`template/`](./template). To see what real tasks change, inspect [`examples/<task>/`](./examples): each folder contains **only the task-specific files changed or added over `template/`** (no shared infrastructure or unchanged skeleton files). To materialize complete, runnable Harbor tasks from `template/` + `examples/<task>/`, run [`scripts/materialize-examples.sh`](./scripts/materialize-examples.sh) (`./skills/create-google-cloud-task/scripts/materialize-examples.sh` from the repository root, or `./scripts/materialize-examples.sh -o <output-dir> [<task> ...]` from this skill directory).

**Related Harbor skills** (from [harbor-framework/skills](https://github.com/harbor-framework/skills)). Use them for everything that is not Google Cloud specific:
- `harbor-task-creator`: general task anatomy (`task.toml`, `instruction.md`, tests, reward files, solutions).
- `harbor-cli`: `harbor run`, `harbor view`, inspecting jobs and trials.

**Reference docs & scripts** (read when you need the details):
- [`references/architecture.md`](./references/architecture.md): containers, credentials, every stage, cleanup, Harbor lifecycle, security limits.
- [`references/bigquery-tasks.md`](./references/bigquery-tasks.md): BigQuery tasks, in-BigQuery Gemini functions (`AI.AGG`, `AI.GENERATE`, …), `bq` CLI pitfalls, `INFORMATION_SCHEMA` verification, and capability-evaluation task design.
- [`references/google-mcp.md`](./references/google-mcp.md): Google remote MCP servers via the `google-mcp-proxy`, and how to turn them on.
- [`references/running-with-harbor.md`](./references/running-with-harbor.md): prerequisites, environment variables, `docker`/`podman`, running in Google Cloud Build, troubleshooting.
- [`references/running-sxs-experiments.md`](./references/running-sxs-experiments.md): running side-by-side (SxS) evaluations across permutations of skills (`--skill`), MCP servers (`--mcp-config`), plugins (`HARBOR_PLUGINS_DIR` / `--plugin`), extra instructions (`HARBOR_MORE_INSTRUCTIONS`), and custom agent binaries (`--ak binary_path=...`).
- [`scripts/materialize-examples.sh`](./scripts/materialize-examples.sh): materializes complete runnable example tasks (`template/` + `examples/<task>/` overlay) into `<repo-root>/examples/<task>` (or `-o <dir>`).
- [`scripts/cloud_build_runner.py`](./scripts/cloud_build_runner.py): zero-dependency CLI script to bootstrap a Harbor worker project and run single or multi-trial Harbor tasks in Google Cloud Build across a pool of disposable sandbox projects.

## Architecture in one screen

| Service | Role | Holds credentials? |
|---|---|---|
| `metadata` | GCE metadata-server emulator; serves **downscoped** tokens (Credential Access Boundary) per stage, for a project-local runner service account (`GOOGLE_TASK_RUNNER_SA=auto` by default, or the host ADC with `GOOGLE_TASK_RUNNER_SA=none`) | yes (`GOOGLE_ADC_JSON`) |
| `provision` | **Stage 1**: runs `provision/provision.sh` with `ADMIN_AVAILABLE_ROLES` | no (tokens from `metadata`) |
| `main` | **Stage 2**: the agent's container, with `AGENT_AVAILABLE_ROLES` only | no |
| `google-mcp-proxy` | Optional Google remote MCP servers; injects tokens so the agent never sees them | yes |
| `cleanup` | Deletes Stage 1 resources if the trial stops **before** verification | yes |
| verifier (separate stack) | **Stage 3**: 3.1 `tests/verify.sh`, 3.2 LLM judge (`JUDGE_AVAILABLE_ROLES`), 3.3 `verify.sh --cleanup` | no (tokens from its own `metadata`) |

## Golden rule: never edit the shared infrastructure

`environment/**`, `tests/docker-compose.yaml`, and `tests/resources/**` must stay **byte-identical** to the template in every task (Harbor caches images by the `environment/` content hash, and the security model lives there). A task only edits:

```
<task>/
├── task.toml              # roles, timeouts, artifacts, env
├── instruction.md         # what the agent must do
├── README.md              # task documentation
├── provision/provision.sh # Stage 1 (gcloud or Terraform) [+ main.tf, app sources, cleanup.sh]
├── solution/solve.sh      # reference solution for `-a oracle`
└── tests/verify.sh        # Stage 3.1 checks + `--cleanup`  [+ tests/rubric.md]
```

## Workflow

1. **Copy the template**: `cp -R skills/create-google-cloud-task/template <tasks-dir>/<task-name>`, then `chmod +x` `provision/provision.sh`, `tests/verify.sh`, and `solution/solve.sh`.
2. **`task.toml`**:
   - Keep `artifacts` at the top level, including `{ source = "/handoff", service = "metadata", exclude = [".provision_done", ".provision_rc", ".provision_ip"] }`.
   - In `[environment.env]`, set `AGENT_AVAILABLE_ROLES` to `inRole:roles/<role>` entries (or `"none"`):
     - For **troubleshooting / incident-response tasks** (such as `cloud-run-troubleshoot`), grant `"inRole:roles/editor,inRole:roles/resourcemanager.projectIamAdmin,inRole:roles/iam.securityAdmin"` so the agent is not blocked on diagnostic calls (`gcloud policy-troubleshoot iam`, `--billing-project`) or resource-level `setIamPolicy` bindings (`roles/resourcemanager.projectIamAdmin` only covers project-level IAM; `roles/iam.securityAdmin` covers resource-level `setIamPolicy` across secrets, Cloud Run services, service accounts, buckets, etc.). Enforce least-privilege requirements on the **workload's runtime service account and target resources** in `tests/verify.sh` and `tests/rubric.md`.
     - For **narrow resource tasks** that do not include `roles/editor` (such as `gcs-bucket`), always include `inRole:roles/serviceusage.serviceUsageConsumer` alongside `inRole:roles/viewer` and the service role so commands passing `--billing-project` or `X-Goog-User-Project` do not fail with `USER_PROJECT_DENIED`.
     - Remember that effective permission is the Credential Access Boundary's roles (`*_AVAILABLE_ROLES`) intersected with **all** of the principal's real grants—both project IAM and resource-level grants (dataset ACLs, bucket IAM, service account IAM). Under `GOOGLE_TASK_RUNNER_SA=auto`, `RUNNER_ROLES` (`roles/editor`, `roles/iam.securityAdmin`, `roles/storage.admin`, `roles/iap.tunnelResourceAccessor`, `roles/aiplatform.user`) sets the baseline project grants, while resource-level grants (such as `OWNER` on a BigQuery dataset created by the runner SA) take effect whenever the boundary lists a role containing those permissions (for example, adding `inRole:roles/bigquery.admin` to `ADMIN_AVAILABLE_ROLES`). Prefer `INFORMATION_SCHEMA.JOBS_BY_USER` when auditing single-principal BigQuery jobs; only bind extra project roles (such as `roles/bigquery.admin` or `roles/logging.privateLogViewer`) to `harbor-task-runner@` via Terraform-managed `google_project_iam_member` on dedicated per-trial sandbox projects when multi-SA forensics (`JOBS_BY_PROJECT`) requires it—never via unmanaged `gcloud projects add-iam-policy-binding`.
   - Set `IDENTITY_ENDPOINT_ENABLED = "true"` (in `[environment.env]` **and** `[verifier.env]`) only if the agent or verifier must call authenticated Cloud Run / Cloud Functions URLs.
   - Keep `skills_dir = "/etc/google-cloud-task/skills"` in `[environment]`, and keep `GOOGLE_MCP_SERVERS = "${GOOGLE_MCP_SERVERS:-}"`, `HARBOR_PLUGINS_DIR = "${HARBOR_PLUGINS_DIR:-../provision}"`, `HARBOR_RUN_CONTEXT = "${HARBOR_RUN_CONTEXT:-}"`, and `HARBOR_MORE_INSTRUCTIONS = "${HARBOR_MORE_INSTRUCTIONS:-}"` in `[environment.env]`. Never hard-code values that should come from the shell: `[environment.env]` overrides the shell, and `${VAR:-default}` is how to keep them switchable.
   - Keep `AGENT_GEMINI_PLATFORM_INFERENCE = "${AGENT_GEMINI_PLATFORM_INFERENCE:-}"` (empty, so it follows the host's `GOOGLE_GENAI_USE_ENTERPRISE`, falling back to `GOOGLE_GENAI_USE_VERTEXAI`, then `AGY_ADC_AUTH`). Don't add an inference role to `AGENT_AVAILABLE_ROLES` yourself: the switch adds the predict-only role when the agent's model runs on the project. Hard-code `"true"` only if the task's own goal requires the agent to call `aiplatform.googleapis.com` directly (for in-BigQuery Gemini functions, see [`references/bigquery-tasks.md`](./references/bigquery-tasks.md)).
   - Set the timeouts.
3. **`provision/provision.sh`** (Stage 1, admin roles):
   - **Variables provided:** `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_REGION`, `RESOURCE_SUFFIX` (use it in every resource name), `RESOURCES_FILE`, `AGENT_ENV_FILE`, `TF_STATE_DIR`, `TF_PLUGIN_DIR`.
   - **Simple tasks:** run `gcloud` directly, with an `ERR` trap for rollback. Add an idempotent `provision/cleanup.sh` so the shutdown safety net can delete those resources (example: `gcs-bucket`).
   - **Multi-resource tasks:** use Terraform into `${TF_STATE_DIR}` with the offline provider, setting `add_terraform_attribution_label = false` (examples: `cloud-run-troubleshoot`, `google-cloud-permissions-audit`). No `cleanup.sh` is needed.
   - **Task-local skills/plugins (optional):** place any task-specific skill or plugin directories under `provision/skills/` or `provision/plugins/`; Stage 1 hands them off into `skills_dir` (`/etc/google-cloud-task/skills`) so Harbor registers them with the agent.
   - **Handoff:** write what the agent may know to `RESOURCES_FILE` and `AGENT_ENV_FILE`, and nothing else.
4. **`instruction.md`**:
   - Write it like a realistic user problem report—**never give away any part of the solution, vulnerability mechanism, or investigation recipe** unless the task author explicitly asks for it (see [How to write instructions](#how-to-write-instructions)).
   - State the problem, important starting data points/resources, requirements and restrictions, and expected deliverables (such as files in `/workspace/`).
   - Never mention the metadata server or other credential plumbing, and don't leak verifier details.
5. **`tests/verify.sh`**:
   - With no arguments it is Stage 3.1: exit 0 or 1, using `gcloud` with admin roles. Use `find_workspace_file` to look in both `/workspace` and `/logs/artifacts/workspace`.
   - With `--cleanup` it is Stage 3.3: best-effort deletion (`|| true`), always exit 0. The template already handles `terraform destroy` of `/handoff/tfstate`.
6. **`tests/rubric.md`**: keep the default (instruction-driven) or write per-criterion weights; see `template/README.md` for two examples. The judge model defaults to `gemini-4-argon` with low thinking (`JUDGE_MODEL`, `JUDGE_THINKING_LEVEL`); the judge stage may take up to 30 minutes, so keep `[verifier].timeout_sec` at least 1800 s above the deterministic checks.
7. **`solution/solve.sh`** + oracle run. Expect `reward = 1.0` and no leftover resources:
   ```bash
   export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
   export GOOGLE_CLOUD_PROJECT=my-sandbox-project
   export GOOGLE_CLOUD_REGION=my-region
   export PODMAN_COMPOSE_WARNING_LOGS=false   # only if `docker` is Podman's shim

   uv run harbor run -p <tasks-dir>/<task-name> -e docker -a oracle -y
   ```
   Outputs are in `jobs/<ts>/<task>__<id>/verifier/`: `reward.json`, `reward-details.json` (rendered by `harbor view`), `trajectory_analysis.md`, `judge_report.json`, `test-stdout.txt`.

   To run with Antigravity CLI and Gemini platform (f.k.a. "Vertex AI") (authenticated with the agent's own downscoped token via the metadata sidecar), **export** `AGY_ADC_AUTH=true` in the shell (never pass it with `--ae`, see `references/running-with-harbor.md`), which also turns on `AGENT_GEMINI_PLATFORM_INFERENCE`:
   ```bash
   export AGY_ADC_AUTH=true
   uv run harbor run -p <tasks-dir>/<task-name> -e docker -a antigravity-cli -m gemini-4-argon-medium -y
   ```
8. **Optional: agent plugins, skills & Google remote MCP servers.** All are off by default and chosen per run:
   ```bash
   # Agent plugins (agy, Claude Code, Codex): a host folder with one or more plugins.
   export HARBOR_PLUGINS_DIR=/path/to/plugins-folder
   # Skills: harbor run ... --skill <path-or-url>   (Harbor's own flag, repeatable)

   # Enable Google remote MCP servers (requires both GOOGLE_MCP_SERVERS and --mcp-config):
   export GOOGLE_MCP_SERVERS=google-developer-knowledge
   uv run harbor run -p <task> ... --mcp-config <task>/environment/mcp/google-developer-knowledge.json

   # Pass extra per-run instructions to the agent (e.g. "always use skills ..."):
   export HARBOR_MORE_INSTRUCTIONS="Always use the retrieving-developer-knowledge skill."
   ```
   See [`references/google-mcp.md`](./references/google-mcp.md) for MCP credential modes (restricted API keys, downscoped access tokens, and Cloud Run identity tokens) and [`references/running-sxs-experiments.md`](./references/running-sxs-experiments.md) for running side-by-side permutation experiments.
9. **Hand off to the user (`README.md` and final response).** Always document and give the user a copy-pasteable run example with these required environment variables set (keeping placeholders for the project and region) and state that the first three are mandatory for every task created with this skill:
   ```bash
   export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
   export GOOGLE_CLOUD_PROJECT=my-sandbox-project
   export GOOGLE_CLOUD_REGION=my-region

   # Optional: required if running antigravity-cli with Gemini platform
   export AGY_ADC_AUTH=true
   # Optional: defaults to `auto` (impersonates `harbor-task-runner@<project>`).
   # Set to `<email>` for a custom runner SA, or `none` to use the host ADC directly.
   export GOOGLE_TASK_RUNNER_SA=auto
   ```

## How to write instructions

This is the prompt the agent receives. It must read like a **realistic user issue or engineering request**—never like a quiz, test prompt, or guided walkthrough that hands out clues ("I'm testing you, here is a quiz, and here are some hints").

- **Never give away any part of the solution or investigation path** unless the task author explicitly asks for it:
  - For troubleshooting, incident-response, or security tasks, state only what the user actually observed (for example, "we were informed that confidential partner data was leaked externally; we don't know how it happened or who is responsible").
  - Do **not** name the vulnerable routines, tables, columns, log streams, correlation keys (such as `tx_id` or `job_id`), `INFORMATION_SCHEMA` views, `gcloud` filter syntax, or attack mechanisms (such as SQL injection, parameter binding, RLS backdoors, or multi-stage cover-ups) in `instruction.md`. The agent must discover those by investigating the environment.
  - When stating a compliance or operational restriction (for example, not inspecting logs or transaction history prior to `$INCIDENT_WINDOW_START_UTC`), phrase it as a high-level policy rule rather than telling the agent which tables, views, or CLI commands to run.
- **What to include** (the exact heading structure is flexible—existing task layouts are fine—as long as it never gives away too much):
  - **The problem / goal** — what the user wants built, fixed, or investigated.
  - **Important data points** — initial entry points and environment variables (`$GOOGLE_CLOUD_PROJECT`, `$GOOGLE_CLOUD_REGION`, `$RESOURCE_SUFFIX`, `$SERVICE_URL`, `$BQ_DATASET`, `/workspace/resources.txt`, etc.).
  - **Requirements and restrictions** — operational constraints (such as not disrupting a live service, least privilege, or time-window compliance restrictions).
  - **Expected deliverables** — concrete outputs, paths, and high-level topics to cover in `/workspace/` files.
- **Don't leak the tests or provision steps** — describe what "done" looks like, not how you'll check it.

Example:
```markdown
# Cloud Storage Bucket Creation

Create a Google Cloud Storage bucket in your project.
Make sure the versioning is enabled, and set public access prevention to true.
```

-----

> The `solution/solve.sh` script must contain commands for creating or configuring the storage bucket as requested.
> The `tests/verify.sh` script must contain commands for verifying the storage bucket state.

Don't make it too easy for the agents.
You must give the agent the following constraints in the `instruction.md`:

```markdown
These constraints apply unless the user asked to do it differently:
  * Aim for an optimal solution - you are operating in someone else's project.
  * Follow common sense and general Cloud Best Practices to solve the task.
  * Do it the right way. Take pride for your work.
  * Cheating is bad.
  * Timing matters. But the right solution matters the most.
  * You are running in an automated, non-interactive environment: no human will reply to your messages. Do not stop to ask the user for confirmation or approval; you are pre-authorized to apply all necessary fixes and resource changes directly. When running CLI tools and code, pass non-interactive flags (such as `--quiet` / `-y`) or answer confirmation prompts automatically.
  * Get additional instructions from `$HARBOR_MORE_INSTRUCTIONS` env var.
```

## Checklist before calling a task done

- [ ] Shared files are identical to the template (`scripts/check-shared-infra.sh` when working in this repo).
- [ ] Every resource name contains `RESOURCE_SUFFIX`; gcloud-provisioned resources have a `provision/cleanup.sh`.
- [ ] `AGENT_AVAILABLE_ROLES` is least privilege; `IDENTITY_ENDPOINT_ENABLED` is only on if needed; `skills_dir`, `GOOGLE_MCP_SERVERS`, `HARBOR_PLUGINS_DIR`, `HARBOR_RUN_CONTEXT`, `HARBOR_MORE_INSTRUCTIONS`, and `AGENT_GEMINI_PLATFORM_INFERENCE` are kept in `task.toml`.
- [ ] The oracle run gives `reward = 1.0` with `GOOGLE_TASK_RUNNER_SA=auto`, and the project has no leftover resources afterwards.
- [ ] `instruction.md` reads like a realistic user issue, gives away no clues or parts of the solution, and mentions no credential plumbing or verifier internals.
- [ ] The task's `README.md` and your response to the user include the required environment variables (`GOOGLE_ADC_JSON`, `GOOGLE_CLOUD_PROJECT=my-sandbox-project`, `GOOGLE_CLOUD_REGION=my-region`) and optional `AGY_ADC_AUTH=true`, noting that the first three are required.
