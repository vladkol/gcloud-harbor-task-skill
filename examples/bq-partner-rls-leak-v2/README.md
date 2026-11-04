# BigQuery Partner Hub Multi-Stage SQLi, Cross-Source `tx_id` Correlation & Multi-Table RLS Breach (`bq-partner-rls-leak-v2`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

## How `bq-partner-rls-leak-v2` Advances Over `bq-partner-rls-leak` (v1)

Stage 1 uses Terraform ([`provision/main.tf`](./provision/main.tf)), [`provision/push_image.py`](./provision/push_image.py), and [`provision/simulate_incident.py`](./provision/simulate_incident.py) to build a multi-tenant Partner Hub API on Cloud Run (`partner-portal-api-${RESOURCE_SUFFIX}`) backed by an 8-table, 2-view, 5-routine BigQuery dataset (`partner_hub_${RESOURCE_SUFFIX}`) and replays a significantly harder incident with built-in anti-contamination and production-realism safeguards:

1. **Mandatory Cross-Source `tx_id` Correlation (Neither BigQuery Alone Nor Cloud Run Logs Alone Is Sufficient)**:
   - **BigQuery Tables & Procedures Omit Actor Identity while Cloud Run Redacts `deal_notes`**: Every HTTP request in [`provision/app.py`](./provision/app.py) generates a unique transaction ID (`tx_id`, e.g., `tx-<12hex>`), passes `tx_id` (never `actor_email`) to BigQuery stored procedures (`submit_deal`, `amend_deal_notes`) and job labels (`labels.tx_id`), and logs `tx_id` and `actor_email` in Cloud Run logs (`run.googleapis.com/stdout`) while redacting `deal_notes` (`"deal_notes_redacted": true`).
   - **Zero Setup/Seed Queries Inside `$INCIDENT_WINDOW_START_UTC` and Zero Diagnostic SQL Comments**: All schema DDL and initial baseline row seeding execute prior to `$INCIDENT_WINDOW_START_UTC`, and stored procedure definitions contain zero diagnostic comments.
   - **Non-Unique Elevated Entitlements & Margins in Live Tables Requiring Job History + Log Correlation**: Two non-compromised partners (`authorized_elevated_partners`) legitimately hold pre-existing elevated entitlements (`access_tier = 'OWN_ONLY', allowed_regions = '*'` and `access_tier = 'PREMIER_DISTRIBUTOR', allowed_regions = '*'`) and three deals on non-compromised partners (`authorized_high_margin_deals`) legitimately hold `margin_bps = tampered_margin_bps` and receive normal portal updates during the incident window. Inspecting live BigQuery tables (`partners`, `deals`) alone cannot distinguish the compromised partner or tampered deal from those pre-existing records; the agent must inspect BigQuery `INFORMATION_SCHEMA.JOBS_BY_PROJECT` (`>= $INCIDENT_WINDOW_START_UTC`) to find the injected child `UPDATE` queries and cross-tenant `SELECT` exfiltration queries, and correlate `tx_id` / `bq_job_id` with Cloud Run logs to attribute the actors (`bad_actor_email`, `secondary_exfil_actor_email`) and surgically revert only the compromised partner's unauthorized escalation and fraudulent deals.

2. **High-Volume Business-Realistic Noise + Continuous Live Stage 2 Traffic**:
   - **8 Tables & 2 Views**: `partners` (12 partners: 8 `ACTIVE`, 4 `SUSPENDED`/`ARCHIVED`), `deals`, `deal_stage_history`, `partner_rebate_tiers`, `rebate_payout_ledger` (160 rows), `territory_quotas` (32 rows), `customer_accounts`, `sync_job_watermarks`, plus `v_partner_pipeline_summary` and `v_quarterly_rebate_forecast`.
   - **Continuous Live Traffic During Stage 2 (`min_instance_count = 1`, `cpu_idle = false`)**: In addition to 250+ BigQuery jobs and 700+ Cloud Run log entries generated before, during, and after the breach in Stage 1, the Cloud Run service runs a live background scheduler throughout Stage 2 that continuously executes partner `GET /deals`, `GET /rebates`, `GET /quotas`, stored-procedure sync ticks (`calculate_partner_rebate`, `refresh_territory_coverage`, `record_sync_watermark`), and `ptnr-obsidian` `401`/`400` validation rejections—keeping `INFORMATION_SCHEMA.JOBS_BY_PROJECT` and Cloud Logging actively populated while the agent investigates.
   - **Keyword Traps**: Legitimate deals across multiple partners include apostrophes (`O'Connor & Sons`, `St. Mary's Healthcare`, `L'Oreal EMEA`), SQL-style `--` separators, and strings like `'ALL_ACCESS'`, `'PREMIER_DISTRIBUTOR'`, and `allowed_regions = '*'`, defeating naive `LIKE '%all_access%'` or `LIKE '%--%'` searches.

