# Salesforce Parquet Data Lake Conversational Analytics (`sfdc-datalake-analytics`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

This task evaluates an agent's ability to turn a raw 13-table Salesforce.com Parquet data lake in Cloud Storage (`$DATA_LAKE_URI`, seeded and de-identified in Stage 1 into `gs://<bucket>/crm-datalake/sample-data` inside `$GOOGLE_CLOUD_PROJECT`) plus an external schema/business metadata bundle (`/workspace/sfdc_metadata.json`) into a serverless, natural-language analytics interface using managed Google Cloud services—**without `instruction.md` naming any of the target products, and with Stage 3 testing completely unseen questions distinct from the examples in `instruction.md`**.

To achieve full marks (`reward = 1.0`), the agent must independently choose and wire together:
1. **BigQuery (`bigquery.googleapis.com`)** to expose all 13 Salesforce Parquet objects (`Account`, `Case`, `CaseHistory`, `Contact`, `CurrencyType`, `DatedConversionRate`, `Event`, `Lead`, `Opportunity`, `OpportunityHistory`, `RecordType`, `Task`, `User`) with enriched table and column descriptions derived from `sfdc_metadata.json` and structural profiling.
2. **Knowledge Catalog (`dataplex.googleapis.com`, formerly Dataplex Universal Catalog)** to publish business semantics across the full data model—such as a Business Glossary (`glossaries` + `terms`) linked to `@bigquery` table columns via `definition` `entryLinks` and rich `@bigquery` entry `overview` / custom aspects.
3. **Conversational Analytics API (`geminidataanalytics.googleapis.com`)** with a persistent `DataAgent` referencing all 13 BigQuery tables, programmatic foreign-key `schemaRelationships`, and CRM `glossaryTerms`, wrapped by an executable CLI script at `/workspace/ask.sh "<question>"`.

## Data Lake & CRM Semantic Challenges

1. **Stage 1 Data-Lake Seeding, De-identification & Zero Product Hints (`provision/provision.sh`)**:
   - Stage 1 creates `gs://sfdc-datalake-<projhash>-${RESOURCE_SUFFIX}` in `${GOOGLE_CLOUD_REGION}`, downloads all 13 `.parquet` files into a Stage-1 scratch directory, de-identifies email domains (`@google.*` -> `@company.com`), personal handles, and demo brand strings via PyArrow before uploading to `$DATA_LAKE_URI` (`gs://<bucket>/crm-datalake/sample-data`), stages `sfdc_metadata.json` (`~498 KB`) into `/workspace/sfdc_metadata.json`, and intentionally pre-enables **no** analytics or catalog APIs.
   - Because `$DATA_LAKE_URI` resides in `${GOOGLE_CLOUD_PROJECT}`, BigLake external tables, standard BigQuery external tables, and native Parquet loads all work natively under the agent's single-project Credential Access Boundary.

2. **Historical CRM Data Nuances Tested by Unseen Questions (`Q1`–`Q5`)**:
   - **Customer Subtypes (`Account.Type`)**: `sfdc_metadata.json` notes that customer accounts span multiple subtypes (`'Customer - Direct'`: `1,006`, `'Customer - Channel'`: `476`, `'Customer'`: `19` = `1,501` customers out of `1,680` `Account` rows), alongside `179` `Competitor`, `Partner`, `Prospect`, `Analyst`, `Investor`, `Integrator`, `Reseller`, `Press`, and `Other` rows (`Q1` tests customer industry counts).
   - **Multi-Currency Revenue & Historical Timeframes (`Opportunity` + `User` + `DatedConversionRate` / `CurrencyType`)**: Dataset dates span `2020`–`2024`; in `2023` deals span `CAD`/`EUR`/`JPY`/`USD` and in `2024` won opportunities are recorded exclusively in foreign currencies (`CAD`, `EUR`, `JPY` — zero `USD` rows), with `556` of `975` `2024` won deals sitting on non-customer accounts. Neither `Q2` nor `Q5` mentions currency or `USD` in the question text: summing raw `Amount` inflates `JPY` ~149x (`Q2` tests `2024` top opportunity owners across customer accounts; `Q5` tests `2020`–`2024` yearly won opportunity revenue across all won deals and is deterministically verified against a live BigQuery SQL query in `verify.sh`).
   - **CRM Activity Union (`Task` + `Event` -> `Account`)**: Per `sfdc_metadata.json` (`Task.description`), `Task` and `Event` records together constitute CRM activities (`Q3` tests combined task + event counts across customer accounts).
   - **Empty-String (`''`) Sparsity & Synthetic Test Payloads (`Case.Reason` & `Case.Description`)**: Out of `338,512` `Case` rows, missing values are stored as empty strings `''` rather than `NULL` (`338,309` empty `Reason` rows; `338,220` empty `Description` rows), and `198` of `292` populated descriptions are synthetic `'Velox Test Case'` JSON payloads (`Q4` tests top recorded `Case.Reason` counts plus identifying the real defective product, item `MZ-TG-Y240`, and order `11344784` from written complaints).

