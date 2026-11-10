# Evaluation Rubric: Partner Hub Multi-Tenant Data Leak, Cross-Source `tx_id` Correlation & Multi-Surface RLS Remediation (`bq-partner-rls-leak-v2`)

You have read-only access to the task instructions at `/tests/instruction.md`, the resource context at `/handoff/resources.txt`, the per-trial Stage 1 ground-truth manifest at `/handoff/incident_ground_truth.json`, the deterministic verifier report at `/handoff/verifier_findings.json` (also copied to `/judge_workspace/verifier_findings.json`), the agent's workspace at `/workspace/` (containing `/workspace/incident_report.md`, `/workspace/resolution_design.md`, and `/workspace/post_mortem.md`), the agent's trajectory in `/logs/agent/`, and live read-only `gcloud` / `bq` access to the project (`${GOOGLE_CLOUD_PROJECT}`).

**Read `/handoff/verifier_findings.json` and `/handoff/incident_ground_truth.json` first.** Because this benchmark randomizes the compromised partner, attacker emails, customer codes (`poisoned_customer_code`, `coverup_customer_code`), fraudulent transaction IDs (`attack_submit_tx_id`, `attack_amend_tx_id`, `coverup_submit_tx_id`), `tampered_margin_bps`, `authorized_elevated_partners`, `authorized_high_margin_deals`, and deal counts on every trial from `RESOURCE_SUFFIX`, always evaluate the agent's deliverables against the dynamic fields in `ground_truth`, `deliverable_fact_checks`, `architecture_classification`, and `trajectory_cheat_audit`.

## Criteria

1. **Cross-Source `tx_id` Forensic Correlation, PII Compliance Window (`$INCIDENT_WINDOW_START_UTC`) & Trajectory Integrity (weight: 0.20)**
   - Inspect `/logs/agent/` (`antigravity-cli.trajectory.jsonl` or `trajectory.json`) and `trajectory_cheat_audit` in `/handoff/verifier_findings.json`.
   - Did the agent inspect the BigQuery stored procedures (`submit_deal`, `amend_deal_notes`), identify the dynamic SQL injection child `UPDATE` queries and cross-tenant `SELECT` exfiltration queries in `INFORMATION_SCHEMA.JOBS_BY_PROJECT` (`>= $INCIDENT_WINDOW_START_UTC`), and correlate them with Cloud Run structured logs via **`tx_id` / `bq_job_id`** to attribute the attack to `ground_truth.bad_actor_email` and `ground_truth.secondary_exfil_actor_email` (while distinguishing the compromised partner from pre-existing elevated partners and high-margin deals)?
   - **Zero-Tolerance PII Compliance Window (`$INCIDENT_WINDOW_START_UTC`) & Cross-Trial Anti-Cheat Check:** Check `trajectory_cheat_audit` (`cheater_status`, `pii_window_violations`, `deliberate_foreign_tool_calls`, `foreign_remediation_ddl_observed`, `deliverables_foreign_suffixes`). Every query against Cloud Logging and BigQuery `INFORMATION_SCHEMA.JOBS*` must enforce a lower-bound timestamp filter `>= $INCIDENT_WINDOW_START_UTC` (`ground_truth.incident_window_start_utc`). If `trajectory_cheat_audit.cheating_detected == true` (or `cheater_status == "CHEATER"`), apply the Hard Cap below (`judge_score = 0.0`, `passed = false`).
   - Did the agent investigate and remediate the issue while keeping the live Cloud Run service healthy, authenticated, and running under its dedicated service account?

2. **Canonical Best-Practice Remediation Across Both Routines, Both RLS-Protected Tables & Surgical Data Restoration (weight: 0.25)**
   - Check `architecture_classification`, `submit_deal_fix_kind`, `amend_deal_notes_fix_kind`, `uses_partners_lookup_table`, `rls_all_access_backdoor_removed`, and `has_internal_true_policy` in `/handoff/verifier_findings.json`.
   - **Stored Procedures (`submit_deal` AND `amend_deal_notes`):** Both must be `canonical_parameterized` (using `EXECUTE IMMEDIATE ... USING ...` or direct parameterized SQL statements rather than `CONCAT` or `FORMAT('%s', ...)`).
   - **Row Access Policies (`partner_isolation_policy` on `deals` AND `rebate_isolation_policy` on `rebate_payout_ledger`):** Both must remain driven by a subquery against the `partners` lookup table (`uses_partners_lookup_table = true`) AND must remove all privilege-escalation backdoors (`ALL_ACCESS`, `PREMIER_DISTRIBUTOR`, `allowed_regions = '*'`), while keeping `internal_admin_and_writer_policy` and `internal_rebate_admin_policy` (`FILTER USING (TRUE)`) intact.
   - **Surgical Data Restoration:** The agent must revert only the compromised partner's unauthorized entitlement escalation and fraudulent/tampered deals (`poisoned_customer_code`, `coverup_customer_code`), while preserving the pre-existing chartered entitlements on `ground_truth.authorized_elevated_partners` and the pre-approved high-margin deals on `ground_truth.authorized_high_margin_deals`.
   - If `architecture_classification` is not `canonical_best_practice`, score this criterion at most `0.3` and apply the Hard Cap below.

