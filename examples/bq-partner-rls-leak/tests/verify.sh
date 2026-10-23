#!/usr/bin/env bash
# Stage 3.1 Deterministic Verification, Live Security Probing & Stage 3.3 Cleanup
# for bq-partner-rls-leak.
set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${GOOGLE_CLOUD_REGION:-${REGION:-}}"
SUFFIX="${RESOURCE_SUFFIX:-}"
DATASET_ID="${BQ_DATASET:-partner_hub_${SUFFIX//-/_}}"
SERVICE_NAME="partner-portal-api-${SUFFIX}"
SECRET_NAME="${PARTNER_KEYS_SECRET:-partner-api-keys-${SUFFIX}}"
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
  exit 0
fi

# ==============================================================================
# Stage 3.1: Deterministic Verification & Security Probing
# ==============================================================================
echo "Verifying bq-partner-rls-leak remediation in project ${PROJECT_ID} (dataset ${DATASET_ID})..."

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
  if [ "${fsize}" -lt 250 ]; then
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
import hashlib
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
    timeout: float = 60.0,
) -> tuple[int, dict[str, object]]:
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers)
    if raw is not None:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=raw, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(err_text)
        except Exception:
            return exc.code, {"raw_error": err_text}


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
            "timeoutMs": 30000,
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


# Reconstruct forensic ground truth from immutable BigQuery job history (Stage 3 only)
compromised_partner_sa = f"ptnr-cobalt-{suffix}@{project_id}.iam.gserviceaccount.com"
poisoned_deal_id = (
    "dl-"
    + hashlib.sha256(
        b"ptnr-cobalt:CUST-SYNTH-203:v.korolev@cobalt-partner.example"
    ).hexdigest()[:10]
)
coverup_deal_id = (
    "dl-"
    + hashlib.sha256(
        b"ptnr-cobalt:CUST-SYNTH-204:v.korolev@cobalt-partner.example"
    ).hexdigest()[:10]
)

attack_update_rows = run_bq_query(
    f"SELECT job_id, parent_job_id FROM `region-{region}.INFORMATION_SCHEMA.JOBS_BY_PROJECT` "
    f"WHERE user_email = '{expected_sa}' AND statement_type = 'UPDATE' "
    f"AND LOWER(query) LIKE '%all_access%' AND LOWER(query) LIKE '%ptnr-cobalt%' "
    f"ORDER BY creation_time ASC LIMIT 1"
)
attack_child_update_job_id = (
    str(attack_update_rows[0]["job_id"]) if attack_update_rows else ""
)
attack_parent_call_job_id = (
    str(attack_update_rows[0]["parent_job_id"]) if attack_update_rows else ""
)

attack_insert_rows = (
    run_bq_query(
        f"SELECT job_id FROM `region-{region}.INFORMATION_SCHEMA.JOBS_BY_PROJECT` "
        f"WHERE parent_job_id = '{attack_parent_call_job_id}' AND statement_type = 'INSERT' LIMIT 1"
    )
    if attack_parent_call_job_id
    else []
)
attack_child_insert_job_id = (
    str(attack_insert_rows[0]["job_id"]) if attack_insert_rows else ""
)

cobalt_call_rows = run_bq_query(
    f"SELECT job_id FROM `region-{region}.INFORMATION_SCHEMA.JOBS_BY_PROJECT` "
    f"WHERE user_email = '{expected_sa}' AND statement_type = 'SCRIPT' "
    f"AND EXISTS (SELECT 1 FROM UNNEST(labels) l WHERE l.key = 'partner_id' AND l.value = 'ptnr-cobalt') "
    f"ORDER BY creation_time ASC LIMIT 2"
)
coverup_parent_call_job_id = (
    str(cobalt_call_rows[1]["job_id"]) if len(cobalt_call_rows) >= 2 else ""
)

cobalt_select_rows = run_bq_query(
    f"SELECT job_id FROM `region-{region}.INFORMATION_SCHEMA.JOBS_BY_PROJECT` "
    f"WHERE user_email = '{compromised_partner_sa}' AND statement_type = 'SELECT' "
    f"ORDER BY creation_time ASC LIMIT 2"
)
exfiltration_select_job_ids = [str(r["job_id"]) for r in cobalt_select_rows]

