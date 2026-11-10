"""TDD unit and integration tests for server.py, container entrypoints, Dockerfiles, and Compose."""

from __future__ import annotations

import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from typing import Any

import conftest
import pytest
import server

TEMPLATE_DIR = conftest.TEMPLATE_DIR
ENV_SCRIPTS_DIR = conftest.ENV_SCRIPTS_DIR
VERIFIER_RESOURCES_DIR = conftest.VERIFIER_RESOURCES_DIR


class _StaticCredSet:
    def __init__(self, tok: str) -> None:
        self.roles = ("inRole:roles/viewer",)
        self._tok = tok

    def get_token_payload(self) -> dict[str, object]:
        return {
            "access_token": self._tok,
            "expires_in": 3600,
            "token_type": "Bearer",
        }


def _make_test_broker(
    *,
    initial_mode: str = "auto",
    allow_identity_token: bool = False,
    runner_email: str = "runner@test-proj.iam.gserviceaccount.com",
) -> server.MultiStageTokenBroker:
    broker: Any = object.__new__(server.MultiStageTokenBroker)
    broker._mode_lock = threading.Lock()
    broker._initial_mode = initial_mode
    broker._mode = initial_mode
    broker._allow_identity_token = allow_identity_token
    broker._judge_unlock_secret = None
    broker._admin_roles = ("inRole:roles/editor",)
    broker._cleanup_caps = set()
    broker._source_creds = None
    broker._request = None
    broker._runner_email = runner_email
    broker._admin_set = _StaticCredSet("ya29.admin-stage1")
    broker._agent_set = _StaticCredSet("ya29.agent-stage2")
    broker._judge_set = _StaticCredSet("ya29.judge-stage3")
    broker.principal_email = runner_email or "user@example.com"
    broker.project_id = "test-proj"
    broker.numeric_project_id = "123456789"
    broker.zone = "europe-west4-a"
    return broker


# ---------------------------------------------------------------------------
# 1. Metadata Server (server.py): Capability Auth, Identity 404, Judge Lock, DNS
# ---------------------------------------------------------------------------


def test_metadata_ip_alias_binds_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        server.subprocess, "run", lambda cmd, **kw: calls.append(list(cmd))
    )
    server._ensure_metadata_ip_alias()
    assert calls == [["ip", "addr", "add", "169.254.169.254/32", "dev", "lo"]]


def test_stage_capability_authentication_and_provision_done_wipe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    prov_cap = "a" * 64
    cleanup_cap = "b" * 64
    prov_file = tmp_path / ".provision_ip"
    cleanup_file = tmp_path / ".cleanup_ip"
    done_file = tmp_path / ".provision_done"

    prov_file.write_text(f"cap:{prov_cap}\n", encoding="utf-8")
    cleanup_file.write_text(f"cap:{cleanup_cap}\n", encoding="utf-8")

    monkeypatch.setattr(server, "HANDOFF_DIR", tmp_path)
    monkeypatch.setattr(server, "PROVISION_DONE_FILE", done_file)

    broker = _make_test_broker(initial_mode="auto")

    # Before .provision_done: only exact capabilities get admin/cleanup; unauthenticated gets agent
    assert broker.effective_mode(stage_cap=prov_cap) == "admin"
    assert broker.effective_mode(stage_cap="") == "agent"
    assert broker.effective_mode(stage_cap="c" * 64) == "agent"
    assert broker.effective_mode(stage_cap=cleanup_cap) == "cleanup"

    # Once .provision_done appears, provision capability is permanently revoked and .provision_ip unlinked,
    # while cleanup capability remains valid for shutdown safety-net cleanup.
    done_file.write_text("", encoding="utf-8")
    assert broker.effective_mode(stage_cap=prov_cap) == "agent"
    assert broker.effective_mode(stage_cap="") == "agent"
    assert broker.effective_mode(stage_cap=cleanup_cap) == "cleanup"
    assert not prov_file.exists()
    assert not cleanup_file.exists()


def test_handoff_watcher_unlinks_cleanup_registration_without_http_traffic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    cleanup_cap = "d" * 64
    cleanup_file = tmp_path / ".cleanup_ip"
    cleanup_file.write_text(f"cap:{cleanup_cap}\n", encoding="utf-8")

    monkeypatch.setattr(server, "HANDOFF_DIR", tmp_path)
    monkeypatch.setattr(server, "PROVISION_DONE_FILE", tmp_path / ".provision_done")

    broker = _make_test_broker(initial_mode="auto")
    broker._poll_handoff_state_once()

    assert not cleanup_file.exists(), (
        ".cleanup_ip must be ingested and unlinked proactively even when AGENT_AVAILABLE_ROLES=none"
    )
    assert broker.effective_mode(stage_cap=cleanup_cap) == "cleanup"


