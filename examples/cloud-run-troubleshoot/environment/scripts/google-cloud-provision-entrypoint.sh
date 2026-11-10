#!/usr/bin/env bash
# Stage 1 (`provision` service) entrypoint.
# Validates mandatory GOOGLE_CLOUD_PROJECT / GOOGLE_CLOUD_REGION, prepares the standard
# environment, optionally provisions a Developer Knowledge API key, runs the task's
# `/provision/provision.sh`, and hands results off to `main` (/agent_handoff) and the
# verifier (/handoff).
set -uo pipefail

export HANDOFF_DIR="${HANDOFF_DIR:-/handoff}"
export AGENT_HANDOFF_DIR="${AGENT_HANDOFF_DIR:-/agent_handoff}"
export RESOURCES_FILE="${RESOURCES_FILE:-${HANDOFF_DIR}/resources.txt}"
export AGENT_ENV_FILE="${AGENT_ENV_FILE:-${HANDOFF_DIR}/agent_env.sh}"
export TF_STATE_DIR="${TF_STATE_DIR:-${HANDOFF_DIR}/tfstate}"
export TF_PLUGIN_DIR="${TF_PLUGIN_DIR:-/opt/terraform-plugins}"
export TF_DATA_DIR="${TF_DATA_DIR:-/tmp/tfdata}"
RESOURCE_SUFFIX="${RESOURCE_SUFFIX:-$(head -c 4 /dev/urandom | od -An -tx1 | tr -d ' \n')}"
export RESOURCE_SUFFIX

LOG="${LOG:-${HANDOFF_DIR}/provision.log}"
API_CREATE_ATTEMPTS="${PROVISION_API_CREATE_ATTEMPTS:-6}"
API_RETRY_DELAY_SEC="${PROVISION_API_RETRY_DELAY_SEC:-3}"
GEMINI_AUTO_KEY_DISPLAY_NAME="HARBOR_GEMINI_API_KEY_AUTO"

log() { echo "[provision] $*" | tee -a "${LOG}" >&2; }

is_disabled() {
  case "${1:-}" in
    none | NONE | disabled | DISABLED | false | FALSE | off | OFF) return 0 ;;
    *) return 1 ;;
  esac
}

