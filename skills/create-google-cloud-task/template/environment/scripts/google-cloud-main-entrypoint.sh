#!/usr/bin/env bash
# Stage 2 (`main` service) entrypoint: waits for Stage 1, wires the agent to the metadata
# sidecar (downscoped AGENT_AVAILABLE_ROLES), then signals readiness for Harbor's healthcheck.
set -euo pipefail

# Provisioning-only tooling must not be available to the agent.
rm -rf /usr/local/bin/google-cloud-provision-entrypoint.sh /usr/local/bin/terraform /opt/terraform-plugins 2>/dev/null || true

# Block the container host gateway (Podman/Docker host services).
HOST_GW_IP="$(getent ahostsv4 host.containers.internal | awk 'NR==1 {print $1}' || true)"
if [ -n "${HOST_GW_IP}" ]; then
  ip route replace unreachable "${HOST_GW_IP}/32" 2>/dev/null || true
fi

while [ ! -f /agent_handoff/.provision_done ]; do
  sleep 0.2
done
if [ "$(cat /agent_handoff/.provision_rc 2>/dev/null || echo 1)" != "0" ]; then
  echo "Pre-provisioning failed:" >&2
  [ -f /agent_handoff/provision.log ] && cat /agent_handoff/provision.log >&2
  exit 1
fi

mkdir -p /workspace /etc/google-cloud-task/skills
cp -f /agent_handoff/resources.txt /workspace/resources.txt
if [ -n "${HARBOR_MORE_INSTRUCTIONS:-}" ]; then
  printf '\nAdditional Instructions (HARBOR_MORE_INSTRUCTIONS):\n%s\n' "${HARBOR_MORE_INSTRUCTIONS}" >>/workspace/resources.txt
fi
chmod 0444 /workspace/resources.txt

# As on Google Cloud, resolve the metadata hostname to 169.254.169.254 (routed to the sidecar
# below, or unreachable when disabled). The Compose network alias resolves to the sidecar's own
# IP instead, which makes Go's metadata detection (DNS probe) report "not on Google Cloud".
if ! grep -qE '^169\.254\.169\.254[[:space:]]+metadata\.google\.internal' /etc/hosts 2>/dev/null; then
  printf '169.254.169.254 metadata.google.internal\n' >>/etc/hosts ||
    echo "WARNING: could not map metadata.google.internal in /etc/hosts" >&2
fi

case "${AGENT_AVAILABLE_ROLES:-}" in
  none | NONE | disabled | DISABLED | false | FALSE | off | OFF)
    META_IP="$(getent ahostsv4 metadata | awk 'NR==1 {print $1}' || true)"
    ip route replace unreachable 169.254.169.254/32 2>/dev/null || true
    if [ -n "${META_IP}" ]; then
      ip route replace unreachable "${META_IP}/32" 2>/dev/null || true
    fi
    ;;
  *)
    /usr/local/bin/setup-google-cloud-metadata-route.sh
    rm -f /root/.config/gcloud/gce
    gcloud auth print-access-token >/dev/null
    gcloud config set core/disable_prompts true --quiet >/dev/null 2>&1 || true
    if [ -n "${GOOGLE_CLOUD_PROJECT:-}" ]; then
      gcloud config set project "${GOOGLE_CLOUD_PROJECT}" --quiet >/dev/null 2>&1 || true
    fi
    ;;
esac

install_plugin_or_skills_dir() {
  local target_dir="$1" skill_root
  [ -d "${target_dir}" ] || return 0
  if [ -d "${target_dir}/skills" ]; then
    skill_root="${target_dir}/skills"
  else
    skill_root="${target_dir}"
  fi
  for d in "${skill_root}"/*/; do
    if [ -f "${d}SKILL.md" ]; then
      cp -R "${d%/}" /etc/google-cloud-task/skills/
    elif [ -d "${d}skills" ]; then
      for sd in "${d}skills"/*/; do
        [ -f "${sd}SKILL.md" ] && cp -R "${sd%/}" /etc/google-cloud-task/skills/
      done
    else
      for pd in "${d}"*/; do
        if [ -f "${pd}SKILL.md" ]; then
          cp -R "${pd%/}" /etc/google-cloud-task/skills/
        elif [ -d "${pd}skills" ]; then
          for sd in "${pd}skills"/*/; do
            [ -f "${sd}SKILL.md" ] && cp -R "${sd%/}" /etc/google-cloud-task/skills/
          done
        fi
      done
    fi
  done
  if [ -f "${skill_root}/SKILL.md" ]; then
    cp -R "${skill_root}" /etc/google-cloud-task/skills/
  fi
  for rules_dir in "${target_dir}/rules" "${target_dir}"/*/rules "${target_dir}"/*/*/rules; do
    if [ -d "${rules_dir}" ]; then
      mkdir -p /root/.gemini/config/rules /root/.claude /root/.codex /root/.agents/rules
      cp -f "${rules_dir}/"*.md /root/.gemini/config/rules/ 2>/dev/null || true
      cp -f "${rules_dir}/"*.md /root/.agents/rules/ 2>/dev/null || true
      for rf in "${rules_dir}/"*.md; do
        [ -f "${rf}" ] || continue
        awk 'NR==1 && /^---$/ {in_fm=1; next} in_fm && /^---$/ {in_fm=0; next} !in_fm {print}' "${rf}" >>/root/.claude/CLAUDE.md
        awk 'NR==1 && /^---$/ {in_fm=1; next} in_fm && /^---$/ {in_fm=0; next} !in_fm {print}' "${rf}" >>/root/.codex/AGENTS.md
      done
    fi
  done
}

