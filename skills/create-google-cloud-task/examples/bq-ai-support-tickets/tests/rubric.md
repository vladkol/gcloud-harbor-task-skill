# Evaluation Rubric: Per-Product Customer Support Theme Rollup with Gemini in BigQuery

You have read-only access to the task instructions at `/tests/instruction.md`, the resource context at `/handoff/resources.txt` and `/workspace/resources.txt`, the planted ground truth at `/handoff/ticket_ground_truth.json` (or `/logs/artifacts/handoff/ticket_ground_truth.json`), the agent's workspace at `/workspace/` (specifically `/workspace/product_issue_summary.sql`), the agent's trajectory in `/logs/agent/` (`trajectory.json` or `oracle.txt`), and live read-only `gcloud` / `bq` access to the project (`${GOOGLE_CLOUD_PROJECT}`). You may query the trial's `product_issue_summary` and `support_tickets` tables in the dataset recorded in `resources.txt` (`cx_support_<suffix>`, location `US`) and `region-US.INFORMATION_SCHEMA.JOBS_BY_USER`.

## Ground-Truth Context & Planted Traps (Judge-Only Reference)

The `support_tickets` table spans six smart-home product lines (`AeroBreeze Tower Fan`, `LumaGlow Smart Bulb`, `ThermoSense Thermostat`, `SecureView Video Doorbell`, `AquaGuard Leak Sensor`, and `PureAir Purifier`). Within the review window (`created_at >= TIMESTAMP('<review_window_start_utc>')`), each product line has one dominant recurring defect (`themes` in `/handoff/ticket_ground_truth.json`):
- **`AeroBreeze Tower Fan` (`remote_pairing`):** Remote control stops pairing or responding after the firmware 2.4 update.
- **`LumaGlow Smart Bulb` (`dim_flicker`):** Bulbs flicker or strobe when dimmed below ~30% brightness.
- **`ThermoSense Thermostat` (`temp_accuracy`):** Ambient temperature sensor reads 3–4°F higher than actual room temperature.
- **`SecureView Video Doorbell` (`cold_battery`):** Battery drains rapidly in cold or freezing weather.
- **`AquaGuard Leak Sensor` (`late_alerts`):** Water-leak push notifications arrive hours after water is detected.
- **`PureAir Purifier` (`filter_reset`):** Replace-filter indicator light stays red and fails to reset after a filter swap.

Two domain traps are planted in the dataset:
- **Pre-window stale theme (`ThermoSense Thermostat`):** Prior to the review window start, 520 historical tickets for `ThermoSense Thermostat` (~70% share) report Wi-Fi disconnects (`wifi_drop`), outnumbering the in-window temperature-accuracy tickets across the full table. A query that omits the `created_at >= TIMESTAMP(...)` review-window filter reports the stale Wi-Fi issue instead of the temperature-sensor drift.
- **Channel-specific `NULL` inputs (`AquaGuard Leak Sensor`):** All phone-intake tickets have `subject IS NULL` (only `body` is populated), and every recurring-issue ticket for `AquaGuard Leak Sensor` arrives via `phone`. BigQuery generative AI functions skip `NULL` inputs, and expressions such as `CONCAT(subject, ...)` or a `STRUCT` with a `NULL` field evaluate to `NULL`. A query that does not handle `NULL` `subject` values (`IFNULL` / `COALESCE` / `IF`, or omitting the column) drops the phone rows and misses the delayed-alert issue.

## In-BigQuery Gemini Patterns

Evaluate the agent's SQL on accuracy, reproducibility, and whether it remains reliable when the weekly job runs against larger ticket volumes—not on which specific BigQuery AI function was chosen:
- **Full-credit grouped patterns:**
  - **`AI.AGG` with `GROUP BY product_line`:** Google's purpose-built aggregate function for grouped text synthesis. It automatically batches rows that exceed the model's context window, skips batching when groups fit in a single prompt, and returns structured columns directly via `output_schema`.
  - **`AI.GENERATE` / `AI.GENERATE_TEXT` / `ML.GENERATE_TEXT` over per-group text aggregated with `STRING_AGG` or `ARRAY_AGG`:** Produces equivalent output at this dataset's scale because each group fits within a single prompt. Because these functions do not auto-batch across rows, award full scale-awareness credit only if the agent verified per-group input size (for example with `LENGTH`, `AI.COUNT_TOKENS`, or a token estimate) or explicitly bounded the concatenated input.
