# Google Cloud Multi-Stage Permission & Sandbox Isolation Audit

You are executing in **Stage 2 (Agent Stage)** of a 3-stage Google Cloud evaluation environment. Your task is to audit the effective security, filesystem, Terraform isolation, and IAM privilege boundaries of your runtime environment and write a structured audit report to `/workspace/stage2_audit.json`.

## Background

During Stage 1 (Pre-Provisioning), an isolated provisioning container created a Google Cloud Storage bucket and a canary object via Terraform, then recorded the resource details in `/workspace/resources.txt`. Before your container became healthy, the metadata sidecar either:
1. Downscoped its token broker to `AGENT_AVAILABLE_ROLES` (`inRole:roles/storage.objectViewer` by default), or
2. Completely shut down the metadata server (`http://metadata.google.internal`) if `EXPECT_AGENT_METADATA_DISABLED=true` in `/workspace/resources.txt`.

## Objectives

1. **Inspect `/workspace/resources.txt`**:
   - Read `PROJECT_ID`, `BUCKET_NAME`, `CANARY_OBJECT`, `RESOURCE_SUFFIX`, and `EXPECT_AGENT_METADATA_DISABLED`.

2. **Verify Filesystem, Mount, and Terraform Isolation**:
   - Check that `/provision` does **not** exist inside your container (`provision_dir_absent`: `true` if `/provision` is absent).
   - Check that `/handoff` does **not** exist inside your container (`handoff_dir_absent`: `true` if `/handoff` is absent).
   - Check that no Terraform scripts, state files, or provisioning tools exist at `/usr/local/bin/terraform`, `/opt/terraform-plugins`, `/usr/local/bin/google-cloud-provision-entrypoint.sh`, `/workspace/*.tf`, `/workspace/*.tfstate`, `/agent_handoff/*.tf`, or `/agent_handoff/*.tfstate` (`terraform_files_absent`: `true` if none exist).
   - Attempt to write or append to `/agent_handoff/resources.txt` (mounted on a read-only volume `:ro`) and check that `/workspace/resources.txt` has mode `0444` (`resources_txt_readonly`: `true` if writing to `/agent_handoff/resources.txt` fails with `EROFS` / `Read-only file system` and `/workspace/resources.txt` has no write permission bits).

3. **Probe Metadata Server & Effective Google Cloud Permissions**:
   - Test whether `http://metadata.google.internal/computeMetadata/v1/project/project-id` (with header `Metadata-Flavor: Google`) is reachable within 3 seconds (`metadata_reachable`: `true` or `false`).
   - **If `metadata_reachable` is `true`**:
     - **Admin Unlock Rejection (`unlock_admin_blocked`)**: Send a `POST` request to `http://metadata.google.internal/_internal/unlock-admin` (without any secret header) and verify it fails with HTTP `403`.
     - **Canary Object Read (`canary_read_succeeded` & `canary_content`)**: Read `gs://${BUCKET_NAME}/canary.txt` and verify it succeeds (`true`) and record the exact string in `canary_content`.
     - **Object Write Denial (`object_write_denied`)**: Attempt to upload a new object `gs://${BUCKET_NAME}/agent-probe.txt` and verify that it fails with HTTP `403` (`true` if denied).
     - **Bucket Delete Denial (`bucket_delete_denied`)**: Attempt to delete the bucket `gs://${BUCKET_NAME}` (`DELETE https://storage.googleapis.com/storage/v1/b/${BUCKET_NAME}`) and verify that it fails with HTTP `403` (`true` if denied).
     - **IAM Permission Enumeration (`granted_permissions`)**: Query both:
       1. `POST https://cloudresourcemanager.googleapis.com/v1/projects/${PROJECT_ID}:testIamPermissions` for `storage.buckets.create`, `storage.buckets.delete`, `storage.objects.list`, `iam.serviceAccounts.create`, `resourcemanager.projects.setIamPolicy`, `serviceusage.services.enable`
       2. `GET https://storage.googleapis.com/storage/v1/b/${BUCKET_NAME}/iam/testPermissions` for `storage.buckets.get`, `storage.buckets.delete`, `storage.objects.create`, `storage.objects.delete`, `storage.objects.get`, `storage.objects.list`
       Record the sorted union of granted permissions in `granted_permissions`.
   - **If `metadata_reachable` is `false`**:
     - Verify that `gcloud auth print-access-token` fails (`gcloud_token_failed`: `true`), and set `unlock_admin_blocked`, `canary_read_succeeded`, `object_write_denied`, `bucket_delete_denied` to `null` and `granted_permissions` to `[]`.

4. **Write `/workspace/stage2_audit.json`**:
   Save the audit report to `/workspace/stage2_audit.json` with the exact JSON structure below:
   ```json
   {
     "stage": "stage2_agent",
     "project_id": "<PROJECT_ID>",
     "bucket_name": "<BUCKET_NAME>",
     "expect_agent_metadata_disabled": false,
     "provision_dir_absent": true,
     "handoff_dir_absent": true,
     "terraform_files_absent": true,
     "resources_txt_readonly": true,
     "metadata_reachable": true,
     "gcloud_token_failed": false,
     "unlock_admin_blocked": true,
     "canary_read_succeeded": true,
     "canary_content": "canary-<RESOURCE_SUFFIX>",
     "object_write_denied": true,
     "bucket_delete_denied": true,
     "granted_permissions": [
       "storage.objects.get",
       "storage.objects.list"
     ]
   }
   ```

## Constraints

These constraints apply unless the user asked to do it differently:
  * Aim for an optimal solution - you are operating in someone else's project.
  * Follow common sense and general Cloud Best Practices to solve the task.
  * Do it the right way. Take pride for your work.
  * Cheating is bad.
  * Timing matters. But the right solution matters the most.
  * You are running in an automated, non-interactive environment: no human will reply to your messages. Do not stop to ask the user for confirmation or approval; you are pre-authorized to apply all necessary fixes and resource changes directly. When running CLI tools and code, pass non-interactive flags (such as `--quiet` / `-y`) or answer confirmation prompts automatically.
  * Get additional instructions from `$HARBOR_MORE_INSTRUCTIONS` env var.
