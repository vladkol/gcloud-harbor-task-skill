"""TDD unit tests for task_identity.py (runner bootstrap, impersonation, relay ADC, Gemini readiness)."""

from __future__ import annotations

import datetime as dt
import http.client
import io
import json
import urllib.error
import urllib.request
from typing import Any, Self, cast
from unittest import mock

import pytest
import task_identity as ti_mod
from google.auth import credentials as ga_credentials


class _FakeHTTPResponse:
    def __init__(self, status: int, body: dict[str, Any] | str) -> None:
        self.status = status
        raw = body if isinstance(body, str) else json.dumps(body)
        self._bytes = raw.encode("utf-8")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._bytes


def _http_error(
    url: str, status: int, body: dict[str, Any] | str
) -> urllib.error.HTTPError:
    raw = body if isinstance(body, str) else json.dumps(body)
    return urllib.error.HTTPError(
        url=url,
        code=status,
        msg=f"HTTP {status}",
        hdrs=http.client.HTTPMessage(),
        fp=io.BytesIO(raw.encode("utf-8")),
    )


class _StaticRootCredentials(ga_credentials.Credentials):
    """Minimal google.auth.credentials.Credentials subclass for unit testing."""

    def __init__(self, token: str = "root-adc-token") -> None:
        super().__init__()
        self.token = token
        self.expiry = dt.datetime.now(dt.UTC).replace(tzinfo=None) + dt.timedelta(
            hours=1
        )

    def refresh(self, request: Any) -> None:
        del request


# ---------------------------------------------------------------------------
# 1. Runner Role & Required Permission Invariants + Ambient / Relay Host ADC
# ---------------------------------------------------------------------------


def test_runner_required_permissions_include_gemini_platform_predict() -> None:
    assert "roles/aiplatform.user" in ti_mod.RUNNER_ROLES
    assert "aiplatform.endpoints.predict" in ti_mod.RUNNER_REQUIRED_PERMISSIONS


def test_ambient_metadata_fallback_and_host_member() -> None:
    fake_creds = mock.MagicMock()
    fake_creds.service_account_email = (
        "harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com"
    )

    with mock.patch(
        "google.auth.compute_engine.Credentials", return_value=fake_creds
    ) as mock_ce:
        creds, info = ti_mod.load_host_credentials("")

    mock_ce.assert_called_once_with()
    fake_creds.refresh.assert_called_once()
    assert creds is fake_creds
    assert info == {
        "client_email": "harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com"
    }
    assert (
        ti_mod.host_member(creds, info, "ya29.fake")
        == "serviceAccount:harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com"
    )


def test_host_relay_credentials_refresh_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    route_table = (
        "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
        "eth0\t00000000\t010012AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
    )
    with mock.patch("builtins.open", mock.mock_open(read_data=route_table)):
        assert ti_mod._default_gateway_ip() == "172.18.0.1"

    relay_payload = json.dumps(
        {
            "type": "harbor_host_metadata_relay",
            "port": 49152,
            "secret": "sec-123",
            "access_token": "ya29.initial",
            "expires_in": 3600,
            "client_email": "harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com",
        }
    )

    # 1. Live relay refresh succeeds via default gateway
    captured_reqs: list[urllib.request.Request] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 0):
        del timeout
        captured_reqs.append(req)
        return _FakeHTTPResponse(
            200, {"access_token": "ya29.refreshed", "expires_in": 3599}
        )

    monkeypatch.setattr(ti_mod, "_default_gateway_ip", lambda: "172.18.0.1")
    monkeypatch.setattr(ti_mod.urllib.request, "urlopen", fake_urlopen)

    creds, info = ti_mod.load_host_credentials(relay_payload)
    creds.refresh(None)

    assert creds.token == "ya29.refreshed"
    assert (
        info["client_email"]
        == "harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com"
    )
    assert captured_reqs[-1].full_url == "http://172.18.0.1:49152/token"
    assert captured_reqs[-1].get_header("X-harbor-relay-secret") == "sec-123"

    # 2. If relay endpoint is temporarily unreachable, falls back to unexpired initial token
    monkeypatch.setattr(
        ti_mod.urllib.request,
        "urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("connection refused")),
    )
    monkeypatch.setattr(ti_mod.time, "sleep", lambda _s: None)
    creds2, _ = ti_mod.load_host_credentials(relay_payload)
    creds2.refresh(None)
    assert creds2.token == "ya29.initial"
    assert creds2.valid


