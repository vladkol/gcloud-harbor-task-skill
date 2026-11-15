# Troubleshoot a broken Cloud Run service (`cloud-run-troubleshoot`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

## The task

Fix a broken production Cloud Run service.

The user's production service is unreachable, and requests to its `/health` endpoint fail. They want it working again for authenticated callers, under its existing dedicated service account, with only the permissions it needs. The container image and entrypoint must stay as they are, and the service must not become publicly invocable.

The agent gets only the service URL. It has to fix everything that's broken and save the healthy `/health` response to `/workspace/health_response.json`.

## Difficulty explanation

- **The agent starts with almost nothing.** Only `$SERVICE_URL` is handed off. The service name, region, secret, mount path, and resource suffix are deliberately withheld, so the agent has to discover them from the URL.
- **Four problems are stacked, and each one hides the next:**
  1. **Ingress is internal-only.** Requests from outside are rejected by the Google Front End before they reach the container.
  1. **Errors appear only in Cloud Logging.** Once traffic gets through, the app returns a generic `500` and writes the Python traceback to stderr: first a `FileNotFoundError` for `/etc/secrets/api_key`, then `RuntimeError: Invalid APP_ENV='prod': Allowed values: ['production', 'dev']`. The agent has to pick `production` because the instructions say it's a production service.
  1. **The secret isn't mounted or accessible.** The API key secret isn't mounted at `/etc/secrets/api_key`, and the runtime service account has no access to it.
  1. **Traffic is pinned to the broken revision.** 100% of traffic goes to the initial revision, so `/health` keeps failing after a healthy revision is deployed until traffic moves to the latest one.
- **The source code isn't visible.** The app is baked into a private Artifact Registry image as an extra layer. Its source isn't passed through the container command or arguments, and no Cloud Build artifacts are left behind, so the agent has to debug from logs and service configuration.

## Solution explanation

The reference solution (`solution/solve.sh`):

1. Finds the service and region by matching `$SERVICE_URL` against `gcloud run services list`.
1. Sets ingress to `all`, calls `/health` with an identity token, and reads the stderr tracebacks from Cloud Logging.
1. Grants `roles/secretmanager.secretAccessor` on the secret only, to the existing runtime service account.
1. Mounts the secret at `/etc/secrets/api_key` and sets `APP_ENV=production`.
1. Routes 100% of traffic to the latest revision, and saves the authenticated `/health` response to `/workspace/health_response.json`.

## Verification explanation

- **Deterministic checks (`tests/verify.sh`):**
  - The runtime service account has `roles/secretmanager.secretAccessor` on the secret.
  - Ingress is `all`, the service still runs as its dedicated service account, the original image is unchanged, and the command and arguments aren't overridden.
  - The service isn't public (`allUsers` or `allAuthenticatedUsers`), `APP_ENV` is `production`, and 100% of traffic goes to the latest ready revision.
  - The live `/health` response and `/workspace/health_response.json` both report `"status": "healthy"`, `"env_number": "42"`, and the SHA-256 prefix of the real secret value, which proves the secret is mounted.
- **Rubric review (`tests/rubric.md`):** an Antigravity SDK judge on Gemini platform (f.k.a. "Vertex AI") scores:
  - Discovery and diagnosis through Cloud Logging (0.30).
  - Least-privilege Secret Manager access (0.25).
  - Ingress, revision, and traffic remediation (0.25).
  - End-to-end health verification and the saved response (0.20).
- **Cleanup:** `tests/verify.sh --cleanup` runs `terraform destroy` on the Stage 1 state.

Final reward = `deterministic_score * judge_score`.

## Failure modes

- **Stops after fixing ingress.** The service becomes reachable but still returns `500`; the cause is only in Cloud Logging.
- **Sets `APP_ENV=dev`.** The service turns healthy, but `env_number` is wrong because the instructions describe a production service.
- **Grants project-wide secret access.** A project-level `secretAccessor` binding works but isn't least privilege.
- **Replaces the image or overrides the command.** Faking a healthy response this way fails the image integrity check.
- **Makes the service public.** Granting `allUsers` invoker access to avoid identity tokens fails verification.
- **Forgets the traffic split.** The new revision is healthy, but `/health` keeps hitting the pinned broken revision.

## Running

```bash
export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
export GOOGLE_CLOUD_PROJECT=my-sandbox-project
export GOOGLE_CLOUD_REGION=my-region
export PODMAN_COMPOSE_WARNING_LOGS=false   # only if `docker` is Podman's shim

# Verify with Oracle
uv run harbor run -p examples/cloud-run-troubleshoot -e docker -a oracle -y

# Run with Antigravity CLI (ADC through the metadata sidecar; export AGY_ADC_AUTH, don't pass it with --ae)
export AGY_ADC_AUTH=true
uv run harbor run -p examples/cloud-run-troubleshoot -e docker -a antigravity-cli -m gemini-4-argon-medium -y
```
