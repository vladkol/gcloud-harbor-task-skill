#!/usr/bin/env python3
"""Run Harbor Google Cloud evaluation tasks in Google Cloud Build across a sandbox project pool.

Features:
- Zero third-party Python dependencies (Python 3.10+ stdlib only; talks to Google Cloud via `gcloud`).
- Bootstraps the Harbor worker project:
  1. Jobs GCS bucket (`--bucket`, default `harbor-jobs-{project_id}`).
  2. Cloud Build Service Account (`--service-account`, default `harbor-cloud-build-runner`) with:
     - minimal Cloud Build roles on the worker project (`roles/logging.logWriter`, `roles/serviceusage.serviceUsageConsumer`),
     - write access on the jobs bucket (`roles/storage.objectAdmin`, `roles/storage.legacyBucketReader`),
     - `roles/editor` + `roles/iam.securityAdmin` on all `--sandbox-project` projects,
     - `roles/iam.serviceAccountTokenCreator` + `roles/iam.serviceAccountUser` granted to the current user.
- Stages task directories, local `--plugin` folders (job-level agent plugins), local `--skill` folders,
  and `--mcp-config` files into content-addressed tarballs in `gs://<bucket>/staging/<sha256>.tar.gz`.
- Schedules one Cloud Build build per trial, rotating across the `--sandbox-project` pool (up to N sandbox
  projects in parallel), polling build status at most once every 30 seconds without streaming build logs.
- Copies each build's Harbor job folder (`jobs/JOB_ID`) to `gs://<bucket>/jobs/$BUILD_ID` on exit (success or failure).
- Assembles multi-trial runs into a unified Harbor job directory (`jobs/<job_name>/` and `gs://<bucket>/jobs/<job_name>__<short_id>/`)
  with aggregated `result.json` stats (`metrics`, `pass_at_k`, `reward_stats`, `exception_stats`, token/cost totals)
  compatible with `harbor view`.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

DEFAULT_SA_NAME = "harbor-cloud-build-runner"
DEFAULT_REGION = "us-central1"
MIN_POLL_INTERVAL_SEC = 30
_SHORTUUID_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def generate_gcs_job_name(local_job_name: str, length: int = 7) -> str:
    """Return a globally unique GCS job directory name `<local_job_name>__<short_id>`."""
    suffix = "".join(secrets.choice(_SHORTUUID_ALPHABET) for _ in range(length))
    return f"{local_job_name.rstrip('_-')}__{suffix}"


WORKER_PROJECT_APIS = (
    "cloudbuild.googleapis.com",
    "storage.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "sts.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "logging.googleapis.com",
    "serviceusage.googleapis.com",
)
SANDBOX_PROJECT_APIS = (
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "sts.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "serviceusage.googleapis.com",
    "apikeys.googleapis.com",
    "developerknowledge.googleapis.com",
    "policytroubleshooter.googleapis.com",
    "aiplatform.googleapis.com",
)
WORKER_SA_ROLES = (
    "roles/logging.logWriter",
    "roles/serviceusage.serviceUsageConsumer",
)
SANDBOX_SA_ROLES = (
    "roles/editor",
    "roles/iam.securityAdmin",
)
BUCKET_SA_ROLES = (
    "roles/storage.objectAdmin",
    "roles/storage.legacyBucketReader",
)
USER_ON_SA_ROLES = (
    "roles/iam.serviceAccountTokenCreator",
    "roles/iam.serviceAccountUser",
)
FORWARDED_ENV_KEYS = (
    "AGY_ADC_AUTH",
    "AGENT_GEMINI_PLATFORM_INFERENCE",
    "GOOGLE_GENAI_USE_ENTERPRISE",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "JUDGE_TIMEOUT_SEC",
    "JUDGE_ATTEMPT_TIMEOUT_SEC",
    "GOOGLE_MCP_SERVERS",
    "OPERATOR_AGENT_PROJECT",
    "HARBOR_MORE_INSTRUCTIONS",
    "GOOGLE_TASK_RUNNER_SA",
    "GOOGLE_CLOUD_LOCATION",
    "JUDGE_MODEL",
    "JUDGE_THINKING_LEVEL",
    "JUDGE_RETRY_MAX_WAIT_SEC",
    "SKIP_LLM_JUDGE",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
)
EXCLUDED_STAGE_NAMES = {
    ".git",
    "__pycache__",
    ".DS_Store",
    ".venv",
    ".ruff_cache",
    ".pytest_cache",
    ".mypy_cache",
    ".tox",
    ".nox",
    ".terraform",
}
TERMINAL_BUILD_STATUSES = {
    "SUCCESS",
    "FAILURE",
    "INTERNAL_ERROR",
    "TIMEOUT",
    "CANCELLED",
    "EXPIRED",
}
DEFAULT_MACHINE_TYPE = "E2_HIGHCPU_8"
VALID_CLOUDBUILD_MACHINE_TYPES = (
    "UNSPECIFIED",
    "N1_HIGHCPU_8",
    "N1_HIGHCPU_32",
    "E2_HIGHCPU_8",
    "E2_HIGHCPU_32",
    "E2_MEDIUM",
    "E2_STANDARD_2",
)

CLOUDBUILD_STEP_SCRIPT = """#!/usr/bin/env bash
set -euo pipefail

exec > >(tee -a /tmp/cloud_build_step.log) 2>&1

# Always copy /workspace/jobs/$BUILD_ID content to gs://$JOBS_BUCKET/jobs/$BUILD_ID on exit
upload_job_results() {
  local rc=$?
  if [ -n "${JOB_LOG_TAIL_PID:-}" ]; then
    sleep 0.2 || true
    kill "${JOB_LOG_TAIL_PID}" 2>/dev/null || true
    wait "${JOB_LOG_TAIL_PID}" 2>/dev/null || true
    unset JOB_LOG_TAIL_PID
  fi
  docker rm -f "cb-adc-relay-${BUILD_ID}" >/dev/null 2>&1 || true
  rm -rf "${EFFECTIVE_WS:-/workspace}/.harbor_plugins_${BUILD_ID}" 2>/dev/null || true
  sleep 0.2 || true
  mkdir -p "/workspace/jobs/${BUILD_ID}"
  if [ -f /tmp/cloud_build_step.log ]; then
    cp /tmp/cloud_build_step.log "/workspace/jobs/${BUILD_ID}/cloud_build_step.log" || true
  fi
  if [ ! -f "/workspace/jobs/${BUILD_ID}/result.json" ]; then
    printf '{"build_id":"%s","exit_code":%d,"sandbox_project":"%s"}\\n' \\
      "${BUILD_ID}" "${rc}" "${SANDBOX_PROJECT}" > "/workspace/jobs/${BUILD_ID}/cloud_build_status.json"
  fi
  gcloud storage rsync --recursive "/workspace/jobs/${BUILD_ID}" "gs://${JOBS_BUCKET}/jobs/${BUILD_ID}" --quiet || true
}
trap upload_job_results EXIT

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq && apt-get install -y -qq --no-install-recommends \\
  ca-certificates curl git iptables jq python3 python3-venv docker-cli docker-compose docker-buildx >/dev/null
export UV_INSTALL_DIR="/usr/local/bin"
export UV_TOOL_BIN_DIR="/usr/local/bin"
curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1
export PATH="/usr/local/bin:${HOME}/.local/bin:/root/.local/bin:${PATH}"

# Load trial environment variables staged in .trial_env.json
if [ -f /workspace/.trial_env.json ]; then
  eval "$(python3 -c '
import json, shlex
with open("/workspace/.trial_env.json", encoding="utf-8") as f:
    data = json.load(f)
for k, v in data.items():
    print(f"export {k}={shlex.quote(str(v))}")
')"
fi

export GOOGLE_CLOUD_PROJECT="${SANDBOX_PROJECT}"
export GOOGLE_CLOUD_REGION="${TARGET_REGION}"

# When /workspace is a named Docker volume (as in Cloud Build), sibling containers
# started via /var/run/docker.sock resolve bind-mount paths against the host VM
# filesystem. Discover the volume's host Source path (HOST_WS) and bind-mount
# /workspace onto HOST_WS inside this step container's mount namespace so that
# both this container and the host Docker daemon see identical canonical paths.
SELF_CID="$(hostname)"
if ! docker inspect "${SELF_CID}" >/dev/null 2>&1; then
  SELF_CID="$(docker ps -q | while read -r cid; do
    if [ -n "$(docker inspect "${cid}" --format '{{range .Mounts}}{{if eq .Destination "/workspace"}}{{.Source}}{{end}}{{end}}' 2>/dev/null)" ]; then
      echo "${cid}"
      break
    fi
  done)"
fi
HOST_WS="$(docker inspect "${SELF_CID}" --format '{{range .Mounts}}{{if eq .Destination "/workspace"}}{{.Source}}{{end}}{{end}}' 2>/dev/null || true)"
EFFECTIVE_WS="/workspace"
if [ -n "${HOST_WS}" ] && [ "${HOST_WS}" != "/workspace" ]; then
  mkdir -p "${HOST_WS}"
  docker run --rm --privileged --pid="container:${SELF_CID}" \\
    gcr.io/google.com/cloudsdktool/google-cloud-cli:slim \\
    nsenter -t 1 -m -- mount --bind /workspace "${HOST_WS}"
  EFFECTIVE_WS="${HOST_WS}"
fi
export EFFECTIVE_WS

# On Cloud Build VMs, dockerd enables br_netfilter (bridge-nf-call-iptables=1) and
# Cloud Build installs a host nat PREROUTING rule that DNATs 169.254.169.254:80 to
# Cloud Build's metadata container on the `cloudbuild` bridge. Exempt all non-cloudbuild
# bridges (i.e. Harbor's per-trial `<trial>_default` bridges) so bridged packets routed
# to the trial's `metadata` sidecar (`ip route replace 169.254.169.254/32 via $META_IP`)
# stay on the trial bridge without being hijacked or SNATted by the host.
CB_NET_ID="$(docker inspect "${SELF_CID}" --format '{{range $k, $v := .NetworkSettings.Networks}}{{$v.NetworkID}} {{end}}' 2>/dev/null | awk '{print $1}' || true)"
CB_BR_NAME="$(docker network inspect "${CB_NET_ID}" --format '{{index .Options "com.docker.network.bridge.name"}}' 2>/dev/null || true)"
if [ -z "${CB_BR_NAME}" ] && [ -n "${CB_NET_ID}" ]; then
  CB_BR_NAME="br-${CB_NET_ID:0:12}"
fi
CB_BR_NAME="${CB_BR_NAME:-cloudbuild}"
IPTABLES_SCRIPT='
for ipt in iptables iptables-legacy iptables-nft; do
  if command -v "${ipt}" >/dev/null 2>&1; then
    "${ipt}" -t nat -I PREROUTING 1 ! -i "'"${CB_BR_NAME}"'" -d 169.254.169.254/32 -j ACCEPT 2>/dev/null || true
    "${ipt}" -t nat -I POSTROUTING 1 ! -o "'"${CB_BR_NAME}"'" -d 169.254.169.254/32 -j ACCEPT 2>/dev/null || true
    "${ipt}" -I FORWARD 1 ! -i "'"${CB_BR_NAME}"'" -d 169.254.169.254/32 -j ACCEPT 2>/dev/null || true
    "${ipt}" -I FORWARD 1 ! -o "'"${CB_BR_NAME}"'" -s 169.254.169.254/32 -j ACCEPT 2>/dev/null || true
    "${ipt}" -I INPUT 1 -p tcp --dport 49152 -j ACCEPT 2>/dev/null || true
  fi
done
'
docker run --rm --privileged --pid=host --net=host \\
  gcr.io/google.com/cloudsdktool/google-cloud-cli:slim \\
  nsenter -t 1 -m -u -i -n -- sh -c "${IPTABLES_SCRIPT}" >/dev/null 2>&1 || true
docker run --rm --privileged --net=host --pid="container:${SELF_CID}" \\
  gcr.io/google.com/cloudsdktool/google-cloud-cli:slim \\
  nsenter -t 1 -m -- sh -c "${IPTABLES_SCRIPT}" >/dev/null 2>&1 || true

