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
  * When running tools and code, answer to the confirmation prompts and questions automatically as needed.
  * Get additional instructions from `$HARBOR_MORE_INSTRUCTIONS` env var.
