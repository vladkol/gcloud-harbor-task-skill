#!/usr/bin/env bash
# Reverse sync (runnable task -> compact overlay) for repository maintainers:
# extracts only the task-specific files changed or added over
# skills/create-google-cloud-task/template/ from materialized tasks in examples/<task>/
# and writes them into skills/create-google-cloud-task/examples/<task>/.
#
# Forward direction (template + overlay -> runnable task):
#   skills/create-google-cloud-task/scripts/materialize-examples.sh
#
# Usage: scripts/sync-example-overlays.sh [--check] [<task> ...]
#   --check  do not write; verify overlays exclude shared/unchanged files, contain no
#            legacy .patch files, and (for any materialized examples/<task>/) are up to
#            date and round-trip cleanly.
set -euo pipefail
shopt -s nullglob

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
TEMPLATE="${ROOT}/skills/create-google-cloud-task/template"
OVERLAYS="${ROOT}/skills/create-google-cloud-task/examples"
MATERIALIZE="${ROOT}/skills/create-google-cloud-task/scripts/materialize-examples.sh"

CHECK=false
REQUESTED_TASKS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --check)
      CHECK=true
      shift
      ;;
    -*)
      echo "ERROR: unknown option: $1" >&2
      exit 1
      ;;
    *)
      REQUESTED_TASKS+=("$1")
      shift
      ;;
  esac
done

"${ROOT}/scripts/check-shared-infra.sh" >/dev/null

