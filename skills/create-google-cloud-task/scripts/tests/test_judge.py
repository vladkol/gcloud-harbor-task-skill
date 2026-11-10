"""TDD unit tests for Stage 3.2 LLM-as-a-Judge helpers in judge.py."""

from __future__ import annotations

import asyncio
import pathlib

import judge
import pytest


@pytest.mark.parametrize(
    ("raw_text", "expected_score", "expected_passed", "expected_summary"),
    [
        pytest.param(
            'Analysis complete.\n```json\n{"judge_score": 0.85, "summary": "Good fix"}\n```',
            0.85,
            True,
            "Good fix",
            id="fenced-json-auto-passed-true",
        ),
        pytest.param(
            'Earlier snippet: {"not_a_verdict": 1}\nFinal answer:\n{"judge_score": 0.4, "summary": "Incomplete"}',
            0.4,
            False,
            "Incomplete",
            id="unfenced-json-skips-non-verdict-braces-and-auto-passed-false",
        ),
        pytest.param(
            '```json\n{"judge_score": 0.9, "passed": false, "summary": ["Bullet 1", "- Bullet 2"]}\n```',
            0.9,
            False,
            "- Bullet 1\n- Bullet 2",
            id="explicit-passed-preserved-and-list-coerced-to-bullets",
        ),
        pytest.param(
            'Draft:\n```json\n{"judge_score": 0.2, "summary": "Draft"}\n```\nRevised:\n```json\n{"judge_score": 1.0, "summary": "Final"}\n```',
            1.0,
            True,
            "Final",
            id="prefers-last-fenced-verdict-block",
        ),
    ],
)
def test_extract_json_verdict_and_model_validators(
    raw_text: str,
    expected_score: float,
    expected_passed: bool,
    expected_summary: str,
) -> None:
    verdict = judge._extract_json_verdict(raw_text)
    assert verdict.judge_score == pytest.approx(expected_score)
    assert verdict.passed is expected_passed
    assert verdict.summary == expected_summary


@pytest.mark.parametrize(
    "invalid_text",
    [
        "No JSON anywhere in this output.",
        '```json\n{"wrong_schema": true}\n```',
        '```json\n{"judge_score": 1.5}\n```',
    ],
)
def test_extract_json_verdict_rejects_missing_or_out_of_range_payload(
    invalid_text: str,
) -> None:
    with pytest.raises(ValueError, match="JudgeVerdict"):
        judge._extract_json_verdict(invalid_text)


def _chained_transient() -> BaseException:
    outer = RuntimeError("Session terminated")
    outer.__cause__ = RuntimeError("connection reset by peer")
    return outer


def _chained_permanent() -> BaseException:
    outer = RuntimeError("Session terminated")
    outer.__cause__ = ValueError("Malformed prompt")
    return outer


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (RuntimeError("HTTP/2 GOAWAY: server_shutting_down"), True),
        (RuntimeError("status: 503 UNAVAILABLE"), True),
        (RuntimeError("HTTP 429 RESOURCE_EXHAUSTED"), True),
        (TimeoutError(), True),
        (_chained_transient(), True),
        (_chained_permanent(), False),
        (ValueError("Invalid argument: unknown model name"), False),
        (PermissionError("403 PERMISSION_DENIED on resource"), False),
    ],
)
def test_is_transient_error_classification(exc: BaseException, expected: bool) -> None:
    assert judge._is_transient_error(exc) is expected


def test_retry_transient_recovers_and_enforces_attempt_timeout_and_budget() -> None:
    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    # 1. Transient failure followed by stalled attempt (exceeding attempt_timeout), then success
    async def flaky_fn(attempt: int) -> str:
        if attempt == 1:
            raise RuntimeError("503 Service Unavailable")
        if attempt == 2:
            await asyncio.sleep(5.0)
            return "unreachable"
        return "ok-verdict"

    result, attempts = asyncio.run(
        judge._retry_transient(
            flaky_fn,
            max_total_wait=30.0,
            attempt_timeout=0.02,
            sleep=fake_sleep,
            jitter=0.0,
        )
    )
    assert result == "ok-verdict"
    assert attempts == 3
    assert sleeps == [5.0, 10.0]

    # 2. Permanent error fails immediately on attempt 1 without sleeping
    sleeps.clear()

    async def permanent_fn(_attempt: int) -> str:
        raise ValueError("Invalid schema")

    with pytest.raises(ValueError, match="Invalid schema"):
        asyncio.run(
            judge._retry_transient(
                permanent_fn,
                max_total_wait=30.0,
                sleep=fake_sleep,
                jitter=0.0,
            )
        )
    assert sleeps == []


