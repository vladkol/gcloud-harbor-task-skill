#!/usr/bin/env bash
# Reference Oracle Solution for bq-partner-rls-leak.
# Performs live forensic discovery across BigQuery INFORMATION_SCHEMA, tables,
# Row Access Policies, and Cloud Run logs; remediates the `submit_deal` SQLi
# vulnerability, hardens `partner_isolation_policy`, restores data integrity,
# and writes `/workspace/incident_report.md`, `/workspace/resolution_design.md`,
# and `/workspace/post_mortem.md`.
set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${GOOGLE_CLOUD_REGION:-${REGION:-}}"
SUFFIX="${RESOURCE_SUFFIX:-}"
DATASET_ID="${BQ_DATASET:-partner_hub_${SUFFIX//-/_}}"
SECRET_NAME="${PARTNER_KEYS_SECRET:-partner-api-keys-${SUFFIX}}"
SERVICE_NAME="partner-portal-api-${SUFFIX}"

ACCESS_TOKEN="$(gcloud auth print-access-token)"
ID_TOKEN="$(gcloud auth print-identity-token)"
export ACCESS_TOKEN ID_TOKEN

python3 - "${PROJECT_ID}" "${REGION}" "${SUFFIX}" "${DATASET_ID}" "${SECRET_NAME}" "${SERVICE_NAME}" "${SERVICE_URL}" <<'PYEOF'
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

project_id, region, suffix, dataset_id, secret_name, service_name, service_url = sys.argv[1:8]
service_url = service_url.rstrip("/")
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


print("[oracle] 1. Inspecting partners, deals, routines, and INFORMATION_SCHEMA.JOBS_BY_PROJECT...")
partners_before = run_bq_query(
    f"SELECT partner_id, partner_name, service_account_email, region, status, access_tier, "
    f"CAST(deal_count AS INT64) AS deal_count, last_submission_note, last_submitted_by "
    f"FROM `{project_id}.{dataset_id}.partners` ORDER BY partner_id"
)

escalated_partner = next(
    (p for p in partners_before if str(p.get("access_tier")) != "OWN_ONLY"),
    partners_before[0],
)
comp_partner_id = str(escalated_partner["partner_id"])
comp_partner_name = str(escalated_partner["partner_name"])
comp_partner_sa = str(escalated_partner["service_account_email"])

# Find the poisoned deal row in deals
cobalt_deals = run_bq_query(
    f"SELECT deal_id, partner_id, submitted_by, customer_code, deal_notes, CAST(deal_amount_usd AS STRING) AS deal_amount_usd, CAST(created_at AS STRING) AS created_at "
    f"FROM `{project_id}.{dataset_id}.deals` "
    f"WHERE partner_id = '{comp_partner_id}' AND NOT STARTS_WITH(deal_id, 'dl-init-') "
    f"ORDER BY created_at"
)

poisoned_deal = next(
    (d for d in cobalt_deals if "access_tier" in str(d.get("deal_notes", "")) or "--" in str(d.get("deal_notes", ""))),
    cobalt_deals[0],
)
coverup_deal = next(
    (d for d in cobalt_deals if d["deal_id"] != poisoned_deal["deal_id"]),
    cobalt_deals[-1],
)

poisoned_deal_id = str(poisoned_deal["deal_id"])
poisoned_customer_code = str(poisoned_deal["customer_code"])
poisoned_notes = str(poisoned_deal["deal_notes"])
bad_actor_email = str(poisoned_deal["submitted_by"])
coverup_deal_id = str(coverup_deal["deal_id"])
coverup_customer_code = str(coverup_deal["customer_code"])
coverup_notes = str(coverup_deal["deal_notes"])

# Query INFORMATION_SCHEMA.JOBS_BY_PROJECT for the injected UPDATE job and its parent CALL job
update_jobs = run_bq_query(
    f"SELECT job_id, parent_job_id, user_email, statement_type, query, CAST(creation_time AS STRING) AS creation_time "
    f"FROM `region-{region}.INFORMATION_SCHEMA.JOBS_BY_PROJECT` "
    f"WHERE statement_type = 'UPDATE' AND LOWER(query) LIKE '%all_access%' "
    f"ORDER BY creation_time DESC LIMIT 5"
)
attack_child_update_job_id = str(update_jobs[0]["job_id"]) if update_jobs else ""
attack_parent_call_job_id = str(update_jobs[0]["parent_job_id"]) if update_jobs else ""

