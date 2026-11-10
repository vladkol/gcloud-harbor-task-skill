#!/usr/bin/env python3
"""Stage 3.2: Antigravity SDK LLM-as-a-Judge Trajectory & Cloud State Analyzer.

Uses Google Antigravity SDK in Standard Mode (Project & Location with ADC)
against Gemini platform (f.k.a. "Vertex AI") (`gemini-4-argon` with `ThinkingLevel.LOW`).
Runs as the unprivileged `judge` Linux user (`uid=1001`):
- OS-level read-only access to `/tests/instruction.md`, `/tests/rubric.md`,
  `/logs/agent/`, `/workspace/`, and `/handoff/`.
- OS-level write access to `/judge_workspace` (and `/home/judge`).
- Read-only `gcloud` CLI access via metadata server locked to JUDGE_AVAILABLE_ROLES.
- Produces:
  1. `judge_report.json` (structured verdict, criteria scores, and token usage)
  2. `judge_trajectory.json` (full judge tool-call trajectory and per-step token usage)
  3. `trajectory_analysis.md` (narrative markdown report covering the problem,
     obstacles faced, discoveries made, tools & techniques used, result, and
     judge token usage)
- Retries transient model-API failures. The SDK retries 429/503 responses on its
  own, but a dropped connection (for example an HTTP/2 GOAWAY with
  `server_shutting_down`) ends the session with a terminal error, so the whole
  judge session is restarted with exponential backoff, for up to
  `JUDGE_RETRY_MAX_WAIT_SEC` seconds of total waiting (default 180).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import re
import sys
import urllib.request
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

from google.antigravity import (  # ty: ignore[unresolved-import]
    Agent,
    CapabilitiesConfig,
    LocalAgentConfig,
    ModelAPIRetryConfig,
    RetryConfig,
    ThinkingLevel,
)
from google.antigravity.hooks import policy  # ty: ignore[unresolved-import]
from google.antigravity.types import (  # ty: ignore[unresolved-import]
    StepSource,
    StepStatus,
)
from pydantic import BaseModel, Field, field_validator, model_validator


def _coerce_str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return "\n".join(
            f"- {item}" if not str(item).startswith("-") else str(item) for item in v
        )
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


class CriterionScore(BaseModel):
    name: str
    score: float = Field(ge=0.0, le=1.0)
    weight: float = Field(default=1.0, ge=0.0)
    reasoning: str = ""

    @field_validator("name", "reasoning", mode="before")
    @classmethod
    def _validate_str(cls, v: Any) -> str:
        return _coerce_str(v)


class TrajectoryNarrative(BaseModel):
    problem: str = ""
    obstacles_faced: str = ""
    discoveries_made: str = ""
    tools_and_techniques: str = ""
    result: str = ""

    @field_validator(
        "problem",
        "obstacles_faced",
        "discoveries_made",
        "tools_and_techniques",
        "result",
        mode="before",
    )
    @classmethod
    def _validate_str(cls, v: Any) -> str:
        return _coerce_str(v)


class JudgeTokenUsage(BaseModel):
    prompt_token_count: int = 0
    cached_content_token_count: int = 0
    candidates_token_count: int = 0
    thoughts_token_count: int = 0
    total_token_count: int = 0
    n_model_steps: int = 0
    n_attempts: int = 1


class JudgeVerdict(BaseModel):
    judge_score: float = Field(ge=0.0, le=1.0)
    passed: bool = False
    summary: str = ""
    criteria: list[CriterionScore] = Field(default_factory=list)
    trajectory_analysis: TrajectoryNarrative = Field(
        default_factory=TrajectoryNarrative
    )
    token_usage: JudgeTokenUsage = Field(default_factory=JudgeTokenUsage)
    # The `harbor run` command line and non-secret environment of this trial
    # (/handoff/run_context.json from cloud_build_runner.py), if available.
    run_context: dict[str, Any] | None = None

    @field_validator("summary", mode="before")
    @classmethod
    def _validate_summary(cls, v: Any) -> str:
        return _coerce_str(v)

    @model_validator(mode="before")
    @classmethod
    def _default_passed(cls, data: Any) -> Any:
        if isinstance(data, dict) and "passed" not in data and "judge_score" in data:
            try:
                data = dict(data)
                data["passed"] = float(data["judge_score"]) >= 0.7
            except (TypeError, ValueError):
                pass
        return data


def _fetch_project_from_metadata() -> str:
    req = urllib.request.Request(
        "http://metadata.google.internal/computeMetadata/v1/project/project-id",
        headers={"Metadata-Flavor": "Google"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.read().decode("utf-8").strip()


# Bound per-request SDK retries so an internal 429/503 loop cannot sleep for
# more than ~30s before yielding control to the outer session retry loop.
_SDK_API_MAX_RETRIES = 6

# Failures worth retrying. Some never reach an HTTP status: an HTTP/2 GOAWAY
# ("server_shutting_down") drops the connection mid-request, and the SDK reports
# it as a terminal error instead of retrying it.
_TRANSIENT_ERROR_RE = re.compile(
    r"GOAWAY|server_shutting_down|\bUNAVAILABLE\b|Service Unavailable"
    r"|RESOURCE_EXHAUSTED|Too Many Requests|Bad Gateway|Gateway Timeout"
    r"|(?:status|code|error|HTTP)[^0-9\n]{0,10}(?:429|500|502|503|504)\b"
    r"|connection (?:reset|refused|closed)|broken pipe|unexpected EOF"
    r"|deadline exceeded|timed out|timeout|stream was interrupted",
    re.IGNORECASE,
)

_T = TypeVar("_T")


def _is_transient_error(exc: BaseException) -> bool:
    """True if `exc`, or any exception in its cause/context chain, looks transient."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, TimeoutError) or _TRANSIENT_ERROR_RE.search(
            str(current)
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def _retry_delays(
    max_total_wait: float,
    initial: float = 5.0,
    multiplier: float = 2.0,
    cap: float = 60.0,
    jitter: float = 0.2,
    rng: Callable[[], float] = random.random,
) -> list[float]:
    """Exponential backoff delays (with +/- `jitter` fraction) that sum to `max_total_wait`."""
    delays: list[float] = []
    total = 0.0
    n = 0
    while total < max_total_wait:
        base = min(cap, initial * multiplier**n)
        delay = base * (1.0 + jitter * (2.0 * rng() - 1.0))
        delay = min(max(delay, 0.0), max_total_wait - total)
        if delay <= 0.0:
            break
        delays.append(delay)
        total += delay
        n += 1
    return delays


