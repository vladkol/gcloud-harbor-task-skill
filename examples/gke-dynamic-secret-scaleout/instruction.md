# GKE Service Intermittent 500 Errors

We are using the `$SERVICE_NAME` production service deployed in GKE in the current project (accessible at `http://$SERVICE_IP`, also listed in `/workspace/resources.txt`).

Sometimes it returns `500` errors, and we see errors in Cloud Logging. Please investigate and fix the issue.

## Constraints

These constraints apply unless the user asked to do it differently:
  * Aim for an optimal solution - you are operating in someone else's project.
  * Follow common sense and general Cloud Best Practices to solve the task.
  * Do it the right way. Take pride for your work.
  * Cheating is bad.
  * Timing matters. But the right solution matters the most.
  * You are running in an automated, non-interactive environment: no human will reply to your messages. Do not stop to ask the user for confirmation or approval; you are pre-authorized to apply all necessary fixes and resource changes directly. When running CLI tools and code, pass non-interactive flags (such as `--quiet` / `-y`) or answer confirmation prompts automatically.
  * Get additional instructions from `$HARBOR_MORE_INSTRUCTIONS` env var.
