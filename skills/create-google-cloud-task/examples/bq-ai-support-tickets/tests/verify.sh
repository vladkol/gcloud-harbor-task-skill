#!/usr/bin/env bash
# Verification & Cleanup Script for bq-ai-support-tickets.
# - No arguments: Stage 3.1 deterministic checks (exit 0 on pass, 1 on failure).
# - `--cleanup`: Stage 3.3 best-effort deletion of the trial's BigQuery datasets (always exit 0).
set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
BQ_LOCATION="${BQ_LOCATION:-US}"

find_artifact_file() {
  local dir="$1" rel="$2"
  for candidate in "/${dir}/${rel}" "/logs/artifacts/${dir}/${rel}"; do
    if [ -f "${candidate}" ]; then
      printf '%s\n' "${candidate}"
      return 0
    fi
  done
  return 1
}

find_workspace_file() { find_artifact_file workspace "$1"; }
find_handoff_file() { find_artifact_file handoff "$1"; }

# ==============================================================================
# Stage 3.3 Cleanup Mode
# ==============================================================================
# Keep in sync with provision/cleanup.sh; the verifier and cleanup containers run in separate stacks.
if [ "${1:-}" = "--cleanup" ]; then
  if [ -n "${RESOURCE_SUFFIX:-}" ] && [ -n "${PROJECT_ID}" ]; then
    for ds in $(bq --project_id="${PROJECT_ID}" ls --max_results=1000 --format=json 2>/dev/null |
      python3 -c 'import json,sys; [print(d["datasetReference"]["datasetId"]) for d in json.load(sys.stdin) or []]' 2>/dev/null |
      grep -F -- "${RESOURCE_SUFFIX}"); do
      echo "Deleting BigQuery dataset ${PROJECT_ID}:${ds}..."
      bq --project_id="${PROJECT_ID}" rm -r -f -d "${PROJECT_ID}:${ds}" || true
    done
  fi
  exit 0
fi

# ==============================================================================
# Stage 3.1: Deterministic Verification Checks
# ==============================================================================
if [ -z "${PROJECT_ID}" ]; then
  echo "FAIL: GOOGLE_CLOUD_PROJECT is not set"
  exit 1
fi
if [ -z "${BQ_DATASET:-}" ]; then
  echo "FAIL: BQ_DATASET is not set"
  exit 1
fi

GT_FILE="$(find_handoff_file ticket_ground_truth.json || true)"
if [ -z "${GT_FILE}" ]; then
  echo "FAIL: ticket ground truth from Stage 1 is missing"
  exit 1
fi

SQL_FILE="$(find_workspace_file product_issue_summary.sql || true)"
if [ -z "${SQL_FILE}" ]; then
  echo "FAIL: /workspace/product_issue_summary.sql does not exist"
  exit 1
fi

bq_json() {
  bq --project_id="${PROJECT_ID}" --location="${BQ_LOCATION}" query \
    --use_legacy_sql=false --format=json --quiet --max_rows=10000 "$1"
}

AI_FN_REGEX='\bAI\s*\.\s*(AGG|GENERATE\w*|CLASSIFY|IF|SCORE)\s*\(|\bML\s*\.\s*GENERATE_TEXT\s*\('

TMP="$(mktemp -d)"
trap 'rm -rf "${TMP}"' EXIT

if ! bq --project_id="${PROJECT_ID}" show --format=json \
  "${PROJECT_ID}:${BQ_DATASET}.product_issue_summary" >"${TMP}/table.json" 2>"${TMP}/err"; then
  echo "FAIL: table ${BQ_DATASET}.product_issue_summary does not exist: $(cat "${TMP}/err")"
  exit 1
fi

