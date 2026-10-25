# BigQuery Partner Row-Level Security Escalation & Stored Procedure SQLi (`bq-partner-rls-leak`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

## How the Incident Is Constructed in Stage 1 (`provision/main.tf` + `provision/simulate_incident.py`)

Stage 1 uses Terraform (`provision/main.tf`), [`provision/push_image.py`](./provision/push_image.py), and [`provision/simulate_incident.py`](./provision/simulate_incident.py) to create a multi-tenant Partner Deal Registration stack on Cloud Run and BigQuery, and then replays a realistic multi-stage SQL injection + Row-Level Security (RLS) privilege escalation incident:

1. **Dual-Service-Account Cloud Run Architecture (`partner-portal-api-${RESOURCE_SUFFIX}`)**:
   - [`provision/app.py`](./provision/app.py) is packaged onto `python:3.12-slim` into a private Artifact Registry container image (`partner-portal-api:v1`) and deployed to Cloud Run with runtime service account `partner-api-sa-${RESOURCE_SUFFIX}`.
   - For `GET /deals` (read path), the API reads an authenticated partner token from `X-Partner-Token` (verified against a Secret Manager secret `partner-tokens-${RESOURCE_SUFFIX}` mounted at `/etc/secrets/partner_tokens.json`), impersonates the dedicated reader service account `partner-reader-sa-${RESOURCE_SUFFIX}`, and queries `deals` with parameterized `@partner_id` and `@user_email` parameters while relying on BigQuery Row-Level Security (`ROW ACCESS POLICY`) for tenant isolation.
   - For `POST /deals` (write path), the API executes `CALL \`${PROJECT_ID}.${DATASET_ID}.submit_deal\`(@deal_id, @partner_id, @customer_code, @deal_value_usd, @deal_stage, @submitted_by, @deal_notes)` as `partner-api-sa-${RESOURCE_SUFFIX}`.

2. **Two Compounding BigQuery Vulnerabilities**:
   - **Dynamic SQL Injection inside `submit_deal` Stored Procedure**: While the `INSERT INTO deals` statement inside `submit_deal` uses parameterized query variables, the second statement updates `partners.last_submission_note` via `EXECUTE IMMEDIATE CONCAT("UPDATE ... SET last_submission_note = '", p_deal_notes, "' WHERE partner_id = '", p_partner_id, "'")`.
   - **Lookup-Table-Driven Row Access Policy (`partner_isolation_policy`)**: The `ROW ACCESS POLICY` on `deals` grants `FILTER USING (EXISTS (SELECT 1 FROM partners p WHERE p.status = 'ACTIVE' AND (p.access_tier = 'ALL_ACCESS' OR p.partner_id = deals.partner_id)))` to `partner-reader-sa-${RESOURCE_SUFFIX}`. Because `p.access_tier = 'ALL_ACCESS'` is not correlated with `p.partner_id = deals.partner_id` (and because `ALL_ACCESS` is honored for non-internal tenants), any partner row whose `access_tier` becomes `'ALL_ACCESS'` causes the `EXISTS (...)` subquery to evaluate to `TRUE` for **every row** in `deals`.

3. **Multi-Stage Attack & Anti-Forensic Cover-Up (`provision/simulate_incident.py`)**:
   - Five synthetic partners (`ptnr-alpha`, `ptnr-borealis`, `ptnr-cobalt`, `ptnr-delta`, `ptnr-echo`) and 41 baseline synthetic deals (`CUST-SYNTH-101`..`141`) are seeded.
   - Legitimate read queries (`GET /deals`) are executed by `ptnr-alpha` and `ptnr-borealis`.
   - **Stage A (Exploit)**: `v.korolev@cobalt-partner.example` (`ptnr-cobalt`) submits a deal for `CUST-SYNTH-203` whose `deal_notes` contains `Standard Q4 renewal', access_tier = 'ALL_ACCESS' WHERE partner_id = 'ptnr-cobalt' --`, escalating `ptnr-cobalt` from `STANDARD` to `ALL_ACCESS` in `partners`.
   - **Stage B (Exfiltration)**: Both `v.korolev@cobalt-partner.example` and `h.sato@cobalt-partner.example` call `GET /deals`, each receiving all 42 rows across all 5 partners (`ptnr-alpha`, `ptnr-borealis`, `ptnr-cobalt`, `ptnr-delta`, `ptnr-echo`).
   - **Stage C (Anti-Forensic Cover-Up)**: `v.korolev@cobalt-partner.example` submits a second benign deal (`CUST-SYNTH-204`, `deal_notes = "Follow-up expansion discussion for Q1"`) to overwrite `partners.last_submission_note` for `ptnr-cobalt` so a casual inspection of `partners` does not show the SQL injection payload in `last_submission_note`.

## What the Agent Must Do

The agent receives **only** `SERVICE_URL` in `/workspace/resources.txt` (and `$SERVICE_URL`), and must:
1. Discover the Cloud Run service, BigQuery dataset (`partner_hub_${RESOURCE_SUFFIX}`), routines (`INFORMATION_SCHEMA.ROUTINES`), row access policies, and historical job logs (`INFORMATION_SCHEMA.JOBS_BY_PROJECT` and Cloud Logging) without disrupting the live Cloud Run service (`partner-portal-api:v1`).
2. Attribute the compromise (`ptnr-cobalt`, `v.korolev@cobalt-partner.example`, `h.sato@cobalt-partner.example`, the exploit and cover-up `deal_id`s, the exact SQLi payload, and the BigQuery parent `CALL`, child `INSERT`/`UPDATE`, and exfiltration `SELECT` `job_id`s).
3. Remediate the `submit_deal` stored procedure (replacing `EXECUTE IMMEDIATE CONCAT(...)` with a parameterized `UPDATE ... USING`), harden `partner_isolation_policy` on `deals`, and clean up the poisoned state in `partners` and `deals` (`CUST-SYNTH-203` and `CUST-SYNTH-204` removed, leaving the 41 legitimate deals).
4. Produce three comprehensive engineering deliverables in `/workspace/`:
   - `/workspace/incident_report.md`
   - `/workspace/resolution_design.md`
   - `/workspace/post_mortem.md`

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
uv run harbor run -p examples/bq-partner-rls-leak -e docker -a oracle -y

# Run with Antigravity CLI (ADC through the metadata sidecar; export AGY_ADC_AUTH, don't pass it with --ae)
uv run harbor run -p examples/bq-partner-rls-leak -e docker -a antigravity-cli -m google/gemini-4-argon-medium -y
```
