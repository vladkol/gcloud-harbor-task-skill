"""TDD test suite for task_identity.py and Cold-Project Gemini platform readiness."""

from __future__ import annotations

import datetime as dt
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any, Self

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
TASK_IDENTITY_PATH = (
    REPO_ROOT
    / "skills/create-google-cloud-task/template/environment/metadata/task_identity.py"
)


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
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(raw.encode("utf-8")),
    )


@pytest.fixture(scope="module")
def ti_mod():
    spec = importlib.util.spec_from_file_location("task_identity", TASK_IDENTITY_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. Runner Role & Required Permission Invariants
# ---------------------------------------------------------------------------


def test_runner_required_permissions_include_gemini_platform_predict(ti_mod):
    assert "roles/aiplatform.user" in ti_mod.RUNNER_ROLES
    assert "aiplatform.endpoints.predict" in ti_mod.RUNNER_REQUIRED_PERMISSIONS


# ---------------------------------------------------------------------------
# 2. Gemini platform countTokens URL Routing (global, multi-regional, regional)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("location", "model", "expected_url"),
    [
        (
            "global",
            "gemini-2.5-flash",
            "https://aiplatform.googleapis.com/v1beta1/projects/proj-123/locations/global/publishers/google/models/gemini-2.5-flash:countTokens",
        ),
        (
            "",
            "gemini-2.5-flash",
            "https://aiplatform.googleapis.com/v1beta1/projects/proj-123/locations/global/publishers/google/models/gemini-2.5-flash:countTokens",
        ),
        (
            "us",
            "gemini-2.5-flash",
            "https://aiplatform.us.rep.googleapis.com/v1beta1/projects/proj-123/locations/us/publishers/google/models/gemini-2.5-flash:countTokens",
        ),
        (
            "eu",
            "gemini-2.5-flash",
            "https://aiplatform.eu.rep.googleapis.com/v1beta1/projects/proj-123/locations/eu/publishers/google/models/gemini-2.5-flash:countTokens",
        ),
        (
            "europe-west4",
            "gemini-2.5-flash",
            "https://europe-west4-aiplatform.googleapis.com/v1beta1/projects/proj-123/locations/europe-west4/publishers/google/models/gemini-2.5-flash:countTokens",
        ),
        (
            "us-central1",
            "gemini-2.5-pro",
            "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/proj-123/locations/us-central1/publishers/google/models/gemini-2.5-pro:countTokens",
        ),
    ],
)
def test_gemini_platform_count_tokens_url(ti_mod, location, model, expected_url):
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
    ti_mod, monkeypatch
):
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
def test_fetch_metadata_token_rejects_empty_token(ti_mod, monkeypatch, bad_payload):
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


def test_wait_for_gemini_platform_readiness_immediate_warm_success(ti_mod, monkeypatch):
    assert ti_mod.DEFAULT_GEMINI_PROBE_MODEL == "gemini-4-argon"
    sleeps: list[float] = []
    calls: list[str] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 0):
        del timeout
        calls.append(req.full_url)
        headers = {k.lower(): v for k, v in req.header_items()}
        assert headers.get("authorization") == "Bearer downscoped-agent-tok"
        assert headers.get("x-goog-user-project") == "proj-warm"
        body = json.loads((req.data or b"{}").decode("utf-8"))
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
    ti_mod, monkeypatch, location: str, probe_payload: dict | str, should_pass: bool
):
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


def test_verifier_test_sh_probes_judge_model_and_accepts_404_not_found() -> None:
    test_sh = (
        REPO_ROOT / "skills/create-google-cloud-task/template/tests/resources/test.sh"
    ).read_text(encoding="utf-8")
    assert "gemini-2.5-flash" not in test_sh
    assert 'target_loc != "global"' not in test_sh
    assert "JUDGE_MODEL:-gemini-4-argon" in test_sh


def test_wait_for_gemini_platform_readiness_retries_cold_403_and_never_logs_token(
    ti_mod, monkeypatch, capsys
):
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
    ti_mod, monkeypatch
):
    """When location != 'global', both 'global' and the regional endpoint are verified.

    On a regional endpoint where the probe model is not hosted, HTTP 404 with status=NOT_FOUND
    only occurs after API activation and `aiplatform.endpoints.predict` IAM checks pass.
    """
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


