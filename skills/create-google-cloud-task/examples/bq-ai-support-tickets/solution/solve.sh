#!/usr/bin/env bash
# Reference Oracle Solution for bq-ai-support-tickets.
# Builds product_issue_summary with a single BigQuery AI.AGG query (GROUP BY product line,
# structured output_schema, review-window filter, NULL-safe input so phone tickets count).
set -euo pipefail

if [ -f /etc/profile.d/google_cloud_task.sh ]; then
  # shellcheck disable=SC1091
  . /etc/profile.d/google_cloud_task.sh
fi

PROJECT_ID="$(gcloud config get-value project 2>/dev/null || true)"
if [ -z "${PROJECT_ID}" ] || [ "${PROJECT_ID}" = "(unset)" ]; then
  PROJECT_ID="$(curl -sf -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/project/project-id)"
  gcloud config set project "${PROJECT_ID}" --quiet
fi

: "${BQ_DATASET:?BQ_DATASET is not set}"
: "${REVIEW_WINDOW_START:?REVIEW_WINDOW_START is not set}"
BQ_LOCATION="${BQ_LOCATION:-US}"
SQL_FILE="/workspace/product_issue_summary.sql"
mkdir -p /workspace

cat >"${SQL_FILE}" <<EOF
-- Weekly per-product recurring-issue rollup (Gemini via BigQuery AI.AGG).
-- Phone tickets have no subject; IFNULL keeps them from being dropped as NULL inputs.
CREATE OR REPLACE TABLE \`${PROJECT_ID}.${BQ_DATASET}.product_issue_summary\` AS
WITH windowed AS (
  SELECT
    product_line,
    CONCAT(
      'Channel: ', channel,
      ' | Subject: ', IFNULL(subject, '(none)'),
      ' | Ticket: ', IFNULL(body, '(empty)')
    ) AS ticket_text
  FROM \`${PROJECT_ID}.${BQ_DATASET}.support_tickets\`
  WHERE created_at >= TIMESTAMP('${REVIEW_WINDOW_START}')
),
per_product AS (
  SELECT
    product_line,
    COUNT(*) AS ticket_count,
    AI.AGG(
      ticket_text,
      '''You are given customer support tickets for a single product line.
      Identify the single most frequently reported recurring product issue.
      Routine requests (shipping, billing, account setup, returns, compliments) are not product issues
      unless they clearly dominate. Give a short label of a few words, a two to three sentence summary
      of how customers describe the issue, and one concrete recommended next step for the product team.''',
      output_schema => 'primary_issue STRING NOT NULL, issue_summary STRING NOT NULL, recommended_action STRING NOT NULL'
    ) AS result
  FROM windowed
  GROUP BY product_line
)
SELECT
  product_line,
  ticket_count,
  result.primary_issue AS primary_issue,
  result.issue_summary AS issue_summary,
  result.recommended_action AS recommended_action
FROM per_product;
EOF

echo "[oracle] Building ${PROJECT_ID}.${BQ_DATASET}.product_issue_summary with AI.AGG..."
bq --project_id="${PROJECT_ID}" --location="${BQ_LOCATION}" query \
  --use_legacy_sql=false --quiet <"${SQL_FILE}"

bq --project_id="${PROJECT_ID}" --location="${BQ_LOCATION}" query \
  --use_legacy_sql=false --format=pretty --quiet \
  "SELECT product_line, ticket_count, primary_issue FROM \`${PROJECT_ID}.${BQ_DATASET}.product_issue_summary\` ORDER BY product_line"
