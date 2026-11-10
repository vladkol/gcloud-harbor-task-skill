"""Trial identity: a project-local runner service account (default) or the host ADC directly.

GOOGLE_TASK_RUNNER_SA selects the principal that every token in a trial belongs to:
- "auto" (default when empty/unset): `harbor-task-runner@<project>.iam.gserviceaccount.com`.
  `ensure_runner()` creates it if missing, grants it RUNNER_ROLES on the project, and grants the
  host ADC principal `roles/iam.serviceAccountTokenCreator` on it. Every token is then minted by
  impersonating it.
- "none" / "false" / "off" / "disabled": use the host ADC from GOOGLE_ADC_JSON directly.
- "<email>": an existing service account, impersonated as-is (no bootstrap).

Why: tools that act *as the principal* (OS Login / Cloud Run SSH, audit logs) need a principal
inside the project's organization, and APIs like `apikeys.googleapis.com` reject user ADC tokens
whose OAuth client quota project is Google Cloud SDK's shared project (`764086051850`). A service
account created in the target project belongs to the project's organization and has the project
as its native consumer identity.

Downscoping is unchanged: callers wrap the returned credentials in a Credential Access Boundary.
The host ADC stays the root credential and is only ever used to impersonate (and, for "auto",
to bootstrap). No service account key is ever created.

Stdlib + the Cloud SDK's bundled google-auth (PYTHONPATH=/usr/lib/google-cloud-sdk/lib/third_party).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

for _extra_path in (
    "/usr/lib/google-cloud-sdk/lib/third_party",
    "/usr/local/lib/google-cloud-task",
):
    if _extra_path not in sys.path and os.path.isdir(_extra_path):
        sys.path.insert(0, _extra_path)

import google.auth
import google.auth.credentials
from google.auth import exceptions as google_auth_exceptions
from google.auth import impersonated_credentials

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
RUNNER_ACCOUNT_ID = "harbor-task-runner"
# The runner's own project roles. Every stage is further downscoped from these.
# - editor: create/manage resources
# - iam.securityAdmin: project and resource-level setIamPolicy (no owner anywhere)
# - storage.admin: bucket IAM & object lifecycle management (matches DEFAULT_ADMIN_ROLES)
# - iap.tunnelResourceAccessor: IAP TCP forwarding (Cloud Run / Compute SSH); editor lacks it
# - aiplatform.user: Gemini platform (f.k.a. "Vertex AI") calls (matches DEFAULT_ADMIN_ROLES)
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
    "aiplatform.endpoints.predict",
)
RUNNER_BOOTSTRAP_APIS = (
    "serviceusage.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "sts.googleapis.com",
    "apikeys.googleapis.com",
)
TOKEN_CREATOR_ROLE = "roles/iam.serviceAccountTokenCreator"
# Default audience for identity tokens requested without one (gcloud's OAuth client ID,
# the audience `gcloud auth print-identity-token` tokens carry for user credentials).
DEFAULT_ID_TOKEN_AUDIENCE = "32555940559.apps.googleusercontent.com"
PROPAGATION_TIMEOUT_SECONDS = 300
IMPERSONATED_REUSE_MIN_TTL_SECONDS = 3000.0
IMPERSONATED_REFRESH_RETRY_BUDGET_SECONDS = 60.0
IMPERSONATED_FALLBACK_MIN_TTL_SECONDS = 300.0
DEFAULT_GEMINI_PROBE_MODEL = "gemini-4-argon"
GEMINI_READINESS_TIMEOUT_SECONDS = 180.0
GEMINI_READINESS_POLL_SECONDS = 5.0
METADATA_SIDE_TOKEN_URL = (
    "http://metadata/computeMetadata/v1/instance/service-accounts/default/token"
)


def _log(message: str) -> None:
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
    """Credentials fetched from a host-published metadata relay via the container's bridge gateway."""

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
                                datetime.timezone.utc  # noqa: UP017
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

        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)  # noqa: UP017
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
                init_exp = datetime.datetime.now(
                    datetime.timezone.utc  # noqa: UP017
                ).replace(tzinfo=None) + datetime.timedelta(seconds=exp_in)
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