# Bridge Cloud Build's step-container metadata token into per-trial compose networks
# via a secret-authenticated host-network relay port and GOOGLE_ADC_JSON.
if [ -z "${GOOGLE_ADC_JSON:-}" ]; then
  cat > /tmp/.cb_refresh_token.py <<'PYEOF'
import json, os, subprocess, sys, time, urllib.request

out_path = "/tmp/.cb_adc_token.json"
tmp_path = "/tmp/.cb_adc_token.json.tmp"

def fetch_once() -> dict:
    req = urllib.request.Request(
        "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("access_token"):
                return data
    except Exception:
        pass
    tok = subprocess.check_output(
        ["gcloud", "auth", "print-access-token"], text=True
    ).strip()
    if not tok:
        raise RuntimeError("Failed to obtain access token from metadata or gcloud")
    return {"access_token": tok, "expires_in": 3599, "token_type": "Bearer"}

def write_token() -> None:
    data = fetch_once()
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, out_path)

write_token()
if "--daemon" in sys.argv:
    while True:
        time.sleep(60)
        try:
            write_token()
        except Exception:
            pass
PYEOF
  python3 /tmp/.cb_refresh_token.py
  python3 /tmp/.cb_refresh_token.py --daemon &
  RELAY_SECRET="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \\n')"
  RELAY_PORT=49152
  export RELAY_SECRET RELAY_PORT
  docker rm -f "cb-adc-relay-${BUILD_ID}" >/dev/null 2>&1 || true
  docker run -d --rm --name "cb-adc-relay-${BUILD_ID}" \\
    --privileged --net=host --pid="container:${SELF_CID}" \\
    -e RELAY_SECRET="${RELAY_SECRET}" \\
    -e RELAY_PORT="${RELAY_PORT}" \\
    gcr.io/google.com/cloudsdktool/google-cloud-cli:slim \\
    nsenter -t 1 -m -- /usr/bin/python3 -c '