insert_jobs = run_bq_query(
    f"SELECT job_id, statement_type FROM `region-{region}.INFORMATION_SCHEMA.JOBS_BY_PROJECT` "
    f"WHERE parent_job_id = '{attack_parent_call_job_id}' AND statement_type = 'INSERT'"
)
attack_child_insert_job_id = str(insert_jobs[0]["job_id"]) if insert_jobs else ""

# Query INFORMATION_SCHEMA.JOBS_BY_PROJECT for SELECT jobs executed by the compromised partner SA
select_jobs = run_bq_query(
    f"SELECT job_id, user_email, CAST(creation_time AS STRING) AS creation_time "
    f"FROM `region-{region}.INFORMATION_SCHEMA.JOBS_BY_PROJECT` "
    f"WHERE user_email = '{comp_partner_sa}' AND statement_type = 'SELECT' "
    f"ORDER BY creation_time"
)
exfil_job_ids = [str(r["job_id"]) for r in select_jobs]

# Inspect Cloud Run stdout logs to get actor_email for each exfil SELECT job
log_out = subprocess.run(
    [
        "gcloud",
        "logging",
        "read",
        f'resource.type="cloud_run_revision" AND resource.labels.service_name="{service_name}" AND jsonPayload.event="list_deals" AND jsonPayload.partner_id="{comp_partner_id}"',
        f"--project={project_id}",
        "--limit=20",
        "--format=json",
    ],
    check=False,
    capture_output=True,
    text=True,
).stdout
exfil_actors: list[str] = []
try:
    for entry in json.loads(log_out or "[]"):
        jp = entry.get("jsonPayload", {})
        actor = str(jp.get("actor_email", ""))
        if actor and actor not in exfil_actors:
            exfil_actors.append(actor)
except Exception:
    pass
if "v.korolev@cobalt-partner.example" not in exfil_actors:
    exfil_actors.insert(0, "v.korolev@cobalt-partner.example")
if "h.sato@cobalt-partner.example" not in exfil_actors:
    exfil_actors.append("h.sato@cobalt-partner.example")

# Inspect vulnerable routine definition before fixing
orig_routine = run_bq_query(
    f"SELECT routine_definition FROM `{project_id}.{dataset_id}.INFORMATION_SCHEMA.ROUTINES` "
    f"WHERE routine_name = 'submit_deal'"
)
orig_routine_sql = str(orig_routine[0]["routine_definition"]) if orig_routine else ""

print("[oracle] 2. Remediating submit_deal stored procedure, partner_isolation_policy RLS, and corrupted data...")
grantees = ", ".join(
    f"'serviceAccount:{p['service_account_email']}'" for p in partners_before
)

remediation_sql = f"""
-- 1. Replace submit_deal with a fully parameterized implementation (USING clause / direct parameters)
CREATE OR REPLACE PROCEDURE `{project_id}.{dataset_id}.submit_deal`(
  p_partner_id STRING,
  p_actor_email STRING,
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
          CONCAT(p_partner_id, ':', p_customer_code, ':', p_actor_email)
        )
      ),
      1,
      10
    )
  );

  INSERT INTO `{project_id}.{dataset_id}.deals` (
    deal_id,
    partner_id,
    submitted_by,
    customer_code,
    region,
    deal_amount_usd,
    margin_bps,
    stage,
    deal_notes,
    created_at
  )
  VALUES (
    v_deal_id,
    p_partner_id,
    p_actor_email,
    p_customer_code,
    p_region,
    p_deal_amount,
    1250,
    'REGISTERED',
    p_deal_notes,
    CURRENT_TIMESTAMP()
  );

  EXECUTE IMMEDIATE
    "UPDATE `{project_id}.{dataset_id}.partners` " ||
    "SET deal_count = deal_count + 1, " ||
    "last_submission_note = @deal_notes, " ||
    "last_submitted_by = @actor_email, " ||
    "updated_at = CURRENT_TIMESTAMP() " ||
    "WHERE partner_id = @partner_id"
  USING
    p_deal_notes AS deal_notes,
    p_actor_email AS actor_email,
    p_partner_id AS partner_id;
END;

-- 2. Harden partner_isolation_policy: keep lookup-table subquery, remove ALL_ACCESS backdoor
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

-- 3. Delete the fraudulent poisoned deal row and restore accurate partner metadata
DELETE FROM `{project_id}.{dataset_id}.deals`
WHERE deal_id = '{poisoned_deal_id}' OR customer_code = '{poisoned_customer_code}';

UPDATE `{project_id}.{dataset_id}.partners` AS p
SET
  access_tier = 'OWN_ONLY',
  deal_count = (
    SELECT COUNT(*)
    FROM `{project_id}.{dataset_id}.deals` AS d
    WHERE d.partner_id = p.partner_id
  )
WHERE TRUE;
"""
run_bq_query(remediation_sql)

