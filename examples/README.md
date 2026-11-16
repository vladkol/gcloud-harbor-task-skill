# Materialized Example Tasks

Example task are maintained **in [skills/create-google-cloud-task/examples](../skills/create-google-cloud-task/examples)**
as **overlays** on top of the [task template](skills/create-google-cloud-task/template).

Complete, runnable Harbor example tasks live in this directory locally (`examples/<task>/`, gitignored except for this `README.md`). Two scripts move example tasks in **opposite directions** between the compact overlays committed inside the skill and full runnable tasks here:

| Script | Audience | Direction | What it does |
|---|---|---|---|
| [`skills/create-google-cloud-task/scripts/materialize-examples.sh`](../skills/create-google-cloud-task/scripts/materialize-examples.sh) | Users & agents | `template/` + overlay -> `examples/<task>/` | Copies [`template/`](../skills/create-google-cloud-task/template) and overlays [`skills/.../examples/<task>/`](../skills/create-google-cloud-task/examples) onto it to produce complete, runnable Harbor tasks |
| [`scripts/sync-example-overlays.sh`](../scripts/sync-example-overlays.sh) | Repository maintainers | `examples/<task>/` - `template/` -> overlay | Extracts **only** changed and added task-specific files from `examples/<task>/` back into `skills/.../examples/<task>/` (verifying shared-infra and round-trip invariants) |

## 1. Materialize runnable tasks (`template/` + overlay -> `examples/<task>/`)

From the repository root:

```bash
# Materialize all example tasks into examples/<task>/
./skills/create-google-cloud-task/scripts/materialize-examples.sh

# Materialize only specific task(s)
./skills/create-google-cloud-task/scripts/materialize-examples.sh gcs-bucket cloud-run-troubleshoot

# List available example tasks
./skills/create-google-cloud-task/scripts/materialize-examples.sh --list
```

## 2. Sync edits back to overlays (`examples/<task>/` -> `skills/.../examples/<task>/`)

After editing or adding a task under `examples/<task>/`, extract its changed and added task-specific files back into the skill's overlays:

```bash
./scripts/sync-example-overlays.sh
./scripts/sync-example-overlays.sh --check
```