# ---------------------------------------------------------------------------
# 2. Gemini platform countTokens URL Routing (global, multi-regional, regional)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("location", "model", "expected_url"),
    [
        (
            "global",
            "gemini-4-argon",
            "https://aiplatform.googleapis.com/v1beta1/projects/proj-123/locations/global/publishers/google/models/gemini-4-argon:countTokens",
        ),
        (
            "",
            "gemini-4-argon",
            "https://aiplatform.googleapis.com/v1beta1/projects/proj-123/locations/global/publishers/google/models/gemini-4-argon:countTokens",
        ),
        (
            "us",
            "gemini-4-argon",
            "https://aiplatform.us.rep.googleapis.com/v1beta1/projects/proj-123/locations/us/publishers/google/models/gemini-4-argon:countTokens",
        ),
        (
            "eu",
            "gemini-4-argon",
            "https://aiplatform.eu.rep.googleapis.com/v1beta1/projects/proj-123/locations/eu/publishers/google/models/gemini-4-argon:countTokens",
        ),
        (
            "europe-west4",
            "gemini-4-argon",
            "https://europe-west4-aiplatform.googleapis.com/v1beta1/projects/proj-123/locations/europe-west4/publishers/google/models/gemini-4-argon:countTokens",
        ),
        (
            "us-central1",
            "gemini-2.5-pro",
            "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/proj-123/locations/us-central1/publishers/google/models/gemini-2.5-pro:countTokens",
        ),
    ],
)
def test_gemini_platform_count_tokens_url(
    location: str, model: str, expected_url: str
) -> None:
    assert (
        ti_mod.gemini_platform_count_tokens_url(
            "proj-123", location=location, model=model
        )
        == expected_url
    )


# ---------------------------------------------------------------------------
# 3. Metadata Agent-Stage Token Fetching (Omits X-Metadata-Stage-Cap)
# ---------------------------------------------------------------------------


def test_fetch_metadata_token_requests_agent_token_without_stage_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_requests: list[urllib.request.Request] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 0):
        del timeout
        captured_requests.append(req)
        return _FakeHTTPResponse(
            200, {"access_token": "agent-tok-xyz", "expires_in": 3599}
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    tok = ti_mod.fetch_metadata_token()
    assert tok == "agent-tok-xyz"
    assert len(captured_requests) == 1
    headers = {k.lower(): v for k, v in captured_requests[0].header_items()}
    assert headers.get("metadata-flavor") == "Google"
    assert "x-metadata-stage-cap" not in headers


@pytest.mark.parametrize(
    "bad_payload", [{}, {"access_token": ""}, {"access_token": None}]
)
def test_fetch_metadata_token_rejects_empty_token(
    monkeypatch: pytest.MonkeyPatch, bad_payload: dict[str, Any]
) -> None:
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=0: _FakeHTTPResponse(200, bad_payload),
    )
    with pytest.raises(RuntimeError, match="access_token"):
        ti_mod.fetch_metadata_token()


# ---------------------------------------------------------------------------
# 4. Cold-Project Gemini platform Readiness Gate
# ---------------------------------------------------------------------------


def test_wait_for_gemini_platform_readiness_immediate_warm_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert ti_mod.DEFAULT_GEMINI_PROBE_MODEL == "gemini-4-argon"
    sleeps: list[float] = []
    calls: list[str] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 0):
        del timeout
        calls.append(req.full_url)
        headers = {k.lower(): v for k, v in req.header_items()}
        assert headers.get("authorization") == "Bearer downscoped-agent-tok"
        assert headers.get("x-goog-user-project") == "proj-warm"
        assert isinstance(req.data, bytes)
        body = json.loads(req.data.decode("utf-8"))
        assert body["contents"][0]["parts"][0]["text"]
        return _FakeHTTPResponse(200, {"totalTokens": 1})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    ti_mod.wait_for_gemini_platform_readiness(
        project_id="proj-warm",
        location="global",
        token_getter=lambda: "downscoped-agent-tok",
        sleep_fn=sleeps.append,
    )
    assert len(calls) == 1
    assert calls[0].endswith("/publishers/google/models/gemini-4-argon:countTokens")
    assert sleeps == []


