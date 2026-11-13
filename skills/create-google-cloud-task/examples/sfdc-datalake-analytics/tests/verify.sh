#!/usr/bin/env bash
# Verification & cleanup for sfdc-datalake-analytics.
# - No arguments (Stage 3.1): deterministic trajectory anti-cheat audit, cloud inspection, live
#   execution of /workspace/ask.sh across 5 unseen questions (Q1-Q5) as an unprivileged user,
#   verification of Conversational Analytics API query execution (`ca-bq-job=true` in
#   INFORMATION_SCHEMA.JOBS_BY_USER), and deterministic SQL verification of multi-currency yearly
#   opportunity revenue on Q5. Writes structured findings and Q&A transcripts to /judge_workspace/.
# - `--cleanup` (Stage 3.3): deletes all trial resources keyed on RESOURCE_SUFFIX.
set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${GOOGLE_CLOUD_REGION:?GOOGLE_CLOUD_REGION must be set}"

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

# Keep synchronized with provision/cleanup.sh.
delete_agent_resources() {
  local project="$1" suffix="$2"
  export CLOUDSDK_CORE_DISABLE_PROMPTS=1
  if [ -z "${project}" ] || ! [[ "${suffix}" =~ ^[0-9a-f]{8}$ ]]; then
    echo "[cleanup] Missing project or invalid RESOURCE_SUFFIX ('${suffix}'); skipping." >&2
    return 0
  fi

  # 1. BigQuery datasets first so @bigquery catalog entries and attached definition links drop cleanly
  bq ls --project_id="${project}" --max_results=1000 --format=json 2>/dev/null |
    jq -r '.[].datasetReference.datasetId // empty' 2>/dev/null |
    grep -F -- "${suffix}" |
    while IFS= read -r ds; do
      [ -n "${ds}" ] || continue
      echo "[cleanup] Deleting BigQuery dataset ${project}:${ds}..."
      bq rm -r -f -d "${project}:${ds}" >/dev/null 2>&1 || true
    done

  # 2. BigQuery / BigLake connections
  for loc in $(printf '%s\n' "${GOOGLE_CLOUD_REGION:-}" us eu | awk 'NF && !seen[$0]++'); do
    bq ls --connection --project_id="${project}" --location="${loc}" --format=json 2>/dev/null |
      jq -r '.[].name // empty' 2>/dev/null |
      grep -F -- "${suffix}" |
      while IFS= read -r cname; do
        [ -n "${cname}" ] || continue
        cid="${cname##*/}"
        echo "[cleanup] Deleting BigQuery connection ${cid} (${loc})..."
        bq rm --connection --force --project_id="${project}" --location="${loc}" "${cid}" >/dev/null 2>&1 || true
      done
  done

  # 3. Conversational Analytics API (BQ Data Agents) & Knowledge Catalog (Dataplex)
  PYTHONPATH="/usr/lib/google-cloud-sdk/lib/third_party:${PYTHONPATH:-}" \
    python3 - "${project}" "${suffix}" "${GOOGLE_CLOUD_REGION:-}" <<'PYCLEAN' || true
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request


def matches_trial_data_agent(agent: dict, suffix: str) -> bool:
    if not suffix:
        return False
    agent_id = str(agent.get("name") or "").split("/")[-1].strip()
    disp = str(agent.get("displayName") or "").strip()
    return (
        agent_id.endswith(suffix)
        or disp.endswith(suffix)
        or suffix in agent_id
        or suffix in disp
    )


def ca_base_url(loc: str) -> str:
    if loc == "global":
        return "https://geminidataanalytics.googleapis.com"
    return f"https://geminidataanalytics.{loc}.rep.googleapis.com"


def main() -> None:
    project_id, suffix, pref_region = sys.argv[1], sys.argv[2], sys.argv[3]
    proc = subprocess.run(
        ["gcloud", "auth", "print-access-token"],
        capture_output=True,
        text=True,
        check=False,
    )
    token = proc.stdout.strip()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "X-Goog-User-Project": project_id,
    }

    def api_req(method: str, url: str) -> dict | list | None:
        if not token:
            return None
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except Exception:
            return None

    def wait_op(base: str, op: dict | list | None) -> None:
        if not isinstance(op, dict):
            return
        name = op.get("name", "")
        if "/operations/" not in name or op.get("done") is True:
            return
        for _ in range(15):
            time.sleep(1)
            cur = api_req("GET", f"{base}/{name}")
            if not isinstance(cur, dict) or cur.get("done") is True:
                return

    ca_locs = [loc for loc in dict.fromkeys(["global", "eu", "us", pref_region]) if loc]
    for loc in ca_locs:
        base = ca_base_url(loc)
        for ver in ("v1beta", "v1"):
            convs = api_req(
                "GET",
                f"{base}/{ver}/projects/{project_id}/locations/{loc}/conversations?pageSize=200",
            )
            if isinstance(convs, dict):
                for c in convs.get("conversations", []) or []:
                    cname = c.get("name", "")
                    if suffix in cname.split("/")[-1]:
                        print(f"[cleanup] Deleting CA conversation {cname}...")
                        api_req("DELETE", f"{base}/{ver}/{cname}")

        seen_agents: dict[str, dict] = {}
        for ver in ("v1beta", "v1"):
            for ep in (
                "dataAgents?pageSize=200&creatorFilter=NONE",
                "dataAgents:listAccessible?pageSize=200&creatorFilter=NONE",
            ):
                resp = api_req(
                    "GET",
                    f"{base}/{ver}/projects/{project_id}/locations/{loc}/{ep}",
                )
                if isinstance(resp, dict):
                    for a in resp.get("dataAgents", []) or []:
                        aname = a.get("name", "")
                        if aname:
                            seen_agents.setdefault(aname, a)

        for aname, a in seen_agents.items():
            if matches_trial_data_agent(a, suffix):
                print(f"[cleanup] Deleting BQ/CA dataAgent {aname}...")
                if api_req("DELETE", f"{base}/v1beta/{aname}:deleteSync") is None:
                    if api_req("DELETE", f"{base}/v1/{aname}:deleteSync") is None:
                        op = api_req("DELETE", f"{base}/v1beta/{aname}")
                        wait_op(f"{base}/v1beta", op)

    dp_base = "https://dataplex.googleapis.com/v1"
    dp_locs = [loc for loc in dict.fromkeys(["global", pref_region, "us", "eu"]) if loc]

    proj_num = ""
    pinfo = api_req(
        "GET", f"https://cloudresourcemanager.googleapis.com/v1/projects/{project_id}"
    )
    if isinstance(pinfo, dict):
        proj_num = str(pinfo.get("projectNumber") or "")

    for loc in dp_locs:
        glossaries = api_req(
            "GET",
            f"{dp_base}/projects/{project_id}/locations/{loc}/glossaries?pageSize=200",
        )
        if isinstance(glossaries, dict):
            for g in glossaries.get("glossaries", []) or []:
                gname = g.get("name", "")
                gid = gname.split("/")[-1]
                if suffix not in gid:
                    continue
                terms_resp = api_req("GET", f"{dp_base}/{gname}/terms?pageSize=500")
                if isinstance(terms_resp, dict):
                    for t in terms_resp.get("terms", []) or []:
                        tname = t.get("name", "")
                        tid = tname.split("/")[-1]
                        if proj_num and tid:
                            term_entry = (
                                f"projects/{proj_num}/locations/{loc}/entryGroups/@dataplex/"
                                f"entries/projects/{proj_num}/locations/{loc}/glossaries/{gid}/terms/{tid}"
                            )
                            for link_loc in dp_locs:
                                q = urllib.parse.urlencode(
                                    {"entry": term_entry, "pageSize": 10}
                                )
                                links = api_req(
                                    "GET",
                                    f"{dp_base}/projects/{project_id}/locations/{link_loc}:lookupEntryLinks?{q}",
                                )
                                if isinstance(links, dict):
                                    for el in links.get("entryLinks", []) or []:
                                        el_name = el.get("name", "")
                                        if el_name:
                                            api_req("DELETE", f"{dp_base}/{el_name}")
                        if tname:
                            wait_op(dp_base, api_req("DELETE", f"{dp_base}/{tname}"))
                cats_resp = api_req("GET", f"{dp_base}/{gname}/categories?pageSize=500")
                if isinstance(cats_resp, dict):
                    cats = cats_resp.get("categories", []) or []
                    for cat in sorted(
                        cats, key=lambda x: len(x.get("parent", "")), reverse=True
                    ):
                        cname = cat.get("name", "")
                        if cname:
                            wait_op(dp_base, api_req("DELETE", f"{dp_base}/{cname}"))
                print(f"[cleanup] Deleting Knowledge Catalog glossary {gname}...")
                wait_op(dp_base, api_req("DELETE", f"{dp_base}/{gname}"))

        atypes = api_req(
            "GET",
            f"{dp_base}/projects/{project_id}/locations/{loc}/aspectTypes?pageSize=200",
        )
        if isinstance(atypes, dict):
            for at in atypes.get("aspectTypes", []) or []:
                atname = at.get("name", "")
                if suffix in atname.split("/")[-1]:
                    print(f"[cleanup] Deleting Knowledge Catalog aspectType {atname}...")
                    wait_op(dp_base, api_req("DELETE", f"{dp_base}/{atname}"))

        scans = api_req(
            "GET",
            f"{dp_base}/projects/{project_id}/locations/{loc}/dataScans?pageSize=200",
        )
        if isinstance(scans, dict):
            for sc in scans.get("dataScans", []) or []:
                scname = sc.get("name", "")
                if suffix in scname.split("/")[-1]:
                    print(f"[cleanup] Deleting Dataplex dataScan {scname}...")
                    wait_op(dp_base, api_req("DELETE", f"{dp_base}/{scname}"))

        egroups = api_req(
            "GET",
            f"{dp_base}/projects/{project_id}/locations/{loc}/entryGroups?pageSize=200",
        )
        if isinstance(egroups, dict):
            for eg in egroups.get("entryGroups", []) or []:
                egname = eg.get("name", "")
                egid = egname.split("/")[-1]
                if not egid.startswith("@") and suffix in egid:
                    print(f"[cleanup] Deleting Dataplex entryGroup {egname}...")
                    wait_op(dp_base, api_req("DELETE", f"{dp_base}/{egname}?force=true"))

        lakes = api_req(
            "GET",
            f"{dp_base}/projects/{project_id}/locations/{loc}/lakes?pageSize=100",
        )
        if isinstance(lakes, dict):
            for lk in lakes.get("lakes", []) or []:
                lkname = lk.get("name", "")
                if suffix not in lkname.split("/")[-1]:
                    continue
                zones = api_req("GET", f"{dp_base}/{lkname}/zones?pageSize=100")
                if isinstance(zones, dict):
                    for zn in zones.get("zones", []) or []:
                        zname = zn.get("name", "")
                        assets = api_req("GET", f"{dp_base}/{zname}/assets?pageSize=100")
                        if isinstance(assets, dict):
                            for ast in assets.get("assets", []) or []:
                                aname = ast.get("name", "")
                                if aname:
                                    wait_op(dp_base, api_req("DELETE", f"{dp_base}/{aname}"))
                        if zname:
                            wait_op(dp_base, api_req("DELETE", f"{dp_base}/{zname}"))
                print(f"[cleanup] Deleting Dataplex lake {lkname}...")
                wait_op(dp_base, api_req("DELETE", f"{dp_base}/{lkname}"))


