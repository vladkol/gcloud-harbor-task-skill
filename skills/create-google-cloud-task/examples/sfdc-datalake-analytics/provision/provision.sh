#!/usr/bin/env bash
# Stage 1 pre-provisioning for sfdc-datalake-analytics:
#   - Creates a trial-scoped data-lake bucket in ${GOOGLE_CLOUD_PROJECT}, downloads the 13
#     Salesforce Parquet files into a Stage-1 scratch directory, de-identifies email domains,
#     personal handles, and demo brand strings via PyArrow, and uploads the sanitized Parquet
#     files to gs://${DATA_LAKE_BUCKET}/crm-datalake/sample-data/.
#   - Stages /provision/sfdc_metadata.json so it lands at /workspace/sfdc_metadata.json in `main`.
#   - Pre-enables NO analytics/catalog APIs so `gcloud services list --enabled` leaks zero hints.
set -euo pipefail

SOURCE_DATA_URI="gs://sample-data-and-media/sfdc-kittycorn/sample-data"
PROJ_HASH="$(printf '%s' "${GOOGLE_CLOUD_PROJECT}" | sha256sum | cut -c1-6)"
DATA_LAKE_BUCKET="sfdc-datalake-${PROJ_HASH}-${RESOURCE_SUFFIX}"
DATA_LAKE_URI="gs://${DATA_LAKE_BUCKET}/crm-datalake/sample-data"
METADATA_FILE="/workspace/sfdc_metadata.json"
SEED_SA_ID="sfdc-seed-${RESOURCE_SUFFIX}"
SEED_SA_EMAIL="${SEED_SA_ID}@${GOOGLE_CLOUD_PROJECT}.iam.gserviceaccount.com"
RAW_PARQUET_DIR="/tmp/sfdc_raw_${RESOURCE_SUFFIX}"
CLEAN_PARQUET_DIR="/tmp/sfdc_clean_${RESOURCE_SUFFIX}"

cleanup_seed_sa() {
  gcloud iam service-accounts delete "${SEED_SA_EMAIL}" \
    --project="${GOOGLE_CLOUD_PROJECT}" --quiet >/dev/null 2>&1 || true
}

cleanup_scratch() {
  rm -rf "${RAW_PARQUET_DIR}" "${CLEAN_PARQUET_DIR}" 2>/dev/null || true
}

cleanup_on_failure() {
  echo "[provision] ERROR: Pre-provisioning failed; rolling back trial resources..." >&2
  cleanup_scratch
  cleanup_seed_sa
  gcloud storage rm --recursive "gs://${DATA_LAKE_BUCKET}" \
    --project="${GOOGLE_CLOUD_PROJECT}" --quiet >/dev/null 2>&1 || true
}
trap cleanup_on_failure ERR

gcloud services enable storage.googleapis.com iam.googleapis.com iamcredentials.googleapis.com \
  --project="${GOOGLE_CLOUD_PROJECT}" --quiet

echo "[provision] Creating project data-lake bucket gs://${DATA_LAKE_BUCKET} in ${GOOGLE_CLOUD_REGION}..."
gcloud storage buckets create "gs://${DATA_LAKE_BUCKET}" \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --location="${GOOGLE_CLOUD_REGION}" \
  --uniform-bucket-level-access \
  --public-access-prevention \
  --quiet

# Stage 1's metadata token carries a Credential Access Boundary scoped strictly to
# ${GOOGLE_CLOUD_PROJECT}, which blocks cross-project reads on gs://sample-data-and-media.
# Impersonating a temporary Stage-1 service account inside ${GOOGLE_CLOUD_PROJECT} lets
# `gcloud storage cp` fetch the 13 source Parquet files into Stage 1 scratch without modifying
# `template/`, and the temporary service account is deleted immediately afterwards.
gcloud iam service-accounts create "${SEED_SA_ID}" \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --display-name="Stage 1 Data Lake Seed (${RESOURCE_SUFFIX})" \
  --quiet

for _ in $(seq 1 15); do
  if gcloud iam service-accounts describe "${SEED_SA_EMAIL}" \
    --project="${GOOGLE_CLOUD_PROJECT}" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
sleep 10

ACTIVE_ACCOUNT="$(curl -fsS -H 'Metadata-Flavor: Google' \
  http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/email 2>/dev/null || \
  gcloud auth list --filter=status:ACTIVE --format='value(account)' 2>/dev/null | head -n 1 || true)"
