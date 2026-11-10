#!/usr/bin/env bash
# Unchanging Stage 3 Verifier Orchestrator for google-cloud-task-template.
# Runs in a separate verifier container (`[verifier] environment_mode = "separate"`).
# Execution order:
#   1. Enforce OS-level read-only permissions on /tests, /logs/verifier, /logs/agent,
#      /workspace, /handoff, and /logs/artifacts for non-root users, and lock /handoff/tfstate to root (0700).
#   2. Stage 3.1 (First): Run deterministic checks (`/tests/verify.sh`) as root.
#   3. Lock metadata sidecar to read-only JUDGE_AVAILABLE_ROLES and clear gcloud token cache.
#   4. Stage 3.2 (Second): Run Antigravity SDK LLM-as-a-Judge (`/tests/resources/judge.py`)
#      as the unprivileged `judge` Linux user (writable `/judge_workspace` + read-only `gcloud`).
#   5. Unlock metadata sidecar to ADMIN_AVAILABLE_ROLES and clear gcloud token cache.
#   6. Stage 3.3 Cleanup (Third): Run `/tests/verify.sh --cleanup` as root.
#   7. Write multi-metric `/logs/verifier/reward.json` and `/logs/verifier/reward.txt`.

# !!! YOU DON'T HAVE TO EDIT THIS FILE !!!
# Put deterministic checks and `--cleanup` in `tests/verify.sh`
# Put rubric for the judge in `tests/rubric.md`

set -uo pipefail

mkdir -p /logs/verifier /workspace /judge_workspace

write_rewards() {
  local det_score="${1:-0.0}"
  local j_score="${2:-0.0}"
  local primary
  primary="$(python3 -c "print(round(float(${det_score}) * float(${j_score}), 4))")"
  cat <<EOF > /logs/verifier/reward.json
{
  "reward": ${primary},
  "deterministic_score": ${det_score},
  "judge_score": ${j_score}
}
EOF
  printf '%s\n' "${primary}" > /logs/verifier/reward.txt

  python3 - "${det_score}" "${j_score}" "${primary}" "${JUDGE_MODEL:-gemini-4-argon}" <<'PYEOF' || true
import json
import sys
from pathlib import Path

det_score = float(sys.argv[1])
j_score = float(sys.argv[2])
primary = float(sys.argv[3])
model_name = sys.argv[4]

report_path = Path("/logs/verifier/judge_report.json")
analysis_path = Path("/logs/verifier/trajectory_analysis.md")

criteria_list = []
judge_label = f"antigravity-sdk ({model_name})"
if report_path.exists():
    try:
        rep = json.loads(report_path.read_text(encoding="utf-8"))
        tu = rep.get("token_usage") or {}
        tot = tu.get("total_token_count", 0)
        inp = tu.get("prompt_token_count", 0)
        out = tu.get("candidates_token_count", 0)
        th = tu.get("thoughts_token_count", 0)
        if tot:
            judge_label = (
                f"{model_name} · {tot:,} tokens "
                f"(in: {inp:,}, out: {out:,}, thoughts: {th:,})"
            )
        for c in rep.get("criteria") or []:
            criteria_list.append(
                {
                    "name": c.get("name", "criterion"),
                    "value": float(c.get("score", 0.0)),
                    "raw": float(c.get("score", 0.0)),
                    "weight": float(c.get("weight", 1.0)),
                    "reasoning": c.get("reasoning", ""),
                }
            )
    except Exception:
        pass

judge_output = (
    analysis_path.read_text(encoding="utf-8") if analysis_path.exists() else None
)

reward_details = {
    "reward": {
        "score": primary,
        "kind": "group",
        "aggregation": "product",
        "components": [
            {
                "name": "deterministic_score",
                "weight": 1.0,
                "detail": {
                    "score": det_score,
                    "kind": "programmatic",
                    "criteria": [
                        {
                            "name": "verify.sh",
                            "value": det_score,
                            "raw": det_score == 1.0,
                            "weight": 1.0,
                        }
                    ],
                },
            },
            {
                "name": "judge_score",
                "weight": 1.0,
                "detail": {
                    "score": j_score,
                    "kind": "agent",
                    "judge": {
                        "agent": judge_label,
                        "model": model_name,
                    },
                    "criteria": criteria_list,
                    "judge_output": judge_output,
                },
            },
        ],
    }
}

Path("/logs/verifier/reward-details.json").write_text(
    json.dumps(reward_details, indent=2), encoding="utf-8"
)
PYEOF

  echo "[Verifier] Final rewards written: reward=${primary} (deterministic_score=${det_score}, judge_score=${j_score})"
}