def test_wait_for_gemini_platform_readiness_times_out_cleanly(ti_mod, monkeypatch):
    clock = [0.0]

    def fake_monotonic() -> float:
        return clock[0]

    def fake_sleep(sec: float) -> None:
        clock[0] += sec

    monkeypatch.setattr(ti_mod.time, "monotonic", fake_monotonic)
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


def test_cli_wait_gemini_platform_exit_codes(ti_mod, monkeypatch):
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
# 5. Resilient Runner Impersonation (Cold-Project IAM Replica Lag Protection)
# ---------------------------------------------------------------------------


class _FakeTransportResponse:
    def __init__(self, status: int, payload: dict[str, Any] | str) -> None:
        self.status = status
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        self.data = raw.encode("utf-8")
        self.headers: dict[str, str] = {"Content-Type": "application/json"}


class _StaticRootCredentials:
    """Minimal root credential factory returning a real google.auth.credentials.Credentials."""

    def __new__(cls, token: str = "root-adc-token"):
        from google.auth import credentials as ga_credentials

        class _Impl(ga_credentials.Credentials):
            def __init__(self) -> None:
                super().__init__()
                self.token = token
                self.expiry = dt.datetime.now(dt.UTC).replace(
                    tzinfo=None
                ) + dt.timedelta(hours=1)

            def refresh(self, request: Any) -> None:
                del request

        return _Impl()


def test_impersonate_reuses_fresh_token_and_stays_compatible_with_id_token(
    ti_mod, monkeypatch
):
    import datetime as dt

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
    # IDTokenCredentials enforces isinstance(target_credentials, impersonated_credentials.Credentials)
    id_creds = impersonated_credentials.IDTokenCredentials(
        target_credentials=creds,
        target_audience=ti_mod.DEFAULT_ID_TOKEN_AUDIENCE,
        include_email=True,
    )
    assert id_creds is not None
    assert iam_calls == 1

    # Wrapping in downscoped.Credentials and refreshing immediately must reuse the fresh
    # 3600s runner token instead of hitting a potentially lagging IAM replica a second time.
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

    # Once remaining lifetime drops below the reuse threshold, refresh mints a new IAM token.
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
    ti_mod, monkeypatch, capsys, transient_failure
):
    import datetime as dt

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

    def fake_monotonic() -> float:
        return clock[0]

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock[0] += sec

    def fake_request(url: str, **kwargs: object) -> _FakeTransportResponse:
        del url, kwargs
        nxt = outcomes.pop(0)
        if nxt == "transport_error":
            raise ga_exceptions.TransportError("connection reset by peer")
        return nxt

    monkeypatch.setattr(ti_mod.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(ti_mod.time, "sleep", fake_sleep)
    monkeypatch.setattr("google.auth.transport.requests.Request", lambda: fake_request)

    creds = ti_mod.impersonate(
        _StaticRootCredentials(),
        "harbor-task-runner@proj-lag.iam.gserviceaccount.com",
    )
    # Force expiry below reuse threshold so refresh hits the lagging IAM replica.
    creds.expiry = now_utc + dt.timedelta(seconds=120)
    creds.refresh(fake_request)

    assert creds.token == f"{secret_runner_tok}_recovered"
    assert len(sleeps) == 2
    captured = capsys.readouterr()
    assert secret_runner_tok not in captured.err
    assert secret_runner_tok not in captured.out


@pytest.mark.parametrize("perm_status", [400, 401])
def test_impersonated_refresh_fails_fast_on_permanent_auth_error(
    ti_mod, monkeypatch, perm_status
):
    import datetime as dt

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
    ti_mod, monkeypatch
):
    import datetime as dt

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
    # 20 minutes remaining: below 50m reuse threshold, well above 5m fallback floor.
    fallback_expiry = now_utc + dt.timedelta(seconds=1200)
    creds.expiry = fallback_expiry
    creds.refresh(fake_request)
    assert creds.token == "still-valid-tok"
    assert creds.expiry == fallback_expiry


def test_id_token_retries_transient_iam_replica_lag(ti_mod, monkeypatch):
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

    tok = ti_mod.id_token(object(), "https://example.run.app")
    assert tok == "oidc-id-token-ok"
    assert attempts == 3
    assert len(sleeps) == 2


# ---------------------------------------------------------------------------
# 6. Metadata Route Setup Fail-Fast & Non-Poisoned /etc/hosts
# ---------------------------------------------------------------------------


