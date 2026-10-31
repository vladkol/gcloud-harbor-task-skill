#!/usr/bin/env python3
"""Google remote MCP auth proxy (`google-mcp-proxy` service).

Each server is described by a static Harbor `--mcp-config` file, environment/mcp/<name>.json
(baked into the image at /etc/google-cloud-task/mcp/). Harbor reads only `type` + `url` (the
proxied URL) and ignores the other fields; this proxy reads `httpUrl` (the real URL),
`credentials`, and the path:

    url = http://google-mcp-proxy:9099/<host>/<path>   <->   httpUrl = https://<host>/<path>

For each request the proxy:
  1. Accepts only servers listed in GOOGLE_MCP_SERVERS (comma-separated <name>s), and only
     their exact host + path prefix from `httpUrl`.
  2. Drops any client-supplied Authorization / X-Goog-User-Project headers.
  3. Injects `Authorization: Bearer <token>` and `X-Goog-User-Project: $GOOGLE_CLOUD_PROJECT`:
       - credentials = "agent": the agent's downscoped token from the metadata sidecar
         (same privileges as the agent's own gcloud; honors AGENT_AVAILABLE_ROLES);
       - credentials = "adc": a token from GOOGLE_ADC_JSON (or from the runner service account
         impersonated from it when GOOGLE_TASK_RUNNER_SA is set). Used only for servers that
         expose no project resources (Developer Knowledge rejects downscoped tokens).
  4. Streams the upstream response back (Streamable HTTP / SSE) using chunked encoding.

Credentials never reach the agent. Uses the google-auth / requests copies bundled with the
Cloud SDK (PYTHONPATH=/usr/lib/google-cloud-sdk/lib/third_party:/usr/local/lib/google-cloud-task).
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import google.auth
import google.auth.transport.requests
import requests
import task_identity

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
MCP_CONFIG_DIR = Path(
    os.environ.get("GOOGLE_MCP_CONFIG_DIR", "/etc/google-cloud-task/mcp")
)
PROXY_URL_PREFIX = "http://google-mcp-proxy:9099/"
METADATA_TOKEN_URL = (
    "http://metadata/computeMetadata/v1/instance/service-accounts/default/token"
)
METADATA_ATTR_URL_PREFIX = "http://metadata/computeMetadata/v1/instance/attributes/"
TOKEN_REFRESH_MARGIN_SECONDS = 120
UPSTREAM_TIMEOUT = (10, 600)  # connect, read (long SSE streams)
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "content-encoding",
    "accept-encoding",
}
STRIPPED_REQUEST_HEADERS = HOP_BY_HOP | {
    "authorization",
    "x-goog-user-project",
    "x-goog-api-key",
}


def log(message: str) -> None:
    print(f"[google-mcp-proxy] {message}", file=sys.stderr, flush=True)


class TokenProvider:
    """Caches and refreshes the two token kinds the proxy can inject."""

    def __init__(self, adc_json: str) -> None:
        self._lock = threading.Lock()
        self._adc_json = adc_json
        self._adc_creds: google.auth.credentials.Credentials | None = None
        self._agent_token: str | None = None
        self._agent_expiry = 0.0
        self._api_keys: dict[str, str] = {}
        self._request = google.auth.transport.requests.Request()

    def api_key(self, env_name: str) -> str:
        env_val = os.environ.get(env_name, "").strip()
        if env_val:
            return env_val
        with self._lock:
            cached = self._api_keys.get(env_name, "")
            if cached:
                return cached
            try:
                resp = requests.get(
                    f"{METADATA_ATTR_URL_PREFIX}{env_name}",
                    headers={"Metadata-Flavor": "Google"},
                    timeout=5,
                )
                if resp.status_code == 200:
                    val = resp.text.strip()
                    if val:
                        self._api_keys[env_name] = val
                        return val
            except requests.RequestException:
                pass
            return ""

    def adc_token(self) -> str:
        with self._lock:
            if self._adc_creds is None:
                if not self._adc_json:
                    raise RuntimeError("GOOGLE_ADC_JSON is not set")
                # The host ADC, or the runner service account impersonated from it.
                self._adc_creds, _, _ = task_identity.trial_credentials(
                    self._adc_json,
                    os.environ.get("GOOGLE_CLOUD_PROJECT", ""),
                    os.environ.get("GOOGLE_TASK_RUNNER_SA", ""),
                )
            if not self._adc_creds.valid:
                self._adc_creds.refresh(self._request)
            token = self._adc_creds.token
            if not token:
                raise RuntimeError("could not mint an ADC access token")
            return token

    def agent_token(self) -> str:
        with self._lock:
            if self._agent_token and time.time() < self._agent_expiry:
                return self._agent_token
            resp = requests.get(
                METADATA_TOKEN_URL, headers={"Metadata-Flavor": "Google"}, timeout=10
            )
            if resp.status_code != 200:
                raise RuntimeError(
                    f"metadata sidecar refused the agent token (HTTP {resp.status_code})"
                )
            payload = resp.json()
            self._agent_token = payload["access_token"]
            self._agent_expiry = time.time() + max(
                0, int(payload.get("expires_in", 0)) - TOKEN_REFRESH_MARGIN_SECONDS
            )
            return self._agent_token


def load_server_config(name: str) -> dict[str, object] | None:
    """Read environment/mcp/<name>.json (Harbor `--mcp-config` format) and return its entry."""
    path = MCP_CONFIG_DIR / f"{name}.json"
    if not path.is_file():
        log(f"WARNING: no MCP config {path} for '{name}'; ignored")
        return None
    entry = json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {}).get(name)
    if not isinstance(entry, dict):
        log(f"WARNING: {path} has no mcpServers.{name} entry; ignored")
        return None
    return entry


def load_allowed_servers() -> dict[tuple[str, str], dict[str, object]]:
    """Return {(host, path_prefix): server_cfg} for servers enabled via GOOGLE_MCP_SERVERS."""
    enabled = [
        s.strip()
        for s in os.environ.get("GOOGLE_MCP_SERVERS", "").split(",")
        if s.strip()
    ]
    allowed: dict[tuple[str, str], dict[str, object]] = {}
    for name in enabled:
        cfg = load_server_config(name)
        if cfg is None:
            continue
        http_url = str(cfg.get("httpUrl", ""))
        url = urlsplit(http_url)
        if (
            url.scheme != "https"
            or not url.hostname
            or not url.hostname.endswith(".googleapis.com")
        ):
            log(
                f"WARNING: MCP server '{name}' httpUrl is not https://*.googleapis.com; ignored"
            )
            continue
        # The agent-facing `url` must be exactly the proxied form of `httpUrl`.
        expected_url = PROXY_URL_PREFIX + http_url.removeprefix("https://")
        if cfg.get("url") != expected_url:
            log(f"WARNING: MCP server '{name}' url must be {expected_url!r}; ignored")
            continue
        allowed[(url.hostname, url.path.rstrip("/") or "/")] = {"name": name, **cfg}
    return allowed


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    allowed: dict[tuple[str, str], dict[str, object]] = {}
    tokens: TokenProvider
    project_id = ""
    session = requests.Session()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return  # Per-request logging is done explicitly (without headers/tokens).

    def _send_json(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _resolve(self) -> tuple[str, dict[str, object]] | None:
        raw = self.path.lstrip("/")
        host, _, rest = raw.partition("/")
        path_qs = "/" + rest
        path = path_qs.split("?", 1)[0].rstrip("/") or "/"
        for (allowed_host, prefix), cfg in self.allowed.items():
            if host == allowed_host and (
                path == prefix or path.startswith(prefix + "/")
            ):
                return f"https://{host}{path_qs}", cfg
        return None

    def _proxy(self) -> None:
        if self.path in ("/", "/health", "/healthz"):
            self._send_json(
                200,
                {
                    "status": "ok",
                    "servers": sorted(str(c["name"]) for c in self.allowed.values()),
                },
            )
            return

        resolved = self._resolve()
        if resolved is None:
            log(
                f"{self.command} {self.path.split('?', 1)[0]} -> 403 (not an enabled MCP server)"
            )
            self._send_json(
                403,
                {"error": "MCP server not enabled for this task (GOOGLE_MCP_SERVERS)"},
            )
            return
        target_url, cfg = resolved

        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else None
        headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower() not in STRIPPED_REQUEST_HEADERS
        }
        headers["Accept-Encoding"] = "identity"

        cred_mode = str(cfg.get("credentials", "agent"))
        api_key = ""
        if cred_mode == "api_key":
            env_name = str(cfg.get("api_key_env", "GOOGLE_API_KEY")).strip()
            api_key = self.tokens.api_key(env_name)

        if api_key:
            headers["X-Goog-Api-Key"] = api_key
        else:
            try:
                token = (
                    self.tokens.adc_token()
                    if cred_mode in ("adc", "api_key")
                    else self.tokens.agent_token()
                )
            except Exception as exc:  # noqa: BLE001
                log(f"{self.command} {cfg['name']} -> 401 ({exc})")
                self._send_json(401, {"error": f"credential resolution failed: {exc}"})
                return
            headers["Authorization"] = f"Bearer {token}"
            if self.project_id:
                headers["X-Goog-User-Project"] = self.project_id

        try:
            upstream = self.session.request(
                self.command,
                target_url,
                headers=headers,
                data=body,
                stream=True,
                timeout=UPSTREAM_TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            log(f"{self.command} {cfg['name']} -> 502 ({type(exc).__name__})")
            self._send_json(
                502, {"error": f"upstream request failed: {type(exc).__name__}"}
            )
            return

        with upstream:
            log(f"{self.command} {cfg['name']} -> {upstream.status_code}")
            self.send_response(upstream.status_code)
            for key, value in upstream.headers.items():
                if key.lower() not in HOP_BY_HOP:
                    self.send_header(key, value)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                for chunk in upstream.iter_content(chunk_size=None):
                    if chunk:
                        self.wfile.write(
                            f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n"
                        )
                        self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass  # Client went away (e.g. closed an SSE stream).

    do_GET = _proxy
    do_POST = _proxy
    do_DELETE = _proxy
    do_PUT = _proxy
    do_PATCH = _proxy

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


def main() -> None:
    try:
        meta_ip = socket.gethostbyname("metadata")
        hosts_path = Path("/etc/hosts")
        hosts_text = (
            hosts_path.read_text(encoding="utf-8") if hosts_path.exists() else ""
        )
        if meta_ip and f"{meta_ip} metadata" not in hosts_text:
            hosts_path.write_text(
                f"{hosts_text.rstrip()}\n{meta_ip} metadata\n", encoding="utf-8"
            )
    except OSError:
        pass
    try:
        Path("/etc/resolv.conf").write_text(
            "nameserver 8.8.8.8\nnameserver 8.8.4.4\nnameserver 127.0.0.11\noptions ndots:0\n",
            encoding="utf-8",
        )
    except OSError:
        pass
    try:
        subprocess.run(
            ["ip", "route", "replace", "unreachable", "169.254.169.254/32"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        pass
    ProxyHandler.allowed = load_allowed_servers()
    ProxyHandler.tokens = TokenProvider(os.environ.get("GOOGLE_ADC_JSON", ""))
    ProxyHandler.project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    port = int(os.environ.get("GOOGLE_MCP_PROXY_PORT", "9099"))
    names = sorted(str(c["name"]) for c in ProxyHandler.allowed.values())
    log(f"listening on :{port}; enabled servers: {', '.join(names) or '(none)'}")
    server = ThreadingHTTPServer(("0.0.0.0", port), ProxyHandler)
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