# Cold-project `apikeys.googleapis.com` Service Usage cache frequently lags 5-25s right after
# `gcloud services enable apikeys.googleapis.com`. Retry boundedly and check `api-keys list`
# before re-creating so LRO poll timeouts never produce orphan keys. Never send gcloud output
# to ${LOG}: `api-keys create` echoes `keyString` in its operation response.
create_or_find_api_key() {
  local display_name="$1" reuse_first="$2"
  shift 2
  local target_flags=("$@")
  local attempt=1 delay op_json
  RESOLVED_API_KEY_NAME=""
  RESOLVED_API_KEY_STRING=""
  RESOLVED_API_KEY_REUSED="false"

  if [ "${reuse_first}" = "true" ]; then
    RESOLVED_API_KEY_NAME="$(gcloud services api-keys list --project="${PROJECT_ID}" \
      --filter="displayName=${display_name}" --sort-by=createTime \
      --format="value(name)" 2>/dev/null | head -n1 || true)"
    if [[ "${RESOLVED_API_KEY_NAME}" == projects/*/locations/*/keys/* ]]; then
      RESOLVED_API_KEY_REUSED="true"
      return 0
    fi
    RESOLVED_API_KEY_NAME=""
  fi

  while [ "${attempt}" -le "${API_CREATE_ATTEMPTS}" ]; do
    if [ "${attempt}" -gt 1 ]; then
      RESOLVED_API_KEY_NAME="$(gcloud services api-keys list --project="${PROJECT_ID}" \
        --filter="displayName=${display_name}" --sort-by=createTime \
        --format="value(name)" 2>/dev/null | head -n1 || true)"
      if [[ "${RESOLVED_API_KEY_NAME}" == projects/*/locations/*/keys/* ]]; then
        return 0
      fi
      RESOLVED_API_KEY_NAME=""
    fi

    op_json="$(gcloud services api-keys create \
      --project="${PROJECT_ID}" \
      --display-name="${display_name}" \
      "${target_flags[@]}" \
      --format=json 2>/dev/null || true)"
    RESOLVED_API_KEY_NAME="$(printf '%s' "${op_json}" | jq -r '.response.name // .name // empty' 2>/dev/null || true)"
    RESOLVED_API_KEY_STRING="$(printf '%s' "${op_json}" | jq -r '.response.keyString // .keyString // empty' 2>/dev/null || true)"
    unset op_json

    if [[ "${RESOLVED_API_KEY_NAME}" != projects/*/locations/*/keys/* ]]; then
      RESOLVED_API_KEY_STRING=""
      RESOLVED_API_KEY_NAME="$(gcloud services api-keys list --project="${PROJECT_ID}" \
        --filter="displayName=${display_name}" --sort-by=createTime \
        --format="value(name)" 2>/dev/null | head -n1 || true)"
    fi
    if [[ "${RESOLVED_API_KEY_NAME}" == projects/*/locations/*/keys/* ]]; then
      return 0
    fi
    RESOLVED_API_KEY_NAME=""

    if [ "${attempt}" -lt "${API_CREATE_ATTEMPTS}" ]; then
      delay=$((API_RETRY_DELAY_SEC * attempt))
      log "Waiting ${delay}s for apikeys.googleapis.com readiness before retrying '${display_name}' (${attempt}/${API_CREATE_ATTEMPTS})..."
      [ "${delay}" -gt 0 ] && sleep "${delay}"
    fi
    attempt=$((attempt + 1))
  done
  return 1
}

read_api_key_string() {
  local key_name="$1" attempt=1 delay key_val=""
  while [ "${attempt}" -le 3 ]; do
    key_val="$(gcloud services api-keys get-key-string "${key_name}" \
      --project="${PROJECT_ID}" --format="value(keyString)" 2>/dev/null || true)"
    if [ -n "${key_val}" ]; then
      printf '%s' "${key_val}"
      return 0
    fi
    if [ "${attempt}" -lt 3 ]; then
      delay=$((API_RETRY_DELAY_SEC > 0 ? 2 * attempt : 0))
      [ "${delay}" -gt 0 ] && sleep "${delay}"
    fi
    attempt=$((attempt + 1))
  done
  return 1
}

# Create a trial-scoped API key restricted to specific APIs, export its env var in AGENT_ENV_FILE,
# and record the key resource name in ${HANDOFF_DIR}/api_keys.txt for Stage 3.3 and shutdown cleanup.
provision_restricted_api_key() {
  local server_name="$1" env_var="$2" target_apis="$3"
  local target_flags=() api key_name key_str
  for api in ${target_apis}; do
    [ "${api}" = "apikeys.googleapis.com" ] && continue
    target_flags+=("--api-target=service=${api}")
  done
  if [ "${#target_flags[@]}" -eq 0 ]; then
    return 0
  fi
  if ! create_or_find_api_key "harbor-${server_name}-${RESOURCE_SUFFIX}" "false" "${target_flags[@]}"; then
    log "WARNING: could not create restricted API key for '${server_name}'."
    return 0
  fi
  key_name="${RESOLVED_API_KEY_NAME}"
  key_str="${RESOLVED_API_KEY_STRING}"
  unset RESOLVED_API_KEY_NAME RESOLVED_API_KEY_STRING RESOLVED_API_KEY_REUSED

  printf '%s\n' "${key_name}" >>"${HANDOFF_DIR}/api_keys.txt"
  chmod 0600 "${HANDOFF_DIR}/api_keys.txt"
  if [ -z "${key_str}" ]; then
    key_str="$(read_api_key_string "${key_name}" || true)"
  fi
  if [ -n "${key_str}" ] && [ -n "${env_var}" ]; then
    printf 'export %s=%q\n' "${env_var}" "${key_str}" >>"${AGENT_ENV_FILE}"
    log "Provisioned restricted API key (${env_var}) for '${server_name}'."
  fi
}

# Gemini API key for the agent (host GEMINI_API_KEY=auto, passed here as GEMINI_API_KEY_REQUEST).
# Project-level and reused across trials (display name HARBOR_GEMINI_API_KEY_AUTO, restricted to
# generativelanguage.googleapis.com), so it is deliberately NOT recorded in api_keys.txt.
provision_gemini_api_key_auto() {
  local key_name key_str reused
  if ! gcloud services enable apikeys.googleapis.com generativelanguage.googleapis.com \
    --project="${PROJECT_ID}" --quiet >>"${LOG}" 2>&1; then
    log "ERROR: could not enable generativelanguage.googleapis.com / apikeys.googleapis.com (GEMINI_API_KEY=auto)."
    return 1
  fi
  if ! create_or_find_api_key "${GEMINI_AUTO_KEY_DISPLAY_NAME}" "true" \
    "--api-target=service=generativelanguage.googleapis.com"; then
    log "ERROR: could not create or find API key ${GEMINI_AUTO_KEY_DISPLAY_NAME} (GEMINI_API_KEY=auto)."
    return 1
  fi
  key_name="${RESOLVED_API_KEY_NAME}"
  key_str="${RESOLVED_API_KEY_STRING}"
  reused="${RESOLVED_API_KEY_REUSED}"
  unset RESOLVED_API_KEY_NAME RESOLVED_API_KEY_STRING RESOLVED_API_KEY_REUSED

  if [ "${reused}" = "true" ]; then
    log "Reusing Gemini API key ${GEMINI_AUTO_KEY_DISPLAY_NAME} (${key_name})."
  else
    log "Created Gemini API key ${GEMINI_AUTO_KEY_DISPLAY_NAME} (${key_name})."
  fi
  if [ -z "${key_str}" ]; then
    key_str="$(read_api_key_string "${key_name}" || true)"
  fi
  if [ -z "${key_str}" ]; then
    log "ERROR: could not read the key string of ${key_name} (GEMINI_API_KEY=auto)."
    return 1
  fi
  printf 'export GEMINI_API_KEY=%q\n' "${key_str}" >>"${AGENT_ENV_FILE}"
  log "Exported GEMINI_API_KEY for the agent from ${GEMINI_AUTO_KEY_DISPLAY_NAME}."
}

# Pair inference auth switches for the agent's BASH_ENV (`AGENT_ENV_FILE`).
# Precedence: GOOGLE_GENAI_USE_ENTERPRISE -> GOOGLE_GENAI_USE_VERTEXAI -> AGY_ADC_AUTH.
# Only truthy values are exported (`agy` documents disable as *unset*, so `false` must not be exported).
export_agent_inference_auth_env() {
  local raw="" from_vertexai=false
  if [ -n "${GOOGLE_GENAI_USE_ENTERPRISE:-}" ]; then
    raw="${GOOGLE_GENAI_USE_ENTERPRISE}"
  elif [ -n "${GOOGLE_GENAI_USE_VERTEXAI:-}" ]; then
    raw="${GOOGLE_GENAI_USE_VERTEXAI}"
    from_vertexai=true
  elif [ -n "${AGY_ADC_AUTH:-}" ]; then
    raw="${AGY_ADC_AUTH}"
  fi
  case "$(printf '%s' "${raw}" | tr '[:upper:]' '[:lower:]')" in
    true | 1 | yes | on)
      AGY_ADC_AUTH="true"
      GOOGLE_GENAI_USE_ENTERPRISE="true"
      printf 'export AGY_ADC_AUTH=%q\n' "true" >>"${AGENT_ENV_FILE}"
      printf 'export GOOGLE_GENAI_USE_ENTERPRISE=%q\n' "true" >>"${AGENT_ENV_FILE}"
      if [ "${from_vertexai}" = "true" ]; then
        printf 'export GOOGLE_GENAI_USE_VERTEXAI=%q\n' "true" >>"${AGENT_ENV_FILE}"
      fi
      ;;
  esac
}

if [ "${PROVISION_FUNCTIONS_ONLY:-0}" = "1" ]; then
  return 0 2>/dev/null || exit 0
fi

mkdir -p "${HANDOFF_DIR}" "${AGENT_HANDOFF_DIR}" "${TF_DATA_DIR}"
# The metadata sidecar serves admin tokens only to requests carrying this container's capability
# (until .provision_done), preventing both cross-container escalation and bridge SNAT mismatches.
PROVISION_STAGE_CAP="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
(umask 077 && printf '%s\n' "${PROVISION_STAGE_CAP}" >/run/google-cloud-stage-cap)
(umask 077 && {
  printf 'cap:%s\n' "${PROVISION_STAGE_CAP}"
  ip -4 -o addr show dev eth0 2>/dev/null | awk '{split($4,a,"/"); print a[1]}' || true
} >"${HANDOFF_DIR}/.provision_ip") || true
unset PROVISION_STAGE_CAP
: >"${RESOURCES_FILE}"
: >"${LOG}"
chmod 0644 "${LOG}"

finish() {
  local rc="$1"
  if [ -d "${TF_STATE_DIR}" ]; then
    rm -rf "${TF_STATE_DIR}/.terraform"
    chmod -R 0700 "${TF_STATE_DIR}"
  fi
  chmod 0644 /handoff/provision.log 2>/dev/null || true
  chmod 0644 "${RESOURCES_FILE}" "${AGENT_ENV_FILE}" 2>/dev/null || true
  cp -f "${RESOURCES_FILE}" "${AGENT_HANDOFF_DIR}/resources.txt" 2>/dev/null || true
  cp -f "${AGENT_ENV_FILE}" "${AGENT_HANDOFF_DIR}/agent_env.sh" 2>/dev/null || true
  if [ "${rc}" != "0" ]; then
    cp -f "${LOG}" "${AGENT_HANDOFF_DIR}/provision.log"
  fi
  chmod 0444 "${AGENT_HANDOFF_DIR}/resources.txt" "${AGENT_HANDOFF_DIR}/agent_env.sh" 2>/dev/null || true
  rm -f /handoff/.provision_ip /run/google-cloud-stage-cap 2>/dev/null || true
  printf '%s\n' "${rc}" >/handoff/.provision_rc
  printf '%s\n' "${rc}" >"${AGENT_HANDOFF_DIR}/.provision_rc"
  touch /handoff/.provision_done "${AGENT_HANDOFF_DIR}/.provision_done"
  exit "${rc}"
}

# Block direct access to the host GCE metadata server until routed to the sidecar.
ip route replace unreachable 169.254.169.254/32 2>/dev/null || true

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-${GCLOUD_PROJECT:-}}"
REGION="${GOOGLE_CLOUD_REGION:-}"
if [ -z "${PROJECT_ID}" ] || [ -z "${REGION}" ]; then
  log "ERROR: Mandatory environment variables GOOGLE_CLOUD_PROJECT and GOOGLE_CLOUD_REGION must be set."
  finish 1
fi

export GCE_METADATA_HOST=metadata.google.internal
export GCE_METADATA_ROOT=metadata.google.internal

if ! is_disabled "${ADMIN_AVAILABLE_ROLES:-}"; then
  if ! /usr/local/bin/setup-google-cloud-metadata-route.sh >>"${LOG}" 2>&1; then
    log "ERROR: metadata sidecar did not become ready."
    finish 1
  fi
  rm -f /root/.config/gcloud/gce
  gcloud auth print-access-token >/dev/null
else
  META_IP="$(getent ahostsv4 metadata | awk 'NR==1 {print $1}' || true)"
  printf 'nameserver 8.8.8.8\nnameserver 8.8.4.4\noptions ndots:0\n' >/etc/resolv.conf 2>/dev/null || true
  if [ -n "${META_IP}" ]; then
    ip route replace unreachable "${META_IP}/32" 2>/dev/null || true
  fi
fi

export GOOGLE_CLOUD_PROJECT="${PROJECT_ID}"
export GCLOUD_PROJECT="${PROJECT_ID}"
export CLOUDSDK_BILLING_QUOTA_PROJECT="${PROJECT_ID}"
export GOOGLE_CLOUD_REGION="${REGION}"
export REGION="${REGION}"
export GOOGLE_CLOUD_LOCATION="${GOOGLE_CLOUD_LOCATION:-global}"
export TF_VAR_project_id="${PROJECT_ID}"
export TF_VAR_region="${REGION}"
export TF_VAR_resource_suffix="${RESOURCE_SUFFIX}"
gcloud config set core/disable_prompts true --quiet >/dev/null 2>&1 || true
gcloud config set project "${PROJECT_ID}" --quiet >/dev/null 2>&1 || true
gcloud config set billing/quota_project "${PROJECT_ID}" --quiet >/dev/null 2>&1 || true
gcloud config set compute/region "${REGION}" --quiet >/dev/null 2>&1 || true

cat <<EOF >/handoff/provision_env.sh
export RESOURCE_SUFFIX="${RESOURCE_SUFFIX}"
export GOOGLE_CLOUD_PROJECT="${PROJECT_ID}"
export GCLOUD_PROJECT="${PROJECT_ID}"
export GOOGLE_CLOUD_REGION="${REGION}"
export REGION="${REGION}"
export GOOGLE_CLOUD_LOCATION="${GOOGLE_CLOUD_LOCATION}"
EOF
chmod 0644 /handoff/provision_env.sh

cat <<EOF >"${AGENT_ENV_FILE}"
export GOOGLE_CLOUD_PROJECT="${PROJECT_ID}"
export GCLOUD_PROJECT="${PROJECT_ID}"
EOF

if [ -f /provision_instruction.md ]; then
  cp -f /provision_instruction.md /handoff/instruction.md
  chmod 0444 /handoff/instruction.md
fi

if [ -n "${HARBOR_MORE_INSTRUCTIONS:-}" ]; then
  printf 'export HARBOR_MORE_INSTRUCTIONS=%q\n' "${HARBOR_MORE_INSTRUCTIONS}" >>"${AGENT_ENV_FILE}"
fi

# Standalone skills shipped with the task (`provision/skills/`) are staged into
# `/agent_handoff/task_skills`; `main` copies them into `skills_dir`. Job-level skills come from
# Harbor's own `--skill` flag instead.
if [ -d /provision/skills ]; then
  mkdir -p "${AGENT_HANDOFF_DIR}/task_skills"
  cp -R /provision/skills/. "${AGENT_HANDOFF_DIR}/task_skills/"
fi

# Agent plugins: task-bundled (`provision/plugins/`) plus job-level (`HARBOR_PLUGINS_DIR`, mounted at
# /host_plugins). Every plugin root (a directory with plugin.json, .claude-plugin/plugin.json,
# .codex-plugin/plugin.json or .antigravity-plugin/plugin.json) is copied into one local marketplace,
# `/agent_handoff/plugins/<name>`, with generated Claude Code and Codex marketplace files and a
# plugins.json index. `main` writes each harness's installed-plugin state from it.
stage_plugins() {
  local sources=()
  [ -d /provision/plugins ] && sources+=(/provision/plugins)
  if [ -d /host_plugins ] && [ ! /host_plugins -ef /provision ]; then
    sources+=(/host_plugins)
  fi
  [ "${#sources[@]}" -gt 0 ] || return 0
  python3 - "${AGENT_HANDOFF_DIR}/plugins" "${sources[@]}" <<'STAGEPY'
import json, shutil, sys
from pathlib import Path

dest, sources = Path(sys.argv[1]), [Path(a) for a in sys.argv[2:]]
MANIFESTS = ("plugin.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json", ".antigravity-plugin/plugin.json")

def load(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

roots = []
for src in sources:
    # Shallowest first, so a plugin root wins over anything nested inside it.
    for manifest in sorted(src.rglob("plugin.json"), key=lambda m: (len(m.parts), str(m))):
        root = manifest.parent.parent if manifest.parent.name.startswith(".") else manifest.parent
        if root not in roots and not any(r in root.parents for r in roots):
            roots.append(root)

plugins = []
for root in roots:
    meta = {}
    for rel in MANIFESTS:
        for k, v in load(root / rel).items():
            meta.setdefault(k, v)
    name = str(meta.get("name") or root.name)
    if any(p["name"] == name for p in plugins):
        print(f"[provision] WARNING: duplicate plugin name '{name}' at {root}; skipped.", file=sys.stderr)
        continue
    target = dest / name
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(root, target, symlinks=False)
    plugins.append({
        "name": name,
        "version": str(meta.get("version") or "0.0.0-local"),
        "description": str(meta.get("description") or ""),
        "has_claude_manifest": (root / ".claude-plugin/plugin.json").is_file(),
        "has_codex_manifest": (root / ".codex-plugin/plugin.json").is_file(),
        "source_dir": str(root),
    })

if plugins:
    (dest / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (dest / ".agents/plugins").mkdir(parents=True, exist_ok=True)
    claude_entries = []
    for p in plugins:
        entry = {"name": p["name"], "source": f"./{p['name']}", "version": p["version"], "description": p["description"]}
        if not p["has_claude_manifest"]:
            entry["strict"] = False
        claude_entries.append(entry)
    (dest / ".claude-plugin/marketplace.json").write_text(json.dumps(
        {"name": "harbor-local", "owner": {"name": "Harbor"}, "plugins": claude_entries}, indent=2))
    (dest / ".agents/plugins/marketplace.json").write_text(json.dumps(
        {"name": "harbor-local", "interface": {"displayName": "Harbor task plugins"},
         "plugins": [{"name": p["name"], "source": f"./{p['name']}",
                      "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                      "category": "Developer Tools"} for p in plugins]}, indent=2))
    (dest / "plugins.json").write_text(json.dumps({"marketplace": "harbor-local", "plugins": plugins}, indent=2))
    print("[provision] Staged plugins: " + ", ".join(f"{p['name']}@{p['version']}" for p in plugins), file=sys.stderr)
STAGEPY
}
stage_plugins 2>>"${LOG}" || log "WARNING: plugin staging failed; see above."
if [ -d "${AGENT_HANDOFF_DIR}/plugins" ]; then
  python3 /usr/local/bin/google-cloud-mcp-proxy.py --rewrite-plugin-mcp "${AGENT_HANDOFF_DIR}/plugins" 2>>"${LOG}" || log "WARNING: plugin MCP rewrite failed; see above."
  chmod -R a+rX "${AGENT_HANDOFF_DIR}/plugins"
fi

# Run context (HARBOR_RUN_CONTEXT, base64 JSON from cloud_build_runner.py: the `harbor run` command
# line and non-secret environment). Kept in /handoff (verifier, judge, collected artifacts), not
# in /agent_handoff, so the agent never sees harness configuration.
if [ -n "${HARBOR_RUN_CONTEXT:-}" ]; then
  if printf '%s' "${HARBOR_RUN_CONTEXT}" | base64 -d 2>/dev/null | jq . >/handoff/run_context.json 2>/dev/null; then
    chmod 0644 /handoff/run_context.json
  else
    rm -f /handoff/run_context.json
    log "WARNING: HARBOR_RUN_CONTEXT is not valid base64 JSON; ignored."
  fi
fi
unset HARBOR_RUN_CONTEXT

# Google remote MCP servers (opt-in via GOOGLE_MCP_SERVERS, see environment/mcp/<name>.json):
# enable the APIs each selected server needs, and provision restricted API keys for `api_key`
# servers so both `google-mcp-proxy` and direct domain calls (e.g. skill REST fallbacks) work.
enable_google_mcp_apis() {
  local name apis config cred_mode api_key_env servers=()
  IFS=, read -r -a servers <<<"${GOOGLE_MCP_SERVERS}"
  for name in "${servers[@]}"; do
    name="$(printf '%s' "${name}" | tr -d '[:space:]')"
    [ -n "${name}" ] || continue
    config="/etc/google-cloud-task/mcp/${name}.json"
    if [ ! -f "${config}" ]; then
      log "WARNING: unknown Google MCP server '${name}' (no ${config}); skipped."
      continue
    fi
    apis="$(jq -r --arg n "${name}" '(.mcpServers[$n].required_apis // []) | join(" ")' "${config}" 2>/dev/null || true)"
    if [ -n "${apis}" ]; then
      # shellcheck disable=SC2086 # intentional word splitting of the API list
      if gcloud services enable ${apis} --project="${PROJECT_ID}" --quiet >>"${LOG}" 2>&1; then
        log "Enabled APIs for Google MCP server '${name}': ${apis}"
      else
        log "WARNING: could not enable APIs for Google MCP server '${name}' (${apis}); it may not work."
      fi
    fi
    cred_mode="$(jq -r --arg n "${name}" '.mcpServers[$n].credentials // "agent"' "${config}" 2>/dev/null || true)"
    api_key_env="$(jq -r --arg n "${name}" '.mcpServers[$n].api_key_env // empty' "${config}" 2>/dev/null || true)"
    if [ "${cred_mode}" = "api_key" ] && [ -n "${api_key_env}" ] && [ -n "${apis}" ]; then
      provision_restricted_api_key "${name}" "${api_key_env}" "${apis}"
    fi
  done
}

if [ -n "${GOOGLE_MCP_SERVERS:-}" ]; then
  enable_google_mcp_apis
fi

# API keys referenced by plugins and task skills: any `credentials: "api_key"` server in
# /etc/google-cloud-task/mcp whose server name is bundled in a staged plugin (`plugins.json`
# `mcp_servers`) or whose `api_key_env` (e.g. DEVELOPERKNOWLEDGE_API_KEY) appears in a staged
# plugin or skill gets its APIs enabled and a trial-scoped restricted key.
provision_referenced_api_keys() {
  local config name apis cred_mode api_key_env referenced dirs=()
  local plugins_index="${AGENT_HANDOFF_DIR}/plugins/plugins.json"
  for d in "${AGENT_HANDOFF_DIR}/plugins" "${AGENT_HANDOFF_DIR}/task_skills"; do
    [ -d "${d}" ] && dirs+=("${d}")
  done
  [ "${#dirs[@]}" -gt 0 ] || return 0
  for config in /etc/google-cloud-task/mcp/*.json; do
    [ -f "${config}" ] || continue
    name="$(basename "${config}" .json)"
    cred_mode="$(jq -r --arg n "${name}" '.mcpServers[$n].credentials // "agent"' "${config}" 2>/dev/null || true)"
    api_key_env="$(jq -r --arg n "${name}" '.mcpServers[$n].api_key_env // empty' "${config}" 2>/dev/null || true)"
    [ "${cred_mode}" = "api_key" ] && [ -n "${api_key_env}" ] || continue
    referenced=false
    if [ -f "${plugins_index}" ] && jq -e --arg n "${name}" '(.mcp_servers // []) | index($n) != null' "${plugins_index}" >/dev/null 2>&1; then
      referenced=true
    elif grep -rqsF -- "${api_key_env}" "${dirs[@]}"; then
      referenced=true
    fi
    [ "${referenced}" = "true" ] || continue
    grep -q "^export ${api_key_env}=" "${AGENT_ENV_FILE}" 2>/dev/null && continue
    apis="$(jq -r --arg n "${name}" '(.mcpServers[$n].required_apis // []) | join(" ")' "${config}" 2>/dev/null || true)"
    [ -n "${apis}" ] || continue
    # shellcheck disable=SC2086 # intentional word splitting of the API list
    if gcloud services enable ${apis} --project="${PROJECT_ID}" --quiet >>"${LOG}" 2>&1; then
      log "Enabled APIs for ${api_key_env} (referenced by plugins/skills): ${apis}"
      provision_restricted_api_key "${name}" "${api_key_env}" "${apis}"
    else
      log "WARNING: could not enable ${apis} for ${api_key_env}."
    fi
  done
}
provision_referenced_api_keys

if [ -n "${OPERATOR_AGENT_PROJECT:-}" ]; then
  if [[ ",${GOOGLE_MCP_SERVERS//[[:space:]]/}," == *,autocloud,* ]] || \
    { [ -f "${AGENT_HANDOFF_DIR}/plugins/plugins.json" ] && jq -e '(.mcp_servers // []) | index("autocloud") != null' "${AGENT_HANDOFF_DIR}/plugins/plugins.json" >/dev/null 2>&1; }; then
    printf 'export OPERATOR_AGENT_PROJECT=%q\n' "${OPERATOR_AGENT_PROJECT}" >>"${AGENT_ENV_FILE}"
  fi
fi

# Gemini API key for the agent (host GEMINI_API_KEY=auto, passed here as GEMINI_API_KEY_REQUEST).
# Harbor forwards the host's literal "auto" into every agent exec; the BASH_ENV profile then
# sources AGENT_ENV_FILE, whose GEMINI_API_KEY replaces it. The key is project-level and reused
# across trials (display name HARBOR_GEMINI_API_KEY_AUTO, restricted to the Gemini API), so it is
# NOT recorded in /handoff/api_keys.txt and survives cleanup. Any other value is ignored here.
if [ "$(printf '%s' "${GEMINI_API_KEY_REQUEST:-}" | tr '[:upper:]' '[:lower:]')" = "auto" ]; then
  provision_gemini_api_key_auto || finish 1
fi
unset GEMINI_API_KEY_REQUEST

export_agent_inference_auth_env

# Model inference for the agent (AGENT_GEMINI_PLATFORM_INFERENCE, derived from the host's
# GOOGLE_GENAI_USE_ENTERPRISE / GOOGLE_GENAI_USE_VERTEXAI / AGY_ADC_AUTH by docker-compose.yaml):
# the metadata sidecar adds the predict-only role to the agent's token; here we enable the API
# it calls and, after task provisioning finishes, verify data-plane IAM & API readiness with the
# agent's downscoped token.
gemini_platform_inference=false
case "$(printf '%s' "${AGENT_GEMINI_PLATFORM_INFERENCE:-false}" | tr '[:upper:]' '[:lower:]')" in
  true | 1 | yes | on)
    if is_disabled "${AGENT_AVAILABLE_ROLES:-}"; then
      log "ERROR: AGENT_GEMINI_PLATFORM_INFERENCE=true needs the metadata server, but AGENT_AVAILABLE_ROLES=${AGENT_AVAILABLE_ROLES}."
      finish 1
    fi
    if gcloud services enable aiplatform.googleapis.com --project="${PROJECT_ID}" --quiet >>"${LOG}" 2>&1; then
      log "Enabled aiplatform.googleapis.com for agent model inference."
      gemini_platform_inference=true
    else
      log "ERROR: could not enable aiplatform.googleapis.com (AGENT_GEMINI_PLATFORM_INFERENCE=true)."
      finish 1
    fi
    ;;
  "" | false | 0 | no | off) ;;
  *)
    log "ERROR: AGENT_GEMINI_PLATFORM_INFERENCE='${AGENT_GEMINI_PLATFORM_INFERENCE}' is not a boolean."
    finish 1
    ;;
esac

rc=0
if [ -f /provision/provision.sh ]; then
  bash /provision/provision.sh >>"${LOG}" 2>&1 || rc=$?
fi

if [ "${rc}" -eq 0 ] && [ "${gemini_platform_inference}" = "true" ]; then
  if python3 /usr/local/lib/google-cloud-task/task_identity.py \
      --wait-gemini-platform \
      --project "${PROJECT_ID}" \
      --location "${GOOGLE_CLOUD_LOCATION}" >>"${LOG}" 2>&1; then
    log "Verified Gemini platform (aiplatform.googleapis.com) inference readiness."
  else
    log "ERROR: Gemini platform (aiplatform.googleapis.com) inference did not become ready within timeout."
    rc=1
  fi
fi

if [ -s "${LOG}" ]; then
  cat "${LOG}"
fi

finish "${rc}"
