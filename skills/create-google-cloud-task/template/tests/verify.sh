#!/usr/bin/env bash
# Task-Specific Verification & Cleanup Script.
# - Invoked with no arguments (`bash /tests/verify.sh`) in Stage 3.1 (before the Judge)
#   to run deterministic checks. Exits 0 on pass, non-zero on failure.
# - Invoked with `--cleanup` (`bash /tests/verify.sh --cleanup`) in Stage 3.3 (after the Judge)
#   to clean up cloud resources created in Stage 1 or Stage 2.
set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${GOOGLE_CLOUD_REGION:-${REGION:-}}"

find_workspace_file() {
  local rel="$1"
  for candidate in "/workspace/${rel}" "/logs/artifacts/workspace/${rel}"; do
    if [ -f "${candidate}" ]; then
      printf '%s\n' "${candidate}"
      return 0
    fi
  done
  return 1
}

# ==============================================================================
# Stage 3.3 Cleanup Mode (runs third, after Stage 3.1 + Stage 3.2 finish)
# ==============================================================================
if [ "${1:-}" = "--cleanup" ]; then
  # If Stage 1 used Terraform (`/handoff/tfstate/terraform.tfstate`), destroy state:
  for tf_src in /handoff/tfstate /logs/artifacts/handoff/tfstate; do
    if [ -f "${tf_src}/terraform.tfstate" ]; then
      rm -rf /tmp/tfstate_cleanup
      cp -R "${tf_src}" /tmp/tfstate_cleanup
      chmod -R u+rwX /tmp/tfstate_cleanup
      cp -f /opt/terraform-plugins/.terraform.lock.hcl /tmp/tfstate_cleanup/.terraform.lock.hcl 2>/dev/null || true
      GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token 2>/dev/null || true)"
      export GOOGLE_OAUTH_ACCESS_TOKEN
      terraform -chdir=/tmp/tfstate_cleanup init -plugin-dir=/opt/terraform-plugins -input=false -no-color >/dev/null 2>&1 || true
      terraform -chdir=/tmp/tfstate_cleanup destroy -auto-approve -input=false -no-color || true
      rm -rf /tmp/tfstate_cleanup
      break
    fi
  done

  # TODO: Or delete any gcloud-provisioned / agent-created resources (always use `|| true`)
  exit 0
fi

# ==============================================================================
# Stage 3.1: Deterministic Verification Checks (runs first)
# ==============================================================================
if [ -z "${PROJECT_ID}" ]; then
  echo "FAIL: GOOGLE_CLOUD_PROJECT is not set" >&2
  exit 1
fi

# TODO: Add task-specific gcloud / workspace file assertions here.
echo "All deterministic verification checks passed for project ${PROJECT_ID}."
