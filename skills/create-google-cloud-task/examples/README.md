# Example task overlays against `template/`

Each `<task>/` folder here contains **only the task-specific files changed or added over [`../template/`](../template)**. Browse a folder directly to see every file a real task touches and nothing else:

| Overlay folder | What it demonstrates |
|---|---|
| [`bq-ai-support-tickets/`](bq-ai-support-tickets) | BigQuery generative AI task: `bq` provisioning of synthetic data with planted ground truth + `cleanup.sh` suffix sweep, the agent chooses how to use Gemini in BigQuery (`AI.AGG` recommended, not required), verification by keyword themes + `INFORMATION_SCHEMA.JOBS_BY_USER`, rubric that rewards scale awareness |
| [`bq-partner-rls-leak/`](bq-partner-rls-leak) | BigQuery incident forensics & remediation: Cloud Run + BigQuery stored-procedure SQLi escalating Row-Level Security (`ROW ACCESS POLICY`) with anti-forensic cover-up |
| [`bq-partner-rls-leak-v2/`](bq-partner-rls-leak-v2) | Advanced BigQuery forensics: randomized per-trial ground truth, live background traffic, compliance time-window constraint (`$INCIDENT_WINDOW_START_UTC`), and mandatory cross-source `tx_id` correlation across Cloud Run logs and BigQuery job history |
| [`cloud-run-deploy-hermes-ssh/`](cloud-run-deploy-hermes-ssh) | Open-ended build task: nothing pre-provisioned, agent creates all resources (suffix-keyed `cleanup.sh` sweep), extra roles in the boundary for SSH (IAP tunnel, OS Login), verifier SSHes into a Cloud Run instance and hands the transcript to the judge |
| [`cloud-run-troubleshoot/`](cloud-run-troubleshoot) | Complex task: Terraform provisioning, a Python app packaged into Artifact Registry, multiple layered obstacles, `IDENTITY_ENDPOINT_ENABLED`, a weighted rubric |
| [`gcs-bucket/`](gcs-bucket) | Simple task: `gcloud` provisioning with `ERR` rollback, `provision/cleanup.sh` for the shutdown safety net, workspace-file + bucket-state verification (`tests/rubric.md` inherited unchanged from `template/`) |
| [`gke-dynamic-secret-scaleout/`](gke-dynamic-secret-scaleout) | GKE troubleshooting task: Terraform + `kubectl` provisioning, GCS config drift + node-pool scale-out without rolling update causing ~50% HTTP 500s (`PERMISSION_DENIED` on training secret), least-privilege secret access verification |
| [`google-cloud-permissions-audit/`](google-cloud-permissions-audit) | Sandbox-boundary task: Terraform provisioning, checks that the metadata lockdown and identity-token gating hold, custom rubric |
| [`sfdc-datalake-analytics/`](sfdc-datalake-analytics) | Data-lake capability task: Stage 1 seeds a trial GCS bucket with 13 Salesforce Parquet files + `sfdc_metadata.json` with zero pre-enabled analytics APIs; agent discovers BigQuery + Knowledge Catalog (`dataplex`) + Conversational Analytics API (`geminidataanalytics`); unseen live Q&A verified via `ca-bq-job=true` in `INFORMATION_SCHEMA.JOBS_BY_USER` |

Rules:
- **Shared infrastructure never appears in an overlay:** `environment/`, `tests/docker-compose.yaml`, `tests/resources/`. Files identical to `../template/` are omitted too.
- **Two opposite scripts manage overlays vs. runnable tasks:**
  - **Forward (`template/` + overlay -> runnable task, for users & agents):** [`../scripts/materialize-examples.sh`](../scripts/materialize-examples.sh) copies `../template/` and overlays `<task>/` onto it to produce a complete Harbor task.
  - **Reverse (`examples/<task>/` - `template/` -> overlay, for repo maintainers):** `scripts/sync-example-overlays.sh` at the repository root extracts only changed/added files from `examples/<task>/` back into `<task>/` (`--check` verifies invariants and round-tripping).

To materialize complete, runnable Harbor tasks, run [`../scripts/materialize-examples.sh`](../scripts/materialize-examples.sh):

```bash
# Materialize all examples (defaults to <repo-root>/examples when in this repo, or ./examples standalone)
./skills/create-google-cloud-task/scripts/materialize-examples.sh

# Or materialize a single task to a custom directory
./skills/create-google-cloud-task/scripts/materialize-examples.sh -o /path/to/tasks gcs-bucket
```

That is equivalent to copying `template/` and overlaying `<task>/` onto it (note the trailing `/.` so `cp` merges into the existing target directory rather than nesting `<task>/<task>`):

```bash
mkdir -p examples/gcs-bucket
cp -rf skills/create-google-cloud-task/template/. examples/gcs-bucket/
cp -rf skills/create-google-cloud-task/examples/gcs-bucket/. examples/gcs-bucket/
```