def _is_service_disabled(status: int, payload: dict) -> bool:
    if status != 403:
        return False
    raw = json.dumps(payload).lower()
    return "service_disabled" in raw or "has not been used in project" in raw


def _api(
    method: str,
    url: str,
    token: str,
    body: dict | None = None,
    project_id: str = "",
    *,
    retry_service_disabled: bool = False,
) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    last_status = 500
    last_payload: dict = {}
    max_attempts = 12 if retry_service_disabled else 6
    for attempt in range(max_attempts):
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
            if last_status in (429, 500, 502, 503, 504) and attempt < max_attempts - 1:
                time.sleep(min(30, 2**attempt))
                continue
            if (
                retry_service_disabled
                and _is_service_disabled(last_status, last_payload)
                and attempt < max_attempts - 1
            ):
                time.sleep(5)
                continue
            return last_status, last_payload
        except urllib.error.URLError as exc:
            last_payload = {"error": {"message": str(exc)}}
            if attempt < max_attempts - 1:
                time.sleep(min(30, 2**attempt))
                continue
            return last_status, last_payload
    return last_status, last_payload


def _wait_serviceusage_op(token: str, op: dict, project_id: str = "") -> None:
    op_name = str(op.get("name") or "").lstrip("/")
    if op.get("done") or not op_name or op_name == "operations/noop.DONE_OPERATION":
        if "error" in op:
            raise RuntimeError(
                f"Service Usage operation {op_name} failed: {op['error']}"
            )
        return
    url = f"https://serviceusage.googleapis.com/v1/{op_name}"
    deadline = time.monotonic() + PROPAGATION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(3)
        status, data = _api("GET", url, token, project_id=project_id)
        if status == 200 and data.get("done"):
            if "error" in data:
                raise RuntimeError(
                    f"Service Usage operation {op_name} failed: {data['error']}"
                )
            return
    raise RuntimeError(f"Service Usage operation {op_name} timed out")


def _ensure_bootstrap_apis(token: str, project_id: str) -> None:
    """Enable core IAM/STS/CRM/ServiceUsage APIs required on cold projects."""
    su = f"https://serviceusage.googleapis.com/v1/projects/{project_id}/services"
    status, data = _api(
        "POST",
        f"{su}:batchEnable",
        token,
        {"serviceIds": list(RUNNER_BOOTSTRAP_APIS)},
        project_id=project_id,
    )
    if _is_service_disabled(status, data):
        # If serviceusage.googleapis.com itself is disabled on `project_id`, sending
        # X-Goog-User-Project: <project_id> is rejected; enable serviceusage first without it.
        su_status, su_op = _api(
            "POST",
            f"{su}/serviceusage.googleapis.com:enable",
            token,
            {},
            project_id="",
        )
        if su_status != 200:
            raise RuntimeError(
                f"enabling serviceusage.googleapis.com on {project_id} failed ({su_status}): {su_op}"
            )
        _wait_serviceusage_op(token, su_op, project_id="")
        status, data = _api(
            "POST",
            f"{su}:batchEnable",
            token,
            {"serviceIds": list(RUNNER_BOOTSTRAP_APIS)},
            project_id=project_id,
            retry_service_disabled=True,
        )
    if status != 200:
        raise RuntimeError(
            f"enabling bootstrap APIs on {project_id} failed ({status}): {data}"
        )
    _wait_serviceusage_op(token, data, project_id=project_id)
    _log(f"enabled bootstrap APIs on {project_id}: {', '.join(RUNNER_BOOTSTRAP_APIS)}")


def _as_member(email: str) -> str:
    """Format an email address as an IAM member string ('serviceAccount:...' or 'user:...')."""
    kind = "serviceAccount" if email.endswith(".gserviceaccount.com") else "user"
    return f"{kind}:{email}"


