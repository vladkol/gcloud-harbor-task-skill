import hashlib
import json
import os
from pathlib import Path
from wsgiref.simple_server import make_server

SECRET_PATH = Path("/etc/secrets/api_key")

MAGIC_NUMBERS = {"production": "42", "dev": "dev"}


def resolve_magic_number(env_name: str) -> str:
    try:
        return MAGIC_NUMBERS[env_name]
    except KeyError:
        raise RuntimeError(
            f"Invalid APP_ENV={env_name!r}: Allowed values: {list(MAGIC_NUMBERS.keys())}"
        )


def app(environ: dict[str, str], start_response: object) -> list[bytes]:
    path = environ.get("PATH_INFO", "").rstrip("/")
    if path not in ("", "/health"):
        body = b'{"error": "not_found"}\n'
        start_response(  # type: ignore[operator]
            "404 Not Found",
            [
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(body))),
            ],
        )
        return [body]

    secret_val = SECRET_PATH.read_text(encoding="utf-8").strip()
    if not secret_val:
        raise RuntimeError(f"Secret file {SECRET_PATH} is empty")

    magic_number = resolve_magic_number(os.environ.get("APP_ENV", ""))

    digest_prefix = hashlib.sha256(secret_val.encode("utf-8")).hexdigest()[:12]
    payload = {
        "status": "healthy",
        "service": os.environ.get("K_SERVICE", "unknown"),
        "revision": os.environ.get("K_REVISION", "unknown"),
        "env_number": magic_number,
        "secret_loaded": True,
        "secret_sha256_prefix": digest_prefix,
    }
    body = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    start_response(  # type: ignore[operator]
        "200 OK",
        [
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
        ],
    )
    return [body]


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    with make_server("0.0.0.0", port, app) as httpd:
        httpd.serve_forever()
