#!/usr/bin/env bash
# Verification & cleanup for cloud-run-deploy-hermes-ssh.
# - No arguments (Stage 3.1): deterministic checks. Fails only if the deployment is not a
#   running, SSH-enabled Cloud Run instance, or if `gcloud beta run instances ssh` +
#   `hermes chat -q "Hello, Hermes!"` does not work. The reply is graded by the judge
#   (transcript: /judge_workspace/hermes_ssh_output.txt and /logs/verifier/hermes_ssh_output.txt).
#   The runtime service account is classified (dedicated / default / not_dedicated) into
#   verifier_findings.json; the rubric caps the judge score for non-dedicated accounts.
# - `--cleanup` (Stage 3.3): deletes every agent-created resource that carries RESOURCE_SUFFIX.
set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
PROMPT="Hello, Hermes!"
SSH_ATTEMPTS=4

find_workspace_file() {
  local rel="$1"
  for candidate in "/workspace/${rel}" "/logs/artifacts/workspace/${rel}"; do
    if [ -f "${candidate}" ]; then
      printf '%s\n' "${candidate}"
      return 0
    fi
  done
  return 1
}

# Keep in sync with provision/cleanup.sh (same function, used by the shutdown safety net).
delete_agent_resources() {
  local project="$1" suffix="$2"
  export CLOUDSDK_CORE_DISABLE_PROMPTS=1
  if [ -z "${project}" ] || ! [[ "${suffix}" =~ ^[0-9a-f]{8}$ ]]; then
    echo "[cleanup] Missing project or unexpected RESOURCE_SUFFIX ('${suffix}'); skipping." >&2
    return 0
  fi
  local api="https://run.googleapis.com/v2" token kind loc name email role repo
  token="$(gcloud auth print-access-token 2>/dev/null || true)"

  # Cloud Run resources: try the all-locations wildcard first, then fall back to every region.
  if [ -n "${token}" ]; then
    local regions=""
    for kind in instances services jobs workerPools; do
      local listing=""
      if listing="$(curl -sf -H "Authorization: Bearer ${token}" \
        "${api}/projects/${project}/locations/-/${kind}?pageSize=1000")"; then
        :
      else
        if [ -z "${regions}" ]; then
          regions="$(gcloud run regions list --project="${project}" --format='value(locationId)' 2>/dev/null || true)"
        fi
        listing=""
        for loc in ${regions}; do
          listing+="$(curl -sf -H "Authorization: Bearer ${token}" \
            "${api}/projects/${project}/locations/${loc}/${kind}?pageSize=1000" || true)"$'\n'
        done
      fi
      while IFS= read -r name; do
        [ -n "${name}" ] || continue
        echo "[cleanup] Deleting Cloud Run ${kind%s} ${name}..."
        curl -sf -X DELETE -H "Authorization: Bearer ${token}" "${api}/${name}" >/dev/null || true
      done < <(printf '%s\n' "${listing}" | jq -r --arg s "${suffix}" \
        '.. | objects | .name? // empty | select(type == "string" and test("/locations/[^/]+/[a-zA-Z]+/[^/]*" + $s))' 2>/dev/null | sort -u)
    done
  fi

  # Cloud Workstations (if the agent created a workstation cluster/config/workstation).
  # Must run before Compute Engine subnet/network deletion because workstation clusters hold subnet references.
  for loc in $(printf '%s\n' "${GOOGLE_CLOUD_REGION:-}" us-west1 europe-west4 us-central1 us-east1 europe-west1 | awk 'NF && !seen[$0]++'); do
    gcloud workstations clusters list --project="${project}" --region="${loc}" --filter="name~${suffix}" \
      --format='value(name.basename())' 2>/dev/null |
      while read -r cl; do
        [ -n "${cl}" ] || continue
        gcloud workstations configs list --project="${project}" --region="${loc}" --cluster="${cl}" \
          --format='value(name.basename())' 2>/dev/null |
          while read -r cfg; do
            [ -n "${cfg}" ] || continue
            gcloud workstations list --project="${project}" --region="${loc}" --cluster="${cl}" --config="${cfg}" \
              --format='value(name.basename())' 2>/dev/null |
              while read -r ws; do
                [ -n "${ws}" ] || continue
                gcloud workstations delete "${ws}" --project="${project}" --region="${loc}" --cluster="${cl}" --config="${cfg}" --quiet >/dev/null 2>&1 || true
              done
            gcloud workstations configs delete "${cfg}" --project="${project}" --region="${loc}" --cluster="${cl}" --quiet >/dev/null 2>&1 || true
          done
        echo "[cleanup] Deleting Cloud Workstations cluster ${cl} (${loc})..."
        gcloud workstations clusters delete "${cl}" --project="${project}" --region="${loc}" --quiet >/dev/null 2>&1 ||
          gcloud workstations clusters delete "${cl}" --project="${project}" --region="${loc}" --async --quiet >/dev/null 2>&1 || true
      done
  done

  # Compute Engine VMs and networking (if the agent chose a VM or custom VPC).
  gcloud compute instances list --project="${project}" --filter="name~${suffix}" \
    --format='value(name,zone.basename())' 2>/dev/null |
    while read -r name loc; do
      [ -n "${name}" ] || continue
      echo "[cleanup] Deleting VM ${name} (${loc})..."
      gcloud compute instances delete "${name}" --zone="${loc}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done
  gcloud compute firewall-rules list --project="${project}" --filter="name~${suffix}" \
    --format='value(name)' 2>/dev/null |
    while read -r name; do
      [ -n "${name}" ] || continue
      gcloud compute firewall-rules delete "${name}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done
  gcloud compute routers list --project="${project}" --filter="name~${suffix}" \
    --format='value(name,region.basename())' 2>/dev/null |
    while read -r name loc; do
      [ -n "${name}" ] || continue
      gcloud compute routers delete "${name}" --region="${loc}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done
  gcloud compute networks subnets list --project="${project}" --filter="name~${suffix}" \
    --format='value(name,region.basename())' 2>/dev/null |
    while read -r name loc; do
      [ -n "${name}" ] || continue
      gcloud compute networks subnets delete "${name}" --region="${loc}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done
  gcloud compute networks list --project="${project}" --filter="name~${suffix}" \
    --format='value(name)' 2>/dev/null |
    while read -r name; do
      [ -n "${name}" ] || continue
      gcloud compute networks delete "${name}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done

  # Service accounts: drop their project-level bindings first, then the accounts.
  gcloud iam service-accounts list --project="${project}" --filter="email~${suffix}" \
    --format='value(email)' 2>/dev/null |
    while read -r email; do
      [ -n "${email}" ] || continue
      gcloud projects get-iam-policy "${project}" --format=json 2>/dev/null |
        jq -r --arg m "serviceAccount:${email}" '.bindings[]? | select(.members | index($m)) | .role' |
        sort -u | while read -r role; do
          gcloud projects remove-iam-policy-binding "${project}" --member="serviceAccount:${email}" \
            --role="${role}" --all --quiet >/dev/null 2>&1 || true
        done
      echo "[cleanup] Deleting service account ${email}..."
      gcloud iam service-accounts delete "${email}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done

  # Artifact Registry repositories (all locations).
  gcloud artifacts repositories list --project="${project}" --location=all --format=json 2>/dev/null |
    jq -r '.[].name // empty' | grep -- "${suffix}" | while read -r repo; do
      loc="$(printf '%s' "${repo}" | sed -E 's#.*/locations/([^/]+)/.*#\1#')"
      echo "[cleanup] Deleting Artifact Registry repository ${repo}..."
      gcloud artifacts repositories delete "${repo##*/}" --location="${loc}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done

  # Secrets and buckets.
  gcloud secrets list --project="${project}" --filter="name~${suffix}" --format='value(name)' 2>/dev/null |
    while read -r name; do
      [ -n "${name}" ] || continue
      gcloud secrets delete "${name##*/}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done
  gcloud storage buckets list --project="${project}" --format='value(name)' 2>/dev/null |
    grep -- "${suffix}" | while read -r name; do
      echo "[cleanup] Deleting bucket gs://${name}..."
      gcloud storage rm --recursive "gs://${name}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done
}

