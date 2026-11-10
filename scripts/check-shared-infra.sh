#!/usr/bin/env bash
# Verify shared-infrastructure invariants:
#   1. No overlay under skills/create-google-cloud-task/examples/<task>/ may contain
#      shared-infrastructure files.
#   2. Every materialized task under examples/<task>/ (if any exist) carries shared
#      infrastructure byte-and-mode identical to skills/create-google-cloud-task/template/.
#
# Shared (never task-specific) paths:
#   environment/            (Dockerfile, compose, metadata sidecar, scripts, mcp/)
#   tests/docker-compose.yaml
#   tests/resources/        (verifier test.sh, judge.py, Dockerfile)
set -euo pipefail
shopt -s nullglob

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
TEMPLATE="${ROOT}/skills/create-google-cloud-task/template"
OVERLAYS="${ROOT}/skills/create-google-cloud-task/examples"
SHARED_PATHS=(environment tests/docker-compose.yaml tests/resources)

files_same_mode_and_bytes() {
  local a="$1" b="$2"
  [ -f "${a}" ] && [ -f "${b}" ] || return 1
  cmp -s "${a}" "${b}" || return 1
  if [ -x "${a}" ]; then
    [ -x "${b}" ]
  else
    [ ! -x "${b}" ]
  fi
}

trees_match() {
  local a="$1" b="$2"
  if [ -f "${a}" ] || [ -f "${b}" ]; then
    files_same_mode_and_bytes "${a}" "${b}"
    return $?
  fi
  [ -d "${a}" ] && [ -d "${b}" ] || return 1
  local list_a list_b rel
  list_a="$(cd "${a}" && find . \( -name '__pycache__' -o -name '.DS_Store' -o -name '.ruff_cache' -o -name '.pytest_cache' -o -name '.mypy_cache' -o -name '.terraform' \) -prune -o -type f -print | LC_ALL=C sort)"
  list_b="$(cd "${b}" && find . \( -name '__pycache__' -o -name '.DS_Store' -o -name '.ruff_cache' -o -name '.pytest_cache' -o -name '.mypy_cache' -o -name '.terraform' \) -prune -o -type f -print | LC_ALL=C sort)"
  [ "${list_a}" = "${list_b}" ] || return 1
  while IFS= read -r rel; do
    [ -n "${rel}" ] || continue
    rel="${rel#./}"
    files_same_mode_and_bytes "${a}/${rel}" "${b}/${rel}" || return 1
  done <<<"${list_a}"
}

status=0

# 1. Overlays must never touch shared infrastructure.
for overlay_dir in "${OVERLAYS}"/*/; do
  task="$(basename "${overlay_dir%/}")"
  for rel in "${SHARED_PATHS[@]}"; do
    if [ -e "${overlay_dir}${rel}" ]; then
      echo "FORBIDDEN: skills/create-google-cloud-task/examples/${task}/${rel} touches shared infrastructure." >&2
      status=1
    fi
  done
done

# 2. Any materialized examples/<task>/ must match template shared infrastructure.
for task_dir in "${ROOT}"/examples/*/; do
  task="$(basename "${task_dir%/}")"
  for rel in "${SHARED_PATHS[@]}"; do
    if ! trees_match "${TEMPLATE}/${rel}" "${task_dir}${rel}"; then
      echo "DRIFT: examples/${task}/${rel} differs from the template:" >&2
      diff -r -q -x __pycache__ -x .DS_Store -x .ruff_cache -x .pytest_cache -x .mypy_cache -x .terraform "${TEMPLATE}/${rel}" "${task_dir}${rel}" >&2 || true
      status=1
    fi
  done
done

if [ "${status}" -eq 0 ]; then
  echo "OK: shared infrastructure matches the template and is absent from all overlays."
else
  echo "Fix: re-materialize examples via skills/create-google-cloud-task/scripts/materialize-examples.sh (never edit shared files per task)." >&2
fi
exit "${status}"
