#!/usr/bin/env bash
# Materialize complete, runnable Harbor example tasks by copying
# skills/create-google-cloud-task/template/ and overlaying the task-specific
# changed/added files from skills/create-google-cloud-task/examples/<task>/.
#
# Usage:
#   materialize-examples.sh [-o|--output <dir>] [<task> ...]
#   materialize-examples.sh --list
set -euo pipefail
shopt -s nullglob

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
TEMPLATE_DIR="${SKILL_DIR}/template"
OVERLAYS_DIR="${SKILL_DIR}/examples"

usage() {
  cat <<'EOF'
Usage:
  materialize-examples.sh [-o|--output <dir>] [<task> ...]
  materialize-examples.sh --list

Options:
  -o, --output <dir>  Parent directory where <task>/ folders are written.
                      Defaults to <repo-root>/examples when inside this repository,
                      or ./examples otherwise.
  --list              List available example task names and exit.
  -h, --help          Show this help message.
EOF
}

OUT_DIR=""
LIST_ONLY=false
TASKS=()

while [ $# -gt 0 ]; do
  case "$1" in
    -o|--output)
      [ $# -ge 2 ] || { echo "ERROR: $1 requires a directory argument" >&2; exit 1; }
      OUT_DIR="$2"
      shift 2
      ;;
    --list)
      LIST_ONLY=true
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "ERROR: unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
    *)
      TASKS+=("$1")
      shift
      ;;
  esac
done

available_tasks=()
for d in "${OVERLAYS_DIR}"/*/; do
  available_tasks+=("$(basename "${d%/}")")
done

if "${LIST_ONLY}"; then
  if [ "${#available_tasks[@]}" -gt 0 ]; then
    for t in "${available_tasks[@]}"; do
      echo "${t}"
    done
  fi
  exit 0
fi

if [ "${#available_tasks[@]}" -eq 0 ]; then
  echo "ERROR: no example task overlays found in ${OVERLAYS_DIR}" >&2
  exit 1
fi

if [ "${#TASKS[@]}" -eq 0 ]; then
  TASKS=("${available_tasks[@]}")
else
  for t in "${TASKS[@]}"; do
    if [ ! -d "${OVERLAYS_DIR}/${t}" ]; then
      echo "ERROR: unknown example task '${t}' (run with --list to see available tasks)" >&2
      exit 1
    fi
  done
fi

if [ -z "${OUT_DIR}" ]; then
  if [ -f "${SKILL_DIR}/../../scripts/sync-example-overlays.sh" ] || [ -f "${SKILL_DIR}/../../scripts/check-shared-infra.sh" ]; then
    OUT_DIR="$(cd "${SKILL_DIR}/../.." && pwd -P)/examples"
  else
    OUT_DIR="${PWD}/examples"
  fi
fi

# Resolve canonical output path before touching disk so we never clobber SKILL_DIR.
out_parent="$(dirname "${OUT_DIR}")"
mkdir -p "${out_parent}"
OUT_ABS="$(cd "${out_parent}" && pwd -P)/$(basename "${OUT_DIR}")"
case "${OUT_ABS}/" in
  "${SKILL_DIR}/"*)
    echo "ERROR: output directory (${OUT_ABS}) is inside the skill directory (${SKILL_DIR}); pass -o <dir> outside the skill." >&2
    exit 1
    ;;
esac

copy_layer() {
  local src="$1" dst="$2"
  if command -v rsync >/dev/null 2>&1; then
    rsync -a \
      --exclude '__pycache__' \
      --exclude '.DS_Store' \
      --exclude '.ruff_cache' \
      --exclude '.pytest_cache' \
      --exclude '.mypy_cache' \
      --exclude '.terraform' \
      "${src}/" "${dst}/"
  else
    (
      cd "${src}"
      find . \( -name '__pycache__' -o -name '.DS_Store' -o -name '.ruff_cache' -o -name '.pytest_cache' -o -name '.mypy_cache' -o -name '.terraform' \) -prune -o -type f -print | while IFS= read -r rel; do
        rel="${rel#./}"
        mkdir -p "$(dirname "${dst}/${rel}")"
        rm -f "${dst}/${rel}"
        cp -Pp "${src}/${rel}" "${dst}/${rel}"
      done
    )
  fi
}

mkdir -p "${OUT_ABS}"
for task in "${TASKS[@]}"; do
  dest="${OUT_ABS}/${task}"
  rm -rf "${dest}"
  mkdir -p "${dest}"
  copy_layer "${TEMPLATE_DIR}" "${dest}"
  copy_layer "${OVERLAYS_DIR}/${task}" "${dest}"
done

echo "Materialized ${#TASKS[@]} example task(s) into ${OUT_ABS}:"
for task in "${TASKS[@]}"; do
  echo "  - ${OUT_ABS}/${task}"
done