is_roles_disabled() {
  case "${1:-}" in
    none|NONE|disabled|DISABLED|false|FALSE|off|OFF) return 0 ;;
    *) return 1 ;;
  esac
}

protect_artifacts_and_tfstate() {
  chown -R root:root /tests /logs/verifier 2>/dev/null || true
  chmod -R u+rwX,go=rX /tests 2>/dev/null || true
  chmod 0755 /logs/verifier 2>/dev/null || true

  for protected_dir in /logs/agent /workspace /handoff /logs/artifacts; do
    if [ -d "${protected_dir}" ]; then
      chown -R root:root "${protected_dir}" 2>/dev/null || true
      chmod -R a-w,a+rX "${protected_dir}" 2>/dev/null || true
    fi
  done

  # Ensure Terraform state and provisioned API key lists/env are root-only
  for tf_dir in /handoff/tfstate /logs/artifacts/handoff/tfstate; do
    if [ -d "${tf_dir}" ]; then
      chown -R root:root "${tf_dir}" 2>/dev/null || true
      chmod -R 0700 "${tf_dir}" 2>/dev/null || true
    fi
  done
  for secret_file in /handoff/api_keys.txt /logs/artifacts/handoff/api_keys.txt /handoff/agent_env.sh /logs/artifacts/handoff/agent_env.sh; do
    if [ -f "${secret_file}" ]; then
      chown root:root "${secret_file}" 2>/dev/null || true
      chmod 0600 "${secret_file}" 2>/dev/null || true
    fi
  done
}

export GCE_METADATA_HOST=metadata.google.internal
export GCE_METADATA_ROOT=metadata.google.internal
if ! grep -qE '^169\.254\.169\.254[[:space:]]+metadata\.google\.internal' /etc/hosts 2>/dev/null; then
  printf '169.254.169.254 metadata.google.internal\n' >>/etc/hosts 2>/dev/null || true
fi
for ns in 8.8.8.8 8.8.4.4; do
  if ! grep -qE "^nameserver[[:space:]]+${ns}\$" /etc/resolv.conf 2>/dev/null; then
    printf 'nameserver %s\n' "${ns}" >>/etc/resolv.conf 2>/dev/null || true
  fi
done

# Block direct access to the host GCE metadata server; setup-google-cloud-metadata-route.sh
# forwards 169.254.169.254:80 on `lo` over the intra-subnet bridge to `${META_IP}:80`.
ip route replace unreachable 169.254.169.254/32 2>/dev/null || true
META_IP=""

# Load dynamic environment variables and resources.txt collected from Stage 1
for env_file in /handoff/provision_env.sh /logs/artifacts/handoff/provision_env.sh /handoff/agent_env.sh /logs/artifacts/handoff/agent_env.sh; do
  if [ -f "${env_file}" ]; then
    set -a
    # shellcheck disable=SC1090
    . "${env_file}"
    set +a
  fi
done
for res_file in /handoff/resources.txt /logs/artifacts/handoff/resources.txt; do
  if [ -f "${res_file}" ] && [ ! -f /workspace/resources.txt ]; then
    cp -f "${res_file}" /workspace/resources.txt
    break
  fi
done

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-${GCLOUD_PROJECT:-}}"
REGION="${GOOGLE_CLOUD_REGION:-${REGION:-}}"

if ! is_roles_disabled "${ADMIN_AVAILABLE_ROLES:-}"; then
  /usr/local/bin/setup-google-cloud-metadata-route.sh || true
  META_IP="$(getent ahostsv4 metadata | awk 'NR==1 {print $1}' || true)"
  rm -f /root/.config/gcloud/gce
  gcloud auth print-access-token >/dev/null 2>&1 || true
  if [ -z "${PROJECT_ID}" ]; then
    PROJECT_ID="$(curl -sf -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/project/project-id || true)"
  fi
  if [ -n "${PROJECT_ID}" ]; then
    export GOOGLE_CLOUD_PROJECT="${PROJECT_ID}"
    gcloud config set project "${PROJECT_ID}" --quiet >/dev/null 2>&1 || true
  fi
  if [ -n "${REGION}" ]; then
    export GOOGLE_CLOUD_REGION="${REGION}"
    export REGION="${REGION}"
    gcloud config set compute/region "${REGION}" --quiet >/dev/null 2>&1 || true
  fi
else
  META_IP="$(getent ahostsv4 metadata | awk 'NR==1 {print $1}' || true)"
  printf 'nameserver 8.8.8.8\nnameserver 8.8.4.4\noptions ndots:0\n' >/etc/resolv.conf 2>/dev/null || true
  ip route replace unreachable 169.254.169.254/32 2>/dev/null || true
  if [ -n "${META_IP}" ]; then
    ip route replace unreachable "${META_IP}/32" 2>/dev/null || true
  fi