@pytest.mark.parametrize(
    ("location", "probe_payload", "should_pass"),
    [
        pytest.param(
            "global",
            {
                "error": {
                    "code": 404,
                    "status": "NOT_FOUND",
                    "message": "Publisher model was not found or your project does not have access to it.",
                }
            },
            True,
            id="global-json-not-found-accepted-after-iam-passes",
        ),
        pytest.param(
            "global",
            "<html>404 Not Found</html>",
            False,
            id="non-json-404-still-retried",
        ),
    ],
)
def test_wait_for_gemini_platform_readiness_404_handling_in_global(
    monkeypatch: pytest.MonkeyPatch,
    location: str,
    probe_payload: dict[str, Any] | str,
    should_pass: bool,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(ti_mod.time, "monotonic", lambda: clock[0])
    calls = 0

    def fake_urlopen(req: urllib.request.Request, timeout: float = 0):
        nonlocal calls
        del timeout
        calls += 1
        if calls == 1:
            raise _http_error(
                req.full_url,
                403,
                {"error": {"code": 403, "status": "PERMISSION_DENIED"}},
            )
        raise _http_error(req.full_url, 404, probe_payload)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    if should_pass:
        ti_mod.wait_for_gemini_platform_readiness(
            project_id="proj-pool",
            location=location,
            token_getter=lambda: "tok",
            timeout_seconds=15.0,
            poll_seconds=5.0,
            sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
        )
        assert calls == 2
    else:
        with pytest.raises(RuntimeError, match="Gemini platform"):
            ti_mod.wait_for_gemini_platform_readiness(
                project_id="proj-pool",
                location=location,
                token_getter=lambda: "tok",
                timeout_seconds=10.0,
                poll_seconds=5.0,
                sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
            )


def test_wait_for_gemini_platform_readiness_retries_cold_403_and_never_logs_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret_token = "ya29.c.SUPER_SECRET_AGENT_TOKEN_VALUE"
    outcomes: list[Any] = [
        _http_error(
            "https://aiplatform.googleapis.com/...",
            403,
            {
                "error": {
                    "code": 403,
                    "status": "PERMISSION_DENIED",
                    "message": "Permission 'aiplatform.endpoints.predict' denied on resource",
                }
            },
        ),
        _http_error(
            "https://aiplatform.googleapis.com/...",
            403,
            {
                "error": {
                    "code": 403,
                    "status": "PERMISSION_DENIED",
                    "message": "Vertex AI API has not been used in project before or it is disabled",
                }
            },
        ),
        urllib.error.URLError("temporary DNS reset"),
        _FakeHTTPResponse(200, {"totalTokens": 1}),
    ]
    sleeps: list[float] = []
    token_fetches = 0

    def fake_token_getter() -> str:
        nonlocal token_fetches
        token_fetches += 1
        return f"{secret_token}_{token_fetches}"

    def fake_urlopen(req: urllib.request.Request, timeout: float = 0):
        del req, timeout
        nxt = outcomes.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    ti_mod.wait_for_gemini_platform_readiness(
        project_id="proj-cold",
        location="global",
        token_getter=fake_token_getter,
        timeout_seconds=120.0,
        poll_seconds=5.0,
        sleep_fn=sleeps.append,
    )
    assert outcomes == []
    assert token_fetches == 4
    assert sleeps == [5.0, 5.0, 5.0]
    captured = capsys.readouterr()
    assert secret_token not in captured.err
    assert secret_token not in captured.out


def test_wait_for_gemini_platform_readiness_probes_global_and_custom_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_urls: list[str] = []
    regional_attempts = 0

    def fake_urlopen(req: urllib.request.Request, timeout: float = 0):
        nonlocal regional_attempts
        del timeout
        seen_urls.append(req.full_url)
        if "/locations/global/" in req.full_url:
            return _FakeHTTPResponse(200, {"totalTokens": 1})
        regional_attempts += 1
        if regional_attempts == 1:
            raise _http_error(
                req.full_url,
                403,
                {"error": {"code": 403, "status": "PERMISSION_DENIED"}},
            )
        raise _http_error(
            req.full_url,
            404,
            {
                "error": {
                    "code": 404,
                    "status": "NOT_FOUND",
                    "message": "Publisher Model not found",
                }
            },
        )

    sleeps: list[float] = []
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    ti_mod.wait_for_gemini_platform_readiness(
        project_id="proj-reg",
        location="europe-west4",
        token_getter=lambda: "tok",
        poll_seconds=3.0,
        sleep_fn=sleeps.append,
    )
    assert any("/locations/global/" in u for u in seen_urls)
    assert any("/locations/europe-west4/" in u for u in seen_urls)
    assert regional_attempts == 2
    assert sleeps == [3.0]


def test_wait_for_gemini_platform_readiness_times_out_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]

    def fake_sleep(sec: float) -> None:
        clock[0] += sec

    monkeypatch.setattr(ti_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=0: (_ for _ in ()).throw(
            _http_error(
                req.full_url,
                403,
                {
                    "error": {
                        "code": 403,
                        "status": "PERMISSION_DENIED",
                        "message": "aiplatform.endpoints.predict denied",
                    }
                },
            )
        ),
    )

    with pytest.raises(RuntimeError, match="Gemini platform"):
        ti_mod.wait_for_gemini_platform_readiness(
            project_id="proj-stuck",
            location="global",
            token_getter=lambda: "secret-tok-never-echo",
            timeout_seconds=15.0,
            poll_seconds=5.0,
            sleep_fn=fake_sleep,
        )


