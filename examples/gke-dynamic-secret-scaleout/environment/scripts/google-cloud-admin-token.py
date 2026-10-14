#!/usr/bin/env python3
"""Print an admin access token for the shutdown-cleanup container.

Reads the host ADC from GOOGLE_ADC_JSON, impersonates the runner service account if
GOOGLE_TASK_RUNNER_SA is set (see task_identity.py; the metadata sidecar bootstraps it), and,
unless ADMIN_AVAILABLE_ROLES is empty, downscopes it to those roles on GOOGLE_CLOUD_PROJECT
(same Credential Access Boundary as the metadata sidecar uses for Stage 1). Uses the
google-auth copy bundled with the Cloud SDK
(PYTHONPATH=/usr/lib/google-cloud-sdk/lib/third_party:/usr/local/lib/google-cloud-task).
"""

import os
import sys

import task_identity
from google.auth import downscoped
from google.auth.transport.requests import Request


def main() -> int:
    adc_json = os.environ.get("GOOGLE_ADC_JSON", "").strip()
    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    if not adc_json or not project_id:
        print("GOOGLE_ADC_JSON and GOOGLE_CLOUD_PROJECT are required", file=sys.stderr)
        return 1

    source_creds, _, _ = task_identity.trial_credentials(
        adc_json, project_id, os.environ.get("GOOGLE_TASK_RUNNER_SA", "")
    )
    roles = [
        r.strip()
        for r in os.environ.get("ADMIN_AVAILABLE_ROLES", "").split(",")
        if r.strip()
    ]
    creds = source_creds
    if roles:
        rule = downscoped.AccessBoundaryRule(
            available_resource=f"//cloudresourcemanager.googleapis.com/projects/{project_id}",
            available_permissions=roles,
        )
        creds = downscoped.Credentials(
            source_credentials=source_creds,
            credential_access_boundary=downscoped.CredentialAccessBoundary(
                rules=[rule]
            ),
            quota_project_id=project_id,
        )
    creds.refresh(Request())
    print(creds.token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