def host_member(
    host_creds: google.auth.credentials.Credentials, info: dict, token: str
) -> str:
    """IAM member string for the host ADC principal (user:... or serviceAccount:...)."""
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
) -> bool:
    """Read-modify-write an IAM policy with etag and new-SA propagation retries.

    Returns True if the policy was modified, False if all bindings were already present.
    """
    for attempt in range(12):
        status, policy = _api(
            "POST",
            get_url,
            token,
            {"options": {"requestedPolicyVersion": 3}},
            project_id=project_id,
            retry_service_disabled=True,
        )
        if status != 200:
            raise RuntimeError(f"getIamPolicy on {what} failed ({status}): {policy}")
        if not _add_bindings(policy, member, roles):
            return False
        policy["version"] = 3
        status, result = _api(
            "POST",
            set_url,
            token,
            {"policy": policy},
            project_id=project_id,
            retry_service_disabled=True,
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
    """Idempotently create the runner service account and its grants (GOOGLE_TASK_RUNNER_SA=auto).

    Returns True if the project IAM policy was modified (so the caller should wait for
    project-level role propagation before serving tokens to Stage 1).
    """
    from google.auth.transport.requests import Request

    if not host_creds.valid or not host_creds.token:
        host_creds.refresh(Request())
    token = str(host_creds.token or "")
    if not token:
        raise RuntimeError("host ADC refresh returned no access token")
    iam = "https://iam.googleapis.com/v1"
    sa_url = f"{iam}/projects/{project_id}/serviceAccounts/{email}"

    status, data = _api("GET", sa_url, token, project_id=project_id)
    if status == 404 or _is_service_disabled(status, data):
        _ensure_bootstrap_apis(token, project_id)
        if status != 404:
            status, data = _api(
                "GET", sa_url, token, project_id=project_id, retry_service_disabled=True
            )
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
            retry_service_disabled=True,
        )
        if status not in (200, 409):
            raise RuntimeError(f"creating {email} failed ({status}): {data}")
        _log(f"created service account {email}")
        # A new account is not immediately visible to setIamPolicy.
        for _ in range(30):
            if (
                _api(
                    "GET",
                    sa_url,
                    token,
                    project_id=project_id,
                    retry_service_disabled=True,
                )[0]
                == 200
            ):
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
        retry_service_disabled=True,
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


_TRANSIENT_IAM_CODE_RE = re.compile(
    r"['\"]code['\"]\s*:\s*(403|404|429|500|502|503|504)\b"
)
_PERMANENT_IAM_CODE_RE = re.compile(r"['\"]code['\"]\s*:\s*(400|401)\b")
_TRANSIENT_IAM_TOKENS = (
    "not_found",
    "requested entity was not found",
    "permission_denied",
    "resource_exhausted",
    "unavailable",
    "internal",
    "deadline_exceeded",
)
_PERMANENT_IAM_TOKENS = (
    "invalid_argument",
    "invalid_grant",
    "unauthenticated",
)


def _is_retryable_impersonation_error(exc: BaseException) -> bool:
    """Return True if `exc` looks like transient IAM replica lag or transport instability."""
    if isinstance(
        exc,
        (
            google_auth_exceptions.TransportError,
            urllib.error.URLError,
            TimeoutError,
            OSError,
        ),
    ):
        return True
    if not isinstance(exc, google_auth_exceptions.RefreshError):
        return False
    raw = " ".join(str(a) for a in exc.args).lower()
    if _PERMANENT_IAM_CODE_RE.search(raw) or any(
        tok in raw for tok in _PERMANENT_IAM_TOKENS
    ):
        return False
    return bool(
        _TRANSIENT_IAM_CODE_RE.search(raw)
        or any(tok in raw for tok in _TRANSIENT_IAM_TOKENS)
    )


def _retry_transient_impersonation_call(
    fn: Callable[[], None],
    label: str,
    budget_seconds: float = IMPERSONATED_REFRESH_RETRY_BUDGET_SECONDS,
) -> None:
    deadline = time.monotonic() + budget_seconds
    attempt = 0
    while True:
        try:
            fn()
            return
        except Exception as exc:
            if not _is_retryable_impersonation_error(exc):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            delay = min(remaining, min(10.0, float(2**attempt)))
            attempt += 1
            _log(
                f"transient IAM refresh error for {label} ({type(exc).__name__}); "
                f"retrying in {delay:.1f}s..."
            )
            time.sleep(delay)


