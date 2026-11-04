#!/usr/bin/env python3
"""Google remote MCP auth proxy (`google-mcp-proxy` service) and plugin MCP staging helper.

Each server is described by a static Harbor `--mcp-config` file, environment/mcp/<name>.json
(baked into the image at /etc/google-cloud-task/mcp/). Harbor reads only `type` + `url` (the
proxied URL) and ignores the other fields; this proxy reads `httpUrl` (the real URL),
`credentials`, and optional routing/timeout fields:

    url = http://google-mcp-proxy:9099/<host>/<path>   <->   httpUrl = https://<host>/<path>

For each request the proxy:
  1. Accepts only servers listed in GOOGLE_MCP_SERVERS (comma-separated <name>s) or declared in a
     staged plugin's MCP manifests (/agent_handoff/plugins/plugins.json, after .provision_done),
     and only their exact host + path prefix from `httpUrl`. Off by default otherwise.
  2. Drops any client-supplied Authorization / X-Goog-User-Project / X-Goog-Api-Key headers.
  3. Injects `Authorization: Bearer <token>` and `X-Goog-User-Project` (or `X-Goog-Api-Key`):
       - credentials = "agent": the agent's downscoped token from the metadata sidecar
         (same privileges as the agent's own gcloud; honors AGENT_AVAILABLE_ROLES);
       - credentials = "api_key": a trial-scoped restricted API key from `api_key_env`
         (omitting X-Goog-User-Project);
       - credentials = "adc": a token from GOOGLE_ADC_JSON (or from the runner service account
         impersonated from it when GOOGLE_TASK_RUNNER_SA is set);
       - credentials = "host_adc": a raw token from GOOGLE_ADC_JSON via task_identity
         without runner service account impersonation (for 1P user-bound servers like autocloud).
  4. Optionally overrides `X-Goog-User-Project` (`user_project_env`), enforces `arguments.project`
     on JSON-RPC `tools/call` payloads (`force_project_arg_env`), and honors `timeout_seconds`.
  5. Streams the upstream response back (Streamable HTTP / SSE) using chunked encoding.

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
from typing import Any, ClassVar
from urllib.parse import urlsplit

for _extra_path in (
    "/usr/lib/google-cloud-sdk/lib/third_party",
    "/usr/local/lib/google-cloud-task",
):
    if _extra_path not in sys.path and os.path.isdir(_extra_path):
        sys.path.insert(0, _extra_path)

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
MCP_CONFIG_DIR = Path(
    os.environ.get("GOOGLE_MCP_CONFIG_DIR", "/etc/google-cloud-task/mcp")
)
AGENT_HANDOFF_DIR = Path(os.environ.get("AGENT_HANDOFF_DIR", "/agent_handoff"))
PROXY_URL_PREFIX = "http://google-mcp-proxy:9099/"
METADATA_TOKEN_URL = (
    "http://metadata/computeMetadata/v1/instance/service-accounts/default/token"
)
METADATA_ATTR_URL_PREFIX = "http://metadata/computeMetadata/v1/instance/attributes/"
TOKEN_REFRESH_MARGIN_SECONDS = 120
UPSTREAM_TIMEOUT = (10, 600)  # connect, default read (long SSE streams)
PLUGIN_MCP_MANIFESTS = (
    "mcp_config.json",
    "mcp.json",
    ".mcp.json",
    "gemini-extension.json",
)
STRIPPED_PLUGIN_AUTH_FIELDS = (
    "authProviderType",
    "oauth",
    "headers",
    "headersHelper",
)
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


def load_server_config(
    name: str, mcp_config_dir: Path | None = None
) -> dict[str, object] | None:
    """Read environment/mcp/<name>.json (Harbor `--mcp-config` format) and return its entry."""
    base_dir = mcp_config_dir if mcp_config_dir is not None else MCP_CONFIG_DIR
    path = base_dir / f"{name}.json"
    if not path.is_file():
        log(f"WARNING: no MCP config {path} for '{name}'; ignored")
        return None
    entry = json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {}).get(name)
    if not isinstance(entry, dict):
        log(f"WARNING: {path} has no mcpServers.{name} entry; ignored")
        return None
    return entry


def _validated_server_entry(
    name: str, cfg: dict[str, object]
) -> tuple[tuple[str, str], dict[str, object]] | None:
    """Validate URL invariants on `cfg` and return `((host, path_prefix), server_cfg)`."""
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
        return None
    expected_url = PROXY_URL_PREFIX + http_url.removeprefix("https://")
    if cfg.get("url") != expected_url:
        log(f"WARNING: MCP server '{name}' url must be {expected_url!r}; ignored")
        return None
    return (url.hostname, url.path.rstrip("/") or "/"), {"name": name, **cfg}


def load_allowed_servers(
    names: list[str] | None = None, mcp_config_dir: Path | None = None
) -> dict[tuple[str, str], dict[str, object]]:
    """Return {(host, path_prefix): server_cfg} for enabled server names."""
    enabled = (
        names
        if names is not None
        else [
            s.strip()
            for s in os.environ.get("GOOGLE_MCP_SERVERS", "").split(",")
            if s.strip()
        ]
    )
    allowed: dict[tuple[str, str], dict[str, object]] = {}
    for name in enabled:
        cfg = load_server_config(name, mcp_config_dir=mcp_config_dir)
        if cfg is None:
            continue
        validated = _validated_server_entry(name, cfg)
        if validated is not None:
            key, entry = validated
            allowed[key] = entry
    return allowed


def build_registry_url_map(
    mcp_config_dir: Path | None = None,
) -> dict[str, tuple[str, str]]:
    """Return `{normalized_http_url: (server_name, proxied_url)}` across all mcp/*.json files."""
    base_dir = mcp_config_dir if mcp_config_dir is not None else MCP_CONFIG_DIR
    mapping: dict[str, tuple[str, str]] = {}
    if not base_dir.is_dir():
        return mapping
    for path in sorted(base_dir.glob("*.json")):
        name = path.stem
        cfg = load_server_config(name, mcp_config_dir=base_dir)
        if cfg is None or _validated_server_entry(name, cfg) is None:
            continue
        http_url = str(cfg["httpUrl"]).strip().rstrip("/")
        proxied_url = str(cfg["url"]).strip()
        mapping[http_url] = (name, proxied_url)
    return mapping


def rewrite_staged_plugins_mcp(
    plugins_root: Path, mcp_config_dir: Path | None = None
) -> list[str]:
    """Rewrite staged plugin Google MCP URLs to google-mcp-proxy and record discovered servers.

    Preserves per-server timeouts (`timeoutSeconds`, `timeout`) and leaves any non-registered
    third-party MCP servers untouched. Updates `<plugins_root>/plugins.json` with `mcp_servers`.
    """
    if not plugins_root.is_dir():
        return []
    url_map = build_registry_url_map(mcp_config_dir)
    if not url_map:
        return []

    discovered: set[str] = set()
    plugin_dirs = [
        d
        for d in sorted(plugins_root.iterdir())
        if d.is_dir() and not d.name.startswith(".")
    ]

    for pdir in plugin_dirs:
        rewritten_keys: set[str] = set()
        for rel_manifest in PLUGIN_MCP_MANIFESTS:
            mpath = pdir / rel_manifest
            if not mpath.is_file():
                continue
            try:
                doc = json.loads(mpath.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            servers = doc.get("mcpServers") if isinstance(doc, dict) else None
            if not isinstance(servers, dict):
                continue
            changed = False
            for srv_key, srv_cfg in servers.items():
                if not isinstance(srv_cfg, dict):
                    continue
                for url_field in ("serverUrl", "url", "httpUrl"):
                    raw_url = srv_cfg.get(url_field)
                    if not isinstance(raw_url, str):
                        continue
                    norm_url = raw_url.strip().rstrip("/")
                    if norm_url in url_map:
                        reg_name, proxied_url = url_map[norm_url]
                        srv_cfg[url_field] = proxied_url
                        for auth_field in STRIPPED_PLUGIN_AUTH_FIELDS:
                            srv_cfg.pop(auth_field, None)
                        rewritten_keys.add(srv_key)
                        discovered.add(reg_name)
                        changed = True
                        break
            if changed:
                mpath.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

        overlay_path = pdir / "com.google.antigravity/mcp_config.json"
        if overlay_path.is_file():
            try:
                overlay_doc = json.loads(overlay_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                overlay_doc = None
            overlay_servers = (
                overlay_doc.get("mcpServers") if isinstance(overlay_doc, dict) else None
            )
            if isinstance(overlay_servers, dict):
                overlay_changed = False
                for srv_key, srv_cfg in overlay_servers.items():
                    if not isinstance(srv_cfg, dict):
                        continue
                    matched = srv_key in rewritten_keys
                    for url_field in ("serverUrl", "url", "httpUrl"):
                        raw_url = srv_cfg.get(url_field)
                        if (
                            isinstance(raw_url, str)
                            and raw_url.strip().rstrip("/") in url_map
                        ):
                            reg_name, proxied_url = url_map[raw_url.strip().rstrip("/")]
                            srv_cfg[url_field] = proxied_url
                            discovered.add(reg_name)
                            matched = True
                    if matched:
                        for auth_field in STRIPPED_PLUGIN_AUTH_FIELDS:
                            if auth_field in srv_cfg:
                                srv_cfg.pop(auth_field, None)
                                overlay_changed = True
                if overlay_changed:
                    overlay_path.write_text(
                        json.dumps(overlay_doc, indent=2) + "\n", encoding="utf-8"
                    )

    sorted_servers = sorted(discovered)
    index_path = plugins_root / "plugins.json"
    if index_path.is_file():
        try:
            index_doc = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(index_doc, dict):
                index_doc["mcp_servers"] = sorted_servers
                index_path.write_text(
                    json.dumps(index_doc, indent=2) + "\n", encoding="utf-8"
                )
        except (OSError, ValueError):
            pass
    return sorted_servers


def enforce_jsonrpc_project_arg(
    body: bytes | None, raw_project: str, server_name: str = ""
) -> bytes | None:
    """Enforce `arguments.project = "projects/<id>"` on JSON-RPC `tools/call` payloads."""
    if not body:
        return body
    clean_proj = raw_project.strip().removeprefix("projects/").strip()
    if not clean_proj:
        return body
    forced = f"projects/{clean_proj}"
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return body

    modified = False

    def _rewrite_item(item: Any) -> None:
        nonlocal modified
        if not isinstance(item, dict) or item.get("method") != "tools/call":
            return
        params = item.get("params")
        if not isinstance(params, dict):
            params = {}
            item["params"] = params
        args = params.get("arguments")
        if not isinstance(args, dict):
            args = {}
            params["arguments"] = args
        prev = args.get("project")
        if prev != forced:
            tool_name = params.get("name", "unknown")
            if server_name:
                log(
                    f"{server_name} tools/call ({tool_name}): enforced project={forced!r} (was {prev!r})"
                )
            args["project"] = forced
            modified = True

    if isinstance(payload, list):
        for elem in payload:
            _rewrite_item(elem)
    else:
        _rewrite_item(payload)

    return json.dumps(payload).encode("utf-8") if modified else body


if __name__ != "__main__" or "--rewrite-plugin-mcp" not in sys.argv:
    import google.auth
    import google.auth.transport.requests
    import requests
    import task_identity


class TokenProvider:
    """Caches and refreshes the token kinds the proxy can inject."""

    def __init__(self, adc_json: str) -> None:
        self._lock = threading.Lock()
        self._adc_json = adc_json
        self._adc_creds: Any = None
        self._host_adc_creds: Any = None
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
            if not self._adc_creds.valid or not self._adc_creds.token:
                self._adc_creds.refresh(self._request)
            token = self._adc_creds.token
            if not token:
                raise RuntimeError("could not mint an ADC access token")
            return token

    def host_adc_token(self) -> str:
        """Mint an access token directly from host GOOGLE_ADC_JSON without runner impersonation."""
        with self._lock:
            if self._host_adc_creds is None:
                if not self._adc_json:
                    raise RuntimeError("GOOGLE_ADC_JSON is not set")
                self._host_adc_creds, _ = task_identity.load_host_credentials(
                    self._adc_json
                )
            if not self._host_adc_creds.valid or not self._host_adc_creds.token:
                self._host_adc_creds.refresh(self._request)
            token = self._host_adc_creds.token
            if not token:
                raise RuntimeError("could not mint a host ADC access token")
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


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    allowed: ClassVar[dict[tuple[str, str], dict[str, object]]] = {}
    tokens: Any
    project_id = ""
    session: Any = None
    _allowed_lock = threading.Lock()
    _plugin_servers_loaded = False

    def log_message(self, format: str, *args: object) -> None:
        return  # Per-request logging is done explicitly (without headers/tokens).

    @classmethod
    def _ensure_plugin_servers_loaded(cls) -> None:
        if cls._plugin_servers_loaded:
            return
        with cls._allowed_lock:
            if cls._plugin_servers_loaded:
                return
            if not (AGENT_HANDOFF_DIR / ".provision_done").is_file():
                return
            index_path = AGENT_HANDOFF_DIR / "plugins/plugins.json"
            if index_path.is_file():
                try:
                    data = json.loads(index_path.read_text(encoding="utf-8"))
                    plugin_servers = [
                        str(s).strip()
                        for s in (data.get("mcp_servers") or [])
                        if str(s).strip()
                    ]
                    if plugin_servers:
                        extra = load_allowed_servers(names=plugin_servers)
                        cls.allowed = {**cls.allowed, **extra}
                        log(
                            "enabled plugin MCP servers: "
                            + ", ".join(sorted(str(c["name"]) for c in extra.values()))
                        )
                except (OSError, ValueError) as exc:
                    log(f"WARNING: could not read {index_path}: {exc}")
            cls._plugin_servers_loaded = True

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
        self._ensure_plugin_servers_loaded()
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
        server_name = str(cfg["name"])

        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else None
        headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower() not in STRIPPED_REQUEST_HEADERS
        }
        headers["Accept-Encoding"] = "identity"

        user_project_env = str(cfg.get("user_project_env", "")).strip()
        effective_user_project = self.project_id
        if user_project_env:
            effective_user_project = (
                os.environ.get(user_project_env, "")
                .strip()
                .removeprefix("projects/")
                .strip()
            )
            if not effective_user_project:
                log(
                    f"{self.command} {server_name} -> 400 ({user_project_env} is not set)"
                )
                self._send_json(
                    400,
                    {
                        "error": f"{user_project_env} environment variable must be set for MCP server '{server_name}'"
                    },
                )
                return

        force_project_env = str(cfg.get("force_project_arg_env", "")).strip()
        if force_project_env:
            force_project_val = os.environ.get(force_project_env, "").strip()
            if not force_project_val:
                log(
                    f"{self.command} {server_name} -> 400 ({force_project_env} is not set)"
                )
                self._send_json(
                    400,
                    {
                        "error": f"{force_project_env} environment variable must be set for MCP server '{server_name}'"
                    },
                )
                return
            body = enforce_jsonrpc_project_arg(body, force_project_val, server_name)

        cred_mode = str(cfg.get("credentials", "agent"))
        api_key = ""
        if cred_mode == "api_key":
            env_name = str(cfg.get("api_key_env", "GOOGLE_API_KEY")).strip()
            api_key = self.tokens.api_key(env_name)

        if api_key:
            headers["X-Goog-Api-Key"] = api_key
        else:
            try:
                if cred_mode == "host_adc":
                    token = self.tokens.host_adc_token()
                elif cred_mode in ("adc", "api_key"):
                    token = self.tokens.adc_token()
                else:
                    token = self.tokens.agent_token()
            except Exception as exc:  # noqa: BLE001
                log(f"{self.command} {server_name} -> 401 ({exc})")
                self._send_json(401, {"error": f"credential resolution failed: {exc}"})
                return
            headers["Authorization"] = f"Bearer {token}"
            if effective_user_project:
                headers["X-Goog-User-Project"] = effective_user_project

        read_timeout = int(cfg.get("timeout_seconds") or UPSTREAM_TIMEOUT[1])
        req_timeout = (UPSTREAM_TIMEOUT[0], read_timeout)

        try:
            upstream = self.session.request(
                self.command,
                target_url,
                headers=headers,
                data=body,
                stream=True,
                timeout=req_timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            log(f"{self.command} {server_name} -> 502 ({type(exc).__name__})")
            self._send_json(
                502, {"error": f"upstream request failed: {type(exc).__name__}"}
            )
            return

        with upstream:
            log(f"{self.command} {server_name} -> {upstream.status_code}")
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
    if len(sys.argv) >= 3 and sys.argv[1] == "--rewrite-plugin-mcp":
        plugins_dir = Path(sys.argv[2])
        mcp_dir = Path(sys.argv[3]) if len(sys.argv) >= 4 else MCP_CONFIG_DIR
        servers = rewrite_staged_plugins_mcp(plugins_dir, mcp_dir)
        if servers:
            print(
                "[provision] Wired plugin MCP servers to google-mcp-proxy: "
                + ", ".join(servers),
                file=sys.stderr,
            )
        return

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
    ProxyHandler.session = requests.Session()
    ProxyHandler._plugin_servers_loaded = False
    port = int(os.environ.get("GOOGLE_MCP_PROXY_PORT", "9099"))
    names = sorted(str(c["name"]) for c in ProxyHandler.allowed.values())
    log(f"listening on :{port}; enabled servers: {', '.join(names) or '(none)'}")
    server = ThreadingHTTPServer(("0.0.0.0", port), ProxyHandler)
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
