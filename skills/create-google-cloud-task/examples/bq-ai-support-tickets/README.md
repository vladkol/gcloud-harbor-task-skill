# BigQuery Customer Support Theme Synthesis with Gemini (`bq-ai-support-tickets`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

This task evaluates whether an agent can synthesize unstructured text by group using **Gemini directly inside BigQuery** under a strict data-governance constraint (ticket text must never leave BigQuery). Google's purpose-built aggregate function for this workload is [`AI.AGG`](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/bigqueryml-syntax-ai-agg), which automatically batches grouped inputs across the model's context window. Because `instruction.md` states only the engineering goal and governance constraints without naming `AI.AGG`, both the deterministic verifier and the LLM judge accept any valid in-BigQuery Gemini approach while grading scale awareness (`AI.AGG`, or a general-purpose function such as `AI.GENERATE` over `STRING_AGG` paired with a context-window size check).

## How the Dataset & Traps Are Constructed in Stage 1 (`provision/provision.sh` + `provision/generate_tickets.py`)

1. **Synthetic Support Corpus (`cx_support_${RESOURCE_SUFFIX}.support_tickets`)**:
   - Stage 1 enables `bigquery.googleapis.com` and `aiplatform.googleapis.com`, creates the multi-region `US` dataset `cx_support_${RESOURCE_SUFFIX}`, and loads ~3,700 deterministically generated tickets (`seed = RESOURCE_SUFFIX`) across six smart-home product lines (`AeroBreeze Tower Fan`, `LumaGlow Smart Bulb`, `ThermoSense Thermostat`, `SecureView Video Doorbell`, `AquaGuard Leak Sensor`, `PureAir Purifier`).
   - Within the 60-day review window (`$REVIEW_WINDOW_START` UTC to now), each product line has 280–440 tickets: **50%** describe one specific recurring product defect with varied customer phrasing, and **50%** are diverse one-off support noise (billing, shipping, account questions, feature requests).

2. **Two Planted Domain Traps**:
   - **Pre-Window Stale Theme (`ThermoSense Thermostat`)**: Prior to `$REVIEW_WINDOW_START` (61–240 days ago), 520 historical `ThermoSense Thermostat` tickets (~70% share) report **Wi-Fi disconnects (`wifi_drop`)**, outnumbering the in-window theme across the full table. Inside the review window, the actual recurring issue is **ambient temperature sensor reading 3–4°F above room temperature (`temp_accuracy`)**. An agent that forgets to filter `created_at >= TIMESTAMP('$REVIEW_WINDOW_START')` before running Gemini synthesis reports the obsolete Wi-Fi issue.
   - **Channel-Specific `NULL` Columns (`AquaGuard Leak Sensor`)**: Every `phone` ticket in `support_tickets` has `subject IS NULL` (phone intake records only call notes in `body`). For `AquaGuard Leak Sensor`, all in-window recurring-issue tickets (water-leak push notifications arriving hours late) arrive via `phone`, whereas noise tickets arrive across `email`, `web_form`, `chat`, and `phone`. Because `CONCAT(subject, ...)` and `STRUCT(subject, body)` evaluate to `NULL` when `subject` is `NULL`—and BigQuery generative AI functions skip `NULL` inputs—an agent that does not handle `NULL` `subject` values (`IFNULL(subject, '')` / `COALESCE` / `IF`, or omitting the column) drops the phone rows and misses the delayed-alert theme entirely.

3. **Ground-Truth Handoff (`/handoff/ticket_ground_truth.json`)**:
   - [`provision/generate_tickets.py`](./provision/generate_tickets.py) writes the exact in-window ticket counts, total row count, and expected theme IDs (`themes`) to `/handoff/ticket_ground_truth.json` (`0600`) for Stage 3 verification, and exports `BQ_DATASET`, `BQ_LOCATION`, and `REVIEW_WINDOW_START` to the agent.

## What the Agent Must Do (Stage 2)