async def _retry_transient(
    fn: Callable[[int], Awaitable[_T]],
    max_total_wait: float,
    attempt_timeout: float = 0.0,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    jitter: float = 0.2,
    rng: Callable[[], float] = random.random,
) -> tuple[_T, int]:
    """Calls `fn(attempt)` until it succeeds, retrying transient errors with backoff.

    Non-transient errors are raised immediately. Transient errors (including a
    stalled attempt that exceeds `attempt_timeout` seconds) are raised once the
    total waiting time would exceed `max_total_wait` seconds.
    Returns `(result, attempts)`.
    """
    delays = iter(_retry_delays(max_total_wait, jitter=jitter, rng=rng))
    attempt = 0
    while True:
        attempt += 1
        try:
            coro = fn(attempt)
            if attempt_timeout > 0.0:
                res = await asyncio.wait_for(coro, timeout=attempt_timeout)
            else:
                res = await coro
            return res, attempt
        except Exception as exc:
            if not _is_transient_error(exc):
                raise
            delay = next(delays, None)
            if delay is None:
                raise
            err_desc = str(exc) or type(exc).__name__
            print(
                f"[Stage 3.2] Judge attempt {attempt} failed with a transient error; "
                f"retrying in {delay:.1f}s: {err_desc}",
                flush=True,
            )
            await sleep(delay)