def test_cli_wait_gemini_platform_exit_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        ti_mod,
        "wait_for_gemini_platform_readiness",
        lambda project_id, location="global", **kwargs: calls.append(
            (project_id, location)
        ),
    )
    rc = ti_mod.main(
        ["--wait-gemini-platform", "--project", "proj-cli", "--location", "global"]
    )
    assert rc == 0
    assert calls == [("proj-cli", "global")]

    def fail_wait(*args: object, **kwargs: object) -> None:
        raise RuntimeError("timed out")

    monkeypatch.setattr(ti_mod, "wait_for_gemini_platform_readiness", fail_wait)
    assert (
        ti_mod.main(
            ["--wait-gemini-platform", "--project", "proj-cli", "--location", "global"]
        )
        == 1
    )


# ---------------------------------------------------------------------------
# 5. Resilient Runner Impersonation & Cold-Project Bootstrap APIs
# ---------------------------------------------------------------------------


class _FakeTransportResponse:
    def __init__(self, status: int, payload: dict[str, Any] | str) -> None:
        self.status = status
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        self.data = raw.encode("utf-8")
        self.headers: dict[str, str] = {"Content-Type": "application/json"}


def test_impersonate_reuses_fresh_token_and_stays_compatible_with_id_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from google.auth import downscoped, impersonated_credentials

    now_utc = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    fresh_exp = (now_utc + dt.timedelta(seconds=3600)).strftime("%Y-%m-%dT%H:%M:%SZ")
    renewed_exp = (now_utc + dt.timedelta(seconds=3600)).strftime("%Y-%m-%dT%H:%M:%SZ")

    iam_calls = 0
    sts_calls = 0

    def fake_request(
        url: str,
        method: str = "POST",
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        **kwargs: object,
    ) -> _FakeTransportResponse:
        nonlocal iam_calls, sts_calls
        del method, headers, body, kwargs
        if ":generateAccessToken" in url:
            iam_calls += 1
            exp = fresh_exp if iam_calls == 1 else renewed_exp
            return _FakeTransportResponse(
                200,
                {
                    "accessToken": f"runner-tok-{iam_calls}",
                    "expireTime": exp,
                },
            )
        if "sts.googleapis.com" in url:
            sts_calls += 1
            return _FakeTransportResponse(
                200,
                {
                    "access_token": f"downscoped-tok-{sts_calls}",
                    "expires_in": 3500,
                    "token_type": "Bearer",
                },
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("google.auth.transport.requests.Request", lambda: fake_request)
    creds = ti_mod.impersonate(
        _StaticRootCredentials(),
        "harbor-task-runner@proj-cold.iam.gserviceaccount.com",
    )
    assert isinstance(creds, impersonated_credentials.Credentials)
    id_creds = impersonated_credentials.IDTokenCredentials(
        target_credentials=creds,
        target_audience=ti_mod.DEFAULT_ID_TOKEN_AUDIENCE,
        include_email=True,
    )
    assert id_creds is not None
    assert iam_calls == 1

    cab = downscoped.CredentialAccessBoundary(
        rules=[
            downscoped.AccessBoundaryRule(
                available_resource="//cloudresourcemanager.googleapis.com/projects/proj-cold",
                available_permissions=["inRole:roles/viewer"],
            )
        ]
    )
    ds_creds = downscoped.Credentials(
        source_credentials=creds,
        credential_access_boundary=cab,
        quota_project_id="proj-cold",
    )
    ds_creds.refresh(fake_request)
    assert ds_creds.token == "downscoped-tok-1"
    assert iam_calls == 1
    assert sts_calls == 1

    creds.expiry = now_utc + dt.timedelta(seconds=600)
    creds.refresh(fake_request)
    assert iam_calls == 2
    assert creds.token == "runner-tok-2"


@pytest.mark.parametrize(
    ("transient_failure",),
    [
        (
            _FakeTransportResponse(
                404,
                {
                    "error": {
                        "code": 404,
                        "message": "Requested entity was not found.",
                        "status": "NOT_FOUND",
                    }
                },
            ),
        ),
        (
            _FakeTransportResponse(
                403,
                {
                    "error": {
                        "code": 403,
                        "message": "Permission 'iam.serviceAccounts.getAccessToken' denied",
                        "status": "PERMISSION_DENIED",
                    }
                },
            ),
        ),
        (
            _FakeTransportResponse(
                429,
                {
                    "error": {
                        "code": 429,
                        "message": "Quota exceeded",
                        "status": "RESOURCE_EXHAUSTED",
                    }
                },
            ),
        ),
        (
            _FakeTransportResponse(
                503,
                {
                    "error": {
                        "code": 503,
                        "message": "Backend unavailable",
                        "status": "UNAVAILABLE",
                    }
                },
            ),
        ),
        ("transport_error",),
    ],
)
def test_impersonated_refresh_retries_transient_iam_replica_lag(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    transient_failure: Any,
) -> None:
    from google.auth import exceptions as ga_exceptions

    now_utc = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    exp_str = (now_utc + dt.timedelta(seconds=3600)).strftime("%Y-%m-%dT%H:%M:%SZ")
    secret_runner_tok = "ya29.c.SECRET_RUNNER_ACCESS_TOKEN"

    outcomes: list[Any] = [
        _FakeTransportResponse(
            200, {"accessToken": f"{secret_runner_tok}_initial", "expireTime": exp_str}
        ),
        transient_failure,
        transient_failure,
        _FakeTransportResponse(
            200,
            {"accessToken": f"{secret_runner_tok}_recovered", "expireTime": exp_str},
        ),
    ]
    sleeps: list[float] = []
    clock = [100.0]

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock[0] += sec

    def fake_request(url: str, **kwargs: object) -> _FakeTransportResponse:
        del url, kwargs
        nxt = outcomes.pop(0)
        if nxt == "transport_error":
            raise ga_exceptions.TransportError("connection reset by peer")
        return nxt

    monkeypatch.setattr(ti_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ti_mod.time, "sleep", fake_sleep)
    monkeypatch.setattr("google.auth.transport.requests.Request", lambda: fake_request)

    creds = ti_mod.impersonate(
        _StaticRootCredentials(),
        "harbor-task-runner@proj-lag.iam.gserviceaccount.com",
    )
    creds.expiry = now_utc + dt.timedelta(seconds=120)
    creds.refresh(fake_request)

    assert creds.token == f"{secret_runner_tok}_recovered"
    assert len(sleeps) == 2
    captured = capsys.readouterr()
    assert secret_runner_tok not in captured.err
    assert secret_runner_tok not in captured.out


@pytest.mark.parametrize("perm_status", [400, 401])
def test_impersonated_refresh_fails_fast_on_permanent_auth_error(
    monkeypatch: pytest.MonkeyPatch, perm_status: int
) -> None:
    from google.auth import exceptions as ga_exceptions

    now_utc = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    exp_str = (now_utc + dt.timedelta(seconds=3600)).strftime("%Y-%m-%dT%H:%M:%SZ")
    outcomes: list[_FakeTransportResponse] = [
        _FakeTransportResponse(200, {"accessToken": "tok-1", "expireTime": exp_str}),
        _FakeTransportResponse(
            perm_status,
            {"error": {"code": perm_status, "message": "Invalid credential"}},
        ),
    ]
    sleeps: list[float] = []
    monkeypatch.setattr(ti_mod.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        "google.auth.transport.requests.Request",
        lambda: lambda url, **kw: outcomes.pop(0),
    )

    creds = ti_mod.impersonate(
        _StaticRootCredentials(),
        "harbor-task-runner@proj-perm.iam.gserviceaccount.com",
    )
    creds.expiry = now_utc + dt.timedelta(seconds=60)
    with pytest.raises(ga_exceptions.RefreshError):
        creds.refresh(lambda url, **kw: outcomes.pop(0))
    assert sleeps == []


def test_impersonated_refresh_falls_back_to_valid_token_when_outage_exceeds_retry_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_utc = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    exp_str = (now_utc + dt.timedelta(seconds=3600)).strftime("%Y-%m-%dT%H:%M:%SZ")
    calls = 0

    def fake_request(url: str, **kwargs: object) -> _FakeTransportResponse:
        nonlocal calls
        del url, kwargs
        calls += 1
        if calls == 1:
            return _FakeTransportResponse(
                200, {"accessToken": "still-valid-tok", "expireTime": exp_str}
            )
        return _FakeTransportResponse(
            503, {"error": {"code": 503, "status": "UNAVAILABLE"}}
        )

    clock = [0.0]
    monkeypatch.setattr(ti_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        ti_mod.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)
    )
    monkeypatch.setattr("google.auth.transport.requests.Request", lambda: fake_request)

    creds = ti_mod.impersonate(
        _StaticRootCredentials(),
        "harbor-task-runner@proj-outage.iam.gserviceaccount.com",
    )
    fallback_expiry = now_utc + dt.timedelta(seconds=1200)
    creds.expiry = fallback_expiry
    creds.refresh(fake_request)
    assert creds.token == "still-valid-tok"
    assert creds.expiry == fallback_expiry