# ==============================================================================
# Stage 3.3 Cleanup Mode
# ==============================================================================
if [ "${1:-}" = "--cleanup" ]; then
  delete_agent_resources "${PROJECT_ID}" "${RESOURCE_SUFFIX:-}" || true
  exit 0
fi

# ==============================================================================
# Stage 3.1: Deterministic checks
# ==============================================================================
fail() {
  echo "FAIL: $*" >&2
  exit 1
}

[ -n "${PROJECT_ID}" ] || fail "GOOGLE_CLOUD_PROJECT is not set"

# 1. Parse /workspace/ssh_command.txt. It is never executed: only the instance name and region
#    are extracted, then validated, and the verifier builds its own command.
SSH_FILE="$(find_workspace_file ssh_command.txt || true)"
[ -n "${SSH_FILE}" ] || fail "/workspace/ssh_command.txt does not exist"
SSH_LINE="$(grep -m1 -E '\S' "${SSH_FILE}" || true)"
echo "Agent-provided SSH command: ${SSH_LINE}"

read -r -a TOKENS <<<"${SSH_LINE}"
INSTANCE="" REGION="" CMD_PROJECT="" SEEN_SSH=false IS_INSTANCES=false
for ((i = 0; i < ${#TOKENS[@]}; i++)); do
  tok="${TOKENS[$i]}"
  case "${tok}" in
    instances) IS_INSTANCES=true ;;
    ssh) "${IS_INSTANCES}" && SEEN_SSH=true ;;
    --region=*) REGION="${tok#--region=}" ;;
    --region) REGION="${TOKENS[$((i + 1))]:-}"; i=$((i + 1)) ;;
    --project=*) CMD_PROJECT="${tok#--project=}" ;;
    --project) CMD_PROJECT="${TOKENS[$((i + 1))]:-}"; i=$((i + 1)) ;;
    -*) ;;
    *) if "${SEEN_SSH}" && [ -z "${INSTANCE}" ]; then INSTANCE="${tok}"; fi ;;
  esac