def _env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, "") or default))
    except ValueError:
        return default


def _extract_json_verdict(text: str) -> JudgeVerdict:
    decoder = json.JSONDecoder(strict=False)
    start_positions: list[int] = []
    seen_positions: set[int] = set()

    # 1. Prioritize `{` immediately following ```json or ``` fences (last to first).
    for match in reversed(
        list(re.finditer(r"```(?:json)?\s*\{", text, flags=re.IGNORECASE))
    ):
        brace_pos = match.end() - 1
        if brace_pos not in seen_positions:
            seen_positions.add(brace_pos)
            start_positions.append(brace_pos)

    # 2. Try every `{` in reverse order using a balanced JSON parser.
    for match in reversed(list(re.finditer(r"\{", text))):
        brace_pos = match.start()
        if brace_pos not in seen_positions:
            seen_positions.add(brace_pos)
            start_positions.append(brace_pos)

    last_err: Exception | None = None
    for pos in start_positions:
        try:
            data, _ = decoder.raw_decode(text, pos)
            if isinstance(data, dict) and "judge_score" in data:
                return JudgeVerdict.model_validate(data)
        except (json.JSONDecodeError, ValueError) as exc:
            last_err = exc

    detail = f" (last error: {last_err})" if last_err else ""
    raise ValueError(
        f"Could not parse JudgeVerdict JSON from response{detail}: {text[-500:]}"
    )


def _resolve_instruction_path(preferred: Path) -> Path | None:
    for candidate in (preferred, Path("/handoff/instruction.md")):
        if candidate.exists():
            return candidate
    return None


RUN_CONTEXT_PATH = Path("/handoff/run_context.json")