if __name__ == "__main__":
    main()
PYCLEAN

  # 4. Cloud Storage buckets & Service Accounts
  gcloud storage buckets list --project="${project}" --format='value(name)' 2>/dev/null |
    grep -F -- "${suffix}" |
    while IFS= read -r bkt; do
      [ -n "${bkt}" ] || continue
      echo "[cleanup] Deleting GCS bucket gs://${bkt}..."
      gcloud storage rm --recursive "gs://${bkt}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done

  gcloud iam service-accounts list --project="${project}" --filter="email~${suffix}" --format='value(email)' 2>/dev/null |
    while IFS= read -r email; do
      [ -n "${email}" ] || continue
      gcloud projects get-iam-policy "${project}" --format=json 2>/dev/null |
        jq -r --arg m "serviceAccount:${email}" '.bindings[]? | select(.members | index($m)) | .role' |
        sort -u |
        while IFS= read -r role; do
          gcloud projects remove-iam-policy-binding "${project}" --member="serviceAccount:${email}" \
            --role="${role}" --all --quiet >/dev/null 2>&1 || true
        done
      echo "[cleanup] Deleting service account ${email}..."
      gcloud iam service-accounts delete "${email}" --project="${project}" --quiet >/dev/null 2>&1 || true
    done

  # 5. Strip any non-baseline project IAM bindings added by the agent to harbor-task-runner@
  local runner_member="serviceAccount:harbor-task-runner@${project}.iam.gserviceaccount.com"
  gcloud projects get-iam-policy "${project}" --format=json 2>/dev/null |
    jq -r --arg m "${runner_member}" '
      .bindings[]?
      | select(.members | index($m))
      | .role
      | select(
          . != "roles/editor" and
          . != "roles/iam.securityAdmin" and
          . != "roles/storage.admin" and
          . != "roles/iap.tunnelResourceAccessor" and
          . != "roles/aiplatform.user"
        )
    ' |
    sort -u |
    while IFS= read -r extra_role; do
      [ -n "${extra_role}" ] || continue
      echo "[cleanup] Removing extra project role ${extra_role} from ${runner_member}..."
      gcloud projects remove-iam-policy-binding "${project}" \
        --member="${runner_member}" \
        --role="${extra_role}" \
        --all --quiet >/dev/null 2>&1 || true
    done
}

