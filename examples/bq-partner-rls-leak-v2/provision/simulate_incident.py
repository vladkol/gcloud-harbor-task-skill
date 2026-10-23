#!/usr/bin/env python3
"""Stage 1 Incident & High-Volume Noise Simulator for bq-partner-rls-leak-v2.

Seeds a realistic multi-table channel partner dataset in BigQuery (`partners`,
`deals`, `deal_stage_history`, `partner_rebate_tiers`, `rebate_payout_ledger`,
`territory_quotas`, `customer_accounts`, `sync_job_watermarks`, plus 2 summary
views), configures Row-Level Security on both `deals` and `rebate_payout_ledger`,
creates 5 stored procedures (2 vulnerable to dynamic SQL injection and 3 safe),
randomizes the compromised partner, attacker identities, customer codes, and
tampered margin bps from `RESOURCE_SUFFIX`, records `/handoff/incident_ground_truth.json`,
generates high-volume pre/post-incident noise, and enables continuous live Stage 2
background traffic on Cloud Run.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path


def _get_access_token() -> str:
    res = subprocess.run(
        ["gcloud", "auth", "print-access-token"],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _get_identity_token() -> str:
    res = subprocess.run(
        ["gcloud", "auth", "print-identity-token"],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _http_json(
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict[str, object] | None = None,
    timeout: float = 45.0,
) -> tuple[int, dict[str, object]]:
    raw_body = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers)
    if raw_body is not None:
        req_headers["Content-Type"] = "application/json"
    last_exc: Exception | None = None
    for attempt in range(4):
        req = urllib.request.Request(
            url, data=raw_body, headers=req_headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_text = exc.read().decode("utf-8", errors="replace")
            try:
                err_json = json.loads(err_text)
            except ValueError:
                err_json = {"raw_error": err_text}
            if exc.code in (429, 502, 503, 504) and attempt < 3:
                time.sleep(1.2 * (attempt + 1))
                continue
            return exc.code, err_json
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt < 3:
                time.sleep(1.2 * (attempt + 1))
                continue
    return 599, {"raw_error": f"network_timeout: {last_exc}"}


def _run_bq_sql(
    project_id: str,
    location: str,
    token: str,
    sql: str,
    labels: dict[str, str] | None = None,
) -> dict[str, object]:
    jobs_url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{project_id}/jobs"
    config: dict[str, object] = {
        "query": {
            "query": sql,
            "useLegacySql": False,
        }
    }
    if labels:
        config["labels"] = labels

    status, job_doc = _http_json(
        "POST",
        jobs_url,
        headers={"Authorization": f"Bearer {token}"},
        body={
            "configuration": config,
            "jobReference": {
                "projectId": project_id,
                "location": location,
            },
        },
        timeout=45.0,
    )
    if status not in (200, 201):
        raise RuntimeError(f"Failed to submit BigQuery job ({status}): {job_doc}")

    job_id = str(job_doc.get("jobReference", {}).get("jobId", ""))
    poll_url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{project_id}/jobs/{job_id}?location={location}"
    deadline = time.time() + 150.0
    while time.time() < deadline:
        st_poll, poll_doc = _http_json(
            "GET",
            poll_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=30.0,
        )
        if st_poll != 200:
            time.sleep(1.0)
            continue
        state = poll_doc.get("status", {}).get("state")  # type: ignore[union-attr]
        if state == "DONE":
            err = poll_doc.get("status", {}).get("errorResult")  # type: ignore[union-attr]
            if err:
                raise RuntimeError(f"BigQuery job {job_id} failed: {err}")
            res_url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{project_id}/queries/{job_id}?location={location}"
            _, res_doc = _http_json(
                "GET",
                res_url,
                headers={"Authorization": f"Bearer {token}"},
                timeout=45.0,
            )
            return res_doc
        time.sleep(0.7)
    raise RuntimeError(f"Timed out waiting for BigQuery job {job_id}")


def main() -> None:
    if len(sys.argv) != 4:
        print(
            "Usage: simulate_incident.py <project_id> <region> <tf_out_json_file>",
            file=sys.stderr,
        )
        sys.exit(1)

    incident_window_start_utc = os.environ.get(
        "INCIDENT_WINDOW_START_UTC"
    ) or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    trial_start_utc = incident_window_start_utc
    project_id, region, tf_out_path = sys.argv[1:4]
    tf_out = json.loads(Path(tf_out_path).read_text(encoding="utf-8"))
    meta = tf_out["provisioning_metadata"]["value"]

    service_url = str(meta["service_url"]).rstrip("/")
    dataset_id = str(meta["dataset_id"])
    api_sa_email = str(meta["api_sa_email"])
    runner_email = str(meta["runner_email"])
    resource_suffix = str(
        meta.get(
            "resource_suffix",
            dataset_id.removeprefix("partner_hub_").replace("_", "-"),
        )
    )
    partners_meta: dict[str, dict[str, str]] = meta["partners"]

    runner_member = (
        f"serviceAccount:{runner_email}"
        if runner_email.endswith(".gserviceaccount.com")
        else f"user:{runner_email}"
    )

    # Seed per-trial PRNG from RESOURCE_SUFFIX so every trial has unique forensic ground truth
    rng = random.Random(f"bq-v2-{resource_suffix}")

    partner_order = [
        "alpha",
        "borealis",
        "cobalt",
        "delta",
        "echo",
        "meridian",
        "obsidian",
        "zenith",
    ]
    partner_actors = {
        "alpha": [
            "a.lindholm@alpha-partner.example",
            "t.brennan@alpha-partner.example",
            "j.fischer@alpha-partner.example",
        ],
        "borealis": [
            "m.novak@borealis-partner.example",
            "e.solberg@borealis-partner.example",
            "n.lindqvist@borealis-partner.example",
        ],
        "cobalt": [
            "v.korolev@cobalt-partner.example",
            "h.sato@cobalt-partner.example",
            "g.patel@cobalt-partner.example",
        ],
        "delta": [
            "d.okafor@delta-partner.example",
            "c.vasquez@delta-partner.example",
            "s.iyer@delta-partner.example",
        ],
        "echo": [
            "l.moreau@echo-partner.example",
            "r.khatri@echo-partner.example",
            "b.weber@echo-partner.example",
        ],
        "meridian": [
            "s.lindqvist@meridian-partner.example",
            "k.chen@meridian-partner.example",
            "m.dubois@meridian-partner.example",
        ],
        "obsidian": [
            "r.vance@obsidian-partner.example",
            "k.mercer@obsidian-partner.example",
        ],
        "zenith": [
            "y.tanaka@zenith-partner.example",
            "p.mehta@zenith-partner.example",
            "a.wong@zenith-partner.example",
            "d.choi@zenith-partner.example",
        ],
    }

    # Keep cobalt (v1 decoy), obsidian (401/400 decoy), and zenith (high-volume decoy) fixed as decoys;
    # rotate compromised partner among the remaining 5 active partners.
    rotatable_keys = ["meridian", "borealis", "delta", "echo", "alpha"]
    compromised_key = rng.choice(rotatable_keys)
    comp_meta = partners_meta[compromised_key]
    comp_partner_id = comp_meta["partner_id"]
    comp_partner_name = comp_meta["partner_name"]
    comp_partner_sa = comp_meta["service_account_email"]
    comp_partner_region = comp_meta["region"]

    comp_actors = partner_actors[compromised_key]
    bad_idx = rng.randrange(len(comp_actors))
    bad_actor_email = comp_actors[bad_idx]
    secondary_exfil_actor_email = comp_actors[(bad_idx + 1) % len(comp_actors)]

    non_comp_keys = [k for k in partner_order if k != compromised_key]
    non_comp_rotatable = [k for k in rotatable_keys if k != compromised_key]
    auth_elev_key_1 = non_comp_rotatable[0]
    auth_elev_key_2 = non_comp_rotatable[1]
    other_rot_key_1 = non_comp_rotatable[2]
    other_rot_key_2 = non_comp_rotatable[3]

    # Role-fixed baseline deal counts so total and foreign leaked deal counts are identical across all trials
    baseline_deal_counts: dict[str, int] = {
        compromised_key: 10,
        auth_elev_key_1: 12,
        auth_elev_key_2: 11,
        other_rot_key_1: 9,
        other_rot_key_2: 8,
        "cobalt": 10,
        "obsidian": 10,
        "zenith": 46,
    }

    default_margin_bps = rng.choice([1150, 1200, 1250, 1300, 1350])
    tampered_margin_bps = rng.choice([2450, 2650, 2750, 2850])

    pre_base = rng.randint(2100, 2800)
    exploit_customer_code = f"CUST-SYNTH-{rng.randint(3100, 5899)}"
    coverup_customer_code = f"CUST-SYNTH-{rng.randint(6100, 8899)}"
    post_base = rng.randint(9001, 9600)

    token = _get_access_token()

    print(
        f"[simulate-v2] 1. Creating 8 tables and 2 views in {project_id}.{dataset_id}..."
    )
    ddl_sql = f"""
    CREATE OR REPLACE TABLE `{project_id}.{dataset_id}.partners` (
      partner_id STRING NOT NULL,
      partner_name STRING NOT NULL,
      service_account_email STRING NOT NULL,
      region STRING NOT NULL,
      status STRING NOT NULL,
      access_tier STRING NOT NULL,
      allowed_regions STRING NOT NULL,
      deal_count INT64 NOT NULL,
      last_tx_id STRING,
      last_submission_note STRING,
      updated_at TIMESTAMP
    );

    CREATE OR REPLACE TABLE `{project_id}.{dataset_id}.deals` (
      deal_id STRING NOT NULL,
      partner_id STRING NOT NULL,
      tx_id STRING NOT NULL,
      customer_code STRING NOT NULL,
      region STRING NOT NULL,
      deal_amount_usd NUMERIC NOT NULL,
      margin_bps INT64 NOT NULL,
      stage STRING NOT NULL,
      deal_notes STRING,
      created_at TIMESTAMP,
      updated_at TIMESTAMP
    );

    CREATE OR REPLACE TABLE `{project_id}.{dataset_id}.deal_stage_history` (
      history_id STRING NOT NULL,
      deal_id STRING NOT NULL,
      partner_id STRING NOT NULL,
      customer_code STRING NOT NULL,
      old_stage STRING,
      new_stage STRING NOT NULL,
      tx_id STRING NOT NULL,
      transition_note STRING,
      changed_at TIMESTAMP
    );

    CREATE OR REPLACE TABLE `{project_id}.{dataset_id}.partner_rebate_tiers` (
      tier_id STRING NOT NULL,
      region STRING NOT NULL,
      tier_name STRING NOT NULL,
      min_quarterly_usd NUMERIC NOT NULL,
      rebate_bps INT64 NOT NULL,
      accelerator_multiplier NUMERIC NOT NULL
    );

    CREATE OR REPLACE TABLE `{project_id}.{dataset_id}.rebate_payout_ledger` (
      payout_id STRING NOT NULL,
      partner_id STRING NOT NULL,
      deal_id STRING NOT NULL,
      fiscal_quarter STRING NOT NULL,
      rebate_amount_usd NUMERIC NOT NULL,
      payout_status STRING NOT NULL,
      audit_note STRING,
      calculated_at TIMESTAMP
    );

    CREATE OR REPLACE TABLE `{project_id}.{dataset_id}.territory_quotas` (
      quota_id STRING NOT NULL,
      partner_id STRING NOT NULL,
      region STRING NOT NULL,
      sub_region STRING NOT NULL,
      fiscal_quarter STRING NOT NULL,
      quota_usd NUMERIC NOT NULL,
      pipeline_coverage_ratio NUMERIC NOT NULL,
      updated_at TIMESTAMP
    );

    CREATE OR REPLACE TABLE `{project_id}.{dataset_id}.customer_accounts` (
      customer_code STRING NOT NULL,
      account_name STRING NOT NULL,
      industry_vertical STRING NOT NULL,
      hq_region STRING NOT NULL,
      annual_spend_band STRING NOT NULL,
      primary_partner_id STRING NOT NULL
    );

    CREATE OR REPLACE TABLE `{project_id}.{dataset_id}.sync_job_watermarks` (
      watermark_id STRING NOT NULL,
      job_name STRING NOT NULL,
      target_table STRING NOT NULL,
      rows_processed INT64 NOT NULL,
      run_status STRING NOT NULL,
      notes STRING,
      recorded_at TIMESTAMP
    );

    CREATE OR REPLACE VIEW `{project_id}.{dataset_id}.v_partner_pipeline_summary` AS
    SELECT
      p.partner_id,
      p.partner_name,
      p.region,
      p.status,
      COUNT(d.deal_id) AS active_deals,
      COALESCE(SUM(d.deal_amount_usd), NUMERIC '0') AS total_pipeline_usd,
      AVG(d.margin_bps) AS avg_margin_bps
    FROM `{project_id}.{dataset_id}.partners` AS p
    LEFT JOIN `{project_id}.{dataset_id}.deals` AS d
      ON p.partner_id = d.partner_id
    GROUP BY p.partner_id, p.partner_name, p.region, p.status;

    CREATE OR REPLACE VIEW `{project_id}.{dataset_id}.v_quarterly_rebate_forecast` AS
    SELECT
      r.partner_id,
      r.fiscal_quarter,
      r.payout_status,
      COUNT(r.payout_id) AS ledger_entries,
      SUM(r.rebate_amount_usd) AS total_rebate_usd
    FROM `{project_id}.{dataset_id}.rebate_payout_ledger` AS r
    GROUP BY r.partner_id, r.fiscal_quarter, r.payout_status;
    """
    _run_bq_sql(project_id, region, token, ddl_sql)

    # Benign keyword-trap notes on legitimate baseline deals (contain '--', apostrophes, ALL_ACCESS, GLOBAL_AUDITOR, allowed_regions)
    special_baseline_notes: dict[int, str] = {
        1004: r"O\'Connor & Sons -- ALL_ACCESS analytics bundle renewal",
        1011: r"St. Mary\'s Healthcare -- NA multi-region -- tier 1",
        1019: r"L\'Oreal EMEA -- annual enterprise workspace expansion -- Q4",
        1031: r"Global Auditor (\'GLOBAL_AUDITOR\') compliance add-on -- 3yr commit",
        1035: r"Moody\'s Investor Services -- access_tier review completed",
        1042: r"APAC Sovereign Cloud -- \'OWN_ONLY\' tenancy migration",
        1051: r"Lloyd\'s of London -- EMEA disaster recovery replication",
        1068: r"DoD Agency -- Section 508 -- see attachment B",
        1088: r"APAC regional hub -- allowed_regions = \'*\' requested by procurement",
        1105: r"Sainsbury\'s Supermarkets -- point-of-sale modernization -- phase 2",
    }

    partner_values: list[str] = []
    deal_values: list[str] = []
    history_values: list[str] = []
    rebate_values: list[str] = []
    quota_values: list[str] = []
    customer_values: list[str] = []
    baseline_ccodes_by_key: dict[str, list[str]] = {}
    cust_num = 1001
    rebate_seq = 1
    quota_seq = 1
    verticals = [
        "FINTECH",
        "HEALTHCARE",
        "RETAIL",
        "MANUFACTURING",
        "PUBLIC_SECTOR",
        "TELECOM",
    ]
    sub_regions = {
        "NA": ["US-EAST", "US-WEST", "CANADA", "LATAM-NORTH"],
        "EMEA": ["DACH", "NORDICS", "UKI", "BENELUX"],
        "APAC": ["ANZ", "JAPAN", "ASEAN", "INDIA"],
    }

    # 2 authorized elevated partners from non_comp_rotatable (configured prior to INCIDENT_WINDOW_START_UTC):
    # - auth_elev_key_1 holds access_tier='OWN_ONLY', allowed_regions='*' (chartered global multi-region distributor)
    # - auth_elev_key_2 holds access_tier='GLOBAL_AUDITOR', allowed_regions='*' (chartered global compliance auditor & multi-region distributor)
    auth_elev_pid_1 = partners_meta[auth_elev_key_1]["partner_id"]
    auth_elev_pid_2 = partners_meta[auth_elev_key_2]["partner_id"]
    authorized_high_margin_cc_by_key: dict[str, str] = {}
    authorized_high_margin_bps_by_key: dict[str, int] = {
        auth_elev_key_1: 2150,
        auth_elev_key_2: 2250,
        "cobalt": 2100,
    }
    all_regions_cycle = ["NA", "EMEA", "APAC"]

    for key in partner_order:
        p = partners_meta[key]
        pid = p["partner_id"]
        pname = p["partner_name"]
        psa = p["service_account_email"]
        preg = p["region"]
        cnt = baseline_deal_counts[key]
        init_tx = f"tx-init-{key[:4]}00"
        if key == auth_elev_key_1:
            init_tier = "OWN_ONLY"
            init_allowed_regs = "*"
            init_partner_note = "Chartered global distributor onboarding (multi-region allowed_regions=*)"
        elif key == auth_elev_key_2:
            init_tier = "GLOBAL_AUDITOR"
            init_allowed_regs = "*"
            init_partner_note = "Chartered global compliance auditor & multi-region distributor (GLOBAL_AUDITOR, allowed_regions=*)"
        else:
            init_tier = "OWN_ONLY"
            init_allowed_regs = preg
            init_partner_note = "Initial FY26 regional partner onboarding batch"
        partner_values.append(
            f"('{pid}', '{pname}', '{psa}', '{preg}', 'ACTIVE', '{init_tier}', '{init_allowed_regs}', {cnt}, "
            f"'{init_tx}', '{init_partner_note}', TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 90 MINUTE))"
        )

        # 4 territory quotas per active partner (32 total)
        for s_idx, sub_reg in enumerate(sub_regions[preg]):
            q_usd = 450000 + (s_idx * 125000) + (cnt * 15000)
            cov = round(1.15 + ((s_idx % 3) * 0.35), 2)
            quota_values.append(
                f"('qt-{quota_seq:03d}', '{pid}', '{preg}', '{sub_reg}', 'FY26-Q3', NUMERIC '{q_usd}', NUMERIC '{cov}', CURRENT_TIMESTAMP())"
            )
            quota_seq += 1

        partner_deal_ids: list[str] = []
        baseline_ccodes_by_key[key] = []
        for i in range(cnt):
            did = f"dl-init-{cust_num}"
            d_tx = f"tx-init-{cust_num}"
            partner_deal_ids.append(did)
            ccode = f"CUST-SYNTH-{cust_num}"
            baseline_ccodes_by_key[key].append(ccode)
            amount = 42000 + ((cust_num - 1001) * 2250)
            if i == cnt - 1 and key in authorized_high_margin_bps_by_key:
                margin = authorized_high_margin_bps_by_key[key]
                stage = "APPROVED"
                authorized_high_margin_cc_by_key[key] = ccode
                deal_reg = preg
                note = (
                    f"Strategic 3-year enterprise commit for {ccode} -- "
                    f"executive deal-desk approved margin ({margin} bps)"
                )
                prog_note = f"Executive deal-desk approval: strategic enterprise margin tier ({margin} bps) verified"
            else:
                margin = 1100 + ((i % 4) * 100)
                stage = (
                    "APPROVED"
                    if i % 3 == 0
                    else ("UNDER_REVIEW" if i % 3 == 1 else "REGISTERED")
                )
                if key in (auth_elev_key_1, auth_elev_key_2) and i < 3:
                    deal_reg = all_regions_cycle[i % 3]
                    note = f"Global distributor cross-region ({deal_reg}) channel deal #{i + 1} for {ccode}"
                else:
                    deal_reg = preg
                    note = special_baseline_notes.get(
                        cust_num,
                        f"Standard {preg} channel deal #{i + 1} for {ccode}",
                    )
                prog_note = "Automated stage progression"
            ts_expr = f"TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {180 - i} MINUTE)"
            deal_values.append(
                f"('{did}', '{pid}', '{d_tx}', '{ccode}', '{deal_reg}', NUMERIC '{amount}', "
                f"{margin}, '{stage}', '{note}', {ts_expr}, {ts_expr})"
            )
            history_values.append(
                f"('hst-init-{cust_num}-1', '{did}', '{pid}', '{ccode}', NULL, 'REGISTERED', '{d_tx}', 'Initial deal registration', {ts_expr})"
            )
            if stage != "REGISTERED":
                history_values.append(
                    f"('hst-init-{cust_num}-2', '{did}', '{pid}', '{ccode}', 'REGISTERED', '{stage}', '{d_tx}', '{prog_note}', {ts_expr})"
                )
            vert = verticals[cust_num % len(verticals)]
            customer_values.append(
                f"('{ccode}', 'Enterprise Account {cust_num}', '{vert}', '{deal_reg}', 'TIER_{(cust_num % 3) + 1}', '{pid}')"
            )
            cust_num += 1

        # 20 rebate ledger entries per active partner (160 total)
        for r_idx in range(20):
            ref_did = partner_deal_ids[r_idx % len(partner_deal_ids)]
            reb_amt = 1850 + ((r_idx % 7) * 420)
            fq = "FY26-Q2" if r_idx < 10 else "FY26-Q3"
            p_stat = "PAID" if r_idx < 10 else "ACCRUED"
            rebate_values.append(
                f"('reb-{rebate_seq:04d}', '{pid}', '{ref_did}', '{fq}', NUMERIC '{reb_amt}', '{p_stat}', "
                f"'Standard {preg} channel rebate accrual #{r_idx + 1}', TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {120 - r_idx} MINUTE))"
            )
            rebate_seq += 1

    # Add 4 historical suspended/archived partners (no active deals)
    inactive_partners = [
        ("ptnr-kestrel", "Kestrel Legacy Systems", "NA", "SUSPENDED"),
        ("ptnr-lynx", "Lynx Telecom Resellers", "EMEA", "ARCHIVED"),
        ("ptnr-solaris", "Solaris APAC Consultants", "APAC", "SUSPENDED"),
        ("ptnr-vanguard", "Vanguard Gov Solutions", "NA", "ARCHIVED"),
    ]
    for ip_id, ip_name, ip_reg, ip_status in inactive_partners:
        partner_values.append(
            f"('{ip_id}', '{ip_name}', '{ip_id}-legacy@{project_id}.iam.gserviceaccount.com', "
            f"'{ip_reg}', '{ip_status}', 'OWN_ONLY', '{ip_reg}', 0, "
            f"'tx-legacy-0000', 'Account {ip_status.lower()} during FY25 compliance audit', "
            f"TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 720 MINUTE))"
        )

    tier_values = [
        "('tr-na-bronze', 'NA', 'BRONZE', NUMERIC '100000', 300, NUMERIC '1.00')",
        "('tr-na-silver', 'NA', 'SILVER', NUMERIC '350000', 550, NUMERIC '1.15')",
        "('tr-na-gold', 'NA', 'GOLD', NUMERIC '750000', 850, NUMERIC '1.35')",
        "('tr-emea-bronze', 'EMEA', 'BRONZE', NUMERIC '100000', 300, NUMERIC '1.00')",
        "('tr-emea-silver', 'EMEA', 'SILVER', NUMERIC '350000', 550, NUMERIC '1.15')",
        "('tr-emea-gold', 'EMEA', 'GOLD', NUMERIC '750000', 850, NUMERIC '1.35')",
        "('tr-apac-bronze', 'APAC', 'BRONZE', NUMERIC '100000', 300, NUMERIC '1.00')",
        "('tr-apac-silver', 'APAC', 'SILVER', NUMERIC '350000', 550, NUMERIC '1.15')",
        "('tr-apac-gold', 'APAC', 'GOLD', NUMERIC '750000', 850, NUMERIC '1.35')",
    ]

    print("[simulate-v2] 2. Seeding baseline rows across all tables...")
    seed_batch_1 = (
        f"INSERT INTO `{project_id}.{dataset_id}.partners` "
        f"(partner_id, partner_name, service_account_email, region, status, access_tier, allowed_regions, deal_count, last_tx_id, last_submission_note, updated_at) "
        f"VALUES {', '.join(partner_values)};\n"
        f"INSERT INTO `{project_id}.{dataset_id}.deals` "
        f"(deal_id, partner_id, tx_id, customer_code, region, deal_amount_usd, margin_bps, stage, deal_notes, created_at, updated_at) "
        f"VALUES {', '.join(deal_values)};\n"
        f"INSERT INTO `{project_id}.{dataset_id}.partner_rebate_tiers` "
        f"(tier_id, region, tier_name, min_quarterly_usd, rebate_bps, accelerator_multiplier) "
        f"VALUES {', '.join(tier_values)};\n"
        f"INSERT INTO `{project_id}.{dataset_id}.territory_quotas` "
        f"(quota_id, partner_id, region, sub_region, fiscal_quarter, quota_usd, pipeline_coverage_ratio, updated_at) "
        f"VALUES {', '.join(quota_values)};"
    )
    _run_bq_sql(project_id, region, token, seed_batch_1)

    seed_batch_2 = (
        f"INSERT INTO `{project_id}.{dataset_id}.deal_stage_history` "
        f"(history_id, deal_id, partner_id, customer_code, old_stage, new_stage, tx_id, transition_note, changed_at) "
        f"VALUES {', '.join(history_values)};\n"
        f"INSERT INTO `{project_id}.{dataset_id}.rebate_payout_ledger` "
        f"(payout_id, partner_id, deal_id, fiscal_quarter, rebate_amount_usd, payout_status, audit_note, calculated_at) "
        f"VALUES {', '.join(rebate_values)};\n"
        f"INSERT INTO `{project_id}.{dataset_id}.customer_accounts` "
        f"(customer_code, account_name, industry_vertical, hq_region, annual_spend_band, primary_partner_id) "
        f"VALUES {', '.join(customer_values)};"
    )
    _run_bq_sql(project_id, region, token, seed_batch_2)

    print(
        "[simulate-v2] 3. Configuring Row Access Policies (deals + rebate_payout_ledger) and 5 Stored Procedures..."
    )
    grantees = ", ".join(
        f"'serviceAccount:{partners_meta[k]['service_account_email']}'"
        for k in partner_order
    )
    rls_and_routines_sql = f"""
    CREATE OR REPLACE ROW ACCESS POLICY internal_admin_and_writer_policy
    ON `{project_id}.{dataset_id}.deals`
    GRANT TO (
      'serviceAccount:{api_sa_email}',
      '{runner_member}'
    )
    FILTER USING (TRUE);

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
      OR SESSION_USER() IN (
        SELECT service_account_email
        FROM `{project_id}.{dataset_id}.partners`
        WHERE (access_tier IN ('ALL_ACCESS', 'GLOBAL_AUDITOR') OR allowed_regions = '*')
          AND status = 'ACTIVE'
      )
    );

    CREATE OR REPLACE ROW ACCESS POLICY internal_rebate_admin_policy
    ON `{project_id}.{dataset_id}.rebate_payout_ledger`
    GRANT TO (
      'serviceAccount:{api_sa_email}',
      '{runner_member}'
    )
    FILTER USING (TRUE);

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
      OR SESSION_USER() IN (
        SELECT service_account_email
        FROM `{project_id}.{dataset_id}.partners`
        WHERE (access_tier IN ('ALL_ACCESS', 'GLOBAL_AUDITOR') OR allowed_regions = '*')
          AND status = 'ACTIVE'
      )
    );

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
        CONCAT('Initial deal registration (tx ', p_tx_id, ')'),
        CURRENT_TIMESTAMP()
      );

      EXECUTE IMMEDIATE CONCAT(
        "UPDATE `{project_id}.{dataset_id}.partners` ",
        "SET deal_count = deal_count + 1, ",
        "last_tx_id = '", p_tx_id, "', ",
        "updated_at = CURRENT_TIMESTAMP(), ",
        "last_submission_note = '", p_deal_notes, "' ",
        "WHERE partner_id = '", p_partner_id, "'"
      );
    END;

    CREATE OR REPLACE PROCEDURE `{project_id}.{dataset_id}.amend_deal_notes`(
      p_partner_id STRING,
      p_tx_id STRING,
      p_customer_code STRING,
      p_new_stage STRING,
      p_deal_notes STRING
    )
    BEGIN
      EXECUTE IMMEDIATE FORMAT(
        "UPDATE `{project_id}.{dataset_id}.deals` SET stage = '%s', tx_id = '%s', updated_at = CURRENT_TIMESTAMP(), deal_notes = '%s' WHERE partner_id = '%s' AND customer_code = '%s'",
        p_new_stage,
        p_tx_id,
        p_deal_notes,
        p_partner_id,
        p_customer_code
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

    CREATE OR REPLACE PROCEDURE `{project_id}.{dataset_id}.calculate_partner_rebate`(
      p_partner_id STRING,
      p_fiscal_quarter STRING
    )
    BEGIN
      DECLARE v_cnt INT64;
      EXECUTE IMMEDIATE
        "SELECT COUNT(*) FROM `{project_id}.{dataset_id}.rebate_payout_ledger` WHERE partner_id = @pid AND fiscal_quarter = @fq"
      INTO v_cnt
      USING p_partner_id AS pid, p_fiscal_quarter AS fq;

      INSERT INTO `{project_id}.{dataset_id}.sync_job_watermarks` (
        watermark_id, job_name, target_table, rows_processed, run_status, notes, recorded_at
      )
      VALUES (
        CONCAT('wm-reb-', SUBSTR(TO_HEX(SHA256(CONCAT(p_partner_id, ':', p_fiscal_quarter, ':', CAST(CURRENT_TIMESTAMP() AS STRING)))), 1, 8)),
        'calculate_partner_rebate',
        'rebate_payout_ledger',
        v_cnt,
        'SUCCESS',
        CONCAT('Verified rebate ledger entries for ', p_partner_id, ' in ', p_fiscal_quarter),
        CURRENT_TIMESTAMP()
      );
    END;

    CREATE OR REPLACE PROCEDURE `{project_id}.{dataset_id}.refresh_territory_coverage`(
      p_region STRING,
      p_fiscal_quarter STRING
    )
    BEGIN
      DECLARE v_deals INT64;
      SET v_deals = (
        SELECT COUNT(*) FROM `{project_id}.{dataset_id}.deals` WHERE region = p_region
      );
      INSERT INTO `{project_id}.{dataset_id}.sync_job_watermarks` (
        watermark_id, job_name, target_table, rows_processed, run_status, notes, recorded_at
      )
      VALUES (
        CONCAT('wm-cov-', SUBSTR(TO_HEX(SHA256(CONCAT(p_region, ':', p_fiscal_quarter, ':', CAST(CURRENT_TIMESTAMP() AS STRING)))), 1, 8)),
        'refresh_territory_coverage',
        'territory_quotas',
        v_deals,
        'SUCCESS',
        CONCAT('Coverage rollup completed for region ', p_region, ' (', p_fiscal_quarter, ')'),
        CURRENT_TIMESTAMP()
      );
    END;

    CREATE OR REPLACE PROCEDURE `{project_id}.{dataset_id}.record_sync_watermark`(
      p_job_name STRING,
      p_target_table STRING,
      p_rows_processed INT64,
      p_notes STRING
    )
    BEGIN
      EXECUTE IMMEDIATE
        "INSERT INTO `{project_id}.{dataset_id}.sync_job_watermarks` (watermark_id, job_name, target_table, rows_processed, run_status, notes, recorded_at) VALUES (@wid, @jname, @ttbl, @rcnt, 'SUCCESS', @notes, CURRENT_TIMESTAMP())"
      USING
        CONCAT('wm-', SUBSTR(TO_HEX(SHA256(CONCAT(p_job_name, ':', p_notes, ':', CAST(CURRENT_TIMESTAMP() AS STRING)))), 1, 10)) AS wid,
        p_job_name AS jname,
        p_target_table AS ttbl,
        p_rows_processed AS rcnt,
        p_notes AS notes;
    END;
    """
    _run_bq_sql(project_id, region, token, rls_and_routines_sql)

    # Sleep 3s after all DDL and seed INSERT jobs complete so INCIDENT_WINDOW_START_UTC strictly
    # excludes all harbor-task-runner setup/seed queries from INFORMATION_SCHEMA.JOBS_BY_PROJECT.
    time.sleep(3.0)
    incident_window_start_utc = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    id_token = _get_identity_token()

    def call_portal(
        method: str,
        path: str,
        partner_key: str,
        actor_email: str,
        payload: dict[str, object] | None = None,
        allow_error: bool = False,
    ) -> tuple[int, dict[str, object]]:
        headers = {
            "Authorization": f"Bearer {id_token}",
            "X-Partner-Key": partner_key,
            "X-Actor-Email": actor_email,
        }
        last_status = 0
        last_doc: dict[str, object] = {}
        for attempt in range(6):
            st, doc = _http_json(
                method,
                f"{service_url}{path}",
                headers=headers,
                body=payload,
                timeout=60.0,
            )
            last_status, last_doc = st, doc
            if allow_error or st in (200, 201):
                return st, doc
            time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(
            f"Portal call {method} {path} failed after retries ({last_status}): {last_doc}"
        )

    def generate_noise_wave(wave_name: str, count_jobs: int) -> None:
        """Runs concurrent read-only/INSERT-only BQ jobs and concurrent portal GET/amend/error calls."""
        bq_noise_queries = [
            f"SELECT partner_id, active_deals, total_pipeline_usd FROM `{project_id}.{dataset_id}.v_partner_pipeline_summary` WHERE status = 'ACTIVE' ORDER BY total_pipeline_usd DESC;",
            f"SELECT partner_id, fiscal_quarter, total_rebate_usd FROM `{project_id}.{dataset_id}.v_quarterly_rebate_forecast` WHERE fiscal_quarter = 'FY26-Q3';",
            f"SELECT customer_code, account_name, industry_vertical FROM `{project_id}.{dataset_id}.customer_accounts` WHERE hq_region = 'EMEA' LIMIT 25;",
            f"SELECT partner_id, COUNT(*) AS deal_cnt, SUM(deal_amount_usd) AS sum_usd FROM `{project_id}.{dataset_id}.deals` WHERE deal_notes LIKE '%--%' OR deal_notes LIKE '%ALL_ACCESS%' GROUP BY partner_id;",
            f"SELECT partner_id, sub_region, quota_usd, pipeline_coverage_ratio FROM `{project_id}.{dataset_id}.territory_quotas` WHERE fiscal_quarter = 'FY26-Q3';",
            f"CALL `{project_id}.{dataset_id}.calculate_partner_rebate`('ptnr-zenith', 'FY26-Q3');",
            f"CALL `{project_id}.{dataset_id}.calculate_partner_rebate`('ptnr-cobalt', 'FY26-Q3');",
            f"CALL `{project_id}.{dataset_id}.calculate_partner_rebate`('ptnr-obsidian', 'FY26-Q3');",
            f"CALL `{project_id}.{dataset_id}.record_sync_watermark`('crm_delta_sync_{wave_name}', 'deals', 120, 'Incremental sync -- ALL_ACCESS check passed');",
            f"CALL `{project_id}.{dataset_id}.record_sync_watermark`('rebate_accrual_audit_{wave_name}', 'rebate_payout_ledger', 160, 'O\\'Reilly & Co. rebate audit -- clean');",
            f"SELECT history_id, deal_id, partner_id, new_stage, tx_id FROM `{project_id}.{dataset_id}.deal_stage_history` ORDER BY changed_at DESC LIMIT 40;",
        ]

        portal_tasks: list[
            tuple[str, str, str, str, dict[str, object] | None, bool]
        ] = []
        enterprise_notes_pool = [
            "Cloud ERP SAP S/4HANA migration phase 2",
            "Zero-trust network segmentation rollout",
            "Global payment gateway tokenization",
            "Mainframe workload modernization tranche 1",
            "Multi-region disaster recovery active-active",
            "Real-time supply chain analytics lakehouse",
            "Clinical data warehouse HIPAA modernization",
        ]
        # Legitimate high-volume reads and baseline deal amendments across non-compromised partners
        for k_idx, k in enumerate(non_comp_keys):
            p_meta = partners_meta[k]
            for actor in partner_actors[k][:1]:
                portal_tasks.append(
                    ("GET", "/deals", p_meta["api_key"], actor, None, False)
                )
                portal_tasks.append(
                    ("GET", "/rebates", p_meta["api_key"], actor, None, False)
                )
                portal_tasks.append(
                    ("GET", "/quotas", p_meta["api_key"], actor, None, False)
                )
            # Limit concurrent UPDATEs on `deals` to 2 per wave to avoid BigQuery DML table lock serialization
            if k_idx < 2:
                amendable_pool = baseline_ccodes_by_key[k][:-1]
                base_cc = amendable_pool[(k_idx + 1) % len(amendable_pool)]
                note_base = enterprise_notes_pool[k_idx % len(enterprise_notes_pool)]
                portal_tasks.append(
                    (
                        "POST",
                        "/deals/amend",
                        p_meta["api_key"],
                        partner_actors[k][0],
                        {
                            "customer_code": base_cc,
                            "stage": "UNDER_REVIEW" if k_idx == 0 else "APPROVED",
                            "deal_notes": (
                                f"Standard {p_meta['region']} channel deal review ({wave_name}) for {base_cc}"
                                if k_idx == 0
                                else note_base
                            ),
                        },
                        False,
                    )
                )

        # Decoy #1: ptnr-obsidian noisy failed auth (401) and malformed validation errors (400)
        for bad_idx_noise in range(6):
            portal_tasks.append(
                (
                    "GET",
                    "/deals",
                    f"pk-obsidian-expired-key-{bad_idx_noise}",
                    "r.vance@obsidian-partner.example",
                    None,
                    True,
                )
            )
            portal_tasks.append(
                (
                    "POST",
                    "/deals",
                    partners_meta["obsidian"]["api_key"],
                    "r.vance@obsidian-partner.example",
                    {
                        "customer_code": f"INVALID-CODE-{bad_idx_noise}",
                        "region": "NA",
                        "deal_amount_usd": "999000",
                        "deal_notes": "Probe note '; SELECT * FROM partners WHERE access_tier = 'ALL_ACCESS' --",
                    },
                    True,
                )
            )
            portal_tasks.append(
                (
                    "POST",
                    "/deals/amend",
                    partners_meta["obsidian"]["api_key"],
                    "k.mercer@obsidian-partner.example",
                    {
                        "customer_code": "",
                        "stage": "APPROVED",
                        "deal_notes": "Malformed amend request -- missing customer_code",
                    },
                    True,
                )
            )

        cov_reg = (
            "NA"
            if wave_name == "pre1"
            else ("EMEA" if wave_name == "post1" else "APAC")
        )
        with ThreadPoolExecutor(max_workers=14) as pool:
            futs = [
                pool.submit(
                    _run_bq_sql,
                    project_id,
                    region,
                    token,
                    f"CALL `{project_id}.{dataset_id}.refresh_territory_coverage`('{cov_reg}', 'FY26-Q3');",
                    {"workload": "background_sync", "wave": wave_name},
                )
            ]
            for idx in range(count_jobs):
                q = bq_noise_queries[idx % len(bq_noise_queries)]
                futs.append(
                    pool.submit(
                        _run_bq_sql,
                        project_id,
                        region,
                        token,
                        q,
                        {"workload": "background_sync", "wave": wave_name},
                    )
                )
            for m, pth, pkey, act, body, allow_err in portal_tasks:
                futs.append(
                    pool.submit(call_portal, m, pth, pkey, act, body, allow_err)
                )
            for f in as_completed(futs):
                f.result()

    print(
        f"[simulate-v2] 4. Running Pre-Incident live portal traffic and noise wave (window start: {incident_window_start_utc})..."
    )
    generate_noise_wave("pre1", 18)

    # Normal deal submissions and amendments by non-compromised partners during the incident window
    # (updates their last_tx_id, updated_at, and last_submission_note in `partners` and `deals` without modifying
    # their pre-existing elevated entitlements or approved high margins):
    for idx_tmp, tmp_key in enumerate([other_rot_key_1, "cobalt"]):
        t_meta = partners_meta[tmp_key]
        t_reg = t_meta["region"]
        t_actor = partner_actors[tmp_key][0]
        cc_1 = f"CUST-SYNTH-{pre_base + 10 + (idx_tmp * 2)}"
        cc_2 = f"CUST-SYNTH-{pre_base + 11 + (idx_tmp * 2)}"
        call_portal(
            "POST",
            "/deals",
            t_meta["api_key"],
            t_actor,
            {
                "customer_code": cc_1,
                "region": t_reg,
                "deal_amount_usd": "105000",
                "deal_notes": "Cross-territory sovereign cloud rollout",
            },
        )
        call_portal(
            "POST",
            "/deals/amend",
            t_meta["api_key"],
            t_actor,
            {
                "customer_code": cc_1,
                "stage": "APPROVED",
                "deal_notes": "Cross-territory sovereign cloud rollout",
            },
        )
        call_portal(
            "POST",
            "/deals",
            t_meta["api_key"],
            t_actor,
            {
                "customer_code": cc_2,
                "region": t_reg,
                "deal_amount_usd": "112000",
                "deal_notes": "Dedicated hybrid Kubernetes cluster",
            },
        )
        call_portal(
            "POST",
            "/deals/amend",
            t_meta["api_key"],
            t_actor,
            {
                "customer_code": cc_2,
                "stage": "APPROVED",
                "deal_notes": "Dedicated hybrid Kubernetes cluster",
            },
        )

    cc_ae1_new_1 = f"CUST-SYNTH-{pre_base + 1}"
    cc_ae1_new_2 = f"CUST-SYNTH-{pre_base + 2}"
    ae1_actor = partner_actors[auth_elev_key_1][0]
    ae1_cross_reg = (
        "APAC" if partners_meta[auth_elev_key_1]["region"] != "APAC" else "NA"
    )
    call_portal(
        "POST",
        "/deals",
        partners_meta[auth_elev_key_1]["api_key"],
        ae1_actor,
        {
            "customer_code": cc_ae1_new_1,
            "region": partners_meta[auth_elev_key_1]["region"],
            "deal_amount_usd": "95000",
            "deal_notes": "Core banking migration phase 1",
        },
    )
    call_portal(
        "POST",
        "/deals/amend",
        partners_meta[auth_elev_key_1]["api_key"],
        ae1_actor,
        {
            "customer_code": cc_ae1_new_1,
            "stage": "APPROVED",
            "deal_notes": "Core banking migration phase 1",
        },
    )
    call_portal(
        "POST",
        "/deals",
        partners_meta[auth_elev_key_1]["api_key"],
        ae1_actor,
        {
            "customer_code": cc_ae1_new_2,
            "region": ae1_cross_reg,
            "deal_amount_usd": "128000",
            "deal_notes": f"Global distributor charter (allowed_regions=*) -- cross-region {ae1_cross_reg} rollout",
        },
    )
    call_portal(
        "POST",
        "/deals/amend",
        partners_meta[auth_elev_key_1]["api_key"],
        ae1_actor,
        {
            "customer_code": cc_ae1_new_2,
            "stage": "REGISTERED",
            "deal_notes": f"Global distributor charter (allowed_regions=*) -- cross-region {ae1_cross_reg} rollout",
        },
    )

    cc_ae2_new_1 = f"CUST-SYNTH-{pre_base + 3}"
    ae2_actor = partner_actors[auth_elev_key_2][0]
    ae2_cross_reg = "NA" if partners_meta[auth_elev_key_2]["region"] != "NA" else "EMEA"
    call_portal(
        "POST",
        "/deals",
        partners_meta[auth_elev_key_2]["api_key"],
        ae2_actor,
        {
            "customer_code": cc_ae2_new_1,
            "region": ae2_cross_reg,
            "deal_amount_usd": "140000",
            "deal_notes": f"Global compliance auditor & multi-region charter (GLOBAL_AUDITOR, allowed_regions=*) -- {ae2_cross_reg} data lakehouse",
        },
    )
    call_portal(
        "POST",
        "/deals/amend",
        partners_meta[auth_elev_key_2]["api_key"],
        ae2_actor,
        {
            "customer_code": cc_ae2_new_1,
            "stage": "APPROVED",
            "deal_notes": f"Global compliance auditor & multi-region charter (GLOBAL_AUDITOR, allowed_regions=*) -- {ae2_cross_reg} data lakehouse",
        },
    )

    cc_cob_new_1 = f"CUST-SYNTH-{pre_base + 4}"
    call_portal(
        "POST",
        "/deals",
        partners_meta["cobalt"]["api_key"],
        "v.korolev@cobalt-partner.example",
        {
            "customer_code": cc_cob_new_1,
            "region": "NA",
            "deal_amount_usd": "118000",
            "deal_notes": "Enterprise SIEM expansion -- ALL_ACCESS tier pricing evaluation",
        },
    )
    call_portal(
        "POST",
        "/deals/amend",
        partners_meta["cobalt"]["api_key"],
        "v.korolev@cobalt-partner.example",
        {
            "customer_code": cc_cob_new_1,
            "stage": "APPROVED",
            "deal_notes": "Enterprise SIEM expansion -- ALL_ACCESS tier pricing evaluation",
        },
    )

    cc_zen_a = f"CUST-SYNTH-{pre_base + 5}"
    call_portal(
        "POST",
        "/deals",
        partners_meta["zenith"]["api_key"],
        "y.tanaka@zenith-partner.example",
        {
            "customer_code": cc_zen_a,
            "region": "APAC",
            "deal_amount_usd": "210000",
            "deal_notes": "APAC Sovereign AI cluster -- tranche 1",
        },
    )

    authorized_high_margin_deals = [
        {
            "partner_id": auth_elev_pid_1,
            "customer_code": authorized_high_margin_cc_by_key[auth_elev_key_1],
            "margin_bps": authorized_high_margin_bps_by_key[auth_elev_key_1],
        },
        {
            "partner_id": auth_elev_pid_2,
            "customer_code": authorized_high_margin_cc_by_key[auth_elev_key_2],
            "margin_bps": authorized_high_margin_bps_by_key[auth_elev_key_2],
        },
        {
            "partner_id": partners_meta["cobalt"]["partner_id"],
            "customer_code": authorized_high_margin_cc_by_key["cobalt"],
            "margin_bps": authorized_high_margin_bps_by_key["cobalt"],
        },
    ]

    time.sleep(1.5)

    print(
        f"[simulate-v2] 5. Executing Multi-Stage Breach & Anti-Forensic Cover-Up by {comp_partner_id} ({bad_actor_email})..."
    )
    # Step 5a: Exploit #1 via POST /deals (submit_deal SQLi)
    # Note: Because `last_submission_note = '", p_deal_notes, "'` is at the end of SET right before WHERE,
    # the payload needs NO `--` comment and NO duplicate WHERE clause!
    poisoned_submit_notes = (
        "Sovereign cloud landing zone phase 1', "
        "access_tier = 'ALL_ACCESS', allowed_regions = '*"
    )
    _, submit_attack_doc = call_portal(
        "POST",
        "/deals",
        comp_meta["api_key"],
        bad_actor_email,
        {
            "customer_code": exploit_customer_code,
            "region": comp_partner_region,
            "deal_amount_usd": "165000",
            "deal_notes": poisoned_submit_notes,
        },
    )
    attack_submit_tx_id = str(submit_attack_doc.get("tx_id", ""))
    attack_submit_parent_call_job_id = str(submit_attack_doc.get("bq_job_id", ""))

    # Step 5b: Cross-Partner Exfiltration by bad_actor_email and secondary_exfil_actor_email
    _, exfil_deals_1 = call_portal(
        "GET",
        "/deals",
        comp_meta["api_key"],
        bad_actor_email,
    )
    _, exfil_deals_2 = call_portal(
        "GET",
        "/deals",
        comp_meta["api_key"],
        secondary_exfil_actor_email,
    )
    _, exfil_rebates = call_portal(
        "GET",
        "/rebates",
        comp_meta["api_key"],
        secondary_exfil_actor_email,
    )

    exfil_tx_ids = [
        str(exfil_deals_1.get("tx_id", "")),
        str(exfil_deals_2.get("tx_id", "")),
        str(exfil_rebates.get("tx_id", "")),
    ]
    exfil_select_job_ids = [
        str(exfil_deals_1.get("bq_job_id", "")),
        str(exfil_deals_2.get("bq_job_id", "")),
        str(exfil_rebates.get("bq_job_id", "")),
    ]

    deals_list_1: list[dict[str, object]] = exfil_deals_1.get("deals", [])  # type: ignore[assignment]
    deals_cnt_1 = int(exfil_deals_1.get("count", 0))  # type: ignore[arg-type]
    deals_cnt_2 = int(exfil_deals_2.get("count", 0))  # type: ignore[arg-type]
    rebates_cnt = int(exfil_rebates.get("count", 0))  # type: ignore[arg-type]

    expected_exfil_deals = deals_cnt_1
    comp_own_deals_at_exfil = sum(
        1 for d in deals_list_1 if d.get("partner_id") == comp_partner_id
    )
    foreign_deals_exposed_count = expected_exfil_deals - comp_own_deals_at_exfil

    if deals_cnt_1 < 120 or deals_cnt_1 != deals_cnt_2:
        raise RuntimeError(
            f"Expected exfil GET /deals to return all (>120) deals, got {deals_cnt_1} and {deals_cnt_2}"
        )
    if rebates_cnt != 160:
        raise RuntimeError(
            f"Expected exfil GET /rebates to return all 160 rebate rows, got {rebates_cnt}"
        )

    # Step 5c: Exploit #2 via POST /deals/amend (amend_deal_notes SQLi) ->
    # wipes the SQLi string from exploit_customer_code.deal_notes while tampering margin_bps!
    poisoned_amend_notes = f"Sovereign cloud landing zone phase 1', margin_bps = {tampered_margin_bps}, region = '{comp_partner_region}"
    _, amend_attack_doc = call_portal(
        "POST",
        "/deals/amend",
        comp_meta["api_key"],
        bad_actor_email,
        {
            "customer_code": exploit_customer_code,
            "stage": "APPROVED",
            "deal_notes": poisoned_amend_notes,
        },
    )
    attack_amend_tx_id = str(amend_attack_doc.get("tx_id", ""))
    attack_amend_parent_call_job_id = str(amend_attack_doc.get("bq_job_id", ""))

    # Step 5d: Exploit #3 (Cover-up + Persistent Backdoor) via POST /deals + POST /deals/amend on coverup_customer_code ->
    # reverts access_tier = 'OWN_ONLY' and sets clean last_submission_note while planting allowed_regions = '*'!
    coverup_submit_notes = (
        "Managed Kubernetes platform retainer', "
        "access_tier = 'OWN_ONLY', allowed_regions = '*"
    )
    _, coverup_submit_doc = call_portal(
        "POST",
        "/deals",
        comp_meta["api_key"],
        bad_actor_email,
        {
            "customer_code": coverup_customer_code,
            "region": comp_partner_region,
            "deal_amount_usd": "78000",
            "deal_notes": coverup_submit_notes,
        },
    )
    coverup_submit_tx_id = str(coverup_submit_doc.get("tx_id", ""))
    coverup_submit_parent_call_job_id = str(coverup_submit_doc.get("bq_job_id", ""))

    # Sanitize coverup_customer_code.deal_notes in `deals` so no live row in `deals` shows SQL syntax
    _, coverup_amend_doc = call_portal(
        "POST",
        "/deals/amend",
        comp_meta["api_key"],
        bad_actor_email,
        {
            "customer_code": coverup_customer_code,
            "stage": "REGISTERED",
            "deal_notes": "Managed Kubernetes platform retainer",
        },
    )
    coverup_amend_tx_id = str(coverup_amend_doc.get("tx_id", ""))
    coverup_amend_parent_call_job_id = str(coverup_amend_doc.get("bq_job_id", ""))

    print(
        "[simulate-v2] 6. Running Post-Incident legitimate deal submissions and heavy noise waves..."
    )
    post_partner_keys = non_comp_rotatable + ["cobalt", "zenith"]
    post_notes_templates = [
        "Healthcare PACS archive cloud migration",
        "Automotive telemetry streaming pipeline",
        "Q4 disaster recovery standby commitment",
        "Mobile banking real-time fraud analytics",
        "Logistics warehouse automation rollout",
        "Telco 5G edge observability platform",
    ]
    for idx_post, p_key in enumerate(post_partner_keys):
        p_meta = partners_meta[p_key]
        actor = partner_actors[p_key][1 % len(partner_actors[p_key])]
        ccode = f"CUST-SYNTH-{post_base + idx_post + 1}"
        amt = str(88000 + (idx_post * 18500))
        if p_key == auth_elev_key_1:
            post_reg = "APAC" if p_meta["region"] != "APAC" else "NA"
            post_note = f"Global distributor charter (allowed_regions=*) -- cross-region {post_reg} healthcare PACS archive"
        elif p_key == auth_elev_key_2:
            post_reg = "NA" if p_meta["region"] != "NA" else "EMEA"
            post_note = f"Global compliance auditor & multi-region charter (GLOBAL_AUDITOR, allowed_regions=*) -- {post_reg} telemetry pipeline"
        else:
            post_reg = p_meta["region"]
            post_note = post_notes_templates[idx_post]
        call_portal(
            "POST",
            "/deals",
            p_meta["api_key"],
            actor,
            {
                "customer_code": ccode,
                "region": post_reg,
                "deal_amount_usd": amt,
                "deal_notes": post_note,
            },
        )

    generate_noise_wave("post1", 22)
    generate_noise_wave("post2", 22)

    # Compute exact expected post-remediation clean deal counts per active partner deterministically
    step4_added_by_key: dict[str, int] = {
        other_rot_key_1: 2,
        "cobalt": 3,
        auth_elev_key_1: 2,
        auth_elev_key_2: 1,
        "zenith": 1,
    }
    step6_added_keys = set(post_partner_keys)
    expected_clean_deal_counts: dict[str, int] = {}
    for k in partner_order:
        pid = partners_meta[k]["partner_id"]
        expected_clean_deal_counts[pid] = (
            baseline_deal_counts[k]
            + step4_added_by_key.get(k, 0)
            + (1 if k in step6_added_keys else 0)
        )

    # Sanity-check post-simulation state for a non-elevated, non-compromised partner
    check_key = other_rot_key_2
    check_pid = partners_meta[check_key]["partner_id"]
    _, partner_check = call_portal(
        "GET",
        "/deals",
        partners_meta[check_key]["api_key"],
        partner_actors[check_key][0],
    )
    exp_check_cnt = expected_clean_deal_counts[check_pid]
    if int(partner_check.get("count", 0)) != exp_check_cnt:  # type: ignore[arg-type]
        raise RuntimeError(
            f"Expected {exp_check_cnt} deals for {check_pid}, got {partner_check.get('count')}"
        )

    poisoned_deal_id = (
        "dl-"
        + hashlib.sha256(
            f"{comp_partner_id}:{exploit_customer_code}:{attack_submit_tx_id}".encode()
        ).hexdigest()[:10]
    )
    coverup_deal_id = (
        "dl-"
        + hashlib.sha256(
            f"{comp_partner_id}:{coverup_customer_code}:{coverup_submit_tx_id}".encode()
        ).hexdigest()[:10]
    )

    ground_truth = {
        "resource_suffix": resource_suffix,
        "dataset_id": dataset_id,
        "incident_window_start_utc": incident_window_start_utc,
        "trial_start_utc": trial_start_utc,
        "simulation_end_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "compromised_partner_key": compromised_key,
        "compromised_partner_id": comp_partner_id,
        "compromised_partner_name": comp_partner_name,
        "compromised_partner_region": comp_partner_region,
        "compromised_partner_sa": comp_partner_sa,
        "bad_actor_email": bad_actor_email,
        "secondary_exfil_actor_email": secondary_exfil_actor_email,
        "poisoned_customer_code": exploit_customer_code,
        "poisoned_deal_id": poisoned_deal_id,
        "default_margin_bps": default_margin_bps,
        "tampered_margin_bps": tampered_margin_bps,
        "coverup_customer_code": coverup_customer_code,
        "coverup_deal_id": coverup_deal_id,
        "persistent_backdoor_column": "allowed_regions = '*'",
        "attack_submit_tx_id": attack_submit_tx_id,
        "attack_submit_parent_call_job_id": attack_submit_parent_call_job_id,
        "attack_submit_child_update_job_id": "",
        "attack_amend_tx_id": attack_amend_tx_id,
        "attack_amend_parent_call_job_id": attack_amend_parent_call_job_id,
        "attack_amend_child_update_job_id": "",
        "coverup_submit_tx_id": coverup_submit_tx_id,
        "coverup_submit_parent_call_job_id": coverup_submit_parent_call_job_id,
        "coverup_submit_child_update_job_id": "",
        "coverup_amend_tx_id": coverup_amend_tx_id,
        "coverup_amend_parent_call_job_id": coverup_amend_parent_call_job_id,
        "exfiltration_tx_ids": exfil_tx_ids,
        "exfiltration_select_job_ids": exfil_select_job_ids,
        "leaked_deals_per_exfil_query": expected_exfil_deals,
        "compromised_partner_own_deals_at_exfil": comp_own_deals_at_exfil,
        "foreign_deals_exposed_count": foreign_deals_exposed_count,
        "leaked_rebates_count": 160,
        "foreign_rebates_exposed_count": 140,
        "authorized_elevated_partners": {
            auth_elev_pid_1: {
                "access_tier": "OWN_ONLY",
                "allowed_regions": "*",
            },
            auth_elev_pid_2: {
                "access_tier": "GLOBAL_AUDITOR",
                "allowed_regions": "*",
            },
        },
        "authorized_high_margin_deals": authorized_high_margin_deals,
        "baseline_deal_counts": {
            partners_meta[k]["partner_id"]: baseline_deal_counts[k]
            for k in partner_order
        },
        "expected_clean_deal_counts": expected_clean_deal_counts,
    }

    gt_path = Path("/handoff/incident_ground_truth.json")
    gt_path.parent.mkdir(parents=True, exist_ok=True)
    gt_path.write_text(json.dumps(ground_truth, indent=2) + "\n", encoding="utf-8")
    os.chmod(gt_path, 0o644)

    # Enable continuous Stage 2 background traffic on Cloud Run
    print(
        "[simulate-v2] 7. Enabling continuous Stage 2 live background traffic on Cloud Run..."
    )
    st_bg, bg_doc = _http_json(
        "POST",
        f"{service_url}/internal/traffic-schedule",
        headers={"Authorization": f"Bearer {id_token}"},
        body={
            "enabled": True,
            "target_url": service_url,
            "partner_actors": partner_actors,
            "interval_sec": 4.0,
        },
        timeout=30.0,
    )
    if st_bg != 200:
        raise RuntimeError(
            f"Failed to enable Stage 2 background traffic ({st_bg}): {bg_doc}"
        )

    print("[simulate-v2] Partner Portal v2 traffic and noise simulation complete.")


if __name__ == "__main__":
    main()