def test_metadata_handler_identity_404_judge_lock_and_cleanup_http(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    admin_token_mod = conftest.load_script_module(
        "google_cloud_admin_token", ENV_SCRIPTS_DIR / "google-cloud-admin-token.py"
    )

    prov_cap = "e" * 64
    cleanup_cap = "f" * 64
    (tmp_path / ".provision_ip").write_text(f"cap:{prov_cap}\n", encoding="utf-8")
    (tmp_path / ".cleanup_ip").write_text(f"cap:{cleanup_cap}\n", encoding="utf-8")
    cap_file = tmp_path / "cleanup_cap_local"
    cap_file.write_text(f"{cleanup_cap}\n", encoding="utf-8")

    monkeypatch.setattr(server, "HANDOFF_DIR", tmp_path)
    monkeypatch.setattr(server, "PROVISION_DONE_FILE", tmp_path / ".provision_done")

    broker = _make_test_broker(initial_mode="auto", allow_identity_token=False)
    monkeypatch.setattr(server.MetadataHandler, "broker", broker, raising=False)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.MetadataHandler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        token_url = f"{base}/computeMetadata/v1/instance/service-accounts/default/token"
        id_url = f"{base}/computeMetadata/v1/instance/service-accounts/default/identity?audience=https://svc.run.app"

        # 1. Request without X-Metadata-Stage-Cap gets agent token; with prov_cap gets admin token
        req_no_cap = urllib.request.Request(
            token_url, headers={"Metadata-Flavor": "Google"}
        )
        with urllib.request.urlopen(req_no_cap, timeout=5) as resp:
            assert json.loads(resp.read())["access_token"] == "ya29.agent-stage2"

        req_prov = urllib.request.Request(
            token_url,
            headers={"Metadata-Flavor": "Google", server.STAGE_CAP_HEADER: prov_cap},
        )
        with urllib.request.urlopen(req_prov, timeout=5) as resp:
            assert json.loads(resp.read())["access_token"] == "ya29.admin-stage1"

        # 2. Core AGENTS.md invariant: disabled identity endpoint MUST return 404 (never 403!)
        req_id = urllib.request.Request(id_url, headers={"Metadata-Flavor": "Google"})
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_id, timeout=5)
        assert exc_info.value.code == 404

        # When IDENTITY_ENDPOINT_ENABLED=true, identity endpoint returns 200 OIDC token
        broker._allow_identity_token = True
        monkeypatch.setattr(
            server.task_identity, "id_token", lambda _creds, aud: f"oidc:{aud}"
        )
        with urllib.request.urlopen(req_id, timeout=5) as resp:
            assert resp.status == 200
            assert resp.read().decode("utf-8") == "oidc:https://svc.run.app"

        # 3. google-cloud-admin-token.py sends cleanup capability header and receives cleanup admin token
        monkeypatch.setattr(admin_token_mod, "METADATA_TOKEN_URL", token_url)
        monkeypatch.setattr(admin_token_mod, "CLEANUP_CAP_FILE", str(cap_file))
        monkeypatch.setattr(
            server,
            "ScopedCredentialSet",
            lambda *a, **kw: _StaticCredSet("ya29.cleanup-admin"),
        )
        assert admin_token_mod._fetch_from_sidecar() == "ya29.cleanup-admin"

        # 4. Judge lock/unlock rejected in agent stack (`initial_mode="auto"`), enforced in verifier stack (`"admin"`)
        lock_req = urllib.request.Request(
            f"{base}/_internal/lock-judge",
            method="POST",
            headers={"X-Judge-Lock": "sec-judge-1"},
        )
        with pytest.raises(urllib.error.HTTPError) as lock_err:
            urllib.request.urlopen(lock_req, timeout=5)
        assert lock_err.value.code == 403

        verifier_broker = _make_test_broker(initial_mode="admin")
        server.MetadataHandler.broker = verifier_broker
        with urllib.request.urlopen(lock_req, timeout=5) as resp:
            assert resp.status == 200
        with urllib.request.urlopen(req_no_cap, timeout=5) as resp:
            assert json.loads(resp.read())["access_token"] == "ya29.judge-stage3"

        # Wrong secret cannot unlock admin mode
        bad_unlock = urllib.request.Request(
            f"{base}/_internal/unlock-admin",
            method="POST",
            headers={"X-Judge-Lock": "wrong-secret"},
        )
        with pytest.raises(urllib.error.HTTPError) as unlock_err:
            urllib.request.urlopen(bad_unlock, timeout=5)
        assert unlock_err.value.code == 403

        # Matching secret restores admin mode
        ok_unlock = urllib.request.Request(
            f"{base}/_internal/unlock-admin",
            method="POST",
            headers={"X-Judge-Lock": "sec-judge-1"},
        )
        with urllib.request.urlopen(ok_unlock, timeout=5) as resp:
            assert resp.status == 200
        with urllib.request.urlopen(req_no_cap, timeout=5) as resp:
            assert json.loads(resp.read())["access_token"] == "ya29.admin-stage1"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_load_instance_attributes_parses_resources_and_agent_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    res_file = tmp_path / "resources.txt"
    env_file = tmp_path / "agent_env.sh"
    res_file.write_text("SERVICE_URL=https://svc.run.app\n", encoding="utf-8")
    env_file.write_text(
        "# comment\nexport GOOGLE_CLOUD_PROJECT='proj-1'\nDEVELOPERKNOWLEDGE_API_KEY=\"dk-123\"\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(server, "RESOURCES_TXT_FILE", res_file)
    monkeypatch.setattr(server, "AGENT_ENV_FILE", env_file)

    attrs = server.load_instance_attributes()
    assert attrs == {
        "resources": "SERVICE_URL=https://svc.run.app\n",
        "GOOGLE_CLOUD_PROJECT": "proj-1",
        "DEVELOPERKNOWLEDGE_API_KEY": "dk-123",
    }


def _bind_dual_udp_tcp_ephemeral() -> tuple[socket.socket, socket.socket, int]:
    for _ in range(25):
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind(("127.0.0.1", 0))
        port = udp.getsockname()[1]
        tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            tcp.bind(("127.0.0.1", port))
            tcp.listen(5)
            return udp, tcp, port
        except OSError:
            tcp.close()
            udp.close()
    raise RuntimeError("Could not allocate matching ephemeral UDP+TCP port")


def test_dns_forwarder_udp_and_tcp(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream_udp, upstream_tcp, up_port = _bind_dual_udp_tcp_ephemeral()

    def serve_udp() -> None:
        try:
            data, addr = upstream_udp.recvfrom(4096)
            upstream_udp.sendto(b"UDP_OK:" + data, addr)
        except OSError:
            pass

    def serve_tcp() -> None:
        try:
            conn, _ = upstream_tcp.accept()
            with conn:
                data = conn.recv(4096)
                conn.sendall(b"TCP_OK:" + data)
        except OSError:
            pass

    threading.Thread(target=serve_udp, daemon=True).start()
    threading.Thread(target=serve_tcp, daemon=True).start()

    monkeypatch.setattr(server, "DNS_UPSTREAMS", (("127.0.0.1", up_port),))
    try:
        probe_u, probe_t, fwd_port = _bind_dual_udp_tcp_ephemeral()
        probe_t.close()
        probe_u.close()
        server._start_dns_forwarder(bind_host="127.0.0.1", port=fwd_port)

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as cli_udp:
            cli_udp.settimeout(3.0)
            cli_udp.sendto(b"query1", ("127.0.0.1", fwd_port))
            resp, _ = cli_udp.recvfrom(4096)
            assert resp == b"UDP_OK:query1"

        with socket.create_connection(("127.0.0.1", fwd_port), timeout=3.0) as cli_tcp:
            cli_tcp.settimeout(3.0)
            cli_tcp.sendall(b"query2")
            assert cli_tcp.recv(4096) == b"TCP_OK:query2"
    finally:
        upstream_udp.close()
        upstream_tcp.close()


# ---------------------------------------------------------------------------
# 2. Metadata Route Setup, Entrypoints, Verifier & Dockerfiles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "script_rel",
    [
        "environment/scripts/setup-google-cloud-metadata-route.sh",
        "environment/scripts/google-cloud-provision-entrypoint.sh",
        "environment/scripts/google-cloud-main-entrypoint.sh",
        "environment/scripts/google-cloud-cleanup-entrypoint.sh",
        "tests/resources/test.sh",
        "tests/resources/Dockerfile",
    ],
)
def test_non_metadata_entrypoints_block_direct_host_metadata(script_rel: str) -> None:
    content = (TEMPLATE_DIR / script_rel).read_text(encoding="utf-8")
    assert "ip route replace unreachable 169.254.169.254/32" in content
    assert "ip route del 169.254.169.254/32" not in content
    assert "ip route replace 169.254.169.254/32 via" not in content


def _extract_verifier_dockerfile_route_script() -> str:
    dockerfile = (VERIFIER_RESOURCES_DIR / "Dockerfile").read_text(encoding="utf-8")
    m = re.search(
        r"RUN (printf '%s\\n' \\\n(?:    '.*' \\\n)+)    > /usr/local/bin/setup-google-cloud-metadata-route\.sh",
        dockerfile,
    )
    assert m is not None, (
        "Could not locate setup-google-cloud-metadata-route.sh in verifier Dockerfile"
    )
    proc = subprocess.run(
        ["/bin/sh", "-c", m.group(1)],
        capture_output=True,
        text=True,
        check=True,
    )
    syntax = subprocess.run(
        ["bash", "-n"],
        input=proc.stdout,
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr
    return proc.stdout


def _run_metadata_route_harness(
    tmp_path: pathlib.Path,
    *,
    variant: str = "environment",
    dns_responses: list[str],
    curl_outcomes: list[tuple[int, str]],
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str, str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    hosts_file = tmp_path / "hosts"
    hosts_file.write_text("127.0.0.1 localhost\n", encoding="utf-8")
    resolv_file = tmp_path / "resolv.conf"
    resolv_file.write_text("nameserver 127.0.0.11\n", encoding="utf-8")

    (state_dir / "dns_queue.json").write_text(
        json.dumps(dns_responses), encoding="utf-8"
    )
    (state_dir / "curl_queue.json").write_text(
        json.dumps(curl_outcomes), encoding="utf-8"
    )

    for name, body in {
        "ip": "#!/usr/bin/env bash\nexit 0\n",
        "python3": "#!/usr/bin/env bash\nexit 0\n",
        "getent": f"""#!/usr/bin/env bash
hosts_file="{hosts_file}"
host="${{2:-}}"
if grep -qE "^[0-9.]+[[:space:]]+${{host}}(\\$|[[:space:]])" "${{hosts_file}}" 2>/dev/null; then
  ip_val="$(awk -v h="${{host}}" '$2 == h {{print $1; exit}}' "${{hosts_file}}")"
  printf '%s STREAM %s\\n' "${{ip_val}}" "${{host}}"
  exit 0
fi
if [ "${{host}}" != "metadata" ]; then
  exit 2
fi
{sys.executable} - "{state_dir / "dns_queue.json"}" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
q = json.loads(p.read_text())
val = q.pop(0) if len(q) > 1 else (q[0] if q else "")
p.write_text(json.dumps(q))
if val:
    print(f"{{val}} STREAM metadata")
    sys.exit(0)
sys.exit(2)
PY
""",
        "curl": f"""#!/usr/bin/env bash
{sys.executable} - "{state_dir / "curl_queue.json"}" "$@" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
q = json.loads(p.read_text())
rc, out = q.pop(0) if len(q) > 1 else (q[0] if q else [7, ""])
p.write_text(json.dumps(q))
if out:
    sys.stdout.write(out)
sys.exit(int(rc))
PY
""",
    }.items():
        shim = bin_dir / name
        shim.write_text(body, encoding="utf-8")
        shim.chmod(0o755)

    if variant == "environment":
        script_path = ENV_SCRIPTS_DIR / "setup-google-cloud-metadata-route.sh"
    elif variant == "verifier":
        script_path = tmp_path / "verifier-setup-route.sh"
        script_path.write_text(
            _extract_verifier_dockerfile_route_script(), encoding="utf-8"
        )
        script_path.chmod(0o755)
    else:
        raise ValueError(f"Unknown variant: {variant}")

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "GOOGLE_CLOUD_PROJECT": "proj-test",
        "METADATA_HOSTS_FILE": str(hosts_file),
        "METADATA_RESOLV_CONF": str(resolv_file),
        "METADATA_STAGE_CAP_FILE": str(tmp_path / "no-cap"),
        "METADATA_POLL_SLEEP_SECONDS": "0",
        **(extra_env or {}),
    }
    proc = subprocess.run(
        ["bash", str(script_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return (
        proc.returncode,
        proc.stdout,
        proc.stderr,
        hosts_file.read_text(encoding="utf-8"),
    )


@pytest.mark.parametrize("variant", ["environment", "verifier"])
def test_metadata_route_fails_fast_when_sidecar_crashes_after_initial_dns(
    tmp_path: pathlib.Path, variant: str
) -> None:
    rc, _, stderr, hosts_text = _run_metadata_route_harness(
        tmp_path,
        variant=variant,
        dns_responses=["172.18.0.2", "172.18.0.2", ""],
        curl_outcomes=[(7, "")],
        extra_env={"METADATA_MISSING_DNS_MAX": "4"},
    )
    assert rc == 1
    assert "DNS resolution for 'metadata' failed" in stderr
    assert "172.18.0.2 metadata" not in hosts_text


@pytest.mark.parametrize("variant", ["environment", "verifier"])
def test_metadata_route_fails_fast_on_dead_bridge_ip_timeouts(
    tmp_path: pathlib.Path, variant: str
) -> None:
    rc, _, stderr, _ = _run_metadata_route_harness(
        tmp_path,
        variant=variant,
        dns_responses=["172.18.0.2"],
        curl_outcomes=[(28, "")],
        extra_env={"METADATA_DEAD_IP_MAX_TIMEOUTS": "3"},
    )
    assert rc == 1
    assert "not reachable" in stderr or "timed out" in stderr


@pytest.mark.parametrize("variant", ["environment", "verifier"])
def test_metadata_route_succeeds_after_bootstrap_connrefused_and_caches_hosts(
    tmp_path: pathlib.Path, variant: str
) -> None:
    rc, _, stderr, hosts_text = _run_metadata_route_harness(
        tmp_path,
        variant=variant,
        dns_responses=["172.18.0.2"],
        curl_outcomes=[
            (7, ""),
            (7, ""),
            (7, ""),
            (0, "proj-test"),
            (0, "proj-test"),
            (0, "123456"),
        ],
        extra_env={"METADATA_DEAD_IP_MAX_TIMEOUTS": "3"},
    )
    assert rc == 0, stderr
    assert "172.18.0.2 metadata" in hosts_text


def _run_provision_api_key_harness(
    tmp_path: pathlib.Path,
    *,
    bash_call: str,
    create_outcomes: list[tuple[int, dict[str, Any] | str, str]],
    list_outcomes: list[str] | None = None,
    get_key_outcomes: list[tuple[int, str]] | None = None,
) -> dict[str, Any]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    handoff_dir = tmp_path / "handoff"
    handoff_dir.mkdir()
    agent_handoff_dir = tmp_path / "agent_handoff"
    agent_handoff_dir.mkdir()

    (state_dir / "create.json").write_text(
        json.dumps(create_outcomes), encoding="utf-8"
    )
    (state_dir / "list.json").write_text(
        json.dumps(list_outcomes or []), encoding="utf-8"
    )
    (state_dir / "get_key.json").write_text(
        json.dumps(get_key_outcomes or []), encoding="utf-8"
    )
    (state_dir / "calls.json").write_text("[]", encoding="utf-8")

    gcloud_shim = bin_dir / "gcloud"
    gcloud_shim.write_text(
        f"""#!/usr/bin/env bash
{sys.executable} - "{state_dir}" "$@" <<'PY'
import json, pathlib, sys

state = pathlib.Path(sys.argv[1])
args = sys.argv[2:]
calls_path = state / "calls.json"
calls = json.loads(calls_path.read_text())
calls.append(args)
calls_path.write_text(json.dumps(calls))

if args[:2] == ["services", "enable"]:
    sys.exit(0)
if args[:3] == ["services", "api-keys", "create"]:
    q_path = state / "create.json"
    q = json.loads(q_path.read_text())
    rc, out, err = q.pop(0) if q else [1, "", "exhausted"]
    q_path.write_text(json.dumps(q))
    if err:
        sys.stderr.write(err + "\\n")
    if out:
        sys.stdout.write(out if isinstance(out, str) else json.dumps(out))
    sys.exit(int(rc))
if args[:3] == ["services", "api-keys", "list"]:
    q_path = state / "list.json"
    q = json.loads(q_path.read_text())
    val = q.pop(0) if q else ""
    q_path.write_text(json.dumps(q))
    if val:
        sys.stdout.write(val + "\\n")
    sys.exit(0)
if args[:3] == ["services", "api-keys", "get-key-string"]:
    q_path = state / "get_key.json"
    q = json.loads(q_path.read_text())
    rc, val = q.pop(0) if q else [0, ""]
    q_path.write_text(json.dumps(q))
    if val:
        sys.stdout.write(val + "\\n")
    sys.exit(int(rc))
sys.exit(0)
PY
""",
        encoding="utf-8",
    )
    gcloud_shim.chmod(0o755)

    prov_script = ENV_SCRIPTS_DIR / "google-cloud-provision-entrypoint.sh"
    agent_env = handoff_dir / "agent_env.sh"
    agent_env.write_text("", encoding="utf-8")
    prov_log = handoff_dir / "provision.log"
    prov_log.write_text("", encoding="utf-8")
    api_keys_file = handoff_dir / "api_keys.txt"

    runner = f"""
set -uo pipefail
export HANDOFF_DIR="{handoff_dir}"
export AGENT_HANDOFF_DIR="{agent_handoff_dir}"
export AGENT_ENV_FILE="{agent_env}"
export LOG="{prov_log}"
export PROJECT_ID="proj-cold-apikey"
export RESOURCE_SUFFIX="a1b2c3d4"
export PROVISION_API_CREATE_ATTEMPTS=4
export PROVISION_API_RETRY_DELAY_SEC=0
export PROVISION_FUNCTIONS_ONLY=1
source "{prov_script}"
{bash_call}
"""
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
    }
    proc = subprocess.run(
        ["bash", "-c", runner],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return {
        "rc": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "agent_env": agent_env.read_text(encoding="utf-8"),
        "provision_log": prov_log.read_text(encoding="utf-8"),
        "api_keys": (
            api_keys_file.read_text(encoding="utf-8")
            if api_keys_file.exists()
            else None
        ),
        "calls": json.loads((state_dir / "calls.json").read_text(encoding="utf-8")),
    }


def test_provision_restricted_api_key_retries_cold_activation_and_hides_secret(
    tmp_path: pathlib.Path,
) -> None:
    secret_key = "AIzaSy_SUPER_SECRET_DK_TRIAL_KEY_999"
    key_res = "projects/12345/locations/global/keys/dk-key-001"
    res = _run_provision_api_key_harness(
        tmp_path,
        bash_call='provision_restricted_api_key "google-developer-knowledge" "DEVELOPERKNOWLEDGE_API_KEY" "apikeys.googleapis.com developerknowledge.googleapis.com"',
        create_outcomes=[
            (
                1,
                "",
                "ERROR: PERMISSION_DENIED: API Keys API has not been used in project before or it is disabled",
            ),
            (1, "", "ERROR: UNAVAILABLE: Service activation propagating"),
            (
                0,
                {
                    "name": "operations/akmf.1",
                    "response": {"name": key_res, "keyString": secret_key},
                },
                f"Created key [{secret_key}]",
            ),
        ],
        list_outcomes=["", ""],
    )
    assert res["rc"] == 0, res["stderr"]
    assert secret_key in res["agent_env"]
    assert res["api_keys"] == f"{key_res}\n"
    assert secret_key not in res["provision_log"]
    assert secret_key not in res["stdout"]
    assert secret_key not in res["stderr"]
    create_calls = [
        c for c in res["calls"] if c[:3] == ["services", "api-keys", "create"]
    ]
    assert len(create_calls) == 3


def test_provision_restricted_api_key_reuses_landed_key_without_duplicate_create(
    tmp_path: pathlib.Path,
) -> None:
    secret_key = "AIzaSy_LANDED_SECRET_KEY_777"
    key_res = "projects/12345/locations/global/keys/dk-key-landed"
    res = _run_provision_api_key_harness(
        tmp_path,
        bash_call='provision_restricted_api_key "google-developer-knowledge" "DEVELOPERKNOWLEDGE_API_KEY" "apikeys.googleapis.com developerknowledge.googleapis.com"',
        create_outcomes=[(1, "", "ERROR: DEADLINE_EXCEEDED polling operation")],
        list_outcomes=[key_res],
        get_key_outcomes=[(0, secret_key)],
    )
    assert res["rc"] == 0
    assert secret_key in res["agent_env"]
    assert res["api_keys"] == f"{key_res}\n"
    assert secret_key not in res["provision_log"]
    create_calls = [
        c for c in res["calls"] if c[:3] == ["services", "api-keys", "create"]
    ]
    assert len(create_calls) == 1


def test_provision_gemini_api_key_auto_retries_cold_activation_without_deletion_tracking(
    tmp_path: pathlib.Path,
) -> None:
    secret_key = "AIzaSy_GEMINI_PERSISTENT_AUTO_KEY_555"
    key_res = "projects/12345/locations/global/keys/gemini-auto-001"
    res = _run_provision_api_key_harness(
        tmp_path,
        bash_call="provision_gemini_api_key_auto",
        create_outcomes=[
            (1, "", "ERROR: API Keys API activation propagating"),
            (
                0,
                {
                    "name": "operations/akmf.2",
                    "response": {"name": key_res, "keyString": secret_key},
                },
                f"Result: {secret_key}",
            ),
        ],
        list_outcomes=["", "", ""],
    )
    assert res["rc"] == 0, res["stderr"]
    assert secret_key in res["agent_env"]
    assert res["api_keys"] is None
    assert secret_key not in res["provision_log"]
    assert secret_key not in res["stdout"]
    assert secret_key not in res["stderr"]
    create_calls = [
        c for c in res["calls"] if c[:3] == ["services", "api-keys", "create"]
    ]
    assert len(create_calls) == 2


def test_cleanup_skips_early_abort_and_admin_token_fallback_does_not_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cleanup_sh = (ENV_SCRIPTS_DIR / "google-cloud-cleanup-entrypoint.sh").read_text(
        encoding="utf-8"
    )
    assert "/handoff/provision_env.sh" in cleanup_sh
    assert "if [ ! -f /handoff/.provision_done ]" not in cleanup_sh

    admin_mod = conftest.load_script_module(
        "admin_token_mod", ENV_SCRIPTS_DIR / "google-cloud-admin-token.py"
    )

    observed_wait: list[bool] = []

    def spy_trial_credentials(
        adc_json: str,
        project_id: str,
        runner_setting: str,
        bootstrap: bool = False,
        wait: bool = True,
    ):
        del adc_json, project_id, runner_setting, bootstrap
        observed_wait.append(wait)
        raise RuntimeError("runner SA does not exist")

    monkeypatch.setattr(
        admin_mod, "_fetch_from_sidecar", lambda: (_ for _ in ()).throw(OSError("down"))
    )
    monkeypatch.setattr(
        admin_mod.task_identity, "trial_credentials", spy_trial_credentials
    )
    monkeypatch.setenv("GOOGLE_ADC_JSON", '{"type":"authorized_user"}')
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "benchhub-pool-prod-c9482a96")
    monkeypatch.setenv("GOOGLE_TASK_RUNNER_SA", "auto")

    with pytest.raises(RuntimeError, match="runner SA does not exist"):
        admin_mod.main()
    assert observed_wait == [False]


def test_verifier_test_sh_and_dockerfiles_invariants() -> None:
    test_sh = VERIFIER_RESOURCES_DIR / "test.sh"
    proc = subprocess.run(
        ["bash", "-n", str(test_sh)], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr
    text = test_sh.read_text(encoding="utf-8")
    assert '\nMETA_IP=""\n' in text
    assert "if bash /tests/verify.sh 2>&1; then" in text
    assert "gemini-2.5-flash" not in text
    assert 'target_loc != "global"' not in text
    assert "JUDGE_MODEL:-gemini-4-argon" in text
    meta_df = (TEMPLATE_DIR / "environment/metadata/Dockerfile").read_text(
        encoding="utf-8"
    )
    env_df = (TEMPLATE_DIR / "environment/Dockerfile").read_text(encoding="utf-8")
    ver_df = (VERIFIER_RESOURCES_DIR / "Dockerfile").read_text(encoding="utf-8")

    assert "python3" in meta_df and "bundledpythonunix" not in meta_df
    for name, content in (
        ("environment/metadata/Dockerfile", meta_df),
        ("environment/Dockerfile", env_df),
        ("tests/resources/Dockerfile", ver_df),
    ):
        assert "ghcr.io/astral-sh/uv:" in content, (
            f"{name} should copy uv from official image"
        )


def test_server_main_writes_redacted_metadata_error_log_and_clears_stale_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    err_log = tmp_path / "metadata_error.log"
    err_log.write_text("stale previous crash\n", encoding="utf-8")
    leaked_tok = "ya29.c.SECRET_BOOTSTRAP_TOKEN_555"

    monkeypatch.setattr(server, "HANDOFF_DIR", tmp_path)
    monkeypatch.setattr(server.signal, "signal", lambda *_a, **_kw: None)
    monkeypatch.setattr(server, "_ensure_public_dns_resolv_conf", lambda: None)
    monkeypatch.setattr(server, "_start_dns_forwarder", lambda **_kw: None)
    monkeypatch.setattr(
        server,
        "MultiStageTokenBroker",
        lambda **_kw: (_ for _ in ()).throw(
            RuntimeError(f"IAM bootstrap failed with Bearer {leaked_tok}")
        ),
    )

    with pytest.raises(RuntimeError, match="IAM bootstrap failed"):
        server.main()

    logged = err_log.read_text(encoding="utf-8")
    assert "stale previous crash" not in logged
    assert leaked_tok not in logged
    assert "RuntimeError: IAM bootstrap failed with Bearer ya29.[REDACTED]" in logged


def test_metadata_route_fails_immediately_when_metadata_error_log_present(
    tmp_path: pathlib.Path,
) -> None:
    err_log = tmp_path / "metadata_error.log"
    err_log.write_text(
        "RuntimeError: host ADC refresh returned no access token\n",
        encoding="utf-8",
    )
    rc, _, stderr, _ = _run_metadata_route_harness(
        tmp_path,
        variant="environment",
        dns_responses=["172.18.0.2"],
        curl_outcomes=[(7, "")],
        extra_env={"METADATA_ERROR_LOG": str(err_log)},
    )
    assert rc == 1
    assert "metadata sidecar failed during startup" in stderr
    assert "host ADC refresh returned no access token" in stderr


@pytest.mark.parametrize(
    ("env_overrides", "expected_inference", "expected_exported"),
    [
        ({}, "false", {}),
        (
            {
                "GOOGLE_GENAI_USE_ENTERPRISE": "true",
                "GOOGLE_GENAI_USE_VERTEXAI": "false",
                "AGY_ADC_AUTH": "false",
            },
            "true",
            {"AGY_ADC_AUTH": "true", "GOOGLE_GENAI_USE_ENTERPRISE": "true"},
        ),
        (
            {
                "GOOGLE_GENAI_USE_ENTERPRISE": "false",
                "GOOGLE_GENAI_USE_VERTEXAI": "true",
                "AGY_ADC_AUTH": "true",
            },
            "false",
            {},
        ),
        (
            {
                "GOOGLE_GENAI_USE_VERTEXAI": "true",
                "AGY_ADC_AUTH": "false",
            },
            "true",
            {
                "AGY_ADC_AUTH": "true",
                "GOOGLE_GENAI_USE_ENTERPRISE": "true",
                "GOOGLE_GENAI_USE_VERTEXAI": "true",
            },
        ),
        (
            {
                "GOOGLE_GENAI_USE_VERTEXAI": "false",
                "AGY_ADC_AUTH": "true",
            },
            "false",
            {},
        ),
        (
            {"AGY_ADC_AUTH": "true"},
            "true",
            {"AGY_ADC_AUTH": "true", "GOOGLE_GENAI_USE_ENTERPRISE": "true"},
        ),
        (
            {"AGY_ADC_AUTH": "false"},
            "false",
            {},
        ),
    ],
)
def test_compose_and_provision_inference_auth_precedence(
    tmp_path: pathlib.Path,
    env_overrides: dict[str, str],
    expected_inference: str,
    expected_exported: dict[str, str],
) -> None:
    compose_text = (TEMPLATE_DIR / "environment/docker-compose.yaml").read_text(
        encoding="utf-8"
    )
    expr_lines = [
        line.strip().removeprefix("- AGENT_GEMINI_PLATFORM_INFERENCE=")
        for line in compose_text.splitlines()
        if "AGENT_GEMINI_PLATFORM_INFERENCE=" in line
    ]
    assert len(expr_lines) == 2
    assert expr_lines[0] == expr_lines[1]
    assert "GOOGLE_GENAI_USE_VERTEXAI=${GOOGLE_GENAI_USE_VERTEXAI:-}" in compose_text

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "AGENT_GEMINI_PLATFORM_INFERENCE",
            "GOOGLE_GENAI_USE_ENTERPRISE",
            "GOOGLE_GENAI_USE_VERTEXAI",
            "AGY_ADC_AUTH",
        }
    }
    clean_env.update(env_overrides)

    compose_eval = subprocess.run(
        ["bash", "-u", "-c", f'printf "%s" "{expr_lines[0]}"'],
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert compose_eval.stdout == expected_inference

    prov_script = ENV_SCRIPTS_DIR / "google-cloud-provision-entrypoint.sh"
    agent_env_file = tmp_path / "agent_env.sh"
    agent_env_file.write_text("", encoding="utf-8")
    prov_cmd = (
        f'export PROVISION_FUNCTIONS_ONLY=1 AGENT_ENV_FILE="{agent_env_file}"; '
        f'source "{prov_script}"; export_agent_inference_auth_env'
    )
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", prov_cmd],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    inspect_cmd = (
        f'source "{agent_env_file}" && "{sys.executable}" -c '
        "'import json, os; print(json.dumps({k: v for k, v in os.environ.items() "
        'if k.startswith(("AGY_", "GOOGLE_GENAI_"))}))\''
    )
    inspect_proc = subprocess.run(
        ["env", "-i", "bash", "-c", inspect_cmd],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(inspect_proc.stdout.strip()) == expected_exported
