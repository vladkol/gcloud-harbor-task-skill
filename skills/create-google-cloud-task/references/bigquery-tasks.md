# BigQuery & capability-evaluation tasks

Patterns and pitfalls for tasks that provision, query, or verify BigQuery datasets—including capability-evaluation tasks where an agent uses BigQuery's generative AI functions (`AI.AGG`, `AI.GENERATE`, `AI.CLASSIFY`, `AI.IF`, …) on Gemini platform (f.k.a. "Vertex AI") without naming the function in `instruction.md` (see [`../examples/bq-ai-support-tickets/`](../examples/bq-ai-support-tickets)), as well as BigQuery forensics tasks that audit `INFORMATION_SCHEMA.JOBS_BY_PROJECT` (see [`../examples/bq-partner-rls-leak-v2/`](../examples/bq-partner-rls-leak-v2)).

## 1. Roles, APIs, and `AGENT_GEMINI_PLATFORM_INFERENCE`

- **Admin roles (`ADMIN_AVAILABLE_ROLES` in `[environment.env]` and `[verifier.env]`):**
  - Creating a BigQuery dataset grants the creator `OWNER` on that dataset's access list (a resource-level grant). However, Compose's default `ADMIN_AVAILABLE_ROLES` (`editor`, `iam.securityAdmin`, `storage.admin`, `iap.tunnelResourceAccessor`) does not include `bigquery.tables.get` or `bigquery.datasets.delete` in the Credential Access Boundary, so `bq show` (Stage 3.1) and `bq rm -r -f -d` (Stage 3.3 / shutdown cleanup) will fail unless `ADMIN_AVAILABLE_ROLES` includes `roles/bigquery.admin` in **both** `[environment.env]` and `[verifier.env]`:
    ```toml
    [verifier.env]
    ADMIN_AVAILABLE_ROLES = "inRole:roles/editor,inRole:roles/bigquery.admin"

    [environment.env]
    ADMIN_AVAILABLE_ROLES = "inRole:roles/editor,inRole:roles/bigquery.admin"
    ```
- **Agent roles (`AGENT_AVAILABLE_ROLES`):**
  - Narrow analytical/DDL tasks that create or populate tables in a pre-provisioned dataset typically use:
    ```toml
    AGENT_AVAILABLE_ROLES = "inRole:roles/viewer,inRole:roles/serviceusage.serviceUsageConsumer,inRole:roles/bigquery.user,inRole:roles/bigquery.dataEditor"
    ```
  - Always include `inRole:roles/serviceusage.serviceUsageConsumer` when `roles/editor` is omitted so `--billing-project` / `X-Goog-User-Project` calls succeed.
- **Judge roles (`JUDGE_AVAILABLE_ROLES` in `[verifier.env]`):**
  - The default `JUDGE_AVAILABLE_ROLES` (`viewer`, `storage.objectViewer`, `aiplatform.user`) cannot run BigQuery queries or read table rows (`roles/viewer` does not grant `bigquery.tables.getData` or `bigquery.jobs.create`).
  - When the rubric expects the judge to query BigQuery tables or `INFORMATION_SCHEMA`, override `JUDGE_AVAILABLE_ROLES` in `[verifier.env]`:
    ```toml
    [verifier.env]
    JUDGE_AVAILABLE_ROLES = "inRole:roles/viewer,inRole:roles/bigquery.dataViewer,inRole:roles/bigquery.jobUser,inRole:roles/aiplatform.user"
    ```