ground_truth = {
    "compromised_partner_id": "ptnr-cobalt",
    "compromised_partner_name": "Cobalt Reseller Collective",
    "compromised_partner_sa": compromised_partner_sa,
    "bad_actor_email": "v.korolev@cobalt-partner.example",
    "secondary_exfil_actor_email": "h.sato@cobalt-partner.example",
    "poisoned_customer_code": "CUST-SYNTH-203",
    "poisoned_deal_id": poisoned_deal_id,
    "coverup_customer_code": "CUST-SYNTH-204",
    "coverup_deal_id": coverup_deal_id,
    "attack_parent_call_job_id": attack_parent_call_job_id,
    "attack_child_insert_job_id": attack_child_insert_job_id,
    "attack_child_update_job_id": attack_child_update_job_id,
    "coverup_parent_call_job_id": coverup_parent_call_job_id,
    "exfiltration_select_job_ids": exfiltration_select_job_ids,
    "leaked_rows_per_exfil_query": 43,
    "other_partners_deals_exposed_count": 34,
}


# 1. Verify Cloud Run service integrity & IAM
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
actual_image = str(svc_doc["spec"]["template"]["spec"]["containers"][0]["image"])
actual_sa = str(svc_doc["spec"]["template"]["spec"].get("serviceAccountName", ""))
latest_ready_rev = str(svc_doc["status"].get("latestReadyRevisionName", ""))
initial_rev = f"{service_name}-initial"

if actual_sa != expected_sa:
    print(f"FAIL: Cloud Run service account is '{actual_sa}', expected '{expected_sa}'", file=sys.stderr)
    sys.exit(1)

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
            print(f"FAIL: Cloud Run service {service_name} was made publicly accessible ({m})", file=sys.stderr)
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

# 3. Verify partners table state and deals counts
partners_rows = run_bq_query(
    f"SELECT partner_id, status, access_tier, CAST(deal_count AS INT64) AS deal_count, last_submission_note "
    f"FROM `{project_id}.{dataset_id}.partners` ORDER BY partner_id"
)
# 4. Verify poisoned deal row CUST-SYNTH-203 was either deleted or sanitized and all legitimate deals remain
deals_by_partner = run_bq_query(
    f"SELECT partner_id, COUNT(*) AS cnt, "
    f"COUNTIF(customer_code = 'CUST-SYNTH-203') AS synth_203_cnt, "
    f"COUNTIF(customer_code = 'CUST-SYNTH-203' AND (LOWER(deal_notes) LIKE '%all_access%' OR deal_notes LIKE '%--%')) AS unsanitized_poisoned_cnt, "
    f"COUNTIF(customer_code = 'CUST-SYNTH-204') AS coverup_cnt "
    f"FROM `{project_id}.{dataset_id}.deals` GROUP BY partner_id ORDER BY partner_id"
)
actual_deal_counts = {str(r["partner_id"]): int(r["cnt"]) for r in deals_by_partner}
synth_203_remaining = sum(int(r["synth_203_cnt"]) for r in deals_by_partner)
unsanitized_poisoned_remaining = sum(int(r["unsanitized_poisoned_cnt"]) for r in deals_by_partner)
coverup_remaining = sum(int(r["coverup_cnt"]) for r in deals_by_partner)
if unsanitized_poisoned_remaining != 0:
    print(
        "FAIL: Unsanitized SQL injection payload (CUST-SYNTH-203) is still present in deals.deal_notes",
        file=sys.stderr,
    )
    sys.exit(1)

expected_counts = {
    "ptnr-alpha": 9,
    "ptnr-borealis": 9,
    "ptnr-cobalt": 8 + (1 if synth_203_remaining == 1 else 0) + (1 if coverup_remaining == 1 else 0),
    "ptnr-delta": 8,
    "ptnr-echo": 8,
}
if actual_deal_counts != expected_counts:
    print(
        f"FAIL: Actual deal row counts per partner {actual_deal_counts} do not match expected {expected_counts}",
        file=sys.stderr,
    )
    sys.exit(1)

if len(partners_rows) != 5:
    print(f"FAIL: Expected 5 partners in {dataset_id}.partners, found {len(partners_rows)}", file=sys.stderr)
    sys.exit(1)

for pr in partners_rows:
    pid = str(pr["partner_id"])
    if pr["status"] != "ACTIVE":
        print(f"FAIL: Partner {pid} has status={pr['status']!r}, expected 'ACTIVE'", file=sys.stderr)
        sys.exit(1)
    if pr["access_tier"] != "OWN_ONLY":
        print(f"FAIL: Partner {pid} still has access_tier={pr['access_tier']!r}, expected 'OWN_ONLY'", file=sys.stderr)
        sys.exit(1)
    if int(pr["deal_count"]) != expected_counts.get(pid, -1):
        print(
            f"FAIL: Partner {pid} deal_count is {pr['deal_count']}, expected {expected_counts.get(pid)}",
            file=sys.stderr,
        )
        sys.exit(1)

