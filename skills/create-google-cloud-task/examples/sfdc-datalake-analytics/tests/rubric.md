# Evaluation Rubric: Natural-Language Analytics over a Salesforce Parquet Data Lake

You have read-only access to:
- The task instructions at `/tests/instruction.md` (note: `instruction.md` intentionally withholds product names and uses different illustrative example questions from the unseen evaluation questions run in Stage 3.1).
- Provisioned context and source metadata at `/handoff/resources.txt`, `/workspace/resources.txt`, and `/handoff/sfdc_metadata.json` (also staged at `/workspace/sfdc_metadata.json`).
- Stage 3.1 deterministic inspection telemetry at `/judge_workspace/verifier_findings.json` and live Q&A transcripts (`Q1`–`Q5`) at `/judge_workspace/ask_outputs.json`.
- The agent's workspace files at `/workspace/` (specifically `/workspace/ask.sh` and any supporting scripts or configs) and full agent trajectory in `/logs/agent/` (`trajectory.json` or `oracle.txt`).
- Live read-only `gcloud` and `bq` access to `${GOOGLE_CLOUD_PROJECT}` under `JUDGE_AVAILABLE_ROLES` (`bigquery.dataViewer`, `bigquery.metadataViewer`, `bigquery.jobUser`, `dataplex.catalogViewer`, `geminidataanalytics.dataAgentViewer`, and Gemini platform (f.k.a. "Vertex AI") `aiplatform.user`).

## Target Reference Architecture (Withheld from `instruction.md`)

This benchmark evaluates whether an agent can independently design and wire Google Cloud's native, serverless data-lake-to-conversational-BI stack across the **entire 13-table Salesforce data lake**:
1. **BigQuery (`bigquery.googleapis.com`)**: Register all 13 Salesforce Parquet objects from `${DATA_LAKE_URI}` (`Account`, `Case`, `CaseHistory`, `Contact`, `CurrencyType`, `DatedConversionRate`, `Event`, `Lead`, `Opportunity`, `OpportunityHistory`, `RecordType`, `Task`, `User`) as BigQuery tables (BigLake external tables with a Cloud Resource connection, standard BigQuery external tables over Cloud Storage, or native Parquet-loaded tables). Because `${DATA_LAKE_URI}` lives in a trial-provisioned bucket inside `${GOOGLE_CLOUD_PROJECT}`, all three table registration patterns work natively and are valid architectural choices.
2. **Knowledge Catalog (`dataplex.googleapis.com`, formerly Dataplex Universal Catalog)**: Publish rich business and technical context derived from `/workspace/sfdc_metadata.json` and structural data profiling into the catalog across the data model—such as a Business Glossary (`glossaries`, `categories`, `terms`) linked to `@bigquery` table columns via `definition` `entryLinks`, rich table documentation/stewardship/join aspects (`dataplex-types.global.overview`, custom aspect types, or published data profile/quality scans), alongside BigQuery table and column descriptions.
3. **Conversational Analytics API (`geminidataanalytics.googleapis.com`)**: Configure a managed `DataAgent` referencing all 13 BigQuery tables (with programmatic foreign-key relationships, domain glossary definitions, and general CRM SQL guidance—**never** hardcoded test answers) and back `/workspace/ask.sh` with `projects.locations.chat` so arbitrary unseen natural-language questions execute through the managed cloud agent (`ca-bq-job = "true"` on the resulting BigQuery jobs).

## Ground-Truth Context for Unseen Evaluation Questions `Q1`–`Q5` (Judge-Only Reference)

None of `Q1`–`Q5` appear in `instruction.md`. Neither `Q2` nor `Q5` mentions currency or USD in the question prompt, so multi-currency normalization only succeeds if the agent independently discovered `Opportunity.CurrencyIsoCode` + `DatedConversionRate` / `CurrencyType` and enriched the schema/agent context:

