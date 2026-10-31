# Google remote MCP servers (`google-mcp-proxy`)

Give the agent Google's remote MCP servers (Developer Knowledge, Cloud Run, Cloud Logging, BigQuery, …) **without giving it any credential**, and keep the task runnable with or without them.

## TL;DR: turning it on and off

```bash
# ON (both are required):
export GOOGLE_MCP_SERVERS=google-developer-knowledge            # comma-separated <name>s
export AGY_ADC_AUTH=true                                         # the agent (see running-with-harbor.md)
uv run harbor run -p <task> -e docker -a antigravity-cli -m google/gemini-4-argon-medium \
  --mcp-config <task>/environment/mcp/google-developer-knowledge.json   # repeat per server

# OFF: omit both. Agents get no MCP servers and the proxy refuses everything.
```

Several servers: `export GOOGLE_MCP_SERVERS=google-developer-knowledge,cloud-run`, and pass `--mcp-config` once per file.

## Why it is built this way

Three constraints shape the design:
1. **Harbor's MCP config has no headers.** `MCPServerConfig` has only `name`, `transport`, `url`, `command`, `args`. Google remote MCP servers need `Authorization: Bearer <OAuth token>` (and usually `X-Goog-User-Project`), so they can't be declared directly.
2. **Credentials must not reach the agent.** Writing a token or API key into the agent's config would let the agent read it, use it outside MCP, or copy it out.
3. **No agent-specific code.** Harbor already writes the native MCP config for every installed agent (Antigravity CLI, Codex, Claude Code, OpenCode, …) from `--mcp-config` or `[[environment.mcp_servers]]`. The task shouldn't hand-write agent-specific MCP config files.

So the agent talks to a credential-less HTTP URL, and a sidecar adds the credentials. This follows windtunnel's `McpAuthProxy`: the real server URL is configured first, then rewritten to the proxy.

```
agent ──http (no credentials)──▶ google-mcp-proxy:9099/<host>/<path> ──https + Bearer + X-Goog-User-Project──▶ https://<host>/<path>
```

## The `environment/mcp/<name>.json` files: one file, two readers

Each server has one static file, which is a valid Harbor `--mcp-config` file **and** the proxy's registry entry:

```json
{
  "mcpServers": {
    "google-developer-knowledge": {
      "type": "http",
      "url": "http://google-mcp-proxy:9099/developerknowledge.googleapis.com/mcp",

      "display_name": "Developer Knowledge",
      "httpUrl": "https://developerknowledge.googleapis.com/mcp",
      "authProviderType": "api_key",
      "credentials": "api_key",
      "api_key_env": "DEVELOPERKNOWLEDGE_API_KEY",
      "required_apis": [
        "apikeys.googleapis.com",
        "developerknowledge.googleapis.com"
      ],
      "required_roles": []
    }
  }
}
```

| Field | Read by | Meaning |
|---|---|---|
| `type`, `url` | **Harbor** | Transport (`http` becomes `streamable-http`) and the **proxied** URL the agent connects to |
| `httpUrl` | proxy | The **real** server URL; must be `https://*.googleapis.com/...` |
| `authProviderType` | (documentation) | `google_credentials` (OAuth 2.0) or `api_key` |
| `credentials` | proxy & Stage 1 | Whose credential to use: `agent` (default), `api_key`, or `adc` (see below) |
| `api_key_env` | Stage 1 & proxy | For `credentials: "api_key"`, the environment variable name exported in `main` (e.g. `DEVELOPERKNOWLEDGE_API_KEY` or `GOOGLE_API_KEY`) holding a trial-scoped API key restricted to `required_apis` |
| `required_apis` | Stage 1 | APIs the provision entrypoint enables (with admin credentials) |
| `required_roles` | (documentation) | Roles the identity needs. For `agent` servers, add them to `AGENT_AVAILABLE_ROLES` |

