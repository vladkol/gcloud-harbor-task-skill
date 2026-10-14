#!/usr/bin/env python3
"""Builds and pushes the GKE service container image to Artifact Registry without a Docker daemon.

Reads `library/python:3.12-slim` (linux/amd64) from the Artifact Registry remote
repository, appends a layer containing `/app/server.py` (`provision/app.py`), sets
`Entrypoint: ["python3", "-u", "/app/server.py"]`, and pushes the resulting image to
the target private Artifact Registry repository so `kubectl get deployment -o yaml`
never exposes the application source code inline.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import sys
import tarfile
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit


def _http_request(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None = None,
    timeout: float = 120.0,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp_headers, resp.read()
    except urllib.error.HTTPError as e:
        resp_headers = {k.lower(): v for k, v in e.headers.items()} if e.headers else {}
        return e.code, resp_headers, e.read()


def _build_app_layer(app_py_bytes: bytes) -> tuple[bytes, str, str]:
    """Return (compressed_targz_bytes, uncompressed_sha256, compressed_sha256)."""
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w") as tf:
        dir_info = tarfile.TarInfo(name="app")
        dir_info.type = tarfile.DIRTYPE
        dir_info.mode = 0o755
        tf.addfile(dir_info)

        file_info = tarfile.TarInfo(name="app/server.py")
        file_info.size = len(app_py_bytes)
        file_info.mode = 0o755
        tf.addfile(file_info, io.BytesIO(app_py_bytes))

    raw_tar = tar_buf.getvalue()
    uncompressed_sha = f"sha256:{hashlib.sha256(raw_tar).hexdigest()}"

    gz_buf = io.BytesIO()
    with gzip.GzipFile(fileobj=gz_buf, mode="wb", mtime=0) as gz:
        gz.write(raw_tar)
    compressed_bytes = gz_buf.getvalue()
    compressed_sha = f"sha256:{hashlib.sha256(compressed_bytes).hexdigest()}"
    return compressed_bytes, uncompressed_sha, compressed_sha


def main() -> None:
    if len(sys.argv) != 7:
        print(
            "Usage: push_image.py <region> <project_id> <remote_repo> <target_repo> <image_name> <app_py_path>",
            file=sys.stderr,
        )
        sys.exit(1)

    region, project_id, remote_repo, target_repo, image_name, app_py_path = sys.argv[
        1:7
    ]
    token = os.environ.get("GOOGLE_OAUTH_ACCESS_TOKEN", "").strip()
    if not token:
        raise RuntimeError("GOOGLE_OAUTH_ACCESS_TOKEN is required")

    host = f"https://{region}-docker.pkg.dev"
    src_repo_path = f"{project_id}/{remote_repo}/library/python"
    dst_repo_path = f"{project_id}/{target_repo}/{image_name}"

    auth_headers = {"Authorization": f"Bearer {token}"}

    # 1. Fetch manifest list / index for library/python:3.12-slim
    accept_index = (
        "application/vnd.oci.image.index.v1+json, "
        "application/vnd.docker.distribution.manifest.list.v2+json, "
        "application/vnd.oci.image.manifest.v1+json, "
        "application/vnd.docker.distribution.manifest.v2+json"
    )
    status, _, data = _http_request(
        "GET",
        f"{host}/v2/{src_repo_path}/manifests/3.12-slim",
        headers={**auth_headers, "Accept": accept_index},
    )
    if status != 200:
        raise RuntimeError(
            f"Failed to fetch python:3.12-slim manifest index ({status}): {data.decode()}"
        )

    index_doc = json.loads(data.decode("utf-8"))
    if "manifests" in index_doc:
        amd64_entry = next(
            m
            for m in index_doc["manifests"]
            if m.get("platform", {}).get("architecture") == "amd64"
            and m.get("platform", {}).get("os") == "linux"
        )
        manifest_digest = amd64_entry["digest"]
        status, _, data = _http_request(
            "GET",
            f"{host}/v2/{src_repo_path}/manifests/{manifest_digest}",
            headers={**auth_headers, "Accept": accept_index},
        )
        if status != 200:
            raise RuntimeError(
                f"Failed to fetch amd64 manifest ({status}): {data.decode()}"
            )
        manifest = json.loads(data.decode("utf-8"))
    else:
        manifest = index_doc

    manifest_media_type = manifest.get(
        "mediaType", "application/vnd.oci.image.manifest.v1+json"
    )
    config_media_type = manifest["config"]["mediaType"]
    layer_media_type = (
        "application/vnd.oci.image.layer.v1.tar+gzip"
        if "oci" in manifest_media_type
        else "application/vnd.docker.image.rootfs.diff.tar.gzip"
    )

    # 2. Fetch base config JSON
    cfg_digest = manifest["config"]["digest"]
    status, _, cfg_data = _http_request(
        "GET",
        f"{host}/v2/{src_repo_path}/blobs/{cfg_digest}",
        headers=auth_headers,
    )
    if status != 200:
        raise RuntimeError(f"Failed to fetch base config ({status})")
    config_doc = json.loads(cfg_data.decode("utf-8"))

    # 3. Build app layer and update config
    app_bytes = Path(app_py_path).read_bytes()
    layer_bytes, diff_id, layer_digest = _build_app_layer(app_bytes)

    config_doc.setdefault("config", {})
    config_doc["config"]["Entrypoint"] = ["python3", "-u", "/app/server.py"]
    config_doc["config"]["Cmd"] = []
    config_doc["config"]["WorkingDir"] = "/app"
    config_doc.setdefault("rootfs", {}).setdefault("diff_ids", []).append(diff_id)

    new_cfg_bytes = json.dumps(config_doc).encode("utf-8")
    new_cfg_digest = f"sha256:{hashlib.sha256(new_cfg_bytes).hexdigest()}"

    def ensure_blob_in_target(digest: str, blob_bytes: bytes | None = None) -> None:
        st, _, _ = _http_request(
            "HEAD",
            f"{host}/v2/{dst_repo_path}/blobs/{digest}",
            headers=auth_headers,
            timeout=30.0,
        )
        if st == 200:
            return

        if blob_bytes is None:
            st_mount, _, _ = _http_request(
                "POST",
                f"{host}/v2/{dst_repo_path}/blobs/uploads/?mount={digest}&from={src_repo_path}",
                headers=auth_headers,
                body=b"",
                timeout=30.0,
            )
            if st_mount == 201:
                return
            st_get, _, blob_bytes = _http_request(
                "GET",
                f"{host}/v2/{src_repo_path}/blobs/{digest}",
                headers=auth_headers,
                timeout=120.0,
            )
            if st_get != 200:
                raise RuntimeError(f"Failed to download base layer {digest} ({st_get})")

        st_init, init_headers, init_body = _http_request(
            "POST",
            f"{host}/v2/{dst_repo_path}/blobs/uploads/",
            headers=auth_headers,
            body=b"",
            timeout=30.0,
        )
        if st_init not in (202, 200):
            raise RuntimeError(
                f"Failed to initiate blob upload for {digest} ({st_init}): {init_body.decode()}"
            )
        loc = init_headers.get("location", "")
        if loc.startswith("/"):
            loc = f"{host}{loc}"
        elif not loc.startswith("http"):
            parts = urlsplit(host)
            loc = f"{parts.scheme}://{parts.netloc}/{loc.lstrip('/')}"
        sep = "&" if "?" in loc else "?"
        st_put, _, put_body = _http_request(
            "PUT",
            f"{loc}{sep}digest={digest}",
            headers={
                **auth_headers,
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(blob_bytes)),
            },
            body=blob_bytes,
            timeout=120.0,
        )
        if st_put not in (201, 200):
            raise RuntimeError(
                f"Failed to upload blob {digest} ({st_put}): {put_body.decode()}"
            )

    # 4. Ensure all base layers + new app layer + new config blob exist in target_repo
    for layer in manifest["layers"]:
        ensure_blob_in_target(layer["digest"])

    ensure_blob_in_target(layer_digest, layer_bytes)
    ensure_blob_in_target(new_cfg_digest, new_cfg_bytes)

    # 5. Push new manifest
    new_manifest = {
        "schemaVersion": 2,
        "mediaType": manifest_media_type,
        "config": {
            "mediaType": config_media_type,
            "size": len(new_cfg_bytes),
            "digest": new_cfg_digest,
        },
        "layers": [
            *manifest["layers"],
            {
                "mediaType": layer_media_type,
                "size": len(layer_bytes),
                "digest": layer_digest,
            },
        ],
    }
    new_manifest_bytes = json.dumps(new_manifest, indent=2).encode("utf-8")
    st_m, _, m_body = _http_request(
        "PUT",
        f"{host}/v2/{dst_repo_path}/manifests/v1",
        headers={
            **auth_headers,
            "Content-Type": manifest_media_type,
            "Content-Length": str(len(new_manifest_bytes)),
        },
        body=new_manifest_bytes,
        timeout=30.0,
    )
    if st_m not in (201, 200):
        raise RuntimeError(f"Failed to push manifest ({st_m}): {m_body.decode()}")

    print(f"[push_image] Pushed {region}-docker.pkg.dev/{dst_repo_path}:v1")


if __name__ == "__main__":
    main()