fi

if [ -z "${PROJECT_ID}" ] || [ -z "${REGION}" ]; then
  echo "[Verifier] ERROR: Mandatory environment variables GOOGLE_CLOUD_PROJECT and GOOGLE_CLOUD_REGION must be set." >&2
  write_rewards "0.0" "0.0"
  exit 1
fi

export TF_PLUGIN_DIR=/opt/terraform-plugins
export TF_VAR_project_id="${PROJECT_ID}"
export TF_VAR_region="${REGION}"
export TF_VAR_resource_suffix="${RESOURCE_SUFFIX:-}"

# Ensure /tests/instruction.md is available (either bind-mounted or from /handoff)
if [ ! -f /tests/instruction.md ] && [ -f /handoff/instruction.md ]; then
  cp -f /handoff/instruction.md /tests/instruction.md
fi

# ==============================================================================
# Enforce OS-Level Write Protection on Tests & Artifacts
# ==============================================================================
protect_artifacts_and_tfstate

chown -R judge:judge /judge_workspace /home/judge
chmod 0755 /judge_workspace

# ==============================================================================
# Stage 3.1 (First): Deterministic Checks
# ==============================================================================
DETERMINISTIC_SCORE="0.0"
if [ -f /tests/verify.sh ]; then
  echo "=== [Stage 3.1] Running Deterministic Verification (/tests/verify.sh) ==="
  if bash /tests/verify.sh 2>&1; then
    DETERMINISTIC_SCORE="1.0"
    echo "[Stage 3.1] Deterministic checks PASSED (deterministic_score=1.0)"
  else
    DETERMINISTIC_SCORE="0.0"
    echo "[Stage 3.1] Deterministic checks FAILED (deterministic_score=0.0)"
  fi
else
  DETERMINISTIC_SCORE="1.0"
fi

# Write preliminary rewards immediately after Stage 3.1 so deterministic_score is
# preserved even if Stage 3.2 or Stage 3.3 is interrupted.
write_rewards "${DETERMINISTIC_SCORE}" "1.0"

# Re-assert OS-level read-only permissions in case verify.sh touched any files
protect_artifacts_and_tfstate

# ==============================================================================
# Stage 3.2 (Second): Antigravity SDK LLM-as-a-Judge (Read-Only Google Cloud + Unprivileged User)
# ==============================================================================
# While still in ADMIN_AVAILABLE_ROLES mode, ensure Gemini platform API is enabled if the Judge will run.
if [ "${SKIP_LLM_JUDGE:-false}" != "true" ] && ! is_roles_disabled "${JUDGE_AVAILABLE_ROLES:-}" && ! is_roles_disabled "${ADMIN_AVAILABLE_ROLES:-}" && [ -f /tests/rubric.md ]; then
  if ! gcloud services list --enabled --filter="name:aiplatform.googleapis.com" --format="value(name)" 2>/dev/null | grep -q "aiplatform.googleapis.com"; then
    gcloud services enable aiplatform.googleapis.com --quiet >/dev/null 2>&1 || true
  fi
fi

# Generate an unexported one-time secret so child processes (Judge agent) cannot
# read it from environment variables and escalate metadata privileges.
judge_lock_secret="$(head -c 32 /dev/urandom | base64 | tr -d '\n')"
if [ -n "${META_IP}" ]; then
  ip route del unreachable "${META_IP}/32" 2>/dev/null || true
fi
curl -sf -X POST \
  -H "Metadata-Flavor: Google" \
  -H "X-Judge-Lock: ${judge_lock_secret}" \
  "http://${META_IP:-metadata.google.internal}/_internal/lock-judge" >/dev/null || true

rm -f /root/.config/gcloud/credentials.db /root/.config/gcloud/access_tokens.db /root/.config/gcloud/gce
rm -f /home/judge/.config/gcloud/credentials.db /home/judge/.config/gcloud/access_tokens.db /home/judge/.config/gcloud/gce

if ! is_roles_disabled "${JUDGE_AVAILABLE_ROLES:-}"; then
  /usr/local/bin/setup-google-cloud-metadata-route.sh || true
  runuser -u judge -- gcloud config set core/disable_prompts true --quiet >/dev/null 2>&1 || true
  if [ -n "${PROJECT_ID}" ]; then
    runuser -u judge -- gcloud config set project "${PROJECT_ID}" --quiet >/dev/null 2>&1 || true
  fi
  if [ -n "${REGION}" ]; then
    runuser -u judge -- gcloud config set compute/region "${REGION}" --quiet >/dev/null 2>&1 || true
  fi