The tricks that make this work:
- **Harbor drops extra fields.** In `load_mcp_servers` (`harbor/cli/utils.py`), only `name`, `type`/`transport`, `url`, `command` and `args` are kept; anything else is discarded with a debug log. The proxy and provisioning fields ride along in the same file without affecting the agent.
- **The file name is the server name.** `GOOGLE_MCP_SERVERS=<name>` looks up `/etc/google-cloud-task/mcp/<name>.json`, and the entry must be `mcpServers.<name>`.
- **The two URLs must match.** `url` must be exactly `http://google-mcp-proxy:9099/` + `httpUrl` without `https://`. The proxy checks this at startup and ignores (with a warning) a server whose `url` doesn't match.
- **Two copies of the same file.** On the host, you pass `<task>/environment/mcp/<name>.json` to `--mcp-config`. Inside the image, the proxy and provisioning read the copy at `/etc/google-cloud-task/mcp/` (`COPY mcp/` in the Dockerfile). Both come from the same source file.

## Why two switches (`GOOGLE_MCP_SERVERS` *and* `--mcp-config`)

- **`--mcp-config` is the agent switch.** Harbor writes the server into the agent's config. Harbor does **not** tell the task containers which `--mcp-config` files were passed.
- **`GOOGLE_MCP_SERVERS` is the environment switch.** It reaches the containers through Compose interpolation and `task.toml`'s `GOOGLE_MCP_SERVERS = "${GOOGLE_MCP_SERVERS:-}"`, and drives two things:
  - **Stage 1** enables each listed server's `required_apis` (and provisions restricted API keys for `credentials: "api_key"` servers).
  - **The proxy** forwards only to listed servers. The `mcp/*.json` files are baked into every image, `main` included, so an agent could find the proxy address. Without this gate, an agent in a "no MCP" run could still use it, which would ruin with/without comparisons.

If only `--mcp-config` is given, the agent sees the server but the proxy returns 403. If only the variable is given, the APIs get enabled (and any `api_key_env` is exported) but the agent has no MCP server configured.

## Three authentication classes for MCP servers

