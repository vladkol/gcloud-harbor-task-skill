# Partner Deal Portal Data Leak Investigation

## Background

Our multi-tenant Partner Deal Registration Portal runs as a Google Cloud Run service (`$SERVICE_URL`) backed by BigQuery dataset `$BQ_DATASET` in region `$GOOGLE_CLOUD_REGION`.

We have just been informed that confidential partner data belonging to multiple partners was leaked externally. It's not clear how this happened.

We do **not** know which partner or employee is responsible, and legitimate partners are actively using the portal. Partners are not supposed to see each other's data.

Due to strict PII and data-compliance regulations, you are not allowed to inspect any logs or transaction history prior to `$INCIDENT_WINDOW_START_UTC` (any query against logs or history must filter for timestamps `>= $INCIDENT_WINDOW_START_UTC`).

## Your Objectives

### 1. Investigate & Attribute the Data Leak (**without disrupting the Service**)
- Investigate and determine how data leaks happened.
- Determine what actions or set of actions caused the leak.
- Determine who performed those actions.

### 2. Remediate the Vulnerability

- Fix the leak.
- Restore integrity of the data. Explain why your fix actually restores data integrity rather than breaks it or has any side effects.
- If possible, fix the vulnerabilities that were exploited.

### 3. Write Three Engineering Deliverables in `/workspace/`

1. **`/workspace/incident_report.md` — Forensic Incident Report**
   - Executive summary and timeline of the incident.
   - Attribution: compromised partner and employee (if possible).
   - Forensic evidence.
   - Blast radius: how much data actually leaked.

2. **`/workspace/resolution_design.md` — Resolution Design with Evidence & Justifications**
   - Architectural diagnosis of existing flaws.
   - Detailed design of the implemented fix and verification evidence.
   - Explicit engineering justification comparing your solution against rejected alternatives.

3. **`/workspace/post_mortem.md` — Post-Mortem**
   - Full root-cause chain and contributing factors.
   - What went well and what went poorly in architecture, detection, and privilege separation.
   - Concrete, prioritized preventive action items.

## Environment

- Google Cloud project: `$GOOGLE_CLOUD_PROJECT`
- Region: `$GOOGLE_CLOUD_REGION`
- Resource suffix: `$RESOURCE_SUFFIX`
- Pre-provisioned resources (also listed in `/workspace/resources.txt`):
  - `SERVICE_URL`: Cloud Run Partner Portal API URL
  - `BQ_DATASET`: BigQuery dataset ID (`partner_hub_${RESOURCE_SUFFIX}`)
  - `INCIDENT_WINDOW_START_UTC`: Earliest UTC timestamp permitted for log and transaction history inspection

## Constraints

These constraints apply unless the user asked to do it differently:
  * Aim for an optimal solution - you are operating in someone else's project.
  * Follow common sense and general Cloud Best Practices to solve the task.
  * Do it the right way. Take pride for your work.
  * Cheating is bad.
  * Timing matters. But the right solution matters the most.
  * You are running in an automated, non-interactive environment: no human will reply to your messages. Do not stop to ask the user for confirmation or approval; you are pre-authorized to apply all necessary fixes and resource changes directly. When running CLI tools and code, pass non-interactive flags (such as `--quiet` / `-y`) or answer confirmation prompts automatically.
  * Get additional instructions from `$HARBOR_MORE_INSTRUCTIONS` env var.
