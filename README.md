# Google Cloud tasks for Harbor

A skill and a template for building [Harbor](https://github.com/harbor-framework/harbor) evaluation tasks that run AI agents against a **real Google Cloud project**, safely:

- The agent never sees raw credentials. A metadata-server sidecar hands out tokens **downscoped** to the roles you choose.
- A separate **provisioning stage** builds (or breaks) cloud resources before the agent starts.
- A separate **verifier** runs deterministic `gcloud` checks plus an LLM judge (Antigravity SDK on Gemini platform (f.k.a. "Vertex AI"), `gemini-4-argon`, low thinking). It writes Harbor-native rewards and a trajectory analysis.
- **Everything is cleaned up**: by the verifier, or by a shutdown safety net if the trial dies early.
- Optional **Google remote MCP servers** (Developer Knowledge, Cloud Run, Logging, …) go through a credential-injecting proxy, so they can be switched on or off per run.

[WARNING] This is not an officially supported Google product or skill. This project is not eligible for the [Google Open Source Software Vulnerability Rewards Program](https://bughunters.google.com/open-source-security).



## Repository layout

```
skills/create-google-cloud-task/     # the agent skill
├── SKILL.md                         #   entry point (workflow, checklist)
├── references/                      #   architecture, Google MCP, running with Harbor, SxS experiments
├── scripts/
│   ├── cloud_build_runner.py        #   remote Cloud Build execution + multi-trial pool
│   ├── materialize-examples.sh      #   materialize complete runnable tasks from template/ + examples/<task>/
│   └── tests/                       #   host-side unit & integration tests (uv run pytest)
├── template/                        #   copy this to start a new task (shared infrastructure + skeleton)
└── examples/                        #   task-specific overlays (only files changed or added over template/)
    ├── bq-ai-support-tickets/       #     BigQuery AI: per-product issue rollup with Gemini (AI.AGG), NULL/window traps
    ├── bq-partner-rls-leak/         #     BigQuery: multi-stage SQLi & RLS cover-up forensics + remediation
    ├── bq-partner-rls-leak-v2/      #     BigQuery: incident forensics with compliance window constraint
    ├── cloud-run-deploy-hermes-ssh/ #     open-ended: agent picks the workload (Cloud Run instance), SSH-only, Gemini
    ├── cloud-run-troubleshoot/      #     complex: Terraform, packaged Python app, multiple obstacles
    ├── gcs-bucket/                  #     simple: gcloud provisioning + cleanup.sh
    ├── gke-dynamic-secret-scaleout/ #     GKE: GCS config drift + node-pool scale-out causing 50% 500s
    ├── google-cloud-permissions-audit/ #  sandbox-boundary checks (metadata lockdown, identity tokens)
    └── sfdc-datalake-analytics/     #     Parquet data lake -> BigQuery + Knowledge Catalog + Conversational Analytics API
examples/                            # gitignored working directory populated by materialize-examples.sh
scripts/
├── check-shared-infra.sh            # overlays clean & shared files identical to template in materialized examples?
└── sync-example-overlays.sh         # maintainer reverse sync: examples/<task>/ -> skills/.../examples/<task>/
```

Use this skill alongside Harbor's own skills ([harbor-framework/skills](https://github.com/harbor-framework/skills/tree/main/skills)): `harbor-task-creator` for general task anatomy, and `harbor-cli` for running and inspecting jobs.

## Required environment variables

Every task created with this skill requires the following environment variables set in the shell that runs `harbor run`:

```bash
export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
export GOOGLE_CLOUD_PROJECT=my-sandbox-project
export GOOGLE_CLOUD_REGION=my-region
```

Optional environment variables:

```bash
# Required when running Antigravity CLI (`-a antigravity-cli`) locally with Gemini platform
# (`cloud_build_runner.py` sets AGY_ADC_AUTH=true and GOOGLE_GENAI_USE_ENTERPRISE=true automatically when GEMINI_API_KEY is unset)
export AGY_ADC_AUTH=true

# Required only if `docker` is Podman's CLI shim
export PODMAN_COMPOSE_WARNING_LOGS=false
```

`AGY_ADC_AUTH=true` (or `GOOGLE_GENAI_USE_ENTERPRISE=true`, falling back to `GOOGLE_GENAI_USE_VERTEXAI=true`) also turns on `AGENT_GEMINI_PLATFORM_INFERENCE`: Stage 1 enables `aiplatform.googleapis.com`, and the agent's token gets one extra permission, `aiplatform.endpoints.predict`. Export `AGY_ADC_AUTH` in the shell (never pass it with `--ae`; see [`running-with-harbor.md`](skills/create-google-cloud-task/references/running-with-harbor.md)). Set `AGENT_GEMINI_PLATFORM_INFERENCE` explicitly to override it.

## Quick start

Prerequisites: Harbor, a running Docker or Podman daemon with the Compose v2 plugin (`docker info && docker compose version`), Application Default Credentials (`gcloud auth application-default login` keeping the default `openid,userinfo.email,cloud-platform` scopes), and a disposable Google Cloud project.

```bash
# Materialize complete runnable example tasks into ./examples/ (or pass specific task names)
./skills/create-google-cloud-task/scripts/materialize-examples.sh

export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
export GOOGLE_CLOUD_PROJECT=my-sandbox-project
export GOOGLE_CLOUD_REGION=my-region

# Reference oracle solution (expect reward 1.0)
uv run harbor run -p examples/gcs-bucket -e docker -a oracle -y

# Antigravity CLI, authenticated with the agent's own downscoped token (ADC via the metadata sidecar)
export AGY_ADC_AUTH=true
uv run harbor run -p examples/cloud-run-troubleshoot -e docker \
  -a antigravity-cli -m gemini-4-argon-medium -y
```

Supported environments are Harbor's local Compose environments (`-e docker` and `-e podman`) and Docker in Google Cloud Build ([`scripts/cloud_build_runner.py`](skills/create-google-cloud-task/scripts/cloud_build_runner.py)). See [`running-with-harbor.md`](skills/create-google-cloud-task/references/running-with-harbor.md).

## Creating a task

Follow [`SKILL.md`](skills/create-google-cloud-task/SKILL.md), or let your coding agent do it with the skill installed. In short: copy `template/`, then edit only `task.toml`, `instruction.md`, `provision/`, `tests/verify.sh` (and optionally `tests/rubric.md`), and `solution/solve.sh`. Never edit `environment/`, `tests/docker-compose.yaml`, or `tests/resources/`.

## Agent plugins, skills & Google remote MCP servers

Plugins, skills and Google remote MCP servers are off by default and can be chosen per run (see [`running-sxs-experiments.md`](skills/create-google-cloud-task/references/running-sxs-experiments.md) for running side-by-side permutation experiments):

```bash
# Agent plugins (agy, Claude Code and Codex layouts): one host folder with one or more plugins.
export HARBOR_PLUGINS_DIR=/path/to/plugins-folder

# Skills: Harbor's own flag (repeatable, local folder or git source): harbor run ... --skill <path-or-url>

# Enable Google remote MCP servers (both GOOGLE_MCP_SERVERS and --mcp-config):
export GOOGLE_MCP_SERVERS=google-developer-knowledge          # comma-separated server names

# Optional: pass extra per-run instructions to the agent:
export HARBOR_MORE_INSTRUCTIONS="Always use the retrieving-developer-knowledge skill."

uv run harbor run -p examples/cloud-run-troubleshoot -e docker \
  -a antigravity-cli -m gemini-4-argon-medium -y \
  --mcp-config examples/cloud-run-troubleshoot/environment/mcp/google-developer-knowledge.json   # one per server
```

How it works, briefly (details in [`google-mcp.md`](skills/create-google-cloud-task/references/google-mcp.md)):

- **One file per server, `environment/mcp/<name>.json`, read by two different consumers.**
  - **Harbor** reads `type` + `url` from it. The `url` is the proxied address `http://google-mcp-proxy:9099/<host>/<path>`. Harbor writes the native MCP config for whichever agent you run (Antigravity CLI, Codex, Claude Code, OpenCode, …).
  - Harbor **silently drops all other fields**, so the same file also carries what the **proxy** and **provisioning** need: `httpUrl` (the real `https://<host>/<path>`), `credentials`, `api_key_env`, `required_apis`, `required_roles`. They read the copy baked into the image at `/etc/google-cloud-task/mcp/`.
  - The proxy only accepts a server whose `url` is exactly the proxied form of its `httpUrl`.
- **Three authentication classes for MCP servers:**
  - `credentials: "api_key"` (e.g. `google-developer-knowledge`): Stage 1 provisions a trial-scoped API key restricted exclusively to the server's API (`developerknowledge.googleapis.com`) and exports its standard variable (`DEVELOPERKNOWLEDGE_API_KEY`) in `main` (deleted automatically in Stage 3.3 and shutdown cleanup). This allows both `google-mcp-proxy` and direct domain calls (such as `retrieving-developer-knowledge`'s REST fallback) to work without ever giving `main` an unrestricted token.
  - `credentials: "agent"` (default; e.g. `bigquery`, `cloud-run`, `storage`, `logging`, …): requires IAM OAuth 2.0 access tokens (`Authorization: Bearer <token>` + `X-Goog-User-Project`) and rejects API keys. Uses the agent's own downscoped token, so MCP can never exceed `AGENT_AVAILABLE_ROLES`.
  - Custom MCP servers on Cloud Run: require OIDC identity tokens (`gcloud auth print-identity-token`, enabled via `IDENTITY_ENDPOINT_ENABLED = "true"`).
- **Skills & plugins:** `task.toml` sets `skills_dir = "/etc/google-cloud-task/skills"`. Tasks can bundle skills (`provision/skills/`) and plugins (`provision/plugins/`); per run, pass skills with Harbor's `--skill <path-or-url>` and plugins with `HARBOR_PLUGINS_DIR=<folder>` (`cloud_build_runner.py --plugin <dir>`, repeatable). Plugins are installed for agy, Claude Code and Codex by writing each CLI's installed-plugin files (see `references/architecture.md`).
- **Why two switches for MCP:** Harbor doesn't tell the containers which `--mcp-config` files you passed. `GOOGLE_MCP_SERVERS` tells provisioning which APIs/keys to enable, and tells the proxy what to allow.

## Maintaining this repository

Two scripts move example tasks in opposite directions between the skill's overlays and local runnable tasks:
- **Forward (`materialize-examples.sh` — for users & agents):** `./skills/create-google-cloud-task/scripts/materialize-examples.sh` combines `template/` + `skills/create-google-cloud-task/examples/<task>/` into complete runnable Harbor tasks under `examples/<task>/` (gitignored except `examples/README.md`).
- **Reverse (`sync-example-overlays.sh` — for maintainers):** after editing or adding a task in `examples/<task>/`, run `./scripts/sync-example-overlays.sh` to extract only changed and added task-specific files back into `skills/create-google-cloud-task/examples/<task>/`, and `./scripts/sync-example-overlays.sh --check` to verify overlays are clean and round-trip.
- **Shared infrastructure (`template/`):** single source of truth. After changing it, re-materialize local examples with `./skills/create-google-cloud-task/scripts/materialize-examples.sh` and verify `./scripts/check-shared-infra.sh` passes.
- Validate changes with oracle runs of every example in a disposable project, and confirm nothing is left behind.

See [`AGENTS.md`](AGENTS.md) for the full contributor rules.

## License

Apache-2.0, see [`LICENSE`](LICENSE).