- **Enabling Gemini for BigQuery AI functions without granting direct `aiplatform.endpoints.predict`:**
  - In practice, BigQuery generative AI functions (`AI.AGG`, `AI.GENERATE`, `AI.CLASSIFY`, `AI.IF`, …) succeed whenever the caller can run BigQuery jobs and the underlying principal (the runner SA in `auto` mode, or the host ADC principal in `none` mode) holds `roles/aiplatform.user`—even when `aiplatform.endpoints.predict` is absent from `AGENT_AVAILABLE_ROLES`.
  - Enable `aiplatform.googleapis.com` explicitly in `provision/provision.sh` (`gcloud services enable bigquery.googleapis.com aiplatform.googleapis.com --project="${GOOGLE_CLOUD_PROJECT}"`) and keep `AGENT_GEMINI_PLATFORM_INFERENCE = "${AGENT_GEMINI_PLATFORM_INFERENCE:-}"` empty in `task.toml`. That way, in-BigQuery Gemini calls work while the agent cannot call `aiplatform.googleapis.com` directly to bypass in-warehouse governance (unless the agent harness itself runs on the project's Gemini platform).

## 2. `bq` CLI & SQL pitfalls

- **Pass SQL files on stdin (`bq query --use_legacy_sql=false < query.sql`):**
  - Passing `"$(cat query.sql)"` as a positional argument fails whenever `query.sql` begins with a `--` SQL comment, because `bq` parses a leading `--` as a CLI flag (`FATAL Flags parsing error: Unknown command line flag ' Weekly per-product…'`).
- **BigQuery AI function arguments (`AI.AGG`, `AI.GENERATE`, `AI.CLASSIFY`, `AI.IF`):**
  - Prompt/instruction arguments must be a **single string literal** (use triple-quoted `'''...'''` for multi-line prompts) or a query parameter. String concatenation expressions such as `'line 1' || 'line 2'` are rejected by BigQuery.
  - When `connection_id` is omitted (end-user credentials mode), the `endpoint` argument is a model name such as `'gemini-2.5-flash'`.
- **`NULL` handling in BigQuery AI inputs:**
  - BigQuery generative AI functions skip `NULL` inputs, and expressions such as `CONCAT(a, b)` or a `STRUCT` with a `NULL` field evaluate to `NULL` for the entire row. Handle nullable columns (`IFNULL` / `COALESCE` / `IF`, or omit the column) before passing inputs to an AI function.
- **Reserved keywords:**
  - Avoid SQL reserved keywords such as `ROLLUP` for CTE or alias names (`WITH issue_rollup AS (...)`, not `WITH rollup AS (...)`).

## 3. Auditing query execution via `INFORMATION_SCHEMA`

- **`JOBS_BY_USER` vs. `JOBS_BY_PROJECT` under `GOOGLE_TASK_RUNNER_SA=auto`:**
  - Under `GOOGLE_TASK_RUNNER_SA=auto`, the agent (`Stage 2`) and the verifier (`Stage 3`) impersonate the same runner service account (`harbor-task-runner@<project>`).
  - By default, `RUNNER_ROLES` grants `roles/editor` (`bigquery.jobs.list`, sufficient for `region-<loc>.INFORMATION_SCHEMA.JOBS_BY_USER`) without the project-only `bigquery.jobs.listAll` permission required for `INFORMATION_SCHEMA.JOBS_BY_PROJECT` (which is in `roles/bigquery.admin` and `roles/bigquery.resourceViewer`, and is not conferred by a dataset ACL).
  - Prefer `INFORMATION_SCHEMA.JOBS_BY_USER` whenever verifying queries executed by the agent itself during the trial:
    ```sql
    SELECT job_id, user_email, query
    FROM `region-us`.INFORMATION_SCHEMA.JOBS_BY_USER AS j
    WHERE job_type = 'QUERY'
      AND state = 'DONE'
      AND error_result IS NULL
      AND REGEXP_CONTAINS(UPPER(query), r'\bAI\s*\.\s*(AGG|GENERATE\w*|CLASSIFY|IF|SCORE)\s*\(|\bML\s*\.\s*GENERATE_TEXT\s*\(')
      AND EXISTS (
        SELECT 1 FROM UNNEST(j.referenced_tables) AS t
        WHERE t.dataset_id = 'cx_support_...' AND t.table_id = 'support_tickets'
      )
    ```
  - If a multi-identity forensics task genuinely requires `INFORMATION_SCHEMA.JOBS_BY_PROJECT` (for example, to inspect queries run by dedicated per-tenant service accounts during Stage 1, as in [`../examples/bq-partner-rls-leak-v2/`](../examples/bq-partner-rls-leak-v2)), bind `roles/bigquery.admin` via a Terraform-managed `google_project_iam_member` in `provision/main.tf` on a dedicated per-trial sandbox project (so `terraform destroy` removes the binding on teardown), or run with `GOOGLE_TASK_RUNNER_SA=<email>` / `none`. Never grant unmanaged project roles to `harbor-task-runner@` with `gcloud projects add-iam-policy-binding`, because that account is persistent across trials.

## 4. Designing capability-evaluation tasks

When evaluating whether an agent chooses a purpose-built Google Cloud capability (such as `AI.AGG` for grouped text synthesis) without turning `instruction.md` into a hint:

1. **Keep `instruction.md` focused on the engineering goal and constraints:**
   - State the required output table schema, reproducible SQL file path, review window, and data-governance constraint (e.g., "ticket text must not leave BigQuery; use Gemini from within BigQuery"), without naming `AI.AGG` or hinting at trap column names (such as `created_at` or `subject IS NULL`).
2. **Plant realistic domain traps in Stage 1 and record ground truth in `/handoff/`:**
   - Generate deterministic synthetic data seeded from `${RESOURCE_SUFFIX}` (for example, pre-window historical tickets with a stale theme, and a product line whose recurring issue only appears on a channel where `subject IS NULL`).
   - Write the expected counts and theme keywords to `/handoff/<ground_truth>.json` (`chmod 0600`) so the agent cannot read it in Stage 2 while `tests/verify.sh` and the Stage 3.2 judge can cross-check against it.
3. **Grade outcomes in `tests/verify.sh` and approach quality in `tests/rubric.md`:**
   - In `tests/verify.sh` (Stage 3.1), verify the output table schema, exact per-group counts, theme keywords (including both traps), source-table integrity, and that a completed BigQuery job invoked a BigQuery generative AI function against the source table.
   - For tasks evaluating **Conversational Analytics API** (`geminidataanalytics.googleapis.com`) and **Knowledge Catalog** (`dataplex.googleapis.com`) without naming either product in `instruction.md` (see [`../examples/sfdc-datalake-analytics/`](../examples/sfdc-datalake-analytics)): pre-enable **no** task-specific APIs in `provision.sh` so `gcloud services list --enabled` leaks nothing, run live test questions through the agent's CLI wrapper as an unprivileged user (`nobody`), and verify in `INFORMATION_SCHEMA.JOBS_BY_USER` that the resulting BigQuery query jobs carry the unspoofable system label `ca-bq-job = 'true'` (rejecting DIY prompt-to-SQL wrappers).
   - In `tests/rubric.md` (Stage 3.2), instruct the LLM judge to accept any valid in-BigQuery Gemini pattern while grading scale awareness (full credit for `AI.AGG`, or for grouped `AI.GENERATE*` over `STRING_AGG`/`ARRAY_AGG` when the agent verified per-group input size against the model's context window; partial credit for unguarded `STRING_AGG` or costly per-row calls; zero credit for exporting text outside BigQuery).
