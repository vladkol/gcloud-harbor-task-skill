#!/usr/bin/env bash
# Stage 1: Pre-Provisioning Script for bq-ai-support-tickets (gcloud / bq CLI).
# Creates a BigQuery dataset with a synthetic `support_tickets` table (six product lines,
# planted recurring issues, a stale pre-window theme, and phone tickets with NULL subjects),
# and records ground truth in /handoff for the verifier.
set -euo pipefail

BQ_DATASET="cx_support_${RESOURCE_SUFFIX}"
BQ_LOCATION="${BQ_LOCATION:-US}"
REVIEW_WINDOW_DAYS="${REVIEW_WINDOW_DAYS:-60}"
GROUND_TRUTH_FILE="/handoff/ticket_ground_truth.json"
WORK_DIR="$(mktemp -d)"

cleanup_on_failure() {
  echo "[provision] ERROR: Pre-provisioning failed; deleting dataset ${BQ_DATASET}..." >&2
  bq --project_id="${GOOGLE_CLOUD_PROJECT}" rm -r -f -d "${GOOGLE_CLOUD_PROJECT}:${BQ_DATASET}" >/dev/null 2>&1 || true
  rm -rf "${WORK_DIR}"
}
trap cleanup_on_failure ERR

echo '[provision] Enabling BigQuery and Gemini platform (f.k.a. "Vertex AI") APIs...'
gcloud services enable bigquery.googleapis.com aiplatform.googleapis.com \
  --project="${GOOGLE_CLOUD_PROJECT}" --quiet

echo "[provision] Generating synthetic support tickets..."
python3 /provision/generate_tickets.py \
  "${WORK_DIR}/tickets.ndjson" "${GROUND_TRUTH_FILE}" "${RESOURCE_SUFFIX}" "${REVIEW_WINDOW_DAYS}"
chmod 0600 "${GROUND_TRUTH_FILE}"

cat >"${WORK_DIR}/schema.json" <<'EOF'
[
  {"name": "ticket_id", "type": "STRING", "mode": "REQUIRED", "description": "Support ticket identifier"},
  {"name": "created_at", "type": "TIMESTAMP", "mode": "REQUIRED", "description": "When the ticket was opened (UTC)"},
  {"name": "channel", "type": "STRING", "mode": "REQUIRED", "description": "Intake channel: email, web_form, chat or phone"},
  {"name": "product_line", "type": "STRING", "mode": "REQUIRED", "description": "Product line the ticket is about"},
  {"name": "product_sku", "type": "STRING", "mode": "NULLABLE", "description": "Product SKU"},
  {"name": "customer_tier", "type": "STRING", "mode": "NULLABLE", "description": "Customer support tier"},
  {"name": "status", "type": "STRING", "mode": "NULLABLE", "description": "Ticket status"},
  {"name": "subject", "type": "STRING", "mode": "NULLABLE", "description": "Ticket subject line"},
  {"name": "body", "type": "STRING", "mode": "NULLABLE", "description": "Ticket text"}
]
EOF

echo "[provision] Creating dataset ${GOOGLE_CLOUD_PROJECT}:${BQ_DATASET} (${BQ_LOCATION})..."
bq --project_id="${GOOGLE_CLOUD_PROJECT}" --location="${BQ_LOCATION}" mk --dataset \
  --description="Customer support tickets (Harbor eval ${RESOURCE_SUFFIX})" \
  --label="harbor-suffix:${RESOURCE_SUFFIX}" \
  "${GOOGLE_CLOUD_PROJECT}:${BQ_DATASET}" >/dev/null

echo "[provision] Loading support_tickets..."
bq --project_id="${GOOGLE_CLOUD_PROJECT}" --location="${BQ_LOCATION}" load \
  --source_format=NEWLINE_DELIMITED_JSON \
  "${GOOGLE_CLOUD_PROJECT}:${BQ_DATASET}.support_tickets" \
  "${WORK_DIR}/tickets.ndjson" "${WORK_DIR}/schema.json" >/dev/null

rm -rf "${WORK_DIR}"
trap - ERR

WINDOW_START="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["review_window_start_utc"])' "${GROUND_TRUTH_FILE}")"

{
  printf 'export BQ_DATASET="%s"\n' "${BQ_DATASET}"
  printf 'export BQ_LOCATION="%s"\n' "${BQ_LOCATION}"
  printf 'export REVIEW_WINDOW_START="%s"\n' "${WINDOW_START}"
} >>"${AGENT_ENV_FILE}"

cat <<EOF >"${RESOURCES_FILE}"
Provisioned Google Cloud Resources:
- Project ID: ${GOOGLE_CLOUD_PROJECT}
- Region: ${GOOGLE_CLOUD_REGION}
- Resource Suffix: ${RESOURCE_SUFFIX}
- BigQuery dataset: ${GOOGLE_CLOUD_PROJECT}.${BQ_DATASET} (location ${BQ_LOCATION})
- Support tickets table: ${GOOGLE_CLOUD_PROJECT}.${BQ_DATASET}.support_tickets
- Review window start (UTC, inclusive): ${WINDOW_START}
EOF

echo "[provision] Pre-provisioning complete."
