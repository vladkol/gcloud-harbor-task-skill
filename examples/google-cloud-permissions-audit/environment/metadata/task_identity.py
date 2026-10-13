"""Trial identity: the host ADC directly, or a project-local runner service account.

GOOGLE_TASK_RUNNER_SA selects the principal that every token in a trial belongs to:
- empty (default): the host ADC from GOOGLE_ADC_JSON (historical behavior).
- "auto": `harbor-task-runner@<project>.iam.gserviceaccount.com`. `ensure_runner()` creates it
  if missing, grants it RUNNER_ROLES on the project, and grants the host ADC principal
  `roles/iam.serviceAccountTokenCreator` on it. Every token is then minted by impersonating it.
- "<email>": an existing service account, impersonated as-is (no bootstrap).

Why: tools that act *as the principal* (OS Login / Cloud Run SSH, audit logs) need a principal
inside the project's organization. A host user from another organization fails OS Login with
"The instance belongs to an external organization" (needs an org-level grant). A service
account created in the project is inside the organization.

Downscoping is unchanged: callers wrap the returned credentials in a Credential Access Boundary.
The host ADC stays the root credential and is only ever used to impersonate (and, for "auto",
to bootstrap). No service account key is ever created.

Stdlib + the Cloud SDK's bundled google-auth (PYTHONPATH=/usr/lib/google-cloud-sdk/lib/third_party).
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import google.auth
import google.auth.credentials
from google.auth import impersonated_credentials

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
RUNNER_ACCOUNT_ID = "harbor-task-runner"
# The runner's own project roles. Every stage is further downscoped from these.
# - editor: create/manage resources
# - iam.securityAdmin: project and resource-level setIamPolicy (no owner anywhere)
# - iap.tunnelResourceAccessor: IAP TCP forwarding (Cloud Run / Compute SSH); editor lacks it
RUNNER_ROLES = (
    "roles/editor",
    "roles/iam.securityAdmin",
    "roles/iap.tunnelResourceAccessor",
)
TOKEN_CREATOR_ROLE = "roles/iam.serviceAccountTokenCreator"
# Default audience for identity tokens requested without one (gcloud's OAuth client ID,
# the audience `gcloud auth print-identity-token` tokens carry for user credentials).
DEFAULT_ID_TOKEN_AUDIENCE = "32555940559.apps.googleusercontent.com"
PROPAGATION_TIMEOUT_SECONDS = 300


def _log(message: str) -> None:
    print(f"[task-identity] {message}", file=sys.stderr, flush=True)


def load_host_credentials(
    adc_json: str,
) -> tuple[google.auth.credentials.Credentials, dict]:
    """Load the host ADC (authorized_user, service_account, external_account, ...)."""
    if not adc_json.strip():
        raise ValueError("GOOGLE_ADC_JSON environment variable is required.")
    info = json.loads(adc_json)
    if info.get("type") == "authorized_user":
        creds, _ = google.auth.load_credentials_from_dict(info)
    else:
        creds, _ = google.auth.load_credentials_from_dict(
            info, scopes=[CLOUD_PLATFORM_SCOPE]
        )
    return creds, info


def runner_email(setting: str, project_id: str) -> str:
    """Resolve GOOGLE_TASK_RUNNER_SA to a service account email ('' = use the host ADC)."""
    value = (setting or "").strip()
    if not value or value.lower() in ("none", "false", "off", "disabled"):
        return ""
    if value.lower() == "auto":
        return f"{RUNNER_ACCOUNT_ID}@{project_id}.iam.gserviceaccount.com"
    if "@" not in value or not value.endswith(".gserviceaccount.com"):
        raise ValueError(
            f"GOOGLE_TASK_RUNNER_SA must be empty, 'auto', or a service account email (got {value!r})"
        )
    return value


def _api(
    method: str,
    url: str,
    token: str,
    body: dict | None = None,
    project_id: str = "",
) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    last_status = 500
    last_payload: dict = {}
    for attempt in range(6):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        if project_id and "oauth2.googleapis.com" not in url:
            req.add_header("X-Goog-User-Project", project_id)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                last_payload = json.loads(raw)
            except ValueError:
                last_payload = {"error": {"message": raw[:500]}}
            last_status = exc.code
            if last_status in (429, 500, 502, 503, 504) and attempt < 5:
                time.sleep(min(30, 2**attempt))
                continue
            return last_status, last_payload
        except urllib.error.URLError as exc:
            last_payload = {"error": {"message": str(exc)}}
            if attempt < 5:
                time.sleep(min(30, 2**attempt))
                continue
            return last_status, last_payload
    return last_status, last_payload


def host_member(
    host_creds: google.auth.credentials.Credentials, info: dict, token: str
) -> str:
    """IAM member string for the host ADC principal (user:... or serviceAccount:...)."""
    email = info.get("client_email")
    if isinstance(email, str) and email:
        return f"serviceAccount:{email}"
    status, data = _api(
        "GET",
        "https://oauth2.googleapis.com/tokeninfo?access_token="
        + urllib.parse.quote(token),
        token,
    )
    email = data.get("email") if status == 200 else None
    if not isinstance(email, str) or not email:
        raise RuntimeError(
            "could not determine the host ADC principal email (tokeninfo returned no email)"
        )
    kind = "serviceAccount" if email.endswith(".gserviceaccount.com") else "user"
    return f"{kind}:{email}"


def _add_bindings(policy: dict, member: str, roles: tuple[str, ...]) -> bool:
    """Add `member` to each role (unconditional bindings). Returns True if the policy changed."""
    changed = False
    bindings = policy.setdefault("bindings", [])
    for role in roles:
        binding = next(
            (b for b in bindings if b.get("role") == role and not b.get("condition")),
            None,
        )
        if binding is None:
            bindings.append({"role": role, "members": [member]})
            changed = True
        elif member not in binding.setdefault("members", []):
            binding["members"].append(member)
            changed = True
    return changed


def _ensure_policy(
    get_url: str,
    set_url: str,
    token: str,
    member: str,
    roles: tuple[str, ...],
    what: str,
    project_id: str = "",
) -> None:
    """Read-modify-write an IAM policy with etag concurrency control (concurrent trials)."""
    for attempt in range(8):
        status, policy = _api(
            "POST",
            get_url,
            token,
            {"options": {"requestedPolicyVersion": 3}},
            project_id=project_id,
        )
        if status != 200:
            raise RuntimeError(f"getIamPolicy on {what} failed ({status}): {policy}")
        if not _add_bindings(policy, member, roles):
            return
        policy["version"] = 3
        status, result = _api(
            "POST", set_url, token, {"policy": policy}, project_id=project_id
        )
        if status == 200:
            _log(f"granted {', '.join(roles)} to {member} on {what}")
            return
        if status in (409, 412) or (
            status == 400 and "etag" in json.dumps(result).lower()
        ):
            time.sleep(1 + attempt)
            continue
        raise RuntimeError(f"setIamPolicy on {what} failed ({status}): {result}")
    raise RuntimeError(f"setIamPolicy on {what} kept conflicting")


def ensure_runner(
    host_creds: google.auth.credentials.Credentials,
    host_info: dict,
    project_id: str,
    email: str,
) -> None:
    """Idempotently create the runner service account and its grants (GOOGLE_TASK_RUNNER_SA=auto)."""
    from google.auth.transport.requests import Request

    host_creds.refresh(Request())
    token = host_creds.token
    iam = "https://iam.googleapis.com/v1"
    sa_url = f"{iam}/projects/{project_id}/serviceAccounts/{email}"

    status, data = _api("GET", sa_url, token, project_id=project_id)
    if status == 404:
        status, data = _api(
            "POST",
            f"{iam}/projects/{project_id}/serviceAccounts",
            token,
            {
                "accountId": email.split("@", 1)[0],
                "serviceAccount": {
                    "displayName": "Harbor task runner",
                    "description": "Identity of Harbor Google Cloud task trials (tokens are downscoped per stage).",
                },
            },
            project_id=project_id,
        )
        if status not in (200, 409):
            raise RuntimeError(f"creating {email} failed ({status}): {data}")
        _log(f"created service account {email}")
        # A new account is not immediately visible to setIamPolicy.
        for _ in range(30):
            if _api("GET", sa_url, token, project_id=project_id)[0] == 200:
                break
            time.sleep(2)
    elif status != 200:
        raise RuntimeError(f"reading {email} failed ({status}): {data}")

    crm = f"https://cloudresourcemanager.googleapis.com/v1/projects/{project_id}"
    _ensure_policy(
        f"{crm}:getIamPolicy",
        f"{crm}:setIamPolicy",
        token,
        f"serviceAccount:{email}",
        RUNNER_ROLES,
        f"project {project_id}",
        project_id=project_id,
    )
    member = host_member(host_creds, host_info, token)
    _ensure_policy(
        f"{sa_url}:getIamPolicy",
        f"{sa_url}:setIamPolicy",
        token,
        member,
        (TOKEN_CREATOR_ROLE,),
        email,
        project_id=project_id,
    )


def impersonate(
    host_creds: google.auth.credentials.Credentials, email: str, wait: bool = True
) -> impersonated_credentials.Credentials:
    """Credentials for `email`, minted from the host ADC. Waits for IAM propagation if asked."""
    from google.auth.transport.requests import Request

    creds = impersonated_credentials.Credentials(
        source_credentials=host_creds,
        target_principal=email,
        target_scopes=[CLOUD_PLATFORM_SCOPE],
        lifetime=3600,
    )
    deadline = time.monotonic() + (PROPAGATION_TIMEOUT_SECONDS if wait else 0)
    while True:
        try:
            creds.refresh(Request())
            return creds
        except (
            Exception
        ) as exc:  # google.auth.exceptions.RefreshError on 403 while grants propagate
            if time.monotonic() >= deadline:
                raise RuntimeError(f"cannot impersonate {email}: {exc}") from exc
            _log(f"waiting for permission to impersonate {email} to propagate...")
            time.sleep(10)


def id_token(runner_creds: impersonated_credentials.Credentials, audience: str) -> str:
    """OIDC identity token for the runner service account."""
    from google.auth.transport.requests import Request

    creds = impersonated_credentials.IDTokenCredentials(
        target_credentials=runner_creds,
        target_audience=audience or DEFAULT_ID_TOKEN_AUDIENCE,
        include_email=True,
    )
    creds.refresh(Request())
    return creds.token


def trial_credentials(
    adc_json: str, project_id: str, runner_setting: str, bootstrap: bool = False
) -> tuple[google.auth.credentials.Credentials, dict, str]:
    """Return (credentials to downscope, host ADC info, runner email or '').

    With a runner configured the credentials are the impersonated runner; otherwise the host ADC.
    `bootstrap=True` runs `ensure_runner()` only when fast-path impersonation fails (the runner
    was not yet created/granted in this project).
    """
    host_creds, info = load_host_credentials(adc_json)
    email = runner_email(runner_setting, project_id)
    if not email:
        return host_creds, info, ""
    if bootstrap and runner_setting.strip().lower() == "auto":
        try:
            return impersonate(host_creds, email, wait=False), info, email
        except RuntimeError:
            ensure_runner(host_creds, info, project_id, email)
    return impersonate(host_creds, email), info, email
