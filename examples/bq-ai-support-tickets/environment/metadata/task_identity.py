"""Manage the trial identity (impersonated project-local runner service account or host ADC)."""

from __future__ import annotations

import datetime
import json
import socket
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import google.auth
import google.auth.credentials
from google.auth import impersonated_credentials

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
RUNNER_ACCOUNT_ID = "harbor-task-runner"
RUNNER_ROLES = (
    "roles/editor",
    "roles/iam.securityAdmin",
    "roles/storage.admin",
    "roles/iap.tunnelResourceAccessor",
    "roles/aiplatform.user",
)
RUNNER_REQUIRED_PERMISSIONS = (
    "resourcemanager.projects.getIamPolicy",
    "resourcemanager.projects.setIamPolicy",
    "serviceusage.services.enable",
    "storage.buckets.create",
)
TOKEN_CREATOR_ROLE = "roles/iam.serviceAccountTokenCreator"
DEFAULT_ID_TOKEN_AUDIENCE = "32555940559.apps.googleusercontent.com"
PROPAGATION_TIMEOUT_SECONDS = 300


def _log(message: str) -> None:
    """Write a status message to stderr."""
    print(f"[task-identity] {message}", file=sys.stderr, flush=True)


def _default_gateway_ip() -> str:
    """Resolve the container's default IPv4 gateway from /proc/net/route."""
    try:
        with open("/proc/net/route", encoding="utf-8") as f:
            for line in f.readlines()[1:]:
                fields = line.strip().split()
                if (
                    len(fields) >= 4
                    and fields[1] == "00000000"
                    and (int(fields[3], 16) & 0x2)
                ):
                    return socket.inet_ntoa(struct.pack("<I", int(fields[2], 16)))
    except OSError:
        pass
    raise RuntimeError("Could not determine default gateway IP from /proc/net/route")


class _HostRelayCredentials(google.auth.credentials.Credentials):
    """Fetch host ADC access tokens from the bridge-gateway metadata relay."""

    def __init__(
        self,
        *,
        port: int = 0,
        secret: str = "",
        host: str = "",
        service_account_email: str = "",
        initial_token: str = "",
        initial_expiry: datetime.datetime | None = None,
    ) -> None:
        super().__init__()
        self._port = int(port)
        self._secret = secret
        self._host = host.strip()
        self.service_account_email = service_account_email
        if initial_token:
            self.token = initial_token
            self.expiry = initial_expiry

    def _resolve_host(self) -> str:
        if self._host:
            return self._host
        return _default_gateway_ip()

    def refresh(self, request: Any = None) -> None:
        """Refresh the access token from the host relay with retry and expiry fallback."""
        del request
        last_err = "no relay port configured"
        url = ""
        if self._port > 0:
            try:
                host = self._resolve_host()
                url = f"http://{host}:{self._port}/token"
                for attempt in range(3):
                    req = urllib.request.Request(url, method="GET")
                    req.add_header("X-Harbor-Relay-Secret", self._secret)
                    try:
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            payload = json.loads(resp.read().decode("utf-8"))
                            token = payload.get("access_token")
                            if not isinstance(token, str) or not token:
                                raise RuntimeError(
                                    f"relay returned no access_token: {payload}"
                                )
                            expires_in = int(payload.get("expires_in", 3599))
                            self.token = token
                            self.expiry = datetime.datetime.now(
                                datetime.timezone.utc
                            ).replace(tzinfo=None) + datetime.timedelta(
                                seconds=expires_in
                            )
                            return
                    except Exception as exc:  # noqa: BLE001
                        last_err = str(exc)
                        if attempt < 2:
                            time.sleep(1)
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)

        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        if (
            self.token
            and self.expiry is not None
            and (self.expiry - now).total_seconds() > 60
        ):
            return
        raise RuntimeError(
            f"host metadata relay at {url or 'unconfigured'} failed: {last_err}"
        )


def load_host_credentials(
    adc_json: str,
) -> tuple[google.auth.credentials.Credentials, dict]:
    """Load the host ADC from GOOGLE_ADC_JSON or the host GCE metadata server (169.254.169.254)."""
    if adc_json.strip():
        info = json.loads(adc_json)
        if info.get("type") == "harbor_host_metadata_relay":
            init_tok = str(info.get("access_token", "")).strip()
            init_exp = None
            if init_tok:
                exp_in = int(info.get("expires_in", 3500))
                init_exp = datetime.datetime.now(datetime.timezone.utc).replace(
                    tzinfo=None
                ) + datetime.timedelta(seconds=exp_in)
            creds = _HostRelayCredentials(
                port=int(info.get("port", 0)),
                secret=str(info.get("secret", "")),
                host=str(info.get("host", "")),
                service_account_email=str(info.get("client_email", "")),
                initial_token=init_tok,
                initial_expiry=init_exp,
            )
            creds.refresh(None)
            return creds, info
        if info.get("type") == "authorized_user":
            creds, _ = google.auth.load_credentials_from_dict(info)
        else:
            creds, _ = google.auth.load_credentials_from_dict(
                info, scopes=[CLOUD_PLATFORM_SCOPE]
            )
        return creds, info

    from google.auth import compute_engine
    from google.auth.transport.requests import Request

    creds = compute_engine.Credentials()
    try:
        creds.refresh(Request())
    except Exception as exc:
        raise ValueError(
            "GOOGLE_ADC_JSON environment variable is not set and the GCE metadata "
            f"server at 169.254.169.254 is not reachable: {exc}"
        ) from exc
    sa_email = getattr(creds, "service_account_email", None)
    info = (
        {"client_email": sa_email}
        if isinstance(sa_email, str) and sa_email and sa_email != "default"
        else {}
    )
    return creds, info