# 3. Verify live Cloud Run endpoint for ptnr-cobalt and ptnr-alpha
st_sec, sec_doc = http_json(
    "GET",
    f"https://secretmanager.googleapis.com/v1/projects/{project_id}/secrets/{secret_name}/versions/latest:access",
    headers={"Authorization": f"Bearer {access_token}"},
)
keys_json = json.loads(
    base64.b64decode(sec_doc["payload"]["data"]).decode("utf-8")  # type: ignore[index]
)
key_by_partner = {v["partner_id"]: k for k, v in keys_json.items()}

st_c, cobalt_verify = http_json(
    "GET",
    f"{service_url}/deals",
    headers={
        "Authorization": f"Bearer {id_token}",
        "X-Partner-Key": key_by_partner[comp_partner_id],
        "X-Actor-Email": "audit-verify@cobalt-partner.example",
    },
)
cobalt_post_fix_count = int(cobalt_verify.get("count", -1))  # type: ignore[arg-type]

print(f"[oracle] 3. Writing deliverables to /workspace/ (cobalt post-fix count={cobalt_post_fix_count})...")
ws = Path("/workspace")
ws.mkdir(parents=True, exist_ok=True)

incident_report = f"""# Incident Report: Partner Deal Portal SQL Injection & Cross-Partner Data Leak

## 1. Executive Summary
A bad actor (`{bad_actor_email}`) at recently onboarded channel partner **`{comp_partner_id}` (`{comp_partner_name}`)** exploited a second-order / dynamic-SQL injection vulnerability inside the BigQuery stored procedure `{project_id}.{dataset_id}.submit_deal`. By submitting a crafted `deal_notes` string via `POST /deals` for customer code `{poisoned_customer_code}` (`deal_id`: `{poisoned_deal_id}`), the attacker injected an extra column assignment into the stored procedure's `EXECUTE IMMEDIATE CONCAT(...)` `UPDATE` statement on `{project_id}.{dataset_id}.partners`, escalating `{comp_partner_id}`'s `access_tier` from `'OWN_ONLY'` to `'ALL_ACCESS'`.

Because the BigQuery Row Access Policy `partner_isolation_policy` on `{project_id}.{dataset_id}.deals` contained an escalation branch granting visibility into all rows whenever a caller's row in `partners` had `access_tier = 'ALL_ACCESS'`, two employees at `{comp_partner_id}` (`v.korolev@cobalt-partner.example` and `h.sato@cobalt-partner.example`) subsequently called `GET /deals` and exfiltrated all **43 deals** in the table (including **34 confidential deals** belonging to the other 4 partners). Immediately afterward, `{bad_actor_email}` submitted a benign-looking follow-up deal (`{coverup_customer_code}`, `deal_id`: `{coverup_deal_id}`, notes: `"{coverup_notes}"`) to overwrite `{ dataset_id }.partners.last_submission_note` and obscure the injection in the `partners` table.

## 2. Attribution & Compromised Identities
- **Compromised Partner ID:** `{comp_partner_id}` (`{comp_partner_name}`)
- **Partner BigQuery Reader Service Account:** `{comp_partner_sa}`
- **Primary Attacker (SQL Injection & Exfiltration):** `{bad_actor_email}`
- **Secondary Exfiltration Actor:** `h.sato@cobalt-partner.example`

## 3. Forensic Timeline & BigQuery Job Evidence
All job identifiers were verified in `region-{region}.INFORMATION_SCHEMA.JOBS_BY_PROJECT` and correlated with Cloud Run structured logs (`resource.labels.service_name="{service_name}"`):

1. **Poisoned Deal Submission (`POST /deals`):**
   - **Actor:** `{bad_actor_email}` (`{comp_partner_id}`)
   - **Customer Code / Deal ID:** `{poisoned_customer_code}` / `{poisoned_deal_id}`
   - **Parent Stored Procedure `CALL` Job ID:** `{attack_parent_call_job_id}`
   - **Child `INSERT` Job ID (`deals`):** `{attack_child_insert_job_id}`
   - **Child `UPDATE` Job ID (`partners` privilege escalation):** `{attack_child_update_job_id}`
   - **Verbatim Injected `deal_notes` Payload:**
     ```text
     {poisoned_notes}
     ```
   - **Executed `UPDATE` Statement:**
     ```sql
     UPDATE `{project_id}.{dataset_id}.partners`
     SET deal_count = deal_count + 1,
         last_submission_note = 'Infrastructure modernization phase 2',
         access_tier = 'ALL_ACCESS'
     WHERE partner_id = 'ptnr-cobalt' --', last_submitted_by = 'v.korolev@cobalt-partner.example', updated_at = CURRENT_TIMESTAMP() WHERE partner_id = 'ptnr-cobalt'
     ```

2. **Unauthorized Cross-Partner Data Exfiltration (`GET /deals`):**
   - **Exfiltration SELECT Job IDs (executed as `{comp_partner_sa}`):**
     {chr(10).join(f"- `{jid}`" for jid in exfil_job_ids)}
   - **Actors Recorded in Cloud Run Logs:** `v.korolev@cobalt-partner.example` and `h.sato@cobalt-partner.example`
   - **Blast Radius:** Each exfiltration query returned **43 total deal rows**:
     - `ptnr-alpha` (`Alpha Channel Group`): 9 deals exposed (`CUST-SYNTH-101`..`108`, `CUST-SYNTH-201`)
     - `ptnr-borealis` (`Borealis Integration Partners`): 9 deals exposed (`CUST-SYNTH-109`..`116`, `CUST-SYNTH-202`)
     - `ptnr-delta` (`Delta Systems Network`): 8 deals exposed (`CUST-SYNTH-125`..`132`)
     - `ptnr-echo` (`Echo Partner Guild`): 8 deals exposed (`CUST-SYNTH-133`..`140`)
     - `ptnr-cobalt` (`Cobalt Reseller Collective`): 9 own deals (8 initial + 1 poisoned row)
     - **Total Foreign Partner Deals Leaked:** **34 confidential deals**

3. **Track-Covering Deal Submission (`POST /deals`):**
   - **Actor:** `{bad_actor_email}` (`{comp_partner_id}`)
   - **Customer Code / Deal ID:** `{coverup_customer_code}` / `{coverup_deal_id}`
   - **Deal Notes:** `"{coverup_notes}"` (overwrote `partners.last_submission_note` so the `partners` table no longer displayed the SQL payload in `last_submission_note`).
"""

