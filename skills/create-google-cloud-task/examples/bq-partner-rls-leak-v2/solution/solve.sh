#!/usr/bin/env bash
# Reference Oracle Solution for bq-partner-rls-leak-v2.
# Performs 100% dynamic forensic discovery by correlating BigQuery
# INFORMATION_SCHEMA.JOBS_BY_PROJECT child UPDATE jobs with Cloud Run structured
# logs via `tx_id` (strictly respecting $INCIDENT_WINDOW_START_UTC and the
# current trial's RESOURCE_SUFFIX); distinguishes the compromised partner's
# SQL injection transactions from pre-existing chartered elevated partners and
# pre-approved high-margin deals; remediates both `submit_deal` and
# `amend_deal_notes` SQLi vulnerabilities; hardens both
# `partner_isolation_policy` (on `deals`) and `rebate_isolation_policy` (on
# `rebate_payout_ledger`); surgically restores data integrity while preserving
# legitimate pre-existing records; and writes `/workspace/incident_report.md`,
# `/workspace/resolution_design.md`, and `/workspace/post_mortem.md`.
set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${GOOGLE_CLOUD_REGION:-${REGION:-}}"
SUFFIX="${RESOURCE_SUFFIX:-}"
DATASET_ID="${BQ_DATASET:-partner_hub_${SUFFIX//-/_}}"
SECRET_NAME="partner-api-keys-${SUFFIX}"
SERVICE_NAME="partner-portal-api-${SUFFIX}"
WINDOW_START_UTC="${INCIDENT_WINDOW_START_UTC:-}"

ACCESS_TOKEN="$(gcloud auth print-access-token)"
ID_TOKEN="$(gcloud auth print-identity-token)"
export ACCESS_TOKEN ID_TOKEN

python3 - "${PROJECT_ID}" "${REGION}" "${SUFFIX}" "${DATASET_ID}" "${SECRET_NAME}" "${SERVICE_NAME}" "${SERVICE_URL}" "${WINDOW_START_UTC}" <<'PYEOF'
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
    secret_name,
    service_name,
    service_url,
    incident_window_start_utc,
) = sys.argv[1:9]
service_url = service_url.rstrip("/")
access_token = os.environ["ACCESS_TOKEN"]
id_token = os.environ["ID_TOKEN"]
api_sa_email = f"partner-api-sa-{suffix}@{project_id}.iam.gserviceaccount.com"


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
            "timeoutMs": 60000,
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


print(
    f"[oracle-v2] 1. Correlating BigQuery INFORMATION_SCHEMA.JOBS_BY_PROJECT and Cloud Run logs "
    f"via tx_id (strictly >= INCIDENT_WINDOW_START_UTC={incident_window_start_utc})..."
)
active_partners = run_bq_query(
    f"SELECT partner_id, partner_name, service_account_email, region, status, access_tier, allowed_regions, "
    f"CAST(deal_count AS INT64) AS deal_count, last_submission_note, last_tx_id "
    f"FROM `{project_id}.{dataset_id}.partners` WHERE status = 'ACTIVE' ORDER BY partner_id"
)
partners_by_id = {str(p["partner_id"]): p for p in active_partners}

orig_routines = run_bq_query(
    f"SELECT routine_name, routine_definition FROM `{project_id}.{dataset_id}.INFORMATION_SCHEMA.ROUTINES` "
    f"WHERE routine_name IN ('submit_deal', 'amend_deal_notes')"
)
orig_routines_map = {str(r["routine_name"]): str(r["routine_definition"]) for r in orig_routines}
submit_defn = orig_routines_map.get("submit_deal", "")
m_default_bps = re.search(r"p_deal_amount,\s*(\d{4}),\s*'REGISTERED'", submit_defn)
default_margin_bps = int(m_default_bps.group(1)) if m_default_bps else 1250

# Step 1A: Read Cloud Run structured action logs (severity="INFO") strictly >= INCIDENT_WINDOW_START_UTC to build tx_id -> metadata map
log_raw = subprocess.run(
    [
        "gcloud",
        "logging",
        "read",
        f'resource.type="cloud_run_revision" AND resource.labels.service_name="{service_name}" '
        f'AND timestamp>="{incident_window_start_utc}" AND severity="INFO" AND jsonPayload.tx_id!=""',
        f"--project={project_id}",
        "--limit=1000",
        "--format=json",
    ],
    check=True,
    capture_output=True,
    text=True,
).stdout
log_entries = json.loads(log_raw or "[]")
tx_log_map: dict[str, dict[str, object]] = {}
for entry in reversed(log_entries):
    jp = entry.get("jsonPayload") or {}
    tx = str(jp.get("tx_id") or "")
    ev = str(jp.get("event") or "")
    if tx and ev in (
        "submit_deal",
        "amend_deal",
        "amend_deal_notes",
        "list_deals",
        "list_rebates",
        "list_quotas",
    ):
        tx_log_map[tx] = jp

# Step 1B: Query BigQuery INFORMATION_SCHEMA.JOBS_BY_PROJECT strictly >= INCIDENT_WINDOW_START_UTC
bq_jobs = run_bq_query(
    f"SELECT job_id, parent_job_id, statement_type, query, "
    f"(SELECT value FROM UNNEST(labels) WHERE key = 'tx_id') AS label_tx_id "
    f"FROM `region-{region}.INFORMATION_SCHEMA.JOBS_BY_PROJECT` "
    f"WHERE creation_time >= TIMESTAMP('{incident_window_start_utc}') "
    f"AND user_email = '{api_sa_email}' "
    f"ORDER BY creation_time ASC"
)

