#!/usr/bin/env python3
"""GCE Metadata Server emulator that mints project-scoped OAuth2 access tokens.

Supports:
1. Project-scoped STS downscoped tokens locked to //cloudresourcemanager.googleapis.com/projects/$GOOGLE_CLOUD_PROJECT.
2. Phase-aware privilege separation:
   - Agent stack: serves ADMIN_AVAILABLE_ROLES to the `provision` container until
     `/handoff/.provision_done` is created, then permanently switches to serving
     AGENT_AVAILABLE_ROLES for the `main` (agent) container.
   - Verifier stack: supports a one-time cryptographic lock (`/_internal/lock-judge`
     and `/_internal/unlock-admin`) so Stage 3.2 (LLM-as-a-Judge) only receives
     read-only JUDGE_AVAILABLE_ROLES while Stage 3.1 (Deterministic verify + cleanup)
     receives ADMIN_AVAILABLE_ROLES.
3. Custom GCE instance attributes at `/computeMetadata/v1/instance/attributes/`:
   - Serves `/handoff/resources.txt` at `/computeMetadata/v1/instance/attributes/resources`
   - Serves key-value exports from `/handoff/agent_env.sh` as individual attributes.
4. AGENT_GEMINI_PLATFORM_INFERENCE=true adds GEMINI_PLATFORM_INFERENCE_ROLE to the agent roles,
   so an agent can call Gemini platform (f.k.a. "Vertex AI") models with its own
   downscoped token (for example Antigravity CLI with AGY_ADC_AUTH=true).
5. GOOGLE_TASK_RUNNER_SA (see task_identity.py): every token is minted for a project-local
   runner service account impersonated from the host ADC instead of the host ADC itself
   ("auto" creates and grants `harbor-task-runner@<project>`). The instance identity
   (service-accounts/default/email) is then the runner's email.
"""

from __future__ import annotations

import datetime
import hmac
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import google.auth
import task_identity
import urllib3
from google.auth import downscoped
from google.auth.transport.urllib3 import Request

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
# No roles/owner anywhere: editor + iam.securityAdmin (project/resource setIamPolicy) cover
# administration; iap.tunnelResourceAccessor covers SSH through IAP (editor lacks it).
DEFAULT_ADMIN_ROLES = (
    "inRole:roles/editor",
    "inRole:roles/iam.securityAdmin",
    "inRole:roles/storage.admin",
    "inRole:roles/iap.tunnelResourceAccessor",
    "inRole:roles/viewer",
    "inRole:roles/aiplatform.user",
)
DEFAULT_AGENT_ROLES = (
    "inRole:roles/viewer",
    "inRole:roles/serviceusage.serviceUsageConsumer",
)
DEFAULT_JUDGE_ROLES = (
    "inRole:roles/viewer",
    "inRole:roles/storage.objectViewer",
    "inRole:roles/aiplatform.user",
)
# Exactly one permission, `aiplatform.endpoints.predict` (model inference, including countTokens).
# It is the smallest predefined role with that permission; it cannot create or deploy resources.
# Credential Access Boundaries accept no condition on project-wide rules, so the permission
# can't be pinned to Gemini models only.
GEMINI_PLATFORM_INFERENCE_ROLE = "inRole:roles/aiplatform.rapidevalServiceAgent"
TRUE_VALUES = ("true", "1", "yes", "on")
DEFAULT_NUMERIC_PROJECT_ID = "100000000000"
REFRESH_MARGIN_SECONDS = 120
HANDOFF_DIR = Path(os.environ.get("HANDOFF_DIR", "/handoff"))
PROVISION_DONE_FILE = HANDOFF_DIR / ".provision_done"
RESOURCES_TXT_FILE = HANDOFF_DIR / "resources.txt"
AGENT_ENV_FILE = HANDOFF_DIR / "agent_env.sh"
STAGE_CAP_HEADER = "X-Metadata-Stage-Cap"
HANDOFF_POLL_INTERVAL_SECONDS = 0.5
DNS_UPSTREAMS = (("8.8.8.8", 53), ("8.8.4.4", 53))


def _parse_roles(raw: str, default: tuple[str, ...]) -> tuple[str, ...]:
    cleaned = raw.strip()
    if cleaned.lower() in ("none", "disabled", "false", "off"):
        return ()
    parsed = tuple(r.strip() for r in cleaned.split(",") if r.strip())
    return parsed if parsed else default


