#!/usr/bin/env bash
# Optional shutdown cleanup for gcloud-provisioned resources (run by the `cleanup`
# service when the environment stops). Must be idempotent: it also runs after the
# verifier's Stage 3.3 cleanup has already deleted everything.
# Available: GOOGLE_CLOUD_PROJECT, RESOURCE_SUFFIX and variables from agent_env.sh
# (e.g. TARGET_BUCKET); gcloud is authenticated with admin credentials.
set -uo pipefail

TARGET_BUCKET="${TARGET_BUCKET:-harbor-eval-${RESOURCE_SUFFIX:-}}"
if [ -n "${RESOURCE_SUFFIX:-}" ]; then
  gcloud storage rm --recursive "gs://${TARGET_BUCKET}" \
    --project="${GOOGLE_CLOUD_PROJECT}" --quiet 2>/dev/null || true
fi