if [ -d /agent_handoff/task_skills ]; then
  install_plugin_or_skills_dir /agent_handoff/task_skills
fi

# Optional agent plugin / skills (GOOGLE_CLOUD_DEVELOPER_PLUGIN):
# - Accepts "true"/"1"/"default" (uses https://github.com/google/skills/tree/main/plugins/cloud/google-cloud-developer),
#   "local"/"api_key_only" (provisions DEVELOPERKNOWLEDGE_API_KEY in Stage 1 while skills come from `--skill` or `provision/plugins/`),
#   any GitHub repo/tree URL (e.g. a fork/branch), or an in-container directory path.
# - Copies discovered skill directories into /etc/google-cloud-task/skills (configured as
#   `skills_dir` in task.toml so Harbor copies them into every agent's native skills directory)
#   and copies plugin rules/*.md into ~/.gemini/config/rules/ for Antigravity CLI.
install_google_cloud_developer_plugin() {
  local raw="${GOOGLE_CLOUD_DEVELOPER_PLUGIN:-}" src_url tmp_dir target_dir
  case "$(printf '%s' "${raw}" | tr '[:upper:]' '[:lower:]')" in
    "" | false | 0 | no | off | local | api_key_only | host) return 0 ;;
    true | 1 | yes | on | default)
      src_url="https://github.com/google/skills/tree/main/plugins/cloud/google-cloud-developer"
      ;;
    *) src_url="${raw}" ;;
  esac

  target_dir=""
  if [ -d "${src_url}" ]; then
    target_dir="${src_url}"
  elif [[ "${src_url}" =~ ^https?://([^/]+)/([^/]+)/([^/]+)(/tree/([^/]+)(/(.*))?)?$ ]]; then
    local host="${BASH_REMATCH[1]}" org="${BASH_REMATCH[2]}" repo="${BASH_REMATCH[3]%.git}"
    local ref="${BASH_REMATCH[5]:-main}" subdir="${BASH_REMATCH[7]:-}"
    tmp_dir="$(mktemp -d)"
    if (
      cd "${tmp_dir}" &&
        git init --quiet &&
        git remote add origin "https://${host}/${org}/${repo}.git" &&
        if [ -n "${subdir}" ]; then
          git sparse-checkout init --cone &&
            git sparse-checkout set "${subdir}"
        fi &&
        git fetch --quiet --depth=1 origin "${ref}" &&
        git checkout --quiet FETCH_HEAD
    ) 2>/dev/null; then
      target_dir="${tmp_dir}${subdir:+/${subdir}}"
    else
      echo "WARNING: failed to fetch plugin from ${src_url}" >&2
      rm -rf "${tmp_dir}"
      return 0
    fi
  else
    echo "WARNING: unrecognized GOOGLE_CLOUD_DEVELOPER_PLUGIN=${src_url}" >&2
    return 0
  fi

  install_plugin_or_skills_dir "${target_dir}"
  [ -n "${tmp_dir:-}" ] && rm -rf "${tmp_dir}"
}

install_google_cloud_developer_plugin
chmod -R a+rX /etc/google-cloud-task/skills 2>/dev/null || true

# Google remote MCP servers are not configured here: Harbor writes each agent's native MCP
# config from `harbor run --mcp-config environment/mcp/<name>.json`, and
# the agent reaches them through the `google-mcp-proxy` service without any credentials.

touch /tmp/.google_cloud_task_ready

# Lifecycle marker for the `cleanup` service. Harbor stops `main` on its own (before the
# rest of the environment) only on the normal path that proceeds to the separate verifier;
# on early failures the whole environment is stopped at once, and `cleanup` (which
# depends_on main) is stopped first. So: marker present => verifier will clean up.
on_term() {
  date -u +%Y-%m-%dT%H:%M:%SZ >/lifecycle/main_stopped 2>/dev/null || true
  exit 0
}
trap on_term TERM INT
sleep infinity &
wait $!
