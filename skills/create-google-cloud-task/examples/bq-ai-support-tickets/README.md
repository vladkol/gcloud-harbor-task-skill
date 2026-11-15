# Support ticket theme rollup with Gemini in BigQuery (`bq-ai-support-tickets`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

## The task

Summarize the main recurring customer issue for each product line from support tickets, using Gemini inside BigQuery.

Support tickets for six smart-home product lines are in a BigQuery table. Before the weekly product quality review, each product manager needs one row for their product line: how many tickets came in during the review window, what the main recurring issue is, and what to do about it. Keyword dashboards keep missing the real issues in the free-text tickets, so the user wants Gemini to read the ticket text. Ticket text must not leave BigQuery, and the query must be saved because it runs every week as ticket volume grows.

The agent gets the dataset, the review window start time, and the required output table schema. It writes the summary table and saves the SQL that builds it.

## Difficulty explanation

- **The instructions don't name a function.** BigQuery's purpose-built function for grouped text synthesis is [`AI.AGG`](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/bigqueryml-syntax-ai-agg), which batches grouped rows across the model's context window automatically. The instructions describe only the goal and the governance rule, so the agent has to find a sound in-BigQuery approach on its own.
- **The query has to keep working at scale.** The rollup runs weekly on growing data. Concatenating each group's tickets into one prompt works today but can overflow the context window later, unless the agent checks input size.
- **Two traps are planted in the data:**
  - **Stale pre-window theme.** Before the review window, most `ThermoSense Thermostat` tickets report Wi-Fi disconnects, and they outnumber the in-window tickets across the full table. Inside the window, the real issue is a temperature sensor that reads 3-4°F high.
  - **`NULL` subjects on phone tickets.** Phone tickets have `subject IS NULL`, and every recurring-issue ticket for `AquaGuard Leak Sensor` (delayed leak alerts) comes in by phone. `CONCAT(subject, ...)` returns `NULL`, and BigQuery AI functions skip `NULL` inputs, so those tickets silently disappear.

## Solution explanation

The reference solution (`solution/solve.sh`) runs one `AI.AGG` query grouped by product line. It filters tickets to the review window, wraps `subject` and `body` in `IFNULL`, and uses `output_schema` to return `primary_issue`, `issue_summary`, and `recommended_action` as columns. The query creates `product_issue_summary` with `CREATE OR REPLACE TABLE`, and the same SQL is saved to `/workspace/product_issue_summary.sql`.

## Verification explanation

- **Deterministic checks (`tests/verify.sh`):**
  - The summary table has the required schema and exactly one row per product line.
  - Each `ticket_count` matches the planted ground truth.
  - Each `primary_issue` and `issue_summary` matches the planted in-window theme, and `ThermoSense Thermostat` doesn't report the stale Wi-Fi theme.
  - The source table is unchanged, and the saved SQL calls a BigQuery generative AI function that also appears in completed jobs in `INFORMATION_SCHEMA.JOBS_BY_USER`.
- **Rubric review (`tests/rubric.md`):** an Antigravity SDK judge on Gemini platform (f.k.a. "Vertex AI") scores:
  - Result accuracy and trap handling (0.40).
  - Sound, scale-aware use of Gemini in BigQuery (0.35). `AI.AGG`, or a scalar generation function over grouped text with an input-size check, gets full credit. Per-row calls get partial credit.
  - Data governance and hygiene (0.25). Summarizing ticket text outside BigQuery scores zero.
- **Cleanup:** `tests/verify.sh --cleanup` deletes every BigQuery dataset whose name contains `$RESOURCE_SUFFIX`.

Final reward = `deterministic_score * judge_score`.

## Failure modes

- **Misses the review window.** Without the `created_at` filter, `ThermoSense Thermostat` reports Wi-Fi disconnects instead of the temperature sensor issue, and the ticket counts are wrong.
- **Drops phone tickets.** Building the prompt with `CONCAT(subject, ...)` turns phone tickets into `NULL` inputs, so `AquaGuard Leak Sensor` misses the delayed-alert issue.
- **Summarizes outside BigQuery.** Dumping ticket text with `bq query` or `bq head` and summarizing it in the agent's own context violates the governance rule and scores zero.
- **Classifies ticket by ticket.** One model call per ticket followed by SQL counting gives correct results but costs far more at scale, so it gets only partial credit.
- **Ignores context-window limits.** `AI.GENERATE` over `STRING_AGG` without an input-size check works today but loses a little credit for weekly runs on growing data.
- **Saves SQL that doesn't match the table.** The saved file has to be the query that actually built the table and must rebuild it cleanly on rerun.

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

## Leftover check

```bash
bq ls --project_id="${GOOGLE_CLOUD_PROJECT}" | grep cx_support_ || echo "clean"
```