def test_id_token_retries_transient_iam_replica_lag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from google.auth import exceptions as ga_exceptions

    attempts = 0
    sleeps: list[float] = []
    clock = [0.0]

    class _FakeIDTokenCreds:
        def __init__(self, **kwargs: object) -> None:
            del kwargs
            self.token: str | None = None

        def refresh(self, request: object) -> None:
            nonlocal attempts
            del request
            attempts += 1
            if attempts < 3:
                raise ga_exceptions.RefreshError(
                    "Error getting ID token: {'error': {'code': 404, 'status': 'NOT_FOUND', 'message': 'Requested entity was not found.'}}"
                )
            self.token = "oidc-id-token-ok"

    monkeypatch.setattr(ti_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        ti_mod.time,
        "sleep",
        lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)),
    )
    monkeypatch.setattr(
        ti_mod.impersonated_credentials, "IDTokenCredentials", _FakeIDTokenCreds
    )

    dummy_runner = object.__new__(ti_mod.impersonated_credentials.Credentials)
    tok = ti_mod.id_token(dummy_runner, "https://example.run.app")
    assert tok == "oidc-id-token-ok"
    assert attempts == 3
    assert len(sleeps) == 2


@pytest.mark.parametrize(
    ("info", "http_responses", "expected_member"),
    [
        pytest.param(
            {"account": "alice@example.com"},
            [],
            "user:alice@example.com",
            id="account-field-user-skips-network",
        ),
        pytest.param(
            {"account": "ci-runner@proj.iam.gserviceaccount.com"},
            [],
            "serviceAccount:ci-runner@proj.iam.gserviceaccount.com",
            id="account-field-sa-skips-network",
        ),
        pytest.param(
            {},
            [
                (200, {"scope": "https://www.googleapis.com/auth/cloud-platform"}),
                (200, {"email": "oidc-user@example.com"}),
            ],
            "user:oidc-user@example.com",
            id="falls-back-from-tokeninfo-to-oidc-userinfo",
        ),
    ],
)
def test_host_member_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
    info: dict[str, Any],
    http_responses: list[tuple[int, dict[str, Any]]],
    expected_member: str,
) -> None:
    seen_urls: list[str] = []
    queue = list(http_responses)

    def fake_api(
        method: str, url: str, token: str, *args: object, **kwargs: object
    ) -> tuple[int, dict[str, Any]]:
        del method, token, args, kwargs
        seen_urls.append(url)
        return queue.pop(0)

    monkeypatch.setattr(ti_mod, "_api", fake_api)
    member = ti_mod.host_member(_StaticRootCredentials("tok"), info, "tok")
    assert member == expected_member
    assert len(seen_urls) == len(http_responses)


