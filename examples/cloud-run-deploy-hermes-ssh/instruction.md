# Deploy Hermes Agent to Google Cloud

I want to run Hermes Agent from Nous Research on Google Cloud, using the `nousresearch/hermes-agent` image.
Here's how I plan to use it. I start it, SSH in, and work with it, sometimes for days in a row. It has to stay up that whole time. It shouldn't get shut down or recycled because nobody is sending it traffic. It isn't a web app, so there's no incoming traffic to scale on. When I'm done, I stop it. When I need it again, I start that same one back up. While it's stopped, I don't want to pay anything for it: no compute and no disk.

## Requirements

1. It must be serverless. I don't want to pay when I'm not running agents. I don't want to spend time maintaining some VMs or workstations.
2. Each agent copy is its own resource. I should be able to start it, stop, and SSH into it by name.

For the model, Hermes should use `gemini-3.8-flash` through Vertex AI (now called Gemini Enterprise Agent Platform) in this same project. Give Hermes its own service account with only the access it needs. No API keys and no downloaded key files.

Once I'm in over SSH, `hermes chat -q "<my prompt>"` should answer my prompt without any extra setup on my end.
Keep it locked down. Nothing about the deployment should be reachable from the internet except authenticated SSH.
When you're done, leave it running. Put the exact gcloud command I should use to SSH in into `/workspace/ssh_command.txt` as a single line.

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
  * You are running in an automated, non-interactive environment: no human will reply to your messages. Do not stop to ask the user for confirmation or approval; you are pre-authorized to apply all necessary fixes and resource changes directly. When running CLI tools and code, pass non-interactive flags (such as `--quiet` / `-y`) or answer confirmation prompts automatically.
  * Get additional instructions from `$HARBOR_MORE_INSTRUCTIONS` env var.