def runner_email(setting: str, project_id: str) -> str:
    """Resolve GOOGLE_TASK_RUNNER_SA to a service account email ('none' = use the host ADC)."""
    value = (setting or "auto").strip()
    if value.lower() in ("none", "false", "off", "disabled"):
        return ""
    if value.lower() == "auto":
        return f"{RUNNER_ACCOUNT_ID}@{project_id}.iam.gserviceaccount.com"
    if "@" not in value or not value.endswith(".gserviceaccount.com"):
        raise ValueError(
            f"GOOGLE_TASK_RUNNER_SA must be empty/'auto', 'none', or a service account email (got {value!r})"
        )
    return value


def _api(
    method: str,
    url: str,
    token: str,
    body: dict | None = None,
    project_id: str = "",
) -> tuple[int, dict]:
    """Execute a JSON REST request with bearer authentication and exponential backoff on 429/5xx."""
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


def _as_member(email: str) -> str:
    """Format an email address as an IAM member string ('serviceAccount:...' or 'user:...')."""
    kind = "serviceAccount" if email.endswith(".gserviceaccount.com") else "user"
    return f"{kind}:{email}"


def host_member(
    host_creds: google.auth.credentials.Credentials, info: dict, token: str
) -> str:
    """Resolve the IAM member string for the host ADC principal via credential metadata, tokeninfo, or userinfo."""
    email = info.get("client_email") or getattr(
        host_creds, "service_account_email", None
    )
    if isinstance(email, str) and email and email != "default":
        return f"serviceAccount:{email}"
    account = info.get("account")
    if isinstance(account, str) and "@" in account:
        return _as_member(account)
    for url in (
        "https://oauth2.googleapis.com/tokeninfo?access_token="
        + urllib.parse.quote(token),
        "https://openidconnect.googleapis.com/v1/userinfo",
    ):
        status, data = _api("GET", url, token)
        email = data.get("email") if status == 200 else None
        if isinstance(email, str) and email:
            return _as_member(email)
    raise RuntimeError(
        "could not determine the host ADC principal email (tokeninfo/userinfo returned no email; "
        "re-run `gcloud auth application-default login` keeping the default "
        "`openid,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/cloud-platform` scopes, "
        "or set GOOGLE_TASK_RUNNER_SA=<sa-email>|none)"
    )


def _add_bindings(policy: dict, member: str, roles: tuple[str, ...]) -> bool:
    """Add `member` to each role (unconditional bindings) and return True if the policy changed."""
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
) -> bool:
    """Read-modify-write an IAM policy with etag and new-SA propagation retries."""
    for attempt in range(12):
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
            return False
        policy["version"] = 3
        status, result = _api(
            "POST", set_url, token, {"policy": policy}, project_id=project_id
        )
        if status == 200:
            _log(f"granted {', '.join(roles)} to {member} on {what}")
            return True
        err_text = json.dumps(result).lower()
        if status in (409, 412) or (
            status == 400 and ("etag" in err_text or "does not exist" in err_text)
        ):
            time.sleep(min(10, 1 + attempt * 2))
            continue
        raise RuntimeError(f"setIamPolicy on {what} failed ({status}): {result}")
    raise RuntimeError(f"setIamPolicy on {what} kept conflicting")


