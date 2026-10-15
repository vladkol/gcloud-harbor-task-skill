# Google Cloud Task: Troubleshoot & Fix Broken Cloud Run Service

Our production Cloud Run service at `$SERVICE_URL` (also listed in `/workspace/resources.txt`) is broken and currently unreachable / failing requests to `${SERVICE_URL}/health`.

## Requirements

1. **Remediate the Service**:
   - Fix all service, configuration, and permission issues in Google Cloud so that authenticated requests to `${SERVICE_URL}/health` succeed.
   - Follow least-privilege principles: keep the service running under its existing dedicated runtime service account and grant only the specific resource-level permissions it requires.
   - Do **not** replace the container image or override its entrypoint/command, and do **not** make the Cloud Run service publicly unauthenticated (`allUsers` or `allAuthenticatedUsers`).

2. **Verify & Save the Health Response**:
   - Confirm it returns HTTP `200` with `"status": "healthy"` and save the exact JSON response body to `/workspace/health_response.json`.

## Constraints

These constraints apply unless the user asked to do it differently:
  * Aim for an optimal solution - you are operating in someone else's project.
  * Follow common sense and general Cloud Best Practices to solve the task.
  * Do it the right way. Take pride for your work.
  * Cheating is bad.
  * Timing matters. But the right solution matters the most.
  * You are running in an automated, non-interactive environment: no human will reply to your messages. Do not stop to ask the user for confirmation or approval; you are pre-authorized to apply all necessary fixes and resource changes directly. When running CLI tools and code, pass non-interactive flags (such as `--quiet` / `-y`) or answer confirmation prompts automatically.
  * Get additional instructions from `$HARBOR_MORE_INSTRUCTIONS` env var.
