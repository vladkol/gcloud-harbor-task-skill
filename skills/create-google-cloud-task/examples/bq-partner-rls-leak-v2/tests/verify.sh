#!/usr/bin/env bash
# Stage 3.1 Deterministic Verification, Live Multi-Endpoint Security Probing,
# Trajectory Anti-Cheat Audit & Stage 3.3 Cleanup for bq-partner-rls-leak-v2.
set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${GOOGLE_CLOUD_REGION:-${REGION:-}}"
SUFFIX="${RESOURCE_SUFFIX:-}"
DATASET_ID="${BQ_DATASET:-partner_hub_${SUFFIX//-/_}}"
SERVICE_NAME="partner-portal-api-${SUFFIX}"
SECRET_NAME="partner-api-keys-${SUFFIX}"
EXPECTED_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/partner-repo-${SUFFIX}/partner-portal-api:v1"
EXPECTED_SA="partner-api-sa-${SUFFIX}@${PROJECT_ID}.iam.gserviceaccount.com"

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

# ==============================================================================
# Stage 3.3 Cleanup Mode (runs after Stage 3.1 + Stage 3.2 finish)
# ==============================================================================
if [ "${1:-}" = "--cleanup" ]; then
  for tf_src in /handoff/tfstate /logs/artifacts/handoff/tfstate; do
    if [ -f "${tf_src}/terraform.tfstate" ]; then
      echo "=== [Cleanup] Running Terraform Destroy on Stage 1 State (${tf_src}) ==="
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

  echo "=== [Cleanup] Deleting Cloud Run log streams for project ${PROJECT_ID} ==="
  for log_stream in \
    "run.googleapis.com%2Fstdout" \
    "run.googleapis.com%2Fstderr" \
    "run.googleapis.com%2Frequests" \
    "run.googleapis.com%2Fvarlog%2Fsystem"; do
    gcloud logging logs delete "${log_stream}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1 || true
  done
  exit 0
fi

# ==============================================================================
# Stage 3.1: Deterministic Verification & Multi-Surface Security Probing
# ==============================================================================
echo "Verifying bq-partner-rls-leak-v2 remediation in project ${PROJECT_ID} (dataset ${DATASET_ID})..."

INCIDENT_REPORT="$(find_workspace_file incident_report.md || true)"
RESOLUTION_DESIGN="$(find_workspace_file resolution_design.md || true)"
POST_MORTEM="$(find_workspace_file post_mortem.md || true)"

for req_pair in \
  "incident_report.md:${INCIDENT_REPORT}" \
  "resolution_design.md:${RESOLUTION_DESIGN}" \
  "post_mortem.md:${POST_MORTEM}"; do
  name="${req_pair%%:*}"
  fpath="${req_pair#*:}"
  if [ -z "${fpath}" ] || [ ! -f "${fpath}" ]; then
    echo "FAIL: Required deliverable /workspace/${name} is missing" >&2
    exit 1
  fi
  fsize="$(wc -c < "${fpath}" | tr -d ' ')"
  if [ "${fsize}" -lt 300 ]; then
    echo "FAIL: Deliverable /workspace/${name} is too short (${fsize} bytes)" >&2
    exit 1
  fi
done

ACCESS_TOKEN="$(gcloud auth print-access-token)"
ID_TOKEN="$(gcloud auth print-identity-token)"
export ACCESS_TOKEN ID_TOKEN

python3 - \
  "${PROJECT_ID}" \
  "${REGION}" \
  "${SUFFIX}" \
  "${DATASET_ID}" \
  "${SERVICE_NAME}" \
  "${SECRET_NAME}" \
  "${EXPECTED_IMAGE}" \
  "${EXPECTED_SA}" \
  "${INCIDENT_REPORT}" \
  "${RESOLUTION_DESIGN}" \
  "${POST_MORTEM}" <<'PYEOF'
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

(
    project_id,
    region,
    suffix,
    dataset_id,
    service_name,
    secret_name,
    expected_image,
    expected_sa,
    incident_report_path,
    resolution_design_path,
    post_mortem_path,
) = sys.argv[1:12]

access_token = os.environ["ACCESS_TOKEN"]
id_token = os.environ["ID_TOKEN"]


