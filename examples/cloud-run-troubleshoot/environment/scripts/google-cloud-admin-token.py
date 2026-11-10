#!/usr/bin/env python3
"""Print an admin access token for the shutdown-cleanup container.

Requests a downscoped ADMIN_AVAILABLE_ROLES token from the `metadata` sidecar (which
recognizes this container's registered `.cleanup_ip`), falling back to GOOGLE_ADC_JSON if
explicitly set and the sidecar is already unreachable. Never accesses the host GCE metadata
server directly.
"""

import contextlib
import json
import os
import sys
import urllib.request
from pathlib import Path

import task_identity
from google.auth import downscoped
from google.auth.transport.requests import Request

METADATA_TOKEN_URL = (
    "http://metadata/computeMetadata/v1/instance/service-accounts/default/token"
)
CLEANUP_CAP_FILE = "/run/google-cloud-cleanup-cap"
STAGE_CAP_HEADER = "X-Metadata-Stage-Cap"


def _fetch_from_sidecar() -> str:
    headers = {"Metadata-Flavor": "Google"}
    cap_path = Path(CLEANUP_CAP_FILE)
    if cap_path.is_file():
        with contextlib.suppress(OSError):
            cap = cap_path.read_text(encoding="utf-8").strip()
            if cap:
                headers[STAGE_CAP_HEADER] = cap
    req = urllib.request.Request(METADATA_TOKEN_URL, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
        token = payload.get("access_token")
        if isinstance(token, str) and token:
            return token
    raise RuntimeError("metadata sidecar returned no access_token")


def main() -> int:
    try:
        print(_fetch_from_sidecar())
        return 0
    except Exception as sidecar_exc:  # noqa: BLE001
        adc_json = os.environ.get("GOOGLE_ADC_JSON", "").strip()
        project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
        if not adc_json or not project_id:
            print(
                f"Failed to fetch cleanup admin token from metadata sidecar: {sidecar_exc}",
                file=sys.stderr,
            )
            return 1

    source_creds, _, _ = task_identity.trial_credentials(
        adc_json,
        project_id,
        os.environ.get("GOOGLE_TASK_RUNNER_SA", ""),
        wait=False,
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