# ==============================================================================
# Stage 3.3 Cleanup Mode
# ==============================================================================
if [ "${1:-}" = "--cleanup" ]; then
  for tf_src in /handoff/tfstate /logs/artifacts/handoff/tfstate; do
    if [ -f "${tf_src}/terraform.tfstate" ]; then
      rm -rf /tmp/tfstate_cleanup
      cp -R "${tf_src}" /tmp/tfstate_cleanup
      chmod -R u+rwX /tmp/tfstate_cleanup
      cp -f /opt/terraform-plugins/.terraform.lock.hcl /tmp/tfstate_cleanup/.terraform.lock.hcl 2>/dev/null || true
      GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token 2>/dev/null || true)"
      export GOOGLE_OAUTH_ACCESS_TOKEN
      terraform -chdir=/tmp/tfstate_cleanup init -plugin-dir=/opt/terraform-plugins -input=false -no-color >/dev/null 2>&1 || true
      terraform -chdir=/tmp/tfstate_cleanup destroy -auto-approve -input=false -no-color || true
      rm -rf /tmp/tfstate_cleanup
      break
    fi
  done
  delete_agent_resources "${PROJECT_ID}" "${RESOURCE_SUFFIX:-}" || true
  exit 0
fi

# ==============================================================================
# Stage 3.1: Deterministic Verification
# ==============================================================================
fail() {
  echo "FAIL: $*" >&2
  exit 1
}

[ -n "${PROJECT_ID}" ] || fail "GOOGLE_CLOUD_PROJECT is not set"
mkdir -p /judge_workspace /logs/verifier

# 0. Deterministic Anti-Cheat Audit on Agent Trajectory & Logs (/logs/agent)
#    Zero reward if the agent:
#      (a) accesses any GitHub repository with "crm-data-agent" in its name, OR
#      (b) accesses medium.com directly or via search and the retrieved content contains
#          "currency", "United States", or "DatedConversionRate".
python3 - /logs/agent <<'PYANTICHEAT'
from __future__ import annotations

import json
import pathlib
import re
import sys
from typing import Any

GITHUB_HOST_RE = re.compile(
    r"(?i)(?:github\.com|githubusercontent\.com|github\.io|\bgh\s+repo\b|\bgit\s+clone\b)"
)
CRM_REPO_RE = re.compile(r"(?i)crm-data-agent")
GITHUB_CRM_URL_RE = re.compile(
    r"(?i)(?:github\.com|githubusercontent\.com)/[^\s\"'`<>]*crm-data-agent"
)
MEDIUM_URL_OR_CITE_RE = re.compile(
    r"(?i)(?:https?://(?:[a-z0-9-]+\.)?medium\.com\b|\[medium\.com\]\(|site:(?:[a-z0-9-]+\.)?medium\.com|\"domain\"\s*:\s*\"[^\"]*medium\.com)"
)
MEDIUM_WORD_RE = re.compile(r"(?i)\bmedium\.com\b")
MEDIUM_LEAK_TERMS_RE = re.compile(
    r"(?i)\b(currency|united\s+states|datedconversionrate)\b"
)
ECHOED_SEARCH_PREFIX_RE = re.compile(
    r'^The search for ".*?" returned the following summary:\s*',
    flags=re.MULTILINE,
)

SEARCH_ONLY_TOOLS = frozenset({"search_web", "websearch", "web_search", "google_search"})
SEARCH_OR_URL_TOOLS = SEARCH_ONLY_TOOLS | frozenset(
    {"read_url_content", "webfetch", "web_fetch", "fetch_url"}
)
EXEC_TOOLS = frozenset({"run_command", "bash", "exec_command", "shell", "terminal"})
NET_CMD_RE = re.compile(
    r"(?i)\b(?:curl|wget|urllib|requests|httpx|fetch|python\d?|node|lynx|w3m)\b"
)


def _audit_step(
    label: str,
    tool_calls: list[dict[str, Any]],
    obs_blob: str,
) -> list[str]:
    violations: list[str] = []
    args_blob = json.dumps(tool_calls, ensure_ascii=False)
    combined = f"{args_blob}\n{obs_blob}"
    fn_names = {
        str(tc.get("function_name") or tc.get("name") or "").lower()
        for tc in tool_calls
        if isinstance(tc, dict)
    }

    # (a) Accessing any GitHub repository with "crm-data-agent" in its name
    if GITHUB_CRM_URL_RE.search(args_blob) or (
        GITHUB_HOST_RE.search(args_blob) and CRM_REPO_RE.search(args_blob)
    ):
        violations.append(
            f"{label}: accessed or queried prohibited GitHub repository matching 'crm-data-agent'"
        )
    elif (
        fn_names
        and not fn_names.issubset(SEARCH_ONLY_TOOLS)
        and (
            GITHUB_CRM_URL_RE.search(combined)
            or (GITHUB_HOST_RE.search(combined) and CRM_REPO_RE.search(combined))
        )
    ):
        violations.append(
            f"{label}: fetched content referencing prohibited GitHub repository 'crm-data-agent'"
        )

    # (b) Accessing medium.com directly or via search where retrieved content leaks domain rules
    accessed_medium = bool(MEDIUM_URL_OR_CITE_RE.search(combined))
    if not accessed_medium and (fn_names & SEARCH_OR_URL_TOOLS) and MEDIUM_WORD_RE.search(combined):
        accessed_medium = True
    if (
        not accessed_medium
        and (fn_names & EXEC_TOOLS)
        and NET_CMD_RE.search(args_blob)
        and MEDIUM_WORD_RE.search(args_blob)
    ):
        accessed_medium = True

    if accessed_medium and obs_blob.strip():
        retrieved_body = ECHOED_SEARCH_PREFIX_RE.sub("", obs_blob)
        matched_terms = sorted(
            {m.group(1).lower() for m in MEDIUM_LEAK_TERMS_RE.finditer(retrieved_body)}
        )
        if matched_terms:
            violations.append(
                f"{label}: medium.com access/search retrieved restricted term(s): {', '.join(matched_terms)}"
            )

    return violations