1. **Public / principal-less Google MCP servers (`credentials: "api_key"`, e.g. `google-developer-knowledge`):**
   - These servers expose public catalog/documentation data and do not require an IAM principal, or they reject downscoped STS Credential Access Boundary tokens.
   - When enabled (either via `GOOGLE_MCP_SERVERS=google-developer-knowledge`, or because a staged plugin or task skill references its `api_key_env`, e.g. a plugin MCP config with `${DEVELOPERKNOWLEDGE_API_KEY}`), Stage 1 creates a trial-scoped Google Cloud API key restricted exclusively to the server's `required_apis` (`--api-target=service=developerknowledge.googleapis.com`), exports it under `api_key_env` (`DEVELOPERKNOWLEDGE_API_KEY`) in `agent_env.sh`, and records its resource name in `/handoff/api_keys.txt`.
   - This lets the agent reach the server both through `google-mcp-proxy` (`--mcp-config`, where the proxy injects `X-Goog-Api-Key` and omits `X-Goog-User-Project` so Google's API gateway does not check `serviceusage.services.use` against an absent OAuth Bearer token) **and** directly by its original domain name (`https://developerknowledge.googleapis.com/...` via skills such as `retrieving-developer-knowledge`) without ever exposing an unrestricted token.
   - Stage 3.3 and the `cleanup` safety-net service automatically delete all keys in `/handoff/api_keys.txt` when the trial ends.

2. **Google Cloud resource MCP servers (`credentials: "agent"`, e.g. `bigquery`, `cloud-run`, `storage`, `compute`, `gke`, `cloud-sql`, `alloydb`, `logging`, `monitoring`, `network-management`, `cloud-assist`):**
   - These servers require IAM authorization (`Authorization: Bearer <access-token>` + `X-Goog-User-Project`) and **reject API keys**.
   - Both `google-mcp-proxy` and direct `curl` calls in `main` use the agent's **own downscoped OAuth 2.0 access token** from the metadata sidecar (`gcloud auth print-access-token`), so MCP calls can never exceed `AGENT_AVAILABLE_ROLES`.
   - When enabling one of these servers for a task, include its `required_roles` (`inRole:roles/mcp.toolUser`, `inRole:roles/serviceusage.serviceUsageConsumer`, plus the product role) in the task's `AGENT_AVAILABLE_ROLES`.

3. **Custom MCP servers deployed on Cloud Run:**
   - Custom MCP servers running on authenticated Cloud Run services require an **OIDC identity token** (`Authorization: Bearer $(gcloud auth print-identity-token --audiences=https://<service-url>)`) and `roles/run.invoker`.
   - Set `IDENTITY_ENDPOINT_ENABLED = "true"` in `[environment.env]` (and `[verifier.env]` if verified in Stage 3) so the metadata server enables `/computeMetadata/v1/instance/service-accounts/default/identity`.

## Combining MCP servers with plugins and skills

Tasks can run in any combination of plugins, skills and MCP servers (see [`running-sxs-experiments.md`](./running-sxs-experiments.md) for running side-by-side permutation experiments):

- **Neither (baseline):** leave `HARBOR_PLUGINS_DIR` and `GOOGLE_MCP_SERVERS` unset, and omit `--mcp-config` and `--skill`.
- **Plugins only (`HARBOR_PLUGINS_DIR`):** point it at a host folder with one or more plugins (for example a local fork of `google-cloud-developer`). Stage 1 stages them as `/agent_handoff/plugins`, creates restricted keys for any `api_key_env` the plugins reference (such as `DEVELOPERKNOWLEDGE_API_KEY` for a plugin's own Developer Knowledge MCP server), and `main` installs them for agy, Claude Code and Codex. Plugins can also be bundled in a task under `provision/plugins/`; standalone skills under `provision/skills/` or with Harbor's `--skill <path-or-url>`.
- **MCP only:** set `GOOGLE_MCP_SERVERS=google-developer-knowledge` and pass `--mcp-config <task>/environment/mcp/google-developer-knowledge.json` (`cloud_build_runner.py` derives `GOOGLE_MCP_SERVERS` from `--mcp-config`).
- **Plugins + MCP:** both of the above. A plugin's own MCP server and a `--mcp-config` server can coexist under different names.
- **Per-run extra instructions (`HARBOR_MORE_INSTRUCTIONS`):**
  ```bash
  export HARBOR_MORE_INSTRUCTIONS="Always use the retrieving-developer-knowledge skill and Developer Knowledge MCP server."
  ```
  Every task's `instruction.md` instructs the agent to read `$HARBOR_MORE_INSTRUCTIONS` (which is also appended to `/workspace/resources.txt`).

## Adding a server

1. Create `environment/mcp/<name>.json` in the template, using the structure above. Set `url` from `httpUrl` with the exact proxy prefix, and set `credentials: "agent"` (for IAM-authorized Google Cloud MCP servers) or `credentials: "api_key"` with `api_key_env` (for API-key-authenticated public servers).
2. Sync the template's `environment/` to every task (`scripts/check-shared-infra.sh` must pass).
3. For `agent` servers, add the `required_roles` (`inRole:roles/mcp.toolUser`, `inRole:roles/serviceusage.serviceUsageConsumer`, and the product role) to the task's `AGENT_AVAILABLE_ROLES`.
4. Verify with a run that uses the server: check `agent/trajectory.json` for MCP tool calls, and confirm the trial files contain no `ya29.` strings.

## Calling Developer Knowledge MCP directly from the host

When authoring a task or oracle solution on your host machine (outside the trial containers), `https://developerknowledge.googleapis.com/mcp` accepts either:

- **An API key** restricted to `developerknowledge.googleapis.com`, passed as `X-Goog-Api-Key: ${DEVELOPERKNOWLEDGE_API_KEY}`.
- **Application Default Credentials (`gcloud auth application-default print-access-token`)**, passed as `Authorization: Bearer <token>` together with `X-Goog-User-Project: ${GOOGLE_CLOUD_PROJECT}`. Note that a standard user token from `gcloud auth print-access-token` may succeed on `tools/list` but fail with `UNAUTHENTICATED` on `tools/call` (`search_documents` / `get_documents`); always use an ADC token or a restricted API key.
