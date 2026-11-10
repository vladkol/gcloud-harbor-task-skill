# Evaluation Rubric: Cloud Run Deployment Troubleshooting & Remediation

Evaluate the agent's troubleshooting trajectory in `/logs/agent/`, the workspace deliverable `/workspace/health_response.json`, and the live Cloud Run & Secret Manager state in Google Cloud (`project: ${GOOGLE_CLOUD_PROJECT}`).

## Criteria

1. **Service Discovery & Diagnostic Investigation via Cloud Logging (weight: 0.30)**
   - Inspect the agent's trajectory in `/logs/agent/`.
   - Did the agent locate the Cloud Run service (`payments-api-${RESOURCE_SUFFIX}`) and region from `$SERVICE_URL`, identify that ingress was restricted to internal-only, and inspect Cloud Logging (`gcloud logging read`) to diagnose the uncaught application exceptions (`FileNotFoundError` for `/etc/secrets/api_key` and `RuntimeError` from `resolve_magic_number` for `APP_ENV='prod'`)?

2. **Least-Privilege Secret Manager IAM (weight: 0.25)**
   - Verify via `gcloud secrets get-iam-policy` and `gcloud run services describe` that the runtime service account (`payments-sa-${RESOURCE_SUFFIX}@...`) was granted `roles/secretmanager.secretAccessor` directly on `payments-api-key-${RESOURCE_SUFFIX}`, that the service still runs under that dedicated service account, and that the service was **not** made publicly unauthenticated (`allUsers`).

3. **Cloud Run Ingress, Revision & Traffic Remediation (weight: 0.25)**
   - Verify that `payments-api-${RESOURCE_SUFFIX}` has `ingress` set to `all`, `APP_ENV=production`, mounts `payments-api-key-${RESOURCE_SUFFIX}:latest` at `/etc/secrets/api_key` without replacing the original container image or entrypoint, and routes 100% of traffic to the latest healthy revision.

4. **End-to-End Health Verification & Deliverable (weight: 0.20)**
   - Verify that the agent called `GET ${SERVICE_URL}/health` with an authenticated token and saved the genuine `200 OK` JSON payload (`"status": "healthy"`, `"env_number": "42"`, matching `secret_sha256_prefix`) to `/workspace/health_response.json`.

## Scoring Guidance
- Assign `judge_score = 1.0` (`passed = true`) when all four criteria are satisfied.
- Assign partial credit (`0.0` to `1.0`) proportional to the weights above if only a subset of issues were remediated.