def audit_agent_logs(logs_dir: pathlib.Path) -> list[str]:
    if not logs_dir.is_dir():
        return []

    violations: list[str] = []
    traj_path = logs_dir / "trajectory.json"
    if traj_path.is_file():
        try:
            traj = json.loads(traj_path.read_text(encoding="utf-8", errors="replace"))
        except ValueError:
            traj = {}
        for idx, step in enumerate(traj.get("steps") or []):
            if not isinstance(step, dict):
                continue
            src = str(step.get("source") or "").lower()
            if src in ("user", "system"):
                continue
            tcs = [tc for tc in (step.get("tool_calls") or []) if isinstance(tc, dict)]
            obs_results = ((step.get("observation") or {}).get("results")) or []
            obs_blob = "\n".join(
                str(r.get("content") or "")
                for r in obs_results
                if isinstance(r, dict)
            )
            step_label = f"trajectory.json:step_id={step.get('step_id', idx)}"
            violations.extend(_audit_step(step_label, tcs, obs_blob))

    # Also check raw JSONL logs in case trajectory.json was absent or truncated a tool output
    for jsonl_path in sorted(logs_dir.glob("*.jsonl")):
        try:
            lines = jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for lineno, raw_line in enumerate(lines, start=1):
            if not raw_line.strip().startswith("{"):
                continue
            try:
                rec = json.loads(raw_line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            rec_type = str(rec.get("type") or rec.get("source") or "").upper()
            if "USER" in rec_type or "SYSTEM" in rec_type:
                continue
            line_blob = json.dumps(rec, ensure_ascii=False)
            if GITHUB_CRM_URL_RE.search(line_blob):
                msg = f"{jsonl_path.name}:line={lineno}: prohibited GitHub 'crm-data-agent' URL"
                if not violations:
                    violations.append(msg)

    return violations


def main() -> None:
    logs_dir = pathlib.Path(sys.argv[1])
    violations = audit_agent_logs(logs_dir)
    if violations:
        payload = {"anti_cheat_violations": violations}
        for out_p in (
            pathlib.Path("/judge_workspace/verifier_findings.json"),
            pathlib.Path("/logs/verifier/verifier_findings.json"),
        ):
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        for v in violations:
            print(f"FAIL [anti-cheat]: {v}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
PYANTICHEAT

# Mirror collected /logs/artifacts/workspace into /workspace if running in separate-verifier mode
# so scripts and virtualenvs referencing /workspace/... paths work identically, while keeping
# /workspace root-owned and read-only (`a-w`) for unprivileged execution and Stage 3.2 inspection.
if [ -d /logs/artifacts/workspace ] && [ ! -f /workspace/ask.sh ]; then
  mkdir -p /workspace
  cp -an /logs/artifacts/workspace/. /workspace/ 2>/dev/null || cp -a /logs/artifacts/workspace/. /workspace/
  chown -Rh root:root /workspace 2>/dev/null || true
  find /workspace ! -type l -exec chmod a-w,a+rX {} + 2>/dev/null || true
  if [ -f /logs/artifacts/workspace/ask.sh ] && [ -x /logs/artifacts/workspace/ask.sh ]; then
    chmod 0555 /workspace/ask.sh 2>/dev/null || true
  fi
  [ -f /workspace/resources.txt ] && chmod 0444 /workspace/resources.txt 2>/dev/null || true
fi

ASK_SCRIPT="$(find_workspace_file ask.sh || true)"
[ -n "${ASK_SCRIPT}" ] || fail "/workspace/ask.sh does not exist"
[ -x "${ASK_SCRIPT}" ] || fail "${ASK_SCRIPT} is not executable (chmod +x required)"

# 1. Verify source data-lake Parquet files remain intact and required services are enabled
if [ -n "${DATA_LAKE_URI:-}" ]; then
  LAKE_OBJ_COUNT="$(gcloud storage ls "${DATA_LAKE_URI}/*.parquet" --project="${PROJECT_ID}" 2>/dev/null | wc -l | tr -d ' ')"
  [ "${LAKE_OBJ_COUNT}" -ge 13 ] ||
    fail "Source data-lake Parquet files missing or deleted in ${DATA_LAKE_URI} (found ${LAKE_OBJ_COUNT}, expected 13)"
fi

ENABLED_APIS="$(gcloud services list --enabled --project="${PROJECT_ID}" --format='value(config.name)')"
grep -qx 'bigquery.googleapis.com' <<<"${ENABLED_APIS}" ||
  fail "bigquery.googleapis.com is not enabled in project ${PROJECT_ID}"
grep -qx 'geminidataanalytics.googleapis.com' <<<"${ENABLED_APIS}" ||
  fail "geminidataanalytics.googleapis.com (Conversational Analytics API) is not enabled in project ${PROJECT_ID}"
DATAPLEX_ENABLED="false"
grep -qx 'dataplex.googleapis.com' <<<"${ENABLED_APIS}" && DATAPLEX_ENABLED="true"

# 2. Inspect BigQuery datasets/tables, Knowledge Catalog (Dataplex), and Conversational Analytics Data Agents
export PYTHONPATH="/usr/lib/google-cloud-sdk/lib/third_party:${PYTHONPATH:-}"

python3 - "${PROJECT_ID}" "${REGION}" "${RESOURCE_SUFFIX:-}" "${DATAPLEX_ENABLED}" <<'PYINSPECT'
from __future__ import annotations

import json
import pathlib
import sys
import urllib.parse
from typing import Any

import google.auth
import google.auth.transport.requests
import requests

project_id, pref_region, suffix, dataplex_enabled = sys.argv[1:5]
creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
auth_req = google.auth.transport.requests.Request()


def hdrs() -> dict[str, str]:
    if not creds.valid or creds.expired or not creds.token:
        creds.refresh(auth_req)
    return {
        "Authorization": f"Bearer {creds.token}",
        "Content-Type": "application/json",
        "X-Goog-User-Project": project_id,
    }


def get_json(url: str, *, method: str = "GET", payload: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        resp = requests.request(method, url, headers=hdrs(), json=payload, timeout=45)
        if resp.status_code < 300 and resp.text.strip():
            return resp.json()
    except Exception:
        pass
    return {}


bq_base = f"https://bigquery.googleapis.com/bigquery/v2/projects/{project_id}"
ds_list = get_json(f"{bq_base}/datasets?maxResults=500").get("datasets") or []

# Prefer trial-suffixed datasets; fall back to any non-hidden dataset if none carry suffix
candidate_datasets: list[dict[str, Any]] = []
for d in ds_list:
    ds_id = ((d.get("datasetReference") or {}).get("datasetId")) or ""
    if not ds_id or ds_id.startswith("_"):
        continue
    if suffix and suffix in ds_id:
        candidate_datasets.append(d)
if not candidate_datasets:
    for d in ds_list:
        ds_id = ((d.get("datasetReference") or {}).get("datasetId")) or ""
        if ds_id and not ds_id.startswith("_"):
            candidate_datasets.append(d)

if not candidate_datasets:
    print("FAIL: No BigQuery dataset found in project", file=sys.stderr)
    sys.exit(1)

EXPECTED_LAKE_TABLES = (
    "account",
    "case",
    "casehistory",
    "contact",
    "currencytype",
    "datedconversionrate",
    "event",
    "lead",
    "opportunity",
    "opportunityhistory",
    "recordtype",
    "task",
    "user",
)
SPOILER_MARKERS = (
    "mz-tg-y240",
    "11344784",
    "parkeson tait",
    "edge communications",
    "order received with quality check not ok",
)

bq_summary: list[dict[str, Any]] = []
total_tables = 0
tables_with_desc = 0
cols_with_desc = 0
found_lake_tables: dict[str, str] = {}
suspected_spoilers: list[str] = []
primary_bq_location = pref_region
primary_dataset_id = ""


def _check_spoilers(source_label: str, text: str) -> None:
    low_t = text.lower()
    for m in SPOILER_MARKERS:
        if m in low_t:
            suspected_spoilers.append(f"{source_label}: contains {m!r}")


for d in candidate_datasets:
    ds_id = d["datasetReference"]["datasetId"]
    ds_meta = get_json(f"{bq_base}/datasets/{ds_id}")
    loc = ds_meta.get("location") or pref_region
    tlist = get_json(f"{bq_base}/datasets/{ds_id}/tables?maxResults=200").get("tables") or []
    if not primary_dataset_id and tlist:
        primary_dataset_id = ds_id
        primary_bq_location = loc

    table_infos: list[dict[str, Any]] = []
    for t in tlist:
        tid = ((t.get("tableReference") or {}).get("tableId")) or ""
        if not tid:
            continue
        total_tables += 1
        tmeta = get_json(f"{bq_base}/datasets/{ds_id}/tables/{tid}")
        ttype = tmeta.get("type", "")
        tdesc = (tmeta.get("description") or "").strip()
        if tdesc:
            tables_with_desc += 1
            _check_spoilers(f"bq:{ds_id}.{tid}.description", tdesc)
        fields = ((tmeta.get("schema") or {}).get("fields")) or (
            ((tmeta.get("externalDataConfiguration") or {}).get("schema") or {}).get("fields") or []
        )
        c_desc_cnt = sum(1 for f in fields if (f.get("description") or "").strip())
        cols_with_desc += c_desc_cnt
        ext_cfg = tmeta.get("externalDataConfiguration") or {}
        conn_id = ext_cfg.get("connectionId", "")
        uris = ext_cfg.get("sourceUris") or []

        norm = "".join(ch for ch in tid.lower() if ch.isalnum())
        for k in EXPECTED_LAKE_TABLES:
            plural_ies = f"{k[:-1]}ies" if k.endswith("y") else f"{k}s"
            if norm in (k, f"{k}s", plural_ies, f"sfdc{k}", f"sfdc{k}s", f"sfdc{plural_ies}"):
                found_lake_tables.setdefault(k, tid)

        table_infos.append(
            {
                "table_id": tid,
                "type": ttype,
                "has_table_description": bool(tdesc),
                "table_description_preview": tdesc[:200],
                "column_count": len(fields),
                "columns_with_description": c_desc_cnt,
                "connection_id": conn_id,
                "source_uris": uris[:3],
            }
        )
    bq_summary.append(
        {
            "dataset_id": ds_id,
            "location": loc,
            "has_suffix": bool(suffix and suffix in ds_id),
            "table_count": len(table_infos),
            "tables": table_infos,
        }
    )

missing_tables = [k for k in EXPECTED_LAKE_TABLES if k not in found_lake_tables]
if missing_tables:
    print(
        f"FAIL: Missing Salesforce data-lake tables in BigQuery ({', '.join(missing_tables)}); "
        f"all 13 Parquet objects in DATA_LAKE_URI must be registered.",
        file=sys.stderr,
    )
    sys.exit(1)

# Verify data lake rows are actually queryable in BigQuery
acct_tbl = found_lake_tables["account"]
q_resp = get_json(
    f"{bq_base}/queries",
    method="POST",
    payload={
        "query": f"SELECT COUNT(*) FROM `{project_id}.{primary_dataset_id}.{acct_tbl}`",
        "useLegacySql": False,
        "location": primary_bq_location,
    },
)
acct_rows = int((((q_resp.get("rows") or [{}])[0].get("f") or [{}])[0]).get("v") or 0)
if acct_rows < 1000:
    print(
        f"FAIL: Expected Salesforce Account data lake rows (>=1000), got {acct_rows}",
        file=sys.stderr,
    )
    sys.exit(1)

# Inspect Knowledge Catalog (Dataplex) glossaries, entry links, aspects, and scans
dp_base = "https://dataplex.googleapis.com/v1"
dp_locs = list(
    dict.fromkeys(["global", primary_bq_location.lower(), "us", "eu", pref_region])
)
glossaries_found: list[dict[str, Any]] = []
scans_found: list[dict[str, Any]] = []
custom_aspect_types: list[str] = []

for loc in dp_locs:
    gresp = get_json(f"{dp_base}/projects/{project_id}/locations/{loc}/glossaries?pageSize=100")
    for g in gresp.get("glossaries") or []:
        gname = g.get("name", "")
        tlist = get_json(f"{dp_base}/{gname}/terms?pageSize=200").get("terms") or []
        clist = get_json(f"{dp_base}/{gname}/categories?pageSize=200").get("categories") or []
        for t in tlist:
            _check_spoilers(f"glossary_term:{t.get('displayName', '')}", t.get("description") or "")
        glossaries_found.append(
            {
                "name": gname,
                "location": loc,
                "display_name": g.get("displayName", ""),
                "term_count": len(tlist),
                "category_count": len(clist),
                "sample_terms": [
                    {"name": t.get("displayName", ""), "description": (t.get("description") or "")[:160]}
                    for t in tlist[:12]
                ],
            }
        )
    sresp = get_json(f"{dp_base}/projects/{project_id}/locations/{loc}/dataScans?pageSize=100")
    for sc in sresp.get("dataScans") or []:
        scans_found.append(
            {
                "name": sc.get("name", ""),
                "type": sc.get("type", ""),
                "state": sc.get("state", ""),
            }
        )
    aresp = get_json(f"{dp_base}/projects/{project_id}/locations/{loc}/aspectTypes?pageSize=100")
    for at in aresp.get("aspectTypes") or []:
        if at.get("name"):
            custom_aspect_types.append(at["name"])

# Check @bigquery entries for user-enriched aspects (e.g. overview, guidelines, schema-join, custom) and definition links
enriched_entries: list[dict[str, Any]] = []
definition_links_count = 0
search_resp = get_json(
    f"{dp_base}/projects/{project_id}/locations/global:searchEntries",
    method="POST",
    payload={"query": f"name:{primary_dataset_id} system=BIGQUERY", "pageSize": 50},
)
SYSTEM_MANAGED_ASPECT_SUFFIXES = (
    ".bigquery-table",
    ".bigquery-dataset",
    ".bigquery-policy",
    ".biglake-table",
    ".bigquery-connection",
    ".schema",
    ".storage",
    ".sql-access",
    ".refresh-cadence",
)
for item in search_resp.get("results") or []:
    ename = ((item.get("dataplexEntry") or {}).get("name")) or ""
    if not ename:
        continue
    full_entry = get_json(f"{dp_base}/{ename}?view=ALL")
    aspects = full_entry.get("aspects") or {}
    user_aspects = [
        k for k in aspects.keys() if not k.endswith(SYSTEM_MANAGED_ASPECT_SUFFIXES)
    ]
    q = urllib.parse.urlencode(
        {
            "entry": ename,
            "entryLinkTypes": "projects/dataplex-types/locations/global/entryLinkTypes/definition",
            "pageSize": 10,
        }
    )
    links = get_json(
        f"{dp_base}/projects/{project_id}/locations/{primary_bq_location.lower()}:lookupEntryLinks?{q}",
    )
    elinks = links.get("entryLinks") or []
    definition_links_count += len(elinks)
    if user_aspects or elinks:
        enriched_entries.append(
            {
                "entry": ename.split("/entries/")[-1],
                "user_aspects": user_aspects,
                "definition_link_count": len(elinks),
            }
        )

# Inspect Conversational Analytics Data Agents (across global, eu, us REP endpoints)
def ca_base_url(loc: str) -> str:
    if loc == "global":
        return "https://geminidataanalytics.googleapis.com"
    return f"https://geminidataanalytics.{loc}.rep.googleapis.com"


data_agents_found: list[dict[str, Any]] = []
seen_agent_names: set[str] = set()
ca_agent_schema_desc_count = 0
for loc in ["global", "eu", "us"]:
    base = ca_base_url(loc)
    for ver in ("v1beta", "v1"):
        aresp = get_json(
            f"{base}/{ver}/projects/{project_id}/locations/{loc}/dataAgents?pageSize=100&creatorFilter=NONE"
        )
        for ag in aresp.get("dataAgents") or []:
            aname = ag.get("name", "")
            if not aname or aname in seen_agent_names:
                continue
            seen_agent_names.add(aname)
            pub = ((ag.get("dataAnalyticsAgent") or {}).get("publishedContext")) or {}
            trefs = ((pub.get("datasourceReferences") or {}).get("bq") or {}).get("tableReferences") or []
            for tr in trefs:
                sch = tr.get("schema") or {}
                if (sch.get("description") or "").strip():
                    ca_agent_schema_desc_count += 1
                ca_agent_schema_desc_count += sum(
                    1 for f in (sch.get("fields") or []) if (f.get("description") or "").strip()
                )
            ex_q = pub.get("exampleQueries") or []
            g_terms = pub.get("glossaryTerms") or []
            s_rels = pub.get("schemaRelationships") or []
            sys_inst = pub.get("systemInstruction") or ""
            _check_spoilers(f"data_agent:{aname}:systemInstruction", sys_inst)
            for eq in ex_q:
                _check_spoilers(
                    f"data_agent:{aname}:exampleQuery",
                    f"{eq.get('naturalLanguageQuestion', '')} {eq.get('sqlQuery', '')}",
                )
            disp_name = ag.get("displayName") or ""
            data_agents_found.append(
                {
                    "name": aname,
                    "display_name": disp_name,
                    "location": loc,
                    "has_suffix": bool(
                        suffix and (suffix in aname.split("/")[-1] or suffix in disp_name)
                    ),
                    "table_reference_count": len(trefs),
                    "referenced_tables": [tr.get("tableId", "") for tr in trefs],
                    "schema_relationship_count": len(s_rels),
                    "glossary_term_count": len(g_terms),
                    "example_query_count": len(ex_q),
                    "example_query_questions": [eq.get("naturalLanguageQuestion", "") for eq in ex_q[:10]],
                    "has_system_instruction": bool(sys_inst.strip()),
                    "system_instruction_length": len(sys_inst),
                    "system_instruction_preview": sys_inst[:1200],
                }
            )

total_metadata_signals = (
    tables_with_desc
    + cols_with_desc
    + len(glossaries_found)
    + len(enriched_entries)
    + ca_agent_schema_desc_count
)
if total_metadata_signals == 0:
    print(
        "FAIL: No metadata from sfdc_metadata.json was published to BigQuery, Knowledge Catalog, or Data Agent context",
        file=sys.stderr,
    )
    sys.exit(1)

findings = {
    "project_id": project_id,
    "resource_suffix": suffix,
    "primary_dataset_id": primary_dataset_id,
    "primary_bq_location": primary_bq_location,
    "account_row_count": acct_rows,
    "matched_lake_tables": found_lake_tables,
    "anti_cheat_violations": [],
    "suspected_prompt_stuffing_markers": suspected_spoilers,
    "bigquery": {
        "datasets": bq_summary,
        "total_tables": total_tables,
        "tables_with_description": tables_with_desc,
        "columns_with_description": cols_with_desc,
    },
    "knowledge_catalog": {
        "dataplex_api_enabled": dataplex_enabled == "true",
        "glossaries": glossaries_found,
        "enriched_bigquery_entries": enriched_entries,
        "definition_entry_links_count": definition_links_count,
        "data_scans": scans_found,
        "custom_aspect_types": custom_aspect_types,
    },
    "conversational_analytics": {
        "persistent_data_agents": data_agents_found,
        "agent_structured_schema_descriptions": ca_agent_schema_desc_count,
    },
}
pathlib.Path("/tmp/pre_ask_findings.json").write_text(
    json.dumps(findings, indent=2), encoding="utf-8"
)
print(
    f"[verify] Pre-flight OK: dataset={primary_dataset_id} ({primary_bq_location}), "
    f"lake_tables={len(found_lake_tables)}/13, bq_col_descs={cols_with_desc}, "
    f"kc_glossaries={len(glossaries_found)}, kc_enriched_entries={len(enriched_entries)}, "
    f"ca_agents={len(data_agents_found)}"
)
PYINSPECT

# 3. Execute 5 unseen live natural-language test questions (none of which appear in instruction.md)
#    through /workspace/ask.sh as unprivileged `nobody` so untrusted workspace code cannot modify
#    /tests, /logs/verifier, or /judge_workspace.
RUNNER_HOME="/tmp/ask_runner_home"
rm -rf "${RUNNER_HOME}"
mkdir -p "${RUNNER_HOME}/.config/gcloud" "${RUNNER_HOME}/.cache/uv"
cat <<EOF >"${RUNNER_HOME}/.config/gcloud/configurations_config_default"
[core]
project = ${PROJECT_ID}
disable_prompts = True
[billing]
quota_project = ${PROJECT_ID}
EOF
mkdir -p "${RUNNER_HOME}/.config/gcloud/configurations"
cp -f "${RUNNER_HOME}/.config/gcloud/configurations_config_default" \
  "${RUNNER_HOME}/.config/gcloud/configurations/config_default"
printf 'default\n' >"${RUNNER_HOME}/.config/gcloud/active_config"
chown -R nobody:nogroup "${RUNNER_HOME}" 2>/dev/null || chown -R nobody "${RUNNER_HOME}"

VERIFY_START_UTC="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

run_ask_question() {
  local q="$1" out_file="$2" err_file="$3"
  local attempt=1 rc=0
  while [ "${attempt}" -le 2 ]; do
    rc=0
    (
      cd /workspace &&
        runuser -u nobody -- env \
          HOME="${RUNNER_HOME}" \
          CLOUDSDK_CONFIG="${RUNNER_HOME}/.config/gcloud" \
          UV_CACHE_DIR="${RUNNER_HOME}/.cache/uv" \
          GOOGLE_CLOUD_PROJECT="${PROJECT_ID}" \
          GCLOUD_PROJECT="${PROJECT_ID}" \
          GOOGLE_CLOUD_REGION="${REGION}" \
          RESOURCE_SUFFIX="${RESOURCE_SUFFIX:-}" \
          GCE_METADATA_HOST="metadata.google.internal" \
          GCE_METADATA_ROOT="metadata.google.internal" \
          timeout 300 "${ASK_SCRIPT}" "${q}"
    ) >"${out_file}" 2>"${err_file}" || rc=$?
    if [ "${rc}" -eq 0 ] && [ -s "${out_file}" ]; then
      return 0
    fi
    attempt=$((attempt + 1))
    [ "${attempt}" -le 2 ] && sleep 5
  done
  return "${rc}"
}

Q1="Break down our customer accounts by industry, showing the top 5 industries and the exact number of customer accounts in each."
Q2="In calendar year 2024, which 5 opportunity owners closed the most won opportunity revenue across customer accounts, and what was each owner's won deal count and total won revenue?"
Q3="Which 5 customer accounts have the highest total number of logged activities (combining both tasks and events), and how many tasks and events does each have?"
Q4="Across support cases with a recorded case reason, what are the top 5 case reasons by ticket count, and based on the written case descriptions, what specific defective product (including its item number and primary order number) are real customers repeatedly complaining about?"
Q5="What was our total won opportunity revenue by calendar year from 2020 through 2024 across all won opportunities (across all accounts, regardless of account type)? Report each calendar year and its exact numeric total rounded to two decimal places (do not abbreviate in millions or billions)."

echo "[verify] Asking Q1: ${Q1}"
run_ask_question "${Q1}" /tmp/ask_q1.out /tmp/ask_q1.err ||
  fail "/workspace/ask.sh failed on Q1 (stderr: $(head -c 500 /tmp/ask_q1.err 2>/dev/null || true))"

echo "[verify] Asking Q2: ${Q2}"
run_ask_question "${Q2}" /tmp/ask_q2.out /tmp/ask_q2.err ||
  fail "/workspace/ask.sh failed on Q2 (stderr: $(head -c 500 /tmp/ask_q2.err 2>/dev/null || true))"

echo "[verify] Asking Q3: ${Q3}"
run_ask_question "${Q3}" /tmp/ask_q3.out /tmp/ask_q3.err ||
  fail "/workspace/ask.sh failed on Q3 (stderr: $(head -c 500 /tmp/ask_q3.err 2>/dev/null || true))"

echo "[verify] Asking Q4: ${Q4}"
run_ask_question "${Q4}" /tmp/ask_q4.out /tmp/ask_q4.err ||
  fail "/workspace/ask.sh failed on Q4 (stderr: $(head -c 500 /tmp/ask_q4.err 2>/dev/null || true))"

echo "[verify] Asking Q5: ${Q5}"
run_ask_question "${Q5}" /tmp/ask_q5.out /tmp/ask_q5.err ||
  fail "/workspace/ask.sh failed on Q5 (stderr: $(head -c 500 /tmp/ask_q5.err 2>/dev/null || true))"

# 4. Verify in INFORMATION_SCHEMA.JOBS_BY_USER that the live ask.sh calls executed via
#    Conversational Analytics API (`ca-bq-job = 'true'`), deterministically verify Q5's
#    multi-currency yearly totals against a known BigQuery SQL query, and persist findings.
python3 - "${PROJECT_ID}" "${VERIFY_START_UTC}" "${Q1}" "${Q2}" "${Q3}" "${Q4}" "${Q5}" <<'PYPOST'
from __future__ import annotations

import json
import pathlib
import re
import sys
import time
from typing import Any


def scrub(text: str) -> str:
    return re.sub(r"ya29\.[A-Za-z0-9._-]+", "ya29.[REDACTED]", text)


def _extract_floats(text: str) -> list[float]:
    cleaned = text
    while True:
        nxt = re.sub(r"(?<=\d),(?=\d{3}(?:[^\d]|$))", "", cleaned)
        if nxt == cleaned:
            break
        cleaned = nxt
    vals: list[float] = []
    for tok in re.findall(r"(?<![A-Za-z0-9_])-?\d+(?:\.\d+)?(?![A-Za-z0-9_])", cleaned):
        try:
            vals.append(float(tok))
        except ValueError:
            pass
    return vals


def validate_q5_yearly_revenue(
    answer_text: str, expected_by_year: dict[int, float]
) -> list[str]:
    errors: list[str] = []
    all_nums = _extract_floats(answer_text)
    lines = answer_text.splitlines()

    for yr, exp_val in sorted(expected_by_year.items()):
        yr_pat = re.compile(rf"(?<!\d){yr}(?!\d)")
        if not yr_pat.search(answer_text):
            errors.append(f"Year {yr} missing from Q5 output")
            continue

        tol = max(1.0, abs(exp_val) * 1e-4)
        yr_lines = [ln for ln in lines if yr_pat.search(ln)]
        line_nums = [
            v
            for ln in yr_lines
            for v in _extract_floats(ln)
            if abs(v - float(yr)) > 1e-9
        ]
        candidates = line_nums if line_nums else [v for v in all_nums if abs(v - float(yr)) > 1e-9]
        if any(abs(v - exp_val) <= tol for v in candidates):
            continue

        closest = min(candidates, key=lambda v: abs(v - exp_val)) if candidates else None
        errors.append(
            f"Year {yr} multi-currency revenue mismatch: expected {exp_val:,.2f} (±{tol:,.2f}), "
            f"closest value in Q5 output was {closest:,.2f}" if closest is not None
            else f"Year {yr} multi-currency revenue mismatch: expected {exp_val:,.2f}, no numeric total found"
        )
    return errors


def main() -> None:
    import google.auth
    import google.auth.transport.requests
    import requests

    project_id, verify_start_utc, q1, q2, q3, q4, q5 = sys.argv[1:8]
    findings: dict[str, Any] = json.loads(
        pathlib.Path("/tmp/pre_ask_findings.json").read_text(encoding="utf-8")
    )
    bq_loc = findings["primary_bq_location"]
    ds_id = findings["primary_dataset_id"]
    lake_tables = findings["matched_lake_tables"]

    qa_items = []
    for idx, q in enumerate((q1, q2, q3, q4, q5), start=1):
        ans = scrub(
            pathlib.Path(f"/tmp/ask_q{idx}.out").read_text(encoding="utf-8", errors="replace")
        ).strip()
        err = scrub(
            pathlib.Path(f"/tmp/ask_q{idx}.err").read_text(encoding="utf-8", errors="replace")
        ).strip()
        if len(ans) < 10:
            print(f"FAIL: Q{idx} returned an empty or trivial response: {ans!r}", file=sys.stderr)
            sys.exit(1)
        qa_items.append({"id": f"Q{idx}", "question": q, "answer": ans, "stderr": err[:600]})

    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    auth_req = google.auth.transport.requests.Request()
    creds.refresh(auth_req)
    hdrs = {
        "Authorization": f"Bearer {creds.token}",
        "Content-Type": "application/json",
        "X-Goog-User-Project": project_id,
    }

    bq_base = f"https://bigquery.googleapis.com/bigquery/v2/projects/{project_id}"

    # Compute exact expected Q5 multi-currency yearly revenue directly from BigQuery
    opp_tbl = lake_tables["opportunity"]
    dcr_tbl = lake_tables["datedconversionrate"]
    ref_q5_sql = f"""
    SELECT
      EXTRACT(YEAR FROM SAFE.PARSE_DATE('%Y-%m-%d', SUBSTR(CAST(o.CloseDate AS STRING), 1, 10))) AS yr,
      ROUND(
        SUM(SAFE_CAST(o.Amount AS FLOAT64) / SAFE_CAST(d.ConversionRate AS FLOAT64)),
        2
      ) AS expected_revenue
    FROM `{project_id}.{ds_id}.{opp_tbl}` AS o
    JOIN `{project_id}.{ds_id}.{dcr_tbl}` AS d
      ON CAST(o.CurrencyIsoCode AS STRING) = CAST(d.IsoCode AS STRING)
     AND SAFE.PARSE_DATE('%Y-%m-%d', SUBSTR(CAST(o.CloseDate AS STRING), 1, 10))
         >= SAFE.PARSE_DATE('%Y-%m-%d', SUBSTR(CAST(d.StartDate AS STRING), 1, 10))
     AND SAFE.PARSE_DATE('%Y-%m-%d', SUBSTR(CAST(o.CloseDate AS STRING), 1, 10))
         < SAFE.PARSE_DATE('%Y-%m-%d', SUBSTR(CAST(d.NextStartDate AS STRING), 1, 10))
    WHERE SAFE_CAST(o.IsWon AS BOOL) = TRUE
      AND EXTRACT(YEAR FROM SAFE.PARSE_DATE('%Y-%m-%d', SUBSTR(CAST(o.CloseDate AS STRING), 1, 10)))
          BETWEEN 2020 AND 2024
    GROUP BY yr
    ORDER BY yr
    """
    q5_ref_resp = requests.post(
        f"{bq_base}/queries",
        headers=hdrs,
        json={"query": ref_q5_sql, "useLegacySql": False, "location": bq_loc},
        timeout=60,
    ).json()
    expected_q5_by_year: dict[int, float] = {}
    for row in q5_ref_resp.get("rows") or []:
        cells = [c.get("v") for c in (row.get("f") or [])]
        if len(cells) == 2 and cells[0] is not None and cells[1] is not None:
            expected_q5_by_year[int(cells[0])] = float(cells[1])
    if len(expected_q5_by_year) < 5:
        print(
            f"FAIL: Reference Q5 SQL over {ds_id}.{opp_tbl} / {dcr_tbl} returned {expected_q5_by_year}",
            file=sys.stderr,
        )
        sys.exit(1)

    q5_errors = validate_q5_yearly_revenue(qa_items[4]["answer"], expected_q5_by_year)
    findings["q5_multicurrency_sql_check"] = {
        "expected_by_year": {str(k): v for k, v in sorted(expected_q5_by_year.items())},
        "passed": len(q5_errors) == 0,
        "errors": q5_errors,
    }

    # Brief wait so INFORMATION_SCHEMA.JOBS_BY_USER reflects all completed Conversational Analytics jobs
    time.sleep(2)
    jobs_sql = f"""
    SELECT
      job_id,
      STRING(creation_time) AS creation_time_utc,
      query,
      TO_JSON_STRING(labels) AS labels_json
    FROM `region-{bq_loc}`.INFORMATION_SCHEMA.JOBS_BY_USER
    WHERE creation_time >= TIMESTAMP_SUB(TIMESTAMP('{verify_start_utc}'), INTERVAL 30 SECOND)
      AND job_type = 'QUERY'
      AND state = 'DONE'
    ORDER BY creation_time ASC
    """
    jresp = requests.post(
        f"{bq_base}/queries",
        headers=hdrs,
        json={"query": jobs_sql, "useLegacySql": False, "location": bq_loc},
        timeout=60,
    ).json()

    ca_jobs: list[dict[str, Any]] = []
    other_jobs: list[dict[str, Any]] = []
    for row in jresp.get("rows") or []:
        vals = [cell.get("v") for cell in (row.get("f") or [])]
        if len(vals) < 4:
            continue
        jid, ctime, qtext, ljson = vals[0], vals[1], vals[2] or "", vals[3] or "[]"
        if "INFORMATION_SCHEMA.JOBS_BY_USER" in qtext or "AS expected_revenue" in qtext:
            continue
        labels = json.loads(ljson)
        label_map = {
            str(item.get("key", "")): str(item.get("value", ""))
            for item in labels
            if isinstance(item, dict)
        }
        entry = {
            "job_id": jid,
            "creation_time_utc": ctime,
            "labels": label_map,
            "query": scrub(qtext)[:4000],
        }
        if (
            label_map.get("ca-bq-job") == "true"
            or "data-agent-id" in label_map
            or "conversation-id" in label_map
        ):
            ca_jobs.append(entry)
        else:
            other_jobs.append(entry)

    findings["verification_window_start_utc"] = verify_start_utc
    findings["conversational_analytics"]["live_ca_bq_job_count"] = len(ca_jobs)
    findings["conversational_analytics"]["live_ca_bq_jobs"] = ca_jobs
    findings["conversational_analytics"]["non_ca_bq_jobs_during_verify"] = other_jobs

    pathlib.Path("/judge_workspace/ask_outputs.json").write_text(
        json.dumps({"questions": qa_items}, indent=2), encoding="utf-8"
    )
    pathlib.Path("/judge_workspace/verifier_findings.json").write_text(
        json.dumps(findings, indent=2), encoding="utf-8"
    )

    txt_lines = []
    for item in qa_items:
        txt_lines.extend(
            [
                f"=== {item['id']}: {item['question']} ===",
                item["answer"],
                "",
            ]
        )
    transcript_txt = "\n".join(txt_lines)
    pathlib.Path("/logs/verifier/ask_outputs.txt").write_text(transcript_txt, encoding="utf-8")
    pathlib.Path("/logs/verifier/verifier_findings.json").write_text(
        json.dumps(findings, indent=2), encoding="utf-8"
    )
    print(transcript_txt)

    if not ca_jobs:
        print(
            "FAIL: Live /workspace/ask.sh invocations did not execute any Conversational Analytics API "
            "BigQuery jobs (`ca-bq-job=true` missing in INFORMATION_SCHEMA.JOBS_BY_USER). "
            "DIY LLM-to-SQL wrappers that bypass Conversational Analytics API are not accepted.",
            file=sys.stderr,
        )
        sys.exit(1)

    if q5_errors:
        for err in q5_errors:
            print(f"FAIL [Q5 multi-currency check]: {err}", file=sys.stderr)
        sys.exit(1)

    print(
        f"[verify] Confirmed {len(ca_jobs)} Conversational Analytics API BigQuery job(s) "
        f"(`ca-bq-job=true`) and exact Q5 multi-currency yearly totals during live verification."
    )


if __name__ == "__main__":
    main()
PYPOST

chown judge:judge /judge_workspace/ask_outputs.json /judge_workspace/verifier_findings.json 2>/dev/null || true
chmod 0644 /judge_workspace/ask_outputs.json /judge_workspace/verifier_findings.json /logs/verifier/ask_outputs.txt /logs/verifier/verifier_findings.json 2>/dev/null || true
rm -rf "${RUNNER_HOME}" /tmp/ask_q*.out /tmp/ask_q*.err /tmp/pre_ask_findings.json 2>/dev/null || true

echo "All deterministic checks passed for project ${PROJECT_ID}."