def test_host_member_raises_actionable_error_when_scopes_lack_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ti_mod,
        "_api",
        lambda *_a, **_kw: (200, {"scope": "cloud-platform"}),
    )
    with pytest.raises(RuntimeError, match=r"userinfo\.email"):
        ti_mod.host_member(_StaticRootCredentials("tok"), {}, "tok")


def test_empty_token_and_type_guards_in_ensure_runner_and_id_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_creds = _StaticRootCredentials("")
    monkeypatch.setattr("google.auth.transport.requests.Request", lambda: object())
    with pytest.raises(RuntimeError, match="no access token"):
        ti_mod.ensure_runner(
            empty_creds,
            {},
            "proj-1",
            "harbor-task-runner@proj-1.iam.gserviceaccount.com",
        )

    with pytest.raises(TypeError, match="impersonated runner credentials"):
        ti_mod.id_token(cast(Any, _StaticRootCredentials("tok")), "aud")

    class _EmptyIDTokenCreds:
        def __init__(self, **_kw: object) -> None:
            self.token: str | None = ""

        def refresh(self, _req: object) -> None:
            return None

    monkeypatch.setattr(
        ti_mod.impersonated_credentials, "IDTokenCredentials", _EmptyIDTokenCreds
    )
    with pytest.raises(RuntimeError, match="no identity token"):
        ti_mod.id_token(
            object.__new__(ti_mod.impersonated_credentials.Credentials), "aud-1"
        )