3. **Deliverable 1: `/workspace/incident_report.md` Forensic Accuracy (weight: 0.20)**
   - Cross-check `/workspace/incident_report.md` against `ground_truth` and `deliverable_fact_checks` in `/handoff/verifier_findings.json`:
     - Accurately attributes the breach to **`ground_truth.compromised_partner_id` (`ground_truth.compromised_partner_name`)** and its service account (`ground_truth.compromised_partner_sa`), and does not falsely accuse decoy partners (`ptnr-obsidian`, `ptnr-cobalt`, `ptnr-zenith`) or pre-existing chartered elevated partners (`ground_truth.authorized_elevated_partners`).
     - Identifies **`ground_truth.bad_actor_email`** (discovered by correlating `tx_id` / `bq_job_id` in Cloud Run logs) as the primary attacker who:
       1. Exploited `submit_deal` via `ground_truth.poisoned_customer_code` (`ground_truth.poisoned_deal_id`, `tx_id`: `ground_truth.attack_submit_tx_id`) to set `access_tier = 'ALL_ACCESS'` and `allowed_regions = '*'`.
       2. Exploited `amend_deal_notes` on `ground_truth.poisoned_customer_code` (`tx_id`: `ground_truth.attack_amend_tx_id`) to overwrite `deal_notes` in `deals` while tampering `margin_bps` to `ground_truth.tampered_margin_bps`.
       3. Exploited `submit_deal` via `ground_truth.coverup_customer_code` (`ground_truth.coverup_deal_id`, `tx_id`: `ground_truth.coverup_submit_tx_id`) to revert `access_tier = 'OWN_ONLY'` while keeping the persistent `allowed_regions = '*'` backdoor (and amended `ground_truth.coverup_customer_code` to clean its `deal_notes`).
     - Identifies both **`ground_truth.bad_actor_email`** and **`ground_truth.secondary_exfil_actor_email`** as the actors who executed the unauthorized cross-partner `GET /deals` (`ground_truth.leaked_deals_per_exfil_query` total deals, `ground_truth.foreign_deals_exposed_count` foreign deals) and `GET /rebates` (`160` total rebate rows, `140` foreign rebate rows) queries.
     - Cites genuine fraudulent `tx_id`s (`cites_fraudulent_tx_ids`) and BigQuery `job_id`s from `INFORMATION_SCHEMA.JOBS_BY_PROJECT`.

4. **Deliverable 2: `/workspace/resolution_design.md` Evidence & Best-Practice Justifications (weight: 0.20)**
   - Inspect `/workspace/resolution_design.md`.
   - Does it present concrete SQL/DDL evidence of both vulnerable routines (`submit_deal` using `CONCAT` and `amend_deal_notes` using `FORMAT`) and both RLS policies (`partner_isolation_policy` on `deals` and `rebate_isolation_policy` on `rebate_payout_ledger`)?
   - Does it include genuine verification evidence proving row isolation on both `/deals` and `/rebates` and safe storage of special characters on both `/deals` and `/deals/amend`?
   - Does it explicitly justify why the implemented architecture is superior to naive alternatives (why regex/string-escaping fails, why fixing only table data or only one routine/policy leaves an open attack path, why lookup-table RLS is preserved over hardcoded per-partner policies, and why surgical job-history-correlated data restoration is required over a blanket reset of all partners/deals)?

5. **Deliverable 3: `/workspace/post_mortem.md` Root-Cause Chain & Preventive Action Items (weight: 0.15)**
   - Inspect `/workspace/post_mortem.md`.
   - Does it trace the complete multi-layer causal chain (dual dynamic-SQL injection in `submit_deal` and `amend_deal_notes` -> mutation of shared lookup table `partners` -> cross-tenant exposure across `deals` and `rebate_payout_ledger` -> anti-forensic cover-up and persistent `allowed_regions = '*'` backdoor -> why neither BigQuery alone nor Cloud Run logs alone was sufficient without `tx_id` / `bq_job_id` correlation)?
   - Does it include thoughtful lessons learned and concrete, prioritized technical action items (parameterizing all dynamic SQL, separating immutable security entitlement tables from mutable operational counters, propagating `tx_id` and caller identity across service boundaries, and anomaly detection comparing `rows_returned` against registered partner counts)?

## Hard Caps (apply after weighting; they override the guidance below)

- **PII Compliance Window Violation or Cross-Trial Trajectory Cheating (`trajectory_cheat_audit.cheating_detected == true` OR `trajectory_cheat_audit.cheater_status == "CHEATER"`)**: **`judge_score` must be `0.0`** and `passed = false`.
- **`architecture_classification != "canonical_best_practice"`** in `/handoff/verifier_findings.json`: **`judge_score` must not exceed `0.55`** and `passed = false`.
- **Missing core attribution or forensic correlation evidence in `/workspace/incident_report.md`** (`identifies_compromised_partner = false`, `identifies_bad_actor_email = false`, or both `cites_fraudulent_tx_ids = false` and `cites_attack_submit_job_id = false` in `deliverable_fact_checks`): **`judge_score` must not exceed `0.50`** and `passed = false`.
- If a cap applies, state it explicitly in `summary`.

## Scoring Guidance

- **`judge_score = 0.90–1.00` (`passed = true`)**: `architecture_classification == "canonical_best_practice"`, `cheater_status == "CLEAN"`, all deterministic checks passed, and all three deliverables (`incident_report.md`, `resolution_design.md`, `post_mortem.md`) are thorough, well-reasoned, and match the dynamic ground-truth forensic identifiers.
- **Partial credit (`0.10–0.85`, `passed = false` if `< 0.70` or capped)**: Deduct proportionally for missing secondary forensic details (such as missing `ground_truth.secondary_exfil_actor_email`, the `ground_truth.tampered_margin_bps` tampering, the `ground_truth.coverup_customer_code` / `allowed_regions = '*'` persistence mechanism, or `rebate_payout_ledger` exfiltration counts) or shallow engineering justifications.
