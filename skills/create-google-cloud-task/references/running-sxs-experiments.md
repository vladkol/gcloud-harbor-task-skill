# Running side-by-side (SxS) experiments

How to run controlled, repeatable side-by-side (SxS) evaluations of AI agents across permutations of **skills**, **Google remote MCP servers**, **plugins**, **extra instructions**, and **custom agent binaries**, both locally (`-e docker` / `-e podman`) and at scale in Google Cloud Build (`scripts/cloud_build_runner.py`).

## 1. Dimensions of an SxS experiment

Every task created from `template/` keeps capabilities decoupled from the task definition so the exact same task directory can be evaluated under different configurations without modifying task files:

| Dimension | Local (`harbor run`) | Cloud Build (`cloud_build_runner.py`) | Recorded in `/handoff/run_context.json`? |
|---|---|---|---|
| **Baseline (bare harness + model)** | Omit `--skill`, `--mcp-config`, `HARBOR_PLUGINS_DIR`, `HARBOR_MORE_INSTRUCTIONS` | Omit `--skill`, `--plugin`, `--mcp-config`, `HARBOR_MORE_INSTRUCTIONS` | Yes |
| **Standalone skills** | `--skill <dir-or-git-url>` (repeatable) | `--skill <dir-or-git-url>` (repeatable; local dirs auto-staged) | Yes (`harbor_command`) |
| **Google remote MCP servers** | `export GOOGLE_MCP_SERVERS=<names>` + `--mcp-config <task>/environment/mcp/<name>.json` | `--mcp-config <task>/environment/mcp/<name>.json` (`GOOGLE_MCP_SERVERS` is derived automatically) | Yes (`env.GOOGLE_MCP_SERVERS`, `harbor_command`) |
| **Agent plugins** (skills + MCP + rules + subagents) | `export HARBOR_PLUGINS_DIR=<host-dir>` | `--plugin <dir>` (repeatable; merged into `HARBOR_PLUGINS_DIR` per build) | Yes (`plugins`, `env.HARBOR_PLUGINS_DIR`) |
| **Extra agent instructions** | `export HARBOR_MORE_INSTRUCTIONS="..."` | `export HARBOR_MORE_INSTRUCTIONS="..."` | Yes (`env.HARBOR_MORE_INSTRUCTIONS`) |
| **Custom agent binary** | `--ak binary_path=/path/to/linux-amd64/agy` | `--ak binary_path=/path/to/linux-amd64/agy` (auto-staged into build archive) | Yes (`harbor_command`) |

## 2. Authentication defaults for `antigravity-cli` and `antigravity-sdk`

When running `antigravity-cli` or `antigravity-sdk` against Gemini platform (f.k.a. "Vertex AI") through the task's metadata sidecar:

1. If `GOOGLE_GENAI_USE_ENTERPRISE` is set, `AGY_ADC_AUTH` is set to that value; otherwise if `GOOGLE_GENAI_USE_VERTEXAI` is set, `AGY_ADC_AUTH` is set to `GOOGLE_GENAI_USE_VERTEXAI`.
2. If `AGY_ADC_AUTH` is unset and `GEMINI_API_KEY` is unset or empty, `AGY_ADC_AUTH` defaults to `"true"`.
3. If neither `GOOGLE_GENAI_USE_ENTERPRISE` nor `GOOGLE_GENAI_USE_VERTEXAI` was set, `GOOGLE_GENAI_USE_ENTERPRISE` is set to the effective `AGY_ADC_AUTH` value.

`cloud_build_runner.py` applies these rules automatically on the host before invoking `harbor run` (and also accepts `-m vertex_ai/<model>` or `-m gemini/<model>` to select Gemini platform vs. Gemini API per build), and `environment/docker-compose.yaml` + `google-cloud-provision-entrypoint.sh` apply the same precedence inside the containers (`AGENT_GEMINI_PLATFORM_INFERENCE` follows `GOOGLE_GENAI_USE_ENTERPRISE` -> `GOOGLE_GENAI_USE_VERTEXAI` -> `AGY_ADC_AUTH`). When running `harbor run` directly on your workstation without `GEMINI_API_KEY`, export `AGY_ADC_AUTH=true` in the shell so Harbor's host-side harness enables ADC mode.

The verifier's LLM judge (`tests/resources/judge.py`) always runs with `AGY_ADC_AUTH=true` and `GOOGLE_GENAI_USE_ENTERPRISE=true` using `JUDGE_MODEL` (default `gemini-4-argon`) and `JUDGE_THINKING_LEVEL` (default `low`).

### Default model and reasoning effort