is_shared_rel() {
  case "$1" in
    environment|environment/*|tests/docker-compose.yaml|tests/resources|tests/resources/*)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

files_identical() {
  local a="$1" b="$2"
  [ -f "${a}" ] && [ -f "${b}" ] || return 1
  cmp -s "${a}" "${b}" || return 1
  if [ -x "${a}" ]; then
    [ -x "${b}" ]
  else
    [ ! -x "${b}" ]
  fi
}

list_rel_files() {
  local base="$1"
  (
    cd "${base}"
    find . \( -name '__pycache__' -o -name '.DS_Store' -o -name '.ruff_cache' -o -name '.pytest_cache' -o -name '.mypy_cache' -o -name '.terraform' \) -prune -o -type f -print | LC_ALL=C sort
  )
}

trees_identical() {
  local a="$1" b="$2"
  [ -d "${a}" ] && [ -d "${b}" ] || return 1
  local list_a list_b rel
  list_a="$(list_rel_files "${a}")"
  list_b="$(list_rel_files "${b}")"
  [ "${list_a}" = "${list_b}" ] || return 1
  while IFS= read -r rel; do
    [ -n "${rel}" ] || continue
    rel="${rel#./}"
    files_identical "${a}/${rel}" "${b}/${rel}" || return 1
  done <<<"${list_a}"
}

build_overlay() {
  local task_dir="$1" out_dir="$2" task rel
  task="$(basename "${task_dir%/}")"
  mkdir -p "${out_dir}"

  # Every non-shared file in template/ must still exist in task_dir (overlays cannot delete files).
  while IFS= read -r rel; do
    [ -n "${rel}" ] || continue
    rel="${rel#./}"
    is_shared_rel "${rel}" && continue
    if [ ! -f "${task_dir}/${rel}" ]; then
      echo "ERROR: examples/${task}/${rel} is missing (overlays cannot delete template files)." >&2
      return 1
    fi
  done <<<"$(list_rel_files "${TEMPLATE}")"

  # Copy only files added or changed (bytes or executable bit) relative to template/.
  while IFS= read -r rel; do
    [ -n "${rel}" ] || continue
    rel="${rel#./}"
    is_shared_rel "${rel}" && continue
    if [ ! -f "${TEMPLATE}/${rel}" ] || ! files_identical "${TEMPLATE}/${rel}" "${task_dir}/${rel}"; then
      mkdir -p "$(dirname "${out_dir}/${rel}")"
      cp -Pp "${task_dir}/${rel}" "${out_dir}/${rel}"
    fi
  done <<<"$(list_rel_files "${task_dir}")"
}

check_overlay_clean() {
  local overlay_dir="$1" task rel count=0 rc=0
  task="$(basename "${overlay_dir%/}")"
  if [ -n "$(cd "${overlay_dir}" && find . \( -name '__pycache__' -o -name '.DS_Store' -o -name '.ruff_cache' -o -name '.pytest_cache' -o -name '.mypy_cache' -o -name '.terraform' \) -print -quit)" ]; then
    echo "JUNK: skills/create-google-cloud-task/examples/${task} contains cache or OS junk files" >&2
    rc=1
  fi
  while IFS= read -r rel; do
    [ -n "${rel}" ] || continue
    rel="${rel#./}"
    count=$((count + 1))
    if is_shared_rel "${rel}"; then
      echo "FORBIDDEN: skills/create-google-cloud-task/examples/${task}/${rel} is shared infrastructure" >&2
      rc=1
    elif [ -f "${TEMPLATE}/${rel}" ] && files_identical "${TEMPLATE}/${rel}" "${overlay_dir}/${rel}"; then
      echo "UNCHANGED: skills/create-google-cloud-task/examples/${task}/${rel} is identical to template/" >&2
      rc=1
    fi
  done <<<"$(list_rel_files "${overlay_dir}")"
  if [ "${count}" -eq 0 ]; then
    echo "EMPTY: skills/create-google-cloud-task/examples/${task} contains no files" >&2
    rc=1
  fi
  return "${rc}"
}

work_tmp="$(mktemp -d)"
trap 'rm -rf "${work_tmp}"' EXIT

if "${CHECK}"; then
  status=0
  legacy_patches=("${OVERLAYS}"/*.patch)
  if [ "${#legacy_patches[@]}" -gt 0 ]; then
    echo "LEGACY: remove *.patch files under skills/create-google-cloud-task/examples/" >&2
    status=1
  fi

  overlay_dirs=("${OVERLAYS}"/*/)
  if [ "${#overlay_dirs[@]}" -eq 0 ]; then
    echo "EMPTY: no task directories found under skills/create-google-cloud-task/examples/" >&2
    exit 1
  fi

  for overlay_dir in "${overlay_dirs[@]}"; do
    check_overlay_clean "${overlay_dir%/}" || status=1
  done

  # Validate any materialized tasks present in examples/<task>/.
  mat_dirs=()
  if [ "${#REQUESTED_TASKS[@]}" -gt 0 ]; then
    for t in "${REQUESTED_TASKS[@]}"; do
      [ -d "${ROOT}/examples/${t}" ] || { echo "MISSING: examples/${t} is not materialized" >&2; exit 1; }
      mat_dirs+=("${ROOT}/examples/${t}")
    done
  else
    for d in "${ROOT}"/examples/*/; do
      mat_dirs+=("${d%/}")
    done
  fi

  if [ "${#mat_dirs[@]}" -gt 0 ]; then
    for task_dir in "${mat_dirs[@]}"; do
      task="$(basename "${task_dir}")"
      gen_dir="${work_tmp}/gen/${task}"
      if ! build_overlay "${task_dir}" "${gen_dir}"; then
        status=1
      elif [ ! -d "${OVERLAYS}/${task}" ] || ! trees_identical "${gen_dir}" "${OVERLAYS}/${task}"; then
        echo "STALE: skills/create-google-cloud-task/examples/${task} is out of date; run scripts/sync-example-overlays.sh" >&2
        status=1
      else
        "${MATERIALIZE}" -o "${work_tmp}/rt" "${task}" >/dev/null
        if ! trees_identical "${task_dir}" "${work_tmp}/rt/${task}"; then
          echo "BROKEN: skills/create-google-cloud-task/examples/${task} does not reproduce examples/${task}" >&2
          status=1
        fi
      fi
    done
  fi

  [ "${status}" -eq 0 ] && echo "OK: example overlays are clean and match template/ + examples/."
  exit "${status}"
fi

# Write mode: sync materialized examples/<task>/ -> skills/create-google-cloud-task/examples/<task>/
target_dirs=()
if [ "${#REQUESTED_TASKS[@]}" -gt 0 ]; then
  for t in "${REQUESTED_TASKS[@]}"; do
    [ -d "${ROOT}/examples/${t}" ] || { echo "ERROR: examples/${t} does not exist" >&2; exit 1; }
    target_dirs+=("${ROOT}/examples/${t}")
  done
else
  for d in "${ROOT}"/examples/*/; do
    target_dirs+=("${d%/}")
  done
fi

if [ "${#target_dirs[@]}" -eq 0 ]; then
  echo "ERROR: no materialized tasks found in examples/; run skills/create-google-cloud-task/scripts/materialize-examples.sh first." >&2
  exit 1
fi

for task_dir in "${target_dirs[@]}"; do
  task="$(basename "${task_dir}")"
  build_overlay "${task_dir}" "${work_tmp}/gen/${task}"
  check_overlay_clean "${work_tmp}/gen/${task}"
done

mkdir -p "${OVERLAYS}"
rm -f "${OVERLAYS}"/*.patch
for task_dir in "${target_dirs[@]}"; do
  task="$(basename "${task_dir}")"
  rm -rf "${OVERLAYS}/${task}"
  cp -RPp "${work_tmp}/gen/${task}" "${OVERLAYS}/${task}"
  "${MATERIALIZE}" -o "${work_tmp}/rt" "${task}" >/dev/null
  if ! trees_identical "${task_dir}" "${work_tmp}/rt/${task}"; then
    echo "BROKEN: overlay for ${task} did not round-trip to examples/${task}" >&2
    exit 1
  fi
done

echo "Synced ${#target_dirs[@]} example overlay(s) to ${OVERLAYS#"${ROOT}/"} (all round-trip)."
