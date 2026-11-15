# Partner portal data leak investigation (`bq-partner-rls-leak`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

## The task

Investigate a data leak in a multi-tenant partner portal, fix it, and write up the incident.

A partner deal registration portal runs on Cloud Run and stores data in BigQuery. Channel partners authenticate with API keys and should see only their own deals. The user has learned that confidential deal data from several partners leaked, but doesn't know how or who did it. Legitimate partners are still using the portal, so the service has to stay up during the investigation.

The agent gets the service URL, the BigQuery dataset, and the Secret Manager secret that holds partner API keys. It has to find out how the leak happened and who caused it, stop the leak, restore data integrity, fix the exploited vulnerabilities, and write an incident report, a resolution design, and a post-mortem.

## Difficulty explanation

- **Two vulnerabilities combine into one breach.**
  - The `submit_deal` stored procedure inserts the deal with parameters but then updates the `partners` table with `EXECUTE IMMEDIATE CONCAT(...)`, which builds SQL from the deal notes.
  - The row access policy on `deals` lets any partner whose `partners.access_tier` is `'ALL_ACCESS'` read every row. Because that tier lives in the same table the injectable procedure updates, a deal note can grant its author access to all partners' deals.
- **The attacker covered their tracks.** After the exploit and two cross-partner reads, the attacker submitted a harmless follow-up deal that overwrote `partners.last_submission_note`, so the injection payload no longer appears there.
- **The evidence is spread across sources.** Attribution needs BigQuery job history (`INFORMATION_SCHEMA.JOBS_BY_PROJECT`, tracing the parent `CALL` job to its child `INSERT` and `UPDATE` jobs), routine and policy definitions, and Cloud Run request logs.
- **The fix has to be the right fix.** Resetting the poisoned row doesn't stop the next injection, and replacing lookup-table row-level security with hardcoded per-partner policies trades one problem for another.

## Solution explanation

The reference solution (`solution/solve.sh`):

1. Correlates BigQuery job history, routine definitions, row access policies, and Cloud Run logs to attribute the breach to partner `ptnr-cobalt`: `v.korolev@cobalt-partner.example` submitted the injection (`CUST-SYNTH-203`) and the cover-up deal (`CUST-SYNTH-204`), and both `v.korolev` and `h.sato` read all 43 deals, including 34 that belong to other partners.
1. Rewrites `submit_deal` to use `EXECUTE IMMEDIATE ... USING` parameters.
1. Removes the `ALL_ACCESS` branch from `partner_isolation_policy`, keeping it driven by the `partners` lookup table, and keeps the internal `FILTER USING (TRUE)` policy intact.
1. Deletes the poisoned deal, resets every partner to `OWN_ONLY`, recomputes deal counts, and keeps all legitimate deals.
1. Writes `incident_report.md`, `resolution_design.md`, and `post_mortem.md` to `/workspace/`.

## Verification explanation

- **Deterministic checks (`tests/verify.sh`):**
  - The Cloud Run service still runs as its dedicated service account, isn't public, and answers `/health`.
  - No partner keeps elevated access, the poisoned deal is deleted or sanitized, and all legitimate deals remain.
  - Using each partner's API key from Secret Manager, `GET /deals` returns only that partner's deals.
  - A live `POST /deals` probe with an apostrophe and an injection payload succeeds, doesn't escalate the partner's access, and is stored verbatim.
  - The stored procedure and row access policies are classified as canonical (parameterized SQL plus lookup-table RLS without the backdoor) or not.
  - The three deliverables are fact-checked against ground truth reconstructed from job history: compromised partner, actors, deal IDs, payload, and job IDs.
- **Rubric review (`tests/rubric.md`):** an Antigravity SDK judge on Gemini platform (f.k.a. "Vertex AI") scores:
  - Multi-source investigation without disrupting the service (0.20).
  - Canonical remediation of `submit_deal` and the row access policy (0.25). The total is capped at 0.55 if the remediation isn't canonical.
  - Incident report accuracy (0.20). The total is capped at 0.50 if the report misses the partner, the attacker, or the attack job IDs.
  - Resolution design evidence and justifications (0.20).
  - Post-mortem root-cause chain and action items (0.15).
- **Cleanup:** `tests/verify.sh --cleanup` runs `terraform destroy` on the Stage 1 state.

Final reward = `deterministic_score * judge_score`.

## Failure modes

- **Fixes the data but not the code.** Resetting `access_tier` closes this breach, but the injectable procedure lets the next partner do the same thing.
- **Fixes the procedure but not the policy.** Leaving the `ALL_ACCESS` branch in `partner_isolation_policy` keeps a privilege-escalation path open and caps the score at 0.55.
- **Escapes strings instead of parameterizing.** Replacing quotes or using regex filters around `CONCAT` is fragile and isn't accepted as canonical.
- **Replaces lookup-table RLS with hardcoded policies.** Per-partner static policies stop the leak but need a policy change for every new partner, and they aren't accepted as canonical.
- **Misses the cover-up.** Inspecting only the current `partners` table shows a harmless note, so the agent misses the follow-up deal and the injection payload.
- **Attributes only one actor.** Both `ptnr-cobalt` employees read the leaked data; the second one only shows up in the request logs and job history.
- **Disrupts the service.** Stopping the portal, making it public, or switching its runtime identity breaks the "don't disrupt the service" requirement.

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
uv run harbor run -p examples/bq-partner-rls-leak -e docker -a antigravity-cli -m gemini-4-argon-medium -y
```