import http.server, os
secret = os.environ["RELAY_SECRET"]
port = int(os.environ["RELAY_PORT"])
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get("X-Harbor-Relay-Secret") != secret or self.path != "/token":
            self.send_response(403)
            self.end_headers()
            return
        with open("/tmp/.cb_adc_token.json", "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)
    def log_message(self, *args):
        pass
http.server.ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()
' >/dev/null
  GOOGLE_ADC_JSON="$(python3 -c '
import json, os
with open("/tmp/.cb_adc_token.json", encoding="utf-8") as f:
    tok = json.load(f)
print(json.dumps({
    "type": "harbor_host_metadata_relay",
    "port": int(os.environ["RELAY_PORT"]),
    "secret": os.environ["RELAY_SECRET"],
    "client_email": os.environ.get("SA_EMAIL", ""),
    "access_token": tok.get("access_token", ""),
    "expires_in": int(tok.get("expires_in", 3500)),
}))
')"
  export GOOGLE_ADC_JSON
  unset RELAY_SECRET
fi

REMOTE_TASK_PATH="${EFFECTIVE_WS}${REMOTE_TASK_PATH#/workspace}"

PLUGIN_HOST_DIR="$(python3 -c '
import json, os, pathlib, shutil

ws = os.environ.get("EFFECTIVE_WS", "/workspace").rstrip("/")
build_id = os.environ.get("BUILD_ID", "local")
env_p = os.environ.get("REMOTE_PLUGIN_PATH", "").strip()
spec_paths = []
if os.path.isfile("/workspace/.trial_spec.json"):
    with open("/workspace/.trial_spec.json", encoding="utf-8") as f:
        spec = json.load(f)
    spec_paths = list(spec.get("remote_plugin_paths") or [])
if env_p and env_p not in spec_paths:
    spec_paths.insert(0, env_p)

resolved = []
for p in spec_paths:
    if p == "/workspace" or p.startswith("/workspace/"):
        p = ws + p[len("/workspace"):]
    if os.path.isdir(p) and p not in resolved:
        resolved.append(p)

if len(resolved) == 1:
    print(resolved[0])
elif len(resolved) > 1:
    combined = pathlib.Path(ws) / f".harbor_plugins_{build_id}"
    if combined.exists():
        shutil.rmtree(combined)
    combined.mkdir(parents=True, exist_ok=True)
    for idx, src in enumerate(resolved):
        src_path = pathlib.Path(src)
        shutil.copytree(src_path, combined / f"{idx}_{src_path.name}")
    print(str(combined))
')"
if [ -n "${PLUGIN_HOST_DIR}" ] && [ -d "${PLUGIN_HOST_DIR}" ]; then
  chmod -R a+rX "${PLUGIN_HOST_DIR}"
  export HARBOR_PLUGINS_DIR="${PLUGIN_HOST_DIR}"
fi

cd "${EFFECTIVE_WS}"
HARBOR_PKG="$(python3 -c 'import json; print(json.load(open("/workspace/.trial_spec.json")).get("harbor_package", "harbor"))')"
uv tool install --quiet "${HARBOR_PKG}"

mapfile -t HARBOR_ARGS < <(python3 -c '
import json, os
ws = os.environ.get("EFFECTIVE_WS", "/workspace").rstrip("/")
spec = json.load(open("/workspace/.trial_spec.json", encoding="utf-8"))
for arg in spec.get("harbor_args", []):
    if arg == "/workspace" or arg.startswith("/workspace/"):
        arg = ws + arg[len("/workspace"):]
    elif "=/workspace/" in arg:
        arg = arg.replace("=/workspace/", "=" + ws + "/", 1)
    print(arg)
')

mkdir -p "${EFFECTIVE_WS}/jobs/${BUILD_ID}"
: > "${EFFECTIVE_WS}/jobs/${BUILD_ID}/job.log"
tail -n +1 -F "${EFFECTIVE_WS}/jobs/${BUILD_ID}/job.log" 2>/dev/null &
JOB_LOG_TAIL_PID=$!

HARBOR_CMD=(
  harbor run
  -p "${REMOTE_TASK_PATH}"
  -e docker
  --ek "sandbox_project=${SANDBOX_PROJECT}"
  --ek "worker_project=${WORKER_PROJECT:-}"
  --ek "region=${TARGET_REGION}"
  --ek "cloud_build_id=${BUILD_ID}"
  --jobs-dir "${EFFECTIVE_WS}/jobs"
  --job-name "${BUILD_ID}"
  -y
  "${HARBOR_ARGS[@]}"
)

# Run context for trial data and reports: the exact harbor command line and the non-secret
# environment (build_run_context in cloud_build_runner.py), saved by provision to
# /handoff/run_context.json and rendered by the judge.
cat >/tmp/.harbor_run_context.py <<'RCPYEOF'
__RUN_CONTEXT_SOURCE__
import base64, json, os, sys
spec = json.load(open("/workspace/.trial_spec.json", encoding="utf-8"))
extra = {
    "cloud_build_id": os.environ.get("BUILD_ID", ""),
    "sandbox_project": os.environ.get("SANDBOX_PROJECT", ""),
    "worker_project": os.environ.get("WORKER_PROJECT", ""),
    "region": os.environ.get("TARGET_REGION", ""),
}
if spec.get("plugin_dirs"):
    extra["plugins"] = spec["plugin_dirs"]
ctx = build_run_context(sys.argv[1:], dict(os.environ), extra=extra)
print(base64.b64encode(json.dumps(ctx, sort_keys=True).encode()).decode())
RCPYEOF
HARBOR_RUN_CONTEXT="$(python3 /tmp/.harbor_run_context.py "${HARBOR_CMD[@]}")"
export HARBOR_RUN_CONTEXT

"${HARBOR_CMD[@]}"
"""


# Defined once as source text: exec'd below for this module (and its tests) and embedded verbatim
# in the Cloud Build step, so the step's run context uses exactly the tested code.
_RUN_CONTEXT_SOURCE = r'''
import re as _rc_re
import shlex as _rc_shlex

_RC_SENSITIVE = _rc_re.compile(r"KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|AUTH", _rc_re.IGNORECASE)
_RC_ALWAYS_SECRET = {"GOOGLE_ADC_JSON", "RELAY_SECRET"}
_RC_SAFE_VALUES = {"", "true", "false", "1", "0", "yes", "no", "on", "off", "auto", "none"}
_RC_ENV_PREFIXES = (
    "GOOGLE_", "AGY_", "AGENT_", "HARBOR_", "JUDGE_", "SKIP_", "GEMINI_", "OPENAI_",
    "ANTHROPIC_", "ADMIN_", "IDENTITY_", "EXPECT_", "CLOUDSDK_",
)
_RC_ENV_EXCLUDE = {"HARBOR_RUN_CONTEXT"}
_RC_KV_FLAGS = {"--ae", "--agent-env", "--ve", "--verifier-env", "--ak", "--agent-kwarg"}


def _rc_redact(name, value):
    if name in _RC_ALWAYS_SECRET:
        return "[REDACTED]"
    if _RC_SENSITIVE.search(name) and str(value).strip().lower() not in _RC_SAFE_VALUES:
        return "[REDACTED]"
    return value


def build_run_context(argv, env, extra=None):
    """Return {"harbor_command", "env", **extra} with secret values replaced by [REDACTED]."""
    shown = []
    redact_next = False
    for arg in argv:
        if redact_next and "=" in arg:
            name, _, value = arg.partition("=")
            arg = name + "=" + str(_rc_redact(name, value))
        redact_next = arg in _RC_KV_FLAGS
        shown.append(arg)
    ctx = {
        "harbor_command": " ".join(_rc_shlex.quote(a) for a in shown),
        "env": {
            k: _rc_redact(k, v)
            for k, v in sorted(env.items())
            if k.startswith(_RC_ENV_PREFIXES) and k not in _RC_ENV_EXCLUDE
        },
    }
    ctx.update(extra or {})
    return ctx
'''
# Declared for static type checkers; the exec() below binds the real function.
build_run_context: Callable[..., dict[str, Any]]
exec(_RUN_CONTEXT_SOURCE, globals())  # noqa: S102 — defines build_run_context
CLOUDBUILD_STEP_SCRIPT = CLOUDBUILD_STEP_SCRIPT.replace(
    "__RUN_CONTEXT_SOURCE__", _RUN_CONTEXT_SOURCE.strip()
)

PLUGIN_MARKETPLACE = "harbor-local"
CONTAINER_PLUGINS_ROOT = "/agent_handoff/plugins"
CODEX_PLUGIN_CONFIG_NAME = ".harbor_codex_plugins.toml"
_PLUGIN_MANIFESTS = (
    "plugin.json",
    ".claude-plugin/plugin.json",
    ".codex-plugin/plugin.json",
    ".antigravity-plugin/plugin.json",
)


class ConfigError(RuntimeError):
    """Raised when configuration or user confirmation fails."""


class GcloudError(RuntimeError):
    """Raised when a gcloud CLI command fails."""


@dataclass(frozen=True)
class ServiceAccountSpec:
    email: str
    project: str
    account_id: str
    is_custom: bool


@dataclass(frozen=True)
class StagedArchive:
    tarball_path: pathlib.Path
    sha256: str
    remote_task_path: str
    remote_plugin_path: str
    remote_skills: list[str]
    remote_mcp_configs: list[str]


@dataclass(frozen=True)
class TrialBuildItem:
    task_name: str
    attempt_index: int
    source_gcs_uri: str
    remote_task_path: str
    remote_plugin_path: str = ""
    remote_skills: list[str] = field(default_factory=list)
    remote_mcp_configs: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CompletedBuild:
    build_id: str
    task_name: str
    attempt_index: int
    sandbox_project: str
    status: str
    gcs_job_uri: str


def _log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def _warn_banner(msg: str) -> None:
    border = "=" * 78
    print(f"\n{border}\nWARNING: {msg}\n{border}\n", file=sys.stderr, flush=True)


class GcloudRunner:
    """Executes `gcloud` CLI commands quietly without interactive prompts or log chatter."""

    def __call__(
        self,
        args: list[str],
        *,
        expect_json: bool = False,
        check: bool = True,
    ) -> Any:
        cmd = ["gcloud", "--quiet", *args]
        if expect_json and not any(a.startswith("--format") for a in args):
            cmd.append("--format=json")

        env = os.environ.copy()
        env["CLOUDSDK_CORE_DISABLE_PROMPTS"] = "1"

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        if proc.returncode != 0:
            if check:
                stderr = proc.stderr.strip() or proc.stdout.strip()
                raise GcloudError(f"gcloud {' '.join(args[:4])} failed: {stderr}")
            return None

        out = proc.stdout.strip()
        if expect_json:
            return json.loads(out) if out else {}
        return out


def parse_dotenv(dotenv_path: pathlib.Path) -> dict[str, str]:
    """Parse a `.env` file in the current directory without executing shell subshells."""
    if not dotenv_path.is_file():
        return {}

    env_vars: dict[str, str] = {}
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if not match:
            continue
        key, val = match.group(1), match.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        # Skip dynamic command substitutions such as $(cat ~/.config/gcloud/...)
        if "$(" in val or "`" in val:
            continue
        env_vars[key] = val
    return env_vars


def load_current_dir_dotenv(cwd: pathlib.Path | None = None) -> dict[str, str]:
    """Load `.env` from `cwd` (default `Path.cwd()`) and merge with `os.environ`."""
    base_dir = cwd or pathlib.Path.cwd()
    dotenv_vals = parse_dotenv(base_dir / ".env")
    merged = dict(dotenv_vals)
    for k, v in os.environ.items():
        if v != "":
            merged[k] = v
    return merged


def resolve_worker_project(
    cli_project: str | None,
    env: dict[str, str],
    gcloud: Callable[..., Any],
) -> str:
    """Resolve worker project: `--project` -> `GOOGLE_CLOUD_PROJECT` -> `gcloud config`."""
    if cli_project and cli_project.strip():
        return cli_project.strip()

    env_project = env.get("GOOGLE_CLOUD_PROJECT", "").strip()
    if env_project:
        return env_project

    gcloud_project = (
        gcloud(["config", "get-value", "project"], expect_json=False, check=False) or ""
    ).strip()
    if gcloud_project and gcloud_project != "(unset)":
        return gcloud_project

    raise ConfigError(
        "Worker project is not set. Pass --project, set GOOGLE_CLOUD_PROJECT, "
        "or configure `gcloud config set project <PROJECT_ID>`."
    )


def cloud_build_console_url(build_id: str, region: str, project: str) -> str:
    """Return the Google Cloud console URL of a (regional) Cloud Build build."""
    return (
        "https://console.cloud.google.com/cloud-build/builds;"
        f"region={region or 'global'}/{build_id}?project={project}"
    )


ANTIGRAVITY_AGENTS = frozenset({"antigravity-cli", "antigravity-sdk"})
_TRUE_STRINGS = frozenset({"true", "1", "yes", "on"})
_FALSE_STRINGS = frozenset({"false", "0", "no", "off"})


def _harbor_arg_values(harbor_args: list[str], *flags: str) -> list[str]:
    """Return every value given to any of `flags` (`-a x` and `--agent=x` forms)."""
    values: list[str] = []
    for i, arg in enumerate(harbor_args):
        for flag in flags:
            if arg == flag and i + 1 < len(harbor_args):
                values.append(harbor_args[i + 1])
            elif arg.startswith(f"{flag}="):
                values.append(arg.split("=", 1)[1])
    return values


def _normalize_bool_env(val: str | None) -> str | None:
    if val is None:
        return None
    s = val.strip().lower()
    if not s:
        return None
    if s in _TRUE_STRINGS:
        return "true"
    if s in _FALSE_STRINGS:
        return "false"
    return val.strip()


def _has_explicit_ae_gemini_api_key(harbor_args: list[str]) -> bool:
    key_names = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
    for ae in _harbor_arg_values(harbor_args, "--ae", "--agent-env"):
        name, _, value = ae.partition("=")
        if name.strip() in key_names and value.strip():
            return True
    return False


def _has_gemini_api_key(harbor_args: list[str], env: dict[str, str]) -> bool:
    key_names = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
    if any(env.get(name, "").strip() for name in key_names):
        return True
    return _has_explicit_ae_gemini_api_key(harbor_args)


def _explicit_model_provider(harbor_args: list[str]) -> str | None:
    if "--skip-model-parsing" in harbor_args:
        return None
    for model in _harbor_arg_values(harbor_args, "-m", "--model"):
        if "/" in model:
            prefix, _, slug = model.partition("/")
            if prefix in ("vertex_ai", "gemini", "google") and slug:
                return prefix
    return None


def normalize_harbor_model_args(
    harbor_args: list[str], env: dict[str, str]
) -> tuple[list[str], str | None]:
    """Validate/default `-m` and return `(normalized_harbor_args, explicit_provider)`.

    - Defaults `-a antigravity-cli` to `-m gemini-4-argon-medium` and `-a antigravity-sdk` to
      `-m gemini-4-argon --ak reasoning_effort=medium`.
    - Rejects `google/<slug>` unless `--skip-model-parsing` is set (Harbor >= 0.25.0 delegates
      provider parsing to LiteLLM, which does not recognize `google/`).
    - `vertex_ai/<slug>` selects Gemini platform (ADC); strips `vertex_ai/` for Antigravity
      agents (whose Harbor 0.25.0 adapters reject `provider='vertex_ai'`) while preserving it
      for `gemini-cli` and LiteLLM agents.
    - `gemini/<slug>` selects Gemini API and requires `GEMINI_API_KEY` (or `GEMINI_API_KEY=auto`).
    """
    out = list(harbor_args)
    agents_list = _harbor_arg_values(out, "-a", "--agent")
    if "antigravity-cli" in agents_list:
        if not _harbor_arg_values(out, "-m", "--model"):
            out.extend(["-m", "gemini-4-argon-medium"])
    elif "antigravity-sdk" in agents_list:
        if not _harbor_arg_values(out, "-m", "--model"):
            out.extend(["-m", "gemini-4-argon"])
        if not any(
            ak.partition("=")[0].strip() == "reasoning_effort"
            for ak in _harbor_arg_values(out, "--ak", "--agent-kwarg")
        ):
            out.extend(["--ak", "reasoning_effort=medium"])

    if "--skip-model-parsing" in out:
        return out, None

    explicit_provider = _explicit_model_provider(out)
    if explicit_provider == "google":
        raise ConfigError(
            "Model prefix 'google/' is not supported by Harbor >= 0.25.0 (LiteLLM does not "
            "recognize 'google/'). Pass unprefixed '-m <model>' (controlled by "
            "GOOGLE_GENAI_USE_ENTERPRISE / GOOGLE_GENAI_USE_VERTEXAI / AGY_ADC_AUTH vs "
            "GEMINI_API_KEY), '-m vertex_ai/<model>' for Gemini platform, or "
            "'-m gemini/<model>' for Gemini API."
        )
    if explicit_provider == "vertex_ai":
        if _has_explicit_ae_gemini_api_key(out):
            raise ConfigError(
                "Model prefix 'vertex_ai/' selects Gemini platform (ADC) and conflicts with "
                "explicit --ae GEMINI_API_KEY / GOOGLE_API_KEY."
            )
        if any(agent in ANTIGRAVITY_AGENTS for agent in agents_list):
            rewritten: list[str] = []
            i = 0
            while i < len(out):
                arg = out[i]
                if arg in ("-m", "--model") and i + 1 < len(out):
                    val = out[i + 1]
                    rewritten.extend([arg, val.removeprefix("vertex_ai/")])
                    i += 2
                    continue
                if arg.startswith(("-m=", "--model=")):
                    flag, _, val = arg.partition("=")
                    rewritten.append(f"{flag}={val.removeprefix('vertex_ai/')}")
                    i += 1
                    continue
                rewritten.append(arg)
                i += 1
            out = rewritten
    elif explicit_provider == "gemini":
        if not _has_gemini_api_key(out, env):
            raise ConfigError(
                "Model prefix 'gemini/' selects Gemini API and requires GEMINI_API_KEY "
                "(or GEMINI_API_KEY=auto / GOOGLE_API_KEY)."
            )

    return out, explicit_provider


def resolve_agy_auth_env(
    harbor_args: list[str],
    env: dict[str, str],
    *,
    explicit_provider: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve (AGY_ADC_AUTH, GOOGLE_GENAI_USE_ENTERPRISE) for a trial.

    Harbor reads AGY_ADC_AUTH from the host environment of `harbor run` (never pass it
    with --ae: the AUTH substring makes Harbor redact every literal "true").
    Precedence:
    0. Explicit `-m vertex_ai/<model>` -> ("true", "true"); `-m gemini/<model>` -> ("false", "false").
    1. `GOOGLE_GENAI_USE_ENTERPRISE` (if set), else `GOOGLE_GENAI_USE_VERTEXAI` (if set), sets `AGY_ADC_AUTH`.
    2. For Antigravity agents, if `AGY_ADC_AUTH` is still None and `GEMINI_API_KEY` is unset/empty,
       `AGY_ADC_AUTH = "true"`.
    3. If neither `GOOGLE_GENAI_USE_ENTERPRISE` nor `GOOGLE_GENAI_USE_VERTEXAI` was set,
       `GOOGLE_GENAI_USE_ENTERPRISE = AGY_ADC_AUTH`.
    """
    provider = explicit_provider or _explicit_model_provider(harbor_args)
    if provider == "vertex_ai":
        return "true", "true"
    if provider == "gemini":
        return "false", "false"

    enterprise = _normalize_bool_env(env.get("GOOGLE_GENAI_USE_ENTERPRISE"))
    vertexai = _normalize_bool_env(env.get("GOOGLE_GENAI_USE_VERTEXAI"))
    effective_enterprise = enterprise if enterprise is not None else vertexai
    adc_auth = _normalize_bool_env(env.get("AGY_ADC_AUTH"))

    agents = _harbor_arg_values(harbor_args, "-a", "--agent")
    if not any(agent in ANTIGRAVITY_AGENTS for agent in agents):
        if effective_enterprise is not None:
            adc_auth = effective_enterprise
            out_enterprise = effective_enterprise
        elif adc_auth is not None:
            out_enterprise = adc_auth
        else:
            out_enterprise = None
        return adc_auth, out_enterprise

    # 1. Respect GOOGLE_GENAI_USE_ENTERPRISE first, falling back to GOOGLE_GENAI_USE_VERTEXAI.
    if effective_enterprise is not None:
        adc_auth = effective_enterprise

    # 2. If AGY_ADC_AUTH is None and (GEMINI_API_KEY is None or GEMINI_API_KEY == ""),
    #    AGY_ADC_AUTH=true.
    if adc_auth is None and not _has_gemini_api_key(harbor_args, env):
        adc_auth = "true"

    # 3. Pair GOOGLE_GENAI_USE_ENTERPRISE with the resolved value.
    out_enterprise = (
        effective_enterprise if effective_enterprise is not None else adc_auth
    )

    return adc_auth, out_enterprise


def resolve_agy_adc_auth(harbor_args: list[str], env: dict[str, str]) -> str | None:
    """Return the resolved AGY_ADC_AUTH value for a trial."""
    return resolve_agy_auth_env(harbor_args, env)[0]


@dataclass(frozen=True)
class PluginInfo:
    name: str
    version: str
    root: pathlib.Path


def _load_json_dict(path: pathlib.Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def find_plugins(dirs: list[pathlib.Path]) -> list[PluginInfo]:
    """Find plugin roots (any harness manifest) under `dirs`, shallowest first.

    Mirrors the provision entrypoint's staging, so the names and versions here match the
    installed state written inside the container.
    """
    roots: list[pathlib.Path] = []
    for src in dirs:
        manifests = sorted(
            src.rglob("plugin.json"), key=lambda m: (len(m.parts), str(m))
        )
        for manifest in manifests:
            root = (
                manifest.parent.parent
                if manifest.parent.name.startswith(".")
                else manifest.parent
            )
            if root not in roots and not any(r in root.parents for r in roots):
                roots.append(root)
    plugins: list[PluginInfo] = []
    for root in roots:
        meta: dict[str, Any] = {}
        for rel in _PLUGIN_MANIFESTS:
            for k, v in _load_json_dict(root / rel).items():
                meta.setdefault(k, v)
        name = str(meta.get("name") or root.name)
        if any(p.name == name for p in plugins):
            continue
        plugins.append(
            PluginInfo(name, str(meta.get("version") or "0.0.0-local"), root)
        )
    return plugins


def codex_plugin_config_toml(plugins: list[PluginInfo]) -> str:
    """Codex config.toml entries that enable the staged plugins (Harbor writes config.toml itself)."""
    lines = [
        f"[marketplaces.{PLUGIN_MARKETPLACE}]",
        'source_type = "local"',
        f'source = "{CONTAINER_PLUGINS_ROOT}"',
        "",
    ]
    for p in plugins:
        lines += [f'[plugins."{p.name}@{PLUGIN_MARKETPLACE}"]', "enabled = true", ""]
    return "\n".join(lines)


def derive_google_mcp_servers(mcp_config_paths: list[pathlib.Path]) -> str:
    """Comma-separated server names declared in --mcp-config files (for GOOGLE_MCP_SERVERS)."""
    names: list[str] = []
    for path in mcp_config_paths:
        servers = _load_json_dict(path).get("mcpServers")
        if isinstance(servers, dict):
            names += [n for n in servers if n not in names]
    return ",".join(names)


def _has_agent_kwarg(harbor_args: list[str], key: str) -> bool:
    return any(
        v.split("=", 1)[0] == key
        for v in _harbor_arg_values(harbor_args, "--ak", "--agent-kwarg")
    )


def resolve_region(
    cli_region: str | None,
    *,
    gcloud: Callable[..., Any],
    assume_yes: bool,
    prompt_fn: Callable[[str], str] = input,
    warn_fn: Callable[[str], None] = _warn_banner,
) -> str:
    """Resolve region: `--region` -> `compute/region` (with big warning) -> prompt (`us-central1`)."""
    if cli_region and cli_region.strip():
        return cli_region.strip()

    compute_region = (
        gcloud(
            ["config", "get-value", "compute/region"], expect_json=False, check=False
        )
        or ""
    ).strip()
    if compute_region and compute_region != "(unset)":
        warn_fn(
            f"--region was not provided; falling back to gcloud compute/region '{compute_region}'.\n"
            f"Pass --region={compute_region} explicitly to silence this warning."
        )
        return compute_region

    if assume_yes or (prompt_fn is input and not sys.stdin.isatty()):
        return DEFAULT_REGION

    answer = prompt_fn(f"Enter Google Cloud region [{DEFAULT_REGION}]: ").strip()
    return answer or DEFAULT_REGION


def resolve_service_account(
    cli_sa: str | None,
    worker_project: str,
) -> ServiceAccountSpec:
    """Resolve `--service-account` (default `harbor-cloud-build-runner` in `worker_project`)."""
    raw = (cli_sa or "").strip() or DEFAULT_SA_NAME
    default_email = f"{DEFAULT_SA_NAME}@{worker_project}.iam.gserviceaccount.com"

    if "@" not in raw:
        email = f"{raw}@{worker_project}.iam.gserviceaccount.com"
        return ServiceAccountSpec(
            email=email,
            project=worker_project,
            account_id=raw,
            is_custom=(email != default_email),
        )

    match = re.match(r"^([^@]+)@([^.]+)\.iam\.gserviceaccount\.com$", raw)
    if not match:
        raise ConfigError(
            f"Invalid service account email '{raw}'. Expected <name> or "
            "<name>@<project>.iam.gserviceaccount.com."
        )
    account_id, sa_project = match.group(1), match.group(2)
    return ServiceAccountSpec(
        email=raw,
        project=sa_project,
        account_id=account_id,
        is_custom=(raw != default_email),
    )


def _policy_has_member_role(policy: dict[str, Any], role: str, member: str) -> bool:
    for binding in policy.get("bindings", []):
        if (
            binding.get("role") == role
            and not binding.get("condition")
            and member in binding.get("members", [])
        ):
            return True
    return False


def _ensure_apis_enabled(
    project: str,
    required_apis: tuple[str, ...],
    gcloud: Callable[..., Any],
) -> None:
    enabled_list = (
        gcloud(
            ["services", "list", "--enabled", f"--project={project}"],
            expect_json=True,
            check=False,
        )
        or []
    )
    enabled = {
        item.get("config", {}).get("name", "")
        for item in enabled_list
        if isinstance(item, dict)
    }
    missing = [api for api in required_apis if api not in enabled]
    if missing:
        _log(f"Enabling APIs in {project}: {', '.join(missing)}")
        gcloud(["services", "enable", *missing, f"--project={project}"])


def _confirm_action(
    prompt: str,
    *,
    assume_yes: bool,
    confirm_fn: Callable[[str], bool] | None = None,
) -> bool:
    if assume_yes:
        return True
    if confirm_fn is not None:
        return confirm_fn(prompt)
    if not sys.stdin.isatty():
        return False
    reply = input(f"{prompt} [y/N]: ").strip().lower()
    return reply in ("y", "yes")


def bootstrap_environment(
    *,
    worker_project: str,
    region: str,
    bucket_name: str,
    sa_spec: ServiceAccountSpec,
    sandbox_projects: list[str],
    gcloud: Callable[..., Any],
    assume_yes: bool,
    confirm_fn: Callable[[str], bool] | None = None,
) -> None:
    """Bootstrap worker project APIs, Cloud Build SA, jobs GCS bucket, and sandbox IAM bindings."""
    _ensure_apis_enabled(worker_project, WORKER_PROJECT_APIS, gcloud)

    # 1. Ensure Service Account exists
    sa_exists = (
        gcloud(
            [
                "iam",
                "service-accounts",
                "describe",
                sa_spec.email,
                f"--project={sa_spec.project}",
            ],
            expect_json=True,
            check=False,
        )
        is not None
    )
    if not sa_exists:
        _log(f"Creating service account {sa_spec.email}...")
        gcloud(
            [
                "iam",
                "service-accounts",
                "create",
                sa_spec.account_id,
                f"--project={sa_spec.project}",
                "--display-name=Harbor Cloud Build Runner",
            ],
            expect_json=True,
        )
        for _ in range(15):
            if (
                gcloud(
                    [
                        "iam",
                        "service-accounts",
                        "describe",
                        sa_spec.email,
                        f"--project={sa_spec.project}",
                    ],
                    expect_json=True,
                    check=False,
                )
                is not None
            ):
                break
            time.sleep(2)

    sa_member = f"serviceAccount:{sa_spec.email}"

    # 2. Ensure SA has minimal Cloud Build roles in worker project
    worker_policy = gcloud(
        ["projects", "get-iam-policy", worker_project],
        expect_json=True,
    )
    for role in WORKER_SA_ROLES:
        if not _policy_has_member_role(worker_policy, role, sa_member):
            _log(
                f"Granting {role} on worker project {worker_project} to {sa_spec.email}"
            )
            gcloud(
                [
                    "projects",
                    "add-iam-policy-binding",
                    worker_project,
                    f"--member={sa_member}",
                    f"--role={role}",
                    "--condition=None",
                ],
                expect_json=True,
            )

    # 3. Grant current user SA Token Creator + SA User on the Cloud Build SA
    active_account = (
        gcloud(["config", "get-value", "account"], expect_json=False, check=False) or ""
    ).strip()
    if active_account and active_account != "(unset)":
        user_kind = (
            "serviceAccount"
            if active_account.endswith(".gserviceaccount.com")
            else "user"
        )
        user_member = f"{user_kind}:{active_account}"
        sa_policy = gcloud(
            [
                "iam",
                "service-accounts",
                "get-iam-policy",
                sa_spec.email,
                f"--project={sa_spec.project}",
            ],
            expect_json=True,
        )
        missing_user_roles = [
            role
            for role in USER_ON_SA_ROLES
            if not _policy_has_member_role(sa_policy, role, user_member)
        ]
        if missing_user_roles:
            if sa_spec.is_custom:
                ok = _confirm_action(
                    f"Custom service account '{sa_spec.email}' was specified. "
                    f"Grant {', '.join(missing_user_roles)} on {sa_spec.email} to {user_member}?",
                    assume_yes=assume_yes,
                    confirm_fn=confirm_fn,
                )
                if not ok:
                    raise ConfigError(
                        f"User declined granting {', '.join(missing_user_roles)} on {sa_spec.email}."
                    )
            for role in missing_user_roles:
                _log(f"Granting {role} on {sa_spec.email} to {user_member}")
                gcloud(
                    [
                        "iam",
                        "service-accounts",
                        "add-iam-policy-binding",
                        sa_spec.email,
                        f"--project={sa_spec.project}",
                        f"--member={user_member}",
                        f"--role={role}",
                        "--condition=None",
                    ],
                    expect_json=True,
                )

    # 4. Ensure Jobs GCS Bucket exists and SA has write access
    clean_bucket = bucket_name.removeprefix("gs://").rstrip("/")
    bucket_uri = f"gs://{clean_bucket}"
    bucket_exists = (
        gcloud(
            [
                "storage",
                "buckets",
                "describe",
                bucket_uri,
                f"--project={worker_project}",
            ],
            expect_json=True,
            check=False,
        )
        is not None
    )
    if not bucket_exists:
        _log(f"Creating jobs bucket {bucket_uri} in {worker_project} ({region})...")
        gcloud(
            [
                "storage",
                "buckets",
                "create",
                bucket_uri,
                f"--project={worker_project}",
                f"--location={region}",
                "--uniform-bucket-level-access",
                "--public-access-prevention",
            ],
            expect_json=False,
        )
        for role in BUCKET_SA_ROLES:
            _log(f"Granting {role} on {bucket_uri} to {sa_spec.email}")
            gcloud(
                [
                    "storage",
                    "buckets",
                    "add-iam-policy-binding",
                    bucket_uri,
                    f"--member={sa_member}",
                    f"--role={role}",
                ],
                expect_json=True,
            )
    else:
        bucket_policy = gcloud(
            ["storage", "buckets", "get-iam-policy", bucket_uri],
            expect_json=True,
        )
        has_storage_admin = _policy_has_member_role(
            bucket_policy, "roles/storage.admin", sa_member
        )
        missing_bucket_roles = (
            []
            if has_storage_admin
            else [
                role
                for role in BUCKET_SA_ROLES
                if not _policy_has_member_role(bucket_policy, role, sa_member)
            ]
        )
        if missing_bucket_roles:
            ok = _confirm_action(
                f"Bucket {bucket_uri} already exists. "
                f"Grant {', '.join(missing_bucket_roles)} on {bucket_uri} to {sa_spec.email}?",
                assume_yes=assume_yes,
                confirm_fn=confirm_fn,
            )
            if not ok:
                raise ConfigError(
                    f"User declined granting bucket permissions on {bucket_uri} to {sa_spec.email}."
                )
            for role in missing_bucket_roles:
                _log(f"Granting {role} on {bucket_uri} to {sa_spec.email}")
                gcloud(
                    [
                        "storage",
                        "buckets",
                        "add-iam-policy-binding",
                        bucket_uri,
                        f"--member={sa_member}",
                        f"--role={role}",
                    ],
                    expect_json=True,
                )

    # 5. Ensure SA has Editor + IAM Security Admin on all sandbox projects
    for sb_proj in sandbox_projects:
        _ensure_apis_enabled(sb_proj, SANDBOX_PROJECT_APIS, gcloud)
        sb_policy = gcloud(
            ["projects", "get-iam-policy", sb_proj],
            expect_json=True,
        )
        for role in SANDBOX_SA_ROLES:
            if not _policy_has_member_role(sb_policy, role, sa_member):
                _log(f"Granting {role} on sandbox project {sb_proj} to {sa_spec.email}")
                gcloud(
                    [
                        "projects",
                        "add-iam-policy-binding",
                        sb_proj,
                        f"--member={sa_member}",
                        f"--role={role}",
                        "--condition=None",
                    ],
                    expect_json=True,
                )


@dataclass(frozen=True)
class _IgnoreRule:
    regex: re.Pattern[str]
    negated: bool
    dir_only: bool
    anchored: bool


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    i = 0
    n = len(pattern)
    out: list[str] = ["^"]
    while i < n:
        if pattern.startswith("**/", i):
            out.append("(?:.+/)?")
            i += 3
            continue
        if pattern.startswith("/**", i) and i + 3 == n:
            out.append("(?:/.*)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        ch = pattern[i]
        i += 1
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        elif ch == "[":
            j = i
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append("\\[")
            else:
                stuff = pattern[i:j].replace("\\", "\\\\")
                if stuff[0] in ("!", "^"):
                    stuff = "^" + stuff[1:]
                out.append(f"[{stuff}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
    out.append("$")
    return re.compile("".join(out))


def _load_ignore_rules(
    workspace_root: pathlib.Path,
    ignore_filename: str,
    _seen: set[pathlib.Path] | None = None,
) -> list[_IgnoreRule]:
    seen = _seen if _seen is not None else set()
    ignore_path = (workspace_root / ignore_filename).resolve()
    if not ignore_path.is_file() or ignore_path in seen:
        return []
    seen.add(ignore_path)

    rules: list[_IgnoreRule] = []
    for raw_line in ignore_path.read_text(
        encoding="utf-8", errors="ignore"
    ).splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("#!include:"):
            inc_name = stripped.split(":", 1)[1].strip()
            if inc_name:
                rules.extend(_load_ignore_rules(workspace_root, inc_name, seen))
            continue
        if stripped.startswith("#"):
            continue

        negated = stripped.startswith("!")
        pat = stripped[1:].strip() if negated else stripped
        if not pat:
            continue

        dir_only = pat.endswith("/")
        if dir_only:
            pat = pat.rstrip("/")
        if not pat:
            continue

        anchored = pat.startswith("/") or ("/" in pat)
        if pat.startswith("/"):
            pat = pat.lstrip("/")
        if not pat:
            continue

        rules.append(
            _IgnoreRule(
                regex=_glob_to_regex(pat),
                negated=negated,
                dir_only=dir_only,
                anchored=anchored,
            )
        )
    return rules


def _load_workspace_ignore_rules(workspace_root: pathlib.Path) -> list[_IgnoreRule]:
    rules: list[_IgnoreRule] = []
    seen: set[pathlib.Path] = set()
    for fname in (".gitignore", ".gcloudignore"):
        rules.extend(_load_ignore_rules(workspace_root, fname, seen))
    return rules


def _is_ignored_by_rules(
    rel_posix: str,
    name: str,
    is_dir: bool,
    rules: list[_IgnoreRule],
) -> bool:
    if (
        rel_posix == "jobs"
        or rel_posix.startswith("jobs/")
        or rel_posix in (".env", ".envrc")
    ):
        return True
    ignored = False
    for rule in rules:
        if rule.dir_only and not is_dir:
            continue
        if rule.anchored:
            matched = bool(rule.regex.match(rel_posix))
        else:
            matched = bool(rule.regex.match(name) or rule.regex.match(rel_posix))
        if matched:
            ignored = not rule.negated
    return ignored


def _is_inside_any(path: pathlib.Path, targets: list[pathlib.Path]) -> bool:
    return any(path == t or t in path.parents for t in targets)


def _is_ancestor_of_any(path: pathlib.Path, targets: list[pathlib.Path]) -> bool:
    return any(path in t.parents for t in targets)


def _add_file_to_tar(
    tf: tarfile.TarFile,
    fpath: pathlib.Path,
    arcname: str,
) -> None:
    info = tf.gettarinfo(str(fpath), arcname=arcname)
    info.mtime = 0
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    with fpath.open("rb") as f:
        tf.addfile(info, f)


def _add_path_to_tar(
    tf: tarfile.TarFile,
    source_path: pathlib.Path,
    arcname_prefix: str,
) -> None:
    source_path = source_path.resolve()
    if source_path.is_file():
        _add_file_to_tar(tf, source_path, arcname_prefix)
        return

    for root, dirs, files in os.walk(source_path):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_STAGE_NAMES)
        files = sorted(
            f
            for f in files
            if f not in EXCLUDED_STAGE_NAMES and not f.endswith((".pyc", ".pyo"))
        )
        rel_root = pathlib.Path(root).relative_to(source_path)
        for fname in files:
            fpath = pathlib.Path(root) / fname
            if fpath.is_symlink():
                continue
            arc_rel = fpath.relative_to(source_path).as_posix()
            arcname = f"{arcname_prefix.rstrip('/')}/{arc_rel}"
            _add_file_to_tar(tf, fpath, arcname)
        if not files and not dirs and str(rel_root) != ".":
            arc_rel = rel_root.as_posix()
            arcname = f"{arcname_prefix.rstrip('/')}/{arc_rel}"
            info = tarfile.TarInfo(name=arcname)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.mtime = 0
            tf.addfile(info)


def _add_workspace_to_tar(
    tf: tarfile.TarFile,
    workspace_root: pathlib.Path,
    force_includes: list[pathlib.Path],
    output_tar_gz: pathlib.Path,
) -> None:
    workspace_root = workspace_root.resolve()
    output_resolved = output_tar_gz.resolve()
    rules = _load_workspace_ignore_rules(workspace_root)
    ignored_ancestor_dirs: set[pathlib.Path] = set()
    reserved_root_files = {
        ".gitignore",
        ".gcloudignore",
        ".trial_spec.json",
        ".trial_env.json",
        ".cloudbuild_runner_step.sh",
    }

    for root, dirs, files in os.walk(workspace_root):
        root_path = pathlib.Path(root).resolve()
        in_ignored_ancestor = (
            root_path in ignored_ancestor_dirs
            or any(p in ignored_ancestor_dirs for p in root_path.parents)
        ) and not _is_inside_any(root_path, force_includes)

        kept_dirs: list[str] = []
        for d in sorted(dirs):
            if d in EXCLUDED_STAGE_NAMES:
                continue
            d_path = (root_path / d).resolve()
            if d_path.is_symlink():
                continue
            if _is_inside_any(d_path, force_includes):
                kept_dirs.append(d)
                continue
            if in_ignored_ancestor:
                if _is_ancestor_of_any(d_path, force_includes):
                    ignored_ancestor_dirs.add(d_path)
                    kept_dirs.append(d)
                continue
            rel_posix = d_path.relative_to(workspace_root).as_posix()
            if _is_ignored_by_rules(rel_posix, d, True, rules):
                if _is_ancestor_of_any(d_path, force_includes):
                    ignored_ancestor_dirs.add(d_path)
                    kept_dirs.append(d)
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for fname in sorted(files):
            if fname in EXCLUDED_STAGE_NAMES or fname.endswith((".pyc", ".pyo")):
                continue
            fpath = (root_path / fname).resolve()
            if fpath == output_resolved or fpath.is_symlink():
                continue
            rel_posix = fpath.relative_to(workspace_root).as_posix()
            if rel_posix in reserved_root_files:
                continue
            if _is_inside_any(fpath, force_includes):
                _add_file_to_tar(tf, fpath, rel_posix)
                continue
            if in_ignored_ancestor:
                continue
            if _is_ignored_by_rules(rel_posix, fname, False, rules):
                continue
            _add_file_to_tar(tf, fpath, rel_posix)


def _add_bytes_to_tar(
    tf: tarfile.TarFile,
    arcname: str,
    payload: bytes,
    mode: int = 0o644,
) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.size = len(payload)
    info.mode = mode
    info.mtime = 0
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    tf.addfile(info, io.BytesIO(payload))


def _infer_workspace_root(
    task_path: pathlib.Path,
    explicit_root: pathlib.Path | None,
) -> pathlib.Path:
    if explicit_root is not None:
        return explicit_root.expanduser().resolve()
    cwd = pathlib.Path.cwd().resolve()
    if task_path == cwd or cwd in task_path.parents:
        return cwd
    return (
        task_path.parent.parent if task_path.parent != task_path else task_path.parent
    )


def _resolve_input_path(
    raw: pathlib.Path | str,
    workspace_root: pathlib.Path,
) -> pathlib.Path:
    p = pathlib.Path(raw).expanduser()
    if not p.is_absolute():
        candidate = (workspace_root / p).resolve()
        if candidate.exists():
            return candidate
    return p.resolve()


def create_staged_archive(
    *,
    task_path: pathlib.Path,
    skill_paths: list[str],
    mcp_config_paths: list[pathlib.Path],
    trial_env: dict[str, str],
    output_tar_gz: pathlib.Path,
    harbor_args: list[str] | None = None,
    harbor_package: str = "harbor",
    plugin_paths: list[pathlib.Path] | None = None,
    include_paths: list[pathlib.Path] | None = None,
    workspace_root: pathlib.Path | None = None,
) -> StagedArchive:
    """Create a deterministic `.tar.gz` bundle preserving workspace-relative paths."""
    ws_root = _infer_workspace_root(task_path.expanduser().resolve(), workspace_root)
    resolved_task = _resolve_input_path(task_path, ws_root)
    if not resolved_task.is_dir() or not (resolved_task / "task.toml").is_file():
        raise ConfigError(f"Task directory '{task_path}' does not contain a task.toml.")

    force_includes: list[pathlib.Path] = []
    external_mounts: list[tuple[pathlib.Path, str]] = []

    def stage_local_path(resolved: pathlib.Path, fallback_arc: str) -> str:
        if resolved == ws_root or ws_root in resolved.parents:
            if resolved not in force_includes:
                force_includes.append(resolved)
            rel = resolved.relative_to(ws_root).as_posix()
            return f"/workspace/{rel}"
        external_mounts.append((resolved, fallback_arc))
        return f"/workspace/{fallback_arc}"

    remote_task_path = stage_local_path(resolved_task, f"tasks/{resolved_task.name}")

    remote_plugin_paths: list[str] = []
    resolved_plugins: list[pathlib.Path] = []
    for idx, raw_plugin in enumerate(dict.fromkeys(plugin_paths or [])):
        resolved_plugin = _resolve_input_path(raw_plugin, ws_root)
        if not resolved_plugin.is_dir():
            raise ConfigError(f"Plugin directory '{raw_plugin}' does not exist.")
        if not find_plugins([resolved_plugin]):
            raise ConfigError(
                f"No plugin manifest (plugin.json) found under '{raw_plugin}'."
            )
        resolved_plugins.append(resolved_plugin)
        rem_p = stage_local_path(
            resolved_plugin, f"plugins/{idx}_{resolved_plugin.name}"
        )
        if rem_p not in remote_plugin_paths:
            remote_plugin_paths.append(rem_p)

    remote_skills: list[str] = []
    for idx, raw_skill in enumerate(skill_paths):
        candidate_raw = pathlib.Path(raw_skill).expanduser()
        candidate = (
            (ws_root / candidate_raw).resolve()
            if not candidate_raw.is_absolute() and (ws_root / candidate_raw).exists()
            else candidate_raw.resolve()
            if candidate_raw.exists()
            else None
        )
        if candidate is not None and candidate.exists():
            if candidate.is_dir() and find_plugins([candidate]):
                raise ConfigError(
                    f"'{raw_skill}' contains a plugin (plugin.json); pass it with --plugin, not --skill."
                )
            rem_s = stage_local_path(candidate, f"skills/{idx}_{candidate.name}")
            remote_skills.append(rem_s)
        else:
            remote_skills.append(raw_skill)

    remote_plugin_path = remote_plugin_paths[0] if remote_plugin_paths else ""

    remote_mcp_configs: list[str] = []
    for idx, mcp_path in enumerate(mcp_config_paths):
        resolved_mcp = _resolve_input_path(mcp_path, ws_root)
        if not resolved_mcp.is_file():
            raise ConfigError(f"MCP config file '{mcp_path}' does not exist.")
        rem_m = stage_local_path(resolved_mcp, f"mcp_configs/{idx}_{resolved_mcp.name}")
        remote_mcp_configs.append(rem_m)

    # A local agent binary (`--ak binary_path=...`, e.g. a patched agy) is staged and rewritten.
    staged_args: list[str] = []
    expect_kwarg = False
    for arg in harbor_args or []:
        if expect_kwarg and arg.startswith("binary_path="):
            local_bin = _resolve_input_path(pathlib.Path(arg.split("=", 1)[1]), ws_root)
            if local_bin.is_file():
                arg = "binary_path=" + stage_local_path(
                    local_bin, f"binaries/{local_bin.name}"
                )
        expect_kwarg = arg in ("--ak", "--agent-kwarg")
        staged_args.append(arg)

    for idx, inc_path in enumerate(include_paths or []):
        resolved_inc = _resolve_input_path(inc_path, ws_root)
        if not resolved_inc.exists():
            raise ConfigError(f"Included path '{inc_path}' does not exist.")
        stage_local_path(resolved_inc, f"included/{idx}_{resolved_inc.name}")

    with tarfile.open(output_tar_gz, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        _add_workspace_to_tar(tf, ws_root, force_includes, output_tar_gz)
        for ext_src, ext_arc in external_mounts:
            _add_path_to_tar(tf, ext_src, ext_arc)

        full_harbor_args = staged_args
        agents = _harbor_arg_values(full_harbor_args, "-a", "--agent")
        if (
            resolved_plugins
            and "codex" in agents
            and not _has_agent_kwarg(full_harbor_args, "config")
        ):
            toml_text = codex_plugin_config_toml(find_plugins(resolved_plugins))
            _add_bytes_to_tar(
                tf, CODEX_PLUGIN_CONFIG_NAME, toml_text.encode("utf-8"), mode=0o644
            )
            full_harbor_args += [
                "--ak",
                f"config=/workspace/{CODEX_PLUGIN_CONFIG_NAME}",
            ]
        for s_arg in remote_skills:
            full_harbor_args.extend(["--skill", s_arg])
        for m_arg in remote_mcp_configs:
            full_harbor_args.extend(["--mcp-config", m_arg])

        trial_spec = {
            "harbor_package": harbor_package,
            "harbor_args": full_harbor_args,
            "remote_plugin_paths": remote_plugin_paths,
        }
        _add_bytes_to_tar(
            tf,
            ".trial_spec.json",
            json.dumps(trial_spec, indent=2, sort_keys=True).encode("utf-8"),
            mode=0o644,
        )
        _add_bytes_to_tar(
            tf,
            ".trial_env.json",
            json.dumps(trial_env, indent=2, sort_keys=True).encode("utf-8"),
            mode=0o600,
        )
        _add_bytes_to_tar(
            tf,
            ".cloudbuild_runner_step.sh",
            CLOUDBUILD_STEP_SCRIPT.encode("utf-8"),
            mode=0o755,
        )

    digest = hashlib.sha256(output_tar_gz.read_bytes()).hexdigest()
    return StagedArchive(
        tarball_path=output_tar_gz,
        sha256=digest,
        remote_task_path=remote_task_path,
        remote_plugin_path=remote_plugin_path,
        remote_skills=remote_skills,
        remote_mcp_configs=remote_mcp_configs,
    )


def ensure_staged_in_gcs(
    staged: StagedArchive,
    bucket_name: str,
    gcloud: Callable[..., Any],
    uploaded_cache: set[str],
) -> str:
    """Upload `staged.tarball_path` to `gs://<bucket>/staging/<sha256>.tar.gz` once."""
    clean_bucket = bucket_name.removeprefix("gs://").rstrip("/")
    gcs_uri = f"gs://{clean_bucket}/staging/{staged.sha256}.tar.gz"
    if gcs_uri in uploaded_cache:
        return gcs_uri

    exists = (
        gcloud(["storage", "ls", gcs_uri], expect_json=False, check=False) is not None
    )
    if not exists:
        _log(f"Uploading staged bundle ({staged.sha256[:12]}) to {gcs_uri}...")
        gcloud(["storage", "cp", str(staged.tarball_path), gcs_uri], expect_json=False)
    uploaded_cache.add(gcs_uri)
    return gcs_uri


def _parse_gcs_uri(gcs_uri: str) -> tuple[str, str]:
    """Parse a gs://<bucket>/<object> URI into (bucket, object)."""
    trimmed = gcs_uri.strip()
    if not trimmed.startswith("gs://"):
        raise ConfigError(f"Expected a gs:// URI, got '{gcs_uri}'.")
    rest = trimmed.removeprefix("gs://")
    bucket, sep, obj = rest.partition("/")
    if not bucket or not sep or not obj:
        raise ConfigError(f"Expected gs://<bucket>/<object>, got '{gcs_uri}'.")
    return bucket, obj


def build_cloudbuild_config(
    *,
    sa_project: str,
    sa_email: str,
    bucket_name: str,
    harbor_cmd_args: list[str] | None = None,
    machine_type: str = DEFAULT_MACHINE_TYPE,
    disk_size_gb: int = 100,
    timeout_sec: int = 5400,
    worker_pool: str = "",
    harbor_package: str = "harbor",
    source_gcs_uri: str = "",
) -> dict[str, Any]:
    """Build the Cloud Build configuration dictionary for a single Harbor trial."""
    del harbor_cmd_args, harbor_package
    clean_bucket = bucket_name.removeprefix("gs://").rstrip("/")
    norm_mt = machine_type.strip().upper().replace("-", "_")
    if norm_mt and norm_mt not in VALID_CLOUDBUILD_MACHINE_TYPES:
        valid_str = ", ".join(VALID_CLOUDBUILD_MACHINE_TYPES)
        raise ConfigError(
            f"Unsupported Cloud Build machineType '{machine_type}'. "
            f"Valid BuildOptions.machineType values are: {valid_str}"
        )

    options: dict[str, Any] = {
        "diskSizeGb": disk_size_gb,
        "logging": "CLOUD_LOGGING_ONLY",
    }
    if norm_mt and norm_mt != "UNSPECIFIED":
        options["machineType"] = norm_mt
    if worker_pool:
        options["pool"] = {"name": worker_pool}

    cfg: dict[str, Any] = {
        "serviceAccount": f"projects/{sa_project}/serviceAccounts/{sa_email}",
        "timeout": f"{int(timeout_sec)}s",
        "options": options,
        "substitutions": {
            "_SANDBOX_PROJECT": "",
            "_TARGET_REGION": "",
            "_REMOTE_TASK_PATH": "",
            "_REMOTE_PLUGIN_PATH": "",
            "_JOBS_BUCKET": clean_bucket,
            "_SA_EMAIL": sa_email,
        },
        "steps": [
            {
                "id": "run-harbor-trial",
                "name": "gcr.io/google.com/cloudsdktool/google-cloud-cli:slim",
                "entrypoint": "bash",
                "env": [
                    "BUILD_ID=$BUILD_ID",
                    "WORKER_PROJECT=$PROJECT_ID",
                    "SANDBOX_PROJECT=${_SANDBOX_PROJECT}",
                    "TARGET_REGION=${_TARGET_REGION}",
                    "REMOTE_TASK_PATH=${_REMOTE_TASK_PATH}",
                    "REMOTE_PLUGIN_PATH=${_REMOTE_PLUGIN_PATH}",
                    "JOBS_BUCKET=${_JOBS_BUCKET}",
                    "SA_EMAIL=${_SA_EMAIL}",
                ],
                "args": ["/workspace/.cloudbuild_runner_step.sh"],
            }
        ],
    }
    if source_gcs_uri:
        src_bucket, src_object = _parse_gcs_uri(source_gcs_uri)
        cfg["source"] = {
            "storageSource": {
                "bucket": src_bucket,
                "object": src_object,
            }
        }
    return cfg


def run_builds_with_project_pool(
    *,
    trials: list[TrialBuildItem],
    sandbox_projects: list[str],
    worker_project: str,
    region: str,
    bucket_name: str,
    sa_email: str,
    harbor_args: list[str],
    remote_plugin_path: str,
    machine_type: str,
    disk_size_gb: int,
    timeout_sec: int,
    worker_pool: str,
    poll_interval_sec: int,
    gcloud: Callable[..., Any],
    sleep_fn: Callable[[float], None] = time.sleep,
    sa_project: str | None = None,
    harbor_package: str = "harbor",
) -> list[CompletedBuild]:
    """Schedule Cloud Build builds across `sandbox_projects`, rotating projects as builds finish."""
    if not sandbox_projects:
        raise ConfigError("At least one --sandbox-project is required to run builds.")

    effective_poll = max(MIN_POLL_INTERVAL_SEC, int(poll_interval_sec))
    clean_bucket = bucket_name.removeprefix("gs://").rstrip("/")
    effective_sa_project = sa_project or sa_email.split("@", 1)[1].removesuffix(
        ".iam.gserviceaccount.com"
    )

    available_projects = list(dict.fromkeys(sandbox_projects))
    pending = list(trials)
    # build_id -> (TrialBuildItem, sandbox_project)
    active: dict[str, tuple[TrialBuildItem, str]] = {}
    completed: list[CompletedBuild] = []

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = pathlib.Path(tmp_dir)
        cfg_file = tmp_root / "cloudbuild.json"

        while pending or active:
            while pending and available_projects:
                item = pending.pop(0)
                sb_project = available_projects.pop(0)

                cb_config = build_cloudbuild_config(
                    sa_project=effective_sa_project,
                    sa_email=sa_email,
                    bucket_name=clean_bucket,
                    harbor_cmd_args=harbor_args,
                    machine_type=machine_type,
                    disk_size_gb=disk_size_gb,
                    timeout_sec=timeout_sec,
                    worker_pool=worker_pool,
                    harbor_package=harbor_package,
                    source_gcs_uri=item.source_gcs_uri,
                )
                cfg_file.write_text(json.dumps(cb_config, indent=2), encoding="utf-8")

                subs = (
                    f"_SANDBOX_PROJECT={sb_project},"
                    f"_TARGET_REGION={region},"
                    f"_REMOTE_TASK_PATH={item.remote_task_path},"
                    f"_REMOTE_PLUGIN_PATH={item.remote_plugin_path or remote_plugin_path},"
                    f"_JOBS_BUCKET={clean_bucket},"
                    f"_SA_EMAIL={sa_email}"
                )
                submit_res = gcloud(
                    [
                        "builds",
                        "submit",
                        "--no-source",
                        f"--project={worker_project}",
                        f"--region={region}",
                        f"--config={cfg_file}",
                        f"--substitutions={subs}",
                        "--async",
                    ],
                    expect_json=True,
                )
                build_id = str(
                    submit_res.get("id")
                    or submit_res.get("metadata", {}).get("build", {}).get("id", "")
                ).strip()
                if not build_id:
                    raise GcloudError(
                        f"Could not extract build ID from gcloud builds submit output: {submit_res}"
                    )
                _log(
                    f"Submitted build {build_id} for {item.task_name} "
                    f"(attempt {item.attempt_index}) on sandbox project {sb_project}: "
                    f"{cloud_build_console_url(build_id, region, worker_project)}"
                )
                active[build_id] = (item, sb_project)

            if not active:
                break

            sleep_fn(effective_poll)

            for build_id in list(active.keys()):
                desc = gcloud(
                    [
                        "builds",
                        "describe",
                        build_id,
                        f"--project={worker_project}",
                        f"--region={region}",
                    ],
                    expect_json=True,
                )
                status = str(desc.get("status", "UNKNOWN")).upper()
                if status in TERMINAL_BUILD_STATUSES:
                    item, sb_project = active.pop(build_id)
                    available_projects.append(sb_project)
                    gcs_job_uri = f"gs://{clean_bucket}/jobs/{build_id}"
                    failure_info = desc.get("failureInfo")
                    failure_detail = (
                        str(failure_info.get("detail", "")).strip()
                        if isinstance(failure_info, dict)
                        else ""
                    )
                    detail_suffix = f" ({failure_detail})" if failure_detail else ""
                    _log(
                        f"Build {build_id} ({item.task_name} attempt {item.attempt_index} "
                        f"on {sb_project}) finished with status: {status}{detail_suffix} -> {gcs_job_uri} | "
                        f"{cloud_build_console_url(build_id, region, worker_project)}"
                    )
                    completed.append(
                        CompletedBuild(
                            build_id=build_id,
                            task_name=item.task_name,
                            attempt_index=item.attempt_index,
                            sandbox_project=sb_project,
                            status=status,
                            gcs_job_uri=gcs_job_uri,
                        )
                    )

    return completed


def _eligible_k_values(max_k: int) -> list[int]:
    k_values: set[int] = set()
    k = 2
    while k <= max_k:
        k_values.add(k)
        k *= 2
    k = 5
    while k <= max_k:
        k_values.add(k)
        k += 5
    return sorted(k_values)


def _pass_at_k_for_task(n: int, c: int, k: int) -> float:
    if n - c < k:
        return 1.0
    product = 1.0
    for i in range(k):
        product *= (n - c - i) / (n - i)
    return 1.0 - product


def _compute_pass_at_k_for_trials(
    trial_results: list[dict[str, Any]],
) -> dict[int, float]:
    task_successes: dict[str, list[int]] = defaultdict(list)
    for tr in trial_results:
        verifier_res = tr.get("verifier_result") or {}
        rewards = verifier_res.get("rewards")
        task_name = str(tr.get("task_name", "unknown"))
        if rewards is None:
            task_successes[task_name].append(0)
            continue
        if len(rewards) != 1:
            return {}
        val = next(iter(rewards.values()))
        if not isinstance(val, (int, float)) or val not in (0, 1):
            return {}
        task_successes[task_name].append(int(val))

    if not task_successes:
        return {}
    min_trials = min(len(s) for s in task_successes.values())
    return {
        k: sum(_pass_at_k_for_task(len(s), sum(s), k) for s in task_successes.values())
        / len(task_successes)
        for k in _eligible_k_values(min_trials)
    }


def _aggregate_reward_dicts(
    rewards_list: list[dict[str, float | int] | None],
) -> dict[str, float]:
    reward_keys = sorted(
        {key for r in rewards_list if isinstance(r, dict) for key in r}
    )
    if not reward_keys:
        return {}
    if len(reward_keys) == 1:
        vals = [
            0.0 if not isinstance(r, dict) else float(next(iter(r.values()), 0.0))
            for r in rewards_list
        ]
        return {"mean": sum(vals) / len(vals)}
    return {
        key: sum(
            0.0 if not isinstance(r, dict) else float(r.get(key, 0.0))
            for r in rewards_list
        )
        / len(rewards_list)
        for key in reward_keys
    }


def assemble_job_results(
    *,
    build_job_dirs: list[pathlib.Path],
    output_job_dir: pathlib.Path,
    n_concurrent_trials: int,
    build_metadata: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Assemble multiple single-trial Cloud Build Harbor job directories into one unified Harbor job."""
    output_job_dir.mkdir(parents=True, exist_ok=True)
    unified_job_id = str(uuid.uuid4())
    extra_meta_by_build = build_metadata or {}

    merged_agents: list[dict[str, Any]] = []
    merged_tasks: list[dict[str, Any]] = []
    seen_task_paths: set[str] = set()
    merged_lock_trials: list[dict[str, Any]] = []
    base_lock: dict[str, Any] | None = None
    job_logs: list[str] = []
    trial_results: list[dict[str, Any]] = []

    for bdir in build_job_dirs:
        if not bdir.is_dir():
            continue

        cfg_path = bdir / "config.json"
        if cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                if not merged_agents and cfg.get("agents"):
                    merged_agents = cfg["agents"]
                for t in cfg.get("tasks", []):
                    t_key = json.dumps(t, sort_keys=True)
                    if t_key not in seen_task_paths:
                        seen_task_paths.add(t_key)
                        merged_tasks.append(t)
            except (OSError, ValueError):
                pass

        lock_path = bdir / "lock.json"
        if lock_path.is_file():
            try:
                lk = json.loads(lock_path.read_text(encoding="utf-8"))
                if base_lock is None:
                    base_lock = lk
                merged_lock_trials.extend(lk.get("trials", []))
            except (OSError, ValueError):
                pass

        log_path = bdir / "job.log"
        if log_path.is_file():
            try:
                content = log_path.read_text(encoding="utf-8")
                if content.strip():
                    job_logs.append(f"=== {bdir.name} ===\n" + content)
            except OSError:
                pass
        step_log_path = bdir / "cloud_build_step.log"
        if step_log_path.is_file():
            try:
                step_content = step_log_path.read_text(encoding="utf-8")
                if step_content.strip():
                    job_logs.append(
                        f"=== {bdir.name} (cloud_build_step.log) ===\n" + step_content
                    )
            except OSError:
                pass
        status_path = bdir / "cloud_build_status.json"
        if status_path.is_file():
            try:
                st = json.loads(status_path.read_text(encoding="utf-8"))
                _log(
                    f"WARNING: Build {st.get('build_id', bdir.name)} on "
                    f"{st.get('sandbox_project', 'unknown')} exited with code "
                    f"{st.get('exit_code')} before producing a Harbor result.json"
                )
            except (OSError, ValueError):
                pass

        build_env_kwargs = extra_meta_by_build.get(bdir.name, {})
        for child in sorted(p for p in bdir.iterdir() if p.is_dir()):
            trial_res_path = child / "result.json"
            if not trial_res_path.is_file():
                continue

            dest_trial_dir = output_job_dir / child.name
            if dest_trial_dir.exists():
                shutil.rmtree(dest_trial_dir)
            shutil.copytree(child, dest_trial_dir)

            t_cfg_path = dest_trial_dir / "config.json"
            if t_cfg_path.is_file():
                try:
                    t_cfg = json.loads(t_cfg_path.read_text(encoding="utf-8"))
                    t_cfg["job_id"] = unified_job_id
                    t_cfg["trials_dir"] = str(output_job_dir)
                    if build_env_kwargs:
                        env_section = t_cfg.setdefault("environment", {})
                        if isinstance(env_section, dict):
                            kw = env_section.setdefault("kwargs", {})
                            if isinstance(kw, dict):
                                kw.update(build_env_kwargs)
                    t_cfg_path.write_text(
                        json.dumps(t_cfg, indent=4) + "\n", encoding="utf-8"
                    )
                except (OSError, ValueError):
                    pass

            try:
                t_res = json.loads(
                    (dest_trial_dir / "result.json").read_text(encoding="utf-8")
                )
                t_res["trial_uri"] = dest_trial_dir.resolve().as_uri()
                if isinstance(t_res.get("config"), dict):
                    t_res["config"]["job_id"] = unified_job_id
                    t_res["config"]["trials_dir"] = str(output_job_dir)
                    if build_env_kwargs:
                        env_section = t_res["config"].setdefault("environment", {})
                        if isinstance(env_section, dict):
                            kw = env_section.setdefault("kwargs", {})
                            if isinstance(kw, dict):
                                kw.update(build_env_kwargs)
                (dest_trial_dir / "result.json").write_text(
                    json.dumps(t_res, indent=4) + "\n", encoding="utf-8"
                )
                trial_results.append(t_res)
            except (OSError, ValueError):
                pass

    # Write merged config.json
    merged_config: dict[str, Any] = {
        "n_concurrent_trials": n_concurrent_trials,
        "agents": merged_agents,
        "tasks": merged_tasks,
    }
    (output_job_dir / "config.json").write_text(
        json.dumps(merged_config, indent=4) + "\n", encoding="utf-8"
    )

    # Write merged lock.json
    if base_lock is not None:
        base_lock["n_concurrent_trials"] = n_concurrent_trials
        base_lock["trials"] = merged_lock_trials
        (output_job_dir / "lock.json").write_text(
            json.dumps(base_lock, indent=4) + "\n", encoding="utf-8"
        )

    # Write combined job.log
    (output_job_dir / "job.log").write_text("\n".join(job_logs), encoding="utf-8")

    # Compute aggregated JobStats and JobResult
    now_iso = datetime.now(UTC).isoformat()
    started_candidates = [
        str(tr["started_at"]) for tr in trial_results if tr.get("started_at")
    ]
    finished_candidates = [
        str(tr["finished_at"]) for tr in trial_results if tr.get("finished_at")
    ]
    started_at = min(started_candidates) if started_candidates else now_iso
    finished_at = max(finished_candidates) if finished_candidates else now_iso

    evals_map: dict[str, dict[str, Any]] = {}
    eval_rewards: dict[str, list[dict[str, float | int] | None]] = defaultdict(list)
    eval_trials: dict[str, list[dict[str, Any]]] = defaultdict(list)

    n_errored = 0
    n_cancelled = 0
    total_input: int | None = None
    total_cache: int | None = None
    total_output: int | None = None
    total_cost: float | None = None

    for tr in trial_results:
        agent_info = tr.get("agent_info") or {}
        agent_name = str(agent_info.get("name") or "unknown")
        model_info = agent_info.get("model_info") or {}
        model_name = model_info.get("name")
        dataset_name = str(tr.get("source") or "adhoc")
        evals_key = (
            f"{agent_name}__{model_name}__{dataset_name}"
            if model_name
            else f"{agent_name}__{dataset_name}"
        )

        ev = evals_map.setdefault(
            evals_key,
            {
                "n_trials": 0,
                "n_errors": 0,
                "metrics": [],
                "pass_at_k": {},
                "reward_stats": {},
                "exception_stats": {},
            },
        )
        eval_trials[evals_key].append(tr)

        verifier_res = tr.get("verifier_result") or {}
        rewards = verifier_res.get("rewards")
        trial_name = str(tr.get("trial_name", ""))
        if isinstance(rewards, dict):
            ev["n_trials"] += 1
            eval_rewards[evals_key].append(rewards)
            for r_key, r_val in rewards.items():
                r_bucket = ev["reward_stats"].setdefault(r_key, {})
                r_bucket.setdefault(str(r_val), []).append(trial_name)
        else:
            eval_rewards[evals_key].append(None)

        exc_info = tr.get("exception_info")
        if isinstance(exc_info, dict) and exc_info.get("exception_type"):
            exc_type = str(exc_info["exception_type"])
            ev["exception_stats"].setdefault(exc_type, []).append(trial_name)
            ev["n_errors"] += 1
            n_errored += 1
            if exc_type == "CancelledError":
                n_cancelled += 1

        agent_res = tr.get("agent_result") or {}
        if isinstance(agent_res.get("n_input_tokens"), int):
            total_input = (total_input or 0) + int(agent_res["n_input_tokens"])
        if isinstance(agent_res.get("n_cache_tokens"), int):
            total_cache = (total_cache or 0) + int(agent_res["n_cache_tokens"])
        if isinstance(agent_res.get("n_output_tokens"), int):
            total_output = (total_output or 0) + int(agent_res["n_output_tokens"])
        if isinstance(agent_res.get("cost_usd"), (int, float)):
            total_cost = (total_cost or 0.0) + float(agent_res["cost_usd"])

    for evals_key, ev in evals_map.items():
        agg = _aggregate_reward_dicts(eval_rewards[evals_key])
        if agg:
            ev["metrics"] = [agg]
        ev["pass_at_k"] = _compute_pass_at_k_for_trials(eval_trials[evals_key])

    job_result: dict[str, Any] = {
        "id": unified_job_id,
        "started_at": started_at,
        "updated_at": finished_at,
        "finished_at": finished_at,
        "n_total_trials": len(trial_results),
        "stats": {
            "n_completed_trials": len(trial_results),
            "n_errored_trials": n_errored,
            "n_running_trials": 0,
            "n_pending_trials": 0,
            "n_cancelled_trials": n_cancelled,
            "n_retries": 0,
            "evals": evals_map,
            "n_input_tokens": total_input,
            "n_cache_tokens": total_cache,
            "n_output_tokens": total_output,
            "cost_usd": total_cost,
        },
    }
    (output_job_dir / "result.json").write_text(
        json.dumps(job_result, indent=4) + "\n", encoding="utf-8"
    )
    return job_result


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Bootstrap a Harbor worker project and run Harbor Google Cloud tasks "
            "in Cloud Build across a pool of disposable sandbox projects."
        )
    )
    parser.add_argument(
        "--project",
        help="Harbor worker project ID (fallback: GOOGLE_CLOUD_PROJECT env, then gcloud config).",
    )
    parser.add_argument(
        "--region",
        help=f"Google Cloud region (fallback: gcloud compute/region with warning, else prompt [{DEFAULT_REGION}]).",
    )
    parser.add_argument(
        "--service-account",
        default=DEFAULT_SA_NAME,
        help=f"Cloud Build service account name or email (default: {DEFAULT_SA_NAME}).",
    )
    parser.add_argument(
        "--bucket",
        help="GCS bucket name for Harbor jobs (default: harbor-jobs-{worker_project_id}).",
    )
    parser.add_argument(
        "--sandbox-project",
        "--sandbox-projects",
        dest="sandbox_projects",
        action="append",
        default=[],
        help="Disposable sandbox project ID(s) for running trials (repeatable or comma-separated).",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Assume 'yes' for all confirmation prompts.",
    )
    parser.add_argument(
        "--bootstrap-only",
        action="store_true",
        help="Only bootstrap the worker project, service account, bucket, and sandbox IAM bindings.",
    )
    parser.add_argument(
        "-p",
        "--path",
        dest="task_paths",
        action="append",
        default=[],
        help="Path to a Harbor task directory (repeatable).",
    )
    parser.add_argument(
        "-n",
        "-k",
        "--n-attempts",
        "--trials",
        dest="n_attempts",
        type=int,
        default=1,
        help="Number of trials to run per task (default: 1).",
    )
    parser.add_argument(
        "-a",
        "--agent",
        default="antigravity-cli",
        help="Harbor agent name (default: antigravity-cli).",
    )
    parser.add_argument(
        "-m",
        "--model",
        default="",
        help=(
            "Model name passed to `harbor run -m` (e.g. gemini-4-argon-medium, "
            "vertex_ai/gemini-4-argon-medium, or gemini/gemini-4-argon-medium)."
        ),
    )
    parser.add_argument(
        "--ak",
        "--agent-kwarg",
        dest="agent_kwargs",
        action="append",
        default=[],
        help="Agent kwarg passed to `harbor run --ak KEY=VALUE` (repeatable).",
    )
    parser.add_argument(
        "--ae",
        "--agent-env",
        dest="agent_envs",
        action="append",
        default=[],
        help="Agent env var passed to `harbor run --ae KEY=VALUE` (repeatable).",
    )
    parser.add_argument(
        "--mcp-config",
        dest="mcp_configs",
        action="append",
        default=[],
        help="MCP config file path passed to `harbor run --mcp-config` (repeatable).",
    )
    parser.add_argument(
        "--skill",
        dest="skills",
        action="append",
        default=[],
        help="Skill or plugin directory or URL (repeatable). Relative paths are automatically included.",
    )
    parser.add_argument(
        "--plugin",
        dest="plugins",
        action="append",
        default=[],
        help="Plugin or skill directory (repeatable). Relative paths are automatically included.",
    )
    parser.add_argument(
        "--include",
        dest="includes",
        action="append",
        default=[],
        help="Additional relative file or folder path to force-include in the Cloud Build archive even if matched by .gitignore/.gcloudignore (repeatable).",
    )
    parser.add_argument(
        "--job-name",
        default="",
        help="Assembled job name under jobs/ and gs://<bucket>/jobs/<job-name>.",
    )
    parser.add_argument(
        "--jobs-dir",
        default="jobs",
        help="Local jobs directory where assembled results are stored (default: jobs).",
    )
    parser.add_argument(
        "--no-download",
        action="store_true",
        help="Keep per-build results in GCS without downloading and assembling locally.",
    )
    parser.add_argument(
        "--machine-type",
        default=DEFAULT_MACHINE_TYPE,
        help=(
            f"Cloud Build machine type (default: {DEFAULT_MACHINE_TYPE}; "
            f"allowed: {', '.join(VALID_CLOUDBUILD_MACHINE_TYPES)})."
        ),
    )
    parser.add_argument(
        "--disk-size-gb",
        type=int,
        default=100,
        help="Cloud Build worker disk size in GB (default: 100).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=5400,
        help="Cloud Build timeout in seconds (default: 5400).",
    )
    parser.add_argument(
        "--worker-pool",
        default="",
        help="Optional Cloud Build Private Pool resource name.",
    )
    parser.add_argument(
        "--poll-interval",
        type=int,
        default=MIN_POLL_INTERVAL_SEC,
        help=f"Seconds between Cloud Build status checks (minimum & default: {MIN_POLL_INTERVAL_SEC}).",
    )
    parser.add_argument(
        "--harbor-package",
        default="harbor",
        help="Harbor package spec for `uv tool install` inside Cloud Build (default: harbor).",
    )
    parser.add_argument(
        "extra_harbor_args",
        nargs="*",
        help="Additional arguments forwarded to `harbor run` (pass after `--`).",
    )
    return parser.parse_args(argv)


def _expand_sandbox_projects(raw_list: list[str], env: dict[str, str]) -> list[str]:
    items = list(raw_list)
    if not items and env.get("HARBOR_SANDBOX_PROJECTS"):
        items.append(env["HARBOR_SANDBOX_PROJECTS"])
    result: list[str] = []
    for entry in items:
        for part in entry.split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in result:
                result.append(cleaned)
    return result


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    env = load_current_dir_dotenv()
    gcloud = GcloudRunner()

    try:
        worker_project = resolve_worker_project(args.project, env, gcloud)
        region = resolve_region(
            args.region,
            gcloud=gcloud,
            assume_yes=args.yes,
        )
        sa_spec = resolve_service_account(args.service_account, worker_project)
        bucket_name = (
            (
                args.bucket.strip()
                if args.bucket and args.bucket.strip()
                else f"harbor-jobs-{worker_project}"
            )
            .removeprefix("gs://")
            .rstrip("/")
        )
        sandbox_projects = _expand_sandbox_projects(args.sandbox_projects, env)
        job_name = args.job_name.strip() or datetime.now().strftime(
            "%Y-%m-%d__%H-%M-%S"
        )
        gcs_job_name = generate_gcs_job_name(job_name)

        _log(
            f"Local job: jobs/{job_name} | GCS job: gs://{bucket_name}/jobs/{gcs_job_name} | "
            f"Worker project: {worker_project} | Region: {region} | SA: {sa_spec.email}"
        )
        bootstrap_environment(
            worker_project=worker_project,
            region=region,
            bucket_name=bucket_name,
            sa_spec=sa_spec,
            sandbox_projects=sandbox_projects,
            gcloud=gcloud,
            assume_yes=args.yes,
        )

        if args.bootstrap_only:
            _log("Bootstrap complete (--bootstrap-only).")
            return 0

        if not args.task_paths:
            raise ConfigError(
                "No tasks specified. Pass at least one `-p / --path <task_dir>` (or use `--bootstrap-only`)."
            )
        if not sandbox_projects:
            raise ConfigError(
                "No sandbox projects specified. Pass at least one `--sandbox-project <project_id>`."
            )

        # Collect trial environment variables from .env / host env
        trial_env = {
            k: env[k] for k in FORWARDED_ENV_KEYS if env.get(k, "").strip() != ""
        }
        mcp_config_paths = [pathlib.Path(p) for p in args.mcp_configs]
        # The google-mcp-proxy allow-list and Stage 1 API enablement follow --mcp-config.
        if mcp_config_paths and not trial_env.get("GOOGLE_MCP_SERVERS"):
            derived = derive_google_mcp_servers(mcp_config_paths)
            if derived:
                trial_env["GOOGLE_MCP_SERVERS"] = derived

        extra = list(args.extra_harbor_args)
        if extra and extra[0] == "--":
            extra = extra[1:]

        harbor_args: list[str] = []
        if "-a" not in extra and "--agent" not in extra:
            harbor_args.extend(["-a", args.agent])
        if args.model and "-m" not in extra and "--model" not in extra:
            harbor_args.extend(["-m", args.model])
        for ak in args.agent_kwargs:
            harbor_args.extend(["--ak", ak])
        for ae in args.agent_envs:
            harbor_args.extend(["--ae", ae])
        harbor_args.extend(extra)

        harbor_args, explicit_provider = normalize_harbor_model_args(harbor_args, env)
        if explicit_provider == "vertex_ai":
            trial_env.pop("GEMINI_API_KEY", None)
            trial_env.pop("GOOGLE_API_KEY", None)

        # Harbor reads AGY_ADC_AUTH from the host env of `harbor run`, which the build
        # step populates from .trial_env.json (AGENT_GEMINI_PLATFORM_INFERENCE follows it).
        adc_auth, use_enterprise = resolve_agy_auth_env(
            harbor_args, env, explicit_provider=explicit_provider
        )
        if adc_auth is not None:
            trial_env["AGY_ADC_AUTH"] = adc_auth
        else:
            trial_env.pop("AGY_ADC_AUTH", None)
        if use_enterprise is not None:
            trial_env["GOOGLE_GENAI_USE_ENTERPRISE"] = use_enterprise
        else:
            trial_env.pop("GOOGLE_GENAI_USE_ENTERPRISE", None)
        _log(
            f"AGY_ADC_AUTH={adc_auth or 'unset'}, "
            f"GOOGLE_GENAI_USE_ENTERPRISE={use_enterprise or 'unset'}"
        )

        uploaded_cache: set[str] = set()
        trial_items: list[TrialBuildItem] = []

        with tempfile.TemporaryDirectory() as stage_tmp:
            stage_root = pathlib.Path(stage_tmp)
            for idx, raw_task in enumerate(args.task_paths):
                t_path = pathlib.Path(raw_task)
                tar_file = stage_root / f"bundle_{idx}_{t_path.name}.tar.gz"
                staged = create_staged_archive(
                    task_path=t_path,
                    plugin_paths=[pathlib.Path(p) for p in args.plugins],
                    skill_paths=args.skills,
                    mcp_config_paths=mcp_config_paths,
                    include_paths=args.includes,
                    trial_env=trial_env,
                    output_tar_gz=tar_file,
                    harbor_args=harbor_args,
                    harbor_package=args.harbor_package,
                )
                gcs_source_uri = ensure_staged_in_gcs(
                    staged, bucket_name, gcloud, uploaded_cache
                )
                for attempt in range(1, max(1, args.n_attempts) + 1):
                    trial_items.append(
                        TrialBuildItem(
                            task_name=t_path.resolve().name,
                            attempt_index=attempt,
                            source_gcs_uri=gcs_source_uri,
                            remote_task_path=staged.remote_task_path,
                            remote_plugin_path=staged.remote_plugin_path,
                            remote_skills=staged.remote_skills,
                            remote_mcp_configs=staged.remote_mcp_configs,
                        )
                    )

        completed = run_builds_with_project_pool(
            trials=trial_items,
            sandbox_projects=sandbox_projects,
            worker_project=worker_project,
            region=region,
            bucket_name=bucket_name,
            sa_email=sa_spec.email,
            sa_project=sa_spec.project,
            harbor_args=harbor_args,
            remote_plugin_path="",
            machine_type=args.machine_type,
            disk_size_gb=args.disk_size_gb,
            timeout_sec=args.timeout,
            worker_pool=args.worker_pool,
            poll_interval_sec=args.poll_interval,
            gcloud=gcloud,
            harbor_package=args.harbor_package,
        )

        if not args.no_download and completed:
            local_job_dir = pathlib.Path(args.jobs_dir).resolve() / job_name
            with tempfile.TemporaryDirectory() as dl_tmp:
                dl_root = pathlib.Path(dl_tmp)
                build_dirs: list[pathlib.Path] = []
                build_metadata: dict[str, dict[str, str]] = {}
                for cb in completed:
                    bdir = dl_root / cb.build_id
                    bdir.mkdir(parents=True, exist_ok=True)
                    gcloud(
                        [
                            "storage",
                            "rsync",
                            "--recursive",
                            cb.gcs_job_uri,
                            str(bdir),
                        ],
                        expect_json=False,
                        check=False,
                    )
                    build_dirs.append(bdir)
                    build_metadata[cb.build_id] = {
                        "sandbox_project": cb.sandbox_project,
                        "worker_project": worker_project,
                        "region": region,
                        "cloud_build_id": cb.build_id,
                    }

                job_result = assemble_job_results(
                    build_job_dirs=build_dirs,
                    output_job_dir=local_job_dir,
                    n_concurrent_trials=len(sandbox_projects),
                    build_metadata=build_metadata,
                )
                assembled_gcs_uri = f"gs://{bucket_name}/jobs/{gcs_job_name}"
                _log(
                    f"Assembled {job_result['n_total_trials']} trial(s) into {local_job_dir} "
                    f"and uploading to {assembled_gcs_uri}..."
                )
                gcloud(
                    [
                        "storage",
                        "rsync",
                        "--recursive",
                        str(local_job_dir),
                        assembled_gcs_uri,
                    ],
                    expect_json=False,
                    check=False,
                )
                print(json.dumps(job_result, indent=2))

        failed = [c for c in completed if c.status != "SUCCESS"]
        return 1 if failed else 0

    except (ConfigError, GcloudError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
