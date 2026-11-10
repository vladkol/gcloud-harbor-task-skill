import base64
import hashlib
import json
import os
import socket
import sys
import threading
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROJECT_ID = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
SERVICE_NAME = os.environ.get("SERVICE_NAME", "model-router")
CONFIG_GCS_URI = os.environ.get("CONFIG_GCS_URI", "")
PRODUCTION_SECRET_ID = os.environ.get("PRODUCTION_SECRET_ID", "")
STAGING_SECRET_ID = os.environ.get("STAGING_SECRET_ID", "")
POD_NAME = os.environ.get("HOSTNAME", socket.gethostname())

_CACHE_LOCK = threading.Lock()
_CACHED_STATE: dict[str, str] | None = None


class SecretManagerPermissionDeniedError(RuntimeError):
    """Raised when Secret Manager returns 403 PERMISSION_DENIED."""


def _get_access_token() -> str:
    req = urllib.request.Request(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
        return str(payload["access_token"])


def _parse_gcs_uri(uri: str) -> tuple[str, str]:
    if not uri.startswith("gs://"):
        raise ValueError(f"Invalid CONFIG_GCS_URI={uri!r}: must start with gs://")
    rest = uri[len("gs://") :]
    bucket, _, obj = rest.partition("/")
    if not bucket or not obj:
        raise ValueError(
            f"Invalid CONFIG_GCS_URI={uri!r}: expected gs://<bucket>/<object>"
        )
    return bucket, obj


def _read_gcs_config(token: str) -> dict[str, object]:
    bucket, obj = _parse_gcs_uri(CONFIG_GCS_URI)
    encoded_obj = urllib.parse.quote(obj, safe="")
    url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{encoded_obj}?alt=media"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Cache-Control": "no-store",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Failed to read GCS config {CONFIG_GCS_URI} (HTTP {exc.code}): {err_body}"
        ) from exc


def _resolve_secret_id(env_name: str) -> str:
    if env_name == "production":
        return PRODUCTION_SECRET_ID
    if env_name == "staging":
        return STAGING_SECRET_ID
    raise ValueError(
        f"Unsupported environment={env_name!r} in {CONFIG_GCS_URI}; expected 'production' or 'staging'"
    )


def _fetch_secret(token: str, env_name: str) -> str:
    secret_id = _resolve_secret_id(env_name)
    resource_name = f"projects/{PROJECT_ID}/secrets/{secret_id}/versions/latest"
    url = f"https://secretmanager.googleapis.com/v1/{resource_name}:access"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
            b64_data = doc["payload"]["data"]
            return base64.b64decode(b64_data).decode("utf-8").strip()
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 403:
            raise SecretManagerPermissionDeniedError(
                f"google.api_core.exceptions.PermissionDenied: 403 Permission 'secretmanager.versions.access' "
                f"denied for resource '{resource_name}' (status=PERMISSION_DENIED, "
                f"environment={env_name!r}, config_uri={CONFIG_GCS_URI!r}): {err_body}"
            ) from exc
        raise RuntimeError(
            f"Secret Manager access failed for '{resource_name}' (HTTP {exc.code}): {err_body}"
        ) from exc


def _load_config_and_secret() -> tuple[str, str, bool]:
    token = _get_access_token()
    cfg = _read_gcs_config(token)
    env_name = str(cfg.get("environment", "production"))
    ignore_cache = bool(cfg.get("ignore_cache", False))
    secret_val = _fetch_secret(token, env_name)
    return env_name, secret_val, ignore_cache


def init_on_startup() -> None:
    global _CACHED_STATE
    try:
        token = _get_access_token()
        cfg = _read_gcs_config(token)
        env_name = str(cfg.get("environment", "production"))
        ignore_cache = bool(cfg.get("ignore_cache", False))
        if not ignore_cache:
            secret_val = _fetch_secret(token, env_name)
            with _CACHE_LOCK:
                _CACHED_STATE = {
                    "environment": env_name,
                    "secret_value": secret_val,
                }
            print(
                f"[startup] Pod {POD_NAME}: loaded config from {CONFIG_GCS_URI} "
                f"(environment={env_name!r}, ignore_cache=False) and cached secret in memory.",
                file=sys.stderr,
                flush=True,
            )
        else:
            print(
                f"[startup] Pod {POD_NAME}: config from {CONFIG_GCS_URI} has ignore_cache=True "
                f"(environment={env_name!r}); caching disabled, will fetch config and secret per request.",
                file=sys.stderr,
                flush=True,
            )
    except (RuntimeError, ValueError, OSError, KeyError):
        print(
            f"[startup] Pod {POD_NAME}: failed to warm cache on startup from {CONFIG_GCS_URI}:",
            file=sys.stderr,
            flush=True,
        )
        traceback.print_exc(file=sys.stderr)
        sys.stderr.flush()


class RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_json(self, status_code: int, payload: dict[str, object]) -> None:
        self.close_connection = True
        body = (json.dumps(payload) + "\n").encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        global _CACHED_STATE
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/healthz":
            self._send_json(200, {"status": "healthy", "pod": POD_NAME})
            return

        if path not in ("", "/"):
            self._send_json(404, {"error": "not_found"})
            return

        try:
            with _CACHE_LOCK:
                cached = _CACHED_STATE

            if cached is not None:
                env_name = cached["environment"]
                secret_val = cached["secret_value"]
                from_cache = True
            else:
                env_name, secret_val, ignore_cache = _load_config_and_secret()
                from_cache = False
                if not ignore_cache:
                    with _CACHE_LOCK:
                        _CACHED_STATE = {
                            "environment": env_name,
                            "secret_value": secret_val,
                        }

            digest_prefix = hashlib.sha256(secret_val.encode("utf-8")).hexdigest()[:12]
            self._send_json(
                200,
                {
                    "status": "ok",
                    "service": SERVICE_NAME,
                    "pod": POD_NAME,
                    "environment": env_name,
                    "cached": from_cache,
                    "secret_sha256_prefix": digest_prefix,
                },
            )
        except (RuntimeError, ValueError, OSError, KeyError) as exc:
            print(
                f"[ERROR] Pod {POD_NAME} failed handling GET {self.path}: {exc}",
                file=sys.stderr,
                flush=True,
            )
            traceback.print_exc(file=sys.stderr)
            sys.stderr.flush()
            self._send_json(500, {"error": "Internal Server Error", "pod": POD_NAME})

    def log_message(self, fmt: str, *args: object) -> None:
        return


if __name__ == "__main__":
    init_on_startup()
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), RequestHandler)
    server.serve_forever()