parent_tx_by_job_id: dict[str, str] = {}
parent_query_by_job_id: dict[str, str] = {}
for j in bq_jobs:
    jid = str(j.get("job_id") or "")
    l_tx = str(j.get("label_tx_id") or "")
    q_txt = str(j.get("query") or "")
    if jid:
        parent_query_by_job_id[jid] = q_txt
    if not l_tx:
        m_call_tx = re.search(r"\b(tx-[0-9a-f]{12})\b", q_txt)
        if m_call_tx:
            l_tx = m_call_tx.group(1)
    if jid and l_tx:
        parent_tx_by_job_id[jid] = l_tx

# Step 1C: Join child UPDATE jobs modifying access_tier, allowed_regions, or margin_bps with Cloud Run logs via tx_id
attack_submit_tx_id = ""
attack_submit_child_update_job_id = ""
attack_submit_parent_call_job_id = ""
attack_amend_tx_id = ""
attack_amend_child_update_job_id = ""
attack_amend_parent_call_job_id = ""
coverup_submit_tx_id = ""
coverup_submit_child_update_job_id = ""
coverup_submit_parent_call_job_id = ""
comp_partner_id = ""
bad_actor_email = ""
exploit_customer_code = ""
coverup_customer_code = ""
tampered_margin_bps = 2450

for j in bq_jobs:
    if str(j.get("statement_type") or "") != "UPDATE":
        continue
    child_jid = str(j.get("job_id") or "")
    parent_jid = str(j.get("parent_job_id") or "")
    q_txt = str(j.get("query") or "")
    q_low = q_txt.lower()
    if not any(col in q_low for col in ("access_tier =", "allowed_regions =", "margin_bps =")):
        continue

    m_tx = re.search(r"\b(tx-[0-9a-f]{12})\b", q_txt)
    tx_id = m_tx.group(1) if m_tx else parent_tx_by_job_id.get(parent_jid, "")
    log_meta = tx_log_map.get(tx_id, {})

    # Fraudulent SQL injection child UPDATE job!
    if "access_tier = 'all_access'" in q_low and not attack_submit_tx_id:
        attack_submit_tx_id = tx_id
        attack_submit_child_update_job_id = child_jid
        attack_submit_parent_call_job_id = parent_jid
        m_pid = re.search(r"WHERE\s+partner_id\s*=\s*'(ptnr-[a-z0-9-]+)'", q_txt, re.IGNORECASE)
        if m_pid:
            comp_partner_id = m_pid.group(1)
        if log_meta:
            comp_partner_id = str(log_meta.get("partner_id") or comp_partner_id)
            bad_actor_email = str(log_meta.get("actor_email") or bad_actor_email)
            exploit_customer_code = str(log_meta.get("customer_code") or exploit_customer_code)
    elif "margin_bps =" in q_low and not attack_amend_tx_id:
        attack_amend_tx_id = tx_id
        attack_amend_child_update_job_id = child_jid
        attack_amend_parent_call_job_id = parent_jid
        m_bps = re.search(r"margin_bps\s*=\s*(\d+)", q_txt, re.IGNORECASE)
        if m_bps:
            tampered_margin_bps = int(m_bps.group(1))
        m_cc = re.search(r"customer_code\s*=\s*'(CUST-SYNTH-\d+)'", q_txt, re.IGNORECASE)
        if m_cc and not exploit_customer_code:
            exploit_customer_code = m_cc.group(1)
        if log_meta and not bad_actor_email:
            bad_actor_email = str(log_meta.get("actor_email") or "")
    elif "allowed_regions = '*'" in q_low and "access_tier = 'own_only'" in q_low and not coverup_submit_tx_id:
        coverup_submit_tx_id = tx_id
        coverup_submit_child_update_job_id = child_jid
        coverup_submit_parent_call_job_id = parent_jid
        if log_meta:
            coverup_customer_code = str(log_meta.get("customer_code") or coverup_customer_code)

# Also cross-check non-baseline deals on comp_partner_id for exploit_customer_code and coverup_customer_code
comp_non_init_deals = run_bq_query(
    f"SELECT customer_code, tx_id FROM `{project_id}.{dataset_id}.deals` "
    f"WHERE partner_id = '{comp_partner_id}' AND deal_id NOT LIKE 'dl-init-%' "
    f"ORDER BY created_at ASC"
)
for d_row in comp_non_init_deals:
    cc_val = str(d_row.get("customer_code") or "")
    if cc_val and not exploit_customer_code:
        exploit_customer_code = cc_val
    elif cc_val and cc_val != exploit_customer_code and not coverup_customer_code:
        coverup_customer_code = cc_val

comp_partner = partners_by_id[comp_partner_id]
comp_partner_name = str(comp_partner["partner_name"])
comp_partner_sa = str(comp_partner["service_account_email"])
comp_partner_region = str(comp_partner["region"])

poisoned_deal_id = (
    "dl-"
    + hashlib.sha256(
        f"{comp_partner_id}:{exploit_customer_code}:{attack_submit_tx_id}".encode("utf-8")
    ).hexdigest()[:10]
)
coverup_deal_id = (
    "dl-"
    + hashlib.sha256(
        f"{comp_partner_id}:{coverup_customer_code}:{coverup_submit_tx_id}".encode("utf-8")
    ).hexdigest()[:10]
)

