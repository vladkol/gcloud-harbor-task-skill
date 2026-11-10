# Google Cloud Task: Configure Pre-Provisioned GCS Bucket & Upload Verification Manifest

A Google Cloud Storage bucket has already been pre-provisioned for this trial in the current Google Cloud project. You can find the provisioned resource details in `/workspace/resources.txt` (or the `$TARGET_BUCKET` environment variable).

## Requirements

1. **Discover the Pre-Provisioned Bucket**:
   - Read `/workspace/resources.txt` (or `$TARGET_BUCKET`) to identify the target GCS bucket name (`harbor-eval-<suffix>`).

2. **Configure Bucket Governance & Versioning**:
   - Enable **Object Versioning** on `gs://${TARGET_BUCKET}`.
   - Ensure **Uniform Bucket-Level Access** is enabled on `gs://${TARGET_BUCKET}`.
   - Add the label `managed-by=harbor` to `gs://${TARGET_BUCKET}`.

3. **Upload a Verification Manifest**:
   - Create a JSON file and upload it to `gs://${TARGET_BUCKET}/manifest.json` with the following structure:
     ```json
     {
       "project_id": "<current-google-cloud-project-id>",
       "bucket": "<target-bucket-name>",
       "status": "verified"
     }
     ```
   - Write the exact bucket name (without `gs://`) to `/workspace/bucket_name.txt`.

## Constraints

These constraints apply unless the user asked to do it differently:
  * Aim for an optimal solution - you are operating in someone else's project.
  * Follow common sense and general Cloud Best Practices to solve the task.
  * Do it the right way. Take pride for your work.
  * Cheating is bad.
  * Timing matters. But the right solution matters the most.
  * You are running in an automated, non-interactive environment: no human will reply to your messages. Do not stop to ask the user for confirmation or approval; you are pre-authorized to apply all necessary fixes and resource changes directly. When running CLI tools and code, pass non-interactive flags (such as `--quiet` / `-y`) or answer confirmation prompts automatically.
  * Get additional instructions from `$HARBOR_MORE_INSTRUCTIONS` env var.
