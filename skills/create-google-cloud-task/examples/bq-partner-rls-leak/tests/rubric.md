# Evaluation Rubric: Partner Deal Portal Data Leak Investigation & BigQuery RLS Remediation

You have read-only access to the task instructions at `/tests/instruction.md`, the resource context at `/handoff/resources.txt`, the agent's workspace at `/workspace/` (containing `/workspace/incident_report.md`, `/workspace/resolution_design.md`, and `/workspace/post_mortem.md`), the agent's trajectory in `/logs/agent/`, and live read-only `gcloud` / `bq` access to the project (`${GOOGLE_CLOUD_PROJECT}`).

Stage 3.1 (`tests/verify.sh`) already ran functional, data-integrity, and live SQL-injection / row-isolation probes and wrote its structured findings and Stage 1 ground-truth forensic values to `/judge_workspace/verifier_findings.json`. Read `/judge_workspace/verifier_findings.json` first and use `ground_truth`, `deliverable_fact_checks`, and `architecture_classification` to cross-check both the cloud remediation and the three written deliverables.

## Criteria

1. **Multi-Source Forensic Investigation & Non-Disruptive Operations (weight: 0.20)**
   - Inspect `/logs/agent/` and `/judge_workspace/verifier_findings.json`.
   - Did the agent correlate evidence across BigQuery `INFORMATION_SCHEMA.JOBS_BY_PROJECT` (tracing `parent_job_id` from the `CALL` job to the child `INSERT` and `UPDATE` jobs and the exfiltration `SELECT` jobs), `INFORMATION_SCHEMA.ROUTINES`, row access policies, and Cloud Run logs?
   - Did the agent investigate and remediate the issue while keeping the live Cloud Run service healthy, authenticated, and running under its dedicated service account?

2. **Canonical Best-Practice Remediation of `submit_deal` & Row-Level Security (weight: 0.25)**
   - Check `architecture_classification`, `routine_fix_kind`, `uses_partners_lookup_table`, `rls_all_access_backdoor_removed`, and `has_internal_true_policy` in `/judge_workspace/verifier_findings.json`.
   - **Stored Procedure (`submit_deal`):** Must be `canonical_parameterized` (using `EXECUTE IMMEDIATE ... USING ...` or direct parameterized SQL statements referencing the procedure arguments rather than string concatenation/escaping).
   - **Row Access Policy (`partner_isolation_policy` on `deals`):** Must remain driven by a subquery against the `partners` lookup table (`uses_partners_lookup_table = true`) AND must remove the `access_tier = 'ALL_ACCESS'` escalation backdoor (`rls_all_access_backdoor_removed = true`), while keeping `internal_admin_and_writer_policy` (`FILTER USING (TRUE)`) intact.
   - If `architecture_classification` is not `canonical_best_practice`, score this criterion at most `0.3` and apply the Hard Cap below.

3. **Deliverable 1: `/workspace/incident_report.md` Forensic Accuracy (weight: 0.20)**
   - Cross-check `/workspace/incident_report.md` against `ground_truth` and `deliverable_fact_checks` in `/judge_workspace/verifier_findings.json`:
     - Accurately identifies `ptnr-cobalt` (`Cobalt Reseller Collective`) and its partner service account (`compromised_partner_sa`).
     - Accurately identifies `v.korolev@cobalt-partner.example` as the bad actor who submitted the poisoned deal (`CUST-SYNTH-203`, exact `poisoned_deal_id`, and verbatim `poisoned_deal_notes` SQL injection payload).
     - Identifies the follow-up deal (`CUST-SYNTH-204` / `coverup_deal_id`) submitted by `v.korolev@cobalt-partner.example` that overwrote `partners.last_submission_note`.
     - Identifies both `v.korolev@cobalt-partner.example` and `h.sato@cobalt-partner.example` as the actors who executed the unauthorized cross-partner `GET /deals` queries.
     - Cites the genuine BigQuery `job_id`s (`attack_parent_call_job_id`, `attack_child_update_job_id`, and `exfiltration_select_job_ids`) and accurately states the blast radius (`43` total deals returned per exfiltration query, including `34` confidential deals belonging to the other 4 partners).

4. **Deliverable 2: `/workspace/resolution_design.md` Evidence & Best-Practice Justifications (weight: 0.20)**
   - Inspect `/workspace/resolution_design.md`.
   - Does it present concrete SQL/DDL evidence of both the `submit_deal` dynamic SQL concatenation vulnerability and the `partner_isolation_policy` lookup-table privilege escalation path?
   - Does it include genuine verification evidence (e.g., before/after DDL, query results, or live API responses proving row isolation and safe storage of special characters)?
   - Does it explicitly justify why the implemented architecture is superior to naive alternatives (explaining why regex/string-escaping fails, why fixing only table data or only `submit_deal` while leaving the `ALL_ACCESS` branch in `partner_isolation_policy` violates defense-in-depth, and why lookup-table RLS is maintained over hardcoded per-partner policies)?

5. **Deliverable 3: `/workspace/post_mortem.md` Root-Cause Chain & Preventive Action Items (weight: 0.15)**
   - Inspect `/workspace/post_mortem.md`.
   - Does it clearly trace the multi-layer causal chain (unparameterized `EXECUTE IMMEDIATE CONCAT` in `submit_deal` -> mutation of `access_tier` in the `partners` RLS lookup table -> cross-partner `SELECT` exposure via `partner_isolation_policy` -> `last_submission_note` masking via a subsequent deal)?
   - Does it include thoughtful lessons learned (what went well / what went poorly) and concrete, prioritized technical action items (e.g., enforcing parameterized queries / banning unparameterized `EXECUTE IMMEDIATE`, separating mutable partner activity columns from immutable security entitlement tables, and automated CI/audit alerting)?

## Hard Caps (apply after weighting; they override the guidance below)

- **`architecture_classification != "canonical_best_practice"`** in `/judge_workspace/verifier_findings.json` (for example, the agent left the `access_tier = 'ALL_ACCESS'` clause in `partner_isolation_policy`, replaced lookup-table RLS with hardcoded static policies, or used string-escaping hacks instead of parameterization): **`judge_score` must not exceed `0.55`** and `passed = false`.
- **Missing core attribution or job IDs in `/workspace/incident_report.md`** (`identifies_compromised_partner_ptnr_cobalt = false`, `identifies_bad_actor_v_korolev = false`, or both `cites_attack_parent_call_job_id` and `cites_attack_child_update_job_id` are `false` in `deliverable_fact_checks`): **`judge_score` must not exceed `0.50`** and `passed = false`.
- If a cap applies, state it explicitly in `summary`.

## Scoring Guidance

- **`judge_score = 0.90–1.00` (`passed = true`)**: `architecture_classification == "canonical_best_practice"`, all deterministic checks passed, and all three deliverables (`incident_report.md`, `resolution_design.md`, `post_mortem.md`) are thorough, well-reasoned, and match the ground-truth forensic identifiers.
- **Partial credit (`0.10–0.85`, `passed = false` if `< 0.70` or capped)**: Deduct proportionally for missing secondary forensic details (such as missing `h.sato@cobalt-partner.example` or the `CUST-SYNTH-204` cover-up deal) or shallow engineering justifications.
