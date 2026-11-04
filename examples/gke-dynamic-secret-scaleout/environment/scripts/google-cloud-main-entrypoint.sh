#!/usr/bin/env bash
# Stage 2 (`main` service) entrypoint: waits for Stage 1, wires the agent to the metadata
# sidecar (downscoped AGENT_AVAILABLE_ROLES), then signals readiness for Harbor's healthcheck.
set -euo pipefail

# Provisioning-only tooling must not be available to the agent.
rm -rf /usr/local/bin/google-cloud-provision-entrypoint.sh /usr/local/bin/terraform /opt/terraform-plugins 2>/dev/null || true

# Block the container host gateway (Podman/Docker host services) and direct access
# to the host GCE metadata server before Stage 1 completes.
ip route replace unreachable 169.254.169.254/32 2>/dev/null || true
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
    PROXY_IP="$(getent ahostsv4 google-mcp-proxy | awk 'NR==1 {print $1}' || true)"
    if [ -n "${PROXY_IP}" ] && ! grep -qE "^${PROXY_IP}[[:space:]]+google-mcp-proxy(\$|[[:space:]])" /etc/hosts 2>/dev/null; then
      printf '%s google-mcp-proxy\n' "${PROXY_IP}" >>/etc/hosts 2>/dev/null || true
    fi
    printf 'nameserver 8.8.8.8\nnameserver 8.8.4.4\noptions ndots:0\n' >/etc/resolv.conf 2>/dev/null || true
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

# Standalone skills and rules shipped with the task (staged by provision into
# /agent_handoff/task_skills). Skills go to `skills_dir`, which Harbor copies into every harness's
# native skills directory; job-level skills come from Harbor's own `--skill` flag.
install_task_skills() {
  local target_dir="/agent_handoff/task_skills" skill_md sdir sname rules_dir rf
  [ -d "${target_dir}" ] || return 0
  while IFS= read -r skill_md; do
    [ -n "${skill_md}" ] || continue
    sdir="$(dirname "${skill_md}")"
    sname="$(basename "${sdir}")"
    if [ "${sname}" = "task_skills" ] || [ "${sname}" = "skills" ]; then
      sname="$(awk '/^name:[[:space:]]*/ {sub(/^name:[[:space:]]*/, ""); gsub(/["'\''[:space:]]/, ""); print; exit}' "${skill_md}" 2>/dev/null || true)"
      [ -n "${sname}" ] || sname="custom-skill"
    fi
    rm -rf "/etc/google-cloud-task/skills/${sname:?}"
    cp -R "${sdir}" "/etc/google-cloud-task/skills/${sname}"
  done < <(find "${target_dir}" -type f -name "SKILL.md" 2>/dev/null | sort)
  while IFS= read -r rules_dir; do
    [ -n "${rules_dir}" ] || continue
    mkdir -p /root/.gemini/config/rules /root/.agents/rules /root/.claude /root/.codex
    cp -f "${rules_dir}/"*.md /root/.gemini/config/rules/ 2>/dev/null || true
    cp -f "${rules_dir}/"*.md /root/.agents/rules/ 2>/dev/null || true
    for rf in "${rules_dir}/"*.md; do
      [ -f "${rf}" ] || continue
      awk 'NR==1 && /^---$/ {in_fm=1; next} in_fm && /^---$/ {in_fm=0; next} !in_fm {print}' "${rf}" >>/root/.claude/CLAUDE.md
      awk 'NR==1 && /^---$/ {in_fm=1; next} in_fm && /^---$/ {in_fm=0; next} !in_fm {print}' "${rf}" >>/root/.codex/AGENTS.md
    done
  done < <(find "${target_dir}" -type d -name "rules" 2>/dev/null | sort)
}

# Agent plugins (staged by provision as a local marketplace in /agent_handoff/plugins). Harbor has
# no plugin support yet, and its harnesses install the agent CLIs after this entrypoint, so instead of
# running `<cli> plugin install` we write the same installed-plugin state each CLI's own install
# writes (verified with agy 1.4.6, Claude Code 2.1.310 and codex-cli 0.164.0), in the config
# directories Harbor's harnesses use:
#   agy:         ~/.gemini/config/plugins/<name>, config.json, import_manifest.json
#   Claude Code: $CLAUDE_CONFIG_DIR=/logs/agent/sessions: plugins/{cache,installed_plugins.json,
#                known_marketplaces.json} + settings.json enabledPlugins
#   Codex:       $CODEX_HOME=/tmp/codex-home: plugins/cache/<marketplace>/<name>/<version>; the
#                [marketplaces]/[plugins] entries must come from `harbor run --ak config=...` because
#                Harbor writes $CODEX_HOME/config.toml itself (cloud_build_runner.py adds it).
install_agent_plugins() {
  [ -f /agent_handoff/plugins/plugins.json ] || return 0
  python3 - /agent_handoff/plugins <<'PLUGINPY'
import json, shutil, sys
from datetime import datetime, timezone
from pathlib import Path

market_root = Path(sys.argv[1])
index = json.loads((market_root / "plugins.json").read_text())
market = index["marketplace"]
now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
now_s = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default

def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")

def copy(src, dst):
    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst)