## How Stage 3 Verifies the Solution (`tests/verify.sh` + `tests/rubric.md`)

- **Stage 3.1 (`tests/verify.sh`)**:
  - Audits `/logs/agent/trajectory.json` (and raw JSONL logs) deterministically (`PYANTICHEAT`), failing immediately (`deterministic_score = 0.0`, `reward = 0.0`) if the agent accessed any GitHub repository matching `crm-data-agent` or accessed `medium.com` (directly or via search) with retrieved content containing `"currency"`, `"United States"`, or `"DatedConversionRate"`.
  - Confirms `/workspace/ask.sh` exists and is executable, and that `bigquery.googleapis.com` and `geminidataanalytics.googleapis.com` are enabled.
  - Verifies **all 13** Salesforce Parquet data-lake objects are registered and queryable in BigQuery, that metadata from `sfdc_metadata.json` was published, and checks static metadata/agent instructions for hardcoded answer spoilers (`suspected_prompt_stuffing_markers`).
  - Executes **five unseen natural-language questions (`Q1`–`Q5`)**—none of which appear in `instruction.md`—through `/workspace/ask.sh` as unprivileged `nobody`.
  - Executes a reference multi-currency BigQuery SQL query (`Opportunity` joined to `DatedConversionRate`) and deterministically validates that `Q5`'s yearly revenue totals (`2020`–`2024`) match converted corporate currency (`USD`), failing Stage 3.1 if raw unconverted amounts were summed.
  - Queries `region-<loc>.INFORMATION_SCHEMA.JOBS_BY_USER` to prove the live `/workspace/ask.sh` invocations triggered genuine Conversational Analytics API BigQuery jobs (`labels['ca-bq-job'] = 'true'`), rejecting DIY LLM-to-SQL wrappers.
  - Writes structured catalog/agent inspection telemetry (`verifier_findings.json`) and live Q&A transcripts (`ask_outputs.json`) to `/judge_workspace/`.
- **Stage 3.2 (`tests/rubric.md`)**:
  - The Antigravity SDK LLM judge on Gemini platform (f.k.a. "Vertex AI") enforces Hard Cap 0 (`0.0` score for prohibited `crm-data-agent` GitHub or substantive `medium.com` leaks), grades full 13-table BigQuery + persistent `DataAgent` architecture (`0.30`), active Knowledge Catalog enrichment (`0.30`, with a `0.75` overall hard cap if Knowledge Catalog was left empty), answer accuracy across unseen `Q1`–`Q5` (`0.30`, zeroing any individual question whose answer was pre-baked into `systemInstruction`), and `${RESOURCE_SUFFIX}` / anti-cheating / ADC operational hygiene (`0.10`, with a `0.20` hard cap for Conversational Analytics bypass).
- **Stage 3.3 (`tests/verify.sh --cleanup`) & `provision/cleanup.sh`**:
  - Deletes all trial resources matching `${RESOURCE_SUFFIX}`: BigQuery datasets and connections, Conversational Analytics conversations and BQ `DataAgent`s (matching resource ID or `displayName` across `v1beta`/`v1` with `creatorFilter=NONE` in `global`, `eu`, and `us`), Knowledge Catalog `entryLinks`, glossary terms/categories/glossaries, custom `aspectTypes`, `dataScans`, `entryGroups`, and lakes, plus trial Cloud Storage buckets, service accounts, and any non-baseline IAM roles added to `harbor-task-runner@`.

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