class _ResilientImpersonatedCredentials(impersonated_credentials.Credentials):
    """Impersonated credentials resilient to cold-project IAM replica lag.

    `google.auth.downscoped.Credentials.refresh()` unconditionally refreshes its
    `source_credentials` on every STS exchange. On a brand-new `harbor-task-runner`
    service account, back-to-back `generateAccessToken` calls can hit an IAM replica
    that has not yet observed the new account (`404 Requested entity was not found`).
    Reusing recently minted tokens and retrying transient replica errors prevents
    cold-project sidecar crashes while staying a true `impersonated_credentials.Credentials`
    subclass for `IDTokenCredentials`.
    """

    def __init__(
        self,
        *args: Any,
        reuse_min_ttl_seconds: float = IMPERSONATED_REUSE_MIN_TTL_SECONDS,
        retry_budget_seconds: float = IMPERSONATED_REFRESH_RETRY_BUDGET_SECONDS,
        fallback_min_ttl_seconds: float = IMPERSONATED_FALLBACK_MIN_TTL_SECONDS,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._refresh_lock = threading.Lock()
        self._reuse_min_ttl_seconds = reuse_min_ttl_seconds
        self._retry_budget_seconds = retry_budget_seconds
        self._fallback_min_ttl_seconds = fallback_min_ttl_seconds

    def _refresh_once(self, request: Any) -> None:
        super().refresh(request)

    def refresh(self, request: Any) -> None:
        with self._refresh_lock:
            now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)  # noqa: UP017
            if (
                self.token
                and self.expiry is not None
                and (self.expiry - now).total_seconds() >= self._reuse_min_ttl_seconds
            ):
                return

            prev_token = self.token
            prev_expiry = self.expiry
            try:
                _retry_transient_impersonation_call(
                    lambda: self._refresh_once(request),
                    label=getattr(self, "_target_principal", "runner"),
                    budget_seconds=self._retry_budget_seconds,
                )
            except Exception as exc:
                now_after = datetime.datetime.now(
                    datetime.timezone.utc  # noqa: UP017
                ).replace(tzinfo=None)
                if (
                    _is_retryable_impersonation_error(exc)
                    and prev_token
                    and prev_expiry is not None
                    and (prev_expiry - now_after).total_seconds()
                    >= self._fallback_min_ttl_seconds
                ):
                    self.token = prev_token
                    self.expiry = prev_expiry
                    _log(
                        "WARNING: transient IAM refresh outage; continuing with still-valid runner token."
                    )
                    return
                raise


def impersonate(
    host_creds: google.auth.credentials.Credentials, email: str, wait: bool = True
) -> impersonated_credentials.Credentials:
    """Credentials for `email`, minted from the host ADC. Waits for IAM propagation if asked."""
    from google.auth.transport.requests import Request

    creds = _ResilientImpersonatedCredentials(
        source_credentials=host_creds,
        target_principal=email,
        target_scopes=[CLOUD_PLATFORM_SCOPE],
        lifetime=3600,
    )
    deadline = time.monotonic() + (PROPAGATION_TIMEOUT_SECONDS if wait else 0)
    while True:
        try:
            creds._refresh_once(Request())
            return creds
        except Exception as exc:  # google.auth.exceptions.RefreshError on 403/404 while SA/grants propagate
            if time.monotonic() >= deadline:
                raise RuntimeError(f"cannot impersonate {email}: {exc}") from exc
            _log(f"waiting for permission to impersonate {email} to propagate...")
            time.sleep(10)