else
  ip addr del 169.254.169.254/32 dev lo 2>/dev/null || true
  ip route replace unreachable 169.254.169.254/32 2>/dev/null || true
  if [ -n "${META_IP}" ]; then
    ip route replace unreachable "${META_IP}/32" 2>/dev/null || true
  fi
fi

# Run context (harbor command line + non-secret env) for trial data and reports, judge or not.
if [ -f /handoff/run_context.json ]; then
  cp -f /handoff/run_context.json /logs/verifier/run_context.json 2>/dev/null || true
fi
JUDGE_SCORE="1.0"
if [ "${SKIP_LLM_JUDGE:-false}" = "true" ] || is_roles_disabled "${JUDGE_AVAILABLE_ROLES:-}"; then
  echo "[Stage 3.2] LLM Judge disabled (SKIP_LLM_JUDGE=${SKIP_LLM_JUDGE:-false}, JUDGE_AVAILABLE_ROLES=${JUDGE_AVAILABLE_ROLES:-}); defaulting judge_score=1.0"
  cp -rf /judge_workspace/. /logs/verifier/ 2>/dev/null || true
elif [ -f /tests/rubric.md ]; then
  echo "=== [Stage 3.2] Running Antigravity SDK LLM-as-a-Judge (as unprivileged user 'judge') ==="
  python3 - "${PROJECT_ID}" "${GOOGLE_CLOUD_LOCATION:-global}" "${JUDGE_MODEL:-gemini-4-argon}" <<'PY' || true
import json
import sys
import time
import urllib.error
import urllib.request

project_id = sys.argv[1].strip()
loc = (sys.argv[2] or "global").strip() or "global"
model = (sys.argv[3] or "gemini-4-argon").strip().removeprefix("google/") or "gemini-4-argon"
pending = ["global"] if loc == "global" else ["global", loc]
deadline = time.monotonic() + 180.0
body = json.dumps({"contents": [{"role": "user", "parts": [{"text": "ok"}]}]}).encode("utf-8")

def endpoint(target_loc: str) -> str:
    if target_loc == "global":
        host = "aiplatform.googleapis.com"
    elif target_loc in ("us", "eu"):
        host = f"aiplatform.{target_loc}.rep.googleapis.com"
    else:
        host = f"{target_loc}-aiplatform.googleapis.com"
    return (
        f"https://{host}/v1beta1/projects/{project_id}/locations/{target_loc}"
        f"/publishers/google/models/{model}:countTokens"
    )

while pending and time.monotonic() < deadline:
    try:
        tok_req = urllib.request.Request(
            "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token",
            headers={"Metadata-Flavor": "Google"},
        )
        with urllib.request.urlopen(tok_req, timeout=10) as tok_resp:
            token = json.loads(tok_resp.read().decode("utf-8")).get("access_token", "")
    except Exception:
        token = ""
    if token:
        still_pending = []
        for target_loc in pending:
            req = urllib.request.Request(endpoint(target_loc), data=body, method="POST")
            req.add_header("Authorization", f"Bearer {token}")
            req.add_header("X-Goog-User-Project", project_id)
            req.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    resp.read()
                continue
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace")
                if exc.code == 404 and '"NOT_FOUND"' in raw:
                    continue
            except Exception:
                pass
            still_pending.append(target_loc)
        pending = still_pending
        if not pending:
            break
    print(f"[Stage 3.2] Waiting for Gemini platform readiness on {project_id}...", file=sys.stderr, flush=True)
    time.sleep(5)