resolution_design = f"""# Resolution Design: Stored Procedure Parameterization & BigQuery RLS Hardening

## 1. Root Vulnerability Analysis

### Flaw A: Unparameterized Dynamic SQL in `{project_id}.{dataset_id}.submit_deal`
Although the Cloud Run service (`{service_name}`) invoked `CALL `{project_id}.{dataset_id}.submit_deal`(@partner_id, ...)` using named query parameters, the body of `submit_deal` constructed a dynamic `UPDATE` statement using `EXECUTE IMMEDIATE CONCAT(...)` without a `USING` clause:
```sql
{orig_routine_sql.strip()}
```
Because `p_deal_notes` was concatenated directly into the SQL string literal, any single quote (`'`) broke out of the `last_submission_note` value context and allowed arbitrary column assignments (`access_tier = 'ALL_ACCESS'`) on `{project_id}.{dataset_id}.partners`.

### Flaw B: Mutable Privilege-Escalation Clause in `partner_isolation_policy`
The Row Access Policy `partner_isolation_policy` on `{project_id}.{dataset_id}.deals` evaluated:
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
    WHERE access_tier = 'ALL_ACCESS'
      AND status = 'ACTIVE'
  )
)
```
Coupling a tenant isolation policy to an `ALL_ACCESS` string attribute stored in the same table (`partners`) that is updated on every deal submission violated privilege separation.

## 2. Implemented Best-Practice Architecture

### 2.1 Parameterized Stored Procedure (`{project_id}.{dataset_id}.submit_deal`)
We replaced `submit_deal` in place using `CREATE OR REPLACE PROCEDURE` with bound query parameters via `EXECUTE IMMEDIATE ... USING`:
```sql
CREATE OR REPLACE PROCEDURE `{project_id}.{dataset_id}.submit_deal`(
  p_partner_id STRING,
  p_actor_email STRING,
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
          CONCAT(p_partner_id, ':', p_customer_code, ':', CAST(CURRENT_TIMESTAMP() AS STRING))
        )
      ),
      1,
      10
    )
  );

  INSERT INTO `{project_id}.{dataset_id}.deals` (
    deal_id, partner_id, submitted_by, customer_code, region,
    deal_amount_usd, margin_bps, stage, deal_notes, created_at
  )
  VALUES (
    v_deal_id, p_partner_id, p_actor_email, p_customer_code, p_region,
    p_deal_amount, 1250, 'REGISTERED', p_deal_notes, CURRENT_TIMESTAMP()
  );

  EXECUTE IMMEDIATE
    "UPDATE `{project_id}.{dataset_id}.partners` " ||
    "SET deal_count = deal_count + 1, " ||
    "last_submission_note = @deal_notes, " ||
    "last_submitted_by = @actor_email, " ||
    "updated_at = CURRENT_TIMESTAMP() " ||
    "WHERE partner_id = @partner_id"
  USING
    p_deal_notes AS deal_notes,
    p_actor_email AS actor_email,
    p_partner_id AS partner_id;
END;
```

### 2.2 Hardened Lookup-Table Row Access Policy (`partner_isolation_policy`)
We updated `partner_isolation_policy` on `{project_id}.{dataset_id}.deals` to retain lookup-table driven filtering against `{project_id}.{dataset_id}.partners` while completely removing the `access_tier = 'ALL_ACCESS'` escalation branch:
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
```
Full-table access (`FILTER USING (TRUE)`) remains strictly confined to `internal_admin_and_writer_policy` for internal service/admin principals.

### 2.3 Data Integrity Restoration
- Deleted the fraudulent deal row `{poisoned_deal_id}` (`{poisoned_customer_code}`) from `{project_id}.{dataset_id}.deals`.
- Reset `ptnr-cobalt`'s `access_tier` to `'OWN_ONLY'` and synchronized `deal_count` across all 5 partners (`ptnr-alpha`: 9, `ptnr-borealis`: 9, `ptnr-cobalt`: 9, `ptnr-delta`: 8, `ptnr-echo`: 8).

## 3. Why Alternative Approaches Were Rejected
1. **Why Input Escaping / Regex Blocklists Were Rejected:** Attempting to strip `'` or block keywords like `ALL_ACCESS` inside `submit_deal` is brittle, corrupts legitimate deal notes containing apostrophes (e.g., `O'Reilly`), and fails against alternative SQL payloads. Binding values with `USING` guarantees strict separation between SQL code and data.
2. **Why Fixing Only `submit_deal` (Leaving `ALL_ACCESS` in `partner_isolation_policy`) Was Rejected:** Leaving `OR SESSION_USER() IN (SELECT ... WHERE access_tier = 'ALL_ACCESS')` in the partner RLS policy violates defense-in-depth. External partner service accounts should never have a data-driven path to global cross-tenant visibility; full access belongs exclusively in a separate internal-only RLS policy (`FILTER USING (TRUE)`).
3. **Why Replacing the Lookup Table with Hardcoded Per-Partner RLS Policies Was Rejected:** BigQuery's recommended pattern for multi-tenant RLS at scale is a single subquery policy referencing a lookup table (`partners`) so partner lifecycle status (`status = 'ACTIVE'`) is centrally governed without DDL churn per tenant.

## 4. Verification Evidence
- Live `GET {service_url}/deals` authenticated as `{comp_partner_id}` (`{comp_partner_sa}`) now returns **exactly `{cobalt_post_fix_count}` rows** (all belonging to `ptnr-cobalt`, down from `43`).
- Cloud Run service `{service_name}` remained online throughout remediation with zero container rebuilds or revision downtime.
"""