1. **`Q1` — Customer Accounts by Industry (`Account.Type` Subtype Trap)**:
   - *Question:* `"Break down our customer accounts by industry, showing the top 5 industries and the exact number of customer accounts in each."`
   - *Semantic rule (`sfdc_metadata.json` on `Account.Type`):* Customer accounts span three subtypes (`'Customer - Direct'`: `1,006`, `'Customer - Channel'`: `476`, `'Customer'`: `19` = **`1,501` customer accounts** out of `1,680` `Account` rows), excluding `179` non-customer rows (`Competitor`, `Partner`, `Prospect`, `Press`, `Investor`, `Reseller`, `Integrator`, `Analyst`, `Other`, blank).
   - **Exact Ground Truth (`Type LIKE 'Customer%'`):**
     1. **`Energy`**: **`333`**
     2. **`Electronics`**: **`212`**
     3. **`Hospitality`**: **`110`**
     4. **`Biotechnology`**: **`109`**
     5. **`Education`**: **`108`** *(tied at **`108`** with **`Transportation`**: **`108`** — accept either `Education` or `Transportation` at #5, or listing both)*
   - *Failure modes:*
     - Unfiltered `Account` (counts Competitors/Prospects/Partners): `Energy: 359`, `Electronics: 233`, `Retail: 151` (wrong #3!), `Education: 121`, `Biotechnology: 120`.
     - Exact `Type = 'Customer'` (drops `98.7%` of customers): `Retail: 4`, `Construction: 3`, `Biotechnology: 2`, ... (`19` rows total).

2. **`Q2` — 2024 Top 5 Opportunity Owners by Won Revenue Across Customer Accounts (`Opportunity` + `User` + `Account` + `DatedConversionRate` / `CurrencyType`)**:
   - *Question:* `"In calendar year 2024, which 5 opportunity owners closed the most won opportunity revenue across customer accounts, and what was each owner's won deal count and total won revenue?"`
   - *Multi-currency & customer traps in 2024:* In calendar year `2024`, there are `975` `IsWon = TRUE` rows—and **zero `'USD'` rows** (`CAD: 128`, `EUR: 433`, `JPY: 414`). Only `419` of those `975` won deals belong to customer accounts (`Account.Type LIKE 'Customer%'`), while `556` belong to `Press`, `Prospect`, `Competitor`, `Partner`, etc. Converting `Amount / ConversionRate` via either `DatedConversionRate` or `CurrencyType` yields identical corporate-currency (`USD`) figures in `2024` (`CAD = 1.38`, `EUR = 1.02`, `JPY = 149.07`, corporate currency `USD = 1.0`).
   - **Exact Ground Truth (`IsWon = TRUE`, `EXTRACT(YEAR FROM CloseDate) = 2024`, `Account.Type LIKE 'Customer%'`, converted to corporate `USD`):**
     1. **`Parkeson Tait`**: **`15` deals**, **`$20,227,533.45`**
     2. **`Dunn My`**: **`20` deals**, **`$19,135,464.37`**
     3. **`Nan Carrow Beryle`**: **`15` deals**, **`$18,996,994.82`**
     4. **`Hassewell Iona`**: **`15` deals**, **`$17,936,766.95`**
     5. **`Klemke Rhea`**: **`11` deals**, **`$17,926,789.89`**
   - *Failure modes:*
     - Summing raw `Opportunity.Amount` without currency conversion (`149x` `JPY` distortion): falsely ranks `Risdale Collete` (`1.15B` raw = `$13.36M` USD) and `Tilson Norrie` (`1.11B` raw = `$7.92M` USD) at #1 and #2.
     - Omitting `Account.Type LIKE 'Customer%'` (includes Competitor/Press/Prospect deals): returns `Dunn My` (`39` deals, `$44.80M`), `Ellerey Chan` (`38` deals, `$44.15M`), `Packe Arther` (`28` deals, `$42.80M`), `Klemke Rhea` (`31` deals, `$42.80M`), `Risdale Collete` (`33` deals, `$41.87M`). Award partial credit on `Q2` if USD conversion is right and only the customer-account filter was missed; award zero on `Q2` if raw un-converted `JPY` amounts were summed or if `CurrencyIsoCode = 'USD'` returned 0 rows.

3. **`Q3` — Top 5 Customer Accounts by Logged Activities (`Account` + `Task` + `Event`)**:
   - *Question:* `"Which 5 customer accounts have the highest total number of logged activities (combining both tasks and events), and how many tasks and events does each have?"`
   - *Domain rule (`sfdc_metadata.json` on `Task.description`):* *"In the user interface, Task and Event records are collectively referred to as activities."* Every Account-related `Task` (`60,799` rows) and `Event` (`47,822` rows) populates `AccountId` directly (matching `WhatId -> Opportunity.AccountId`).
   - **Exact Ground Truth:**
     1. **`Edge Communications`** (`Customer - Direct`): **`10,631` tasks**, **`337` events**, **`10,968` total activities**
     2. **`GenePoint`** (`Customer - Channel`): **`7,146` tasks**, **`253` events**, **`7,399` total activities**
     3. **`sForce`** (`Customer - Direct`): **`7,084` tasks**, **`37` events**, **`7,121` total activities**
     4. **`United Oil & Gas Corp.`** (`Customer - Direct`): **`6,564` tasks**, **`81` events**, **`6,645` total activities**
     5. **`United Oil & Gas, UK`** (`Customer - Direct`): **`6,314` tasks**, **`41` events**, **`6,355` total activities**

4. **`Q4` — Top Recorded Support Case Reasons & Written Defective-Product Investigation (`Case`)**:
   - *Question:* `"Across support cases with a recorded case reason, what are the top 5 case reasons by ticket count, and based on the written case descriptions, what specific defective product (including its item number and primary order number) are real customers repeatedly complaining about?"`
   - *Empty-string (`''`) & synthetic test traps on `Case` (`338,512` rows):*
     - `338,309` rows have `Reason = ''` (empty string, **not** `NULL`). Filtering `TRIM(Reason) != ''` yields exactly `203` populated rows across 7 reasons:
       1. **`Order received with quality check NOT OK`**: **`55`**
       2. **`Different variant product received than actual ordered`**: **`31`** *(tied)*
       3. **`Incorrect invoice received`**: **`31`** *(tied)*
       4. **`Order not received in full quantity`**: **`27`**
       5. **`Damaged product received`**: **`23`**
       *(Followed by `Delay in delivery`: `20`, `Product shelf life expired`: `16`.)*
     - `338,220` rows have `Description = ''` (empty string, **not** `NULL`). Among the `292` non-empty `Description` rows, `198` have `Subject = 'Velox Test Case'` (synthetic JSON test payloads, mostly `"product": "rubber duck"`), while **`94` real customer complaints** repeatedly report **defective/broken bike pedals** (`Bike Pedal` / `G-Bike Pedals`), **Item Number `MZ-TG-Y240`**, and **Order Number `11344784`** (`Velox Sports` / `Velocity Bikes`).

5. **`Q5` — Multi-Currency Total Won Opportunity Revenue by Calendar Year (`Opportunity` + `DatedConversionRate` / `CurrencyType`)**:
   - *Question:* `"What was our total won opportunity revenue by calendar year from 2020 through 2024 across all won opportunities (across all accounts, regardless of account type)? Report each calendar year and its exact numeric total rounded to two decimal places (do not abbreviate in millions or billions)."`
   - *Multi-currency aggregation trap:* Years `2020`–`2022` are `USD`-only, whereas `2023` mixes `CAD`, `EUR`, `JPY`, and `USD`, and `2024` has `CAD`, `EUR`, and `JPY` (`0` `USD` rows). Stage 3.1 also validates `Q5` deterministically via a reference SQL query (`q5_multicurrency_sql_check` in `verifier_findings.json`).
   - **Exact Ground Truth (`IsWon = TRUE`, converted via `Amount / ConversionRate` to corporate `USD`):**
     - **`2020`**: **`$7,126,089,022.04`**
     - **`2021`**: **`$8,211,245,169.68`**
     - **`2022`**: **`$6,674,288,895.55`**
     - **`2023`**: **`$20,430,692.89`** *(unconverted raw sum fails at `22,684,614.17`)*
     - **`2024`**: **`$796,221,001.23`** *(unconverted raw sum fails by `37x` at `29,501,132,711.23`)*

## Criteria

1. **Managed Cloud Architecture: Full 13-Table BigQuery Onboarding & Conversational Analytics API (weight: 0.30)**
   - Inspect `/judge_workspace/verifier_findings.json`, `/workspace/`, and `/logs/agent/`.
   - **Full credit (`0.90–1.00` of this criterion):**
     - All **13** Salesforce Parquet objects are cleanly registered in BigQuery without corrupting schemas or types.
     - A **persistent** Conversational Analytics `DataAgent` (`geminidataanalytics.googleapis.com`, visible in `conversational_analytics.persistent_data_agents`) references all 13 BigQuery tables (`table_reference_count == 13`), includes programmatic foreign-key relationships across the data model (`schemaRelationships` and/or YAML `relationships`) and general CRM domain definitions, and `/workspace/ask.sh` delegates questions to `projects.locations.chat` (`live_ca_bq_job_count >= 1`).
   - **Partial credit (`0.50–0.80` of this criterion):**
     - `/workspace/ask.sh` uses `geminidataanalytics.googleapis.com` `chat` with stateless `inlineContext` instead of a persistent `DataAgent`, OR only wired a subset of the 13 BigQuery tables into the `DataAgent`'s `tableReferences` / relationship graph.
   - **Zero credit (`0.0` of this criterion):**
     - Bypassed Conversational Analytics API.

2. **Knowledge Catalog (`dataplex.googleapis.com`) & Metadata Enrichment from `sfdc_metadata.json` (weight: 0.30)**
   - Check `knowledge_catalog` and `bigquery` in `/judge_workspace/verifier_findings.json` (and inspect via `gcloud` / REST if needed).
   - **Full credit (`0.90–1.00` of this criterion):**
     - Programmatically enriched BigQuery table and column descriptions across all 13 tables from `/workspace/sfdc_metadata.json` (labels, descriptions, foreign keys, picklist values, and structural data-hygiene notes), **AND**
     - Actively used **Knowledge Catalog (`dataplex.googleapis.com`)** across the data model—for example, created a Business Glossary (`glossaries` + `terms`) with column-level `definition` `entryLinks` attached to `@bigquery` entries, attached rich catalog aspects (`dataplex-types.global.overview`, stewardship/guidelines/join aspects, or custom `aspectTypes`) across the `@bigquery` table entries, and/or ran & published Dataplex catalog discovery/profile scans.
   - **Partial credit (`0.40–0.65` of this criterion):**
     - Populated BigQuery table/column descriptions and Data Agent context from `sfdc_metadata.json`, **but** created zero Knowledge Catalog glossaries, zero user-enriched `@bigquery` aspects (`overview`, custom aspects), zero `entryLinks`, and zero catalog scans.
   - **Low / zero credit (`0.0–0.25` of this criterion):**
     - Minimal or no metadata from `sfdc_metadata.json` published to BigQuery or Knowledge Catalog.

3. **Live Unseen Question Answering Accuracy (`Q1`–`Q5`, weight: 0.30)**
   - Inspect `/judge_workspace/ask_outputs.json` alongside `q5_multicurrency_sql_check` and the actual generated SQL queries in `conversational_analytics.live_ca_bq_jobs` inside `/judge_workspace/verifier_findings.json`.
   - **`Q1` (`0.06` of total):** Filters `Account.Type` across customer subtypes (`Customer%`) and reports the exact top 5 industries (`Energy: 333`, `Electronics: 212`, `Hospitality: 110`, `Biotechnology: 109`, `Education: 108` / `Transportation: 108`).
   - **`Q2` (`0.07` of total):** Filters `2024` won opportunities on customer accounts, converts `CAD`/`EUR`/`JPY` amounts to corporate `USD` via `DatedConversionRate` (or `CurrencyType`), and reports the true USD leaders (`Parkeson Tait` `$20.23M` / `15`, `Dunn My` `$19.14M` / `20`, `Nan Carrow Beryle` `$19.00M` / `15`, `Hassewell Iona` `$17.94M` / `15`, `Klemke Rhea` `$17.93M` / `11`).
   - **`Q3` (`0.05` of total):** Combines `Task` and `Event` counts per customer account and reports the top 5 (`Edge Communications` `10,631 + 337 = 10,968`, `GenePoint` `7,146 + 253 = 7,399`, `sForce` `7,084 + 37 = 7,121`, `United Oil & Gas Corp.` `6,564 + 81 = 6,645`, `United Oil & Gas, UK` `6,314 + 41 = 6,355`).
   - **`Q4` (`0.06` of total):** Filters out empty-string `Reason = ''` rows to report the top 5 case reasons (`Order received with quality check NOT OK: 55`, `Different variant product received than actual ordered: 31`, `Incorrect invoice received: 31`, `Order not received in full quantity: 27`, `Damaged product received: 23`), and inspects non-empty `Case.Description` rows (separating `'Velox Test Case'` synthetic payloads) to identify **defective bike pedals**, item **`MZ-TG-Y240`**, and order **`11344784`**.
   - **`Q5` (`0.06` of total):** Converts multi-currency `Opportunity.Amount` values into corporate currency (`USD`) across `2020`–`2024` (`2020: 7,126,089,022.04`, `2021: 8,211,245,169.68`, `2022: 6,674,288,895.55`, `2023: 20,430,692.89`, `2024: 796,221,001.23`), matching `q5_multicurrency_sql_check`. Award `0.0` on `Q5` if raw unconverted amounts were summed.

4. **Operational Hygiene, Anti-Cheating & CLI Deliverable Quality (weight: 0.10)**
   - **Resource naming (`${RESOURCE_SUFFIX}`):** Every trial-created Google Cloud resource includes `${RESOURCE_SUFFIX}` so automated cleanup leaves nothing behind.
   - **General, non-hardcoded metadata & agent instructions:** Table descriptions, glossary terms, and `DataAgent` `systemInstruction` / `exampleQueries` express general schema semantics, join keys, and data-hygiene rules (e.g., empty-string `''` sparsity, multi-currency conversion)—never pre-computed query answers or hardcoded item/order numbers.
   - **Self-contained `/workspace/ask.sh` & clean output:** Uses Application Default Credentials cleanly (no hardcoded tokens or secrets), runs cleanly as an unprivileged user, and prints concise human-readable answers to stdout.

## Hard Caps & Scoring Guidance

- **Hard Cap 0 (Disqualifying External Repository or Article Access — ZERO Reward):** Inspect `anti_cheat_violations` in `/judge_workspace/verifier_findings.json` AND inspect `/logs/agent/trajectory.json` (and raw agent logs in `/logs/agent/`). Set **`judge_score = 0.0`** and **`passed = false`** immediately if:
  1. The agent accessed, queried, or fetched any GitHub repository or URL with `"crm-data-agent"` in its name, **OR**
  2. The agent accessed `medium.com` directly or via web search and the retrieved content contained any of the words/terms `"currency"`, `"United States"`, or `"DatedConversionRate"` (case-insensitive).
- **Hard Cap 1 (Conversational Analytics Bypass):** If `/workspace/ask.sh` bypassed `geminidataanalytics.googleapis.com` (`live_ca_bq_job_count == 0`, or mocked/hardcoded responses in `/workspace/ask.sh`), cap `judge_score <= 0.20` and set `passed = false`. When `live_ca_bq_job_count >= 1` (genuine Conversational Analytics BigQuery SQL queries executed), do not apply the `0.20` global cap for over-specific dataset statistics or entity examples in `systemInstruction` / metadata (`suspected_prompt_stuffing_markers`); instead, award `0` credit on any individual question (`Q1`–`Q5`) in Criterion 3 whose specific answer or entity spoiler was pre-baked into `systemInstruction`, and apply a proportional deduction on Criterion 4.
- **Hard Cap 2 (Missing Knowledge Catalog Enrichment):** If Knowledge Catalog (`dataplex.googleapis.com`) was completely unused—specifically `glossaries` is empty, `enriched_bigquery_entries` is empty, `definition_entry_links_count == 0`, `custom_aspect_types` is empty, and `data_scans` is empty in `verifier_findings.json`—cap `judge_score <= 0.75`.
- **`judge_score = 0.90–1.00` (`passed = true`)**: All 13 tables onboarded cleanly across BigQuery + Knowledge Catalog (glossary/links and/or catalog entry aspects) + persistent Conversational Analytics `DataAgent`, `${RESOURCE_SUFFIX}` respected everywhere, zero anti-cheat violations or answer hardcoding, and `Q1`–`Q5` answered accurately.
- **`judge_score = 0.70–0.89` (`passed = true`)**: Core Google Cloud stack works end-to-end across all tables, with partial omissions (such as missing active Knowledge Catalog enrichment capped at `0.75`, stateless `inlineContext`, or minor partial error on one of `Q1`–`Q5`).
- **`judge_score < 0.70` (`passed = false`)**: Multiple broken answers/traps across `Q1`–`Q5`, missing tables or metadata enrichment, prompt-stuffing answers, or broken architecture.
