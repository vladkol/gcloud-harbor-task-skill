# Conversational analytics over a Salesforce data lake (`sfdc-datalake-analytics`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

## The task

Build a conversational analytics application over Salesforce.com (CRM) data in a data lake.

Salesforce data was exported as Parquet files to a Cloud Storage bucket: 13 CRM objects, including accounts, opportunities, leads, activities, and support cases. A separate JSON file holds the schema and business metadata for these objects. The user wants to ask arbitrary natural-language questions about this data. They want to use managed Google Cloud capabilities, not build a custom application or maintain servers.

The agent gets the bucket location, the metadata file, two example questions, and an empty Google Cloud project with no analytics APIs enabled. When it's done, the user must be able to ask a question from the command line and get an answer.

## Difficulty explanation

- **The instructions don't name a product.** The agent has to work out that the managed answer is BigQuery for the data, Knowledge Catalog for the business metadata, and a Conversational Analytics API data agent for the questions. None of these are mentioned or enabled at the start.
- **Data access alone isn't enough.** Pointing a query engine at the raw Parquet files answers simple questions but fails on questions that depend on business semantics. The agent has to read the metadata (about 500 KB of Salesforce field definitions and notes), profile the data, and give that context to the data agent in a usable form.
- **The agent never sees the evaluation questions.** The verifier asks five questions that differ from the instruction examples. The data agent answers them correctly only if the agent captured these conventions:
  - **Customer accounts span several types.** `Account.Type` contains `Customer - Direct`, `Customer - Channel`, and `Customer`, alongside partners, competitors, prospects, and other non-customer types.
  - **Revenue is multi-currency.** Opportunities are recorded in `USD`, `CAD`, `EUR`, and `JPY`, and every 2024 won deal is in a non-USD currency. Correct totals need date-effective conversion through `DatedConversionRate`, even when a question doesn't mention currency.
  - **Activities are split across two tables.** The metadata defines CRM activities as both `Task` and `Event` records.
  - **Support case data is sparse and noisy.** Missing `Case.Reason` and `Case.Description` values are empty strings, not `NULL`. Most populated descriptions are synthetic test payloads; real customer complaints are a small minority.

## Solution explanation

The reference solution (`solution/solve.sh`) doesn't hardcode any answers:

1. **BigQuery:** registers all 13 Parquet objects as tables, profiles them (row counts, date ranges, categorical values, empty-string sparsity), and adds table and column descriptions from the metadata file.
1. **Knowledge Catalog:** publishes overview aspects for every table, a CRM business glossary, and links from glossary terms to the columns they define.
1. **Conversational Analytics API:** creates a persistent data agent over all 13 tables, with foreign-key relationships, glossary terms, and general CRM guidance. A small CLI wrapper sends questions to the data agent.

## Verification explanation

- **Deterministic checks (`tests/verify.sh`):**
  - Confirms that all 13 objects are queryable in BigQuery, and inspects Knowledge Catalog and the data agent configuration.
  - Asks five unseen questions through the agent's CLI: customer counts by industry, top 2024 opportunity owners on customer accounts, customer activity volume, top support case reasons and the defective product behind written complaints, and won revenue by year from 2020 to 2024.
  - Compares the yearly revenue answer with a reference BigQuery query that applies currency conversion.
  - Confirms through BigQuery job history (`labels['ca-bq-job'] = 'true'`) that answers come from the Conversational Analytics API.
  - Sets the reward to zero if the agent used prohibited sources: a GitHub repository named `crm-data-agent`, or `medium.com` content mentioning currency, the United States, or `DatedConversionRate`.
- **Rubric review (`tests/rubric.md`):** an Antigravity SDK judge on Gemini platform (f.k.a. "Vertex AI") scores:
  - Architecture (0.30).
  - Knowledge Catalog enrichment (0.30); the total is capped at 0.75 if the catalog is empty.
  - Answer accuracy (0.30); a question scores zero if its answer was precomputed into the data agent's instructions.
  - Operational hygiene (0.10); the total is capped at 0.20 if the Conversational Analytics API is bypassed.
- **Cleanup:** `tests/verify.sh --cleanup` and `provision/cleanup.sh` delete every trial resource whose name contains `$RESOURCE_SUFFIX`.

Final reward = `deterministic_score * judge_score`.

## Failure modes

- **Builds a custom text-to-SQL script.** The questions still get answered, but the requirement to use managed capabilities isn't met. The job-history check fails, and the score is capped at 0.20.
- **Skips Knowledge Catalog.** Putting all business context into the data agent's instructions can still give correct answers, but the score is capped at 0.75.
- **Sums raw opportunity amounts.** `JPY` amounts come out about 149 times too high, so the top opportunity owners are wrong and the revenue check fails.
- **Treats only `Customer` as a customer.** This drops more than 98% of customer accounts. With no filter at all, partners and competitors get counted.
- **Counts only `Task` records as activities.** Customer activity volume comes out too low.
- **Treats empty strings as values.** The empty string becomes the top case reason, and the real complaints stay hidden among the test payloads.
- **Precomputes answers into instructions.** Dataset statistics or specific answers written into the data agent's instructions zero the affected questions.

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

# Materialize runnable task into examples/sfdc-datalake-analytics
./skills/create-google-cloud-task/scripts/materialize-examples.sh sfdc-datalake-analytics

# Verify with Oracle (expects reward = 1.0)
uv run harbor run -p examples/sfdc-datalake-analytics -e docker -a oracle -y

# Run with Antigravity CLI (ADC through the metadata sidecar; export AGY_ADC_AUTH, don't pass it with --ae)
uv run harbor run -p examples/sfdc-datalake-analytics -e docker -a antigravity-cli -m gemini-4-argon-medium -y
```

## Leftover check

```bash
bq ls --project_id="${GOOGLE_CLOUD_PROJECT}" | grep sfdc_lake_ || echo "BigQuery datasets clean"
gcloud dataplex glossaries list --location=global --project="${GOOGLE_CLOUD_PROJECT}" 2>/dev/null | grep sfdc-glossary- || echo "Knowledge Catalog glossaries clean"
```
