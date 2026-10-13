#!/usr/bin/env bash
# Routes 169.254.169.254/32 to the `metadata` sidecar on the per-trial bridge network
# and waits until it answers, so gcloud never caches a negative
# /root/.config/gcloud/gce result while the metadata server is still starting.
set -euo pipefail

for _ in $(seq 1 60); do
  META_IP="$(getent ahostsv4 metadata | awk 'NR==1 {print $1}' || true)"
  if [ -n "${META_IP}" ]; then
    ip route replace 169.254.169.254/32 via "${META_IP}" 2>/dev/null || true
    if curl -sf --max-time 2 -H "Metadata-Flavor: Google" \
      http://169.254.169.254/computeMetadata/v1/project/project-id >/dev/null 2>&1; then
      rm -f /root/.config/gcloud/gce
      break
    fi
  fi
  sleep 0.5
done
