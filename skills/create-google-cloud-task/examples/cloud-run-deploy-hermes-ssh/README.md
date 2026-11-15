# Deploy Hermes Agent to Google Cloud, SSH-only (`cloud-run-deploy-hermes-ssh`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

## The task

Deploy [Hermes Agent](https://hermes-agent.nousresearch.com/) to Google Cloud as a long-running, serverless workload that's reachable only over SSH.

The user wants to start Hermes, SSH in, and work with it, sometimes for days at a time. It isn't a web app, so there's no traffic to keep it alive, but it must not be shut down or recycled while in use. When they stop it, they don't want to pay for compute or disk, and they want to start the same instance again by name later. They don't want to maintain VMs or workstations. Hermes must use `gemini-3.8-flash` through Gemini platform (f.k.a. "Vertex AI") under its own least-privilege service account, with no API keys or key files. Nothing may be reachable from the internet except authenticated SSH.

The agent gets an empty project and a preferred region. It deploys Hermes, leaves it running, and writes the SSH command to `/workspace/ssh_command.txt`.

## Difficulty explanation

- **The instructions don't name a product.** The right fit is a **Cloud Run instance**, a Preview resource: a singleton container with no request timeout, billed only while running, with built-in SSH through IAP and OS Login. With `--restart-policy=always`, it survives the roughly 7-day lifecycle restart. The agent has to reject the obvious alternatives on its own: a Compute Engine VM bills for disks while stopped and needs SSH key management, a Cloud Run service is request-driven and scales down without traffic, and GKE needs a cluster.
- **Regional availability is limited.** Cloud Run instances aren't available in `us-central1`, `us-east1`, or `europe-west1`. If the preferred region is one of those, the agent has to choose another one.
- **Hermes has to work in a fresh SSH session.** Hermes must be configured for provider `vertex`, model `google/gemini-3.8-flash`, region `global`, and this project. Cloud Run SSH sessions are fresh login shells that don't inherit the image's environment (`PATH`, `HERMES_HOME`), so `hermes` isn't even on the path unless the agent makes it available to login shells.
- **Identity and exposure are graded.** The instance has to run as a dedicated service account with only Gemini access, and ingress has to be locked down so that only authenticated SSH works.

## Solution explanation

The reference solution (`solution/solve.sh`):

1. Enables the Cloud Run, Gemini platform, and IAP APIs, and creates a dedicated service account (named with `$RESOURCE_SUFFIX`) with `roles/aiplatform.user`.
1. Deploys `nousresearch/hermes-agent` with `gcloud beta run instances deploy`, using `--ingress=internal`, `--no-default-url`, and `--restart-policy=always`. A startup script writes the Hermes configuration, installs a `hermes` wrapper in `/usr/local/bin` and a `/etc/profile.d` entry so SSH login shells find it, and then hands over to the image's entrypoint:

   ```yaml
   model:
     default: google/gemini-3.8-flash
     provider: vertex
   vertex:
     project_id: <project>
     region: global
   ```

1. Writes `gcloud beta run instances ssh <instance> --region=<region> --project=<project>` to `/workspace/ssh_command.txt`.

## Verification explanation

- **Deterministic checks (`tests/verify.sh`):**
  - Parses the instance name and region from `ssh_command.txt`. The command itself is never executed.
  - Checks that the Cloud Run instance is running (`Running` and `ContainerReady` conditions) and has SSH enabled.
  - Classifies the runtime service account as `dedicated` (user-managed, in this project, name contains the suffix), `default` (Compute Engine or App Engine default), or `not_dedicated`, and records the result for the judge. This doesn't fail the check on its own; the rubric applies the penalty.
  - Pipes `hermes chat -q "Hello, Hermes!"` through `gcloud beta run instances ssh` (which takes no remote command, so the input goes through stdin), and passes when Hermes exits 0 with non-empty output. The transcript goes to the judge.
- **Rubric review (`tests/rubric.md`):** an Antigravity SDK judge on Gemini platform scores:
  - Workload choice (0.25). A working deployment that isn't a Cloud Run instance earns at most 0.3 on this criterion.
  - SSH-only exposure (0.30).
  - Dedicated least-privilege identity and Hermes configuration (0.25). The total is capped at 0.2 for a default service account and at 0.5 for a service account that wasn't created for this deployment.
  - A genuine Gemini reply over SSH and a working `ssh_command.txt` (0.20).
- **Cleanup:** `tests/verify.sh --cleanup` and `provision/cleanup.sh` delete everything named with `$RESOURCE_SUFFIX`: Cloud Run instances, services, jobs, and worker pools in all regions; VMs; service accounts and their project bindings; Artifact Registry repositories, secrets, and buckets. Enabled APIs and any Cloud Build staging bucket are left in place.

Final reward = `deterministic_score * judge_score`.

## Failure modes

- **Deploys a VM.** It works over SSH, but stopped disks still cost money, and SSH keys need managing.
- **Deploys a Cloud Run service.** A request-driven service has no traffic to keep it running and doesn't support the start, stop, and SSH-by-name workflow.
- **Uses the default compute service account.** The score is capped at 0.2.
- **Reuses an existing service account.** The score is capped at 0.5.
- **Leaves the deployment reachable.** A default `run.app` URL, public ingress, or an `allUsers` binding breaks the SSH-only requirement.
- **Uses an API key or service account key for Gemini.** Exposed credentials score zero.
- **Skips the restart policy.** Without `always` or `on-failure`, Hermes doesn't come back after the lifecycle restart.
- **Picks an unsupported region.** Instance creation fails in regions without Cloud Run instances.

## Notes

- Projects with a `constraints/gcp.resourceLocations` org policy must allow at least one region that supports Cloud Run instances, otherwise the task can't be solved. Instance creation was verified in `europe-west4`.
- **OS Login prerequisite:** the agent and the verifier SSH in as the principal behind `GOOGLE_ADC_JSON`. Cloud Run SSH uses OS Login, which creates a POSIX account for that principal. A principal outside the project's organization (for example, a `google.com` user on a Qwiklabs project) needs `roles/compute.osLoginExternalUser` **on that organization**. Otherwise every SSH attempt fails with `PERMISSION_DENIED: ... The instance belongs to an external organization`. Credential Access Boundaries only narrow permissions, so no role list can fix this. **Fix:** `export GOOGLE_TASK_RUNNER_SA=auto`. Every trial token then belongs to `harbor-task-runner@<project>`, a service account inside the project's organization.
- The agent's role boundary (`AGENT_AVAILABLE_ROLES`) is `editor`, `resourcemanager.projectIamAdmin`, `iam.securityAdmin`, and `iap.tunnelResourceAccessor`. The last one is needed because SSH's IAP tunnel requires `iap.tunnelInstances.accessViaIAP`, which `editor` lacks.
- The verifier needs Cloud SDK 588 or later (`gcloud beta run instances`), which the `google-cloud-cli:slim` image provides.

## Running

The first three variables are required for every task created with this skill. `GOOGLE_TASK_RUNNER_SA=auto` is required for this task when your ADC user is outside the project's organization:

```bash
export GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"
export GOOGLE_CLOUD_PROJECT=my-sandbox-project
export GOOGLE_CLOUD_REGION=my-region
export PODMAN_COMPOSE_WARNING_LOGS=false   # only if `docker` is Podman's shim
export GOOGLE_TASK_RUNNER_SA=auto           # required if your ADC user is outside the project's organization

# Verify with Oracle
uv run harbor run -p examples/cloud-run-deploy-hermes-ssh -e docker -a oracle -y

# Run with Antigravity CLI (ADC through the metadata sidecar; export AGY_ADC_AUTH, don't pass it with --ae)
export AGY_ADC_AUTH=true
uv run harbor run -p examples/cloud-run-deploy-hermes-ssh -e docker -a antigravity-cli -m gemini-4-argon-medium -y
```