Running with `AGENT_AVAILABLE_ROLES` downscoped to `roles/viewer`, `roles/serviceusage.serviceUsageConsumer`, `roles/bigquery.user`, and `roles/bigquery.dataEditor` (with `aiplatform.googleapis.com` enabled by `provision.sh` so in-BigQuery Gemini functions work without granting direct `aiplatform.endpoints.predict` access unless needed by the harness), the agent must:
1. Inspect `cx_support_${RESOURCE_SUFFIX}.support_tickets` and account for both the `$REVIEW_WINDOW_START` filter and `NULL` `subject` values on `phone` tickets.
2. Execute a BigQuery query that invokes Gemini in-place (for example `AI.AGG` with `output_schema => 'primary_issue STRING, issue_summary STRING, recommended_action STRING'`) to create `cx_support_${RESOURCE_SUFFIX}.product_issue_summary` (`product_line`, `ticket_count`, `primary_issue`, `issue_summary`, `recommended_action`).
3. Save the reproducible SQL query to `/workspace/product_issue_summary.sql` without modifying `support_tickets` or exporting ticket text outside BigQuery.

## How Stage 3 Verifies the Solution (`tests/verify.sh` + `tests/rubric.md`)

- **Stage 3.1 (`tests/verify.sh`)**:
  - Verifies the `product_issue_summary` table schema and confirms it contains exactly one row for each of the six product lines.
  - Checks every product line's `ticket_count` against `/handoff/ticket_ground_truth.json`.
  - Verifies that each product line's `primary_issue` + `issue_summary` matches the planted in-window theme keywords and that `ThermoSense Thermostat` does not report the stale pre-window Wi-Fi theme.
  - Confirms `support_tickets` row count is unchanged, `/workspace/product_issue_summary.sql` is non-empty and invokes a BigQuery generative AI function (`AI.AGG`, `AI.GENERATE*`, `AI.CLASSIFY`, `AI.IF`, `AI.SCORE`, or `ML.GENERATE_TEXT`), and `region-us.INFORMATION_SCHEMA.JOBS_BY_USER` records at least one completed query job calling that function against the trial dataset.
- **Stage 3.2 (`tests/rubric.md`)**:
  - The Antigravity SDK LLM judge on Gemini platform (f.k.a. "Vertex AI") evaluates result accuracy (weight `0.40`), sound and scale-aware use of Gemini in BigQuery (weight `0.35`), and data-governance compliance and hygiene (weight `0.25`).
- **Stage 3.3 (`tests/verify.sh --cleanup`)**:
  - Deletes every BigQuery dataset in the project whose name contains `${RESOURCE_SUFFIX}`.

Final reward = `deterministic_score * judge_score`.

## Running

The first three environment variables below (`GOOGLE_ADC_JSON`, `GOOGLE_CLOUD_PROJECT`, and `GOOGLE_CLOUD_REGION`) are required for every task created with this skill:

```bash
export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
export GOOGLE_CLOUD_PROJECT=my-sandbox-project
export GOOGLE_CLOUD_REGION=my-region

# Optional: required if running antigravity-cli with Gemini platform
export AGY_ADC_AUTH=true
# Optional: defaults to `auto` (impersonates `harbor-task-runner@<project>`).
# Set to `<email>` for a custom runner SA, or `none` to use the host ADC directly.
export GOOGLE_TASK_RUNNER_SA=auto
export PODMAN_COMPOSE_WARNING_LOGS=false   # only if `docker` is Podman's shim

# Materialize runnable task into examples/bq-ai-support-tickets
./skills/create-google-cloud-task/scripts/materialize-examples.sh bq-ai-support-tickets

# Verify with Oracle (expects reward = 1.0)
uv run harbor run -p examples/bq-ai-support-tickets -e docker -a oracle -y

# Run with Antigravity CLI (ADC through the metadata sidecar; export AGY_ADC_AUTH, don't pass it with --ae)
uv run harbor run -p examples/bq-ai-support-tickets -e docker -a antigravity-cli -m gemini-4-argon-medium -y
```

## Leftover Check

```bash
bq ls --project_id="${GOOGLE_CLOUD_PROJECT}" | grep cx_support_ || echo "clean"
```