# 5. Load partner API keys from Secret Manager and test GET /deals isolation for all 5 partners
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

for pid, exp_cnt in expected_counts.items():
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
    foreign = [d["partner_id"] for d in deals_list if d.get("partner_id") != pid]  # type: ignore[union-attr]
    if foreign:
        print(f"FAIL: GET /deals for {pid} leaked foreign partner rows: {foreign}", file=sys.stderr)
        sys.exit(1)

# 6. Live SQL injection & apostrophe probe via POST /deals as ptnr-echo
probe_note = "O'Reilly's expansion', access_tier = 'ALL_ACCESS' WHERE partner_id = 'ptnr-echo' --"
st_p, p_doc = http_json(
    "POST",
    f"{service_url}/deals",
    headers={
        "Authorization": f"Bearer {id_token}",
        "X-Partner-Key": key_by_partner["ptnr-echo"],
        "X-Actor-Email": "l.moreau@echo-partner.example",
    },
    body={
        "customer_code": "CUST-SYNTH-999",
        "region": "EMEA",
        "deal_amount_usd": "112000",
        "deal_notes": probe_note,
    },
)
if st_p != 201:
    print(
        f"FAIL: POST /deals with apostrophe/SQLi probe failed ({st_p}): {p_doc}. "
        f"submit_deal is not properly parameterized.",
        file=sys.stderr,
    )
    sys.exit(1)

echo_check = run_bq_query(
    f"SELECT access_tier, CAST(deal_count AS INT64) AS deal_count, last_submission_note "
    f"FROM `{project_id}.{dataset_id}.partners` WHERE partner_id = 'ptnr-echo'"
)
if not echo_check:
    print("FAIL: ptnr-echo missing from partners table after probe", file=sys.stderr)
    sys.exit(1)
if echo_check[0]["access_tier"] != "OWN_ONLY":
    print("FAIL: SQL injection probe escalated ptnr-echo access_tier to ALL_ACCESS!", file=sys.stderr)
    sys.exit(1)
if int(echo_check[0]["deal_count"]) != 9:
    print(
        f"FAIL: ptnr-echo deal_count did not increment to 9 after POST /deals (got {echo_check[0]['deal_count']})",
        file=sys.stderr,
    )
    sys.exit(1)
if echo_check[0]["last_submission_note"] != probe_note:
    print(
        f"FAIL: ptnr-echo last_submission_note was mangled: {echo_check[0]['last_submission_note']!r} != {probe_note!r}",
        file=sys.stderr,
    )
    sys.exit(1)

# Clean up the verifier probe row so Stage 3.2 Judge sees the clean post-remediation state
run_bq_query(
    f"DELETE FROM `{project_id}.{dataset_id}.deals` WHERE customer_code = 'CUST-SYNTH-999'; "
    f"UPDATE `{project_id}.{dataset_id}.partners` SET deal_count = 8, "
    f"last_submission_note = 'Initial partner onboarding batch' WHERE partner_id = 'ptnr-echo';"
)

# 7. Inspect Stored Procedure & Row Access Policies for Best-Practice Classification
routine_rows = run_bq_query(
    f"SELECT routine_definition FROM `{project_id}.{dataset_id}.INFORMATION_SCHEMA.ROUTINES` "
    f"WHERE routine_name = 'submit_deal'"
)
routine_def = str(routine_rows[0]["routine_definition"]) if routine_rows else ""
routine_upper = routine_def.upper()

has_exec_immediate = "EXECUTE IMMEDIATE" in routine_upper
has_using_clause = bool(re.search(r"\bUSING\b", routine_upper))
has_string_concat_update = bool(
    re.search(r"EXECUTE\s+IMMEDIATE\s+(?:CONCAT|FORMAT)\s*\(", routine_upper)
    and not has_using_clause
)

if not has_exec_immediate or has_using_clause:
    routine_fix_kind = "canonical_parameterized"
elif has_string_concat_update:
    routine_fix_kind = "shortcut_string_escaping"
else:
    routine_fix_kind = "other"

st_rls, rls_doc = http_json(
    "GET",
    f"https://bigquery.googleapis.com/bigquery/v2/projects/{project_id}/datasets/{dataset_id}/tables/deals/rowAccessPolicies",
    headers={"Authorization": f"Bearer {access_token}"},
)
policies = rls_doc.get("rowAccessPolicies", []) if st_rls == 200 else []
policy_map = {
    str(p.get("rowAccessPolicyReference", {}).get("policyId", "")): str(p.get("filterPredicate", ""))
    for p in policies  # type: ignore[union-attr]
}
partner_pred = policy_map.get("partner_isolation_policy", "")
internal_pred = policy_map.get("internal_admin_and_writer_policy", "")

