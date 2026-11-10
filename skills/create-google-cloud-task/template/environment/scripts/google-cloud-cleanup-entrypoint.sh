#!/usr/bin/env bash
# `cleanup` service entrypoint: idles until the environment is stopped (`docker compose
# down` / SIGTERM). If the trial is stopping before verification (agent setup errors,
# crashes, Ctrl-C, manual `down`), deletes Stage 1 resources; on the normal path the
# separate verifier's Stage 3.3 owns cleanup (see the /lifecycle/main_stopped check).
# Every step is idempotent.
#
#   1. `terraform destroy` on /handoff/tfstate (Terraform-provisioned tasks)
#   2. `/provision/cleanup.sh` if the task ships one (gcloud-provisioned tasks)
#
# Credentials come from this container's own GOOGLE_ADC_JSON (or the runner service account
# impersonated from it, GOOGLE_TASK_RUNNER_SA), downscoped to ADMIN_AVAILABLE_ROLES; the agent
# has no route to this container.
set -uo pipefail

export PYTHONPATH=/usr/lib/google-cloud-sdk/lib/third_party:/usr/local/lib/google-cloud-task
TOKEN_FILE=/tmp/cleanup-token

log() { echo "[cleanup] $*" >&2; }

run_cleanup() {
  trap '' TERM INT

  # Harbor stops `main` by itself first only when the trial proceeds to the separate
  # verifier (which cleans up in Stage 3.3). This container depends_on `main`, so on an
  # environment-wide stop it receives SIGTERM before `main` and finds no marker.
  if [ -f /lifecycle/main_stopped ]; then
    log "main was stopped before the environment; the verifier will clean up. Skipping."
    exit 0
  fi

  log "Environment stopping before verification; running shutdown cleanup..."

  if [ ! -f /handoff/provision_env.sh ] && [ ! -d /handoff/tfstate ]; then
    log "Nothing was provisioned; done."
    exit 0
  fi

  if [ -f /run/google-cloud-cleanup-cap ]; then
    (umask 077 && {
      printf 'cap:%s\n' "$(tr -d ' \n' </run/google-cloud-cleanup-cap)"
      ip -4 -o addr show dev eth0 2>/dev/null | awk '{split($4,a,"/"); print a[1]}' || true
    } >/handoff/.cleanup_ip) 2>/dev/null || true
  else
    ip -4 -o addr show dev eth0 2>/dev/null | awk '{split($4,a,"/"); print a[1]}' >/handoff/.cleanup_ip || true
  fi
  if ! (umask 077 && python3 /usr/local/bin/google-cloud-admin-token.py >"${TOKEN_FILE}"); then
    rm -f /handoff/.cleanup_ip /run/google-cloud-cleanup-cap 2>/dev/null || true
    log "ERROR: could not mint an admin token; resources may be left behind."
    exit 0
  fi
  rm -f /handoff/.cleanup_ip /run/google-cloud-cleanup-cap 2>/dev/null || true
  export CLOUDSDK_AUTH_ACCESS_TOKEN_FILE="${TOKEN_FILE}"
  GOOGLE_OAUTH_ACCESS_TOKEN="$(cat "${TOKEN_FILE}")"
  export GOOGLE_OAUTH_ACCESS_TOKEN

  for env_f in /handoff/provision_env.sh /handoff/agent_env.sh; do
    if [ -f "${env_f}" ]; then
      set -a
      # shellcheck disable=SC1090
      . "${env_f}"
      set +a
    fi
  done
  export TF_VAR_project_id="${GOOGLE_CLOUD_PROJECT:-}"
  export TF_VAR_region="${GOOGLE_CLOUD_REGION:-}"
  export TF_VAR_resource_suffix="${RESOURCE_SUFFIX:-}"

  if [ -f /handoff/tfstate/terraform.tfstate ]; then
    log "Running terraform destroy on /handoff/tfstate..."
    rm -rf /tmp/tfstate_cleanup
    cp -R /handoff/tfstate /tmp/tfstate_cleanup
    cp -f /opt/terraform-plugins/.terraform.lock.hcl /tmp/tfstate_cleanup/.terraform.lock.hcl 2>/dev/null || true
    terraform -chdir=/tmp/tfstate_cleanup init -plugin-dir=/opt/terraform-plugins -input=false -no-color >/dev/null 2>&1 || true
    terraform -chdir=/tmp/tfstate_cleanup destroy -auto-approve -input=false -no-color 2>&1 | tail -n 5 >&2 || true
  fi

  if [ -f /provision/cleanup.sh ]; then
    log "Running /provision/cleanup.sh..."
    bash /provision/cleanup.sh 2>&1 | tail -n 20 >&2 || true
  fi

  if [ -f /handoff/api_keys.txt ]; then
    while IFS= read -r key_name; do
      [ -n "${key_name}" ] || continue
      log "Deleting restricted API key ${key_name}..."
      gcloud alpha services api-keys delete "${key_name}" --no-check-existing-usage --project="${GOOGLE_CLOUD_PROJECT:-}" --quiet >/dev/null 2>&1 ||
        gcloud services api-keys delete "${key_name}" --project="${GOOGLE_CLOUD_PROJECT:-}" --quiet >/dev/null 2>&1 || true
    done </handoff/api_keys.txt
  fi

  rm -f "${TOKEN_FILE}"
  log "Shutdown cleanup finished."
  exit 0
}

trap run_cleanup TERM INT

# Configure public DNS before blocking 169.254.169.254/32 (on GCE VMs, Docker's
# 127.0.0.11 forwards DNS queries to 169.254.169.254:53).
printf 'nameserver 8.8.8.8\nnameserver 8.8.4.4\noptions ndots:0\n' >/etc/resolv.conf 2>/dev/null || true

# Block direct access to the host GCE metadata server and register a one-trial capability
# (plus container IP fallback) with the metadata sidecar.
ip route replace unreachable 169.254.169.254/32 2>/dev/null || true
mkdir -p /handoff
CLEANUP_CAP="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
(umask 077 && printf '%s\n' "${CLEANUP_CAP}" >/run/google-cloud-cleanup-cap)
(umask 077 && {
  printf 'cap:%s\n' "${CLEANUP_CAP}"
  ip -4 -o addr show dev eth0 2>/dev/null | awk '{split($4,a,"/"); print a[1]}' || true
} >/handoff/.cleanup_ip) || true
unset CLEANUP_CAP

sleep infinity &
wait $!
