#!/usr/bin/env python3
"""Emulate the GCE metadata server and mint stage-scoped OAuth2 access tokens."""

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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import google.auth
import task_identity
import urllib3
from google.auth import downscoped
from google.auth.transport.urllib3 import Request

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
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
GEMINI_PLATFORM_INFERENCE_ROLE = "inRole:roles/aiplatform.rapidevalServiceAgent"
TRUE_VALUES = ("true", "1", "yes", "on")
DEFAULT_NUMERIC_PROJECT_ID = "100000000000"
REFRESH_MARGIN_SECONDS = 120
HANDOFF_DIR = Path(os.environ.get("HANDOFF_DIR", "/handoff"))
PROVISION_DONE_FILE = HANDOFF_DIR / ".provision_done"
RESOURCES_TXT_FILE = HANDOFF_DIR / "resources.txt"
AGENT_ENV_FILE = HANDOFF_DIR / "agent_env.sh"
DNS_UPSTREAMS: tuple[tuple[str, int], ...] = (("8.8.8.8", 53), ("8.8.4.4", 53))


def _parse_roles(raw: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """Parse a comma-separated role list, returning an empty tuple when disabled."""
    cleaned = raw.strip()
    if cleaned.lower() in ("none", "disabled", "false", "off"):
        return ()
    parsed = tuple(r.strip() for r in cleaned.split(",") if r.strip())
    return parsed if parsed else default


def _with_inference_role(roles: tuple[str, ...], enabled: bool) -> tuple[str, ...]:
    """Append GEMINI_PLATFORM_INFERENCE_ROLE (`aiplatform.endpoints.predict` only) when enabled."""
    if not enabled or not roles or GEMINI_PLATFORM_INFERENCE_ROLE in roles:
        return roles
    return (*roles, GEMINI_PLATFORM_INFERENCE_ROLE)


def _ensure_public_dns_resolv_conf() -> None:
    """Configure /etc/resolv.conf with public DNS so binding 169.254.169.254/32 never breaks DNS on GCE."""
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
    """Signal that the identity endpoint is disabled (mapped to HTTP 404 so gcloud does not crash on 403)."""


class ScopedCredentialSet:
    """Mint and cache project-scoped Credential Access Boundary tokens for a role tuple."""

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
        """Return a fresh OAuth2 access token payload, refreshing when within REFRESH_MARGIN_SECONDS."""
        if self._creds is None:
            raise PermissionError("Metadata server is disabled for this stage.")
        with self._lock:
            now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
            expiry = self._creds.expiry
            needs_refresh = (
                not self._creds.token
                or expiry is None
                or (expiry - now).total_seconds() < REFRESH_MARGIN_SECONDS
            )
            if needs_refresh:
                self._creds.refresh(self._request)
                now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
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
    """Broker project-scoped tokens across pre-provisioning, agent, and verifier stages.

    In the agent stack (`initial_mode="auto"`), serve `admin_roles` only to the `provision`
    container IP until `/handoff/.provision_done` appears, then permanently lock to
    `agent_roles` and wipe admin/judge credentials from memory. In the verifier stack
    (`initial_mode="admin"`), support one-time cryptographic transitions (`lock_judge_mode` /
    `unlock_admin_mode`) so Stage 3.2 receives read-only `judge_roles`.
    """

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
        self._initial_mode = initial_mode
        self._mode = initial_mode
        self._allow_identity_token = allow_identity_token
        self._judge_unlock_secret: str | None = None
        self._admin_roles = admin_roles
        self._cleanup_ips: set[str] = set()

        self._http = urllib3.PoolManager()
        self._request = Request(self._http)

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

    @staticmethod
    def _is_provision_client(client_ip: str) -> bool:
        """Check whether client_ip belongs to the pre-provisioning container (/handoff/.provision_ip)."""
        if not client_ip or client_ip == "127.0.0.1":
            return True
        prov_ip_file = HANDOFF_DIR / ".provision_ip"
        if prov_ip_file.exists():
            try:
                prov_ips = {
                    line.strip()
                    for line in prov_ip_file.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                }
                if prov_ips:
                    return client_ip in prov_ips
            except OSError:
                pass
        return False

    def _is_cleanup_client(self, client_ip: str) -> bool:
        """Check whether client_ip belongs to the cleanup container (/handoff/.cleanup_ip)."""
        if not client_ip or client_ip == "127.0.0.1":
            return False
        cleanup_ip_file = HANDOFF_DIR / ".cleanup_ip"
        if cleanup_ip_file.exists():
            try:
                ips = {
                    line.strip()
                    for line in cleanup_ip_file.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                }
                if ips:
                    self._cleanup_ips.update(ips)
                    cleanup_ip_file.unlink(missing_ok=True)
            except OSError:
                pass
        return client_ip in self._cleanup_ips

    def is_current_stage_disabled(self, client_ip: str = "") -> bool:
        """Return True when the active stage for client_ip has an empty role set."""
        mode = self.effective_mode(client_ip=client_ip)
        if mode in ("admin", "cleanup"):
            return not self._admin_roles
        if mode == "judge":
            return not self._judge_set.roles
        return not self._agent_set.roles

    def get_identity_token(self, audience: str = "", client_ip: str = "") -> str:
        """Mint an OIDC ID token when IDENTITY_ENDPOINT_ENABLED=true, or raise IdentityTokensDisabledError."""
        if not self._allow_identity_token:
            raise IdentityTokensDisabledError(
                "Identity token endpoint is disabled (set IDENTITY_ENDPOINT_ENABLED=true to enable)."
            )
        if self.is_current_stage_disabled(client_ip=client_ip):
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
        """Resolve the active principal email from credential metadata or the OAuth2 tokeninfo endpoint."""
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
        except Exception:
            pass

        return f"default@{self.project_id}.iam.gserviceaccount.com"

    def _resolve_numeric_project_id(self) -> str:
        """Resolve the numeric project ID from NUMERIC_PROJECT_ID or Cloud Resource Manager."""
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
        except Exception:
            pass

        return DEFAULT_NUMERIC_PROJECT_ID

    def effective_mode(self, client_ip: str = "") -> str:
        """Determine the active credential stage ('admin', 'agent', 'judge', or 'cleanup') for client_ip."""
        with self._mode_lock:
            if self._is_cleanup_client(client_ip):
                return "cleanup"
            if self._mode == "auto":
                if PROVISION_DONE_FILE.exists():
                    self._mode = "agent"
                    self._admin_set = ScopedCredentialSet(
                        self._source_creds, self.project_id, (), self._request
                    )
                    self._judge_set = ScopedCredentialSet(
                        self._source_creds, self.project_id, (), self._request
                    )
                    try:
                        (HANDOFF_DIR / ".provision_ip").unlink(missing_ok=True)
                    except OSError:
                        pass
                    return "agent"
                if not self._is_provision_client(client_ip):
                    return "agent"
                return "admin"
            return self._mode

    def lock_judge_mode(self, secret: str) -> bool:
        """Lock the verifier metadata server (`initial_mode="admin"`) to read-only judge mode."""
        if not secret:
            return False
        with self._mode_lock:
            if self._initial_mode != "admin" or self._mode == "agent":
                return False
            if self._judge_unlock_secret is not None:
                return False
            self._judge_unlock_secret = secret
            self._mode = "judge"
            return True

    def unlock_admin_mode(self, secret: str) -> bool:
        """Restore admin mode in the verifier stack when presented with the matching secret."""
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

    def get_token_payload(self, client_ip: str = "") -> dict[str, object]:
        """Return the OAuth2 token payload for client_ip's effective stage."""
        mode = self.effective_mode(client_ip=client_ip)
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
    """Load dynamic GCE instance attributes from /handoff/resources.txt and /handoff/agent_env.sh."""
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
    """Serve GCE metadata endpoints and internal judge lock/unlock routes."""

    broker: MultiStageTokenBroker

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        if os.environ.get("METADATA_DEBUG"):
            super().log_message(format, *args)

    def _send(
        self,
        status: int,
        body: str | dict,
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
        """Handle `/_internal/lock-judge` and `/_internal/unlock-admin` stage transitions."""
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
        """Serve `/computeMetadata/v1/...` project, instance, attribute, and token endpoints."""
        # Defensive: typeshed says client_address is always a non-empty tuple, but keep the guard.
        client_ip = (
            self.client_address[0]
            if self.client_address  # ty: ignore[redundant-condition]
            else ""
        )
        if self.broker.is_current_stage_disabled(client_ip=client_ip):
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

        if norm == "/computeMetadata/v1/universe/universe-domain":
            self._send(200, "googleapis.com")
            return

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

        if norm == "/computeMetadata/v1/instance/zone":
            self._send(200, f"projects/{numeric_id}/zones/{self.broker.zone}")
            return

        if norm == "/computeMetadata/v1/instance/id":
            self._send(200, "1234567890123456789")
            return

        if norm == "/computeMetadata/v1/instance/hostname":
            self._send(200, f"instance.c.{project_id}.internal")
            return

        if norm == "/computeMetadata/v1/instance/service-accounts":
            if recursive:
                self._send(200, {"default": sa_info, email: sa_info})
            else:
                self._send(200, f"default/\n{email}/\n")
            return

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
                    token_payload = self.broker.get_token_payload(client_ip=client_ip)
                    self._send(200, token_payload)
                except Exception as exc:
                    self._send(500, f"Failed to mint project-scoped token: {exc}\n")
                return
            if norm == f"{base}/identity":
                try:
                    aud = query.get("audience", [""])[0]
                    id_token = self.broker.get_identity_token(aud, client_ip=client_ip)
                    self._send(200, id_token)
                except IdentityTokensDisabledError as exc:
                    self._send(404, f"{exc}\n")
                except PermissionError as exc:
                    self._send(403, f"{exc}\n")
                except Exception as exc:
                    self._send(500, f"Failed to mint identity token: {exc}\n")
                return

        self._send(404, "Not Found\n")


def main() -> None:
    """Initialize DNS, stage credentials, and the HTTP metadata server, logging startup errors to /handoff/metadata_error.log."""
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))

    error_log = HANDOFF_DIR / "metadata_error.log"
    try:
        error_log.unlink(missing_ok=True)
    except OSError:
        pass

    try:
        _ensure_public_dns_resolv_conf()
        _start_dns_forwarder()

        adc_json = os.environ.get("GOOGLE_ADC_JSON", "")
        project_id = (
            os.environ.get("GOOGLE_CLOUD_PROJECT")
            or os.environ.get("GCLOUD_PROJECT", "")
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
    except Exception as exc:
        try:
            HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
            msg = re.sub(
                r"ya29\.[A-Za-z0-9._-]+",
                "ya29.[REDACTED]",
                f"{type(exc).__name__}: {exc}\n",
            )
            error_log.write_text(msg, encoding="utf-8")
        except OSError:
            pass
        raise
    server.serve_forever()


if __name__ == "__main__":
    main()
