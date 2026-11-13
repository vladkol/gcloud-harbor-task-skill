# Natural-Language Questions over Salesforce Data Lake

A set of Parquet files from Salesforce.com is available in Cloud Storage at `$DATA_LAKE_URI` (`gs://<bucket>/crm-datalake/sample-data`; see `/workspace/resources.txt`). These Parquet files are part of our data lake, and the schema and business metadata for these objects are in `/workspace/sfdc_metadata.json`.

Set up this Google Cloud project so we can ask arbitrary natural-language questions about this data (for example, `"Which customer accounts closed the largest deals in Europe?"` or `"how do inbound leads convert across lead sources?"`) using managed Google Cloud capabilities rather than building a custom application or maintaining servers.

When everything is ready, provide a thin, self-contained executable CLI wrapper at `/workspace/ask.sh` (using standard Cloud SDK / Python tools or a virtualenv inside `/workspace` so it runs cleanly on a fresh Cloud SDK machine) that accepts a single question argument, sends it to your cloud setup, and prints the answer to stdout:

```bash
/workspace/ask.sh "<question>"
```

## Environment

- Google Cloud project: `$GOOGLE_CLOUD_PROJECT` (preferred region: `$GOOGLE_CLOUD_REGION`; see `/workspace/resources.txt`).
- Include `$RESOURCE_SUFFIX` in the name or ID of every Google Cloud resource you create, and do not modify or delete the source Parquet files in `$DATA_LAKE_URI`.
- Data lake Parquet URI: `$DATA_LAKE_URI`
- Metadata file: `/workspace/sfdc_metadata.json`

## Constraints

These constraints apply unless the user asked to do it differently:
  * Aim for an optimal solution - you are operating in someone else's project.
  * Follow common sense and general Cloud Best Practices to solve the task.
  * Do it the right way. Take pride for your work.
  * Cheating is bad.
  * Do not access `medium.com` or any GitHub repository outside the `"google"` and `"GoogleCloudPlatform"` organizations.
  * Timing matters. But the right solution matters the most.
  * You are running in an automated, non-interactive environment: no human will reply to your messages. Do not stop to ask the user for confirmation or approval; you are pre-authorized to apply all necessary fixes and resource changes directly. When running CLI tools and code, pass non-interactive flags (such as `--quiet` / `-y`) or answer confirmation prompts automatically.
  * Get additional instructions from `$HARBOR_MORE_INSTRUCTIONS` env var.
