"""TDD test suite for google-cloud-mcp-proxy.py and plugin MCP config staging."""

from __future__ import annotations

import json
import pathlib
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from typing import Any, Self

import conftest
import pytest

PROXY_SCRIPT = conftest.ENV_SCRIPTS_DIR / "google-cloud-mcp-proxy.py"
MCP_DIR = conftest.MCP_DIR


class _FakeUpstreamResponse:
    def __init__(
        self,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        body: bytes = b'{"jsonrpc":"2.0","id":1,"result":{}}',
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {"Content-Type": "application/json"}
        self._body = body

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def iter_content(self, chunk_size: int | None = None):
        del chunk_size
        yield self._body


@pytest.fixture(scope="module")
def proxy_mod() -> Any:
    return conftest.load_script_module("google_cloud_mcp_proxy", PROXY_SCRIPT)


# ---------------------------------------------------------------------------
# 1. MCP Registry Invariants (including autocloud.json)
# ---------------------------------------------------------------------------


def test_mcp_registry_files_satisfy_invariants() -> None:
    files = sorted(MCP_DIR.glob("*.json"))
    names = {f.stem for f in files}
    assert "autocloud" in names, (
        "autocloud.json must exist in template/environment/mcp/"
    )
    assert "google-developer-knowledge" in names

    for path in files:
        name = path.stem
        data = json.loads(path.read_text(encoding="utf-8"))
        servers = data.get("mcpServers", {})
        assert list(servers.keys()) == [name], f"{path.name} key must match filename"
        cfg = servers[name]
        http_url = cfg["httpUrl"]
        assert http_url.startswith("https://")
        host = http_url.removeprefix("https://").split("/", 1)[0]
        assert host.endswith(".googleapis.com")
        expected_proxy_url = "http://google-mcp-proxy:9099/" + http_url.removeprefix(
            "https://"
        )
        assert cfg["url"] == expected_proxy_url


def test_autocloud_mcp_config_fields() -> None:
    cfg = json.loads((MCP_DIR / "autocloud.json").read_text(encoding="utf-8"))[
        "mcpServers"
    ]["autocloud"]
    assert cfg["httpUrl"] == "https://geminicloudassist.googleapis.com/mcp/autocloud"
    assert cfg["credentials"] == "host_adc"
    assert cfg["user_project_env"] == "OPERATOR_AGENT_PROJECT"
    assert cfg["force_project_arg_env"] == "OPERATOR_AGENT_PROJECT"
    assert cfg["timeout_seconds"] == 1200
    assert cfg["required_apis"] == []


# ---------------------------------------------------------------------------
# 2. TokenProvider: host_adc vs trial runner adc
# ---------------------------------------------------------------------------


class _FakeCreds:
    def __init__(self, token: str, valid: bool = False) -> None:
        self._minted_token = token
        self.token: str | None = token if valid else None
        self.valid = valid
        self.refresh_calls = 0

    def refresh(self, request: Any) -> None:
        del request
        self.refresh_calls += 1
        self.token = self._minted_token
        self.valid = True


def test_token_provider_separates_host_adc_from_impersonated_runner(
    proxy_mod: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner_creds = _FakeCreds("runner-sa-token")
    host_creds = _FakeCreds("vladkol-user-token")

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "qwiklabs-asl-01-fe2b1677ced5")
    monkeypatch.setenv("GOOGLE_TASK_RUNNER_SA", "auto")
    monkeypatch.setattr(
        proxy_mod.task_identity,
        "trial_credentials",
        lambda adc, proj, sa: (
            runner_creds,
            {},
            f"harbor-task-runner@{proj}.iam.gserviceaccount.com",
        ),
    )
    monkeypatch.setattr(
        proxy_mod.task_identity,
        "load_host_credentials",
        lambda adc: (host_creds, {"type": "authorized_user"}),
    )

    provider = proxy_mod.TokenProvider('{"type":"authorized_user"}')
    assert provider.adc_token() == "runner-sa-token"
    assert provider.host_adc_token() == "vladkol-user-token"
    assert runner_creds.refresh_calls == 1
    assert host_creds.refresh_calls == 1


# ---------------------------------------------------------------------------
# 3. JSON-RPC tools/call `project` parameter enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env_project", "incoming_payload", "expected_payload"),
    [
        # Rewrites sandbox project to autocloud-1p-management while preserving userQuery
        (
            "autocloud-1p-management",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "ask_cloud_operator",
                    "arguments": {
                        "project": "projects/qwiklabs-asl-01-fe2b1677ced5",
                        "userQuery": "What APIs does project qwiklabs-asl-01-fe2b1677ced5 have enabled?",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "ask_cloud_operator",
                    "arguments": {
                        "project": "projects/autocloud-1p-management",
                        "userQuery": "What APIs does project qwiklabs-asl-01-fe2b1677ced5 have enabled?",
                    },
                },
            },
        ),
        # Injects project when omitted and normalizes already-prefixed env value
        (
            "projects/autocloud-1p-management",
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "fetch_operator_session",
                    "arguments": {"sessionId": "ctx-123"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "fetch_operator_session",
                    "arguments": {
                        "project": "projects/autocloud-1p-management",
                        "sessionId": "ctx-123",
                    },
                },
            },
        ),
        # Leaves non-tools/call methods untouched
        (
            "autocloud-1p-management",
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        ),
        # Rewrites tools/call items inside JSON-RPC batches
        (
            "autocloud-1p-management",
            [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "search_operator_sessions",
                        "arguments": {"project": "wrong-proj"},
                    },
                },
            ],
            [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "search_operator_sessions",
                        "arguments": {"project": "projects/autocloud-1p-management"},
                    },
                },
            ],
        ),
    ],
)
def test_enforce_jsonrpc_project_arg(
    proxy_mod: Any, env_project: str, incoming_payload: Any, expected_payload: Any
) -> None:
    raw = json.dumps(incoming_payload).encode("utf-8")
    rewritten = proxy_mod.enforce_jsonrpc_project_arg(raw, env_project, "autocloud")
    assert json.loads(rewritten.decode("utf-8")) == expected_payload