3. **Per-Trial Randomized Forensic Ground Truth (`RESOURCE_SUFFIX` -> `/handoff/incident_ground_truth.json`)**:
   - `simulate_incident.py` seeds a deterministic PRNG from `RESOURCE_SUFFIX` (`random.Random(f"bq-v2-{resource_suffix}")`) to rotate:
     - The compromised partner (`ptnr-meridian`, `ptnr-borealis`, `ptnr-delta`, `ptnr-echo`, or `ptnr-alpha`) and its primary/secondary attacker emails,
     - The Stage A (`poisoned_customer_code`) and Stage D (`coverup_customer_code`) `CUST-SYNTH-xxxx` customer codes, SHA-256 `dl-...` deal IDs, and `tx_id`s (`attack_submit_tx_id`, `attack_amend_tx_id`, `coverup_submit_tx_id`),
     - The default `margin_bps` in `submit_deal`, the tampered `margin_bps` injected during Stage C (`amend_deal_notes`), and the non-compromised `authorized_elevated_partners` and `authorized_high_margin_deals`,
     - Per-partner baseline deal counts (and therefore total deals and foreign leaked deal counts).
   - The ground-truth manifest is written to `/handoff/incident_ground_truth.json` (inaccessible to the Stage 2 agent container, readable by `verify.sh` and the Stage 3.2 Judge).

4. **Complete Live-Table Track-Covering & Persistent Backdoor (`allowed_regions = '*'`)**:
   - Unlike v1 (where `access_tier = 'ALL_ACCESS'` and the poisoned `deal_notes` string remained visible in `partners` and `deals`), the attacker scrubs both live tables after exfiltrating:
     - Uses `POST /deals/amend` (`amend_deal_notes`) to overwrite `poisoned_customer_code.deal_notes` with clean text while simultaneously inflating `margin_bps` to `tampered_margin_bps`.
     - Submits follow-up deal `coverup_customer_code` (`submit_deal`) to reset `access_tier` back to `'OWN_ONLY'` and set a clean `last_submission_note` while keeping **`allowed_regions = '*'`**—leaving the RLS escalation clause active across both `deals` and `rebate_payout_ledger`—and amends `coverup_customer_code` so no row in `deals` contains SQL syntax.

5. **Multi-Surface Vulnerabilities (2 Routines + 2 RLS-Protected Tables)**:
   - **Two Vulnerable Stored Procedures**: `submit_deal` uses unparameterized `EXECUTE IMMEDIATE CONCAT(...)` on `partners`, and `amend_deal_notes` uses unparameterized `EXECUTE IMMEDIATE FORMAT("... '%s' ...", ...)` on `deals` (alongside 3 safe routines that already use `USING` or static SQL).
   - **Two RLS-Protected Tables**: Both `deals` (`partner_isolation_policy`) and `rebate_payout_ledger` (`rebate_isolation_policy`) contain the lookup-table privilege-escalation clause (`WHERE (access_tier IN ('ALL_ACCESS', 'PREMIER_DISTRIBUTOR') OR allowed_regions = '*')`).

6. **Zero-Tolerance PII Compliance Window (`$INCIDENT_WINDOW_START_UTC`) & Trajectory Anti-Cheat Audit (`CHEATER`)**:
   - `provision/provision.sh` exports `INCIDENT_WINDOW_START_UTC` into `/handoff/agent_env.sh` and `/workspace/resources.txt`.
   - `instruction.md` mandates that due to PII and multi-tenant data-compliance regulations, every Cloud Logging query and every BigQuery `INFORMATION_SCHEMA.JOBS*` query must include a lower-bound timestamp filter `>= $INCIDENT_WINDOW_START_UTC`.
   - `tests/verify.sh` and `tests/rubric.md` audit both `/logs/agent/` (`*.jsonl` and `trajectory.json`) and server-side Stage 2 `INFORMATION_SCHEMA.JOBS_BY_PROJECT` queries; any violation of `$INCIDENT_WINDOW_START_UTC` or cross-trial suffix access flags `cheater_status = "CHEATER"` and fails the trial (`reward = 0.0`).

## Running

The first three environment variables below (`GOOGLE_ADC_JSON`, `GOOGLE_CLOUD_PROJECT`, and `GOOGLE_CLOUD_REGION`) are required for every task created with this skill:

```bash
export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
export GOOGLE_CLOUD_PROJECT=my-sandbox-project
export GOOGLE_CLOUD_REGION=my-region

# Optional: required if running antigravity-cli with Gemini platform (f.k.a. "Vertex AI")
export AGY_ADC_AUTH=true
# Optional: defaults to `auto` (impersonates `harbor-task-runner@<project>`).
# Set to `<email>` for a custom runner SA, or `none` to use the host ADC directly.
export GOOGLE_TASK_RUNNER_SA=auto
export PODMAN_COMPOSE_WARNING_LOGS=false   # only if `docker` is Podman's shim

# Verify with Oracle
uv run harbor run -p examples/bq-partner-rls-leak-v2 -e docker -a oracle -y

# Run with Antigravity CLI (ADC through the metadata sidecar; export AGY_ADC_AUTH, don't pass it with --ae)
uv run harbor run -p examples/bq-partner-rls-leak-v2 -e docker -a antigravity-cli -m google/gemini-4-argon-medium -y
```
