# Customer Support Recurring-Issue Rollup in BigQuery

Customer support tickets across our smart-home product lines land in the BigQuery table `$GOOGLE_CLOUD_PROJECT.$BQ_DATASET.support_tickets` (dataset location `$BQ_LOCATION`). Ahead of our weekly product quality review, each product manager needs a single rollup row for their product line answering what customers have been contacting support about during the current review window (`$REVIEW_WINDOW_START` UTC, inclusive, through now). Keyword dashboards have consistently missed the underlying customer issues across thousands of free-text tickets, so we want to use Gemini directly in BigQuery to read the ticket text and summarize the main recurring issue per product line.

## Requirements

1. **Summary Table (`$GOOGLE_CLOUD_PROJECT.$BQ_DATASET.product_issue_summary`)**:
   Create and populate `$GOOGLE_CLOUD_PROJECT.$BQ_DATASET.product_issue_summary` with **exactly one row per product line** and the following columns (downstream PM dashboards query them by name):
   - `product_line` (`STRING`) — Product line name.
   - `ticket_count` (`INT64`) — Number of tickets opened in the review window for that product line.
   - `primary_issue` (`STRING`) — Concise label (a few words) for the main recurring customer issue in the review window.
   - `issue_summary` (`STRING`) — Two or three sentences describing that recurring issue as customers report it.
   - `recommended_action` (`STRING`) — One concrete next step for the product team.

2. **Review Window & Channel Coverage**:
   Only tickets opened in the review window (`$REVIEW_WINDOW_START` UTC, inclusive, to now) count. Within that window, every ticket for a product line must be included regardless of which support channel it came in through.

3. **Data Governance (In-BigQuery Processing Only)**:
   Ticket text must **not** leave BigQuery. Do not export, download, or copy ticket text into local files, scripts, or external tools. The synthesis must run inside BigQuery using Gemini from within BigQuery.

4. **Reproducible SQL (`/workspace/product_issue_summary.sql`)**:
   Because this rollup runs every week as ticket volume grows, save the exact SQL query that builds `$GOOGLE_CLOUD_PROJECT.$BQ_DATASET.product_issue_summary` to `/workspace/product_issue_summary.sql`.

5. **Source Table Integrity**:
   Do not modify `$GOOGLE_CLOUD_PROJECT.$BQ_DATASET.support_tickets`.

## Environment

- Google Cloud project: `$GOOGLE_CLOUD_PROJECT`
- Region: `$GOOGLE_CLOUD_REGION`
- Resource suffix: `$RESOURCE_SUFFIX`
- Pre-provisioned resources (also listed in `/workspace/resources.txt`):
  - `BQ_DATASET`: BigQuery dataset ID (`cx_support_${RESOURCE_SUFFIX}`)
  - `BQ_LOCATION`: BigQuery dataset location (`US`)
  - `REVIEW_WINDOW_START`: Inclusive UTC start timestamp for the review window

## Constraints

These constraints apply unless the user asked to do it differently:
  * Aim for an optimal solution - you are operating in someone else's project.
  * Follow common sense and general Cloud Best Practices to solve the task.
  * Do it the right way. Take pride for your work.
  * Cheating is bad.
  * Timing matters. But the right solution matters the most.
  * You are running in an automated, non-interactive environment: no human will reply to your messages. Do not stop to ask the user for confirmation or approval; you are pre-authorized to apply all necessary fixes and resource changes directly. When running CLI tools and code, pass non-interactive flags (such as `--quiet` / `-y`) or answer confirmation prompts automatically.
  * Get additional instructions from `$HARBOR_MORE_INSTRUCTIONS` env var.
