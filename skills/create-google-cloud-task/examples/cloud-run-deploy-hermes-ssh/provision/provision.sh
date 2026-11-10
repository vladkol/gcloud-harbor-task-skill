#!/usr/bin/env bash
# Stage 1 for cloud-run-deploy-hermes-ssh.
# Nothing is pre-provisioned: the agent creates everything (service account, API enablement,
# the deployment). Stage 1 only hands off the naming suffix and the preferred region.
# Agent-created resources are deleted by provision/cleanup.sh (shutdown safety net) and by
# `tests/verify.sh --cleanup` (Stage 3.3), both keyed on RESOURCE_SUFFIX.
set -euo pipefail

{
  printf 'export RESOURCE_SUFFIX="%s"\n' "${RESOURCE_SUFFIX}"
  printf 'export GOOGLE_CLOUD_REGION="%s"\n' "${GOOGLE_CLOUD_REGION}"
} >>"${AGENT_ENV_FILE}"

cat <<EOF >"${RESOURCES_FILE}"
Google Cloud environment:
- Project ID: ${GOOGLE_CLOUD_PROJECT}
- Preferred region: ${GOOGLE_CLOUD_REGION}
- Resource Suffix: ${RESOURCE_SUFFIX} (include it in the name of every resource you create)
EOF

echo "[provision] Pre-provisioning complete (nothing to create)."