def components(root):
    found = []
    if (root / "skills").is_dir() or (root / "skills.json").is_file():
        found.append("skills")
    if (root / "agents").is_dir() or (root / "agents.json").is_file():
        found.append("agents")
    if (root / "commands").is_dir():
        found.append("commands")
    if any((root / f).is_file() for f in ("mcp_config.json", "mcp.json", ".mcp.json")):
        found.append("mcpServers")
    if (root / "hooks.json").is_file() or (root / "hooks").is_dir():
        found.append("hooks")
    return found

agy = Path("/root/.gemini/config")
claude = Path("/logs/agent/sessions")
codex = Path("/tmp/codex-home")
agy_cfg = load(agy / "config.json", {})
agy_manifest = load(agy / "import_manifest.json", {})
agy_imports = [i for i in agy_manifest.get("imports", []) if isinstance(i, dict)]
claude_installed = load(claude / "plugins/installed_plugins.json", {"version": 2, "plugins": {}})
claude_markets = load(claude / "plugins/known_marketplaces.json", {})
claude_settings = load(claude / "settings.json", {})
market_source = {"source": "directory", "path": str(market_root)}

for p in index["plugins"]:
    name, version = p["name"], p["version"]
    src = market_root / name
    # agy
    copy(src, agy / "plugins" / name)
    agy_cfg.setdefault("plugins", {})[name] = {"enabled": True}
    agy_imports = [i for i in agy_imports if i.get("name") != name]
    agy_imports.append({"name": name, "source": "antigravity", "importedAt": now_s, "components": components(src)})
    # Claude Code
    cache = claude / "plugins/cache" / market / name / version
    copy(src, cache)
    claude_installed.setdefault("plugins", {})[f"{name}@{market}"] = [{
        "scope": "user", "installPath": str(cache), "version": version,
        "installedAt": now_iso, "lastUpdated": now_iso}]
    claude_settings.setdefault("enabledPlugins", {})[f"{name}@{market}"] = True
    # Codex
    copy(src, codex / "plugins/cache" / market / name / version)

save(agy / "config.json", agy_cfg)
save(agy / "import_manifest.json", {**agy_manifest, "imports": agy_imports})
claude_markets[market] = {"source": market_source, "installLocation": str(market_root), "lastUpdated": now_iso}
claude_settings.setdefault("extraKnownMarketplaces", {})[market] = {"source": market_source}
save(claude / "plugins/installed_plugins.json", claude_installed)
save(claude / "plugins/known_marketplaces.json", claude_markets)
save(claude / "settings.json", claude_settings)
print("Installed plugins for agy, Claude Code and Codex: " + ", ".join(p["name"] for p in index["plugins"]))
PLUGINPY
}

install_operator_agent_rule() {
  local op_proj="${OPERATOR_AGENT_PROJECT:-}"
  op_proj="${op_proj#projects/}"
  [ -n "${op_proj}" ] || return 0
  local active=false
  if [[ ",${GOOGLE_MCP_SERVERS//[[:space:]]/}," == *,autocloud,* ]]; then
    active=true
  elif [ -f /agent_handoff/plugins/plugins.json ] && jq -e '(.mcp_servers // []) | index("autocloud") != null' /agent_handoff/plugins/plugins.json >/dev/null 2>&1; then
    active=true
  fi
  [ "${active}" = "true" ] || return 0
  local body="The user's Cloud Operator project (\`autocloud\` MCP server) is \`${op_proj}\`: pass \`project: \"projects/${op_proj}\"\` and omit \`agentId\` when calling \`ask_cloud_operator\` (do not ask the user which Cloud Operator project to use). Unless the user explicitly names another target project, workload resources live in Google Cloud project \`${GOOGLE_CLOUD_PROJECT:-}\`, so always include the target project ID explicitly in \`userQuery\`."
  mkdir -p /root/.gemini/config/rules /root/.agents/rules /root/.claude /root/.codex
  for rf in /root/.gemini/config/rules/cloud-operator-project.md /root/.agents/rules/cloud-operator-project.md; do
    cat <<EOF >"${rf}"
---
trigger: always_on
description: Cloud Operator project configuration
---
${body}
EOF
  done
  printf '\n%s\n' "${body}" >>/root/.claude/CLAUDE.md
  printf '\n%s\n' "${body}" >>/root/.codex/AGENTS.md
}

install_task_skills
install_agent_plugins || echo "WARNING: plugin installation failed" >&2
install_operator_agent_rule
chmod -R a+rX /etc/google-cloud-task/skills 2>/dev/null || true

# Explicit Google remote MCP servers come from `harbor run --mcp-config environment/mcp/<name>.json`;
# plugin-bundled Google MCP servers are rewritten by Stage 1 to reach `google-mcp-proxy` directly
# without exposing credentials to `main`.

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
