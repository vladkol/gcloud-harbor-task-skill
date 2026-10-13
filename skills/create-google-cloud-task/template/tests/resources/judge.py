#!/usr/bin/env python3
"""Stage 3.2: Antigravity SDK LLM-as-a-Judge Trajectory & Cloud State Analyzer.

Uses Google Antigravity SDK in Standard Mode (Project & Location with ADC)
against Gemini in Agent Platform (`gemini-3.8-flash` with `ThinkingLevel.LOW`).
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
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

from google.antigravity import (  # ty: ignore[unresolved-import]
    Agent,
    CapabilitiesConfig,
    LocalAgentConfig,
    ThinkingLevel,
)
from google.antigravity.hooks import policy  # ty: ignore[unresolved-import]
from google.antigravity.types import (  # ty: ignore[unresolved-import]
    StepSource,
    StepStatus,
)
from pydantic import BaseModel, Field


class CriterionScore(BaseModel):
    name: str
    score: float = Field(ge=0.0, le=1.0)
    weight: float = Field(default=1.0, ge=0.0)
    reasoning: str


class TrajectoryNarrative(BaseModel):
    problem: str = ""
    obstacles_faced: str = ""
    discoveries_made: str = ""
    tools_and_techniques: str = ""
    result: str = ""


class JudgeTokenUsage(BaseModel):
    prompt_token_count: int = 0
    cached_content_token_count: int = 0
    candidates_token_count: int = 0
    thoughts_token_count: int = 0
    total_token_count: int = 0
    n_model_steps: int = 0


class JudgeVerdict(BaseModel):
    judge_score: float = Field(ge=0.0, le=1.0)
    passed: bool
    summary: str
    criteria: list[CriterionScore] = Field(default_factory=list)
    trajectory_analysis: TrajectoryNarrative = Field(
        default_factory=TrajectoryNarrative
    )
    token_usage: JudgeTokenUsage = Field(default_factory=JudgeTokenUsage)


def _fetch_project_from_metadata() -> str:
    req = urllib.request.Request(
        "http://metadata.google.internal/computeMetadata/v1/project/project-id",
        headers={"Metadata-Flavor": "Google"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.read().decode("utf-8").strip()


def _extract_json_verdict(text: str) -> JudgeVerdict:
    # Try fenced ```json ... ``` blocks first (from last to first)
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    candidates = list(reversed(fenced))

    # Fallback: outermost JSON object in text
    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
        candidates.append(text[first_brace : last_brace + 1])

    for raw in candidates:
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and "judge_score" in data:
                return JudgeVerdict.model_validate(data)
        except Exception:
            continue

    raise ValueError(f"Could not parse JudgeVerdict JSON from response: {text[-500:]}")


def _resolve_instruction_path(preferred: Path) -> Path | None:
    for candidate in (preferred, Path("/handoff/instruction.md")):
        if candidate.exists():
            return candidate
    return None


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
        f"| Input Tokens (Prompt) | {usage.prompt_token_count:,} |",
        f"| Cached Input Tokens | {usage.cached_content_token_count:,} |",
        f"| Output Tokens (Candidates) | {usage.candidates_token_count:,} |",
        f"| Thinking Tokens (Thoughts) | {usage.thoughts_token_count:,} |",
        f"| **Total Tokens** | **{usage.total_token_count:,}** |",
        "",
    ]

    full_md = base_md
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
        os.environ.get("JUDGE_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"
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

    config = LocalAgentConfig(
        model=model_name,
        vertex=True,
        project=project_id,
        location=location,
        system_instructions=system_instructions,
        capabilities=CapabilitiesConfig(),
        policies=[policy.allow_all()],
        workspaces=workspaces,
        save_dir=str(judge_workspace / ".ag_session"),
        app_data_dir=str(judge_workspace / ".ag_appdata"),
    ).eval(thinking_level=thinking_level)

    steps_log: list[dict[str, Any]] = []
    final_message = ""
    token_usage = JudgeTokenUsage()

    print(
        f"[Stage 3.2] Running Antigravity SDK Judge (user={os.environ.get('USER', 'unknown')}, "
        f"uid={os.getuid()}, model={model_name}, thinking_level={thinking_level.value}, "
        f"project={project_id}, location={location})..."
    )

    async with Agent(config) as agent:
        await agent.conversation.send(prompt)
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

        total_um = getattr(agent.conversation, "total_usage", None)
        if total_um is not None:
            token_usage.prompt_token_count = total_um.prompt_token_count or 0
            token_usage.cached_content_token_count = (
                total_um.cached_content_token_count or 0
            )
            token_usage.candidates_token_count = total_um.candidates_token_count or 0
            token_usage.thoughts_token_count = total_um.thoughts_token_count or 0
            token_usage.total_token_count = total_um.total_token_count or 0

    verdict = _extract_json_verdict(final_message)
    verdict.token_usage = token_usage

    judge_trajectory_path.parent.mkdir(parents=True, exist_ok=True)
    judge_trajectory_path.write_text(
        json.dumps(
            {
                "model": model_name,
                "token_usage": token_usage.model_dump(),
                "steps": steps_log,
            },
            indent=2,
        )
    )

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(verdict.model_dump_json(indent=2))

    existing_md = (
        analysis_path.read_text(encoding="utf-8") if analysis_path.exists() else None
    )
    rendered_md = _render_trajectory_analysis_md(verdict, model_name, existing_md)
    analysis_path.parent.mkdir(parents=True, exist_ok=True)
    analysis_path.write_text(rendered_md, encoding="utf-8")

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
        f"steps={token_usage.n_model_steps})"
    )
    return verdict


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
        print(f"[Stage 3.2] Judge failed with error: {exc}", file=sys.stderr)
        fallback = JudgeVerdict(
            judge_score=0.0,
            passed=False,
            summary=f"Judge execution error: {exc}",
            criteria=[],
        )
        args.report_path.parent.mkdir(parents=True, exist_ok=True)
        args.report_path.write_text(fallback.model_dump_json(indent=2))
        args.analysis_path.parent.mkdir(parents=True, exist_ok=True)
        args.analysis_path.write_text(
            f"# Agent Trajectory & Evaluation Analysis\n\nJudge execution error: `{exc}`\n",
            encoding="utf-8",
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