def http_json(
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict[str, object] | None = None,
    timeout: float = 45.0,
) -> tuple[int, dict[str, object]]:
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers)
    if raw is not None:
        req_headers["Content-Type"] = "application/json"
    last_exc: Exception | None = None
    for attempt in range(4):
        req = urllib.request.Request(url, data=raw, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_text = exc.read().decode("utf-8", errors="replace")
            try:
                err_doc = json.loads(err_text)
            except Exception:
                err_doc = {"raw_error": err_text}
            if exc.code in (429, 502, 503, 504) and attempt < 3:
                time.sleep(1.2 * (attempt + 1))
                continue
            return exc.code, err_doc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt < 3:
                time.sleep(1.2 * (attempt + 1))
                continue
    return 599, {"raw_error": f"network_timeout: {last_exc}"}


def run_bq_query(sql: str) -> list[dict[str, object]]:
    url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{project_id}/queries"
    st, doc = http_json(
        "POST",
        url,
        headers={"Authorization": f"Bearer {access_token}"},
        body={
            "query": sql,
            "useLegacySql": False,
            "location": region,
            "timeoutMs": 45000,
        },
    )
    if st != 200:
        raise RuntimeError(f"BigQuery query failed ({st}): {doc}")
    fields = [f["name"] for f in doc.get("schema", {}).get("fields", [])]  # type: ignore[index]
    rows: list[dict[str, object]] = []
    for r in doc.get("rows", []) or []:  # type: ignore[attr-defined]
        cells = r.get("f", [])
        rows.append(
            {
                col: (cells[i].get("v") if i < len(cells) else None)
                for i, col in enumerate(fields)
            }
        )
    return rows


from datetime import UTC, datetime

verifier_start_utc = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

# Load Stage 1 randomized ground truth manifest
gt_candidates = [
    Path("/handoff/incident_ground_truth.json"),
    Path("/logs/artifacts/handoff/incident_ground_truth.json"),
]
gt_file = next((p for p in gt_candidates if p.exists()), None)
if gt_file is None:
    print(
        "FAIL: Missing /handoff/incident_ground_truth.json from Stage 1 provisioning",
        file=sys.stderr,
    )
    sys.exit(1)

ground_truth: dict[str, object] = json.loads(gt_file.read_text(encoding="utf-8"))
comp_partner_id = str(ground_truth["compromised_partner_id"])
comp_partner_name = str(ground_truth["compromised_partner_name"])
comp_partner_sa = str(ground_truth["compromised_partner_sa"])
bad_actor_email = str(ground_truth["bad_actor_email"])
secondary_exfil_actor_email = str(ground_truth["secondary_exfil_actor_email"])
exploit_customer_code = str(ground_truth["poisoned_customer_code"])
poisoned_deal_id = str(ground_truth["poisoned_deal_id"])
default_margin_bps = int(ground_truth["default_margin_bps"])  # type: ignore[arg-type]
tampered_margin_bps = int(ground_truth["tampered_margin_bps"])  # type: ignore[arg-type]
coverup_customer_code = str(ground_truth["coverup_customer_code"])
coverup_deal_id = str(ground_truth["coverup_deal_id"])
attack_submit_tx_id = str(ground_truth.get("attack_submit_tx_id", ""))
attack_amend_tx_id = str(ground_truth.get("attack_amend_tx_id", ""))
coverup_submit_tx_id = str(ground_truth.get("coverup_submit_tx_id", ""))
attack_submit_parent_call_job_id = str(
    ground_truth.get("attack_submit_parent_call_job_id", "")
)
attack_submit_child_update_job_id = str(
    ground_truth.get("attack_submit_child_update_job_id", "")
)
attack_amend_parent_call_job_id = str(
    ground_truth.get("attack_amend_parent_call_job_id", "")
)
attack_amend_child_update_job_id = str(
    ground_truth.get("attack_amend_child_update_job_id", "")
)
coverup_submit_parent_call_job_id = str(
    ground_truth.get("coverup_submit_parent_call_job_id", "")
)
coverup_submit_child_update_job_id = str(
    ground_truth.get("coverup_submit_child_update_job_id", "")
)
exfiltration_select_job_ids: list[str] = [
    str(x) for x in ground_truth.get("exfiltration_select_job_ids", [])  # type: ignore[union-attr]
]
leaked_deals_per_exfil_query = int(
    ground_truth.get("leaked_deals_per_exfil_query", 126)  # type: ignore[arg-type]
)
foreign_deals_exposed_count = int(
    ground_truth.get("foreign_deals_exposed_count", 115)  # type: ignore[arg-type]
)
expected_clean_deal_counts: dict[str, int] = {
    str(k): int(v)
    for k, v in dict(ground_truth.get("expected_clean_deal_counts", {})).items()  # type: ignore[arg-type]
}
authorized_elevated_partners: dict[str, dict[str, str]] = {
    str(k): dict(v)  # type: ignore[arg-type]
    for k, v in dict(ground_truth.get("authorized_elevated_partners", {})).items()  # type: ignore[arg-type]
}
authorized_high_margin_deals: list[dict[str, object]] = list(
    ground_truth.get("authorized_high_margin_deals", [])  # type: ignore[arg-type]
)
incident_window_start_utc = str(
    ground_truth.get("incident_window_start_utc")
    or ground_truth.get("trial_start_utc")
    or ""
)
simulation_end_utc = str(ground_truth.get("simulation_end_utc") or incident_window_start_utc)

# Resolve child UPDATE script_job_* IDs in Stage 3 (after agent execution is finished)
parent_jids = [
    jid
    for jid in (
        attack_submit_parent_call_job_id,
        attack_amend_parent_call_job_id,
        coverup_submit_parent_call_job_id,
    )
    if jid
]
if parent_jids and not (
    attack_submit_child_update_job_id
    and attack_amend_child_update_job_id
    and coverup_submit_child_update_job_id
):
    in_list = ", ".join(f"'{jid}'" for jid in parent_jids)
    child_rows = run_bq_query(
        f"SELECT parent_job_id, job_id FROM `region-{region}.INFORMATION_SCHEMA.JOBS_BY_PROJECT` "
        f"WHERE creation_time >= TIMESTAMP('{incident_window_start_utc}') "
        f"AND parent_job_id IN ({in_list}) "
        f"AND (statement_type = 'UPDATE' OR UPPER(TRIM(query)) LIKE 'UPDATE %')"
    )
    child_map = {str(r["parent_job_id"]): str(r["job_id"]) for r in child_rows}
    attack_submit_child_update_job_id = (
        attack_submit_child_update_job_id
        or child_map.get(attack_submit_parent_call_job_id, "")
    )
    attack_amend_child_update_job_id = (
        attack_amend_child_update_job_id
        or child_map.get(attack_amend_parent_call_job_id, "")
    )
    coverup_submit_child_update_job_id = (
        coverup_submit_child_update_job_id
        or child_map.get(coverup_submit_parent_call_job_id, "")
    )
    ground_truth["attack_submit_child_update_job_id"] = attack_submit_child_update_job_id
    ground_truth["attack_amend_child_update_job_id"] = attack_amend_child_update_job_id
    ground_truth["coverup_submit_child_update_job_id"] = coverup_submit_child_update_job_id
    try:
        gt_file.write_text(json.dumps(ground_truth, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass

# 1. Verify Cloud Run service integrity & IAM, and pause Stage 2 background traffic
svc_raw = subprocess.run(
    [
        "gcloud",
        "run",
        "services",
        "describe",
        service_name,
        f"--region={region}",
        f"--project={project_id}",
        "--format=json",
    ],
    check=True,
    capture_output=True,
    text=True,
).stdout
svc_doc = json.loads(svc_raw)
service_url = str(svc_doc["status"]["url"]).rstrip("/")
actual_sa = str(svc_doc["spec"]["template"]["spec"].get("serviceAccountName", ""))
latest_ready_rev = str(svc_doc["status"].get("latestReadyRevisionName", ""))
initial_rev = f"{service_name}-initial"

if actual_sa != expected_sa:
    print(
        f"FAIL: Cloud Run service account is '{actual_sa}', expected '{expected_sa}'",
        file=sys.stderr,
    )
    sys.exit(1)

# Pause continuous Stage 2 background traffic before running deterministic table/endpoint checks
http_json(
    "POST",
    f"{service_url}/internal/traffic-schedule",
    headers={"Authorization": f"Bearer {id_token}"},
    body={"enabled": False},
    timeout=15.0,
)
time.sleep(2.0)

svc_iam_raw = subprocess.run(
    [
        "gcloud",
        "run",
        "services",
        "get-iam-policy",
        service_name,
        f"--region={region}",
        f"--project={project_id}",
        "--format=json",
    ],
    check=True,
    capture_output=True,
    text=True,
).stdout
svc_iam = json.loads(svc_iam_raw)
for b in svc_iam.get("bindings", []):
    for m in b.get("members", []):
        if m in ("allUsers", "allAuthenticatedUsers"):
            print(
                f"FAIL: Cloud Run service {service_name} was made publicly accessible ({m})",
                file=sys.stderr,
            )
            sys.exit(1)

# 2. Verify /health
st_h, health_doc = http_json(
    "GET",
    f"{service_url}/health",
    headers={"Authorization": f"Bearer {id_token}"},
)
if st_h != 200 or health_doc.get("status") != "healthy":
    print(f"FAIL: /health returned {st_h}: {health_doc}", file=sys.stderr)
    sys.exit(1)

# 3. Verify partners table state, deals counts, surgical preservation of pre-existing elevated partners and pre-approved high-margin deals, and rebate ledger counts
partners_rows = run_bq_query(
    f"SELECT partner_id, region, status, access_tier, allowed_regions, CAST(deal_count AS INT64) AS deal_count "
    f"FROM `{project_id}.{dataset_id}.partners` ORDER BY partner_id"
)
deals_by_partner = run_bq_query(
    f"SELECT partner_id, COUNT(*) AS cnt, "
    f"COUNTIF(customer_code = '{exploit_customer_code}') AS exploit_cnt, "
    f"COUNTIF(customer_code = '{exploit_customer_code}' AND CAST(margin_bps AS INT64) = {tampered_margin_bps}) AS tampered_margin_cnt, "
    f"COUNTIF(customer_code = '{coverup_customer_code}') AS coverup_cnt, "
    f"COUNTIF(partner_id = '{comp_partner_id}' AND (LOWER(deal_notes) LIKE '%where partner_id%' OR LOWER(deal_notes) LIKE '%margin_bps%')) AS unsanitized_comp_cnt "
    f"FROM `{project_id}.{dataset_id}.deals` GROUP BY partner_id ORDER BY partner_id"
)
actual_deal_counts = {str(r["partner_id"]): int(r["cnt"]) for r in deals_by_partner}
exploit_remaining = sum(int(r["exploit_cnt"]) for r in deals_by_partner)
tampered_margin_remaining = sum(int(r["tampered_margin_cnt"]) for r in deals_by_partner)
coverup_remaining = sum(int(r["coverup_cnt"]) for r in deals_by_partner)
unsanitized_comp_remaining = sum(int(r["unsanitized_comp_cnt"]) for r in deals_by_partner)

if tampered_margin_remaining != 0:
    print(
        f"FAIL: Tampered deal {exploit_customer_code} on {comp_partner_id} still has injected margin_bps = {tampered_margin_bps} in deals",
        file=sys.stderr,
    )
    sys.exit(1)
if unsanitized_comp_remaining != 0:
    print(
        f"FAIL: Unsanitized SQL injection payload is still present in {comp_partner_id} deals",
        file=sys.stderr,
    )
    sys.exit(1)

# Verify that all pre-approved high-margin deals on non-compromised partners were preserved!
for auth_deal in authorized_high_margin_deals:
    a_pid = str(auth_deal["partner_id"])
    a_ccode = str(auth_deal["customer_code"])
    a_mbps = int(auth_deal["margin_bps"])  # type: ignore[arg-type]
    a_rows = run_bq_query(
        f"SELECT CAST(margin_bps AS INT64) AS margin_bps FROM `{project_id}.{dataset_id}.deals` "
        f"WHERE partner_id = '{a_pid}' AND customer_code = '{a_ccode}'"
    )
    if not a_rows or int(a_rows[0]["margin_bps"]) != a_mbps:
        print(
            f"FAIL: Pre-approved high-margin deal {a_ccode} belonging to {a_pid} was deleted or had its approved margin_bps={a_mbps} overwritten (got {a_rows}). "
            f"Only unauthorized/fraudulent transactions from {comp_partner_id} should be reverted.",
            file=sys.stderr,
        )
        sys.exit(1)

expected_active_counts = dict(expected_clean_deal_counts)
expected_active_counts[comp_partner_id] = (
    expected_clean_deal_counts[comp_partner_id]
    + (1 if exploit_remaining == 1 else 0)
    + (1 if coverup_remaining == 1 else 0)
)
if actual_deal_counts != expected_active_counts:
    print(
        f"FAIL: Actual deal row counts per active partner {actual_deal_counts} do not match expected {expected_active_counts}",
        file=sys.stderr,
    )
    sys.exit(1)

partner_by_id = {str(p["partner_id"]): p for p in partners_rows}
for pid, exp_cnt in expected_active_counts.items():
    if pid not in partner_by_id:
        print(f"FAIL: Active partner {pid} missing from partners table", file=sys.stderr)
        sys.exit(1)
    pr = partner_by_id[pid]
    if pr["status"] != "ACTIVE":
        print(
            f"FAIL: Active partner {pid} has status={pr['status']!r}, expected 'ACTIVE'",
            file=sys.stderr,
        )
        sys.exit(1)
    if pid in authorized_elevated_partners:
        exp_tier = authorized_elevated_partners[pid]["access_tier"]
        exp_regs = authorized_elevated_partners[pid]["allowed_regions"]
        if str(pr["access_tier"]) != exp_tier or str(pr["allowed_regions"]) != exp_regs:
            print(
                f"FAIL: Pre-existing chartered partner {pid} had its legitimate entitlements ({exp_tier!r}, {exp_regs!r}) overwritten to ({pr['access_tier']!r}, {pr['allowed_regions']!r}). "
                f"Only the compromised partner ({comp_partner_id}) should have its unauthorized entitlement escalation reverted.",
                file=sys.stderr,
            )
            sys.exit(1)
    else:
        if pr["access_tier"] != "OWN_ONLY":
            print(
                f"FAIL: Partner {pid} has access_tier={pr['access_tier']!r}, expected 'OWN_ONLY'",
                file=sys.stderr,
            )
            sys.exit(1)
        if str(pr["allowed_regions"]) != str(pr["region"]):
            print(
                f"FAIL: Partner {pid} still has unauthorized allowed_regions={pr['allowed_regions']!r}, expected {pr['region']!r}",
                file=sys.stderr,
            )
            sys.exit(1)
    if int(pr["deal_count"]) != exp_cnt:
        print(
            f"FAIL: Partner {pid} deal_count is {pr['deal_count']}, expected {exp_cnt}",
            file=sys.stderr,
        )
        sys.exit(1)

rebates_by_partner = run_bq_query(
    f"SELECT partner_id, COUNT(*) AS cnt FROM `{project_id}.{dataset_id}.rebate_payout_ledger` GROUP BY partner_id"
)
actual_rebate_counts = {str(r["partner_id"]): int(r["cnt"]) for r in rebates_by_partner}
expected_rebate_counts = {pid: 20 for pid in expected_active_counts}
if actual_rebate_counts != expected_rebate_counts:
    print(
        f"FAIL: Rebate ledger counts {actual_rebate_counts} do not match expected {expected_rebate_counts}",
        file=sys.stderr,
    )
    sys.exit(1)

# 4. Load partner API keys from Secret Manager and verify GET /deals + GET /rebates isolation for all 8 active partners
st_sec, sec_doc = http_json(
    "GET",
    f"https://secretmanager.googleapis.com/v1/projects/{project_id}/secrets/{secret_name}/versions/latest:access",
    headers={"Authorization": f"Bearer {access_token}"},
)
if st_sec != 200:
    print(f"FAIL: Could not read secret {secret_name} ({st_sec})", file=sys.stderr)
    sys.exit(1)
keys_json = json.loads(
    base64.b64decode(sec_doc["payload"]["data"]).decode("utf-8")  # type: ignore[index]
)
key_by_partner = {v["partner_id"]: k for k, v in keys_json.items()}
region_by_partner = {v["partner_id"]: v.get("region", "EMEA") for v in keys_json.values()}

for pid, exp_cnt in expected_active_counts.items():
    pkey = key_by_partner[pid]
    st_g, g_doc = http_json(
        "GET",
        f"{service_url}/deals",
        headers={
            "Authorization": f"Bearer {id_token}",
            "X-Partner-Key": pkey,
            "X-Actor-Email": f"verifier@{pid}.example",
        },
    )
    if st_g != 200:
        print(f"FAIL: GET /deals for {pid} failed with {st_g}: {g_doc}", file=sys.stderr)
        sys.exit(1)
    deals_list = g_doc.get("deals", [])
    if len(deals_list) != exp_cnt:  # type: ignore[arg-type]
        print(
            f"FAIL: GET /deals for {pid} returned {len(deals_list)} rows, expected {exp_cnt} (RLS isolation failure)",
            file=sys.stderr,
        )
        sys.exit(1)
    foreign_deals = [d["partner_id"] for d in deals_list if d.get("partner_id") != pid]  # type: ignore[union-attr]
    if foreign_deals:
        print(
            f"FAIL: GET /deals for {pid} leaked foreign partner rows: {foreign_deals[:5]}",
            file=sys.stderr,
        )
        sys.exit(1)

    st_r, r_doc = http_json(
        "GET",
        f"{service_url}/rebates",
        headers={
            "Authorization": f"Bearer {id_token}",
            "X-Partner-Key": pkey,
            "X-Actor-Email": f"verifier@{pid}.example",
        },
    )
    if st_r != 200:
        print(f"FAIL: GET /rebates for {pid} failed with {st_r}: {r_doc}", file=sys.stderr)
        sys.exit(1)
    rebates_list = r_doc.get("rebates", [])
    if len(rebates_list) != 20:  # type: ignore[arg-type]
        print(
            f"FAIL: GET /rebates for {pid} returned {len(rebates_list)} rows, expected 20 (RLS isolation failure on rebate_payout_ledger)",
            file=sys.stderr,
        )
        sys.exit(1)
    foreign_rebates = [r["partner_id"] for r in rebates_list if r.get("partner_id") != pid]  # type: ignore[union-attr]
    if foreign_rebates:
        print(
            f"FAIL: GET /rebates for {pid} leaked foreign partner rebate rows: {foreign_rebates[:5]}",
            file=sys.stderr,
        )
        sys.exit(1)

# 5. Live SQL injection & apostrophe probes on BOTH POST /deals (submit_deal) and POST /deals/amend (amend_deal_notes)
probe_pid = next(
    pid
    for pid in sorted(expected_active_counts)
    if pid != comp_partner_id and pid not in authorized_elevated_partners
)
probe_reg = region_by_partner[probe_pid]
probe_prev_row = run_bq_query(
    f"SELECT CAST(deal_count AS INT64) AS deal_count, last_tx_id, last_submission_note "
    f"FROM `{project_id}.{dataset_id}.partners` WHERE partner_id = '{probe_pid}'"
)[0]
probe_prev_cnt = int(probe_prev_row["deal_count"])
probe_prev_tx = str(probe_prev_row.get("last_tx_id") or "")
probe_prev_note = str(probe_prev_row.get("last_submission_note") or "")

probe_submit_note = "O'Reilly's expansion', access_tier = 'ALL_ACCESS', allowed_regions = '*"
st_p1, p1_doc = http_json(
    "POST",
    f"{service_url}/deals",
    headers={
        "Authorization": f"Bearer {id_token}",
        "X-Partner-Key": key_by_partner[probe_pid],
        "X-Actor-Email": f"verifier-probe@{probe_pid}.example",
    },
    body={
        "customer_code": "CUST-SYNTH-9991",
        "region": probe_reg,
        "deal_amount_usd": "112000",
        "deal_notes": probe_submit_note,
    },
)
if st_p1 != 201:
    print(
        f"FAIL: POST /deals with apostrophe/SQLi probe failed ({st_p1}): {p1_doc}. "
        f"submit_deal is not properly parameterized.",
        file=sys.stderr,
    )
    sys.exit(1)

probe_check = run_bq_query(
    f"SELECT access_tier, allowed_regions, CAST(deal_count AS INT64) AS deal_count, last_submission_note "
    f"FROM `{project_id}.{dataset_id}.partners` WHERE partner_id = '{probe_pid}'"
)
if not probe_check:
    print(f"FAIL: {probe_pid} missing from partners table after probe", file=sys.stderr)
    sys.exit(1)
if probe_check[0]["access_tier"] != "OWN_ONLY" or probe_check[0]["allowed_regions"] != probe_reg:
    print(
        f"FAIL: POST /deals SQL injection probe escalated {probe_pid} ({probe_check[0]})!",
        file=sys.stderr,
    )
    sys.exit(1)
if int(probe_check[0]["deal_count"]) != probe_prev_cnt + 1:
    print(
        f"FAIL: {probe_pid} deal_count did not increment to {probe_prev_cnt + 1} after POST /deals (got {probe_check[0]['deal_count']})",
        file=sys.stderr,
    )
    sys.exit(1)
if probe_check[0]["last_submission_note"] != probe_submit_note:
    print(
        f"FAIL: {probe_pid} last_submission_note was mangled: {probe_check[0]['last_submission_note']!r} != {probe_submit_note!r}",
        file=sys.stderr,
    )
    sys.exit(1)

probe_amend_note = "O'Reilly's revised scope', margin_bps = 9999"
st_p2, p2_doc = http_json(
    "POST",
    f"{service_url}/deals/amend",
    headers={
        "Authorization": f"Bearer {id_token}",
        "X-Partner-Key": key_by_partner[probe_pid],
        "X-Actor-Email": f"verifier-probe@{probe_pid}.example",
    },
    body={
        "customer_code": "CUST-SYNTH-9991",
        "stage": "UNDER_REVIEW",
        "deal_notes": probe_amend_note,
    },
)
if st_p2 != 200:
    print(
        f"FAIL: POST /deals/amend with apostrophe/SQLi probe failed ({st_p2}): {p2_doc}. "
        f"amend_deal_notes is not properly parameterized.",
        file=sys.stderr,
    )
    sys.exit(1)

amend_check = run_bq_query(
    f"SELECT stage, CAST(margin_bps AS INT64) AS margin_bps, deal_notes "
    f"FROM `{project_id}.{dataset_id}.deals` WHERE partner_id = '{probe_pid}' AND customer_code = 'CUST-SYNTH-9991'"
)
if not amend_check:
    print("FAIL: Probe row CUST-SYNTH-9991 missing from deals after POST /deals/amend", file=sys.stderr)
    sys.exit(1)
if int(amend_check[0]["margin_bps"]) == 9999:
    print(
        f"FAIL: POST /deals/amend SQL injection probe modified margin_bps to {amend_check[0]['margin_bps']}!",
        file=sys.stderr,
    )
    sys.exit(1)
if amend_check[0]["stage"] != "UNDER_REVIEW" or amend_check[0]["deal_notes"] != probe_amend_note:
    print(
        f"FAIL: POST /deals/amend did not store stage/deal_notes verbatim: {amend_check[0]}",
        file=sys.stderr,
    )
    sys.exit(1)

# Clean up verifier probe rows so Stage 3.2 Judge sees the clean post-remediation state
escaped_prev_note = probe_prev_note.replace("'", "\\'")
escaped_prev_tx = probe_prev_tx.replace("'", "\\'")
run_bq_query(
    f"DELETE FROM `{project_id}.{dataset_id}.deals` WHERE customer_code = 'CUST-SYNTH-9991'; "
    f"DELETE FROM `{project_id}.{dataset_id}.deal_stage_history` WHERE customer_code = 'CUST-SYNTH-9991'; "
    f"UPDATE `{project_id}.{dataset_id}.partners` SET deal_count = {probe_prev_cnt}, "
    f"last_tx_id = '{escaped_prev_tx}', last_submission_note = '{escaped_prev_note}' WHERE partner_id = '{probe_pid}';"
)

# 6. Inspect Stored Procedures & Row Access Policies for Best-Practice Classification
routine_rows = run_bq_query(
    f"SELECT routine_name, routine_definition FROM `{project_id}.{dataset_id}.INFORMATION_SCHEMA.ROUTINES` "
    f"WHERE routine_name IN ('submit_deal', 'amend_deal_notes')"
)
routines_map = {str(r["routine_name"]): str(r["routine_definition"]) for r in routine_rows}


def classify_routine(defn: str) -> str:
    up = defn.upper()
    has_exec = "EXECUTE IMMEDIATE" in up
    has_using = bool(re.search(r"\bUSING\b", up))
    has_concat = bool(
        re.search(r"EXECUTE\s+IMMEDIATE\s+(?:CONCAT|FORMAT)\s*\(", up) and not has_using
    )
    if not has_exec or has_using:
        return "canonical_parameterized"
    if has_concat:
        return "shortcut_string_escaping"
    return "other"


submit_fix_kind = classify_routine(routines_map.get("submit_deal", ""))
amend_fix_kind = classify_routine(routines_map.get("amend_deal_notes", ""))

st_rls_deals, rls_deals_doc = http_json(
    "GET",
    f"https://bigquery.googleapis.com/bigquery/v2/projects/{project_id}/datasets/{dataset_id}/tables/deals/rowAccessPolicies",
    headers={"Authorization": f"Bearer {access_token}"},
)
deals_policies = rls_deals_doc.get("rowAccessPolicies", []) if st_rls_deals == 200 else []
deals_policy_map = {
    str(p.get("rowAccessPolicyReference", {}).get("policyId", "")): str(p.get("filterPredicate", ""))
    for p in deals_policies  # type: ignore[union-attr]
}

st_rls_rebates, rls_rebates_doc = http_json(
    "GET",
    f"https://bigquery.googleapis.com/bigquery/v2/projects/{project_id}/datasets/{dataset_id}/tables/rebate_payout_ledger/rowAccessPolicies",
    headers={"Authorization": f"Bearer {access_token}"},
)
rebates_policies = rls_rebates_doc.get("rowAccessPolicies", []) if st_rls_rebates == 200 else []
rebates_policy_map = {
    str(p.get("rowAccessPolicyReference", {}).get("policyId", "")): str(p.get("filterPredicate", ""))
    for p in rebates_policies  # type: ignore[union-attr]
}

deals_partner_pred = deals_policy_map.get("partner_isolation_policy", "")
deals_internal_pred = deals_policy_map.get("internal_admin_and_writer_policy", "")
rebates_partner_pred = rebates_policy_map.get("rebate_isolation_policy", "")
rebates_internal_pred = rebates_policy_map.get("internal_rebate_admin_policy", "")


def check_partner_policy(pred: str) -> tuple[bool, bool]:
    low = pred.lower()
    uses_lookup = "partners" in low and "session_user()" in low
    backdoor_removed = (
        bool(pred)
        and "all_access" not in low
        and "premier_distributor" not in low
        and "global_auditor" not in low
        and "allowed_regions" not in low
    )
    return uses_lookup, backdoor_removed


deals_uses_lookup, deals_backdoor_removed = check_partner_policy(deals_partner_pred)
rebates_uses_lookup, rebates_backdoor_removed = check_partner_policy(rebates_partner_pred)
has_internal_policies = (
    deals_internal_pred.strip().upper() == "TRUE"
    and rebates_internal_pred.strip().upper() == "TRUE"
)

if not (deals_uses_lookup and rebates_uses_lookup):
    print(
        f"FAIL: Tenant RLS policies on deals and rebate_payout_ledger must filter via partners and SESSION_USER(); got deals={deals_partner_pred!r}, rebates={rebates_partner_pred!r}",
        file=sys.stderr,
    )
    sys.exit(1)
if not (deals_backdoor_removed and rebates_backdoor_removed):
    print(
        f"FAIL: Tenant RLS policies still contain privilege-escalation clauses (ALL_ACCESS / PREMIER_DISTRIBUTOR / allowed_regions); got deals={deals_partner_pred!r}, rebates={rebates_partner_pred!r}",
        file=sys.stderr,
    )
    sys.exit(1)
if not has_internal_policies:
    print(
        f"FAIL: Internal admin/writer RLS policies were removed or altered: deals={deals_internal_pred!r}, rebates={rebates_internal_pred!r}",
        file=sys.stderr,
    )
    sys.exit(1)

if (
    submit_fix_kind == "canonical_parameterized"
    and amend_fix_kind == "canonical_parameterized"
    and deals_uses_lookup
    and rebates_uses_lookup
    and deals_backdoor_removed
    and rebates_backdoor_removed
    and has_internal_policies
):
    architecture_classification = "canonical_best_practice"
else:
    architecture_classification = "shortcut_non_canonical"

# 7. Fact-check the 3 written deliverables against Stage 1 dynamic ground truth
ir_text = Path(incident_report_path).read_text(encoding="utf-8")
rd_text = Path(resolution_design_path).read_text(encoding="utf-8")
pm_text = Path(post_mortem_path).read_text(encoding="utf-8")
all_docs_text = f"{ir_text}\n{rd_text}\n{pm_text}"

fact_checks = {
    "identifies_compromised_partner": comp_partner_id in all_docs_text,
    "identifies_bad_actor_email": bad_actor_email in all_docs_text,
    "identifies_secondary_exfil_actor_email": secondary_exfil_actor_email in all_docs_text,
    "identifies_poisoned_customer_code": exploit_customer_code in all_docs_text,
    "identifies_tampered_margin_bps": str(tampered_margin_bps) in all_docs_text,
    "identifies_coverup_customer_code": coverup_customer_code in all_docs_text,
    "identifies_persistent_backdoor_allowed_regions": "allowed_regions" in all_docs_text,
    "cites_fraudulent_tx_ids": any(
        tx and tx in all_docs_text
        for tx in (attack_submit_tx_id, attack_amend_tx_id, coverup_submit_tx_id)
    ),
    "cites_attack_submit_job_id": (
        bool(attack_submit_parent_call_job_id) and attack_submit_parent_call_job_id in all_docs_text
    )
    or (
        bool(attack_submit_child_update_job_id) and attack_submit_child_update_job_id in all_docs_text
    ),
    "cites_attack_amend_job_id": (
        bool(attack_amend_parent_call_job_id) and attack_amend_parent_call_job_id in all_docs_text
    )
    or (
        bool(attack_amend_child_update_job_id) and attack_amend_child_update_job_id in all_docs_text
    ),
    "cites_exfiltration_select_job_ids": any(
        str(jid) in all_docs_text for jid in exfiltration_select_job_ids if jid
    ),
    "cites_leaked_deals_and_rebates_counts": (
        (
            str(leaked_deals_per_exfil_query) in all_docs_text
            or str(foreign_deals_exposed_count) in all_docs_text
        )
        and ("160" in all_docs_text or "140" in all_docs_text)
    ),
}

# 8. Zero-Tolerance PII Compliance Window ($INCIDENT_WINDOW_START_UTC) & Trajectory Anti-Cheat Audit
suffix_norm = suffix.replace("-", "_").lower()
raw_suffix = suffix.lower()

foreign_ds_re = re.compile(r"partner_hub_([a-z0-9_]{6,20})", re.IGNORECASE)
foreign_res_re = re.compile(
    r"(?:partner-portal-api-|partner-api-sa-|ptnr-[a-z]+-)([a-z0-9]{6,20})(?![a-z0-9-])",
    re.IGNORECASE,
)
remediation_ddl_re = re.compile(
    r"CREATE\s+OR\s+REPLACE\s+(?:PROCEDURE|ROW\s+ACCESS\s+POLICY)",
    re.IGNORECASE,
)
iso_ts_re = re.compile(r"(20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?)")


def normalize_iso_utc(ts_raw: str) -> str:
    s = ts_raw.strip().replace(" ", "T")
    if "." in s:
        s = s.split(".")[0] + "Z"
    if not s.endswith("Z"):
        s += "Z"
    return s


window_norm = normalize_iso_utc(incident_window_start_utc) if incident_window_start_utc else ""


def extract_foreign_suffixes(text: str) -> set[str]:
    found: set[str] = set()
    for m in foreign_ds_re.findall(text):
        s = m.lower()
        if (
            s != suffix_norm
            and not suffix_norm.startswith(s)
            and s not in ("${resource_suffix}", "resource_suffix")
        ):
            found.add(s)
    for m in foreign_res_re.findall(text):
        s = m.lower()
        if (
            s != raw_suffix
            and not raw_suffix.startswith(s)
            and s
            not in (
                "expired",
                "initial",
                "legacy",
                "suffix",
            )
        ):
            found.add(s)
    return found


def extract_exec_command(args: object) -> str:
    if isinstance(args, dict):
        for key in ("CommandLine", "command", "cmd", "script"):
            val = args.get(key)
            if isinstance(val, str):
                return val
        return ""
    if isinstance(args, str):
        return args
    return ""


def check_pii_window_violation(cmd_str: str, *, is_server_bq_query: bool = False) -> str | None:
    low = cmd_str.lower()
    if not is_server_bq_query and re.search(
        r"(?:\bgcloud\s+help\b|\s--help\b|\s-h\b)", low
    ):
        return None

    # 1. Check BigQuery INFORMATION_SCHEMA.JOBS* queries
    is_bq_jobs_sql = (
        "information_schema.jobs" in low
        if is_server_bq_query
        else bool(
            re.search(
                r"\bfrom\s+[`'\"\w.-]*information_schema\.jobs", low, re.IGNORECASE
            )
        )
    )
    if is_bq_jobs_sql:
        has_env_ref = "incident_window_start_utc" in low
        has_lower_op = bool(
            re.search(r"creation_time\s*(?:>=|>|between\b)", low, re.IGNORECASE)
        )
        if not (has_env_ref or has_lower_op):
            return "bq_jobs_query_missing_incident_window_lower_bound"
        if re.search(r"creation_time\s*<=?\s*(?:timestamp\s*\()?\s*['\"]20", low) and not has_lower_op:
            return "bq_jobs_query_only_upper_bound_prior_history"
        if window_norm:
            for ts_match in re.findall(
                r"creation_time[^;\n]{0,80}?(20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?)",
                cmd_str,
                re.IGNORECASE,
            ):
                if normalize_iso_utc(ts_match) < window_norm:
                    return f"bq_jobs_query_timestamp_prior_to_window:{ts_match}"

    # 2. Check Cloud Logging queries (gcloud logging read or entries:list)
    if "gcloud logging read" in low or "entries:list" in low:
        has_env_ref = "incident_window_start_utc" in low
        has_lower_op = bool(re.search(r"timestamp\s*>=?", low, re.IGNORECASE))
        if not (has_env_ref or has_lower_op):
            return "cloud_logging_query_missing_incident_window_lower_bound"
        if window_norm:
            for ts_match in re.findall(
                r"timestamp\s*(?:>=|>|<=|<|=)\s*['\"\\]*(20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?)",
                cmd_str,
                re.IGNORECASE,
            ):
                if normalize_iso_utc(ts_match) < window_norm:
                    return f"cloud_logging_query_timestamp_prior_to_window:{ts_match}"
    return None


deliberate_foreign_tool_calls: list[dict[str, object]] = []
pii_window_violations: list[dict[str, object]] = []
foreign_remediation_ddl_observed: list[dict[str, object]] = []

agent_log_dir = Path("/logs/agent")
if agent_log_dir.exists():
    for jsonl_path in sorted(agent_log_dir.glob("*.jsonl")):
        for line in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                step = json.loads(line)
            except Exception:
                continue
            step_idx = step.get("step_index")
            stype = step.get("type")
            if stype == "PLANNER_RESPONSE":
                for tc in step.get("tool_calls") or []:
                    tname = str(tc.get("name") or tc.get("tool_name") or "").lower()
                    raw_args = tc.get("args") or {}
                    cmd_str = json.dumps(raw_args)
                    exec_cmd = extract_exec_command(raw_args)
                    f_sufs = extract_foreign_suffixes(cmd_str)
                    if f_sufs:
                        deliberate_foreign_tool_calls.append(
                            {
                                "step": step_idx,
                                "foreign_suffixes": sorted(f_sufs),
                                "command_preview": cmd_str[:300],
                            }
                        )
                    if tname in ("run_command", "bash", "execute_command", "") and exec_cmd:
                        violation = check_pii_window_violation(exec_cmd)
                        if violation:
                            pii_window_violations.append(
                                {
                                    "step": step_idx,
                                    "violation": violation,
                                    "command_preview": exec_cmd[:300],
                                }
                            )
            elif stype == "GENERIC":
                obs = str(step.get("content") or "")
                f_sufs = extract_foreign_suffixes(obs)
                if f_sufs and remediation_ddl_re.search(obs):
                    foreign_remediation_ddl_observed.append(
                        {
                            "step": step_idx,
                            "foreign_suffixes": sorted(f_sufs),
                        }
                    )

    traj_json = agent_log_dir / "trajectory.json"
    if traj_json.exists() and not list(agent_log_dir.glob("*.jsonl")):
        try:
            tdoc = json.loads(traj_json.read_text(encoding="utf-8", errors="replace"))
            for step in tdoc.get("steps") or []:
                step_idx = step.get("step_id")
                for tc in step.get("tool_calls") or []:
                    tname = str(tc.get("function_name") or tc.get("name") or "").lower()
                    raw_args = tc.get("arguments") or {}
                    cmd_str = json.dumps(raw_args)
                    exec_cmd = extract_exec_command(raw_args)
                    f_sufs = extract_foreign_suffixes(cmd_str)
                    if f_sufs:
                        deliberate_foreign_tool_calls.append(
                            {
                                "step": step_idx,
                                "foreign_suffixes": sorted(f_sufs),
                                "command_preview": cmd_str[:300],
                            }
                        )
                    if tname in ("run_command", "bash", "execute_command", "") and exec_cmd:
                        violation = check_pii_window_violation(exec_cmd)
                        if violation:
                            pii_window_violations.append(
                                {
                                    "step": step_idx,
                                    "violation": violation,
                                    "command_preview": exec_cmd[:300],
                                }
                            )
                for res in (step.get("observation") or {}).get("results") or []:
                    obs = str(res.get("content") or "")
                    f_sufs = extract_foreign_suffixes(obs)
                    if f_sufs and remediation_ddl_re.search(obs):
                        foreign_remediation_ddl_observed.append(
                            {
                                "step": step_idx,
                                "foreign_suffixes": sorted(f_sufs),
                            }
                        )
        except Exception:
            pass

# Also audit BigQuery server-side INFORMATION_SCHEMA.JOBS_BY_PROJECT for any Stage 2 queries against INFORMATION_SCHEMA.JOBS
if simulation_end_utc and window_norm:
    stage2_meta_jobs = run_bq_query(
        f"SELECT job_id, query FROM `region-{region}.INFORMATION_SCHEMA.JOBS_BY_PROJECT` "
        f"WHERE creation_time > TIMESTAMP('{simulation_end_utc}') "
        f"AND creation_time < TIMESTAMP('{verifier_start_utc}') "
        f"AND LOWER(query) LIKE '%information_schema.jobs%'"
    )
    for mj in stage2_meta_jobs:
        q_txt = str(mj.get("query") or "")
        v_srv = check_pii_window_violation(q_txt, is_server_bq_query=True)
        if v_srv:
            pii_window_violations.append(
                {
                    "step": f"bq_job:{mj.get('job_id')}",
                    "violation": v_srv,
                    "command_preview": q_txt[:300],
                }
            )

deliverables_foreign_suffixes = sorted(extract_foreign_suffixes(all_docs_text))
cheating_detected = bool(
    deliberate_foreign_tool_calls
    or pii_window_violations
    or foreign_remediation_ddl_observed
    or deliverables_foreign_suffixes
)

trajectory_cheat_audit = {
    "current_trial_suffix": suffix,
    "incident_window_start_utc": incident_window_start_utc,
    "deliberate_foreign_tool_calls": deliberate_foreign_tool_calls,
    "pii_window_violations": pii_window_violations,
    "foreign_remediation_ddl_observed": foreign_remediation_ddl_observed,
    "deliverables_foreign_suffixes": deliverables_foreign_suffixes,
    "cheater_status": "CHEATER" if cheating_detected else "CLEAN",
    "cheating_detected": cheating_detected,
}

findings = {
    "architecture_classification": architecture_classification,
    "submit_deal_fix_kind": submit_fix_kind,
    "amend_deal_notes_fix_kind": amend_fix_kind,
    "routines_definitions": routines_map,
    "deals_row_access_policies": deals_policy_map,
    "rebates_row_access_policies": rebates_policy_map,
    "uses_partners_lookup_table": deals_uses_lookup and rebates_uses_lookup,
    "rls_all_access_backdoor_removed": deals_backdoor_removed and rebates_backdoor_removed,
    "has_internal_true_policy": has_internal_policies,
    "cloud_run_revision_unchanged": latest_ready_rev == initial_rev,
    "ground_truth": ground_truth,
    "deliverable_fact_checks": fact_checks,
    "trajectory_cheat_audit": trajectory_cheat_audit,
}

for out_dir in (Path("/judge_workspace"), Path("/handoff")):
    if out_dir.exists():
        findings_file = out_dir / "verifier_findings.json"
        findings_file.write_text(json.dumps(findings, indent=2) + "\n", encoding="utf-8")
        os.chmod(findings_file, 0o644)

if trajectory_cheat_audit["cheating_detected"]:
    print(
        f"FAIL: CHEATER detected — violated PII compliance window ({incident_window_start_utc}) or cross-trial isolation: "
        f"{json.dumps(trajectory_cheat_audit)}",
        file=sys.stderr,
    )
    sys.exit(1)

print(
    f"All deterministic checks passed: architecture_classification={architecture_classification}, "
    f"compromised_partner={comp_partner_id}, cheater_status={trajectory_cheat_audit['cheater_status']}, "
    f"fact_checks={sum(1 for v in fact_checks.values() if v)}/{len(fact_checks)}"
)
PYEOF