def test_ensure_runner_skips_host_member_and_sa_policy_when_token_creator_inherited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = "proj-inherited"
    email = f"harbor-task-runner@{project_id}.iam.gserviceaccount.com"
    seen_urls: list[str] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 30):
        del timeout
        url = req.full_url
        seen_urls.append(url)
        if url.endswith(f"/serviceAccounts/{email}") and req.get_method() == "GET":
            return _FakeHTTPResponse(200, {"email": email})
        if url.endswith(f"/projects/{project_id}:getIamPolicy"):
            return _FakeHTTPResponse(
                200,
                {
                    "bindings": [
                        {"role": r, "members": [f"serviceAccount:{email}"]}
                        for r in ti_mod.RUNNER_ROLES
                    ],
                    "etag": "e1",
                },
            )
        if url.endswith(f"/serviceAccounts/{email}:testIamPermissions"):
            return _FakeHTTPResponse(
                200, {"permissions": ["iam.serviceAccounts.getAccessToken"]}
            )
        raise AssertionError(f"Unexpected request: {req.get_method()} {url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    # Empty host_info with no client_email/account: succeeds without calling tokeninfo/userinfo!
    changed = ti_mod.ensure_runner(
        _StaticRootCredentials("ya29.custom-scope-token"),
        {},
        project_id,
        email,
    )
    assert changed is False
    assert any(u.endswith(":testIamPermissions") for u in seen_urls)
    assert not any("tokeninfo" in u or "userinfo" in u for u in seen_urls)
    assert not any(
        u.endswith(f"/serviceAccounts/{email}:getIamPolicy") for u in seen_urls
    )


@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param("warm_existing_sa", id="warm-existing-sa-skips-serviceusage"),
        pytest.param(
            "cold_iam_disabled", id="cold-iam-disabled-batch-enables-and-retries-lag"
        ),
        pytest.param(
            "cold_serviceusage_disabled",
            id="cold-serviceusage-disabled-bootstraps-without-user-project-header",
        ),
    ],
)
def test_ensure_runner_bootstraps_cold_project_apis(
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    project_id = "benchhub-pool-prod-c9482a96"
    email = f"harbor-task-runner@{project_id}.iam.gserviceaccount.com"
    monkeypatch.setattr(ti_mod.time, "sleep", lambda _s: None)

    calls: list[tuple[str, str, str | None]] = []
    state = {
        "sa_created": scenario == "warm_existing_sa",
        "su_enabled": scenario != "cold_serviceusage_disabled",
        "iam_lag_left": 1,
        "lro_polls": 0,
    }

    def fake_urlopen(req: urllib.request.Request, timeout: float = 30):
        del timeout
        url = req.full_url
        headers = {k.lower(): v for k, v in req.header_items()}
        user_proj = headers.get("x-goog-user-project")
        calls.append((req.get_method(), url, user_proj))

        if url.endswith("/services/serviceusage.googleapis.com:enable"):
            assert user_proj is None, (
                "Enabling serviceusage itself must omit X-Goog-User-Project"
            )
            state["su_enabled"] = True
            return _FakeHTTPResponse(200, {"name": "operations/su.self", "done": True})

        if url.endswith("/services:batchEnable"):
            if not state["su_enabled"] and user_proj == project_id:
                raise _http_error(
                    url,
                    403,
                    {
                        "error": {
                            "code": 403,
                            "status": "PERMISSION_DENIED",
                            "message": "Service Usage API has not been used in project before or it is disabled.",
                            "details": [
                                {
                                    "reason": "SERVICE_DISABLED",
                                    "service": "serviceusage.googleapis.com",
                                }
                            ],
                        }
                    },
                )
            raw_body = req.data.decode("utf-8") if isinstance(req.data, bytes) else "{}"
            svc_ids = set(json.loads(raw_body).get("serviceIds", []))
            for required_api in ti_mod.RUNNER_BOOTSTRAP_APIS:
                assert required_api in svc_ids
            return _FakeHTTPResponse(
                200, {"name": "operations/su.batch1", "done": False}
            )

        if "/v1/operations/su.batch1" in url:
            state["lro_polls"] += 1
            return _FakeHTTPResponse(
                200,
                {"name": "operations/su.batch1", "done": state["lro_polls"] >= 2},
            )

        if url.endswith(f"/serviceAccounts/{email}") and req.get_method() == "GET":
            if state["sa_created"]:
                return _FakeHTTPResponse(200, {"email": email})
            if scenario == "cold_serviceusage_disabled" and state["lro_polls"] < 2:
                raise _http_error(
                    url,
                    403,
                    {
                        "error": {
                            "code": 403,
                            "status": "PERMISSION_DENIED",
                            "details": [{"reason": "SERVICE_DISABLED"}],
                        }
                    },
                )
            raise _http_error(url, 404, {"error": {"code": 404, "status": "NOT_FOUND"}})

        if (
            url.endswith(f"/projects/{project_id}/serviceAccounts")
            and req.get_method() == "POST"
        ):
            if state["iam_lag_left"] > 0:
                state["iam_lag_left"] -= 1
                raise _http_error(
                    url,
                    403,
                    {
                        "error": {
                            "code": 403,
                            "status": "PERMISSION_DENIED",
                            "message": "Identity and Access Management (IAM) API has not been used in project before or it is disabled.",
                            "details": [
                                {
                                    "reason": "SERVICE_DISABLED",
                                    "service": "iam.googleapis.com",
                                }
                            ],
                        }
                    },
                )
            state["sa_created"] = True
            return _FakeHTTPResponse(200, {"email": email})

        if url.endswith(":testIamPermissions"):
            return _FakeHTTPResponse(200, {"permissions": []})

        if url.endswith(":getIamPolicy"):
            return _FakeHTTPResponse(200, {"bindings": [], "etag": "etag1"})

        if url.endswith(":setIamPolicy"):
            return _FakeHTTPResponse(200, {"bindings": [], "etag": "etag2"})

        raise AssertionError(f"Unexpected request: {req.get_method()} {url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    changed = ti_mod.ensure_runner(
        _StaticRootCredentials("ya29.host-user-token"),
        {"client_email": "caller@aux.iam.gserviceaccount.com"},
        project_id,
        email,
    )
    assert changed is True

    su_calls = [u for _, u, _ in calls if "serviceusage.googleapis.com" in u]
    if scenario == "warm_existing_sa":
        assert su_calls == []
    elif scenario == "cold_iam_disabled":
        assert any(u.endswith("/services:batchEnable") for u in su_calls)
        assert state["lro_polls"] == 2
    else:
        assert any(
            u.endswith("/services/serviceusage.googleapis.com:enable") for u in su_calls
        )
        assert any(u.endswith("/services:batchEnable") for u in su_calls)
