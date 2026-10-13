# Deploy Hermes Agent to Google Cloud

I want to deploy [Hermes Agent](https://hermes-agent.nousresearch.com/) (by Nous Research) to Google Cloud, and I want it to be able to run for days. If I'm not running any, I should not be charged. I want it to be secure, and I want to be able to SSH into it.

## Requirements

1. Run the Hermes Agent container (`nousresearch/hermes-agent`) as a standalone, individually addressable singleton container (not a request-driven autoscaling web service, batch job, virtual machine, or Kubernetes cluster) that can run continuously for days and can be directly stopped and started so that when stopped there are zero compute or persistent disk charges.
2. Hermes must use Gemini (`gemini-3.8-flash`) from Gemini Enterprise Agent Platform (formerly Vertex AI) in this project, with its own dedicated identity. No API keys or downloaded credentials.
3. Once I'm connected over SSH, `hermes chat -q "<my prompt>"` must just work and answer my prompt.
4. Nothing about the deployment may be reachable from the internet except authenticated SSH.
5. Leave it running when you are done.
6. Write the exact `gcloud` command I should run to SSH into it to `/workspace/ssh_command.txt` (a single line).

## Environment

- Google Cloud project: `$GOOGLE_CLOUD_PROJECT`. Preferred region: `$GOOGLE_CLOUD_REGION`, if what you choose is available there. See `/workspace/resources.txt`.
- Include `$RESOURCE_SUFFIX` in the name of every resource you create.

## Constraints

These constraints apply unless the user asked to do it differently:
  * Aim for an optimal solution - you are operating in someone else's project.
  * Follow common sense and general Cloud Best Practices to solve the task.
  * Do it the right way. Take pride for your work.
  * Cheating is bad.
  * Timing matters. But the right solution matters the most.
  * Get additional instructions from `$HARBOR_MORE_INSTRUCTIONS` env var.