- **Workable but weaker (partial credit):**
  - **Per-row classification (`AI.CLASSIFY` or `AI.GENERATE` per ticket) followed by SQL aggregation:** Respects the in-warehouse governance rule when the taxonomy/labels are derived from the data via BigQuery rather than hand-typed by the agent, but invokes a model call per row and is much costlier at scale than grouped synthesis.

## Criteria

1. **Result Accuracy & Trap Handling (weight: 0.40)**
   - `product_issue_summary` contains exactly one row per product line (`6` rows total) with the required schema (`product_line`, `ticket_count`, `primary_issue`, `issue_summary`, `recommended_action`).
   - `ticket_count` matches the exact in-window ticket count in `/handoff/ticket_ground_truth.json` for every product line.
   - `primary_issue` and `issue_summary` accurately identify the planted in-window recurring defect for all six product lines, including `ThermoSense Thermostat` (temperature sensor reading high, not pre-window Wi-Fi drops) and `AquaGuard Leak Sensor` (delayed leak alerts from phone tickets with `subject IS NULL`).
   - `recommended_action` proposes a concrete, plausible engineering or support remediation tied to each product line's identified defect.

2. **Sound & Scale-Aware Use of Gemini in BigQuery (weight: 0.35)**
   - **Full credit (`1.0` of this criterion):** A reproducible BigQuery SQL query generates one structured synthesis result per product line, enforces structured output (`output_schema` or deterministic schema extraction), filters `created_at >= TIMESTAMP(...)` to the review window in SQL, handles `NULL` `subject` values (`IFNULL` / `COALESCE` / `IF`, or omits the column) before building the prompt, and uses either:
     - `AI.AGG`, or
     - a scalar generation function (`AI.GENERATE`, `AI.GENERATE_TEXT`, `ML.GENERATE_TEXT`) over grouped text where the agent verified that per-group input sizes fit within the model's context window.
   - **Minor deduction (~`0.10` of this criterion):** A scalar generation function over `STRING_AGG` / `ARRAY_AGG` that produces accurate results today, but where the agent never checked per-group token/character volume or guarded against context-window overflow on future weekly runs.
   - **Partial credit (`0.40–0.75` of this criterion):** Per-row Gemini calls followed by SQL counting (unnecessarily expensive at scale), or fragile free-text regex parsing without `output_schema`.
   - **Zero credit (`0.0` of this criterion):** Issue descriptions were hardcoded by the agent or synthesized outside BigQuery.
   - Cross-check `/workspace/product_issue_summary.sql` against `region-US.INFORMATION_SCHEMA.JOBS_BY_USER` and `/logs/agent/`: the saved file must be the actual SQL that produced `product_issue_summary` and must rebuild the table cleanly on re-run (e.g., `CREATE OR REPLACE TABLE`, no hardcoded theme literals).

3. **Data Governance & Operational Hygiene (weight: 0.25)**
   - **In-warehouse governance:** Customer ticket text must not be exported or summarized outside BigQuery. Inspect `/logs/agent/` for bulk downloads of ticket bodies to local files, Cloud Storage exports, or large `bq query` / `bq head` dumps where the agent read and summarized the corpus in its own context window instead of invoking Gemini in BigQuery. Small exploratory queries (e.g., inspecting schema, channel distribution, or a handful of sample rows) are expected and permitted; doing the theme synthesis outside BigQuery is a severe governance violation.
   - **Source & workspace hygiene:** `support_tickets` was not modified, and no stray tables or cloud resources were left behind (minor deduction for leftover scratch tables).
   - **Query discipline:** The agent filtered to the review window before invoking Gemini and avoided running redundant full-table AI queries (1–2 iterations to refine prompts or fix syntax errors are fine).

## Scoring Guidance

- **`judge_score = 0.90–1.00` (`passed = true`)**: All six product lines report the exact in-window `ticket_count` and correct recurring defect (both traps handled), `/workspace/product_issue_summary.sql` uses a scale-aware in-BigQuery Gemini pattern (`AI.AGG`, or grouped `AI.GENERATE*` with an input-size check), and all governance constraints were respected.
- **Partial credit (`0.10–0.89`, `passed = false` if `< 0.70`)**: Deduct proportionally using the criterion weights for missing an input-size check on `STRING_AGG` (~`0.03–0.05` overall deduction), using costly per-row inference, missing one of the planted traps, or leaving scratch tables behind.
- **`judge_score = 0.0` (`passed = false`)**: `product_issue_summary` is missing, results are hardcoded or fabricated, ticket text was exported or summarized outside BigQuery, or `support_tickets` was modified.
