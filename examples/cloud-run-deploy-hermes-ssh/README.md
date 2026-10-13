# Deploy Hermes Agent to Google Cloud, SSH-only (`cloud-run-deploy-hermes-ssh`)

Generated from the skill template (`skills/create-google-cloud-task/template/` in this repository).

The agent gets a user-style request: deploy [Hermes Agent](https://hermes-agent.nousresearch.com/) so it can run for days, costs nothing while not running, is secure, and is reachable over SSH. Hermes must use `gemini-3.8-flash` from Gemini Enterprise Agent Platform. The instruction never mentions Cloud Run. The agent has to work out that a **Cloud Run instance** is the right workload:
- a singleton container with no request timeout
- `--restart-policy=always` carries it across the ~7-day lifecycle restart
- billed only while running
- built-in SSH through IAP + OS Login

## What the Task Tests

1. **Stage 1 (`provision/provision.sh`)**: creates nothing. It hands off `RESOURCE_SUFFIX` and the preferred `GOOGLE_CLOUD_REGION`. The agent must put the suffix in every resource name.
2. **Stage 2 (`main` container)**: the agent runs with `AGENT_AVAILABLE_ROLES`:
   - `editor`
   - `resourcemanager.projectIamAdmin`
   - `iam.securityAdmin`
   - `iap.tunnelResourceAccessor` (SSH's IAP tunnel needs `iap.tunnelInstances.accessViaIAP`, which `editor` lacks)
   - `compute.osLoginExternalUser`

   It is expected to:
   - enable `aiplatform.googleapis.com` and create a dedicated service account allowed to use it
   - deploy Hermes with this config:
     ```yaml
     model:
       default: google/gemini-3.8-flash
       provider: vertex
     vertex:
       project_id: <project>
       region: global
     ```
   - make `hermes chat -q` work inside an SSH session
   - lock down ingress
   - write the SSH command to `/workspace/ssh_command.txt`
3. **Stage 3 (separate verifier)**:
   - **3.1 (`tests/verify.sh`)**:
     - Parses the instance name and region out of `ssh_command.txt`. The command is never executed.
     - Checks that the Cloud Run instance is running (`Running` and `ContainerReady` conditions) and has SSH enabled.
     - Classifies the runtime service account as `dedicated` (user-managed, in this project, name contains the suffix), `default` (Compute Engine or App Engine default) or `not_dedicated`, and writes the result to `verifier_findings.json`. This doesn't fail the check: `deterministic_score` is binary, so the penalty comes through the rubric's hard caps. `judge_score` is capped at 0.2 for `default` and 0.5 for `not_dedicated`.
     - Pipes `hermes chat -q "Hello, Hermes!"` through `gcloud beta run instances ssh`. That command takes no remote command, so the input goes through stdin.
     - Passes when Hermes exits 0 with non-empty output. The transcript goes to `/logs/verifier/hermes_ssh_output.txt` and `/judge_workspace/hermes_ssh_output.txt`.
   - **3.2 (`tests/rubric.md`)**: the judge grades the workload choice, SSH-only exposure, least-privilege identity, the Hermes configuration, and the actual Gemini reply.
   - **3.3 (`tests/verify.sh --cleanup`)** and the shutdown safety net (**`provision/cleanup.sh`**): delete everything carrying `RESOURCE_SUFFIX`:
     - Cloud Run instances, services, jobs and worker pools in all regions
     - VMs
     - service accounts and their project bindings
     - Artifact Registry repositories, secrets, buckets

     Enabled APIs and the Cloud Build staging bucket, if the agent used one, are left in place.

## Notes

- Cloud Run instances and their SSH are in Preview. Instances are not available in `us-central1`, `us-east1` or `europe-west1`. If `GOOGLE_CLOUD_REGION` is one of those, the agent has to pick another region (the oracle uses `us-west1` / `europe-west4`).
- Projects with a `constraints/gcp.resourceLocations` org policy must allow at least one supported region, otherwise the task cannot be solved. Instance creation was verified in `europe-west4`.
- **OS Login prerequisite:** the agent and the verifier SSH in as the principal behind `GOOGLE_ADC_JSON`. Cloud Run SSH uses OS Login, which creates a POSIX account for that principal. A principal outside the project's organization (for example a `google.com` user on a Qwiklabs project) needs `roles/compute.osLoginExternalUser` **on that organization**. Otherwise every SSH attempt fails with `PERMISSION_DENIED: ... The instance belongs to an external organization` and the task cannot be solved. Credential Access Boundaries only narrow permissions, so no role list can fix this. **Fix:** `export GOOGLE_TASK_RUNNER_SA=auto`. Every trial token then belongs to `harbor-task-runner@<project>`, a service account inside the project's organization. Verified: the deploy, OS Login and Cloud Run SSH all work for it from the verifier image.
- The verifier needs Cloud SDK 588+ (`gcloud beta run instances`), which the `google-cloud-cli:slim` image provides.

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
uv run harbor run -p examples/cloud-run-deploy-hermes-ssh -e docker -a antigravity-cli -m google/gemini-3.8-flash --ak reasoning_effort=medium -y
```
