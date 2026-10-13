#!/usr/bin/env bash
# Reference Oracle Solution (Task-Specific).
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

# TODO: Implement reference solution for `-a oracle` testing.