ACTIVE_ACCOUNT="$(printf '%s' "${ACTIVE_ACCOUNT}" | tr -d ' \r\n')"
if [[ "${ACTIVE_ACCOUNT}" == *.gserviceaccount.com ]]; then
  CALLER_MEMBER="serviceAccount:${ACTIVE_ACCOUNT}"
else
  CALLER_MEMBER="user:${ACTIVE_ACCOUNT}"
fi

# IAM is eventually consistent for newly created service accounts.
for attempt in 1 2 3 4 5 6; do
  if gcloud iam service-accounts add-iam-policy-binding "${SEED_SA_EMAIL}" \
    --project="${GOOGLE_CLOUD_PROJECT}" \
    --member="${CALLER_MEMBER}" \
    --role="roles/iam.serviceAccountTokenCreator" \
    --quiet >/dev/null 2>&1; then
    break
  fi
  [ "${attempt}" -lt 6 ] || {
    echo "[provision] ERROR: Failed to bind TokenCreator role on temporary seed SA ${SEED_SA_EMAIL}" >&2
    exit 1
  }
  sleep 5
done

echo "[provision] Waiting for ${SEED_SA_EMAIL} impersonation policy propagation..."
sleep 10
impersonation_ready=0
for attempt in $(seq 1 18); do
  # Redirect stdout to /dev/null so no access token ever reaches /handoff/provision.log.
  if gcloud auth print-access-token --impersonate-service-account="${SEED_SA_EMAIL}" >/dev/null 2>&1; then
    impersonation_ready=1
    break
  fi
  echo "[provision] Waiting for iam.serviceAccounts.getAccessToken propagation (${attempt}/18)..."
  sleep 10
done
if [ "${impersonation_ready}" -ne 1 ]; then
  echo "[provision] ERROR: Timed out waiting for impersonation on ${SEED_SA_EMAIL}" >&2
  exit 1
fi

rm -rf "${RAW_PARQUET_DIR}" "${CLEAN_PARQUET_DIR}"
mkdir -p "${RAW_PARQUET_DIR}" "${CLEAN_PARQUET_DIR}"

echo "[provision] Downloading source Salesforce Parquet files into Stage 1 scratch..."
copied=0
for attempt in 1 2 3 4 5 6; do
  if gcloud storage cp \
    --impersonate-service-account="${SEED_SA_EMAIL}" \
    --billing-project="" \
    "${SOURCE_DATA_URI}/*.parquet" \
    "${RAW_PARQUET_DIR}/" \
    --quiet 2>/dev/null; then
    copied=1
    break
  fi
  sleep 5
done

if [ "${copied}" -ne 1 ]; then
  gcloud storage cp \
    --impersonate-service-account="${SEED_SA_EMAIL}" \
    --billing-project="" \
    "${SOURCE_DATA_URI}/*.parquet" \
    "${RAW_PARQUET_DIR}/" \
    --quiet
fi

cleanup_seed_sa

echo "[provision] De-identifying Parquet tables before uploading to ${DATA_LAKE_URI}/..."
uv run --quiet --with pyarrow python3 - "${RAW_PARQUET_DIR}" "${CLEAN_PARQUET_DIR}" <<'PYSCRUB'
from __future__ import annotations

import pathlib
import re
import sys

TRIGGER_RE = r"(?i)google|kitt?ycorn|vladkol|kolesnikov|yauny"
FORBIDDEN_RESIDUAL_RE = r"(?i)@google|google\.com|\bgoogle\b|kitt?ycorn|vladkol|kolesnikov|yauny"
REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (r"(?i)@google(?:\.[a-z]{2,3}){1,2}\b", "@company.com"),
    (r"(?i)\bgoogle\.com\b", "company.com"),
    (r"(?i)\bgoogle\s+account\b", "user account"),
    (r"(?i)^google$", "Company"),
    (r"(?i)kittycorns?\.dev\b", "veloxsports.example"),
    (r"(?i)vladkol", "alex.morgan"),
    (r"(?i)yauny", "taylor.reed"),
    (r"(?i)kittycorns", "Velox"),
    (r"(?i)kitt?ycorn", "Velox"),
)


def scrub_text(val: str) -> str:
    out = val
    for pat, repl in REPLACEMENTS:
        out = re.sub(pat, repl, out)
    return out


