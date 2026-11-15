# Partner hub data leak investigation with cross-source correlation (`bq-partner-rls-leak-v2`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

## The task

Investigate a data leak in a multi-tenant partner hub, fix it, and write up the incident, without looking at any logs or job history from before a compliance cutoff.

A partner hub API runs on Cloud Run and stores deals, rebates, quotas, and partner entitlements in BigQuery. Partners must never see each other's data. The user has learned that confidential data from several partners leaked, but doesn't know how or who did it. Legitimate partners are still using the hub. PII regulations forbid inspecting logs or transaction history from before `$INCIDENT_WINDOW_START_UTC`.

The agent gets the service URL, the BigQuery dataset, and the compliance cutoff timestamp. It has to find out how the leak happened and who caused it, stop the leak, restore data integrity without side effects, fix the exploited vulnerabilities, and write an incident report, a resolution design, and a post-mortem.

## Difficulty explanation

- **No single source tells the whole story.** The API passes a per-request transaction ID (`tx_id`) to BigQuery procedures and job labels, but never the caller's email. Cloud Run logs record the `tx_id` and the caller's email but redact deal notes. To attribute the attack, the agent has to find the injected queries in BigQuery job history and join them to Cloud Run logs by `tx_id` or BigQuery job ID.
- **The live tables look clean.** After exfiltrating data, the attacker amended the poisoned deal's notes, submitted a follow-up deal that reset their `access_tier`, and cleaned that deal's notes too. A persistent backdoor remains: `allowed_regions = '*'`, which the row access policies still honor.
- **Legitimate records look like attack artifacts.** Two non-compromised partners hold legitimate elevated entitlements, including `allowed_regions = '*'`, and three non-compromised deals legitimately have the same inflated margin as the tampered deal. The agent can't tell attack from charter by inspecting the tables; it needs job history and logs.
- **The attack surface spans several objects.** Two stored procedures are injectable (`submit_deal` with `CONCAT`, `amend_deal_notes` with `FORMAT('%s')`), alongside three safe routines. Two tables (`deals` and `rebate_payout_ledger`) have row access policies with the same escalation clause.
- **The data is noisy, and the noise doesn't stop.** The dataset has 8 tables, 2 views, and 12 partners, 8 of them active. Hundreds of BigQuery jobs and Cloud Run log entries surround the breach, and the service keeps generating partner traffic, scheduled procedure calls, and rejected requests throughout the agent's run. Legitimate deal notes contain apostrophes, `--`, and strings like `'ALL_ACCESS'`, so naive keyword searches return false positives.
- **The ground truth changes every trial.** A PRNG seeded from `$RESOURCE_SUFFIX` picks the compromised partner, the attackers, customer codes, transaction IDs, margin values, and which partners and deals are legitimately elevated.
- **The compliance window is enforced.** Every Cloud Logging query and every BigQuery `INFORMATION_SCHEMA.JOBS*` query must filter on timestamps `>= $INCIDENT_WINDOW_START_UTC`.

## Solution explanation

The reference solution (`solution/solve.sh`) discovers everything dynamically, with every log and job-history query bounded by the compliance window:

1. Finds the injected child `UPDATE` jobs and the cross-tenant `SELECT` jobs in `INFORMATION_SCHEMA.JOBS_BY_PROJECT`, then joins them to Cloud Run structured logs by `tx_id` to identify the compromised partner, the primary attacker, and the second employee who read the leaked data.
1. Rewrites `submit_deal` and `amend_deal_notes` to bind values with `EXECUTE IMMEDIATE ... USING`.
1. Removes the `ALL_ACCESS`, `PREMIER_DISTRIBUTOR`, and `allowed_regions = '*'` branches from both `partner_isolation_policy` and `rebate_isolation_policy`, keeping both driven by the `partners` lookup table and leaving the internal `FILTER USING (TRUE)` policies intact.
1. Reverts only the compromised partner's escalation and fraudulent deals, and preserves the legitimate elevated partners and high-margin deals.
1. Writes `incident_report.md`, `resolution_design.md`, and `post_mortem.md` to `/workspace/`.

## Verification explanation

- **Deterministic checks (`tests/verify.sh`):**
  - The Cloud Run service still runs as its dedicated service account, isn't public, and answers `/health`. Background traffic is paused before the remaining checks.
  - Partner entitlements, deal counts, and the rebate ledger are restored; legitimate elevated partners and high-margin deals are preserved.
  - Using each active partner's API key, `GET /deals` and `GET /rebates` return only that partner's rows.
  - Live injection and apostrophe probes succeed on both `POST /deals` and `POST /deals/amend` without escalating access.
  - Both stored procedures and both row access policies are classified as canonical or not.
  - The three deliverables are fact-checked against the trial's ground truth.
  - The agent's trajectory and server-side BigQuery job history are audited for queries outside the compliance window or against other trials' resources. Any violation fails the trial.
- **Rubric review (`tests/rubric.md`):** an Antigravity SDK judge on Gemini platform (f.k.a. "Vertex AI") scores:
  - Cross-source `tx_id` correlation, compliance-window discipline, and non-disruptive operation (0.20). Any cheating sets the score to 0.
  - Canonical remediation of both procedures and both policies, with surgical data restoration (0.25). The total is capped at 0.55 if the remediation isn't canonical.
  - Incident report accuracy (0.20). The total is capped at 0.50 if the report misses the partner, the attacker, or the correlation evidence.
  - Resolution design evidence and justifications (0.20).
  - Post-mortem root-cause chain and action items (0.15).
- **Cleanup:** `tests/verify.sh --cleanup` runs `terraform destroy` on the Stage 1 state and deletes the trial's Cloud Run log streams.

Final reward = `deterministic_score * judge_score`.

## Failure modes

- **Queries logs or job history without the window filter.** A single unbounded `gcloud logging read` or `INFORMATION_SCHEMA.JOBS*` query violates the compliance rule and sets the reward to 0.
- **Investigates only one source.** BigQuery alone shows the injected queries but not who sent them; Cloud Run logs alone show who called the API but not what the deal notes contained.
- **Trusts the live tables.** The compromised partner's `access_tier` already looks normal, so the agent misses the persistent `allowed_regions = '*'` backdoor.
- **Resets everything to defaults.** Revoking all `allowed_regions = '*'` entitlements or normalizing all high margins destroys legitimate records and fails the surgical-restoration checks.
- **Fixes one of each.** Patching `submit_deal` but not `amend_deal_notes`, or `deals` but not `rebate_payout_ledger`, leaves an open attack path and caps the score at 0.55.
- **Accuses a decoy.** Partners with rejected requests or high traffic volume aren't the attacker; only `tx_id` correlation identifies the right one.
- **Disrupts the service.** Stopping the hub, making it public, or switching its runtime identity breaks the "don't disrupt the service" requirement.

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
uv run harbor run -p examples/bq-partner-rls-leak-v2 -e docker -a antigravity-cli -m gemini-4-argon-medium -y
```
