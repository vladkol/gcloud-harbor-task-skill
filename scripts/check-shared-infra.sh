#!/usr/bin/env bash
# Verify that every full example task under examples/ carries the shared infrastructure
# byte-for-byte identical to the skill template. Shared (never task-specific) paths:
#   environment/            (Dockerfile, compose, metadata sidecar, scripts, mcp/)
#   tests/docker-compose.yaml
#   tests/resources/        (verifier test.sh, judge.py, Dockerfile)
# Exits non-zero and lists the differences on drift.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEMPLATE="${ROOT}/skills/create-google-cloud-task/template"
SHARED_PATHS=(environment tests/docker-compose.yaml tests/resources)

status=0
for task_dir in "${ROOT}"/examples/*/; do
  task="$(basename "${task_dir}")"
  for rel in "${SHARED_PATHS[@]}"; do
    if ! diff -r -q -x __pycache__ -x .DS_Store "${TEMPLATE}/${rel}" "${task_dir}${rel}" >/dev/null 2>&1; then
      echo "DRIFT: examples/${task}/${rel} differs from the template:" >&2
      diff -r -q -x __pycache__ -x .DS_Store "${TEMPLATE}/${rel}" "${task_dir}${rel}" >&2 || true
      status=1
    fi
  done
done

if [ "${status}" -eq 0 ]; then
  echo "OK: shared infrastructure is identical to the template in all examples."
else
  echo "Fix: rsync -a --delete <template>/<path> examples/<task>/<path> (never edit shared files per task)." >&2
fi
exit "${status}"