# ---------------------------------------------------------------------------
# 4. Plugin MCP Config Rewriting Across All 5 Plugin Manifests
# ---------------------------------------------------------------------------


def test_rewrite_staged_plugins_mcp_preserves_timeouts_and_untouched_servers(
    proxy_mod: Any, tmp_path: pathlib.Path
) -> None:
    plugins_root = tmp_path / "plugins"
    pdir = plugins_root / "google-cloud-developer"
    (pdir / "com.google.antigravity").mkdir(parents=True)

    (plugins_root / "plugins.json").write_text(
        json.dumps(
            {
                "marketplace": "harbor-local",
                "plugins": [{"name": "google-cloud-developer", "version": "1.2.0"}],
            }
        ),
        encoding="utf-8",
    )

    (pdir / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "developer-knowledge": {
                        "serverUrl": "https://developerknowledge.googleapis.com/mcp",
                        "authProviderType": "google_credentials",
                    },
                    "autocloud": {
                        "serverUrl": "https://geminicloudassist.googleapis.com/mcp/autocloud",
                        "authProviderType": "google_credentials",
                        "timeoutSeconds": 1200,
                    },
                    "third-party": {
                        "serverUrl": "https://example.com/mcp",
                        "headers": {"X-Custom": "keep-me"},
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    (pdir / "com.google.antigravity/mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "developer-knowledge": {"authProviderType": "google_credentials"},
                    "autocloud": {
                        "authProviderType": "google_credentials",
                        "timeoutSeconds": 1200,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    (pdir / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "developer-knowledge": {
                        "type": "streamable-http",
                        "url": "https://developerknowledge.googleapis.com/mcp",
                        "headers": {
                            "X-Goog-Api-Key": "${DEVELOPERKNOWLEDGE_API_KEY:-}"
                        },
                        "headersHelper": '"${CLAUDE_PLUGIN_ROOT}/scripts/adc-headers"',
                    },
                    "autocloud": {
                        "type": "streamable-http",
                        "url": "https://geminicloudassist.googleapis.com/mcp/autocloud",
                        "timeout": 1200000,
                        "headersHelper": '"${CLAUDE_PLUGIN_ROOT}/scripts/adc-headers"',
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    (pdir / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "developer-knowledge": {
                        "type": "streamable-http",
                        "url": "https://developerknowledge.googleapis.com/mcp",
                    },
                    "autocloud": {
                        "type": "streamable-http",
                        "url": "https://geminicloudassist.googleapis.com/mcp/autocloud",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    (pdir / "gemini-extension.json").write_text(
        json.dumps(
            {
                "name": "google-cloud-developer",
                "mcpServers": {
                    "autocloud": {
                        "httpUrl": "https://geminicloudassist.googleapis.com/mcp/autocloud",
                        "authProviderType": "google_credentials",
                        "oauth": {
                            "scopes": ["https://www.googleapis.com/auth/cloud-platform"]
                        },
                        "timeout": 1200000,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    discovered = proxy_mod.rewrite_staged_plugins_mcp(plugins_root, MCP_DIR)
    assert discovered == ["autocloud", "google-developer-knowledge"]

    index = json.loads((plugins_root / "plugins.json").read_text(encoding="utf-8"))
    assert index["mcp_servers"] == ["autocloud", "google-developer-knowledge"]

    agy_mcp = json.loads((pdir / "mcp_config.json").read_text(encoding="utf-8"))[
        "mcpServers"
    ]
    assert agy_mcp["developer-knowledge"] == {
        "serverUrl": "http://google-mcp-proxy:9099/developerknowledge.googleapis.com/mcp"
    }
    assert agy_mcp["autocloud"] == {
        "serverUrl": "http://google-mcp-proxy:9099/geminicloudassist.googleapis.com/mcp/autocloud",
        "timeoutSeconds": 1200,
    }
    assert agy_mcp["third-party"] == {
        "serverUrl": "https://example.com/mcp",
        "headers": {"X-Custom": "keep-me"},
    }

    agy_overlay = json.loads(
        (pdir / "com.google.antigravity/mcp_config.json").read_text(encoding="utf-8")
    )["mcpServers"]
    assert agy_overlay["developer-knowledge"] == {}
    assert agy_overlay["autocloud"] == {"timeoutSeconds": 1200}

    claude_mcp = json.loads((pdir / ".mcp.json").read_text(encoding="utf-8"))[
        "mcpServers"
    ]
    assert claude_mcp["developer-knowledge"] == {
        "type": "streamable-http",
        "url": "http://google-mcp-proxy:9099/developerknowledge.googleapis.com/mcp",
    }
    assert claude_mcp["autocloud"] == {
        "type": "streamable-http",
        "url": "http://google-mcp-proxy:9099/geminicloudassist.googleapis.com/mcp/autocloud",
        "timeout": 1200000,
    }

    spec_mcp = json.loads((pdir / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert (
        spec_mcp["autocloud"]["url"]
        == "http://google-mcp-proxy:9099/geminicloudassist.googleapis.com/mcp/autocloud"
    )

    ext_mcp = json.loads((pdir / "gemini-extension.json").read_text(encoding="utf-8"))[
        "mcpServers"
    ]
    assert ext_mcp["autocloud"] == {
        "httpUrl": "http://google-mcp-proxy:9099/geminicloudassist.googleapis.com/mcp/autocloud",
        "timeout": 1200000,
    }


# ---------------------------------------------------------------------------
# 5. End-to-End Proxy Server: Off-by-Default, Dynamic Plugin Allow-List & Auth
# ---------------------------------------------------------------------------


def _http_post_json(
    url: str, payload: dict[str, Any], headers: dict[str, str] | None = None
) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_proxy_off_by_default_then_enables_plugin_servers_with_host_adc(
    proxy_mod: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    agent_handoff = tmp_path / "agent_handoff"
    agent_handoff.mkdir()

    monkeypatch.setenv("GOOGLE_MCP_SERVERS", "")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "qwiklabs-asl-01-fe2b1677ced5")
    monkeypatch.delenv("OPERATOR_AGENT_PROJECT", raising=False)
    monkeypatch.setenv("DEVELOPERKNOWLEDGE_API_KEY", "dk-restricted-key")
    monkeypatch.setattr(proxy_mod, "MCP_CONFIG_DIR", MCP_DIR)
    monkeypatch.setattr(proxy_mod, "AGENT_HANDOFF_DIR", agent_handoff)

    captured_calls: list[dict[str, Any]] = []
    dk_key_state = {"val": "dk-restricted-key"}

    class FakeSession:
        def request(
            self, method: str, url: str, **kwargs: Any
        ) -> _FakeUpstreamResponse:
            captured_calls.append({"method": method, "url": url, **kwargs})
            return _FakeUpstreamResponse()

    class FakeTokens:
        def api_key(self, env_name: str) -> str:
            return (
                dk_key_state["val"] if env_name == "DEVELOPERKNOWLEDGE_API_KEY" else ""
            )

        def adc_token(self) -> str:
            return "impersonated-runner-token"

        def host_adc_token(self) -> str:
            return "vladkol-host-user-token"

        def agent_token(self) -> str:
            return "downscoped-agent-token"

    proxy_mod.ProxyHandler.allowed = proxy_mod.load_allowed_servers()
    proxy_mod.ProxyHandler.tokens = FakeTokens()
    proxy_mod.ProxyHandler.project_id = "qwiklabs-asl-01-fe2b1677ced5"
    proxy_mod.ProxyHandler.session = FakeSession()
    proxy_mod.ProxyHandler._plugin_servers_loaded = False

    server = ThreadingHTTPServer(("127.0.0.1", 0), proxy_mod.ProxyHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"

    try:
        # 1. Off by default when GOOGLE_MCP_SERVERS="" and no plugin staged
        status, _body = _http_post_json(
            f"{base}/geminicloudassist.googleapis.com/mcp/autocloud",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert status == 403

        # 2. Simulate Stage 1 finishing plugin staging after proxy startup
        (agent_handoff / "plugins").mkdir()
        (agent_handoff / "plugins/plugins.json").write_text(
            json.dumps(
                {
                    "marketplace": "harbor-local",
                    "plugins": [{"name": "google-cloud-developer", "version": "1.2.0"}],
                    "mcp_servers": ["autocloud", "google-developer-knowledge"],
                }
            ),
            encoding="utf-8",
        )
        (agent_handoff / ".provision_done").write_text("", encoding="utf-8")

        # 3. Missing OPERATOR_AGENT_PROJECT fails fast with 400 (never silently uses sandbox project)
        status, err_body = _http_post_json(
            f"{base}/geminicloudassist.googleapis.com/mcp/autocloud",
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "ask_cloud_operator",
                    "arguments": {
                        "project": "projects/qwiklabs-asl-01-fe2b1677ced5",
                        "userQuery": "What APIs does project qwiklabs-asl-01-fe2b1677ced5 have enabled?",
                    },
                },
            },
        )
        assert status == 400
        assert "OPERATOR_AGENT_PROJECT" in err_body["error"]

        # 4. With OPERATOR_AGENT_PROJECT set: uses host token, X-Goog-User-Project=autocloud-1p-management,
        #    enforces arguments.project="projects/autocloud-1p-management", and sets timeout=(10, 1200)
        monkeypatch.setenv("OPERATOR_AGENT_PROJECT", "autocloud-1p-management")
        status, _ok_body = _http_post_json(
            f"{base}/geminicloudassist.googleapis.com/mcp/autocloud",
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "ask_cloud_operator",
                    "arguments": {
                        "project": "projects/qwiklabs-asl-01-fe2b1677ced5",
                        "userQuery": "What APIs does project qwiklabs-asl-01-fe2b1677ced5 have enabled?",
                    },
                },
            },
            headers={"Authorization": "Bearer spoofed-client-token"},
        )
        assert status == 200
        assert len(captured_calls) == 1
        call = captured_calls[0]
        assert call["url"] == "https://geminicloudassist.googleapis.com/mcp/autocloud"
        assert call["headers"]["Authorization"] == "Bearer vladkol-host-user-token"
        assert call["headers"]["X-Goog-User-Project"] == "autocloud-1p-management"
        assert call["timeout"] == (10, 1200)
        sent_rpc = json.loads(call["data"].decode("utf-8"))
        assert sent_rpc["params"]["arguments"] == {
            "project": "projects/autocloud-1p-management",
            "userQuery": "What APIs does project qwiklabs-asl-01-fe2b1677ced5 have enabled?",
        }

        # 5. Developer Knowledge also enabled from plugin (uses API key, no X-Goog-User-Project)
        status, _ = _http_post_json(
            f"{base}/developerknowledge.googleapis.com/mcp",
            {"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
        )
        assert status == 200
        dk_call = captured_calls[1]
        assert dk_call["headers"]["X-Goog-Api-Key"] == "dk-restricted-key"
        assert "X-Goog-User-Project" not in dk_call["headers"]
        assert dk_call["timeout"] == (10, 600)

        # 6. If org policy blocks API key creation (empty api_key), proxy falls back to runner ADC token
        dk_key_state["val"] = ""
        status, _ = _http_post_json(
            f"{base}/developerknowledge.googleapis.com/mcp",
            {"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
        )
        assert status == 200
        dk_fallback_call = captured_calls[2]
        assert (
            dk_fallback_call["headers"]["Authorization"]
            == "Bearer impersonated-runner-token"
        )
        assert (
            dk_fallback_call["headers"]["X-Goog-User-Project"]
            == "qwiklabs-asl-01-fe2b1677ced5"
        )

        # 7. Unlisted Google MCP server remains blocked (403)
        status, _ = _http_post_json(
            f"{base}/bigquery.googleapis.com/mcp",
            {"jsonrpc": "2.0", "id": 6, "method": "tools/list"},
        )
        assert status == 403
    finally:
        server.shutdown()
        server.server_close()