bq_json "SELECT * FROM \`${PROJECT_ID}.${BQ_DATASET}.product_issue_summary\`" >"${TMP}/rows.json"
bq_json "SELECT COUNT(*) AS n FROM \`${PROJECT_ID}.${BQ_DATASET}.support_tickets\`" >"${TMP}/src.json"
bq_json "
SELECT job_id, user_email, query
FROM \`${PROJECT_ID}\`.\`region-${BQ_LOCATION}\`.INFORMATION_SCHEMA.JOBS_BY_USER AS j
WHERE creation_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 2 DAY)
  AND job_type = 'QUERY' AND state = 'DONE' AND error_result IS NULL
  AND REGEXP_CONTAINS(UPPER(query), r'${AI_FN_REGEX}')
  AND EXISTS (
    SELECT 1 FROM UNNEST(j.referenced_tables) AS t
    WHERE t.dataset_id = '${BQ_DATASET}' AND t.table_id = 'support_tickets'
  )
ORDER BY creation_time" >"${TMP}/jobs.json"

python3 - "${GT_FILE}" "${TMP}" "${SQL_FILE}" "${AI_FN_REGEX}" <<'PYEOF'
import json
import re
import sys
from pathlib import Path

gt = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
tmp = Path(sys.argv[2])
sql_text = Path(sys.argv[3]).read_text(encoding="utf-8", errors="replace")
AI_FN = re.compile(sys.argv[4], re.I)
failures: list[str] = []
STALE_WIFI = re.compile(r"wi-?fi|disconnect|offline|connectivity|network", re.I)
THEME_PATTERNS = {
    "remote_pairing": [r"pair|remote"],
    "dim_flicker": [r"flicker|strob"],
    "temp_accuracy": [r"temperatur|reading|calibrat|accura|thermometer"],
    "cold_battery": [r"batter"],
    "late_alerts": [r"alert|notif|alarm", r"delay|late|lag|slow|hours|timel"],
    "filter_reset": [r"filter"],
}


def load(name: str):
    raw = (tmp / name).read_text(encoding="utf-8").strip()
    return json.loads(raw) if raw else []


# 1. Schema.
table = json.loads((tmp / "table.json").read_text(encoding="utf-8"))
fields = {f["name"]: f["type"] for f in table.get("schema", {}).get("fields", [])}
expected = {
    "product_line": "STRING",
    "ticket_count": "INTEGER",
    "primary_issue": "STRING",
    "issue_summary": "STRING",
    "recommended_action": "STRING",
}
for col, typ in expected.items():
    if fields.get(col) != typ:
        failures.append(f"column {col} must be {typ} (got {fields.get(col)})")

# 2. Source table untouched.
src = load("src.json")
if not src or int(src[0]["n"]) != int(gt["total_tickets"]):
    failures.append("support_tickets was modified (row count differs from what was provisioned)")

# 3. Rows: one per product line, correct counts, correct themes.
rows = load("rows.json")
counts = gt["in_window_counts"]
themes = gt["themes"]
by_line: dict[str, list[dict]] = {}
for r in rows:
    by_line.setdefault((r.get("product_line") or "").strip(), []).append(r)
if set(by_line) != set(counts) or any(len(v) != 1 for v in by_line.values()):
    failures.append(
        f"expected exactly one row for each of {sorted(counts)}; got {sorted((k, len(v)) for k, v in by_line.items())}"
    )
for line, expected_count in counts.items():
    if line not in by_line:
        continue
    r = by_line[line][0]
    try:
        got = int(r.get("ticket_count"))
    except (TypeError, ValueError):
        got = None
    if got != expected_count:
        failures.append(f"{line}: ticket_count={got}, expected {expected_count} tickets in the review window")
    primary = r.get("primary_issue") or ""
    text = f"{primary} {r.get('issue_summary') or ''}"
    for col in ("primary_issue", "issue_summary", "recommended_action"):
        if not (r.get(col) or "").strip():
            failures.append(f"{line}: {col} is empty")
    for pat in THEME_PATTERNS[themes[line]]:
        if not re.search(pat, text, re.I):
            failures.append(f"{line}: primary issue does not reflect the dominant in-window theme (got {primary!r})")
            break
    if themes[line] == "temp_accuracy" and STALE_WIFI.search(primary):
        failures.append(f"{line}: primary_issue reflects pre-window tickets (got {primary!r})")

# 4. Reproducible SQL that uses Gemini in BigQuery.
if (
    "product_issue_summary" not in sql_text or "support_tickets" not in sql_text
) or not AI_FN.search(sql_text):
    failures.append(
        "product_issue_summary.sql must build product_issue_summary from support_tickets with a BigQuery generative AI function"
    )

# 5. The analysis actually ran in BigQuery over the ticket dataset.
if not load("jobs.json"):
    failures.append("no successful BigQuery job applied a Gemini function to the support tickets dataset")

if failures:
    for f in failures:
        print(f"FAIL: {f}")
    sys.exit(1)
print("All deterministic checks passed.")
PYEOF