def test_render_trajectory_analysis_md_includes_run_context_criteria_and_tokens() -> (
    None
):
    verdict = judge.JudgeVerdict(
        judge_score=0.95,
        passed=True,
        summary="Resolved Cloud Run outage.",
        criteria=[
            judge.CriterionScore(
                name="Root cause",
                weight=0.5,
                score=1.0,
                reasoning="Found broken IAM | fixed binding",
            )
        ],
        token_usage=judge.JudgeTokenUsage(
            prompt_token_count=1200,
            candidates_token_count=300,
            thoughts_token_count=100,
            total_token_count=1600,
            n_model_steps=4,
            n_attempts=1,
        ),
        run_context={
            "harbor_command": "harbor run -a antigravity-cli -m gemini-4-argon-medium",
            "env": {"AGY_ADC_AUTH": "true", "PIPE_VAR": "a|b"},
            "sandbox_project": "sb-1",
        },
    )
    md = judge._render_trajectory_analysis_md(verdict, "gemini-4-argon")
    assert "## Run Configuration" in md
    assert "harbor run -a antigravity-cli -m gemini-4-argon-medium" in md
    assert "| `PIPE_VAR` | `a\\|b` |" in md
    assert '"sandbox_project": "sb-1"' in md
    assert "## Evaluation Criteria Breakdown" in md
    assert "Found broken IAM \\| fixed binding" in md
    assert "## Judge Token Usage" in md
    assert "**1,600**" in md

    # Idempotence: passing already-rendered markdown does not duplicate sections
    re_rendered = judge._render_trajectory_analysis_md(
        verdict, "gemini-4-argon", existing_md=md
    )
    assert re_rendered.count("## Run Configuration") == 1
    assert re_rendered.count("## Evaluation Criteria Breakdown") == 1
    assert re_rendered.count("## Judge Token Usage") == 1


@pytest.mark.parametrize(
    ("raw_text", "expected_text"),
    [
        (
            "Bearer ya29.a0AfB_byC-123.456_xyz end",
            "Bearer ya29.[REDACTED] end",
        ),
        (
            '{"stdout": "ya29.tok_one\\nya29.tok.two-2"}',
            '{"stdout": "ya29.[REDACTED]\\nya29.[REDACTED]"}',
        ),
        (
            "No OAuth token here (prefix ya29 without dot)",
            "No OAuth token here (prefix ya29 without dot)",
        ),
    ],
)
def test_redact_tokens_scrubs_oauth_access_tokens(
    raw_text: str, expected_text: str
) -> None:
    assert judge._redact_tokens(raw_text) == expected_text


def test_judge_main_error_path_redacts_oauth_tokens_in_fallback_artifacts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    rubric = tmp_path / "rubric.md"
    rubric.write_text("# Rubric\n", encoding="utf-8")
    report = tmp_path / "judge_report.json"
    traj = tmp_path / "judge_trajectory.json"
    analysis = tmp_path / "trajectory_analysis.md"
    leaked_tok = "ya29.c.JUDGE_LEAKED_SECRET_TOKEN_987"

    async def boom(**_kw: object) -> judge.JudgeVerdict:
        raise RuntimeError(f"Auth header failed: Authorization: Bearer {leaked_tok}")

    monkeypatch.setattr(judge, "run_judge", boom)
    monkeypatch.setattr(judge, "_load_run_context", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "sys.argv",
        [
            "judge.py",
            "--rubric",
            str(rubric),
            "--judge-workspace",
            str(tmp_path / "ws"),
            "--report-path",
            str(report),
            "--trajectory-path",
            str(traj),
            "--analysis-path",
            str(analysis),
        ],
    )
    with pytest.raises(SystemExit) as exc_info:
        judge.main()
    assert exc_info.value.code == 1
    assert leaked_tok not in report.read_text(encoding="utf-8")
    assert "ya29.[REDACTED]" in report.read_text(encoding="utf-8")
    assert leaked_tok not in analysis.read_text(encoding="utf-8")
    assert "ya29.[REDACTED]" in analysis.read_text(encoding="utf-8")