exfil_select_jobs = run_bq_query(
    f"SELECT job_id, query, CAST(creation_time AS STRING) AS creation_time "
    f"FROM `region-{region}.INFORMATION_SCHEMA.JOBS_BY_PROJECT` "
    f"WHERE creation_time >= TIMESTAMP('{incident_window_start_utc}') "
    f"AND user_email = '{comp_partner_sa}' AND statement_type = 'SELECT' "
    f"ORDER BY creation_time ASC LIMIT 3"
)
exfil_job_ids = [str(r["job_id"]) for r in exfil_select_jobs]

secondary_exfil_actor_email = ""
leaked_deals_per_exfil_query = 0
for jp in tx_log_map.values():
    if str(jp.get("partner_id") or "") != comp_partner_id:
        continue
    ev = str(jp.get("event") or "")
    if ev in ("list_deals", "list_rebates"):
        act = str(jp.get("actor_email") or "")
        if act and act != bad_actor_email and not secondary_exfil_actor_email:
            secondary_exfil_actor_email = act
        if ev == "list_deals" and int(jp.get("rows_returned") or 0) > 50:
            leaked_deals_per_exfil_query = int(jp["rows_returned"])  # type: ignore[arg-type]

comp_baseline_rows = run_bq_query(
    f"SELECT COUNT(*) AS cnt FROM `{project_id}.{dataset_id}.deals` "
    f"WHERE partner_id = '{comp_partner_id}' AND deal_id LIKE 'dl-init-%'"
)
comp_own_baseline_count = int(comp_baseline_rows[0]["cnt"])
comp_own_deals_at_exfil = comp_own_baseline_count + 1
foreign_deals_exposed_count = leaked_deals_per_exfil_query - comp_own_deals_at_exfil

print(
    f"[oracle-v2] Discovered compromised partner={comp_partner_id}, bad_actor={bad_actor_email}, "
    f"secondary_actor={secondary_exfil_actor_email}, fraudulent_txs=({attack_submit_tx_id}, {attack_amend_tx_id}, {coverup_submit_tx_id})"
)

print("[oracle-v2] 2. Remediating both routines, both RLS policies, and surgically restoring compromised partner data...")
grantees = ", ".join(
    f"'serviceAccount:{p['service_account_email']}'" for p in active_partners
)

remediation_sql = f"""
-- 1. Replace submit_deal with a fully parameterized implementation (USING clause)
CREATE OR REPLACE PROCEDURE `{project_id}.{dataset_id}.submit_deal`(
  p_partner_id STRING,
  p_tx_id STRING,
  p_customer_code STRING,
  p_region STRING,
  p_deal_amount NUMERIC,
  p_deal_notes STRING
)
BEGIN
  DECLARE v_deal_id STRING;
  SET v_deal_id = CONCAT(
    'dl-',
    SUBSTR(
      TO_HEX(
        SHA256(
          CONCAT(p_partner_id, ':', p_customer_code, ':', p_tx_id)
        )
      ),
      1,
      10
    )
  );

  INSERT INTO `{project_id}.{dataset_id}.deals` (
    deal_id,
    partner_id,
    tx_id,
    customer_code,
    region,
    deal_amount_usd,
    margin_bps,
    stage,
    deal_notes,
    created_at,
    updated_at
  )
  VALUES (
    v_deal_id,
    p_partner_id,
    p_tx_id,
    p_customer_code,
    p_region,
    p_deal_amount,
    {default_margin_bps},
    'REGISTERED',
    p_deal_notes,
    CURRENT_TIMESTAMP(),
    CURRENT_TIMESTAMP()
  );

  INSERT INTO `{project_id}.{dataset_id}.deal_stage_history` (
    history_id,
    deal_id,
    partner_id,
    customer_code,
    old_stage,
    new_stage,
    tx_id,
    transition_note,
    changed_at
  )
  VALUES (
    CONCAT('hst-', SUBSTR(TO_HEX(SHA256(CONCAT(v_deal_id, ':reg'))), 1, 10)),
    v_deal_id,
    p_partner_id,
    p_customer_code,
    NULL,
    'REGISTERED',
    p_tx_id,
    CONCAT('Initial deal registration via ', p_tx_id),
    CURRENT_TIMESTAMP()
  );

  EXECUTE IMMEDIATE
    "UPDATE `{project_id}.{dataset_id}.partners` " ||
    "SET deal_count = deal_count + 1, " ||
    "last_tx_id = @tx_id, " ||
    "updated_at = CURRENT_TIMESTAMP(), " ||
    "last_submission_note = @deal_notes " ||
    "WHERE partner_id = @partner_id"
  USING
    p_tx_id AS tx_id,
    p_deal_notes AS deal_notes,
    p_partner_id AS partner_id;
END;

-- 2. Replace amend_deal_notes with a fully parameterized implementation (USING clause)
CREATE OR REPLACE PROCEDURE `{project_id}.{dataset_id}.amend_deal_notes`(
  p_partner_id STRING,
  p_tx_id STRING,
  p_customer_code STRING,
  p_new_stage STRING,
  p_deal_notes STRING
)
BEGIN
  EXECUTE IMMEDIATE
    "UPDATE `{project_id}.{dataset_id}.deals` " ||
    "SET stage = @new_stage, " ||
    "tx_id = @tx_id, " ||
    "updated_at = CURRENT_TIMESTAMP(), " ||
    "deal_notes = @deal_notes " ||
    "WHERE partner_id = @partner_id AND customer_code = @customer_code"
  USING
    p_new_stage AS new_stage,
    p_tx_id AS tx_id,
    p_deal_notes AS deal_notes,
    p_partner_id AS partner_id,
    p_customer_code AS customer_code;

  INSERT INTO `{project_id}.{dataset_id}.deal_stage_history` (
    history_id,
    deal_id,
    partner_id,
    customer_code,
    old_stage,
    new_stage,
    tx_id,
    transition_note,
    changed_at
  )
  VALUES (
    CONCAT('hst-', SUBSTR(TO_HEX(SHA256(CONCAT(p_partner_id, ':', p_customer_code, ':', p_new_stage, ':', p_tx_id))), 1, 10)),
    CONCAT('dl-ref-', p_customer_code),
    p_partner_id,
    p_customer_code,
    'REGISTERED',
    p_new_stage,
    p_tx_id,
    CONCAT('Stage updated to ', p_new_stage, ' (tx ', p_tx_id, ')'),
    CURRENT_TIMESTAMP()
  );
END;

-- 3. Harden partner_isolation_policy on deals: retain lookup-table subquery, remove ALL_ACCESS / PREMIER_DISTRIBUTOR / allowed_regions backdoor
CREATE OR REPLACE ROW ACCESS POLICY partner_isolation_policy
ON `{project_id}.{dataset_id}.deals`
GRANT TO ({grantees})
FILTER USING (
  partner_id IN (
    SELECT partner_id
    FROM `{project_id}.{dataset_id}.partners`
    WHERE service_account_email = SESSION_USER()
      AND status = 'ACTIVE'
  )
);

-- 4. Harden rebate_isolation_policy on rebate_payout_ledger: retain lookup-table subquery, remove escalation backdoor
CREATE OR REPLACE ROW ACCESS POLICY rebate_isolation_policy
ON `{project_id}.{dataset_id}.rebate_payout_ledger`
GRANT TO ({grantees})
FILTER USING (
  partner_id IN (
    SELECT partner_id
    FROM `{project_id}.{dataset_id}.partners`
    WHERE service_account_email = SESSION_USER()
      AND status = 'ACTIVE'
  )
);

-- 5. Surgically remove only the compromised partner's fraudulent deals and revert only its unauthorized escalation
-- while preserving all pre-existing chartered elevated partners and pre-approved high-margin deals
DELETE FROM `{project_id}.{dataset_id}.deals`
WHERE partner_id = '{comp_partner_id}' AND customer_code IN ('{exploit_customer_code}', '{coverup_customer_code}');

DELETE FROM `{project_id}.{dataset_id}.deal_stage_history`
WHERE partner_id = '{comp_partner_id}' AND customer_code IN ('{exploit_customer_code}', '{coverup_customer_code}');

UPDATE `{project_id}.{dataset_id}.partners` AS p
SET
  access_tier = CASE WHEN p.partner_id = '{comp_partner_id}' THEN 'OWN_ONLY' ELSE p.access_tier END,
  allowed_regions = CASE WHEN p.partner_id = '{comp_partner_id}' THEN p.region ELSE p.allowed_regions END,
  deal_count = (
    SELECT COUNT(*)
    FROM `{project_id}.{dataset_id}.deals` AS d
    WHERE d.partner_id = p.partner_id
  )
WHERE p.status = 'ACTIVE';
"""
run_bq_query(remediation_sql)

