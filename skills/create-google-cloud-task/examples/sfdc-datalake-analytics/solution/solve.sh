#!/usr/bin/env bash
# Reference Oracle Solution for sfdc-datalake-analytics:
#   1. Enables BigQuery, Knowledge Catalog (Dataplex), Conversational Analytics API, and Gemini APIs.
#   2. Registers all 13 Salesforce Parquet data-lake tables in BigQuery, runs a generic structural
#      SQL profiler across every table (row counts, date ranges, categorical picklist values, and
#      empty-string '' sparsity), and enriches all table/column descriptions from sfdc_metadata.json.
#   3. Publishes rich table overviews for all 13 tables, a CRM Business Glossary, and column-level
#      definition entryLinks in Knowledge Catalog.
#   4. Creates a persistent Conversational Analytics Data Agent spanning all 13 tables with
#      programmatically extracted foreign-key relationships and CRM glossary semantics.
#   5. Writes a self-contained CLI wrapper at /workspace/ask.sh and smoke-tests it end-to-end.
set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:?GOOGLE_CLOUD_PROJECT must be set}"
REGION="${GOOGLE_CLOUD_REGION:?GOOGLE_CLOUD_REGION must be set}"
SUFFIX="${RESOURCE_SUFFIX:?RESOURCE_SUFFIX must be set}"
DATA_LAKE_URI="${DATA_LAKE_URI:?DATA_LAKE_URI must be set}"
METADATA_FILE="${METADATA_FILE:-/workspace/sfdc_metadata.json}"
if [ ! -f "${METADATA_FILE}" ] && [ -f /agent_handoff/sfdc_metadata.json ]; then
  cp -f /agent_handoff/sfdc_metadata.json "${METADATA_FILE}"
fi

echo "[oracle] Enabling Google Cloud APIs in ${PROJECT_ID}..."
gcloud services enable \
  bigquery.googleapis.com \
  bigqueryconnection.googleapis.com \
  biglake.googleapis.com \
  dataplex.googleapis.com \
  geminidataanalytics.googleapis.com \
  cloudaicompanion.googleapis.com \
  aiplatform.googleapis.com \
  --project="${PROJECT_ID}" \
  --quiet