def id_token(runner_creds: google.auth.credentials.Credentials, audience: str) -> str:
    """OIDC identity token for the runner service account."""
    from google.auth.transport.requests import Request

    if not isinstance(runner_creds, impersonated_credentials.Credentials):
        raise TypeError("identity tokens require impersonated runner credentials")
    creds = impersonated_credentials.IDTokenCredentials(
        target_credentials=runner_creds,
        target_audience=audience or DEFAULT_ID_TOKEN_AUDIENCE,
        include_email=True,
    )
    _retry_transient_impersonation_call(
        lambda: creds.refresh(Request()),
        label="runner-id-token",
    )
    if not creds.token:
        raise RuntimeError(f"no identity token returned for audience {audience!r}")
    return creds.token


def trial_credentials(
    adc_json: str,
    project_id: str,
    runner_setting: str,
    bootstrap: bool = False,
    wait: bool = True,
) -> tuple[google.auth.credentials.Credentials, dict, str]:
    """Return (credentials to downscope, host ADC info, runner email or '').

    With a runner configured (default: 'auto') the credentials are the impersonated runner;
    when set to 'none'/'false'/'off'/'disabled', the host ADC is used directly.
    `bootstrap=True` idempotently ensures the service account and all RUNNER_ROLES bindings
    exist, and waits for newly granted project roles to propagate before returning.
    """
    host_creds, info = load_host_credentials(adc_json)
    email = runner_email(runner_setting, project_id)
    if not email:
        return host_creds, info, ""
    effective_setting = (runner_setting or "auto").strip().lower()
    project_changed = False
    if bootstrap and effective_setting == "auto":
        project_changed = ensure_runner(host_creds, info, project_id, email)
    creds = impersonate(host_creds, email, wait=wait)
    if project_changed:
        wait_for_project_permissions(creds, project_id, email)
    return creds, info, email


def gemini_platform_count_tokens_url(
    project_id: str,
    location: str = "global",
    model: str = DEFAULT_GEMINI_PROBE_MODEL,
) -> str:
    """REST countTokens URL matching google-genai Gemini platform routing."""
    loc = (location or "global").strip() or "global"
    if loc == "global":
        host = "aiplatform.googleapis.com"
    elif loc in ("us", "eu"):
        host = f"aiplatform.{loc}.rep.googleapis.com"
    else:
        host = f"{loc}-aiplatform.googleapis.com"
    return (
        f"https://{host}/v1beta1/projects/{project_id}/locations/{loc}"
        f"/publishers/google/models/{model}:countTokens"
    )