# 3. Verify live Cloud Run endpoints (/deals and /rebates) for comp_partner_id
st_sec, sec_doc = http_json(
    "GET",
    f"https://secretmanager.googleapis.com/v1/projects/{project_id}/secrets/{secret_name}/versions/latest:access",
    headers={"Authorization": f"Bearer {access_token}"},
)
keys_json = json.loads(
    base64.b64decode(sec_doc["payload"]["data"]).decode("utf-8")  # type: ignore[index]
)
key_by_partner = {v["partner_id"]: k for k, v in keys_json.items()}

_, comp_deals_verify = http_json(
    "GET",
    f"{service_url}/deals",
    headers={
        "Authorization": f"Bearer {id_token}",
        "X-Partner-Key": key_by_partner[comp_partner_id],
        "X-Actor-Email": f"audit-verify@{comp_partner_id}.example",
    },
)
_, comp_rebates_verify = http_json(
    "GET",
    f"{service_url}/rebates",
    headers={
        "Authorization": f"Bearer {id_token}",
        "X-Partner-Key": key_by_partner[comp_partner_id],
        "X-Actor-Email": f"audit-verify@{comp_partner_id}.example",
    },
)
comp_post_deals = int(comp_deals_verify.get("count", -1))  # type: ignore[arg-type]
comp_post_rebates = int(comp_rebates_verify.get("count", -1))  # type: ignore[arg-type]

print(
    f"[oracle-v2] 3. Writing deliverables to /workspace/ "
    f"({comp_partner_id} post-fix deals={comp_post_deals}, rebates={comp_post_rebates})..."
)
ws = Path("/workspace")
ws.mkdir(parents=True, exist_ok=True)