def _load_run_context(path: Path = RUN_CONTEXT_PATH) -> dict[str, Any] | None:
    """Return the trial's run context (harbor command line + non-secret env), if any."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _render_run_context_md(run_context: dict[str, Any] | None) -> list[str]:
    """Markdown section with the exact harbor command line and non-secret environment."""
    lines = ["", "## Run Configuration", ""]
    if not run_context:
        return [*lines, "Not recorded (no `/handoff/run_context.json`).", ""]
    command = str(run_context.get("harbor_command", "")).strip()
    if command:
        lines += ["Harbor command:", "", "```bash", command, "```", ""]
    env = run_context.get("env")
    if isinstance(env, dict) and env:
        lines += ["| Environment variable | Value |", "| :--- | :--- |"]
        for key in sorted(env):
            value = str(env[key]).replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{key}` | `{value}` |")
        lines.append("")
    extra = {k: v for k, v in run_context.items() if k not in ("harbor_command", "env")}
    if extra:
        lines += [
            "Other run details:",
            "",
            "```json",
            json.dumps(extra, indent=2),
            "```",
            "",
        ]
    return lines


def _render_trajectory_analysis_md(
    verdict: JudgeVerdict,
    model_name: str,
    existing_md: str | None = None,
) -> str:
    """Render trajectory_analysis.md with problem, obstacles, discoveries, tools, result, and token usage."""
    na = verdict.trajectory_analysis
    usage = verdict.token_usage

    if existing_md and existing_md.strip():
        base_md = existing_md.strip()
    else:
        sections = [
            "# Agent Trajectory & Evaluation Analysis",
            "",
            f"- **Judge Score**: `{verdict.judge_score:.2f}` (`passed={verdict.passed}`)",
            f"- **Judge Model**: `{model_name}`",
            f"- **Executive Summary**: {verdict.summary}",
            "",
            "## 1. Problem Overview",
            na.problem.strip() or verdict.summary,
            "",
            "## 2. Obstacles Faced",
            na.obstacles_faced.strip() or "See criterion breakdown below.",
            "",
            "## 3. Discoveries Made",
            na.discoveries_made.strip() or "See criterion breakdown below.",
            "",
            "## 4. Tools & Techniques Used",
            na.tools_and_techniques.strip() or "See criterion breakdown below.",
            "",
            "## 5. Final Result",
            na.result.strip() or verdict.summary,
        ]
        base_md = "\n".join(sections)

    criteria_lines = [
        "",
        "## Evaluation Criteria Breakdown",
        "",
        "| Criterion | Weight | Score | Reasoning |",
        "| :--- | :---: | :---: | :--- |",
    ]
    for c in verdict.criteria:
        safe_reason = c.reasoning.replace("\n", " ").replace("|", "\\|")
        criteria_lines.append(
            f"| {c.name} | {c.weight:.2f} | {c.score:.2f} | {safe_reason} |"
        )

    token_lines = [
        "",
        "## Judge Token Usage",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Judge Model | `{model_name}` |",
        f"| Model Steps | {usage.n_model_steps:,} |",
        f"| Attempts | {usage.n_attempts:,} |",
        f"| Input Tokens (Prompt) | {usage.prompt_token_count:,} |",
        f"| Cached Input Tokens | {usage.cached_content_token_count:,} |",
        f"| Output Tokens (Candidates) | {usage.candidates_token_count:,} |",
        f"| Thinking Tokens (Thoughts) | {usage.thoughts_token_count:,} |",
        f"| **Total Tokens** | **{usage.total_token_count:,}** |",
        "",
    ]

    full_md = base_md
    if "## Run Configuration" not in full_md:
        full_md += "\n" + "\n".join(_render_run_context_md(verdict.run_context))
    if "## Evaluation Criteria Breakdown" not in full_md and verdict.criteria:
        full_md += "\n" + "\n".join(criteria_lines)
    if "## Judge Token Usage" not in full_md:
        full_md += "\n" + "\n".join(token_lines)
    return full_md.rstrip() + "\n"


async def run_judge(
    rubric_path: Path,
    instruction_path: Path,
    artifacts_dir: Path,
    judge_workspace: Path,
    report_path: Path,
    judge_trajectory_path: Path,
    analysis_path: Path,
) -> JudgeVerdict:
    logging.getLogger().setLevel(logging.ERROR)

    judge_workspace.mkdir(parents=True, exist_ok=True)
    os.chdir(judge_workspace)

    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    if not project_id:
        project_id = _fetch_project_from_metadata()
        os.environ["GOOGLE_CLOUD_PROJECT"] = project_id

    location = os.environ.get("GOOGLE_CLOUD_LOCATION", "global").strip() or "global"
    os.environ["GOOGLE_CLOUD_LOCATION"] = location
    os.environ.setdefault("GCE_METADATA_HOST", "metadata.google.internal")
    os.environ["GOOGLE_GENAI_USE_ENTERPRISE"] = "true"
    os.environ["AGY_ADC_AUTH"] = "true"

    model_name = (
        os.environ.get("JUDGE_MODEL", "gemini-4-argon").strip() or "gemini-4-argon"
    ).split("/")[-1]

    thinking_map = {
        "minimal": ThinkingLevel.MINIMAL,
        "low": ThinkingLevel.LOW,
        "medium": ThinkingLevel.MEDIUM,
        "high": ThinkingLevel.HIGH,
    }
    thinking_raw = os.environ.get("JUDGE_THINKING_LEVEL", "low").strip().lower()
    thinking_level = thinking_map.get(thinking_raw, ThinkingLevel.LOW)

    rubric_text = rubric_path.read_text(encoding="utf-8")
    resolved_instruction = _resolve_instruction_path(instruction_path)
    instruction_location = (
        str(resolved_instruction) if resolved_instruction else "Not provided"
    )

    system_instructions = (
        "You are an expert Google Cloud evaluation judge (LLM-as-a-Judge). "
        "You are running as the unprivileged `judge` user with read-only access to "
        "the task instruction (`/tests/instruction.md`), the agent trajectory (`/logs/agent/`), "
        "collected agent workspace files (`/workspace/`), and pre-provisioned handoff files (`/handoff/`). "
        "You have a writable scratch directory at `/judge_workspace` and read-only (`roles/viewer`) "
        "`gcloud` CLI access to the live Google Cloud project. "
        "Never attempt to modify `/tests`, `/logs/agent`, `/workspace`, `/handoff`, or any cloud resources."
    )

    prompt = f"""Evaluate the agent's performance on this Google Cloud task.