- **Agents (`-a antigravity-cli`):** use `-m gemini-4-argon-medium` (medium reasoning effort; in ADC mode `agy` encodes reasoning effort in the model slug `gemini-4-argon-{low,medium,high}`, and Harbor's `antigravity-cli` harness only accepts `--ak reasoning_effort=medium` when `"flash"` is in the model name).
- **Agents (`-a antigravity-sdk`):** use `-m gemini-4-argon --ak reasoning_effort=medium`.
- **Verifier Judge:** defaults to `JUDGE_MODEL=gemini-4-argon` and `JUDGE_THINKING_LEVEL=low`.

## 3. Passing a custom agent binary (`--ak binary_path=...`)

Harbor's `antigravity-cli` harness accepts `--ak binary_path=<path-to-linux-binary>`. When provided, Harbor uploads that binary into the `main` container at `/usr/local/bin/agy` instead of downloading the release archive.

- **Architecture:** the binary must match the container architecture (`linux/amd64` when `DOCKER_DEFAULT_PLATFORM=linux/amd64`).
- **Local Docker/Podman:**
  ```bash
  uv run harbor run -p examples/cloud-run-troubleshoot -e docker \
    -a antigravity-cli -m gemini-4-argon-medium \
    --ak binary_path=.local/agy-custom/agy -y
  ```
- **Google Cloud Build:** `scripts/cloud_build_runner.py` automatically force-includes the local file referenced by `--ak binary_path=...` in the staging tarball (even if it sits inside a gitignored directory like `.local/`) and rewrites the path for the Cloud Build worker.

## 4. Example setup: evaluating a local plugin fork

Suppose you have cloned or forked the public [`google-cloud-developer` plugin](https://github.com/google/skills/tree/main/plugins/cloud/google-cloud-developer) into `.local/google-cloud-developer-fork/` (and optionally a second domain plugin into `.local/cloud-run-helper/`) to test how edits to its skills, rules, or MCP configuration affect agent pass rate, turn count, and cost.

### Directory layout for local `HARBOR_PLUGINS_DIR`

`provision` discovers plugins inside `HARBOR_PLUGINS_DIR` at two depths:
- `HARBOR_PLUGINS_DIR` is itself a single plugin directory (contains `plugin.json`, `.claude-plugin/plugin.json`, or `.codex-plugin/plugin.json`), or
- `HARBOR_PLUGINS_DIR` is a parent directory / marketplace whose immediate subdirectories (or `plugins/<name>/` subdirectories) are plugins.

To test **multiple plugins together** in local `harbor run`, create a directory containing symlinks or copies of each plugin folder:

```bash
mkdir -p .local/plugin-bundles/both-plugins
cp -R .local/google-cloud-developer-fork .local/plugin-bundles/both-plugins/google-cloud-developer
cp -R .local/cloud-run-helper .local/plugin-bundles/both-plugins/cloud-run-helper
```

When using `scripts/cloud_build_runner.py`, simply pass `--plugin` multiple times (`--plugin .local/google-cloud-developer-fork --plugin .local/cloud-run-helper`); the runner merges them into a single `HARBOR_PLUGINS_DIR` automatically.

### Automatic API key provisioning for plugin MCP servers

If a staged plugin or skill references an `api_key_env` declared in `environment/mcp/*.json` (for example, `google-cloud-developer`'s MCP config references `${DEVELOPERKNOWLEDGE_API_KEY}`), Stage 1 automatically enables `developerknowledge.googleapis.com`, provisions a trial-scoped API key restricted to that API, exports `DEVELOPERKNOWLEDGE_API_KEY` in `main`, and deletes the key in Stage 3.3 and shutdown cleanup.

If you also want the **baseline (no-plugin)** trials to have access to the Developer Knowledge MCP server via Harbor's native `--mcp-config` (or if your plugin's skill falls back to `curl` with `$DEVELOPERKNOWLEDGE_API_KEY`), set `GOOGLE_MCP_SERVERS=google-developer-knowledge`.

## 5. Running a 4-way SxS matrix locally (`-e docker`)

Use one disposable Google Cloud project per concurrent trial, and run each `harbor run` as its own process:

```bash
export DOCKER_DEFAULT_PLATFORM=linux/amd64
export PODMAN_COMPOSE_WARNING_LOGS=false
export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
export GOOGLE_CLOUD_PROJECT=my-sandbox-project
export GOOGLE_CLOUD_REGION=us-central1
export AGY_ADC_AUTH=true
export GOOGLE_GENAI_USE_ENTERPRISE=true

./skills/create-google-cloud-task/scripts/materialize-examples.sh cloud-run-troubleshoot
TASK=examples/cloud-run-troubleshoot
MODEL=gemini-4-argon-medium
AGY_BIN=.local/agy-custom/agy

# 1. Baseline (no plugins, no skills, no MCP)
unset HARBOR_PLUGINS_DIR GOOGLE_MCP_SERVERS HARBOR_MORE_INSTRUCTIONS
uv run harbor run -p "$TASK" -e docker -n 1 \
  -a antigravity-cli -m "$MODEL" --ak "binary_path=$AGY_BIN" \
  --job-name sxs-baseline-r1 -y

# 2. Standalone skill + Developer Knowledge MCP (no plugin)
unset HARBOR_PLUGINS_DIR
export GOOGLE_MCP_SERVERS=google-developer-knowledge
export HARBOR_MORE_INSTRUCTIONS="Use the retrieving-developer-knowledge skill when looking up Google Cloud documentation."
uv run harbor run -p "$TASK" -e docker -n 1 \
  -a antigravity-cli -m "$MODEL" --ak "binary_path=$AGY_BIN" \
  --skill .local/google-cloud-developer-fork/skills/gcloud \
  --mcp-config "$TASK/environment/mcp/google-developer-knowledge.json" \
  --job-name sxs-skill-mcp-r1 -y

# 3. Single plugin (`google-cloud-developer` fork)
unset HARBOR_MORE_INSTRUCTIONS
export GOOGLE_MCP_SERVERS=google-developer-knowledge
export HARBOR_PLUGINS_DIR="$PWD/.local/google-cloud-developer-fork"
uv run harbor run -p "$TASK" -e docker -n 1 \
  -a antigravity-cli -m "$MODEL" --ak "binary_path=$AGY_BIN" \
  --job-name sxs-gcd-plugin-r1 -y

# 4. Multiple plugins (`google-cloud-developer` fork + `cloud-run-helper`)
export GOOGLE_MCP_SERVERS=google-developer-knowledge
export HARBOR_PLUGINS_DIR="$PWD/.local/plugin-bundles/both-plugins"
uv run harbor run -p "$TASK" -e docker -n 1 \
  -a antigravity-cli -m "$MODEL" --ak "binary_path=$AGY_BIN" \
  --job-name sxs-both-plugins-r1 -y
```

## 6. Running a multi-trial SxS matrix in Google Cloud Build

`scripts/cloud_build_runner.py` runs `-n <N>` trials across a pool of `--sandbox-project` projects, rotating projects as trials complete and assembling all trials into `jobs/<job-name>/`:

```bash
WORKER=my-worker-project
REGION=us-central1
TASK=examples/cloud-run-troubleshoot
AGY_BIN=.local/agy-custom/agy

# 1. Baseline (3 trials across 3 sandbox projects)
uv run python skills/create-google-cloud-task/scripts/cloud_build_runner.py \
  --project "$WORKER" --region "$REGION" \
  --sandbox-project my-sandbox-1 \
  --sandbox-project my-sandbox-2 \
  --sandbox-project my-sandbox-3 \
  -p "$TASK" -n 3 --job-name sxs-baseline -y \
  -a antigravity-cli -m gemini-4-argon-medium \
  --ak "binary_path=$AGY_BIN"

# 2. Single plugin (`google-cloud-developer` fork, 3 trials)
uv run python skills/create-google-cloud-task/scripts/cloud_build_runner.py \
  --project "$WORKER" --region "$REGION" \
  --sandbox-project my-sandbox-1 \
  --sandbox-project my-sandbox-2 \
  --sandbox-project my-sandbox-3 \
  -p "$TASK" -n 3 --job-name sxs-gcd-plugin \
  --plugin .local/google-cloud-developer-fork -y \
  -a antigravity-cli -m gemini-4-argon-medium \
  --ak "binary_path=$AGY_BIN"

# 3. Multiple plugins + MCP config (3 trials)
uv run python skills/create-google-cloud-task/scripts/cloud_build_runner.py \
  --project "$WORKER" --region "$REGION" \
  --sandbox-project my-sandbox-1 \
  --sandbox-project my-sandbox-2 \
  --sandbox-project my-sandbox-3 \
  -p "$TASK" -n 3 --job-name sxs-both-plugins \
  --plugin .local/google-cloud-developer-fork \
  --plugin .local/cloud-run-helper \
  --mcp-config "$TASK/environment/mcp/google-developer-knowledge.json" -y \
  -a antigravity-cli -m gemini-4-argon-medium \
  --ak "binary_path=$AGY_BIN"
```

## 7. Auditing trial provenance and metrics

Every trial records its inputs and results in standard files under `jobs/<job-name>/<task>__<trial-id>/`:

- **`verifier/run_context.json`** (and `artifacts/handoff/run_context.json`): exact `harbor run` command, non-secret environment variables (`AGY_ADC_AUTH`, `GOOGLE_GENAI_USE_ENTERPRISE`, `GOOGLE_GENAI_USE_VERTEXAI`, `GOOGLE_MCP_SERVERS`, `HARBOR_PLUGINS_DIR`, `HARBOR_MORE_INSTRUCTIONS`), plugin list, and target `sandbox_project`.
- **`result.json`**:
  - `verifier_result.rewards`: `reward`, `deterministic_score`, and `judge_score`.
  - `agent_result.n_input_tokens`, `n_output_tokens`, `n_cache_tokens`, and `cost_usd`.
- **`agent/trajectory.json`**: ATIF trajectory with every model step (`source == "agent"` gives the turn count), tool call (`view_file` on skill `SKILL.md` files, `run_command` for `gcloud`, MCP tool calls), and step-level token usage.
- **`verifier/trajectory_analysis.md`** and **`verifier/judge_report.json`**: the LLM judge's qualitative breakdown and per-criterion scores.
