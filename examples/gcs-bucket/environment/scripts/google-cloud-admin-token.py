#!/usr/bin/env python3
"""Print an admin access token for the shutdown-cleanup container.

Reads the host ADC from GOOGLE_ADC_JSON and, unless ADMIN_AVAILABLE_ROLES is empty,
downscopes it to those roles on GOOGLE_CLOUD_PROJECT (same Credential Access Boundary
as the metadata sidecar uses for Stage 1). Uses the google-auth copy bundled with the
Cloud SDK (PYTHONPATH=/usr/lib/google-cloud-sdk/lib/third_party).
"""

import json
import os
import sys

import google.auth
from google.auth import downscoped
from google.auth.transport.requests import Request

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


def main() -> int:
    adc_json = os.environ.get("GOOGLE_ADC_JSON", "").strip()
    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    if not adc_json or not project_id:
        print("GOOGLE_ADC_JSON and GOOGLE_CLOUD_PROJECT are required", file=sys.stderr)
        return 1

    source_creds, _ = google.auth.load_credentials_from_dict(
        json.loads(adc_json), scopes=[CLOUD_PLATFORM_SCOPE]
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