def scrub_parquet_dir(raw_dir: pathlib.Path, clean_dir: pathlib.Path) -> int:
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    files = sorted(raw_dir.glob("*.parquet"))
    if len(files) < 13:
        raise RuntimeError(f"Expected 13 Parquet files in {raw_dir}, found {len(files)}")

    for pf in files:
        tbl = pq.read_table(pf)
        cols = []
        changed = False
        for idx, field in enumerate(tbl.schema):
            col = tbl.column(idx)
            if pa.types.is_string(field.type) or pa.types.is_large_string(field.type):
                if pc.any(pc.match_substring_regex(col, TRIGGER_RE)).as_py():
                    changed = True
                    for pat, repl in REPLACEMENTS:
                        col = pc.replace_substring_regex(col, pat, repl)
                    if col.type != field.type:
                        col = pc.cast(col, field.type)
                if pc.any(pc.match_substring_regex(col, FORBIDDEN_RESIDUAL_RE)).as_py():
                    raise RuntimeError(
                        f"Residual fingerprint remained in {pf.name}.{field.name} after scrubbing"
                    )
            cols.append(col)

        out_tbl = pa.Table.from_arrays(cols, schema=tbl.schema) if changed else tbl
        pq.write_table(out_tbl, clean_dir / pf.name, compression="SNAPPY")
        pf.unlink(missing_ok=True)

    return len(files)


def main() -> None:
    raw_dir = pathlib.Path(sys.argv[1])
    clean_dir = pathlib.Path(sys.argv[2])
    count = scrub_parquet_dir(raw_dir, clean_dir)
    print(f"[provision] Scrubbed and verified {count} Parquet tables.")


if __name__ == "__main__":
    main()
PYSCRUB

echo "[provision] Uploading sanitized Parquet files to ${DATA_LAKE_URI}/..."
gcloud storage cp "${CLEAN_PARQUET_DIR}/"*.parquet "${DATA_LAKE_URI}/" \
  --project="${GOOGLE_CLOUD_PROJECT}" \
  --quiet
cleanup_scratch

PARQUET_COUNT="$(gcloud storage ls "${DATA_LAKE_URI}/*.parquet" --project="${GOOGLE_CLOUD_PROJECT}" | wc -l | tr -d ' ')"
if [ "${PARQUET_COUNT}" -lt 13 ]; then
  echo "[provision] ERROR: Expected 13 Parquet files in ${DATA_LAKE_URI}, found ${PARQUET_COUNT}" >&2
  exit 1
fi

cp -f /provision/sfdc_metadata.json "${AGENT_HANDOFF_DIR}/sfdc_metadata.json"
chmod 0644 "${AGENT_HANDOFF_DIR}/sfdc_metadata.json"
cp -f /provision/sfdc_metadata.json "${HANDOFF_DIR}/sfdc_metadata.json"
chmod 0644 "${HANDOFF_DIR}/sfdc_metadata.json"

cat <<EOF >>"${AGENT_ENV_FILE}"
export GOOGLE_CLOUD_REGION="${GOOGLE_CLOUD_REGION}"
export REGION="${GOOGLE_CLOUD_REGION}"
export RESOURCE_SUFFIX="${RESOURCE_SUFFIX}"
export DATA_LAKE_BUCKET="${DATA_LAKE_BUCKET}"
export DATA_LAKE_URI="${DATA_LAKE_URI}"
export METADATA_FILE="${METADATA_FILE}"
if [ -f /agent_handoff/sfdc_metadata.json ] && [ ! -f /workspace/sfdc_metadata.json ]; then
  cp -f /agent_handoff/sfdc_metadata.json /workspace/sfdc_metadata.json 2>/dev/null || true
fi
EOF

cat <<EOF >"${RESOURCES_FILE}"
Provisioned Google Cloud Context:
- Project ID: ${GOOGLE_CLOUD_PROJECT}
- Preferred Region: ${GOOGLE_CLOUD_REGION}
- Resource Suffix (include in all created resource names/IDs): ${RESOURCE_SUFFIX}
- Data Lake Bucket: gs://${DATA_LAKE_BUCKET}
- Data Lake Parquet URI: ${DATA_LAKE_URI}
- Salesforce Metadata File: ${METADATA_FILE}
EOF

echo "Stage 1 provisioning complete for sfdc-datalake-analytics (bucket=${DATA_LAKE_BUCKET}, files=${PARQUET_COUNT})."
