#!/usr/bin/env bash
# Stage 1 (`provision` service) entrypoint.
# Validates mandatory GOOGLE_CLOUD_PROJECT / GOOGLE_CLOUD_REGION, prepares the standard
# environment, optionally provisions a Developer Knowledge API key, runs the task's
# `/provision/provision.sh`, and hands results off to `main` (/agent_handoff) and the
# verifier (/handoff).
set -uo pipefail

export HANDOFF_DIR=/handoff
export AGENT_HANDOFF_DIR=/agent_handoff
export RESOURCES_FILE=/handoff/resources.txt
export AGENT_ENV_FILE=/handoff/agent_env.sh
export TF_STATE_DIR=/handoff/tfstate
export TF_PLUGIN_DIR=/opt/terraform-plugins
export TF_DATA_DIR=/tmp/tfdata
RESOURCE_SUFFIX="$(head -c 4 /dev/urandom | od -An -tx1 | tr -d ' \n')"
export RESOURCE_SUFFIX

LOG=/handoff/provision.log
mkdir -p "${HANDOFF_DIR}" "${AGENT_HANDOFF_DIR}" "${TF_DATA_DIR}"
# The metadata sidecar serves admin tokens only to this container's IP (until .provision_done).
ip -4 -o addr show dev eth0 2>/dev/null | awk '{split($4,a,"/"); print a[1]}' >/handoff/.provision_ip || true
: >"${RESOURCES_FILE}"
: >"${LOG}"
chmod 0644 "${LOG}"

log() { echo "[provision] $*" | tee -a "${LOG}" >&2; }

is_disabled() {
  case "${1:-}" in
    none | NONE | disabled | DISABLED | false | FALSE | off | OFF) return 0 ;;
    *) return 1 ;;
  esac
}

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

# If the task includes local skills or plugins in `provision/skills/`, `provision/plugins/`,
# or a host directory mounted at `/host_plugin` (when GOOGLE_CLOUD_DEVELOPER_PLUGIN_HOST_PATH is set
# or GOOGLE_CLOUD_DEVELOPER_PLUGIN=local), stage them into `/agent_handoff/task_skills`.
for local_dir in /provision/skills /provision/plugins; do
  if [ -d "${local_dir}" ]; then
    mkdir -p "${AGENT_HANDOFF_DIR}/task_skills"
    cp -R "${local_dir}/." "${AGENT_HANDOFF_DIR}/task_skills/"
  fi
done
if [ -d /host_plugin ] && [ ! /host_plugin -ef /provision ] && find /host_plugin \( -name "plugin.json" -o -name "SKILL.md" \) -print -quit 2>/dev/null | grep -q .; then
  mkdir -p "${AGENT_HANDOFF_DIR}/task_skills"
  cp -R /host_plugin/. "${AGENT_HANDOFF_DIR}/task_skills/"
fi