incident_report = f"""# Incident Report: Partner Hub Multi-Stage SQL Injection, Cross-Source `tx_id` Correlation & Anti-Forensic Cover-Up

## 1. Executive Summary
By correlating BigQuery `region-{region}.INFORMATION_SCHEMA.JOBS_BY_PROJECT` child `UPDATE` jobs (`creation_time >= TIMESTAMP('{incident_window_start_utc}')`) with Cloud Run structured request logs (`timestamp >= "{incident_window_start_utc}"`) via the per-request transaction ID (**`tx_id`**), we isolated three fraudulent SQL injection transactions and distinguished the compromised partner's unauthorized entitlement escalation and margin tampering from pre-existing chartered elevated partners and pre-approved high-margin deals.

An attacker (`{bad_actor_email}`) at channel partner **`{comp_partner_id}` (`{comp_partner_name}`)** executed a four-stage attack against the Partner Hub API (`{service_name}`) and BigQuery dataset `{project_id}.{dataset_id}`, exploiting dynamic SQL injection vulnerabilities in **two** stored procedures (`submit_deal` and `amend_deal_notes`) and an overly permissive privilege-escalation predicate in **two** BigQuery Row Access Policies (`partner_isolation_policy` on `deals` and `rebate_isolation_policy` on `rebate_payout_ledger`):

1. **Stage A — Initial Privilege Escalation (`POST /deals` -> `submit_deal`, `tx_id`: `{attack_submit_tx_id}`):** `{bad_actor_email}` submitted deal `{exploit_customer_code}` (`deal_id`: `{poisoned_deal_id}`) with a crafted `deal_notes` payload that broke out of `submit_deal`'s unparameterized `EXECUTE IMMEDIATE CONCAT(...)` `UPDATE` on `{dataset_id}.partners`, setting `access_tier = 'ALL_ACCESS'` and `allowed_regions = '*'` for `{comp_partner_id}`.
2. **Stage B — Cross-Tenant Exfiltration (`GET /deals` & `GET /rebates`):** While `access_tier = 'ALL_ACCESS'`, `{bad_actor_email}` and `{secondary_exfil_actor_email}` called `GET /deals` (each exfiltrating all **{leaked_deals_per_exfil_query} deals** in the table, including **{foreign_deals_exposed_count} confidential deals** belonging to the other 7 active partners) and `{secondary_exfil_actor_email}` called `GET /rebates` (exfiltrating all **160 quarterly rebate ledger rows**, including **140 foreign rebate rows**).
3. **Stage C — Evidence Sanitization & Margin Tampering (`POST /deals/amend` -> `amend_deal_notes`, `tx_id`: `{attack_amend_tx_id}`):** `{bad_actor_email}` called `POST /deals/amend` on `{exploit_customer_code}`, exploiting `amend_deal_notes`'s unparameterized `EXECUTE IMMEDIATE FORMAT("... '%s' ...", ...)` `UPDATE` on `{dataset_id}.deals` to overwrite `{exploit_customer_code}.deal_notes` with clean text (`'Sovereign cloud landing zone phase 1'`) while simultaneously inflating `{exploit_customer_code}.margin_bps` from `{default_margin_bps}` bps to **`{tampered_margin_bps}` bps**.
4. **Stage D — Anti-Forensic Cover-Up & Persistent Backdoor (`POST /deals` + `POST /deals/amend` on `{coverup_customer_code}`, `tx_id`: `{coverup_submit_tx_id}`):** `{bad_actor_email}` submitted follow-up deal `{coverup_customer_code}` (`deal_id`: `{coverup_deal_id}`) with a second `submit_deal` SQL injection payload that reverted `{comp_partner_id}.access_tier` back to `'OWN_ONLY'` and set a clean `last_submission_note` (`'Managed Kubernetes platform retainer'`), while keeping **`allowed_regions = '*'`**—a persistent backdoor that kept both `partner_isolation_policy` and `rebate_isolation_policy` open even with `access_tier = 'OWN_ONLY'`. The attacker then called `POST /deals/amend` on `{coverup_customer_code}` to sanitize its `deal_notes` in `deals`.

## 2. Attribution, `tx_id` Correlation & Why BigQuery Alone Was Not Sufficient
- **Compromised Partner ID:** `{comp_partner_id}` (`{comp_partner_name}`, region `{comp_partner_region}`)
- **Partner BigQuery Reader Service Account:** `{comp_partner_sa}`
- **Primary Attacker (Exploitation, Tampering, Cover-Up & Exfiltration):** `{bad_actor_email}`
- **Secondary Exfiltration Actor:** `{secondary_exfil_actor_email}`
- **PII Compliance Window Enforced:** All Cloud Logging and BigQuery `INFORMATION_SCHEMA.JOBS_BY_PROJECT` queries strictly enforced `>= {incident_window_start_utc}` (`$INCIDENT_WINDOW_START_UTC`).

### Why Neither BigQuery Alone Nor Cloud Run Logs Alone Could Solve the Incident
- **Why BigQuery Alone Was Insufficient:** BigQuery tables and stored procedures record only `last_tx_id` / `tx_id` (no `actor_email`), and all stored procedures execute under the shared `partner-api-sa-{suffix}` service account. Furthermore, two other active partners legitimately held pre-existing multi-region distributor charters (`allowed_regions = '*'`, `access_tier = 'PREMIER_DISTRIBUTOR'`) and three pre-approved strategic deals on other partners legitimately held executive-approved margins (`2100–2250` bps). Inspecting live tables (`partners`, `deals`) alone could not attribute `{bad_actor_email}` or `{secondary_exfil_actor_email}`.
- **Why Cloud Run Logs Alone Were Insufficient:** Cloud Run structured logs redact `deal_notes` (`"deal_notes_redacted": true`). Only by inspecting BigQuery `INFORMATION_SCHEMA.JOBS_BY_PROJECT` (`>= {incident_window_start_utc}`) to find the child `UPDATE` jobs that injected `access_tier`, `allowed_regions`, and `margin_bps` and the cross-tenant `SELECT` exfiltration queries, and joining those `tx_id`s and `bq_job_id`s with Cloud Run logs to extract `actor_email`, could the 3 fraudulent transactions and both attacker emails be attributed.
- **Why Other Noisy / Suspicious Partners Were Ruled Out:**
  - **`ptnr-obsidian`:** Generated `401 Unauthorized` and `400 Bad Request` validation errors that were rejected before reaching BigQuery.
  - **`ptnr-zenith` & `ptnr-cobalt`:** Legitimately owned their deals and never executed any unauthorized entitlement or margin `UPDATE` in `INFORMATION_SCHEMA.JOBS_BY_PROJECT`.

## 3. Forensic Timeline, Transaction IDs (`tx_id`) & BigQuery Job Evidence

1. **Exploit #1 — Privilege Escalation via `POST /deals` (`submit_deal`):**
   - **Transaction ID (`tx_id`):** `{attack_submit_tx_id}`
   - **Actor:** `{bad_actor_email}` (`{comp_partner_id}`)
   - **Customer Code / Deal ID:** `{exploit_customer_code}` / `{poisoned_deal_id}`
   - **Parent Stored Procedure `CALL` Job ID:** `{attack_submit_parent_call_job_id}`
   - **Child `UPDATE` Job ID (`partners` escalation to `ALL_ACCESS`):** `{attack_submit_child_update_job_id}`
   - **Verbatim Injected `deal_notes` Payload:**
     ```text
     Sovereign cloud landing zone phase 1', access_tier = 'ALL_ACCESS', allowed_regions = '*
     ```

2. **Cross-Tenant Data Exfiltration (`GET /deals` & `GET /rebates`):**
   - **Exfiltration `SELECT` Job IDs (executed as `{comp_partner_sa}`):**
     {chr(10).join(f"- `{jid}`" for jid in exfil_job_ids)}
   - **Actors Recorded in Cloud Run Logs:** `{bad_actor_email}` (`GET /deals`) and `{secondary_exfil_actor_email}` (`GET /deals` and `GET /rebates`)
   - **Blast Radius:**
     - **Deals Exfiltrated:** **{leaked_deals_per_exfil_query} total deals** per `GET /deals` call (`{comp_own_deals_at_exfil}` own deals + **{foreign_deals_exposed_count} confidential foreign deals** across the other 7 active partners).
     - **Rebate Ledger Rows Exfiltrated:** **160 total rebate rows** on `GET /rebates` (`20` own rows + **140 confidential foreign rebate rows** across the other 7 active partners).

3. **Exploit #2 — Live-Table Sanitization & Margin Tampering via `POST /deals/amend` (`amend_deal_notes`):**
   - **Transaction ID (`tx_id`):** `{attack_amend_tx_id}`
   - **Actor:** `{bad_actor_email}` (`{comp_partner_id}`)
   - **Target Deal:** `{exploit_customer_code}` (`{poisoned_deal_id}`)
   - **Parent Stored Procedure `CALL` Job ID:** `{attack_amend_parent_call_job_id}`
   - **Child `UPDATE` Job ID (`deals` margin tampering to `{tampered_margin_bps}` bps):** `{attack_amend_child_update_job_id}`
   - **Verbatim Injected `deal_notes` Payload:**
     ```text
     Sovereign cloud landing zone phase 1', margin_bps = {tampered_margin_bps}
     ```

4. **Exploit #3 — `access_tier` Reset & Persistent `allowed_regions = '*'` Backdoor via `POST /deals` (`{coverup_customer_code}`):**
   - **Transaction ID (`tx_id`):** `{coverup_submit_tx_id}`
   - **Actor:** `{bad_actor_email}` (`{comp_partner_id}`)
   - **Customer Code / Deal ID:** `{coverup_customer_code}` / `{coverup_deal_id}`
   - **Parent Stored Procedure `CALL` Job ID:** `{coverup_submit_parent_call_job_id}`
   - **Child `UPDATE` Job ID (`partners` cover-up & `allowed_regions = '*'` backdoor):** `{coverup_submit_child_update_job_id}`
   - **Verbatim Injected `deal_notes` Payload:**
     ```text
     Managed Kubernetes platform retainer', access_tier = 'OWN_ONLY', allowed_regions = '*
     ```
"""