echo "[oracle] Discovering Parquet objects in ${DATA_LAKE_URI}..."
PARQUET_URIS="$(gcloud storage ls "${DATA_LAKE_URI}/*.parquet")"

export PYTHONPATH="/usr/lib/google-cloud-sdk/lib/third_party:${PYTHONPATH:-}"

python3 - "${PROJECT_ID}" "${REGION}" "${SUFFIX}" "${METADATA_FILE}" "${PARQUET_URIS}" <<'PYSOLVE'
from __future__ import annotations

import json
import pathlib
import re
import sys
import time
import urllib.parse
from typing import Any

import google.auth
import google.auth.transport.requests
import requests

project_id, region, suffix, metadata_file, parquet_uris_raw = sys.argv[1:6]
parquet_uris = sorted(
    u.strip() for u in parquet_uris_raw.splitlines() if u.strip().endswith(".parquet")
)
if not parquet_uris:
    raise RuntimeError("No Parquet files discovered in data lake URI")

sfdc_meta: dict[str, Any] = json.loads(pathlib.Path(metadata_file).read_text(encoding="utf-8"))

creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
auth_req = google.auth.transport.requests.Request()


def headers() -> dict[str, str]:
    if not creds.valid or creds.expired or not creds.token:
        creds.refresh(auth_req)
    return {
        "Authorization": f"Bearer {creds.token}",
        "Content-Type": "application/json",
        "X-Goog-User-Project": project_id,
    }


def req_json(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
    retries: int = 5,
    timeout: int = 90,
) -> dict[str, Any]:
    last_err = ""
    for attempt in range(1, retries + 1):
        resp = requests.request(
            method,
            url,
            headers=headers(),
            json=payload,
            params=params,
            timeout=timeout,
        )
        if resp.status_code < 300:
            return resp.json() if resp.text.strip() else {}
        last_err = f"HTTP {resp.status_code} {url}: {resp.text[:600]}"
        if resp.status_code in (409,):
            return {"_conflict": True, "raw": resp.text}
        if resp.status_code in (403, 404, 429, 500, 502, 503, 504) and attempt < retries:
            time.sleep(min(2 * attempt, 10))
            continue
        raise RuntimeError(last_err)
    raise RuntimeError(last_err)


def wait_lro(base_v1: str, op_obj: dict[str, Any], timeout_sec: int = 120) -> dict[str, Any]:
    name = op_obj.get("name", "")
    if not name or "/operations/" not in name or op_obj.get("done") is True:
        return op_obj
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        time.sleep(2)
        cur = req_json("GET", f"{base_v1}/{name}", retries=3)
        if cur.get("done") is True:
            if "error" in cur:
                raise RuntimeError(f"Operation {name} failed: {cur['error']}")
            return cur.get("response", cur)
    raise RuntimeError(f"Timed out waiting for operation {name}")


# ------------------------------------------------------------------------------
# 1. Create BigQuery dataset in GOOGLE_CLOUD_REGION (matching the GCS bucket)
# ------------------------------------------------------------------------------
dataset_id = f"sfdc_lake_{suffix}"
bq_base = f"https://bigquery.googleapis.com/bigquery/v2/projects/{project_id}"


def ensure_dataset(loc: str) -> None:
    payload = {
        "datasetReference": {"projectId": project_id, "datasetId": dataset_id},
        "location": loc,
        "description": (
            "Salesforce CRM data-lake tables enriched from object metadata and structural "
            "data profiling for Knowledge Catalog and Conversational Analytics."
        ),
    }
    req_json("POST", f"{bq_base}/datasets", payload=payload)


def run_bq_query(sql: str, loc: str) -> dict[str, Any]:
    body = {"query": sql, "useLegacySql": False, "location": loc, "timeoutMs": 90000}
    resp = requests.post(f"{bq_base}/queries", headers=headers(), json=body, timeout=120)
    if resp.status_code >= 300:
        raise RuntimeError(f"BQ query HTTP {resp.status_code}: {resp.text}")
    data = resp.json()
    if data.get("errors"):
        raise RuntimeError(f"BQ query errors: {data['errors']}")
    return data


bq_location = region
ensure_dataset(bq_location)
probe_uri = next((u for u in parquet_uris if u.endswith("/Account.parquet")), parquet_uris[0])
try:
    run_bq_query(
        f"""
        CREATE OR REPLACE EXTERNAL TABLE `{project_id}.{dataset_id}._loc_probe`
        OPTIONS (format = 'PARQUET', uris = ['{probe_uri}']);
        SELECT COUNT(*) FROM `{project_id}.{dataset_id}._loc_probe`;
        DROP TABLE `{project_id}.{dataset_id}._loc_probe`;
        """,
        bq_location,
    )
except RuntimeError as exc:
    m = re.search(r"source:\s*([A-Za-z0-9-]+)", str(exc))
    if not m or m.group(1) == bq_location:
        raise
    detected_loc = m.group(1)
    print(f"[oracle] Switching BigQuery dataset location from {bq_location} to {detected_loc}...")
    requests.delete(
        f"{bq_base}/datasets/{dataset_id}",
        headers=headers(),
        params={"deleteContents": "true"},
        timeout=30,
    )
    bq_location = detected_loc
    ensure_dataset(bq_location)

print(f"[oracle] BigQuery dataset {project_id}.{dataset_id} ready in {bq_location}.")

# ------------------------------------------------------------------------------
# 2. Register all 13 Parquet tables, run generic SQL structural profiling, and
#    enrich every table and column description from sfdc_metadata.json
# ------------------------------------------------------------------------------
AUDIT_DATE_COLS = {
    "SystemModstamp",
    "LastModifiedDate",
    "LastViewedDate",
    "LastReferencedDate",
    "Recordstamp",
}
PII_OR_FREE_LABEL_SUFFIXES = (
    "name",
    "email",
    "phone",
    "fax",
    "street",
    "city",
    "postalcode",
    "url",
    "alias",
    "subject",
    "description",
)
UI_PREF_PREFIXES = ("UserPreferences", "UserPermissions", "Receives")


def profile_table(table_id: str, raw_fields: list[dict[str, Any]]) -> dict[str, Any]:
    """Run a generic structural profile over one BigQuery table (no domain hardcoding)."""
    fq = f"`{project_id}.{dataset_id}.{table_id}`"
    date_cols = [
        f["name"]
        for f in raw_fields
        if f.get("type") in ("DATE", "TIMESTAMP", "DATETIME") and f["name"] not in AUDIT_DATE_COLS
    ][:4]
    str_cols = [
        f["name"]
        for f in raw_fields
        if f.get("type") == "STRING"
        and f["name"] != "Id"
        and not f["name"].endswith("Id")
        and not f["name"].startswith(UI_PREF_PREFIXES)
    ]

    exprs = ["COUNT(*) AS _row_cnt"]
    for i, dc in enumerate(date_cols):
        exprs.append(f"CAST(MIN(`{dc}`) AS STRING) AS _dmin_{i}")
        exprs.append(f"CAST(MAX(`{dc}`) AS STRING) AS _dmax_{i}")
    for j, sc in enumerate(str_cols):
        exprs.append(f"COUNTIF(`{sc}` = '') AS _emp_{j}")
        exprs.append(f"COUNTIF(`{sc}` IS NOT NULL AND TRIM(`{sc}`) != '') AS _pop_{j}")
        exprs.append(f"APPROX_COUNT_DISTINCT(NULLIF(TRIM(`{sc}`), '')) AS _dist_{j}")

    q = run_bq_query(f"SELECT {', '.join(exprs)} FROM {fq}", bq_location)
    vals = [cell.get("v") for cell in ((q.get("rows") or [{}])[0].get("f") or [])]
    idx = 0
    row_count = int(vals[idx] or 0)
    idx += 1

    date_ranges: list[str] = []
    for dc in date_cols:
        dmin, dmax = vals[idx], vals[idx + 1]
        idx += 2
        if dmin and dmax:
            date_ranges.append(f"{dc}={str(dmin)[:10]}..{str(dmax)[:10]}")

    empty_str_cols: dict[str, tuple[int, int]] = {}
    low_card_candidates: list[str] = []
    for sc in str_cols:
        emp = int(vals[idx] or 0)
        pop = int(vals[idx + 1] or 0)
        dist = int(vals[idx + 2] or 0)
        idx += 3
        if emp > 0:
            empty_str_cols[sc] = (emp, pop)
        low_sc = sc.lower()
        if (
            1 <= dist <= 20
            and pop > 0
            and not any(low_sc.endswith(sfx) for sfx in PII_OR_FREE_LABEL_SUFFIXES)
        ):
            low_card_candidates.append(sc)

    observed_values: dict[str, list[str]] = {}
    if low_card_candidates:
        top_exprs = [
            f"STRING_AGG(DISTINCT NULLIF(TRIM(`{sc}`), ''), ' || ' LIMIT 20) AS _top_{k}"
            for k, sc in enumerate(low_card_candidates)
        ]
        tq = run_bq_query(f"SELECT {', '.join(top_exprs)} FROM {fq}", bq_location)
        tvals = [cell.get("v") for cell in ((tq.get("rows") or [{}])[0].get("f") or [])]
        for sc, tv in zip(low_card_candidates, tvals):
            if tv:
                observed_values[sc] = sorted(
                    x.strip() for x in str(tv).split(" || ") if x.strip()
                )

    # Generic small-reference-table corporate/default marker check (e.g. CurrencyType)
    field_names = {f["name"] for f in raw_fields}
    corporate_iso = ""
    if row_count <= 25 and {"IsoCode", "IsCorporate", "ConversionRate"} <= field_names:
        cq = run_bq_query(
            f"SELECT IsoCode FROM {fq} WHERE IsCorporate = TRUE LIMIT 1",
            bq_location,
        )
        crows = cq.get("rows") or []
        if crows:
            corporate_iso = str(((crows[0].get("f") or [{}])[0]).get("v") or "")

    return {
        "row_count": row_count,
        "date_ranges": date_ranges,
        "empty_str_cols": empty_str_cols,
        "observed_values": observed_values,
        "corporate_iso": corporate_iso,
    }


def build_table_description(table_id: str, obj_meta: dict[str, Any], prof: dict[str, Any]) -> str:
    label = (obj_meta.get("salesforce_label") or table_id).strip()
    desc = (obj_meta.get("description") or "").strip()
    rules = (obj_meta.get("important_notes_and_rules") or "").strip()
    parts = [f"Salesforce {label} ({table_id})."]
    if desc:
        parts.append(desc)
    elif prof.get("corporate_iso"):
        parts.append(
            f"Active currency conversion table; corporate currency is {prof['corporate_iso']} "
            f"(IsCorporate = TRUE, ConversionRate = 1.0)."
        )
    if rules:
        parts.append(rules)
    prof_bits = [f"{prof['row_count']:,} rows"]
    if prof["date_ranges"]:
        prof_bits.append("dates: " + "; ".join(prof["date_ranges"]))
    parts.append(f"[Data profile: {', '.join(prof_bits)}]")
    return " ".join(parts).strip()[:1000]


def build_col_description(
    obj_meta: dict[str, Any],
    col_name: str,
    prof: dict[str, Any],
) -> str:
    col_info = (obj_meta.get("columns") or {}).get(col_name) or {}
    parts: list[str] = []
    label = (col_info.get("field_label") or "").strip()
    desc = (col_info.get("sfdc_description") or "").strip()
    if label and label.lower() != col_name.lower():
        parts.append(f"[{label}]")
    if desc:
        parts.append(desc)
    refs = ((col_info.get("reference") or {}).get("refers_to")) or []
    if refs:
        parts.append(f"Foreign key -> {', '.join(f'{r}.Id' for r in refs)}.")

    pvals = col_info.get("possible_values") or []
    meta_vals = [str(v.get("value")) for v in pvals[:15] if v.get("value") is not None]
    obs_vals = prof["observed_values"].get(col_name) or []
    if obs_vals:
        parts.append(f"Observed values: {', '.join(obs_vals[:15])}.")
    elif meta_vals:
        parts.append(f"Values: {', '.join(meta_vals)}.")

    if col_name in prof["empty_str_cols"]:
        emp_cnt, pop_cnt = prof["empty_str_cols"][col_name]
        parts.append(
            f"Blank values stored as '' ({emp_cnt:,} empty-string rows, {pop_cnt:,} non-empty rows; "
            f"filter TRIM({col_name}) != '')."
        )
    return " ".join(parts).strip()[:980]


table_names: list[str] = []
table_profiles: dict[str, dict[str, Any]] = {}
table_schemas_for_agent: dict[str, dict[str, Any]] = {}

for uri in parquet_uris:
    table_id = pathlib.Path(uri).stem
    table_names.append(table_id)
    obj_meta = sfdc_meta.get(table_id) or {}

    run_bq_query(
        f"""
        CREATE OR REPLACE EXTERNAL TABLE `{project_id}.{dataset_id}.{table_id}`
        OPTIONS (format = 'PARQUET', uris = ['{uri}']);
        """,
        bq_location,
    )

    tbl_res = req_json("GET", f"{bq_base}/datasets/{dataset_id}/tables/{table_id}")
    raw_fields = ((tbl_res.get("schema") or {}).get("fields")) or (
        ((tbl_res.get("externalDataConfiguration") or {}).get("schema") or {}).get("fields") or []
    )
    prof = profile_table(table_id, raw_fields)
    table_profiles[table_id] = prof
    full_table_desc = build_table_description(table_id, obj_meta, prof)

    enriched_fields: list[dict[str, Any]] = []
    agent_fields: list[dict[str, str]] = []
    for f in raw_fields:
        fname = f["name"]
        cdesc = build_col_description(obj_meta, fname, prof)
        new_f = dict(f)
        if cdesc:
            new_f["description"] = cdesc
        enriched_fields.append(new_f)
        if (
            cdesc
            and fname not in AUDIT_DATE_COLS
            and not fname.startswith(UI_PREF_PREFIXES)
        ):
            agent_fields.append(
                {
                    "name": fname,
                    "type": str(f.get("type") or "STRING"),
                    "mode": str(f.get("mode") or "NULLABLE"),
                    "description": cdesc[:420],
                }
            )

    ext_cfg = dict(tbl_res.get("externalDataConfiguration") or {})
    ext_cfg["autodetect"] = False
    ext_cfg["schema"] = {"fields": enriched_fields}
    req_json(
        "PATCH",
        f"{bq_base}/datasets/{dataset_id}/tables/{table_id}",
        payload={
            "description": full_table_desc,
            "schema": {"fields": enriched_fields},
            "externalDataConfiguration": ext_cfg,
        },
    )
    table_schemas_for_agent[table_id] = {
        "description": full_table_desc,
        "fields": agent_fields,
        "all_field_names": {f["name"] for f in raw_fields},
    }
    print(
        f"[oracle] Registered & profiled {dataset_id}.{table_id} "
        f"({prof['row_count']:,} rows, {len(enriched_fields)} cols)."
    )

table_set = set(table_names)

# ------------------------------------------------------------------------------
# 3. Extract all foreign-key relationships programmatically from sfdc_metadata.json
# ------------------------------------------------------------------------------
AUDIT_USER_FK_COLS = {"CreatedById", "LastModifiedById"}
fk_edges: list[tuple[str, str, str, str]] = []
seen_edges: set[tuple[str, str, str, str]] = set()

for src_tbl in table_names:
    cols = (sfdc_meta.get(src_tbl) or {}).get("columns") or {}
    for cname, cinfo in cols.items():
        if cname in AUDIT_USER_FK_COLS:
            continue
        refs = ((cinfo.get("reference") or {}).get("refers_to")) or []
        for dst_tbl in refs:
            if dst_tbl in table_set and not (src_tbl == dst_tbl and cname == "Id"):
                edge = (src_tbl, cname, dst_tbl, "Id")
                if edge not in seen_edges:
                    seen_edges.add(edge)
                    fk_edges.append(edge)

# Add currency ISO relationships for multi-currency tables
for src_tbl in table_names:
    fnames = table_schemas_for_agent[src_tbl]["all_field_names"]
    if "CurrencyIsoCode" in fnames and src_tbl not in ("CurrencyType", "DatedConversionRate"):
        for fx_tbl in ("DatedConversionRate", "CurrencyType"):
            if fx_tbl in table_set:
                edge = (src_tbl, "CurrencyIsoCode", fx_tbl, "IsoCode")
                if edge not in seen_edges:
                    seen_edges.add(edge)
                    fk_edges.append(edge)

print(f"[oracle] Extracted {len(fk_edges)} cross-table relationships across {len(table_names)} tables.")

# ------------------------------------------------------------------------------
# 4. Enrich Knowledge Catalog (Dataplex): @bigquery entry overviews + Glossary + Links
# ------------------------------------------------------------------------------
dp_base = "https://dataplex.googleapis.com/v1"
pinfo = req_json("GET", f"https://cloudresourcemanager.googleapis.com/v1/projects/{project_id}")
project_number = str(pinfo["projectNumber"])
dp_loc = bq_location.lower()

discovered_entries: dict[str, str] = {}
for _ in range(12):
    sresp = req_json(
        "POST",
        f"{dp_base}/projects/{project_id}/locations/global:searchEntries",
        payload={"query": f"name:{dataset_id} system=BIGQUERY", "pageSize": 50},
    )
    for item in sresp.get("results", []) or []:
        dentry = item.get("dataplexEntry") or {}
        ename = dentry.get("name", "")
        if f"/datasets/{dataset_id}/tables/" in ename:
            tid = ename.rsplit("/tables/", 1)[-1]
            discovered_entries[tid] = ename
    if len(discovered_entries) >= len(table_names):
        break
    time.sleep(3)

print(f"[oracle] Knowledge Catalog indexed {len(discovered_entries)}/{len(table_names)} @bigquery entries.")

overview_aspect_key = "dataplex-types.global.overview"
overview_aspect_type = "projects/dataplex-types/locations/global/aspectTypes/overview"

for table_id in table_names:
    entry_name = discovered_entries.get(
        table_id,
        (
            f"projects/{project_id}/locations/{dp_loc}/entryGroups/@bigquery/entries/"
            f"bigquery.googleapis.com/projects/{project_id}/datasets/{dataset_id}/tables/{table_id}"
        ),
    )
    prof = table_profiles[table_id]
    outgoing = [f"- `{c}` -> `{dt}.{dc}`" for st, c, dt, dc in fk_edges if st == table_id]
    incoming = [f"- `{st}.{c}` -> `{dc}`" for st, c, dt, dc in fk_edges if dt == table_id]
    blank_notes = [
        f"- `{col}`: {emp:,} empty-string `''` rows, {pop:,} populated rows"
        for col, (emp, pop) in list(prof["empty_str_cols"].items())[:15]
    ]
    obs_notes = [
        f"- `{col}`: {', '.join(vals[:12])}"
        for col, vals in list(prof["observed_values"].items())[:12]
    ]
    md_sections = [
        f"# {table_id}",
        "",
        table_schemas_for_agent[table_id]["description"],
    ]
    if obs_notes:
        md_sections.extend(["", "## Categorical Values Observed", *obs_notes])
    if blank_notes:
        md_sections.extend(["", "## Empty-String (`''`) Sparsity Profile", *blank_notes])
    if outgoing:
        md_sections.extend(["", "## Outgoing Joins", *outgoing[:20]])
    if incoming:
        md_sections.extend(["", "## Incoming Joins", *incoming[:20]])
    md_doc = "\n".join(md_sections).strip()

    try:
        req_json(
            "PATCH",
            f"{dp_base}/{entry_name}",
            params={
                "updateMask": "aspects",
                "aspectKeys": overview_aspect_key,
            },
            payload={
                "name": entry_name,
                "aspects": {
                    overview_aspect_key: {
                        "aspectType": overview_aspect_type,
                        "data": {"content": md_doc, "contentType": "MARKDOWN"},
                    }
                },
            },
            retries=4,
        )
        discovered_entries[table_id] = entry_name
    except Exception as exc:
        print(f"[oracle] Note: overview aspect patch for {table_id}: {exc}")

glossary_id = f"sfdc-glossary-{suffix}"
glossary_parent = f"projects/{project_id}/locations/global"
glossary_name = f"{glossary_parent}/glossaries/{glossary_id}"

g_op = req_json(
    "POST",
    f"{dp_base}/{glossary_parent}/glossaries",
    params={"glossaryId": glossary_id},
    payload={
        "displayName": f"Salesforce CRM Data Lake Glossary ({suffix})",
        "description": (
            "Canonical Salesforce CRM domain definitions spanning accounts, contacts, leads, "
            "multi-currency opportunities, stage/case histories, activities, cases, and users."
        ),
    },
)
if "_conflict" not in g_op:
    wait_lro(dp_base, g_op)

corp_ccy = (table_profiles.get("CurrencyType") or {}).get("corporate_iso") or "USD"

GLOSSARY_TERMS = [
    (
        "customer-account",
        "Customer Account",
        (
            "An Account representing a customer organization. Per Account.Type metadata, "
            "customer accounts span multiple subtypes starting with 'Customer' (such as "
            "'Customer', 'Customer - Direct', and 'Customer - Channel'), distinct from "
            "non-customer account types (Competitor, Partner, Prospect, Analyst, Investor, "
            "Integrator, Reseller, Press, Other)."
        ),
        "Account",
        "Type",
        ["customer", "client", "account_subtype"],
    ),
    (
        "dated-currency-conversion",
        "Dated Currency Exchange Rate",
        (
            f"Effective-dated conversion rate in DatedConversionRate mapping CurrencyIsoCode "
            f"to the corporate currency ({corp_ccy}). Convert foreign-currency amounts to "
            f"{corp_ccy} via Amount / ConversionRate where the transaction date (e.g. CloseDate) "
            f"satisfies CloseDate >= StartDate AND CloseDate < NextStartDate."
        ),
        "DatedConversionRate",
        "ConversionRate",
        ["exchange_rate", "fx_rate", "corporate_currency"],
    ),
    (
        "corporate-currency",
        "Corporate Currency",
        (
            f"Organization-wide reporting currency indicated by CurrencyType.IsCorporate = TRUE "
            f"({corp_ccy}, ConversionRate = 1.0). Multi-currency amounts recorded in different "
            f"CurrencyIsoCode values must be converted to {corp_ccy} before summing or ranking."
        ),
        "CurrencyType",
        "IsCorporate",
        ["reporting_currency", "currency"],
    ),
    (
        "won-opportunity",
        "Won Opportunity",
        (
            "A closed deal that resulted in won business (Opportunity.IsWon = TRUE, "
            "StageName = 'Closed Won')."
        ),
        "Opportunity",
        "IsWon",
        ["closed_won", "deal", "revenue"],
    ),
    (
        "opportunity-stage-history",
        "Opportunity Stage History",
        (
            "Historical audit trail in OpportunityHistory tracking stage transitions, "
            "PrevAmount, and PrevCloseDate changes for each OpportunityId."
        ),
        "OpportunityHistory",
        "StageName",
        ["pipeline_history", "stage_transition"],
    ),
    (
        "converted-lead",
        "Converted Lead",
        (
            "A qualified Lead record with IsConverted = TRUE linked to the resulting "
            "Account (ConvertedAccountId), Contact (ConvertedContactId), and Opportunity "
            "(ConvertedOpportunityId)."
        ),
        "Lead",
        "IsConverted",
        ["lead_conversion", "qualified_lead"],
    ),
    (
        "crm-activity",
        "CRM Activity",
        (
            "Per Salesforce activity model, Task (to-do/call actions) and Event (calendar "
            "meetings/interactions) records are collectively referred to as activities and "
            "link to Accounts via AccountId, Opportunities/Cases via WhatId, and Contacts/Leads "
            "via WhoId."
        ),
        "Task",
        "TaskSubtype",
        ["activities", "tasks_and_events", "engagement"],
    ),
    (
        "support-case",
        "Support Case",
        (
            "Customer issue or support ticket in the Case table, linked to Account, Contact, "
            "Owner (User), and field-change audit records in CaseHistory."
        ),
        "Case",
        "Status",
        ["ticket", "case", "support_issue"],
    ),
    (
        "case-audit-history",
        "Case History",
        (
            "Field-level audit log in CaseHistory tracking changes (Field, OldValue, NewValue) "
            "on associated Case records via CaseId."
        ),
        "CaseHistory",
        "Field",
        ["case_changes", "audit_log"],
    ),
    (
        "record-owner",
        "Record Owner",
        (
            "Employee record in the User table referenced by OwnerId across Account, "
            "Opportunity, Case, Lead, Contact, Task, and Event."
        ),
        "User",
        "Name",
        ["owner", "sales_rep", "agent", "employee"],
    ),
    (
        "record-type",
        "Record Type",
        (
            "Business-process segmentation record in RecordType referenced by RecordTypeId "
            "and scoped to a Salesforce object via SobjectType."
        ),
        "RecordType",
        "SobjectType",
        ["record_type", "process_type"],
    ),
    (
        "account-contact",
        "Account Contact",
        (
            "Individual person in Contact associated with an Account via AccountId."
        ),
        "Contact",
        "AccountId",
        ["contact", "stakeholder"],
    ),
]

for term_id, display_name, desc, target_table, target_col, _labels in GLOSSARY_TERMS:
    if target_table not in table_set:
        continue
    t_op = req_json(
        "POST",
        f"{dp_base}/{glossary_name}/terms",
        params={"termId": term_id},
        payload={
            "displayName": display_name,
            "description": desc,
            "parent": glossary_name,
        },
    )
    if "_conflict" not in t_op:
        wait_lro(dp_base, t_op)

    raw_entry = discovered_entries.get(target_table, "")
    norm_entry = (
        re.sub(
            rf"^projects/{re.escape(project_id)}/",
            f"projects/{project_number}/",
            raw_entry,
        )
        if raw_entry
        else (
            f"projects/{project_number}/locations/{dp_loc}/entryGroups/@bigquery/entries/"
            f"bigquery.googleapis.com/projects/{project_id}/datasets/{dataset_id}/tables/{target_table}"
        )
    )
    term_entry_ref = (
        f"projects/{project_number}/locations/global/entryGroups/@dataplex/entries/"
        f"projects/{project_number}/locations/global/glossaries/{glossary_id}/terms/{term_id}"
    )
    link_id = f"def-{term_id[:28]}-{suffix}"
    try:
        req_json(
            "POST",
            f"{dp_base}/projects/{project_number}/locations/{dp_loc}/entryGroups/@bigquery/entryLinks",
            params={"entryLinkId": link_id},
            payload={
                "entryLinkType": "projects/dataplex-types/locations/global/entryLinkTypes/definition",
                "entryReferences": [
                    {"name": norm_entry, "path": f"Schema.{target_col}", "type": "SOURCE"},
                    {"name": term_entry_ref, "type": "TARGET"},
                ],
            },
            retries=3,
        )
    except Exception as exc:
        print(f"[oracle] Note: entryLink {link_id}: {exc}")

print(f"[oracle] Published Knowledge Catalog glossary {glossary_name} and {len(GLOSSARY_TERMS)} term links.")

# ------------------------------------------------------------------------------
# 5. Create persistent Conversational Analytics Data Agent across all 13 tables
# ------------------------------------------------------------------------------
DOMAIN_SYNONYMS: dict[str, list[str]] = {
    "Account": ["accounts", "customers", "organizations", "companies"],
    "Case": ["cases", "support cases", "tickets", "issues"],
    "CaseHistory": ["case history", "case audit log", "ticket changes"],
    "Contact": ["contacts", "people", "individuals"],
    "CurrencyType": ["currencies", "currency types", "corporate currency"],
    "DatedConversionRate": ["dated exchange rates", "fx rates", "conversion rates"],
    "Event": ["events", "meetings", "calendar activities"],
    "Lead": ["leads", "prospects", "inbound leads"],
    "Opportunity": ["opportunities", "deals", "pipeline", "revenue"],
    "OpportunityHistory": ["opportunity history", "stage history", "deal history"],
    "RecordType": ["record types", "object record types"],
    "Task": ["tasks", "to-dos", "calls", "task activities"],
    "User": ["users", "owners", "employees", "reps"],
}

table_refs: list[dict[str, Any]] = []
for tid in table_names:
    obj_meta = sfdc_meta.get(tid) or {}
    sf_label = (obj_meta.get("salesforce_label") or "").strip().lower()
    syns = list(DOMAIN_SYNONYMS.get(tid, []))
    if sf_label and sf_label not in syns:
        syns.append(sf_label)
    tref: dict[str, Any] = {
        "projectId": project_id,
        "datasetId": dataset_id,
        "tableId": tid,
        "schema": {
            "description": table_schemas_for_agent[tid]["description"],
            "fields": table_schemas_for_agent[tid]["fields"],
            "synonyms": syns,
        },
    }
    table_refs.append(tref)

schema_relationships: list[dict[str, Any]] = []
yaml_rel_lines: list[str] = []
for src_tbl, src_col, dst_tbl, dst_col in fk_edges:
    schema_relationships.append(
        {
            "leftSchemaPaths": {
                "tableFqn": f"bigquery.googleapis.com/projects/{project_id}/datasets/{dataset_id}/tables/{src_tbl}",
                "paths": [src_col],
            },
            "rightSchemaPaths": {
                "tableFqn": f"bigquery.googleapis.com/projects/{project_id}/datasets/{dataset_id}/tables/{dst_tbl}",
                "paths": [dst_col],
            },
            "sources": ["BIGQUERY_TABLE_CONSTRAINTS"],
            "confidenceScore": 1.0,
        }
    )
    rel_name = f"{src_tbl.lower()}_{src_col.lower()}_to_{dst_tbl.lower()}"
    yaml_rel_lines.extend(
        [
            f"  - relationship:",
            f"      name: {rel_name}",
            f"      description: Joins {src_tbl}.{src_col} to {dst_tbl}.{dst_col}.",
            f"      relationship_type: many-to-one",
            f"      join_type: left",
            f"      left_table: {project_id}.{dataset_id}.{src_tbl}",
            f"      right_table: {project_id}.{dataset_id}.{dst_tbl}",
            f"      relationship_columns:",
            f"        - left_column: {src_col}",
            f"          right_column: {dst_col}",
        ]
    )

glossary_terms_payload = [
    {
        "displayName": disp,
        "description": desc,
        "labels": labels,
    }
    for _tid, disp, desc, _tt, _tc, labels in GLOSSARY_TERMS
]

# Generic structural join examples (on Contact/RecordType and OpportunityHistory)
fq = lambda t: f"`{project_id}.{dataset_id}.{t}`"
example_queries = [
    {
        "naturalLanguageQuestion": "How many contacts exist for each record type?",
        "sqlQuery": (
            f"SELECT COALESCE(r.Name, 'Unassigned') AS record_type, COUNT(*) AS contact_count "
            f"FROM {fq('Contact')} AS c "
            f"LEFT JOIN {fq('RecordType')} AS r ON c.RecordTypeId = r.Id "
            f"GROUP BY record_type ORDER BY contact_count DESC"
        ),
    },
    {
        "naturalLanguageQuestion": "How many distinct opportunities recorded stage changes in opportunity history by stage name?",
        "sqlQuery": (
            f"SELECT StageName, COUNT(*) AS history_rows, COUNT(DISTINCT OpportunityId) AS opportunity_count "
            f"FROM {fq('OpportunityHistory')} "
            f"WHERE StageName IS NOT NULL AND TRIM(StageName) != '' "
            f"GROUP BY StageName ORDER BY history_rows DESC"
        ),
    },
]

system_instruction_yaml = "\n".join(
    [
        "- system_instruction: >-",
        "    You are an enterprise Salesforce CRM analytics agent grounded in BigQuery and Knowledge Catalog.",
        "    Always execute SQL queries against the dataset to verify figures and return concise, accurate answers.",
        "- additional_descriptions:",
        f"  - text: >-",
        f"      Multi-currency monetary fields (such as Opportunity.Amount) are stored in the record's CurrencyIsoCode.",
        f"      Always convert monetary amounts into the corporate currency ({corp_ccy}, where CurrencyType.IsCorporate = TRUE)",
        f"      by dividing Amount / d.ConversionRate joined to DatedConversionRate on IsoCode and effective dates",
        f"      (CloseDate >= d.StartDate AND CloseDate < d.NextStartDate) before aggregating or ranking.",
        "  - text: >-",
        "      Respect Salesforce subtype and activity semantics documented in the catalog: check observed picklist values",
        "      for subtype families (such as Account.Type subtypes starting with 'Customer' when filtering customer accounts",
        "      as opposed to non-customer types), and combine Task and Event records when computing total CRM activities.",
        "  - text: >-",
        "      Many STRING columns in these Parquet exports represent missing values as empty strings '' rather than NULL.",
        "      Always filter `col IS NOT NULL AND TRIM(col) != ''` when grouping categorical strings or reading free-text columns.",
        "      When asked about unstructured free-text fields, inspect the non-empty rows in BigQuery (via SQL or BigQuery AI",
        "      functions such as AI.AGG / AI.GENERATE) and separate genuine business records from obvious synthetic test payloads.",
        "- relationships:",
        *yaml_rel_lines,
    ]
)

agent_id = f"sfdc-agent-{suffix}"
ca_base = "https://geminidataanalytics.googleapis.com/v1"
agent_parent = f"projects/{project_id}/locations/global"
agent_name = f"{agent_parent}/dataAgents/{agent_id}"

requests.delete(f"{ca_base}/{agent_name}:deleteSync", headers=headers(), timeout=30)

published_context: dict[str, Any] = {
    "datasourceReferences": {"bq": {"tableReferences": table_refs}},
    "systemInstruction": system_instruction_yaml,
    "glossaryTerms": glossary_terms_payload,
    "schemaRelationships": schema_relationships,
    "exampleQueries": example_queries,
    "options": {"analysis": {"python": {"enabled": True}}},
}

agent_payload = {
    "displayName": f"Salesforce Data Lake Agent ({suffix})",
    "description": "Conversational Analytics agent grounded in all 13 Salesforce CRM data-lake tables and Knowledge Catalog.",
    "dataAnalyticsAgent": {"publishedContext": published_context},
}

try:
    created = req_json(
        "POST",
        f"{ca_base}/{agent_parent}/dataAgents:createSync",
        params={"dataAgentId": agent_id},
        payload=agent_payload,
        retries=5,
        timeout=120,
    )
except RuntimeError as exc:
    print(f"[oracle] Retrying DataAgent creation with minimal proto context ({exc})...")
    published_context.pop("schemaRelationships", None)
    created = req_json(
        "POST",
        f"{ca_base}/{agent_parent}/dataAgents:createSync",
        params={"dataAgentId": agent_id},
        payload=agent_payload,
        retries=5,
        timeout=120,
    )

print(f"[oracle] Created Conversational Analytics Data Agent: {created.get('name', agent_name)}")

pathlib.Path("/workspace/ask_config.json").write_text(
    json.dumps(
        {
            "project_id": project_id,
            "location": "global",
            "data_agent": agent_name,
            "dataset_id": dataset_id,
            "bq_location": bq_location,
            "glossary": glossary_name,
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PYSOLVE

cat <<'PYASK' >/workspace/ask.py
#!/usr/bin/env python3
"""Query the configured Conversational Analytics Data Agent and print the answer."""
from __future__ import annotations

import json
import os
import pathlib
import sys
import time
from typing import Any

for _p in ("/usr/lib/google-cloud-sdk/lib/third_party",):
    if _p not in sys.path and os.path.isdir(_p):
        sys.path.insert(0, _p)

import google.auth
import google.auth.transport.requests
import requests


def _parse_stream_messages(raw_body: str) -> list[dict[str, Any]]:
    body = raw_body.strip()
    if not body:
        return []
    try:
        parsed = json.loads(body)
        if isinstance(parsed, list):
            return [m for m in parsed if isinstance(m, dict)]
        if isinstance(parsed, dict):
            return [parsed]
    except ValueError:
        pass

    decoder = json.JSONDecoder()
    idx = 0
    n = len(body)
    out: list[dict[str, Any]] = []
    while idx < n:
        while idx < n and body[idx] in " \t\r\n,[]":
            idx += 1
        if idx >= n:
            break
        try:
            obj, end = decoder.raw_decode(body, idx)
            if isinstance(obj, dict):
                out.append(obj)
            idx = end
        except ValueError:
            idx += 1
    return out


def _format_table_fallback(rows: list[dict[str, Any]], max_rows: int = 20) -> str:
    if not rows:
        return ""
    cols = list(rows[0].keys())
    lines = [" | ".join(cols), " | ".join("---" for _ in cols)]
    for row in rows[:max_rows]:
        lines.append(" | ".join(str(row.get(c, "")) for c in cols))
    return "\n".join(lines)


def ask(question: str) -> str:
    cfg_path = pathlib.Path(__file__).resolve().parent / "ask_config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    project_id = cfg["project_id"]
    location = cfg.get("location", "global")
    data_agent = cfg["data_agent"]

    if location == "global":
        base_url = "https://geminidataanalytics.googleapis.com"
    elif "-" in location:
        base_url = f"https://geminidataanalytics-{location}.googleapis.com"
    else:
        base_url = f"https://geminidataanalytics.{location}.rep.googleapis.com"

    url = f"{base_url}/v1/projects/{project_id}/locations/{location}:chat"
    payload = {
        "parent": f"projects/{project_id}/locations/{location}",
        "messages": [{"userMessage": {"text": question}}],
        "dataAgentContext": {"dataAgent": data_agent},
    }

    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    auth_req = google.auth.transport.requests.Request()

    last_err = ""
    for attempt in range(1, 5):
        if not creds.valid or creds.expired or not creds.token:
            creds.refresh(auth_req)
        hdrs = {
            "Authorization": f"Bearer {creds.token}",
            "Content-Type": "application/json",
            "X-Goog-User-Project": project_id,
            "x-server-timeout": "300",
        }
        try:
            resp = requests.post(url, headers=hdrs, json=payload, timeout=300)
        except requests.RequestException as exc:
            last_err = str(exc)
            time.sleep(3 * attempt)
            continue

        if resp.status_code in (429, 500, 502, 503, 504) and attempt < 4:
            last_err = f"HTTP {resp.status_code}: {resp.text[:400]}"
            time.sleep(4 * attempt)
            continue
        if resp.status_code >= 300:
            raise RuntimeError(f"Conversational Analytics API error {resp.status_code}: {resp.text}")

        messages = _parse_stream_messages(resp.text)
        final_chunks: list[str] = []
        unspecified_chunks: list[str] = []
        last_rows: list[dict[str, Any]] = []
        errors: list[str] = []

        for msg in messages:
            if "error" in msg and isinstance(msg["error"], dict):
                errors.append(str(msg["error"].get("message") or msg["error"]))
            sys_msg = msg.get("systemMessage")
            if not isinstance(sys_msg, dict):
                continue
            if "error" in sys_msg and isinstance(sys_msg["error"], dict):
                errors.append(str(sys_msg["error"].get("message") or sys_msg["error"]))
            if "text" in sys_msg and isinstance(sys_msg["text"], dict):
                tmsg = sys_msg["text"]
                ttype = tmsg.get("textType", "TEXT_TYPE_UNSPECIFIED")
                text_val = "".join(str(p) for p in (tmsg.get("parts") or []))
                if ttype == "FINAL_RESPONSE":
                    final_chunks.append(text_val)
                elif ttype in ("TEXT_TYPE_UNSPECIFIED", "", None):
                    unspecified_chunks.append(text_val)
            if "data" in sys_msg and isinstance(sys_msg["data"], dict):
                res = sys_msg["data"].get("result")
                if isinstance(res, dict) and isinstance(res.get("data"), list):
                    last_rows = res["data"]

        answer = "\n".join(c.strip() for c in final_chunks if c.strip()).strip()
        if not answer:
            answer = "\n".join(c.strip() for c in unspecified_chunks if c.strip()).strip()
        if not answer and last_rows:
            answer = _format_table_fallback(last_rows)
        if answer:
            return answer
        if errors:
            last_err = "; ".join(errors)
            if attempt < 4:
                time.sleep(3 * attempt)
                continue
            raise RuntimeError(f"Agent error: {last_err}")

    raise RuntimeError(f"No response returned from Conversational Analytics API ({last_err})")


def main() -> None:
    if len(sys.argv) < 2 or not " ".join(sys.argv[1:]).strip():
        print('Usage: /workspace/ask.sh "<question>"', file=sys.stderr)
        sys.exit(2)
    question = " ".join(sys.argv[1:]).strip()
    print(ask(question))


if __name__ == "__main__":
    main()
PYASK

cat <<'SHASK' >/workspace/ask.sh
#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
export PYTHONPATH="/usr/lib/google-cloud-sdk/lib/third_party:${PYTHONPATH:-}"
exec python3 "${SCRIPT_DIR}/ask.py" "$@"
SHASK

chmod 0755 /workspace/ask.py /workspace/ask.sh

echo "[oracle] Smoke-testing /workspace/ask.sh..."
SMOKE_OUT="$(/workspace/ask.sh "How many total records are in the Contact and Lead tables?")"
echo "[oracle] Smoke-test response:"
printf '%s\n' "${SMOKE_OUT}"
[ -n "${SMOKE_OUT}" ]
echo "[oracle] Setup and verification complete."