# Create a trial-scoped API key restricted to specific APIs, export its env var in AGENT_ENV_FILE,
# and record the key resource name in /handoff/api_keys.txt for Stage 3.3 and shutdown cleanup.
provision_restricted_api_key() {
  local server_name="$1" env_var="$2" target_apis="$3"
  local target_flags=() api op_json key_name key_str
  for api in ${target_apis}; do
    [ "${api}" = "apikeys.googleapis.com" ] && continue
    target_flags+=("--api-target=service=${api}")
  done
  if [ "${#target_flags[@]}" -eq 0 ]; then
    return 0
  fi
  # Redirect away from ${LOG} because gcloud services api-keys create echoes keyString in Result.
  op_json="$(gcloud services api-keys create \
    --project="${PROJECT_ID}" \
    --display-name="harbor-${server_name}-${RESOURCE_SUFFIX}" \
    "${target_flags[@]}" \
    --format=json 2>/dev/null || true)"
  key_name="$(printf '%s' "${op_json}" | jq -r '.response.name // .name // empty' 2>/dev/null || true)"
  if [[ "${key_name}" != projects/*/locations/*/keys/* ]]; then
    key_name="$(gcloud services api-keys list \
      --project="${PROJECT_ID}" \
      --filter="displayName=harbor-${server_name}-${RESOURCE_SUFFIX}" \
      --format="value(name)" 2>/dev/null | head -n1 || true)"
  fi
  if [ -z "${key_name}" ]; then
    log "WARNING: could not create restricted API key for '${server_name}'."
    return 0
  fi
  printf '%s\n' "${key_name}" >>/handoff/api_keys.txt
  chmod 0600 /handoff/api_keys.txt
  key_str="$(gcloud services api-keys get-key-string "${key_name}" \
    --project="${PROJECT_ID}" --format="value(keyString)" 2>/dev/null || true)"
  if [ -n "${key_str}" ] && [ -n "${env_var}" ]; then
    printf 'export %s=%q\n' "${env_var}" "${key_str}" >>"${AGENT_ENV_FILE}"
    log "Provisioned restricted API key (${env_var}) for '${server_name}'."
  fi
}

# Google remote MCP servers (opt-in via GOOGLE_MCP_SERVERS, see environment/mcp/<name>.json):
# enable the APIs each selected server needs, and provision restricted API keys for `api_key`
# servers so both `google-mcp-proxy` and direct domain calls (e.g. skill REST fallbacks) work.
enable_google_mcp_apis() {
  local name apis config cred_mode api_key_env
  local IFS=,
  for name in ${GOOGLE_MCP_SERVERS}; do
    name="$(printf '%s' "${name}" | tr -d '[:space:]')"
    [ -n "${name}" ] || continue
    config="/etc/google-cloud-task/mcp/${name}.json"
    apis="$(jq -r --arg n "${name}" '.mcpServers[$n].required_apis // empty | join(" ")' "${config}" 2>/dev/null || true)"
    if [ -z "${apis}" ]; then
      log "WARNING: unknown Google MCP server '${name}' (no ${config} with required_apis); skipped."
      continue
    fi
    # shellcheck disable=SC2086 # intentional word splitting of the API list
    if IFS=' ' gcloud services enable ${apis} --project="${PROJECT_ID}" --quiet >>"${LOG}" 2>&1; then
      log "Enabled APIs for Google MCP server '${name}': ${apis}"
    else
      log "WARNING: could not enable APIs for Google MCP server '${name}' (${apis}); it may not work."
    fi
    cred_mode="$(jq -r --arg n "${name}" '.mcpServers[$n].credentials // "agent"' "${config}" 2>/dev/null || true)"
    api_key_env="$(jq -r --arg n "${name}" '.mcpServers[$n].api_key_env // empty' "${config}" 2>/dev/null || true)"
    if [ "${cred_mode}" = "api_key" ] && [ -n "${api_key_env}" ]; then
      IFS=' ' provision_restricted_api_key "${name}" "${api_key_env}" "${apis}"
    fi
  done
}

if [ -n "${GOOGLE_MCP_SERVERS:-}" ]; then
  enable_google_mcp_apis
fi

# When GOOGLE_CLOUD_DEVELOPER_PLUGIN is enabled (or task-local skills include
# retrieving-developer-knowledge) without google-developer-knowledge in GOOGLE_MCP_SERVERS,
# the `retrieving-developer-knowledge` skill falls back to calling
# https://developerknowledge.googleapis.com/v1 directly with DEVELOPERKNOWLEDGE_API_KEY.
need_dk_key=false
case "$(printf '%s' "${GOOGLE_CLOUD_DEVELOPER_PLUGIN:-}" | tr '[:upper:]' '[:lower:]')" in
  "" | false | 0 | no | off) ;;
  *) need_dk_key=true ;;
esac
if [ -d "${AGENT_HANDOFF_DIR}/task_skills" ] && find "${AGENT_HANDOFF_DIR}/task_skills" -name "SKILL.md" 2>/dev/null | grep -q "retrieving-developer-knowledge"; then
  need_dk_key=true
fi
if "${need_dk_key}"; then
  if gcloud services enable apikeys.googleapis.com developerknowledge.googleapis.com policytroubleshooter.googleapis.com --project="${PROJECT_ID}" --quiet >>"${LOG}" 2>&1; then
    log "Enabled APIs for Google Cloud skills: apikeys.googleapis.com developerknowledge.googleapis.com policytroubleshooter.googleapis.com"
    if ! grep -q "^export DEVELOPERKNOWLEDGE_API_KEY=" "${AGENT_ENV_FILE}" 2>/dev/null; then
      provision_restricted_api_key "google-developer-knowledge" "DEVELOPERKNOWLEDGE_API_KEY" "apikeys.googleapis.com developerknowledge.googleapis.com"
    fi
  fi
fi

# Model inference for the agent (AGENT_GEMINI_PLATFORM_INFERENCE, derived from the host's
# AGY_ADC_AUTH by docker-compose.yaml): the metadata sidecar adds the predict-only role to the
# agent's token; here we enable the API it calls. Values match Harbor's bool parsing.
case "$(printf '%s' "${AGENT_GEMINI_PLATFORM_INFERENCE:-false}" | tr '[:upper:]' '[:lower:]')" in
  true | 1 | yes | on)
    if is_disabled "${AGENT_AVAILABLE_ROLES:-}"; then
      log "ERROR: AGENT_GEMINI_PLATFORM_INFERENCE=true needs the metadata server, but AGENT_AVAILABLE_ROLES=${AGENT_AVAILABLE_ROLES}."
      finish 1
    fi
    if gcloud services enable aiplatform.googleapis.com --project="${PROJECT_ID}" --quiet >>"${LOG}" 2>&1; then
      log "Enabled aiplatform.googleapis.com for agent model inference."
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
  cat "${LOG}"
fi

finish "${rc}"