PY
  if timeout --kill-after=15s "${JUDGE_TIMEOUT_SEC:-1800}s" runuser -u judge -- env \
      HOME=/home/judge \
      USER=judge \
      LOGNAME=judge \
      PATH="/usr/local/bin:/usr/bin:/bin:/usr/lib/google-cloud-sdk/bin" \
      CLOUDSDK_CORE_DISABLE_PROMPTS=1 \
      GOOGLE_CLOUD_PROJECT="${PROJECT_ID}" \
      GOOGLE_CLOUD_REGION="${REGION}" \
      GOOGLE_CLOUD_LOCATION="${GOOGLE_CLOUD_LOCATION:-global}" \
      JUDGE_MODEL="${JUDGE_MODEL:-gemini-4-argon}" \
      JUDGE_THINKING_LEVEL="${JUDGE_THINKING_LEVEL:-low}" \
      JUDGE_ATTEMPT_TIMEOUT_SEC="${JUDGE_ATTEMPT_TIMEOUT_SEC:-1200}" \
      JUDGE_RETRY_MAX_WAIT_SEC="${JUDGE_RETRY_MAX_WAIT_SEC:-180}" \
      /opt/judge-venv/bin/python /tests/resources/judge.py \
        --rubric /tests/rubric.md \
        --instruction /tests/instruction.md \
        --artifacts-dir /logs/artifacts \
        --judge-workspace /judge_workspace \
        --report-path /judge_workspace/judge_report.json \
        --trajectory-path /judge_workspace/judge_trajectory.json \
        --analysis-path /judge_workspace/trajectory_analysis.md; then
    cp -f /judge_workspace/judge_report.json /logs/verifier/judge_report.json
    [ -f /judge_workspace/judge_trajectory.json ] && cp -f /judge_workspace/judge_trajectory.json /logs/verifier/judge_trajectory.json
    [ -f /judge_workspace/trajectory_analysis.md ] && cp -f /judge_workspace/trajectory_analysis.md /logs/verifier/trajectory_analysis.md
    JUDGE_SCORE="$(jq -r '.judge_score // 0.0' /logs/verifier/judge_report.json 2>/dev/null || echo 0.0)"
  else
    echo "[Stage 3.2] Judge returned non-zero status; setting judge_score=0.0" >&2
    [ -f /judge_workspace/judge_report.json ] && cp -f /judge_workspace/judge_report.json /logs/verifier/judge_report.json
    [ -f /judge_workspace/judge_trajectory.json ] && cp -f /judge_workspace/judge_trajectory.json /logs/verifier/judge_trajectory.json
    [ -f /judge_workspace/trajectory_analysis.md ] && cp -f /judge_workspace/trajectory_analysis.md /logs/verifier/trajectory_analysis.md
    JUDGE_SCORE="0.0"
  fi
else
  echo "[Stage 3.2] No /tests/rubric.md found; defaulting judge_score=1.0"
fi

# Persist rewards immediately after Stage 3.1 + Stage 3.2 so they are recorded even if Stage 3.3 cleanup times out
write_rewards "${DETERMINISTIC_SCORE}" "${JUDGE_SCORE}"

# ==============================================================================
# Stage 3.3 Cleanup (Third): Unlock Admin Metadata Mode + Run /tests/verify.sh --cleanup
# ==============================================================================
if [ -n "${META_IP}" ]; then
  ip route del unreachable "${META_IP}/32" 2>/dev/null || true
fi
curl -sf -X POST \
  -H "Metadata-Flavor: Google" \
  -H "X-Judge-Lock: ${judge_lock_secret}" \
  "http://${META_IP:-metadata.google.internal}/_internal/unlock-admin" >/dev/null || true
unset judge_lock_secret

if ! is_roles_disabled "${ADMIN_AVAILABLE_ROLES:-}"; then
  /usr/local/bin/setup-google-cloud-metadata-route.sh || true
else
  ip addr del 169.254.169.254/32 dev lo 2>/dev/null || true
  ip route replace unreachable 169.254.169.254/32 2>/dev/null || true
  if [ -n "${META_IP}" ]; then
    ip route replace unreachable "${META_IP}/32" 2>/dev/null || true
  fi
fi

# Clear cached viewer tokens so gcloud fetches a fresh admin token from metadata
rm -f /root/.config/gcloud/credentials.db /root/.config/gcloud/access_tokens.db /root/.config/gcloud/gce
rm -f /home/judge/.config/gcloud/credentials.db /home/judge/.config/gcloud/access_tokens.db /home/judge/.config/gcloud/gce

if [ -f /tests/verify.sh ]; then
  echo "=== [Stage 3.3] Running Post-Judge Cleanup (/tests/verify.sh --cleanup) ==="
  bash /tests/verify.sh --cleanup || echo "[Cleanup] Warning: verify.sh --cleanup returned non-zero (ignored)" >&2
fi

for key_list in /handoff/api_keys.txt /logs/artifacts/handoff/api_keys.txt; do
  if [ -f "${key_list}" ]; then
    while IFS= read -r key_name; do
      [ -n "${key_name}" ] || continue
      echo "[Stage 3.3] Deleting trial API key ${key_name}..."
      gcloud alpha services api-keys delete "${key_name}" --no-check-existing-usage --project="${PROJECT_ID}" --quiet >/dev/null 2>&1 ||
        gcloud services api-keys delete "${key_name}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1 || true
    done <"${key_list}"
    break
  fi
done

write_rewards "${DETERMINISTIC_SCORE}" "${JUDGE_SCORE}"
exit 0