def _with_inference_role(roles: tuple[str, ...], enabled: bool) -> tuple[str, ...]:
    """Append GEMINI_PLATFORM_INFERENCE_ROLE unless disabled, empty (`none`), or present."""
    if not enabled or not roles or GEMINI_PLATFORM_INFERENCE_ROLE in roles:
        return roles
    return (*roles, GEMINI_PLATFORM_INFERENCE_ROLE)


def _ensure_public_dns_resolv_conf() -> None:
    """Ensure /etc/resolv.conf uses public DNS so binding 169.254.169.254/32 never breaks DNS on GCE."""
    resolv = Path("/etc/resolv.conf")
    try:
        resolv.write_text(
            "nameserver 8.8.8.8\nnameserver 8.8.4.4\noptions ndots:0\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def _start_dns_forwarder(bind_host: str = "0.0.0.0", port: int = 53) -> None:
    """Forward UDP/TCP port 53 to public DNS so 169.254.169.254:53 works on GCE/Cloud Build."""
    try:
        udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        udp_sock.bind((bind_host, port))
    except OSError:
        return

    def _handle_udp(data: bytes, addr: tuple[str, int]) -> None:
        for upstream in DNS_UPSTREAMS:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.settimeout(3.0)
                    s.sendto(data, upstream)
                    resp, _ = s.recvfrom(4096)
                udp_sock.sendto(resp, addr)
                return
            except OSError:
                continue

    def _udp_loop() -> None:
        while True:
            try:
                data, addr = udp_sock.recvfrom(4096)
                threading.Thread(
                    target=_handle_udp, args=(data, addr), daemon=True
                ).start()
            except OSError:
                break

    threading.Thread(target=_udp_loop, daemon=True).start()

    try:
        tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tcp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        tcp_sock.bind((bind_host, port))
        tcp_sock.listen(64)
    except OSError:
        return

    def _pipe(src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                buf = src.recv(16384)
                if not buf:
                    break
                dst.sendall(buf)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                try:
                    s.close()
                except OSError:
                    pass

    def _handle_tcp(client: socket.socket) -> None:
        for upstream in DNS_UPSTREAMS:
            try:
                remote = socket.create_connection(upstream, timeout=4.0)
                threading.Thread(
                    target=_pipe, args=(client, remote), daemon=True
                ).start()
                threading.Thread(
                    target=_pipe, args=(remote, client), daemon=True
                ).start()
                return
            except OSError:
                continue
        try:
            client.close()
        except OSError:
            pass

    def _tcp_loop() -> None:
        while True:
            try:
                client, _ = tcp_sock.accept()
                threading.Thread(
                    target=_handle_tcp, args=(client,), daemon=True
                ).start()
            except OSError:
                break

    threading.Thread(target=_tcp_loop, daemon=True).start()


def _ensure_metadata_ip_alias() -> None:
    """Bind 169.254.169.254/32 to lo so the container answers metadata requests routed to it."""
    try:
        subprocess.run(
            ["ip", "addr", "add", "169.254.169.254/32", "dev", "lo"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        pass


class IdentityTokensDisabledError(Exception):
    """Raised when the identity endpoint is requested while IDENTITY_ENDPOINT_ENABLED=false.

    Mapped to HTTP 404 (not 403): gcloud requests an ID token on every credential
    refresh (including `gcloud auth print-access-token`) and only tolerates 404 from
    the identity endpoint; a 403 makes gcloud raise MetadataServerException.
    """


class ScopedCredentialSet:
    """Holds a downscoped credential for a specific role tuple."""

    def __init__(
        self,
        source_creds: google.auth.credentials.Credentials,
        project_id: str,
        roles: tuple[str, ...],
        request: Request,
    ) -> None:
        self.roles = roles
        self._request = request
        self._lock = threading.Lock()
        if not roles:
            self._creds = None
            return
        rule = downscoped.AccessBoundaryRule(
            available_resource=(
                f"//cloudresourcemanager.googleapis.com/projects/{project_id}"
            ),
            available_permissions=list(roles),
        )
        boundary = downscoped.CredentialAccessBoundary(rules=[rule])
        self._creds = downscoped.Credentials(
            source_credentials=source_creds,
            credential_access_boundary=boundary,
            quota_project_id=project_id,
        )

    def get_token_payload(self) -> dict[str, object]:
        if self._creds is None:
            raise PermissionError("Metadata server is disabled for this stage.")
        with self._lock:
            now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)  # noqa: UP017
            expiry = self._creds.expiry
            needs_refresh = (
                not self._creds.token
                or expiry is None
                or (expiry - now).total_seconds() < REFRESH_MARGIN_SECONDS
            )
            if needs_refresh:
                task_identity._retry_transient_impersonation_call(
                    lambda: self._creds.refresh(self._request),
                    label="sts-downscoped-token",
                )
                now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)  # noqa: UP017
                expiry = self._creds.expiry

            expires_in = (
                max(1, int((expiry - now).total_seconds()))
                if expiry is not None
                else 3599
            )
            return {
                "access_token": self._creds.token,
                "expires_in": expires_in,
                "token_type": "Bearer",
            }


class MultiStageTokenBroker:
    """Manages project-scoped tokens across Pre-Provisioning, Agent, and Verifier stages."""

    def __init__(
        self,
        adc_json: str,
        project_id: str,
        region: str,
        admin_roles: tuple[str, ...],
        agent_roles: tuple[str, ...],
        judge_roles: tuple[str, ...],
        initial_mode: str = "auto",
        allow_identity_token: bool = False,
        runner_setting: str = "",
    ) -> None:
        if not project_id:
            raise ValueError("GOOGLE_CLOUD_PROJECT environment variable is required.")
        if not region:
            raise ValueError("GOOGLE_CLOUD_REGION environment variable is required.")

        self.project_id = project_id
        self.region = region
        self.zone = f"{region}-a"
        self._mode_lock = threading.Lock()
        self._initial_mode = (
            initial_mode  # "auto" (agent stack) or "admin" (verifier stack)
        )
        self._mode = initial_mode  # "auto", "agent", "judge", "admin"
        self._allow_identity_token = allow_identity_token
        self._judge_unlock_secret: str | None = None
        self._admin_roles = admin_roles
        self._cleanup_ips: set[str] = set()
        self._cleanup_caps: set[str] = set()

        self._http = urllib3.PoolManager()
        self._request = Request(self._http)

        # Root credentials for every stage: the host ADC (from GOOGLE_ADC_JSON or the host GCE
        # metadata server), or the runner service account impersonated from it
        # (GOOGLE_TASK_RUNNER_SA; "auto" creates and grants it first).
        self._source_creds, cred_info, self._runner_email = (
            task_identity.trial_credentials(
                adc_json, project_id, runner_setting, bootstrap=True
            )
        )

        self._admin_set = ScopedCredentialSet(
            self._source_creds, project_id, admin_roles, self._request
        )
        self._agent_set = ScopedCredentialSet(
            self._source_creds, project_id, agent_roles, self._request
        )
        self._judge_set = ScopedCredentialSet(
            self._source_creds, project_id, judge_roles, self._request
        )

        # Warm up primary token on startup and resolve metadata identity.
        if self._admin_set.roles:
            self._admin_set.get_token_payload()
        elif self._agent_set.roles:
            self._agent_set.get_token_payload()
        elif self._judge_set.roles:
            self._judge_set.get_token_payload()
        else:
            self._source_creds.refresh(self._request)
        self.principal_email = self._runner_email or self._resolve_principal_email(
            cred_info
        )
        self.numeric_project_id = self._resolve_numeric_project_id()
        self._start_handoff_watcher()

    @staticmethod
    def _parse_registration_lines(raw: str) -> tuple[set[str], set[str]]:
        caps: set[str] = set()
        ips: set[str] = set()
        for raw_line in raw.splitlines():
            entry = raw_line.strip()
            if not entry:
                continue
            if entry.startswith("cap:"):
                cap = entry[len("cap:") :].strip()
                if cap:
                    caps.add(cap)
            else:
                ips.add(entry)
        return caps, ips

    @staticmethod
    def _matches_capability(stage_cap: str, valid_caps: set[str]) -> bool:
        if not stage_cap or not valid_caps:
            return False
        return any(hmac.compare_digest(cap, stage_cap) for cap in valid_caps)

    @classmethod
    def _is_provision_client(cls, client_ip: str = "", stage_cap: str = "") -> bool:
        prov_ip_file = HANDOFF_DIR / ".provision_ip"
        prov_caps: set[str] = set()
        prov_ips: set[str] = set()
        if prov_ip_file.exists():
            try:
                prov_caps, prov_ips = cls._parse_registration_lines(
                    prov_ip_file.read_text(encoding="utf-8")
                )
            except OSError:
                pass
        if prov_caps:
            return cls._matches_capability(stage_cap, prov_caps)
        if not client_ip or client_ip == "127.0.0.1":
            return True
        return client_ip in prov_ips

    def _ingest_cleanup_file(self) -> None:
        if not hasattr(self, "_cleanup_ips"):
            self._cleanup_ips = set()
        if not hasattr(self, "_cleanup_caps"):
            self._cleanup_caps = set()
        cleanup_ip_file = HANDOFF_DIR / ".cleanup_ip"
        if cleanup_ip_file.exists():
            try:
                caps, ips = self._parse_registration_lines(
                    cleanup_ip_file.read_text(encoding="utf-8")
                )
                if caps or ips:
                    self._cleanup_caps.update(caps)
                    self._cleanup_ips.update(ips)
                    cleanup_ip_file.unlink(missing_ok=True)
            except OSError:
                pass

    def _is_cleanup_client(self, client_ip: str = "", stage_cap: str = "") -> bool:
        self._ingest_cleanup_file()
        if self._cleanup_caps:
            return self._matches_capability(stage_cap, self._cleanup_caps)
        if not client_ip or client_ip == "127.0.0.1":
            return False
        return client_ip in self._cleanup_ips

    def _lock_to_agent_if_provision_done_locked(self) -> bool:
        if self._mode == "auto" and PROVISION_DONE_FILE.exists():
            self._mode = "agent"
            project_id = getattr(self, "project_id", "")
            req = getattr(self, "_request", None)
            src = getattr(self, "_source_creds", None)
            self._admin_set = ScopedCredentialSet(src, project_id, (), req)
            self._judge_set = ScopedCredentialSet(src, project_id, (), req)
            try:
                (HANDOFF_DIR / ".provision_ip").unlink(missing_ok=True)
            except OSError:
                pass
            return True
        return False

    def _poll_handoff_state_once(self) -> None:
        with self._mode_lock:
            self._ingest_cleanup_file()
            self._lock_to_agent_if_provision_done_locked()

    def _start_handoff_watcher(self) -> None:
        def _watch() -> None:
            while True:
                try:
                    self._poll_handoff_state_once()
                except Exception:  # noqa: BLE001, S110
                    pass
                time.sleep(HANDOFF_POLL_INTERVAL_SECONDS)

        threading.Thread(target=_watch, daemon=True).start()

    def is_current_stage_disabled(
        self, client_ip: str = "", stage_cap: str = ""
    ) -> bool:
        mode = self.effective_mode(client_ip=client_ip, stage_cap=stage_cap)
        if mode in ("admin", "cleanup"):
            return not self._admin_roles
        if mode == "judge":
            return not self._judge_set.roles
        return not self._agent_set.roles

    def get_identity_token(
        self, audience: str = "", client_ip: str = "", stage_cap: str = ""
    ) -> str:
        """Return an OIDC ID token for gcloud auth print-identity-token when IDENTITY_ENDPOINT_ENABLED=true."""
        if not self._allow_identity_token:
            raise IdentityTokensDisabledError(
                "Identity token endpoint is disabled (set IDENTITY_ENDPOINT_ENABLED=true to enable)."
            )
        if self.is_current_stage_disabled(client_ip=client_ip, stage_cap=stage_cap):
            raise PermissionError("Metadata server is disabled for this stage.")
        with self._mode_lock:
            if self._runner_email:
                return task_identity.id_token(self._source_creds, audience)
            self._source_creds.refresh(self._request)
            id_token = getattr(self._source_creds, "id_token", None)
            if isinstance(id_token, str) and id_token:
                return id_token
            raise RuntimeError(
                f"ID token unavailable for credential type (audience={audience})"
            )

    def _resolve_principal_email(self, cred_info: dict[str, object]) -> str:
        client_email = cred_info.get("client_email")
        if isinstance(client_email, str) and client_email:
            return client_email

        try:
            resp = self._http.request(
                "GET",
                f"https://oauth2.googleapis.com/tokeninfo?access_token={self._source_creds.token}",
                timeout=5.0,
            )
            if resp.status == 200:
                data = json.loads(resp.data.decode("utf-8"))
                email = data.get("email")
                if isinstance(email, str) and email:
                    return email
        except Exception:  # noqa: BLE001, S110
            pass

        return f"default@{self.project_id}.iam.gserviceaccount.com"

    def _resolve_numeric_project_id(self) -> str:
        env_numeric = os.environ.get("NUMERIC_PROJECT_ID", "").strip()
        if env_numeric.isdigit():
            return env_numeric

        try:
            token_data = self._admin_set.get_token_payload()
            resp = self._http.request(
                "GET",
                f"https://cloudresourcemanager.googleapis.com/v1/projects/{self.project_id}",
                headers={"Authorization": f"Bearer {token_data['access_token']}"},
                timeout=5.0,
            )
            if resp.status == 200:
                data = json.loads(resp.data.decode("utf-8"))
                project_number = str(data.get("projectNumber", "")).strip()
                if project_number.isdigit():
                    return project_number
        except Exception:  # noqa: BLE001, S110
            pass

        return DEFAULT_NUMERIC_PROJECT_ID

    def effective_mode(self, client_ip: str = "", stage_cap: str = "") -> str:
        with self._mode_lock:
            is_cleanup = self._is_cleanup_client(
                client_ip=client_ip, stage_cap=stage_cap
            )
            # Always enforce the irreversible `.provision_done` wipe even when handling a cleanup request.
            self._lock_to_agent_if_provision_done_locked()
            if is_cleanup:
                return "cleanup"
            if self._mode == "auto":
                # Before `.provision_done`, only the `provision` capability (or registered IP fallback) gets admin tokens.
                if not self._is_provision_client(
                    client_ip=client_ip, stage_cap=stage_cap
                ):
                    return "agent"
                return "admin"
            return self._mode

    def lock_judge_mode(self, secret: str) -> bool:
        if not secret:
            return False
        with self._mode_lock:
            # Judge lock/unlock is strictly permitted in the Verifier stack (INITIAL_METADATA_MODE=admin).
            if self._initial_mode != "admin" or self._mode == "agent":
                return False
            if self._judge_unlock_secret is not None:
                return False
            self._judge_unlock_secret = secret
            self._mode = "judge"
            return True

    def unlock_admin_mode(self, secret: str) -> bool:
        if not secret:
            return False
        with self._mode_lock:
            if self._initial_mode != "admin" or self._mode == "agent":
                return False
            if self._judge_unlock_secret is None:
                return False
            if not hmac.compare_digest(self._judge_unlock_secret, secret):
                return False
            self._mode = "admin"
            return True

    def get_token_payload(
        self, client_ip: str = "", stage_cap: str = ""
    ) -> dict[str, object]:
        mode = self.effective_mode(client_ip=client_ip, stage_cap=stage_cap)
        if mode == "cleanup":
            cleanup_set = ScopedCredentialSet(
                self._source_creds, self.project_id, self._admin_roles, self._request
            )
            return cleanup_set.get_token_payload()
        if mode == "admin":
            return self._admin_set.get_token_payload()
        if mode == "judge":
            return self._judge_set.get_token_payload()
        return self._agent_set.get_token_payload()


def load_instance_attributes() -> dict[str, str]:
    """Load dynamic instance attributes produced by the pre-provisioning stage."""
    attrs: dict[str, str] = {}
    if RESOURCES_TXT_FILE.exists():
        try:
            attrs["resources"] = RESOURCES_TXT_FILE.read_text(encoding="utf-8")
        except OSError:
            attrs["resources"] = ""
    else:
        attrs["resources"] = ""

    if AGENT_ENV_FILE.exists():
        try:
            for raw_line in AGENT_ENV_FILE.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export ") :].strip()
                match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
                if match:
                    key, val = match.group(1), match.group(2).strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                        val = val[1:-1]
                    attrs[key] = val
        except OSError:
            pass
    return attrs


class MetadataHandler(BaseHTTPRequestHandler):
    broker: MultiStageTokenBroker

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        if os.environ.get("METADATA_DEBUG"):
            super().log_message(format, *args)

    def _send(
        self,
        status: int,
        body: str | dict[str, object],
        content_type: str = "text/plain; charset=utf-8",
    ) -> None:
        if isinstance(body, dict):
            payload = json.dumps(body).encode("utf-8")
            content_type = "application/json"
        else:
            payload = body.encode("utf-8")

        self.send_response(status)
        self.send_header("Metadata-Flavor", "Google")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        norm = parsed.path.rstrip("/")
        secret = self.headers.get("X-Judge-Lock", "")

        if norm == "/_internal/lock-judge":
            if self.broker.lock_judge_mode(secret):
                self._send(200, {"status": "locked", "mode": "judge"})
            else:
                self._send(403, {"error": "Failed to lock judge mode"})
            return

        if norm == "/_internal/unlock-admin":
            if self.broker.unlock_admin_mode(secret):
                self._send(200, {"status": "unlocked", "mode": "admin"})
            else:
                self._send(403, {"error": "Invalid unlock secret"})
            return

        self._send(404, "Not Found\n")

    def do_GET(self) -> None:
        client_ip = self.client_address[0] if self.client_address else ""
        stage_cap = self.headers.get(STAGE_CAP_HEADER, "").strip()
        if self.broker.is_current_stage_disabled(
            client_ip=client_ip, stage_cap=stage_cap
        ):
            self._send(403, "Metadata server is disabled for this stage\n")
            return

        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        recursive = query.get("recursive", ["false"])[0].lower() == "true"

        if path in ("", "/"):
            self._send(200, "computeMetadata/\n")
            return

        if self.headers.get("Metadata-Flavor") != "Google":
            self._send(403, "Missing Metadata-Flavor: Google header\n")
            return

        norm = path.rstrip("/")
        email = self.broker.principal_email
        project_id = self.broker.project_id
        numeric_id = self.broker.numeric_project_id
        attrs = load_instance_attributes()

        sa_info = {
            "aliases": ["default"],
            "email": email,
            "scopes": [CLOUD_PLATFORM_SCOPE],
        }

        if norm in ("/computeMetadata", "/computeMetadata/v1"):
            self._send(200, "instance/\nproject/\nuniverse/\n")
            return

        # Project metadata endpoints
        if norm == "/computeMetadata/v1/project":
            if recursive:
                self._send(
                    200,
                    {
                        "numericProjectId": int(numeric_id),
                        "projectId": project_id,
                    },
                )
            else:
                self._send(200, "numeric-project-id\nproject-id\n")
            return

        if norm == "/computeMetadata/v1/project/project-id":
            self._send(200, project_id)
            return

        if norm == "/computeMetadata/v1/project/numeric-project-id":
            self._send(200, numeric_id)
            return

        # Universe domain endpoint
        if norm == "/computeMetadata/v1/universe/universe-domain":
            self._send(200, "googleapis.com")
            return

        # Instance root
        if norm == "/computeMetadata/v1/instance":
            if recursive:
                self._send(
                    200,
                    {
                        "attributes": attrs,
                        "hostname": f"instance.c.{project_id}.internal",
                        "id": 1234567890123456789,
                        "serviceAccounts": {"default": sa_info, email: sa_info},
                        "zone": f"projects/{numeric_id}/zones/{self.broker.zone}",
                    },
                )
            else:
                self._send(
                    200,
                    "attributes/\nhostname\nid\nservice-accounts/\nzone\n",
                )
            return

        # Instance attributes endpoints
        if norm == "/computeMetadata/v1/instance/attributes":
            if recursive:
                self._send(200, attrs)
            else:
                listing = "".join(f"{k}\n" for k in sorted(attrs))
                self._send(200, listing)
            return

        if norm.startswith("/computeMetadata/v1/instance/attributes/"):
            attr_key = norm.removeprefix("/computeMetadata/v1/instance/attributes/")
            if attr_key in attrs:
                self._send(200, attrs[attr_key])
            else:
                self._send(404, "Not Found\n")
            return

        # Instance metadata endpoints
        if norm == "/computeMetadata/v1/instance/zone":
            self._send(200, f"projects/{numeric_id}/zones/{self.broker.zone}")
            return

        if norm == "/computeMetadata/v1/instance/id":
            self._send(200, "1234567890123456789")
            return

        if norm == "/computeMetadata/v1/instance/hostname":
            self._send(200, f"instance.c.{project_id}.internal")
            return

        # Service account directory listing
        if norm == "/computeMetadata/v1/instance/service-accounts":
            if recursive:
                self._send(200, {"default": sa_info, email: sa_info})
            else:
                self._send(200, f"default/\n{email}/\n")
            return

        # Service account specific endpoints (both 'default' and the email)
        for account in ("default", email):
            base = f"/computeMetadata/v1/instance/service-accounts/{account}"
            if norm == base:
                if recursive:
                    self._send(200, sa_info)
                else:
                    self._send(200, "aliases\nemail\nidentity\nscopes\ntoken\n")
                return
            if norm == f"{base}/email":
                self._send(200, email)
                return
            if norm == f"{base}/aliases":
                self._send(200, "default")
                return
            if norm == f"{base}/scopes":
                self._send(200, f"{CLOUD_PLATFORM_SCOPE}\n")
                return
            if norm == f"{base}/token":
                try:
                    token_payload = self.broker.get_token_payload(
                        client_ip=client_ip, stage_cap=stage_cap
                    )
                    self._send(200, token_payload)
                except Exception as exc:  # noqa: BLE001
                    self._send(500, f"Failed to mint project-scoped token: {exc}\n")
                return
            if norm == f"{base}/identity":
                try:
                    aud = query.get("audience", [""])[0]
                    id_token = self.broker.get_identity_token(
                        aud, client_ip=client_ip, stage_cap=stage_cap
                    )
                    self._send(200, id_token)
                except IdentityTokensDisabledError as exc:
                    self._send(404, f"{exc}\n")
                except PermissionError as exc:
                    self._send(403, f"{exc}\n")
                except Exception as exc:  # noqa: BLE001
                    self._send(500, f"Failed to mint identity token: {exc}\n")
                return

        self._send(404, "Not Found\n")


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))

    _ensure_public_dns_resolv_conf()
    _start_dns_forwarder()

    adc_json = os.environ.get("GOOGLE_ADC_JSON", "")
    if adc_json.strip():
        _ensure_metadata_ip_alias()
    project_id = (
        os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCLOUD_PROJECT", "")
    ).strip()
    region = os.environ.get("GOOGLE_CLOUD_REGION", "").strip()

    admin_roles = _parse_roles(
        os.environ.get("ADMIN_AVAILABLE_ROLES", ""), DEFAULT_ADMIN_ROLES
    )
    agent_roles = _with_inference_role(
        _parse_roles(
            os.environ.get("AGENT_AVAILABLE_ROLES", "")
            or os.environ.get("AVAILABLE_ROLES", ""),
            DEFAULT_AGENT_ROLES,
        ),
        os.environ.get("AGENT_GEMINI_PLATFORM_INFERENCE", "false").strip().lower()
        in TRUE_VALUES,
    )
    judge_roles = _parse_roles(
        os.environ.get("JUDGE_AVAILABLE_ROLES", ""), DEFAULT_JUDGE_ROLES
    )
    initial_mode = os.environ.get("INITIAL_METADATA_MODE", "auto").strip() or "auto"
    allow_identity_token = (
        os.environ.get("IDENTITY_ENDPOINT_ENABLED")
        or os.environ.get("ALLOW_IDENTITY_TOKENS", "false")
    ).strip().lower() in TRUE_VALUES

    broker = MultiStageTokenBroker(
        adc_json=adc_json,
        project_id=project_id,
        region=region,
        admin_roles=admin_roles,
        agent_roles=agent_roles,
        judge_roles=judge_roles,
        initial_mode=initial_mode,
        allow_identity_token=allow_identity_token,
        runner_setting=os.environ.get("GOOGLE_TASK_RUNNER_SA", ""),
    )
    MetadataHandler.broker = broker

    _ensure_metadata_ip_alias()

    port = int(os.environ.get("PORT", "80"))
    server = ThreadingHTTPServer(("0.0.0.0", port), MetadataHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
