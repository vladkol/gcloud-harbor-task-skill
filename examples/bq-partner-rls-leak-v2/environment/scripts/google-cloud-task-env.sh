# Installed as /etc/profile.d/google_cloud_task.sh (also used as BASH_ENV).
# Auto-sources dynamic environment variables exported by Stage 1 (pre-provisioning)
# in login shells and non-interactive bash shells.
export CLOUDSDK_CORE_DISABLE_PROMPTS=1
for _env_f in /agent_handoff/agent_env.sh /handoff/agent_env.sh; do
  if [ -f "${_env_f}" ]; then
    set -a
    . "${_env_f}"
    set +a
    break
  fi
done