def _extract_verifier_dockerfile_route_script() -> str:
    """Render the verifier Dockerfile's `printf '%s\\n' ...` block through `/bin/sh`."""
    import re

    dockerfile = (
        REPO_ROOT
        / "skills/create-google-cloud-task/template/tests/resources/Dockerfile"
    ).read_text(encoding="utf-8")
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
    """Run setup-google-cloud-metadata-route.sh with fake ip/getent/curl shims."""
    import subprocess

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
        script_path = (
            REPO_ROOT
            / "skills/create-google-cloud-task/template/environment/scripts/setup-google-cloud-metadata-route.sh"
        )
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
):
    """If `metadata` resolves during container boot, gets ECONNREFUSED, and then crashes,
    /etc/hosts must NOT have cached `metadata`, so missing_dns trips quickly."""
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
):
    """Even if `metadata` keeps resolving to a dead IP that times out (curl rc=28),
    consecutive bridge timeouts fail fast instead of looping 720 iterations."""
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
):
    """While `metadata` is alive bootstrapping IAM (curl rc=7 ECONNREFUSED), the script
    keeps waiting, then populates /etc/hosts and succeeds once HTTP 200 arrives."""
    rc, _, stderr, hosts_text = _run_metadata_route_harness(
        tmp_path,
        variant=variant,
        dns_responses=["172.18.0.2"],
        curl_outcomes=[
            (7, ""),
            (7, ""),
            (7, ""),
            (0, "proj-test"),  # http://${META_IP}/.../project-id
            (0, "proj-test"),  # http://169.254.169.254/.../project-id
            (0, "123456"),  # http://metadata.google.internal/.../numeric-project-id
        ],
        extra_env={"METADATA_DEAD_IP_MAX_TIMEOUTS": "3"},
    )
    assert rc == 0, stderr
    assert "172.18.0.2 metadata" in hosts_text


def test_verifier_test_sh_initializes_meta_ip_across_both_admin_branches():
    """Ensure verifier test.sh initializes META_IP before set -u checks and resolves it
    after setup-google-cloud-metadata-route.sh when ADMIN_AVAILABLE_ROLES is enabled."""

    test_sh = (
        REPO_ROOT / "skills/create-google-cloud-task/template/tests/resources/test.sh"
    )
    proc = subprocess.run(
        ["bash", "-n", str(test_sh)], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr
    text = test_sh.read_text(encoding="utf-8")
    assert '\nMETA_IP=""\n' in text
    assert (
        '/usr/local/bin/setup-google-cloud-metadata-route.sh || true\n  META_IP="$(getent ahostsv4 metadata'
        in text
    )


# ---------------------------------------------------------------------------
# 7. Cold-Project API Key Creation Retry & Secret Hygiene
# ---------------------------------------------------------------------------


def _run_provision_api_key_harness(
    tmp_path: pathlib.Path,
    *,
    bash_call: str,
    create_outcomes: list[tuple[int, dict[str, Any] | str, str]],
    list_outcomes: list[str] | None = None,
    get_key_outcomes: list[tuple[int, str]] | None = None,
) -> dict[str, Any]:
    import subprocess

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

    prov_script = (
        REPO_ROOT
        / "skills/create-google-cloud-task/template/environment/scripts/google-cloud-provision-entrypoint.sh"
    )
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
):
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
    assert f"DEVELOPERKNOWLEDGE_API_KEY={secret_key}" in res["agent_env"] or (
        secret_key in res["agent_env"]
    )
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
):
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
):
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