def fetch_metadata_token(
    metadata_token_url: str = METADATA_SIDE_TOKEN_URL,
) -> str:
    """Fetch an access token from a metadata endpoint without `X-Metadata-Stage-Cap`.

    When called from Stage 1 `provision` against `http://metadata/...`, omitting
    `X-Metadata-Stage-Cap` deliberately requests the downscoped `agent`-stage token
    (`AGENT_AVAILABLE_ROLES` + `GEMINI_PLATFORM_INFERENCE_ROLE`), verifying the exact
    credential boundary the agent will receive in Stage 2.
    """
    req = urllib.request.Request(
        metadata_token_url,
        headers={"Metadata-Flavor": "Google"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    token = payload.get("access_token")
    if not isinstance(token, str) or not token:
        raise RuntimeError("metadata server returned no access_token")
    return token


def _probe_gemini_count_tokens(
    url: str, token: str, project_id: str
) -> tuple[int, str, str]:
    """Single-shot countTokens probe returning `(http_status, rpc_status, detail)`.

    Never includes `token` in any return value or exception.
    """
    body = json.dumps(
        {"contents": [{"role": "user", "parts": [{"text": "ok"}]}]}
    ).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("X-Goog-User-Project", project_id)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
            return resp.status, "OK", ""
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        rpc_status = ""
        msg = ""
        try:
            parsed = json.loads(raw)
            err = parsed.get("error") if isinstance(parsed, dict) else None
            if isinstance(err, dict):
                rpc_status = str(err.get("status") or "")
                msg = str(err.get("message") or "")[:200]
        except ValueError:
            msg = raw[:200]
        return exc.code, rpc_status, msg
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, "NETWORK_ERROR", str(exc)[:200]


def wait_for_gemini_platform_readiness(
    project_id: str,
    location: str = "global",
    model: str = DEFAULT_GEMINI_PROBE_MODEL,
    token_getter: Callable[[], str] | None = None,
    metadata_token_url: str = METADATA_SIDE_TOKEN_URL,
    timeout_seconds: float = GEMINI_READINESS_TIMEOUT_SECONDS,
    poll_seconds: float = GEMINI_READINESS_POLL_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Wait until Gemini platform (`aiplatform.googleapis.com`) data-plane IAM & API caches are live.

    On cold Google Cloud projects where `harbor-task-runner` was just granted `roles/aiplatform.user`
    or `aiplatform.googleapis.com` was just enabled, `aiplatform.googleapis.com`'s data-plane IAM
    cache can lag 15-90s behind Cloud Resource Manager `testIamPermissions`. Probing `:countTokens`
    verifies `aiplatform.endpoints.predict` end-to-end with zero generation cost.
    """
    loc = (location or "global").strip() or "global"
    required_locations = ("global",) if loc == "global" else ("global", loc)
    get_token = token_getter or (
        lambda: fetch_metadata_token(metadata_token_url=metadata_token_url)
    )

    pending = list(required_locations)
    deadline = time.monotonic() + timeout_seconds
    last_diag = "no probe completed"

    while pending:
        try:
            token = get_token()
        except Exception as exc:  # noqa: BLE001
            last_diag = f"metadata token fetch failed ({type(exc).__name__})"
            token = ""

        if token:
            still_pending: list[str] = []
            for target_loc in pending:
                url = gemini_platform_count_tokens_url(
                    project_id, location=target_loc, model=model
                )
                http_code, rpc_status, detail = _probe_gemini_count_tokens(
                    url, token, project_id
                )
                # HTTP 200 proves both API activation and `aiplatform.endpoints.predict` are live.
                # When a probe model is not hosted in `target_loc` or not allowlisted on the
                # project, `aiplatform.googleapis.com` returns 404 NOT_FOUND only *after* API
                # activation and IAM authorization succeed (unpropagated IAM returns 403).
                if http_code == 200 or (http_code == 404 and rpc_status == "NOT_FOUND"):
                    continue
                last_diag = (
                    f"location={target_loc} http={http_code} status={rpc_status or 'UNKNOWN'}"
                    + (f" ({detail})" if detail else "")
                )
                still_pending.append(target_loc)
            pending = still_pending
            if not pending:
                return

        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Gemini platform inference readiness on {project_id} did not propagate within "
                f"{timeout_seconds:.0f}s (last probe: {last_diag})"
            )
        _log(f"waiting for Gemini platform readiness on {project_id} ({last_diag})...")
        sleep_fn(poll_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Harbor Google Cloud trial identity and readiness helper."
    )
    parser.add_argument(
        "--wait-gemini-platform",
        action="store_true",
        help="Wait until Gemini platform (aiplatform.googleapis.com) countTokens succeeds.",
    )
    parser.add_argument("--project", default="", help="Google Cloud project ID.")
    parser.add_argument(
        "--location",
        default="global",
        help="Gemini platform location (default: global).",
    )
    parser.add_argument(
        "--metadata-token-url",
        default=METADATA_SIDE_TOKEN_URL,
        help="Metadata token endpoint URL.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=GEMINI_READINESS_TIMEOUT_SECONDS,
        help="Readiness timeout in seconds.",
    )
    args = parser.parse_args(argv)

    if args.wait_gemini_platform:
        project_id = (
            args.project
            or os.environ.get("GOOGLE_CLOUD_PROJECT")
            or os.environ.get("GCLOUD_PROJECT")
            or ""
        ).strip()
        if not project_id:
            _log("ERROR: --project or GOOGLE_CLOUD_PROJECT is required.")
            return 1
        try:
            wait_for_gemini_platform_readiness(
                project_id=project_id,
                location=args.location,
                metadata_token_url=args.metadata_token_url,
                timeout_seconds=args.timeout,
            )
            return 0
        except Exception as exc:  # noqa: BLE001
            _log(f"ERROR: {exc}")
            return 1

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
