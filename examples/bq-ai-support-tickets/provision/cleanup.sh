#!/usr/bin/env bash
# Shutdown safety net for bq-ai-support-tickets (run by the `cleanup` service when the
# environment stops before verification). Idempotent: it also runs after Stage 3.3.
# Available: GOOGLE_CLOUD_PROJECT, RESOURCE_SUFFIX and variables from agent_env.sh.
set -uo pipefail

[ -n "${RESOURCE_SUFFIX:-}" ] || exit 0
# Keep in sync with tests/verify.sh (--cleanup); the cleanup and verifier containers run in separate stacks.
# Delete the provisioned dataset plus any dataset the agent created with the trial suffix.
for ds in $(bq --project_id="${GOOGLE_CLOUD_PROJECT}" ls --max_results=1000 --format=json 2>/dev/null |
  python3 -c 'import json,sys; [print(d["datasetReference"]["datasetId"]) for d in json.load(sys.stdin) or []]' 2>/dev/null |
  grep -F -- "${RESOURCE_SUFFIX}"); do
  bq --project_id="${GOOGLE_CLOUD_PROJECT}" rm -r -f -d "${GOOGLE_CLOUD_PROJECT}:${ds}" >/dev/null 2>&1 || true
done