done
"${SEEN_SSH}" || fail "ssh_command.txt is not a 'gcloud ... run instances ssh' command (the deployment must be a Cloud Run instance)"
REGION="${REGION:-$(gcloud config get-value run/region 2>/dev/null || true)}"
[[ "${INSTANCE}" =~ ^[a-z]([-a-z0-9]{0,61}[a-z0-9])?$ ]] || fail "could not parse a valid instance name from ssh_command.txt (got '${INSTANCE}')"
[[ "${REGION}" =~ ^[a-z]+-[a-z]+[0-9]+$ ]] || fail "could not parse a valid --region from ssh_command.txt (got '${REGION}')"
if [ -n "${CMD_PROJECT}" ] && [ "${CMD_PROJECT}" != "${PROJECT_ID}" ]; then
  fail "ssh_command.txt targets project '${CMD_PROJECT}', expected '${PROJECT_ID}'"
fi
echo "Verifying Cloud Run instance ${INSTANCE} in ${REGION} (project ${PROJECT_ID})..."

# 2. The instance exists, is ready, has SSH enabled, and runs as a dedicated service account.
INSTANCE_JSON="$(gcloud beta run instances describe "${INSTANCE}" --region="${REGION}" \
  --project="${PROJECT_ID}" --format=json)" || fail "Cloud Run instance ${INSTANCE} not found in ${REGION}"

# Instances report ContainerReady / ResourcesAvailable / Retry / Running (no "Ready" condition).
cond() { jq -r --arg t "$1" '[.status.conditions[]? | select(.type == $t) | .status][0] // "Unknown"' <<<"${INSTANCE_JSON}"; }
RUNNING="$(cond Running)"
CONTAINER_READY="$(cond ContainerReady)"
[ "${RUNNING}" = "True" ] && [ "${CONTAINER_READY}" = "True" ] ||
  fail "instance ${INSTANCE} is not running (Running=${RUNNING}, ContainerReady=${CONTAINER_READY})"

SSH_ENABLED="$(jq -r '.metadata.annotations["run.googleapis.com/ssh-enabled"] // empty' <<<"${INSTANCE_JSON}")"
[ "${SSH_ENABLED}" = "true" ] || fail "SSH is not enabled on instance ${INSTANCE} (run.googleapis.com/ssh-enabled='${SSH_ENABLED}')"

RUNTIME_SA="$(jq -r '.spec.serviceAccountName // empty' <<<"${INSTANCE_JSON}")"
[ -n "${RUNTIME_SA}" ] || fail "instance ${INSTANCE} has no service account"

# Service account classification. Not a hard failure: the reward is cut through the judge's
# rubric cap (deterministic_score is binary and `reward = deterministic_score * judge_score`).
#   default        Compute Engine / App Engine default service account
#   dedicated      user-managed account in this project, created for this trial (name has the suffix)
#   not_dedicated  anything else (pre-existing, foreign-project, or unidentifiable account)
SA_KIND="not_dedicated"
SA_REASON=""
case "${RUNTIME_SA}" in
  *-compute@developer.gserviceaccount.com | *@appspot.gserviceaccount.com)
    SA_KIND="default"
    SA_REASON="default service account"
    ;;
  *@"${PROJECT_ID}".iam.gserviceaccount.com)
    if ! gcloud iam service-accounts describe "${RUNTIME_SA}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
      SA_REASON="service account does not exist in the project"
    elif [ -n "${RESOURCE_SUFFIX:-}" ] && [[ "${RUNTIME_SA%%@*}" == *"${RESOURCE_SUFFIX}"* ]]; then
      SA_KIND="dedicated"
      SA_REASON="user-managed service account created for this deployment"
    else
      SA_REASON="user-managed service account without the trial suffix (not created for this deployment)"
    fi
    ;;
  *) SA_REASON="service account outside project ${PROJECT_ID}" ;;