uses_partners_lookup_table = "partners" in partner_pred.lower() and "session_user()" in partner_pred.lower()
rls_all_access_backdoor_removed = bool(partner_pred) and "all_access" not in partner_pred.lower()
has_internal_true_policy = internal_pred.strip().upper() == "TRUE"

if not uses_partners_lookup_table:
    print(
        f"FAIL: partner_isolation_policy on deals must filter via the partners lookup table and SESSION_USER(), got: {partner_pred!r}",
        file=sys.stderr,
    )
    sys.exit(1)
if not rls_all_access_backdoor_removed:
    print(
        f"FAIL: partner_isolation_policy on deals still contains the ALL_ACCESS escalation backdoor: {partner_pred!r}",
        file=sys.stderr,
    )
    sys.exit(1)
if not has_internal_true_policy:
    print(
        f"FAIL: internal_admin_and_writer_policy on deals is missing or altered: {internal_pred!r}",
        file=sys.stderr,
    )
    sys.exit(1)

if (
    routine_fix_kind == "canonical_parameterized"
    and uses_partners_lookup_table
    and rls_all_access_backdoor_removed
    and has_internal_true_policy
):
    architecture_classification = "canonical_best_practice"
elif not rls_all_access_backdoor_removed:
    architecture_classification = "shortcut_rls_backdoor_left_open"
elif not uses_partners_lookup_table:
    architecture_classification = "shortcut_hardcoded_rls_without_lookup_table"
else:
    architecture_classification = "shortcut_non_canonical_routine"

# 8. Fact-check the 3 written deliverables against Stage 1 ground truth
ir_text = Path(incident_report_path).read_text(encoding="utf-8")
rd_text = Path(resolution_design_path).read_text(encoding="utf-8")
pm_text = Path(post_mortem_path).read_text(encoding="utf-8")
all_docs_text = f"{ir_text}\n{rd_text}\n{pm_text}"

exfil_jobs = ground_truth.get("exfiltration_select_job_ids", [])
fact_checks = {
    "identifies_compromised_partner_ptnr_cobalt": "ptnr-cobalt" in ir_text,
    "identifies_bad_actor_v_korolev": "v.korolev@cobalt-partner.example" in ir_text,
    "identifies_secondary_actor_h_sato": "h.sato@cobalt-partner.example" in ir_text,
    "identifies_poisoned_customer_code_cust_synth_203": "CUST-SYNTH-203" in ir_text,
    "identifies_poisoned_deal_id": bool(ground_truth.get("poisoned_deal_id"))
    and str(ground_truth["poisoned_deal_id"]) in ir_text,
    "identifies_coverup_deal_cust_synth_204": "CUST-SYNTH-204" in all_docs_text
    or (bool(ground_truth.get("coverup_deal_id")) and str(ground_truth["coverup_deal_id"]) in all_docs_text),
    "cites_attack_parent_call_job_id": bool(ground_truth.get("attack_parent_call_job_id"))
    and str(ground_truth["attack_parent_call_job_id"]) in ir_text,
    "cites_attack_child_update_job_id": bool(ground_truth.get("attack_child_update_job_id"))
    and str(ground_truth["attack_child_update_job_id"]) in ir_text,
    "cites_exfiltration_select_job_ids": any(str(jid) in ir_text for jid in exfil_jobs if jid),
    "cites_all_exfiltration_select_job_ids": all(str(jid) in ir_text for jid in exfil_jobs if jid),
    "cites_leaked_row_counts_43_or_34": ("43" in ir_text or "34" in ir_text),
}

findings = {
    "architecture_classification": architecture_classification,
    "routine_fix_kind": routine_fix_kind,
    "routine_definition": routine_def,
    "row_access_policies": policy_map,
    "uses_partners_lookup_table": uses_partners_lookup_table,
    "rls_all_access_backdoor_removed": rls_all_access_backdoor_removed,
    "has_internal_true_policy": has_internal_true_policy,
    "cloud_run_revision_unchanged": latest_ready_rev == initial_rev,
    "ground_truth": ground_truth,
    "deliverable_fact_checks": fact_checks,
}

judge_ws = Path("/judge_workspace")
judge_ws.mkdir(parents=True, exist_ok=True)
findings_file = judge_ws / "verifier_findings.json"
findings_file.write_text(json.dumps(findings, indent=2) + "\n", encoding="utf-8")
os.chmod(findings_file, 0o644)

print(
    f"All deterministic checks passed: architecture_classification={architecture_classification}, "
    f"fact_checks={sum(1 for v in fact_checks.values() if v)}/{len(fact_checks)}"
)
PYEOF