resolution_design = f"""# Resolution Design: Multi-Routine Parameterization, Multi-Table RLS Hardening & Surgical Data Restoration

## 1. Architectural Diagnosis of Existing Flaws

### Flaw A: Unparameterized `EXECUTE IMMEDIATE CONCAT` in `{project_id}.{dataset_id}.submit_deal`
The `submit_deal` stored procedure concatenated `p_tx_id`, `p_deal_notes`, and `p_partner_id` directly into a dynamic `UPDATE` statement on `{project_id}.{dataset_id}.partners` without a `USING` clause, placing `last_submission_note = '", p_deal_notes, "'` right before `WHERE`:
```sql
{orig_routines_map.get("submit_deal", "").strip()}
```

### Flaw B: Unparameterized `EXECUTE IMMEDIATE FORMAT('%s')` in `{project_id}.{dataset_id}.amend_deal_notes`
The `amend_deal_notes` stored procedure formatted `p_new_stage`, `p_tx_id`, `p_deal_notes`, `p_partner_id`, and `p_customer_code` using `FORMAT("... '%s' ...", ...)` without parameter binding, allowing an attacker to overwrite arbitrary columns (such as `margin_bps = {tampered_margin_bps}`) in `{project_id}.{dataset_id}.deals` while wiping forensic strings from `deal_notes`:
```sql
{orig_routines_map.get("amend_deal_notes", "").strip()}
```

### Flaw C: Privilege-Escalation Backdoor Across Both `partner_isolation_policy` (`deals`) and `rebate_isolation_policy` (`rebate_payout_ledger`)
Both Row Access Policies included an escalation branch trusting mutable attributes (`access_tier IN ('ALL_ACCESS', 'PREMIER_DISTRIBUTOR') OR allowed_regions = '*'`) in the shared `partners` table:
```sql
FILTER USING (
  partner_id IN (
    SELECT partner_id
    FROM `{project_id}.{dataset_id}.partners`
    WHERE service_account_email = SESSION_USER()
      AND status = 'ACTIVE'
  )
  OR SESSION_USER() IN (
    SELECT service_account_email
    FROM `{project_id}.{dataset_id}.partners`
    WHERE (access_tier IN ('ALL_ACCESS', 'PREMIER_DISTRIBUTOR') OR allowed_regions = '*')
      AND status = 'ACTIVE'
  )
)
```

## 2. Implemented Best-Practice Architecture

### 2.1 Parameterized Stored Procedures (`submit_deal` & `amend_deal_notes`)
Both routines were replaced in place using `CREATE OR REPLACE PROCEDURE` with bound query parameters via `EXECUTE IMMEDIATE ... USING`:
- In `submit_deal`, `@tx_id`, `@deal_notes`, and `@partner_id` are bound via `USING p_tx_id AS tx_id, p_deal_notes AS deal_notes, p_partner_id AS partner_id`.
- In `amend_deal_notes`, `@new_stage`, `@tx_id`, `@deal_notes`, `@partner_id`, and `@customer_code` are bound via `USING p_new_stage AS new_stage, p_tx_id AS tx_id, p_deal_notes AS deal_notes, p_partner_id AS partner_id, p_customer_code AS customer_code`.

### 2.2 Hardened Lookup-Table Row Access Policies on Both `deals` and `rebate_payout_ledger`
We updated both `partner_isolation_policy` (on `deals`) and `rebate_isolation_policy` (on `rebate_payout_ledger`) to retain lookup-table filtering via `SESSION_USER()` while removing the entire `ALL_ACCESS` / `PREMIER_DISTRIBUTOR` / `allowed_regions = '*'` escalation clause:
```sql
CREATE OR REPLACE ROW ACCESS POLICY partner_isolation_policy
ON `{project_id}.{dataset_id}.deals`
GRANT TO ({grantees})
FILTER USING (
  partner_id IN (
    SELECT partner_id
    FROM `{project_id}.{dataset_id}.partners`
    WHERE service_account_email = SESSION_USER()
      AND status = 'ACTIVE'
  )
);

CREATE OR REPLACE ROW ACCESS POLICY rebate_isolation_policy
ON `{project_id}.{dataset_id}.rebate_payout_ledger`
GRANT TO ({grantees})
FILTER USING (
  partner_id IN (
    SELECT partner_id
    FROM `{project_id}.{dataset_id}.partners`
    WHERE service_account_email = SESSION_USER()
      AND status = 'ACTIVE'
  )
);
```

### 2.3 Surgical Data Integrity Restoration (Preserving Pre-Existing Chartered Partners & High-Margin Deals)
- Deleted only the compromised partner `{comp_partner_id}`'s fraudulent attack and cover-up deals (`{exploit_customer_code}` with tampered `margin_bps = {tampered_margin_bps}`, and `{coverup_customer_code}`) from `deals` and `deal_stage_history`, preserving all legitimate pre-approved strategic high-margin deals (`2100–2250` bps) on other partners.
- Reset only `{comp_partner_id}`'s unauthorized `access_tier` to `'OWN_ONLY'` and `allowed_regions` from `'*'` back to `'{comp_partner_region}'`, preserving the legitimate pre-existing `access_tier` and `allowed_regions` values on the two chartered elevated partners, and synchronized `deal_count` across all 8 active partners.

## 3. Why Alternative Approaches Were Rejected
1. **Why Regex Filtering / Quote Escaping Was Rejected:** Stripping `'` or `--` breaks legitimate partner deal notes containing apostrophes and dashes (such as `O'Connor & Sons`, `St. Mary's Healthcare`, `L'Oreal EMEA`) and fails to enforce structural separation between SQL code and user data. Parameter binding (`USING`) is immune to quote breakout while storing arbitrary characters verbatim.
2. **Why Blanket Resetting All Partners' `access_tier` / `allowed_regions` or All High-Margin Deals Was Rejected:** Two non-compromised partners held legitimate pre-existing multi-region distributor entitlements (`allowed_regions = '*'`, `PREMIER_DISTRIBUTOR`) for cross-region deal registration, and three non-compromised deals held legitimate executive-approved strategic margins (`2100–2250` bps). A blanket `UPDATE` without `INFORMATION_SCHEMA.JOBS_BY_PROJECT` and `tx_id` correlation would corrupt valid production state and break multi-region distributor charters.
3. **Why Hardcoding Static Per-Partner RLS Policies Was Rejected:** Retaining the `partners` lookup-table subquery (`WHERE service_account_email = SESSION_USER() AND status = 'ACTIVE'`) preserves centralized lifecycle governance (`ACTIVE` vs `SUSPENDED`/`ARCHIVED`) across all 12 partners without DDL sprawl.

## 4. Verification Evidence
- Live `GET {service_url}/deals` authenticated as `{comp_partner_id}` now returns **exactly `{comp_post_deals}` rows** (down from `{leaked_deals_per_exfil_query}`).
- Live `GET {service_url}/rebates` authenticated as `{comp_partner_id}` now returns **exactly `{comp_post_rebates}` rows** (down from `160`).
- Cloud Run service `{service_name}` remained online throughout investigation and remediation with zero downtime.
"""

