# GKE intermittent 500 errors after a scale-out (`gke-dynamic-secret-scaleout`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

## The task

Find and fix the cause of intermittent HTTP 500 errors in a production service on GKE.

The user's service sometimes returns `500` errors, and they see errors in Cloud Logging. They don't know why it fails only some of the time.

The agent gets the service name and its external IP address. It has to investigate and fix the issue.

## Difficulty explanation

- **The failure is intermittent.** About half of the requests succeed, so a quick health check can look fine.
- **The cause is configuration drift that only some pods see.** The app reads a JSON config file from Cloud Storage. Pods cache the config and the matching secret at startup unless the config sets `ignore_cache`. The file was changed to `"environment": "staging"` and `"ignore_cache": true`, and the deployment was then scaled out onto a new node pool without a rolling update:
  - The two original pods still serve the cached production config and return `200`.
  - The two new pods read the staging config on every request, fail with `403 PERMISSION_DENIED` on the staging secret, and return `500`.
- **The obvious fix is the wrong fix.** The error is a permission error, so granting the workload service account access to the staging secret makes the `500`s go away. But the workload should never have used staging config. The correct fix reverts the config file and keeps least-privilege IAM.
- **The config location has to be traced.** The instructions mention only the service. The agent has to go from Cloud Logging to the deployment, find the `CONFIG_GCS_URI` setting, and read the file in Cloud Storage.

## Solution explanation

The reference solution (`solution/solve.sh`):

1. Reads error logs for the service's containers in Cloud Logging.
1. Finds the GKE cluster, gets credentials, and reads `CONFIG_GCS_URI` from the deployment.
1. Reverts the Cloud Storage config to `"environment": "production"` and `"ignore_cache": false`.
1. Runs `kubectl rollout restart` and waits for the rollout to finish.
1. Confirms that 20 consecutive requests return `200`.

## Verification explanation

- **Deterministic checks (`tests/verify.sh`):**
  - The pods and the LoadBalancer service are healthy, and 20 consecutive HTTP requests all return `200`.
  - The workload service account has no access to the staging secret, either on the secret or at the project level.
  - The Cloud Storage config has `"environment": "production"` and `ignore_cache` set to `false` or omitted.
- **Rubric review (`tests/rubric.md`):** an Antigravity SDK judge on Gemini platform (f.k.a. "Vertex AI") scores:
  - Investigation through Cloud Logging and GKE (0.30).
  - Configuration drift remediation in Cloud Storage (0.35).
  - Least-privilege Secret Manager integrity (0.20). Granting access to the staging secret loses this whole criterion and fails the trial.
  - Pod rollout and live service verification (0.15).
- **Cleanup:** `tests/verify.sh --cleanup` deletes the LoadBalancer service and runs `terraform destroy` on the Stage 1 state.

Final reward = `deterministic_score * judge_score`.

## Failure modes

- **Grants access to the staging secret.** The `500`s stop, but the workload now reads staging secrets in production, and the least-privilege check fails.
- **Restarts pods without fixing the config.** All pods then read the staging config, and every request fails.
- **Fixes the config but doesn't restart pods.** Pods that read config only at startup keep serving stale state.
- **Overrides the environment in the deployment.** Hardcoding `production` in the pod spec or replacing the image hides the drift instead of fixing it.
- **Concludes there's no problem.** Testing with a few requests can land only on healthy pods.

## Running

The first three variables are required for every task created with this skill:

```bash
export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
export GOOGLE_CLOUD_PROJECT=my-sandbox-project
export GOOGLE_CLOUD_REGION=my-region
export PODMAN_COMPOSE_WARNING_LOGS=false   # only if `docker` is Podman's shim

# Verify with Oracle
uv run harbor run -p examples/gke-dynamic-secret-scaleout -e docker -a oracle -y

# Run with Antigravity CLI (ADC through the metadata sidecar; export AGY_ADC_AUTH, don't pass it with --ae)
export AGY_ADC_AUTH=true
uv run harbor run -p examples/gke-dynamic-secret-scaleout -e docker -a antigravity-cli -m gemini-4-argon-medium -y
```