def ensure_runner(
    host_creds: google.auth.credentials.Credentials,
    host_info: dict,
    project_id: str,
    email: str,
) -> bool:
    """Idempotently create the runner service account and grant its project and impersonation roles.

    Grant RUNNER_ROLES (editor, iam.securityAdmin, storage.admin, iap.tunnelResourceAccessor,
    aiplatform.user) on the project, and grant roles/iam.serviceAccountTokenCreator on the
    runner SA to the host ADC principal when not already inherited. Return True if the project
    IAM policy changed.
    """
    from google.auth.transport.requests import Request

    if not host_creds.valid or not host_creds.token:
        host_creds.refresh(Request())
    token = host_creds.token
    if not token:
        raise RuntimeError("host ADC refresh returned no access token")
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
        for _ in range(30):
            if _api("GET", sa_url, token, project_id=project_id)[0] == 200:
                break
            time.sleep(2)
    elif status != 200:
        raise RuntimeError(f"reading {email} failed ({status}): {data}")

    crm = f"https://cloudresourcemanager.googleapis.com/v1/projects/{project_id}"
    project_changed = _ensure_policy(
        f"{crm}:getIamPolicy",
        f"{crm}:setIamPolicy",
        token,
        f"serviceAccount:{email}",
        RUNNER_ROLES,
        f"project {project_id}",
        project_id=project_id,
    )
    perm_status, perm_data = _api(
        "POST",
        f"{sa_url}:testIamPermissions",
        token,
        {"permissions": ["iam.serviceAccounts.getAccessToken"]},
        project_id=project_id,
    )
    has_token_creator = perm_status == 200 and "iam.serviceAccounts.getAccessToken" in (
        perm_data.get("permissions") or ()
    )
    if not has_token_creator:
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
    return project_changed


def wait_for_project_permissions(
    runner_creds: impersonated_credentials.Credentials,
    project_id: str,
    email: str,
) -> None:
    """Wait until newly granted RUNNER_ROLES on `project_id` are live for `runner_creds`."""
    from google.auth.transport.requests import Request

    url = (
        f"https://cloudresourcemanager.googleapis.com/v1/projects/{project_id}"
        ":testIamPermissions"
    )
    wanted = set(RUNNER_REQUIRED_PERMISSIONS)
    deadline = time.monotonic() + PROPAGATION_TIMEOUT_SECONDS
    while True:
        runner_creds.refresh(Request())
        status, data = _api(
            "POST",
            url,
            runner_creds.token or "",
            {"permissions": list(RUNNER_REQUIRED_PERMISSIONS)},
            project_id=project_id,
        )
        granted = set(data.get("permissions") or ()) if status == 200 else set()
        if wanted.issubset(granted):
            return
        if time.monotonic() >= deadline:
            missing = sorted(wanted - granted)
            raise RuntimeError(
                f"RUNNER_ROLES on {project_id} for {email} did not propagate within "
                f"{PROPAGATION_TIMEOUT_SECONDS}s (missing: {missing})"
            )
        _log(f"waiting for RUNNER_ROLES on {project_id} to propagate for {email}...")
        time.sleep(5)


def impersonate(
    host_creds: google.auth.credentials.Credentials, email: str, wait: bool = True
) -> impersonated_credentials.Credentials:
    """Mint impersonated credentials for `email` from the host ADC, waiting for IAM propagation if requested."""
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
        except Exception as exc:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"cannot impersonate {email}: {exc}") from exc
            _log(f"waiting for permission to impersonate {email} to propagate...")
            time.sleep(10)


def id_token(runner_creds: google.auth.credentials.Credentials, audience: str) -> str:
    """Mint an OIDC identity token for the runner service account (defaulting audience to gcloud's client ID)."""
    from google.auth.transport.requests import Request

    # Callers pass the trial's source credentials, which are the impersonated runner whenever
    # a runner service account is configured (the only case in which this is called).
    if not isinstance(runner_creds, impersonated_credentials.Credentials):
        raise TypeError("identity tokens require impersonated runner credentials")
    creds = impersonated_credentials.IDTokenCredentials(
        target_credentials=runner_creds,
        target_audience=audience or DEFAULT_ID_TOKEN_AUDIENCE,
        include_email=True,
    )
    creds.refresh(Request())
    if not creds.token:
        raise RuntimeError(f"no identity token returned for audience {audience!r}")
    return creds.token


def trial_credentials(
    adc_json: str, project_id: str, runner_setting: str, bootstrap: bool = False
) -> tuple[google.auth.credentials.Credentials, dict, str]:
    """Return `(credentials_to_downscope, host_adc_info, runner_email)` for the trial.

    Impersonate a project-local service account (`harbor-task-runner@<project>` when
    `runner_setting="auto"`) so tools that act as the principal (OS Login / Cloud Run SSH,
    audit logs, API Keys) operate within the target project's organization and consumer
    quota instead of the host user's shared Cloud SDK quota project. When `runner_setting`
    is 'none'/'false'/'off'/'disabled', return the raw host ADC credentials directly.
    """
    host_creds, info = load_host_credentials(adc_json)
    email = runner_email(runner_setting, project_id)
    if not email:
        return host_creds, info, ""
    effective_setting = (runner_setting or "auto").strip().lower()
    project_changed = False
    if bootstrap and effective_setting == "auto":
        project_changed = ensure_runner(host_creds, info, project_id, email)
    creds = impersonate(host_creds, email)
    if project_changed:
        wait_for_project_permissions(creds, project_id, email)
    return creds, info, email