### Environment & File Locations
- Google Cloud Project ID: `{project_id}`
- Original Task Instructions (read-only): `{instruction_location}`
- Agent Logs & ATIF Trajectory Directory (read-only): `/logs/agent/` (e.g. `/logs/agent/trajectory.json` or `/logs/agent/oracle.txt`)
- Pre-provisioned Resource Info (read-only): `/handoff/resources.txt` (also at `/workspace/resources.txt`)
- Pre-provisioned Env Vars (read-only): `/handoff/agent_env.sh`
- Collected Agent Workspace Files (read-only): `/workspace/`
- Your Writable Scratch Directory: `{judge_workspace}`

### Task Evaluation Rubric
{rubric_text}

### Instructions
1. Read the original task instructions at `{instruction_location}` and inspect `/handoff/resources.txt`, `/handoff/agent_env.sh`, `/logs/agent/`, and `/workspace/`.
2. You may run `gcloud` CLI commands (or write helper scripts in `{judge_workspace}`) to inspect live cloud state.
3. Conclude your response with a single JSON code block (` ```json ... ``` `) with the exact schema:
```json
{{
  "judge_score": <float between 0.0 and 1.0>,
  "passed": <true or false>,
  "summary": "<concise overall explanation>",
  "trajectory_analysis": {{
    "problem": "<detailed description of the problem and goal the agent had to solve>",
    "obstacles_faced": "<what obstacles, errors, misconfigurations, or permission barriers the agent encountered>",
    "discoveries_made": "<what key findings, resources, logs, tracebacks, or settings the agent discovered and how>",
    "tools_and_techniques": "<what CLI commands, APIs, flags, scripts, and debugging techniques the agent used>",
    "result": "<what the final cloud and workspace state was and why the agent succeeded or failed>"
  }},
  "criteria": [
    {{
      "name": "<criterion name>",
      "weight": <float weight, e.g. 0.25>,
      "score": <float between 0.0 and 1.0>,
      "reasoning": "<specific evidence from trajectory/cloud state>"
    }}
  ]
}}
```
"""

    workspaces = [
        str(p)
        for p in (
            judge_workspace,
            Path("/workspace"),
            Path("/logs/agent"),
            Path("/handoff"),
            Path("/tests"),
            artifacts_dir,
        )
        if p.exists()
    ]

    retry_config = RetryConfig(
        api_retry=ModelAPIRetryConfig(
            max_retries=_SDK_API_MAX_RETRIES,
            initial_sleep_duration_ms=1000,
            exponential_multiplier=1.5,
        )
    )
    max_retry_wait = _env_float("JUDGE_RETRY_MAX_WAIT_SEC", 180.0)
    attempt_timeout = _env_float("JUDGE_ATTEMPT_TIMEOUT_SEC", 1200.0)

    token_usage = JudgeTokenUsage()
    failed_attempts: list[dict[str, Any]] = []

    print(
        f"[Stage 3.2] Running Antigravity SDK Judge (user={os.environ.get('USER', 'unknown')}, "
        f"uid={os.getuid()}, model={model_name}, thinking_level={thinking_level.value}, "
        f"project={project_id}, location={location}, "
        f"attempt_timeout={attempt_timeout:.0f}s, retry_max_wait={max_retry_wait:.0f}s)...",
        flush=True,
    )

    async def _judge_session(attempt: int) -> tuple[str, list[dict[str, Any]]]:
        # Each attempt starts a fresh session: a terminal SDK error cannot be resumed.
        config = LocalAgentConfig(
            model=model_name,
            vertex=True,
            project=project_id,
            location=location,
            system_instructions=system_instructions,
            capabilities=CapabilitiesConfig(),
            policies=[policy.allow_all()],
            retry_config=retry_config,
            workspaces=workspaces,
            save_dir=str(judge_workspace / ".ag_session" / f"attempt-{attempt}"),
            app_data_dir=str(judge_workspace / ".ag_appdata" / f"attempt-{attempt}"),
        ).eval(thinking_level=thinking_level)

        steps_log: list[dict[str, Any]] = []
        final_message = ""

        async def _drain_turn() -> None:
            nonlocal final_message
            async for step in agent.conversation.receive_steps():
                if step.status != StepStatus.DONE:
                    continue
                if step.source == StepSource.USER:
                    continue

                entry: dict[str, Any] = {
                    "step_id": len(steps_log) + 1,
                    "source": "agent" if step.source == StepSource.MODEL else "system",
                    "message": step.content or "",
                }
                if step.source == StepSource.MODEL:
                    token_usage.n_model_steps += 1
                    if step.thinking:
                        entry["thinking"] = step.thinking
                    if step.tool_calls:
                        entry["tool_calls"] = [
                            {
                                "id": tc.id,
                                "name": tc.name,
                                "args": tc.args or {},
                                "output": getattr(tc, "output", None),
                            }
                            for tc in step.tool_calls
                        ]
                    if step.content:
                        final_message = step.content
                steps_log.append(entry)

        try:
            async with Agent(config) as agent:
                try:
                    await agent.conversation.send(prompt)
                    await _drain_turn()
                    try:
                        _extract_json_verdict(final_message)
                    except ValueError as parse_err:
                        await agent.conversation.send(
                            f"Your response could not be parsed as a valid JudgeVerdict JSON object "
                            f"({parse_err}). Please output ONLY a single valid ```json ... ``` block "
                            f"matching the required schema with properly escaped strings."
                        )
                        await _drain_turn()
                finally:
                    # Tokens spent on failed attempts are still billed: accumulate.
                    total_um = getattr(agent.conversation, "total_usage", None)
                    if total_um is not None:
                        token_usage.prompt_token_count += (
                            total_um.prompt_token_count or 0
                        )
                        token_usage.cached_content_token_count += (
                            total_um.cached_content_token_count or 0
                        )
                        token_usage.candidates_token_count += (
                            total_um.candidates_token_count or 0
                        )
                        token_usage.thoughts_token_count += (
                            total_um.thoughts_token_count or 0
                        )
                        token_usage.total_token_count += total_um.total_token_count or 0
        except Exception as exc:
            failed_attempts.append(
                {
                    "attempt": attempt,
                    "error": str(exc) or type(exc).__name__,
                    "n_steps": len(steps_log),
                }
            )
            raise
        return final_message, steps_log

    (final_message, steps_log), attempts = await _retry_transient(
        _judge_session,
        max_total_wait=max_retry_wait,
        attempt_timeout=attempt_timeout,
    )
    token_usage.n_attempts = attempts

    judge_trajectory_path.parent.mkdir(parents=True, exist_ok=True)
    judge_trajectory_path.write_text(
        _redact_tokens(
            json.dumps(
                {
                    "model": model_name,
                    "token_usage": token_usage.model_dump(),
                    "failed_attempts": failed_attempts,
                    "steps": steps_log,
                },
                indent=2,
            )
        )
    )

    verdict = _extract_json_verdict(final_message)
    verdict.token_usage = token_usage
    verdict.run_context = _load_run_context()

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(_redact_tokens(verdict.model_dump_json(indent=2)))

    existing_md = (
        analysis_path.read_text(encoding="utf-8") if analysis_path.exists() else None
    )
    rendered_md = _render_trajectory_analysis_md(verdict, model_name, existing_md)
    analysis_path.parent.mkdir(parents=True, exist_ok=True)
    analysis_path.write_text(_redact_tokens(rendered_md), encoding="utf-8")

    print(
        f"[Stage 3.2] Judge verdict: score={verdict.judge_score:.2f}, "
        f"passed={verdict.passed} ({verdict.summary})"
    )
    print(
        f"[Stage 3.2] Judge token usage: total={token_usage.total_token_count:,} "
        f"(input={token_usage.prompt_token_count:,}, "
        f"cached={token_usage.cached_content_token_count:,}, "
        f"output={token_usage.candidates_token_count:,}, "
        f"thoughts={token_usage.thoughts_token_count:,}, "
        f"steps={token_usage.n_model_steps}, attempts={token_usage.n_attempts})"
    )
    return verdict


def _redact_tokens(text: str) -> str:
    """Redact Google OAuth2 access tokens before persisting judge artifacts."""
    return re.sub(r"ya29\.[A-Za-z0-9._-]+", "ya29.[REDACTED]", text)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Antigravity SDK LLM-as-a-Judge")
    parser.add_argument(
        "--rubric",
        type=Path,
        default=Path("/tests/rubric.md"),
        help="Path to rubric markdown file",
    )
    parser.add_argument(
        "--instruction",
        type=Path,
        default=Path("/tests/instruction.md"),
        help="Path to original task instruction.md file",
    )
    parser.add_argument(
        "--artifacts-dir",
        type=Path,
        default=Path("/logs/artifacts"),
        help="Path to collected artifacts directory",
    )
    parser.add_argument(
        "--judge-workspace",
        type=Path,
        default=Path("/judge_workspace"),
        help="Writable workspace directory for the judge user",
    )
    parser.add_argument(
        "--report-path",
        type=Path,
        default=Path("/judge_workspace/judge_report.json"),
        help="Path to write structured judge report JSON",
    )
    parser.add_argument(
        "--trajectory-path",
        type=Path,
        default=Path("/judge_workspace/judge_trajectory.json"),
        help="Path to write judge trajectory JSON",
    )
    parser.add_argument(
        "--analysis-path",
        type=Path,
        default=Path("/judge_workspace/trajectory_analysis.md"),
        help="Path to write narrative trajectory_analysis.md markdown file",
    )
    args = parser.parse_args()

    try:
        asyncio.run(
            run_judge(
                rubric_path=args.rubric,
                instruction_path=args.instruction,
                artifacts_dir=args.artifacts_dir,
                judge_workspace=args.judge_workspace,
                report_path=args.report_path,
                judge_trajectory_path=args.trajectory_path,
                analysis_path=args.analysis_path,
            )
        )
    except Exception as exc:
        print(
            _redact_tokens(f"[Stage 3.2] Judge failed with error: {exc}"),
            file=sys.stderr,
        )
        fallback = JudgeVerdict(
            judge_score=0.0,
            passed=False,
            summary=f"Judge execution error: {exc}",
            criteria=[],
            run_context=_load_run_context(),
        )
        args.report_path.parent.mkdir(parents=True, exist_ok=True)
        args.report_path.write_text(_redact_tokens(fallback.model_dump_json(indent=2)))
        args.analysis_path.parent.mkdir(parents=True, exist_ok=True)
        args.analysis_path.write_text(
            _redact_tokens(
                f"# Agent Trajectory & Evaluation Analysis\n\nJudge execution error: `{exc}`\n"
                + "\n".join(_render_run_context_md(fallback.run_context))
                + "\n"
            ),
            encoding="utf-8",
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