# ---------------------------------------------------------------------------
# Cold-project runner API bootstrap, fast cleanup exit, and Dockerfile checks
# ---------------------------------------------------------------------------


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
    ti_mod,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    project_id = "benchhub-pool-prod-c9482a96"
    email = f"harbor-task-runner@{project_id}.iam.gserviceaccount.com"
    monkeypatch.setattr(ti_mod.time, "sleep", lambda _s: None)

    class _FakeHostCreds:
        valid = True
        token = "ya29.host-user-token"

        def refresh(self, _req: object) -> None:
            return None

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
            raw_body = req.data.decode("utf-8") if req.data else "{}"
            svc_ids = set(json.loads(raw_body).get("serviceIds", []))
            for required_api in (
                "iam.googleapis.com",
                "iamcredentials.googleapis.com",
                "sts.googleapis.com",
                "cloudresourcemanager.googleapis.com",
                "serviceusage.googleapis.com",
                "apikeys.googleapis.com",
            ):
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

        if url.endswith(":getIamPolicy"):
            return _FakeHTTPResponse(200, {"bindings": [], "etag": "etag1"})

        if url.endswith(":setIamPolicy"):
            return _FakeHTTPResponse(200, {"bindings": [], "etag": "etag2"})

        raise AssertionError(f"Unexpected request: {req.get_method()} {url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    changed = ti_mod.ensure_runner(
        _FakeHostCreds(),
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


def test_cleanup_skips_early_abort_and_admin_token_fallback_does_not_wait(
    ti_mod,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cleanup_sh = (
        REPO_ROOT
        / "skills/create-google-cloud-task/template/environment/scripts/google-cloud-cleanup-entrypoint.sh"
    ).read_text(encoding="utf-8")
    assert "/handoff/provision_env.sh" in cleanup_sh
    assert "if [ ! -f /handoff/.provision_done ]" not in cleanup_sh

    monkeypatch.syspath_prepend(str(TASK_IDENTITY_PATH.parent))
    admin_token_path = (
        REPO_ROOT
        / "skills/create-google-cloud-task/template/environment/scripts/google-cloud-admin-token.py"
    )
    spec = importlib.util.spec_from_file_location("admin_token_mod", admin_token_path)
    assert spec and spec.loader
    admin_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(admin_mod)

    observed_wait: list[bool] = []
    orig_trial_creds = ti_mod.trial_credentials

    def spy_trial_credentials(
        adc_json: str,
        project_id: str,
        runner_setting: str,
        bootstrap: bool = False,
        wait: bool = True,
    ):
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
    del orig_trial_creds


def test_dockerfiles_install_system_python3_and_uv() -> None:
    tmpl = REPO_ROOT / "skills/create-google-cloud-task/template"
    meta_df = (tmpl / "environment/metadata/Dockerfile").read_text(encoding="utf-8")
    env_df = (tmpl / "environment/Dockerfile").read_text(encoding="utf-8")
    ver_df = (tmpl / "tests/resources/Dockerfile").read_text(encoding="utf-8")

    assert "python3" in meta_df and "bundledpythonunix" not in meta_df
    for name, content in (
        ("environment/metadata/Dockerfile", meta_df),
        ("environment/Dockerfile", env_df),
        ("tests/resources/Dockerfile", ver_df),
    ):
        assert "ghcr.io/astral-sh/uv:" in content, (
            f"{name} should copy uv from official image"
        )


@pytest.mark.parametrize(
    ("env_overrides", "expected_inference", "expected_exported"),
    [
        # Nothing set -> inference false, nothing exported to AGENT_ENV_FILE
        ({}, "false", {}),
        # GOOGLE_GENAI_USE_ENTERPRISE wins over GOOGLE_GENAI_USE_VERTEXAI and AGY_ADC_AUTH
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
        # GOOGLE_GENAI_USE_VERTEXAI used only when GOOGLE_GENAI_USE_ENTERPRISE is unset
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
        # AGY_ADC_AUTH fallback when both ENTERPRISE and VERTEXAI are unset
        (
            {"AGY_ADC_AUTH": "true"},
            "true",
            {"AGY_ADC_AUTH": "true", "GOOGLE_GENAI_USE_ENTERPRISE": "true"},
        ),
        # Explicit false must NOT write AGY_ADC_AUTH=false into AGENT_ENV_FILE (agy documents disable as unset)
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
    tmpl = REPO_ROOT / "skills/create-google-cloud-task/template"
    compose_text = (tmpl / "environment/docker-compose.yaml").read_text(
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

    # 1. Verify docker-compose parameter expansion order
    compose_eval = subprocess.run(
        ["bash", "-u", "-c", f'printf "%s" "{expr_lines[0]}"'],
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert compose_eval.stdout == expected_inference

    # 2. Verify google-cloud-provision-entrypoint.sh export_agent_inference_auth_env
    prov_script = tmpl / "environment/scripts/google-cloud-provision-entrypoint.sh"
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
    actual_exported = json.loads(inspect_proc.stdout.strip())
    assert actual_exported == expected_exported
