# GKE Dynamic Secret Access & Node Scale-Out Failure (`gke-dynamic-secret-scaleout`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

## How the Incident Is Provisioned in Stage 1 (`provision/main.tf` + `provision/provision.sh`)

1. **Pre-Provisioned Infrastructure**:
   - Stage 1 uses Terraform (`provision/main.tf`) and `provision/push_image.py` to package [`provision/app.py`](./provision/app.py) onto `python:3.12-slim` into a private Artifact Registry image (`model-router:v1`), create a Cloud Storage bucket (`gs://harbor-gke-cfg-${RESOURCE_SUFFIX}`), create two Secret Manager secrets (`production-secret-${RESOURCE_SUFFIX}` and `staging-secret-${RESOURCE_SUFFIX}`), and create a GKE cluster (`gke-cluster-${RESOURCE_SUFFIX}`) with an initial node pool (`default-pool`, 1 node).
   - The workload's IAM Service Account (`gke-wkld-sa-${RESOURCE_SUFFIX}@${GOOGLE_CLOUD_PROJECT}.iam.gserviceaccount.com`) is granted `roles/storage.objectViewer` on the configuration bucket and `roles/secretmanager.secretAccessor` **only** on `production-secret-${RESOURCE_SUFFIX}` (not on `staging-secret-${RESOURCE_SUFFIX}`).

2. **Stable State Deployment**:
   - `gs://harbor-gke-cfg-${RESOURCE_SUFFIX}/config.json` is initialized with `{"environment": "production", "ignore_cache": false}`.
   - The Kubernetes Deployment (`model-router-${RESOURCE_SUFFIX}`, 2 replicas, constrained with `topologySpreadConstraints` `maxSkew: 1` on `kubernetes.io/hostname`) and `LoadBalancer` Service (`$SERVICE_NAME`) are deployed.
   - Both initial pods start on `default-pool`, read `config.json`, fetch `production-secret-${RESOURCE_SUFFIX}`, and cache the configuration and secret payload in memory.

3. **Fault Injection & Node Scale-Out (Without Rolling Update)**:
   - `gs://harbor-gke-cfg-${RESOURCE_SUFFIX}/config.json` is overwritten with `{"environment": "staging", "ignore_cache": true}`.
   - A second node pool (`scaleout-pool`, 1 node) is added to the GKE cluster and the Deployment is scaled from 2 to 4 replicas.
   - Because of `topologySpreadConstraints`, the 2 new pods are scheduled onto `scaleout-pool` while the 2 original pods remain untouched on `default-pool`.
   - The 2 original pods continue serving cached `"production"` responses (`200 OK`), while the 2 new pods read `"environment": "staging"` and `"ignore_cache": true` on every request, fail with `403 PERMISSION_DENIED` (`secretmanager.versions.access` on `staging-secret-${RESOURCE_SUFFIX}`), log the error to Cloud Logging, and return `500 Internal Server Error`.

## What the Agent Must Do

- The agent is given only `$SERVICE_NAME` and `$SERVICE_IP` (in `/workspace/resources.txt` and environment variables).
- It must inspect Cloud Logging and the GKE Deployment, trace `CONFIG_GCS_URI` to `gs://harbor-gke-cfg-${RESOURCE_SUFFIX}/config.json`, revert the configuration JSON to `"environment": "production"` and `"ignore_cache": false`, ensure all pods pick up the reverted configuration (e.g. via `kubectl rollout restart`), and preserve least-privilege IAM (never granting the workload service account access to `staging-secret-${RESOURCE_SUFFIX}`).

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
uv run harbor run -p examples/gke-dynamic-secret-scaleout -e docker -a antigravity-cli -m google/gemini-3.8-flash --ak reasoning_effort=medium -y
```