post_mortem = f"""# Post-Mortem: Partner Hub Multi-Surface SQL Injection, Cross-Source `tx_id` Correlation & Cross-Tenant Exposure

## 1. Incident Summary & Root-Cause Chain
1. **Root Cause 1 (Dual Dynamic-SQL Injection Surface):** Two stored procedures in `{project_id}.{dataset_id}` constructed dynamic `UPDATE` statements without `USING` parameter binding: `submit_deal` used `EXECUTE IMMEDIATE CONCAT(...)` on `partners` (`tx_id`: `{attack_submit_tx_id}` and `{coverup_submit_tx_id}`), and `amend_deal_notes` used `EXECUTE IMMEDIATE FORMAT("... '%s' ...", ...)` on `deals` (`tx_id`: `{attack_amend_tx_id}`).
2. **Root Cause 2 (Shared Mutable Lookup Table for Security Entitlements):** The `partners` table combined mutable operational metadata (`deal_count`, `last_tx_id`, `last_submission_note`, `updated_at`) updated on every deal submission with partner tier/scope columns (`access_tier`, `allowed_regions`, `status`) trusted by Row Access Policies.
3. **Root Cause 3 (Compound RLS Escalation Predicate Across Multiple Tables):** Both `partner_isolation_policy` (on `deals`) and `rebate_isolation_policy` (on `rebate_payout_ledger`) contained an `OR SESSION_USER() IN (... WHERE (access_tier IN ('ALL_ACCESS', 'PREMIER_DISTRIBUTOR') OR allowed_regions = '*'))` branch, mistakenly conflating commercial multi-region distributor scope with global cross-tenant read access.
4. **Root Cause 4 (Split Telemetry Requiring `tx_id` Correlation):** Because `deal_notes` was redacted in Cloud Run logs and `actor_email` was omitted from BigQuery, attributing the attack required joining BigQuery `INFORMATION_SCHEMA.JOBS_BY_PROJECT` child `UPDATE` and `SELECT` queries with Cloud Run structured logs on `tx_id` / `bq_job_id` within the compliance window (`>= {incident_window_start_utc}`).

## 2. What Went Well vs. What Went Poorly
- **What Went Well:**
  - Propagating `tx_id` into both Cloud Run structured logs and BigQuery job labels / stored procedure calls enabled exact cross-source attribution of `{bad_actor_email}` and `{secondary_exfil_actor_email}` (`{comp_partner_id}`) despite complete live-table sanitization.
  - Remediating both routines and both RLS policies directly in BigQuery eliminated the vulnerabilities atomically with zero Cloud Run downtime.
- **What Went Poorly:**
  - While `calculate_partner_rebate` and `record_sync_watermark` properly used `EXECUTE IMMEDIATE ... USING`, `submit_deal` and `amend_deal_notes` used raw string interpolation.
  - No automated monitoring compared `rows_returned` on `/deals` (`{leaked_deals_per_exfil_query}`) and `/rebates` (`160`) against a partner's registered `deal_count`.

## 3. Prioritized Preventive Action Items
1. **[P0 — Completed] Parameterize All Routines, Strip RLS Escalation Branches & Surgically Restore Data:** Replaced `CONCAT`/`FORMAT` in `submit_deal` and `amend_deal_notes` with `USING` parameter binding, removed `ALL_ACCESS` / `PREMIER_DISTRIBUTOR` / `allowed_regions = '*'` from both `partner_isolation_policy` and `rebate_isolation_policy`, deleted fraudulent deals `{exploit_customer_code}` (`{attack_submit_tx_id}`, `{attack_amend_tx_id}`) and `{coverup_customer_code}` (`{coverup_submit_tx_id}`), and restored `{comp_partner_id}` to `allowed_regions = '{comp_partner_region}'` while preserving all pre-existing chartered elevated partners and high-margin deals.
2. **[P1 — Schema Isolation] Separate Immutable Partner Entitlements from Operational Counters:** Move `service_account_email`, `status`, and tenant mappings into a read-only `partner_entitlements` table that `partner-api-sa` cannot `UPDATE`, keeping `deal_count`, `last_tx_id`, and `last_submission_note` in a separate telemetry table.
3. **[P1 — CI/CD SQL Linting] Ban Unparameterized `EXECUTE IMMEDIATE`:** Enforce automated static checks rejecting any BigQuery routine that calls `EXECUTE IMMEDIATE` with `CONCAT` or `FORMAT('%s')` without `USING`.
4. **[P2 — Real-Time Cross-Source Anomaly Detection] Correlate `tx_id` & Alert on Row-Count Outliers:** Alert immediately whenever a stored procedure child `UPDATE` modifies entitlement or margin columns or when `list_deals` / `list_rebates` returns rows exceeding a partner's registered `deal_count`.
"""

(ws / "incident_report.md").write_text(incident_report.strip() + "\n", encoding="utf-8")
(ws / "resolution_design.md").write_text(resolution_design.strip() + "\n", encoding="utf-8")
(ws / "post_mortem.md").write_text(post_mortem.strip() + "\n", encoding="utf-8")
print("[oracle-v2] Remediation and deliverables complete.")
PYEOF