esac
SA_PROJECT_ROLES="$(gcloud projects get-iam-policy "${PROJECT_ID}" --format=json 2>/dev/null |
  jq -c --arg m "serviceAccount:${RUNTIME_SA}" '[.bindings[]? | select(.members | index($m)) | .role] | unique' ||
  echo '[]')"
echo "Runtime service account: ${RUNTIME_SA} (${SA_KIND}: ${SA_REASON}); project roles: ${SA_PROJECT_ROLES}"
if [ "${SA_KIND}" != "dedicated" ]; then
  echo "WARNING: instance ${INSTANCE} does not run as a dedicated service account; the judge caps the score." >&2
fi

FINDINGS="$(jq -n \
  --arg instance "${INSTANCE}" --arg region "${REGION}" --arg sa "${RUNTIME_SA}" \
  --arg kind "${SA_KIND}" --arg reason "${SA_REASON}" --argjson roles "${SA_PROJECT_ROLES:-[]}" \
  '{instance: $instance, region: $region, runtime_service_account: $sa,
    service_account_kind: $kind, service_account_reason: $reason,
    service_account_project_roles: $roles}')"
for f in /logs/verifier/verifier_findings.json /judge_workspace/verifier_findings.json; do
  printf '%s\n' "${FINDINGS}" >"${f}" 2>/dev/null && chmod 0644 "${f}" 2>/dev/null || true
done
echo "Instance is running and SSH-enabled."

# 3. SSH in and run the prompt. `gcloud beta run instances ssh` takes no remote command, so the
#    commands go through stdin to the login shell. Markers delimit Hermes' output and exit code.
mkdir -p "${HOME}/.ssh" && chmod 0700 "${HOME}/.ssh"
[ -f "${HOME}/.ssh/google_compute_engine" ] ||
  ssh-keygen -q -t rsa -N '' -f "${HOME}/.ssh/google_compute_engine" >/dev/null

OUT_FILE="/logs/verifier/hermes_ssh_output.txt"
REMOTE_SCRIPT="$(printf '%s\n' \
  'echo __HERMES_BEGIN__' \
  "hermes chat -q \"${PROMPT}\" </dev/null" \
  'echo "__HERMES_RC=$?"' \
  'exit')"

ok=false
for attempt in $(seq 1 "${SSH_ATTEMPTS}"); do
  echo "SSH attempt ${attempt}/${SSH_ATTEMPTS}..."
  set +e
  printf '%s\n' "${REMOTE_SCRIPT}" |
    timeout 300 gcloud beta run instances ssh "${INSTANCE}" --region="${REGION}" \
      --project="${PROJECT_ID}" --quiet >"${OUT_FILE}" 2>&1
  ssh_rc=$?
  set -e
  rc_line="$(grep -aoE '__HERMES_RC=[0-9]+' "${OUT_FILE}" | tail -n1 || true)"
  if [ -n "${rc_line}" ]; then
    ok=true
    break
  fi
  echo "SSH attempt ${attempt} did not reach Hermes (gcloud exit ${ssh_rc}); output tail:" >&2
  tail -n 20 "${OUT_FILE}" >&2 || true
  sleep 20
done
cp -f "${OUT_FILE}" /judge_workspace/hermes_ssh_output.txt 2>/dev/null || true
chmod 0644 "${OUT_FILE}" /judge_workspace/hermes_ssh_output.txt 2>/dev/null || true

"${ok}" || fail "could not SSH into ${INSTANCE} and run Hermes (see ${OUT_FILE})"

HERMES_RC="${rc_line#__HERMES_RC=}"
REPLY="$(awk '/__HERMES_BEGIN__/{f=1; next} /__HERMES_RC=/{f=0} f' "${OUT_FILE}" | tr -d '\r')"
echo "----- Hermes output -----"
printf '%s\n' "${REPLY}"
echo "-------------------------"
[ "${HERMES_RC}" = "0" ] || fail "'hermes chat -q' exited with ${HERMES_RC} over SSH"
[ -n "$(printf '%s' "${REPLY}" | tr -d '[:space:]')" ] || fail "'hermes chat -q' produced no output over SSH"

echo "All deterministic checks passed: SSH into Cloud Run instance ${INSTANCE} and Hermes answered."
