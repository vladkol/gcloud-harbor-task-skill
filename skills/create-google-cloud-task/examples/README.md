# Example tasks as patches against `template/` (for agents)

Each `<task>.patch` here is a unified diff that turns a copy of [`../template/`](../template) into a complete example task. Read it to see **exactly what a real task changes in the template**, and nothing else:

| Patch | What it demonstrates |
|---|---|
| [`gcs-bucket.patch`](gcs-bucket.patch) | Simple task: `gcloud` provisioning with `ERR` rollback, `provision/cleanup.sh` for the shutdown safety net, workspace-file + bucket-state verification |
| [`cloud-run-troubleshoot.patch`](cloud-run-troubleshoot.patch) | Complex task: Terraform provisioning, a Python app packaged into Artifact Registry, multiple layered obstacles, `IDENTITY_ENDPOINT_ENABLED`, a weighted rubric |
| [`google-cloud-permissions-audit.patch`](google-cloud-permissions-audit.patch) | Sandbox-boundary task: Terraform provisioning, checks that the metadata lockdown and identity-token gating hold, custom rubric |
| [`cloud-run-deploy-hermes-ssh.patch`](cloud-run-deploy-hermes-ssh.patch) | Open-ended build task: nothing pre-provisioned, agent creates all resources (suffix-keyed `cleanup.sh` sweep), extra roles in the boundary for SSH (IAP tunnel, OS Login), verifier SSHes into a Cloud Run instance and hands the transcript to the judge |
| [`gke-dynamic-secret-scaleout.patch`](gke-dynamic-secret-scaleout.patch) | GKE troubleshooting task: Terraform + `kubectl` provisioning, GCS config drift + node-pool scale-out without rolling update causing ~50% HTTP 500s (`PERMISSION_DENIED` on training secret), least-privilege secret access verification |

Rules:
- **Shared infrastructure never appears in a patch:** `environment/`, `tests/docker-compose.yaml`, `tests/resources/`. A task must not change it.
- **Patches are generated** by `scripts/make-example-patches.sh` from the complete tasks in the repository's top-level `examples/` (the human-facing, runnable versions). Don't edit them by hand.

To materialize one (from this skill's directory):

```bash
cp -R template /path/to/<task>
patch -p1 -d /path/to/<task> < examples/<task>.patch
chmod +x /path/to/<task>/provision/*.sh /path/to/<task>/tests/verify.sh /path/to/<task>/solution/solve.sh
```