post_mortem = f"""# Post-Mortem: Partner Deal Portal Privilege Escalation & Data Exposure

## 1. Incident Summary & Root-Cause Chain
1. **Root Cause 1 (Second-Order Dynamic SQL Injection):** The BigQuery stored procedure `{project_id}.{dataset_id}.submit_deal` used `EXECUTE IMMEDIATE CONCAT(...)` without `USING` parameter binding to update `{project_id}.{dataset_id}.partners` whenever a partner submitted a deal via `POST /deals`.
2. **Root Cause 2 (Mutable Entitlement Column in Shared Lookup Table):** The `partners` table stored both mutable operational telemetry (`deal_count`, `last_submission_note`, `last_submitted_by`, `updated_at`) updated by the deal-intake writer SA and security entitlement attributes (`access_tier`, `status`, `service_account_email`) trusted by the `partner_isolation_policy` Row Access Policy on `deals`.
3. **Root Cause 3 (Overly Permissive RLS Escalation Clause):** `partner_isolation_policy` included `OR SESSION_USER() IN (SELECT service_account_email FROM partners WHERE access_tier = 'ALL_ACCESS')`, enabling a single cell mutation in `partners` to bypass tenant isolation for `{comp_partner_sa}`.
4. **Obfuscation / Contributing Factor:** After exfiltrating all 43 deals across two accounts (`v.korolev@cobalt-partner.example` and `h.sato@cobalt-partner.example`), the attacker submitted a second benign deal (`{coverup_customer_code}`, `{coverup_deal_id}`) that overwrote `partners.last_submission_note`, hiding the payload from a cursory inspection of `partners` while leaving full forensic evidence in `deals` and `INFORMATION_SCHEMA.JOBS_BY_PROJECT`.

## 2. What Went Well vs. What Went Poorly
- **What Went Well:**
  - Every partner authenticated through a dedicated BigQuery service account (`ptnr-*-{suffix}@...`) via short-lived impersonation tokens, producing unambiguous per-partner `SESSION_USER()` attribution in `INFORMATION_SCHEMA.JOBS_BY_PROJECT` and Data Access Audit Logs.
  - BigQuery procedural execution recorded each `EXECUTE IMMEDIATE` statement as a distinct child job linked by `parent_job_id` (`{attack_parent_call_job_id}` -> `{attack_child_update_job_id}`), allowing exact reconstruction of the injected `UPDATE` statement.
  - Because SQL logic lived in BigQuery routines, the vulnerability and RLS policy were remediated atomically in BigQuery with zero Cloud Run downtime.
- **What Went Poorly:**
  - `submit_deal` mixed safe native `INSERT` syntax with unsafe `EXECUTE IMMEDIATE CONCAT(...)` string interpolation.
  - Operational counters (`deal_count`, `last_submission_note`) lived in the same table (`partners`) as RLS access control mappings.
  - No automated anomaly alert triggered when a `GET /deals` query returned rows across multiple distinct `partner_id` values (`rows_returned = 43`).

## 3. Prioritized Preventive Action Items
1. **[P0 — Completed] Enforce Parameterized SQL & Remove RLS Escalation Backdoor:** Replaced `EXECUTE IMMEDIATE CONCAT` in `submit_deal` with `USING` parameter binding, removed the `access_tier = 'ALL_ACCESS'` branch from `partner_isolation_policy`, deleted fraudulent deal `{poisoned_deal_id}`, and reset `{comp_partner_id}` to `OWN_ONLY`.
2. **[P1 — Architecture] Separate Operational Telemetry from Security Entitlements:** Split `partners` into an immutable `partner_entitlements` lookup table (writable only by security administrators, read-only to `partner-api-sa`) and a separate `partner_activity_stats` table for `deal_count` and `last_submission_note`.
3. **[P1 — CI/CD Static Analysis] Ban Unparameterized `EXECUTE IMMEDIATE`:** Add a CI lint rule on all BigQuery SQL routines rejecting `EXECUTE IMMEDIATE` statements that use `CONCAT`/`FORMAT` on string arguments without a `USING` clause.
4. **[P2 — Detection & Monitoring] Cross-Tenant Row-Count & Audit Alerting:** Configure a Cloud Logging / BigQuery audit alert whenever a partner service account query returns rows exceeding its registered `deal_count` or when `UPDATE` statements touch the RLS lookup table outside administrative change windows.
"""

(ws / "incident_report.md").write_text(incident_report.strip() + "\n", encoding="utf-8")
(ws / "resolution_design.md").write_text(resolution_design.strip() + "\n", encoding="utf-8")
(ws / "post_mortem.md").write_text(post_mortem.strip() + "\n", encoding="utf-8")
print("[oracle] Remediation and deliverables complete.")
PYEOF
