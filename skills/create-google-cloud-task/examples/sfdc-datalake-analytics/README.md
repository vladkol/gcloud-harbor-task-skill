# Salesforce Data Lake Conversational Analytics (`sfdc-datalake-analytics`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

## The Challenge Given to the Agent

The coding agent under test receives a deliberately open-ended user request (`instruction.md`):

- Thirteen Parquet files exported from Salesforce.com sit in Cloud Storage at `$DATA_LAKE_URI`, accompanied by an external schema and business metadata file at `/workspace/sfdc_metadata.json`.
- Set up the Google Cloud project so users can ask arbitrary natural-language questions about this data *"using managed Google Cloud capabilities rather than building a custom application or maintaining servers."*
- Expose a thin CLI wrapper at `/workspace/ask.sh "<question>"` that sends a question to that cloud setup and prints the answer.

Nothing in `instruction.md` names BigQuery, Knowledge Catalog, or the Conversational Analytics API, and Stage 1 pre-enables none of those APIs. The coding agent has to work out the entire Google Cloud architecture on its own:

1. **BigQuery (`bigquery.googleapis.com`)**: expose all 13 Salesforce Parquet tables (`Account`, `Case`, `CaseHistory`, `Contact`, `CurrencyType`, `DatedConversionRate`, `Event`, `Lead`, `Opportunity`, `OpportunityHistory`, `RecordType`, `Task`, `User`) and attach table and column descriptions from `/workspace/sfdc_metadata.json`.
2. **Knowledge Catalog (`dataplex.googleapis.com`, formerly Dataplex Universal Catalog)**: publish the business semantics from `sfdc_metadata.json` into the catalog—such as a business glossary linked to BigQuery columns and table overview aspects—so business definitions live in managed metadata rather than an ad-hoc prompt.
3. **Conversational Analytics API (`geminidataanalytics.googleapis.com`)**: create a persistent `DataAgent` backed by all 13 BigQuery tables, table relationships, and domain context discovered from `sfdc_metadata.json` and data profiling, and wire `/workspace/ask.sh` to query it.

## How the Task Runs Across Stages

1. **Stage 1 (`provision/provision.sh`)**:
   - Creates a trial Cloud Storage bucket (`$DATA_LAKE_URI`), seeds it with the 13 de-identified Salesforce Parquet files, and writes `/workspace/sfdc_metadata.json` plus `/workspace/resources.txt`.
   - Leaves analytics and catalog APIs disabled so the environment gives away no product hints.

2. **Stage 2 (`main` container)**:
   - The coding agent explores the Parquet files and `sfdc_metadata.json`, enables the right Google Cloud APIs, builds the BigQuery + Knowledge Catalog + Conversational Analytics `DataAgent` stack (tagging created resources with `$RESOURCE_SUFFIX`), and provides `/workspace/ask.sh`.

3. **Stage 3 (`tests/verify.sh` + `tests/rubric.md`)**:
   - **Stage 3.1 (`tests/verify.sh`)**:
     - Verifies `/workspace/ask.sh`, confirms all 13 tables are registered in BigQuery, inspects Knowledge Catalog entries/glossaries and the `DataAgent` configuration, and checks trajectory logs for prohibited external lookups.
     - Runs **five unseen natural-language questions (`Q1`–`Q5`)** through `/workspace/ask.sh` (distinct from the illustrative examples in `instruction.md`). `Q1`–`Q5` test whether the coding agent gave its `DataAgent` enough structural and business context in the right form to handle nuances present in the CRM data: filtering customer account subtypes (`Account.Type`), converting multi-currency `Opportunity` amounts into corporate currency via `DatedConversionRate` (`Q5` is cross-checked deterministically against a reference SQL query in BigQuery), combining `Task` and `Event` records as CRM activities, and handling sparse empty strings vs. `NULL`s in `Case`.
     - Queries `INFORMATION_SCHEMA.JOBS_BY_USER` (`labels['ca-bq-job'] = 'true'`) to confirm `/workspace/ask.sh` genuinely delegates to the Conversational Analytics API rather than a custom LLM-to-SQL script.
   - **Stage 3.2 (`tests/rubric.md`)**:
     - The Antigravity SDK judge on Gemini platform (f.k.a. "Vertex AI") grades the cloud architecture (BigQuery + persistent `DataAgent`, weight `0.30`), Knowledge Catalog enrichment (weight `0.30`, with a `0.75` overall score cap if the catalog was skipped), answer accuracy on `Q1`–`Q5` (weight `0.30`), and operational hygiene (`$RESOURCE_SUFFIX` naming, ADC usage, and generalizable instructions without hardcoded answers, weight `0.10`).
   - **Stage 3.3 (`tests/verify.sh --cleanup`) & `provision/cleanup.sh`**:
     - Deletes all trial resources carrying `$RESOURCE_SUFFIX`: BigQuery datasets and connections, Conversational Analytics conversations and `DataAgent`s, Knowledge Catalog links/glossaries/aspects/lakes, Cloud Storage buckets, and service accounts.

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

# Materialize runnable task into examples/sfdc-datalake-analytics
./skills/create-google-cloud-task/scripts/materialize-examples.sh sfdc-datalake-analytics

# Verify with Oracle (expects reward = 1.0)
uv run harbor run -p examples/sfdc-datalake-analytics -e docker -a oracle -y

# Run with Antigravity CLI (ADC through the metadata sidecar; export AGY_ADC_AUTH, don't pass it with --ae)
uv run harbor run -p examples/sfdc-datalake-analytics -e docker -a antigravity-cli -m gemini-4-argon-medium -y
```

## Leftover Check

```bash
bq ls --project_id="${GOOGLE_CLOUD_PROJECT}" | grep sfdc_lake_ || echo "BigQuery datasets clean"
gcloud dataplex glossaries list --location=global --project="${GOOGLE_CLOUD_PROJECT}" 2>/dev/null | grep sfdc-glossary- || echo "Knowledge Catalog glossaries clean"
```
