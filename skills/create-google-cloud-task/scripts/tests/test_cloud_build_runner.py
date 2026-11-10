"""TDD pytest suite for cloud_build_runner.py."""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import tarfile
from typing import Any

import cloud_build_runner as cbr
import pytest


def _tar_member_bytes(tf: tarfile.TarFile, name: str) -> bytes:
    """Return the contents of regular-file member `name`, failing loudly if it is missing."""
    member = tf.extractfile(name)
    assert member is not None, f"{name} is not a regular file in the bundle"
    return member.read()


class FakeGcloud:
    """Deterministic fake gcloud runner for unit testing bootstrap, staging, and scheduling."""

    def __init__(
        self,
        *,
        config_values: dict[str, str] | None = None,
        existing_sas: set[str] | None = None,
        existing_buckets: set[str] | None = None,
        project_policies: dict[str, dict[str, Any]] | None = None,
        sa_policies: dict[str, dict[str, Any]] | None = None,
        bucket_policies: dict[str, dict[str, Any]] | None = None,
        enabled_services: dict[str, set[str]] | None = None,
    ) -> None:
        self.config_values = config_values or {}
        self.existing_sas = set(existing_sas or ())
        self.existing_buckets = set(existing_buckets or ())
        self.project_policies = project_policies or {}
        self.sa_policies = sa_policies or {}
        self.bucket_policies = bucket_policies or {}
        self.enabled_services = enabled_services or {}
        self.calls: list[list[str]] = []
        self.submitted_builds: list[dict[str, Any]] = []
        self.build_statuses: dict[str, list[str]] = {}
        self.uploaded_files: dict[str, pathlib.Path] = {}

    @staticmethod
    def _add_binding(policy: dict[str, Any], role: str, member: str) -> None:
        bindings = policy.setdefault("bindings", [])
        for b in bindings:
            if b.get("role") == role:
                if member not in b.setdefault("members", []):
                    b["members"].append(member)
                return
        bindings.append({"role": role, "members": [member]})

    def __call__(
        self,
        args: list[str],
        *,
        expect_json: bool = False,
        check: bool = True,
    ) -> Any:
        self.calls.append(list(args))

        if args[:2] == ["config", "get-value"]:
            return self.config_values.get(args[2], "")

        if args[:2] == ["services", "list"]:
            proj = self._extract_flag(args, "--project")
            svcs = sorted(self.enabled_services.get(proj, set()))
            data = [{"config": {"name": s}} for s in svcs]
            return data if expect_json else json.dumps(data)

        if args[:2] == ["services", "enable"]:
            proj = self._extract_flag(args, "--project")
            svcs = [a for a in args[2:] if not a.startswith("-")]
            self.enabled_services.setdefault(proj, set()).update(svcs)
            return {} if expect_json else ""

        if args[:3] == ["iam", "service-accounts", "describe"]:
            email = args[3]
            if email not in self.existing_sas:
                if check:
                    raise cbr.GcloudError(f"Service account {email} not found")
                return None
            res = {"email": email}
            return res if expect_json else json.dumps(res)

        if args[:3] == ["iam", "service-accounts", "create"]:
            account_id = args[3]
            proj = self._extract_flag(args, "--project")
            email = f"{account_id}@{proj}.iam.gserviceaccount.com"
            self.existing_sas.add(email)
            res = {"email": email}
            return res if expect_json else json.dumps(res)

        if args[:3] == ["iam", "service-accounts", "get-iam-policy"]:
            pol = self.sa_policies.setdefault(args[3], {"bindings": []})
            return pol if expect_json else json.dumps(pol)

        if args[:3] == ["iam", "service-accounts", "add-iam-policy-binding"]:
            email = args[3]
            role = self._extract_flag(args, "--role")
            member = self._extract_flag(args, "--member")
            pol = self.sa_policies.setdefault(email, {"bindings": []})
            self._add_binding(pol, role, member)
            return pol if expect_json else json.dumps(pol)

        if args[:2] == ["projects", "get-iam-policy"]:
            pol = self.project_policies.setdefault(args[2], {"bindings": []})
            return pol if expect_json else json.dumps(pol)

        if args[:2] == ["projects", "add-iam-policy-binding"]:
            proj = args[2]
            role = self._extract_flag(args, "--role")
            member = self._extract_flag(args, "--member")
            pol = self.project_policies.setdefault(proj, {"bindings": []})
            self._add_binding(pol, role, member)
            return pol if expect_json else json.dumps(pol)

        if args[:3] == ["storage", "buckets", "describe"]:
            bucket_uri = args[3]
            bucket = bucket_uri.removeprefix("gs://").rstrip("/")
            if bucket not in self.existing_buckets:
                if check:
                    raise cbr.GcloudError(f"Bucket {bucket_uri} not found")
                return None
            res = {"name": bucket}
            return res if expect_json else json.dumps(res)

        if args[:3] == ["storage", "buckets", "create"]:
            bucket = args[3].removeprefix("gs://").rstrip("/")
            self.existing_buckets.add(bucket)
            res = {"name": bucket}
            return res if expect_json else json.dumps(res)

        if args[:3] == ["storage", "buckets", "get-iam-policy"]:
            bucket = args[3].removeprefix("gs://").rstrip("/")
            pol = self.bucket_policies.setdefault(bucket, {"bindings": []})
            return pol if expect_json else json.dumps(pol)

        if args[:3] == ["storage", "buckets", "add-iam-policy-binding"]:
            bucket = args[3].removeprefix("gs://").rstrip("/")
            role = self._extract_flag(args, "--role")
            member = self._extract_flag(args, "--member")
            pol = self.bucket_policies.setdefault(bucket, {"bindings": []})
            self._add_binding(pol, role, member)
            return pol if expect_json else json.dumps(pol)

        if args[:2] == ["storage", "ls"]:
            target = args[-1]
            if target in self.uploaded_files:
                return [target] if expect_json else target
            if check:
                raise cbr.GcloudError(f"Object {target} not found")
            return None

        if args[:2] == ["storage", "cp"]:
            non_flags = [a for a in args[2:] if not a.startswith("-")]
            src, dst = non_flags[0], non_flags[1]
            if dst.startswith("gs://"):
                self.uploaded_files[dst] = pathlib.Path(src)
            return {} if expect_json else ""

        if args[:2] == ["builds", "submit"]:
            build_id = f"build-{len(self.submitted_builds) + 1:04d}"
            subs = self._extract_flag(args, "--substitutions")
            self.submitted_builds.append(
                {
                    "id": build_id,
                    "args": list(args),
                    "substitutions": subs,
                }
            )
            res = {"id": build_id, "status": "QUEUED"}
            return res if expect_json else json.dumps(res)

        if args[:2] == ["builds", "describe"]:
            build_id = args[2]
            seq = self.build_statuses.get(build_id, ["SUCCESS"])
            status = seq.pop(0) if len(seq) > 1 else seq[0]
            res = {"id": build_id, "status": status}
            return res if expect_json else json.dumps(res)

        raise AssertionError(f"Unexpected gcloud call: {args}")

    @staticmethod
    def _extract_flag(args: list[str], flag: str) -> str:
        for i, arg in enumerate(args):
            if arg == flag and i + 1 < len(args):
                return args[i + 1]
            if arg.startswith(f"{flag}="):
                return arg.split("=", 1)[1]
        return ""


def _sample_task(root: pathlib.Path) -> pathlib.Path:
    task_dir = root / "examples" / "sample-task"
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "task.toml").write_text('name = "sample-task"\n', encoding="utf-8")
    (task_dir / "instruction.md").write_text("# Sample\n", encoding="utf-8")
    return task_dir


def _plugin_bundle(root: pathlib.Path) -> pathlib.Path:
    bundle = root / ".local" / "two-plugins" / "argon"
    plugin = bundle / "plugins" / "google-cloud"
    (plugin / "skills" / "dk").mkdir(parents=True)
    (plugin / ".codex-plugin").mkdir()
    (plugin / "plugin.json").write_text('{"name": "google-cloud"}', encoding="utf-8")
    (plugin / ".codex-plugin" / "plugin.json").write_text(
        '{"name": "google-cloud", "version": "1.2.3"}', encoding="utf-8"
    )
    (plugin / "skills" / "dk" / "SKILL.md").write_text(
        "---\nname: dk\n---\n# DK\n", encoding="utf-8"
    )
    return bundle


def _read_tar(out_tar: pathlib.Path) -> tuple[set[str], dict[str, Any], str]:
    with tarfile.open(out_tar, "r:gz") as tf:
        names = set(tf.getnames())
        spec = json.loads(_tar_member_bytes(tf, ".trial_spec.json").decode("utf-8"))
        step_sh = _tar_member_bytes(tf, ".cloudbuild_runner_step.sh").decode("utf-8")
    return names, spec, step_sh


def _write_mock_single_trial_job(
    job_dir: pathlib.Path,
    *,
    trial_name: str,
    rewards: dict[str, float | int],
    started_at: str = "2026-10-21T10:00:00Z",
    finished_at: str = "2026-10-21T10:05:00Z",
    n_input: int = 1000,
    n_cache: int = 800,
    n_output: int = 200,
    cost_usd: float = 0.05,
) -> None:
    trial_dir = job_dir / trial_name
    trial_dir.mkdir(parents=True)
    (job_dir / "config.json").write_text(
        json.dumps(
            {
                "agents": [
                    {
                        "name": "antigravity-cli",
                        "model_name": "gemini-4-argon-medium",
                    }
                ],
                "tasks": [{"path": "examples/sample-task"}],
            }
        ),
        encoding="utf-8",
    )
    (job_dir / "lock.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "created_at": started_at,
                "harbor": {"version": "0.25.0", "is_editable": False},
                "n_concurrent_trials": 1,
                "retry": {
                    "max_retries": 0,
                    "exclude_exceptions": [],
                    "wait_multiplier": 1.0,
                    "min_wait_sec": 1.0,
                    "max_wait_sec": 60.0,
                },
                "trials": [
                    {
                        "schema_version": 2,
                        "task": {
                            "name": "sample-task",
                            "type": "local",
                            "digest": "sha256:" + "a" * 64,
                            "path": "examples/sample-task",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (job_dir / "job.log").write_text(f"Log for {trial_name}\n", encoding="utf-8")
    trial_config = {
        "task": {"path": "examples/sample-task"},
        "trial_name": trial_name,
        "trials_dir": str(job_dir),
        "agent": {
            "name": "antigravity-cli",
            "model_name": "gemini-4-argon-medium",
        },
        "environment": {"type": "docker"},
        "verifier": {"disable": False},
        "job_id": "00000000-0000-0000-0000-000000000001",
    }
    (trial_dir / "config.json").write_text(json.dumps(trial_config), encoding="utf-8")
    trial_result = {
        "id": "00000000-0000-0000-0000-000000000002",
        "task_name": "sample-task",
        "trial_name": trial_name,
        "trial_uri": trial_dir.as_uri(),
        "task_id": {"path": "examples/sample-task"},
        "source": None,
        "task_checksum": "a" * 64,
        "config": trial_config,
        "agent_info": {
            "name": "antigravity-cli",
            "version": "1.5.3",
            "model_info": {"name": "gemini-4-argon-medium", "provider": "gemini"},
        },
        "agent_result": {
            "n_input_tokens": n_input,
            "n_cache_tokens": n_cache,
            "n_output_tokens": n_output,
            "cost_usd": cost_usd,
        },
        "verifier_result": {"rewards": rewards},
        "verifier_environment_mode": "separate",
        "exception_info": None,
        "started_at": started_at,
        "finished_at": finished_at,
    }
    (trial_dir / "result.json").write_text(json.dumps(trial_result), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. .env Parsing, Project / Region / SA Resolution, and Model / Auth Precedence
# ---------------------------------------------------------------------------


def test_parse_dotenv_variants(tmp_path: pathlib.Path) -> None:
    content = (
        "# Comment line\n"
        'export GOOGLE_CLOUD_PROJECT="worker-from-dotenv"\n'
        "export GOOGLE_CLOUD_REGION='europe-west4'\n"
        "AGY_ADC_AUTH=true\n"
        'GOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"\n'
        "EMPTY_VAR="
    )
    env_file = tmp_path / ".env"
    env_file.write_text(content, encoding="utf-8")
    parsed = cbr.parse_dotenv(env_file)

    assert parsed == {
        "GOOGLE_CLOUD_PROJECT": "worker-from-dotenv",
        "GOOGLE_CLOUD_REGION": "europe-west4",
        "AGY_ADC_AUTH": "true",
        "EMPTY_VAR": "",
    }


@pytest.mark.parametrize(
    ("cli_val", "env_map", "gcloud_val", "expected"),
    [
        ("cli-proj", {"GOOGLE_CLOUD_PROJECT": "env-proj"}, "gcloud-proj", "cli-proj"),
        (None, {"GOOGLE_CLOUD_PROJECT": "env-proj"}, "gcloud-proj", "env-proj"),
        ("", {"GOOGLE_CLOUD_PROJECT": ""}, "gcloud-proj", "gcloud-proj"),
    ],
)
def test_resolve_worker_project_priority(
    cli_val: str | None, env_map: dict[str, str], gcloud_val: str, expected: str
) -> None:
    gcloud = FakeGcloud(config_values={"project": gcloud_val})
    assert cbr.resolve_worker_project(cli_val, env_map, gcloud) == expected


def test_resolve_worker_project_fails_when_unset() -> None:
    gcloud = FakeGcloud(config_values={"project": "(unset)"})
    with pytest.raises(cbr.ConfigError):
        cbr.resolve_worker_project(None, {}, gcloud)


@pytest.mark.parametrize(
    ("harbor_args", "env_map", "expected"),
    [
        pytest.param(
            ["-a", "antigravity-cli"], {}, ("true", "true"), id="cli-without-key"
        ),
        pytest.param(
            ["--agent", "antigravity-sdk"], {}, ("true", "true"), id="sdk-without-key"
        ),
        pytest.param(
            ["--agent=antigravity-cli"], {}, ("true", "true"), id="agent-eq-value"
        ),
        pytest.param(
            ["-a", "antigravity-cli"],
            {"GEMINI_API_KEY": "k"},
            (None, None),
            id="cli-with-key",
        ),
        pytest.param(
            ["-a", "antigravity-cli"],
            {"GOOGLE_API_KEY": "k"},
            (None, None),
            id="cli-with-google-api-key-alias",
        ),
        pytest.param(
            ["-a", "antigravity-cli"],
            {"GEMINI_API_KEY": " "},
            ("true", "true"),
            id="cli-with-empty-key",
        ),
        pytest.param(
            ["-a", "antigravity-cli", "--ae", "GEMINI_API_KEY=k"],
            {},
            (None, None),
            id="cli-with-ae-key",
        ),
        pytest.param(["-a", "claude-code"], {}, (None, None), id="other-agent"),
        pytest.param(
            ["-a", "claude-code"],
            {"GOOGLE_GENAI_USE_ENTERPRISE": "True"},
            ("true", "true"),
            id="enterprise-switch-on-any-agent",
        ),
        pytest.param(
            ["-a", "antigravity-cli"],
            {
                "GOOGLE_GENAI_USE_ENTERPRISE": "1",
                "AGY_ADC_AUTH": "false",
                "GEMINI_API_KEY": "k",
            },
            ("true", "true"),
            id="enterprise-true-beats-key-and-false",
        ),
        pytest.param(
            ["-a", "antigravity-cli"],
            {"GOOGLE_GENAI_USE_ENTERPRISE": "false"},
            ("false", "false"),
            id="enterprise-false-overrides-default",
        ),
        pytest.param(
            ["-a", "antigravity-cli"],
            {"AGY_ADC_AUTH": "yes", "GEMINI_API_KEY": "k"},
            ("true", "true"),
            id="explicit-agy-adc-auth-true",
        ),
        pytest.param(
            ["-a", "antigravity-cli"],
            {"AGY_ADC_AUTH": "false"},
            ("false", "false"),
            id="explicit-agy-adc-auth-false",
        ),
        pytest.param(
            ["-a", "antigravity-cli"],
            {
                "GOOGLE_GENAI_USE_ENTERPRISE": "true",
                "GOOGLE_GENAI_USE_VERTEXAI": "false",
            },
            ("true", "true"),
            id="enterprise-true-beats-vertexai-false",
        ),
        pytest.param(
            ["-a", "antigravity-cli"],
            {
                "GOOGLE_GENAI_USE_ENTERPRISE": "false",
                "GOOGLE_GENAI_USE_VERTEXAI": "true",
            },
            ("false", "false"),
            id="enterprise-false-beats-vertexai-true",
        ),
        pytest.param(
            ["-a", "antigravity-cli"],
            {
                "GOOGLE_GENAI_USE_VERTEXAI": "true",
                "AGY_ADC_AUTH": "false",
                "GEMINI_API_KEY": "k",
            },
            ("true", "true"),
            id="vertexai-true-when-enterprise-unset",
        ),
        pytest.param(
            ["-a", "antigravity-cli"],
            {"GOOGLE_GENAI_USE_VERTEXAI": "false"},
            ("false", "false"),
            id="vertexai-false-when-enterprise-unset",
        ),
        pytest.param(
            ["-a", "gemini-cli"],
            {"GOOGLE_GENAI_USE_VERTEXAI": "1"},
            ("true", "true"),
            id="vertexai-true-on-gemini-cli",
        ),
        pytest.param(
            ["-a", "antigravity-cli", "-m", "vertex_ai/gemini-4-argon-medium"],
            {"AGY_ADC_AUTH": "false"},
            ("true", "true"),
            id="vertex-ai-model-prefix",
        ),
        pytest.param(
            ["-a", "antigravity-cli", "-m", "gemini/gemini-4-argon-medium"],
            {"AGY_ADC_AUTH": "true", "GEMINI_API_KEY": "k"},
            ("false", "false"),
            id="gemini-model-prefix",
        ),
    ],
)
def test_resolve_agy_auth_env(
    harbor_args: list[str],
    env_map: dict[str, str],
    expected: tuple[str | None, str | None],
) -> None:
    assert cbr.resolve_agy_auth_env(harbor_args, env_map) == expected


@pytest.mark.parametrize(
    ("raw_args", "env_map", "expected_args", "expected_provider"),
    [
        pytest.param(
            ["-a", "antigravity-cli"],
            {},
            ["-a", "antigravity-cli", "-m", "gemini-4-argon-medium"],
            None,
            id="antigravity-cli-default-unprefixed",
        ),
        pytest.param(
            ["-a", "antigravity-sdk"],
            {},
            [
                "-a",
                "antigravity-sdk",
                "-m",
                "gemini-4-argon",
                "--ak",
                "reasoning_effort=medium",
            ],
            None,
            id="antigravity-sdk-default-model-and-effort",
        ),
        pytest.param(
            ["-a", "antigravity-cli", "-m", "vertex_ai/gemini-4-argon-medium"],
            {"GEMINI_API_KEY": "ambient-ignored"},
            ["-a", "antigravity-cli", "-m", "gemini-4-argon-medium"],
            "vertex_ai",
            id="antigravity-cli-strips-vertex-ai-prefix",
        ),
        pytest.param(
            ["-a", "antigravity-cli", "--model=vertex_ai/gemini-4-argon-high"],
            {},
            ["-a", "antigravity-cli", "--model=gemini-4-argon-high"],
            "vertex_ai",
            id="antigravity-cli-strips-model-eq-vertex-ai-prefix",
        ),
        pytest.param(
            ["-a", "gemini-cli", "-m", "vertex_ai/gemini-2.5-pro"],
            {},
            ["-a", "gemini-cli", "-m", "vertex_ai/gemini-2.5-pro"],
            "vertex_ai",
            id="gemini-cli-preserves-vertex-ai-prefix",
        ),
        pytest.param(
            ["-a", "antigravity-cli", "-m", "gemini/gemini-4-argon-medium"],
            {"GEMINI_API_KEY": "auto"},
            ["-a", "antigravity-cli", "-m", "gemini/gemini-4-argon-medium"],
            "gemini",
            id="antigravity-cli-preserves-gemini-prefix-with-key",
        ),
        pytest.param(
            [
                "-a",
                "antigravity-cli",
                "-m",
                "google/gemini-4-argon-medium",
                "--skip-model-parsing",
            ],
            {},
            [
                "-a",
                "antigravity-cli",
                "-m",
                "google/gemini-4-argon-medium",
                "--skip-model-parsing",
            ],
            None,
            id="google-prefix-allowed-with-skip-model-parsing",
        ),
    ],
)
def test_normalize_harbor_model_args_valid(
    raw_args: list[str],
    env_map: dict[str, str],
    expected_args: list[str],
    expected_provider: str | None,
) -> None:
    actual_args, provider = cbr.normalize_harbor_model_args(raw_args, env_map)
    assert actual_args == expected_args
    assert provider == expected_provider


@pytest.mark.parametrize(
    ("raw_args", "env_map", "expected_substr"),
    [
        pytest.param(
            ["-a", "antigravity-cli", "-m", "google/gemini-4-argon-medium"],
            {},
            "google/",
            id="google-prefix-rejected",
        ),
        pytest.param(
            ["-a", "antigravity-cli", "-m", "gemini/gemini-4-argon-medium"],
            {},
            "GEMINI_API_KEY",
            id="gemini-prefix-without-key-rejected",
        ),
        pytest.param(
            [
                "-a",
                "antigravity-cli",
                "-m",
                "vertex_ai/gemini-4-argon-medium",
                "--ae",
                "GEMINI_API_KEY=secret",
            ],
            {},
            "GEMINI_API_KEY",
            id="vertex-ai-conflicts-with-explicit-ae-key",
        ),
    ],
)
def test_normalize_harbor_model_args_errors(
    raw_args: list[str], env_map: dict[str, str], expected_substr: str
) -> None:
    with pytest.raises(cbr.ConfigError, match=expected_substr):
        cbr.normalize_harbor_model_args(raw_args, env_map)


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (
            ("c86a20ae-a4a1", "europe-west4", "worker-proj"),
            "https://console.cloud.google.com/cloud-build/builds;region=europe-west4/c86a20ae-a4a1?project=worker-proj",
        ),
        (
            ("b1", "", "worker-proj"),
            "https://console.cloud.google.com/cloud-build/builds;region=global/b1?project=worker-proj",
        ),
    ],
)
def test_cloud_build_console_url(args: tuple[str, str, str], expected: str) -> None:
    assert cbr.cloud_build_console_url(*args) == expected


def test_resolve_region_behaviors() -> None:
    gcloud = FakeGcloud(config_values={"compute/region": "europe-west1"})
    warnings: list[str] = []

    # 1. Explicit CLI flag
    assert (
        cbr.resolve_region(
            "us-east4",
            gcloud=gcloud,
            assume_yes=False,
            prompt_fn=lambda _: "unused",
            warn_fn=warnings.append,
        )
        == "us-east4"
    )
    assert warnings == []

    # 2. Fallback to compute/region emits warning
    assert (
        cbr.resolve_region(
            None,
            gcloud=gcloud,
            assume_yes=False,
            prompt_fn=lambda _: "unused",
            warn_fn=warnings.append,
        )
        == "europe-west1"
    )
    assert len(warnings) == 1
    assert "compute/region" in warnings[0]

    # 3. Empty compute/region -> prompts user with default us-central1
    gcloud_empty = FakeGcloud(config_values={"compute/region": ""})
    assert (
        cbr.resolve_region(
            None,
            gcloud=gcloud_empty,
            assume_yes=False,
            prompt_fn=lambda _: "",
            warn_fn=warnings.append,
        )
        == "us-central1"
    )
    assert (
        cbr.resolve_region(
            None,
            gcloud=gcloud_empty,
            assume_yes=False,
            prompt_fn=lambda _: "asia-east1",
            warn_fn=warnings.append,
        )
        == "asia-east1"
    )

    # 4. With -y/--yes, uses us-central1 without calling prompt_fn
    prompt_called = False

    def fail_prompt(_: str) -> str:
        nonlocal prompt_called
        prompt_called = True
        return ""

    assert (
        cbr.resolve_region(
            None,
            gcloud=gcloud_empty,
            assume_yes=True,
            prompt_fn=fail_prompt,
            warn_fn=warnings.append,
        )
        == "us-central1"
    )
    assert not prompt_called


@pytest.mark.parametrize(
    ("raw", "worker_proj", "expected"),
    [
        (
            None,
            "worker-p",
            cbr.ServiceAccountSpec(
                email="harbor-cloud-build-runner@worker-p.iam.gserviceaccount.com",
                project="worker-p",
                account_id="harbor-cloud-build-runner",
                is_custom=False,
            ),
        ),
        (
            "harbor-cloud-build-runner",
            "worker-p",
            cbr.ServiceAccountSpec(
                email="harbor-cloud-build-runner@worker-p.iam.gserviceaccount.com",
                project="worker-p",
                account_id="harbor-cloud-build-runner",
                is_custom=False,
            ),
        ),
        (
            "harbor-cloud-build-runner@worker-p.iam.gserviceaccount.com",
            "worker-p",
            cbr.ServiceAccountSpec(
                email="harbor-cloud-build-runner@worker-p.iam.gserviceaccount.com",
                project="worker-p",
                account_id="harbor-cloud-build-runner",
                is_custom=False,
            ),
        ),
        (
            "custom-runner",
            "worker-p",
            cbr.ServiceAccountSpec(
                email="custom-runner@worker-p.iam.gserviceaccount.com",
                project="worker-p",
                account_id="custom-runner",
                is_custom=True,
            ),
        ),
        (
            "ext-runner@other-p.iam.gserviceaccount.com",
            "worker-p",
            cbr.ServiceAccountSpec(
                email="ext-runner@other-p.iam.gserviceaccount.com",
                project="other-p",
                account_id="ext-runner",
                is_custom=True,
            ),
        ),
    ],
)
def test_resolve_service_account(
    raw: str | None, worker_proj: str, expected: cbr.ServiceAccountSpec
) -> None:
    assert cbr.resolve_service_account(raw, worker_proj) == expected


# ---------------------------------------------------------------------------
# 2. Bootstrapping Worker & Sandbox Projects
# ---------------------------------------------------------------------------


def test_bootstrap_default_sa_and_new_bucket_needs_no_confirmation() -> None:
    gcloud = FakeGcloud(config_values={"account": "alice@example.com"})
    confirm_prompts: list[str] = []

    sa_spec = cbr.resolve_service_account(None, "worker-proj")
    cbr.bootstrap_environment(
        worker_project="worker-proj",
        region="us-central1",
        bucket_name="harbor-jobs-worker-proj",
        sa_spec=sa_spec,
        sandbox_projects=["sandbox-1", "sandbox-2"],
        gcloud=gcloud,
        assume_yes=False,
        confirm_fn=lambda msg: (confirm_prompts.append(msg), True)[1],
    )

    assert confirm_prompts == []
    assert sa_spec.email in gcloud.existing_sas
    assert "harbor-jobs-worker-proj" in gcloud.existing_buckets

    sa_member = f"serviceAccount:{sa_spec.email}"
    for sb in ("sandbox-1", "sandbox-2"):
        bindings = {
            b["role"]: b["members"] for b in gcloud.project_policies[sb]["bindings"]
        }
        assert sa_member in bindings["roles/editor"]
        assert sa_member in bindings["roles/iam.securityAdmin"]

    sa_bindings = {
        b["role"]: b["members"] for b in gcloud.sa_policies[sa_spec.email]["bindings"]
    }
    assert (
        "user:alice@example.com" in sa_bindings["roles/iam.serviceAccountTokenCreator"]
    )
    assert "user:alice@example.com" in sa_bindings["roles/iam.serviceAccountUser"]

    bucket_bindings = {
        b["role"]: b["members"]
        for b in gcloud.bucket_policies["harbor-jobs-worker-proj"]["bindings"]
    }
    assert sa_member in bucket_bindings["roles/storage.objectAdmin"]
    assert sa_member in bucket_bindings["roles/storage.legacyBucketReader"]


def test_existing_bucket_requires_confirmation_before_granting_sa_access() -> None:
    gcloud = FakeGcloud(
        config_values={"account": "alice@example.com"},
        existing_buckets={"existing-bucket"},
    )
    confirm_prompts: list[str] = []
    sa_spec = cbr.resolve_service_account(None, "worker-proj")

    with pytest.raises(cbr.ConfigError):
        cbr.bootstrap_environment(
            worker_project="worker-proj",
            region="us-central1",
            bucket_name="existing-bucket",
            sa_spec=sa_spec,
            sandbox_projects=["sandbox-1"],
            gcloud=gcloud,
            assume_yes=False,
            confirm_fn=lambda msg: (confirm_prompts.append(msg), False)[1],
        )
    assert len(confirm_prompts) == 1
    assert "existing-bucket" in confirm_prompts[0]


def test_custom_sa_requires_confirmation_for_user_token_creator_grant() -> None:
    sa_email = "custom-sa@worker-proj.iam.gserviceaccount.com"
    gcloud = FakeGcloud(
        config_values={"account": "alice@example.com"},
        existing_sas={sa_email},
    )
    confirm_prompts: list[str] = []
    sa_spec = cbr.resolve_service_account("custom-sa", "worker-proj")

    cbr.bootstrap_environment(
        worker_project="worker-proj",
        region="us-central1",
        bucket_name="harbor-jobs-worker-proj",
        sa_spec=sa_spec,
        sandbox_projects=["sandbox-1"],
        gcloud=gcloud,
        assume_yes=False,
        confirm_fn=lambda msg: (confirm_prompts.append(msg), True)[1],
    )

    assert len(confirm_prompts) == 1
    assert sa_email in confirm_prompts[0]


# ---------------------------------------------------------------------------
# 3. Deterministic Staging & Cloud Build Config Generation
# ---------------------------------------------------------------------------


def test_create_staged_archive_includes_task_plugin_skill_and_mcp(
    tmp_path: pathlib.Path,
) -> None:
    (tmp_path / "README.md").write_text("# Workspace Root\n", encoding="utf-8")
    task_dir = _sample_task(tmp_path)

    plugin_dir = tmp_path / ".local" / "my-plugin"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.json").write_text('{"name": "my-plugin"}', encoding="utf-8")

    skill_dir = tmp_path / "ext-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# Skill\n", encoding="utf-8")

    mcp_file = tmp_path / "google-developer-knowledge.json"
    mcp_file.write_text('{"mcpServers": {}}', encoding="utf-8")

    out_tar = tmp_path / "staged.tar.gz"
    staged = cbr.create_staged_archive(
        task_path=task_dir,
        plugin_paths=[plugin_dir],
        skill_paths=[str(skill_dir), "https://github.com/org/repo"],
        mcp_config_paths=[mcp_file],
        trial_env={
            "AGY_ADC_AUTH": "true",
            "GOOGLE_MCP_SERVERS": "google-developer-knowledge",
        },
        output_tar_gz=out_tar,
        workspace_root=tmp_path,
    )

    assert staged.remote_task_path == "/workspace/examples/sample-task"
    assert staged.remote_plugin_paths == ["/workspace/.local/my-plugin"]
    assert staged.remote_skills == [
        "/workspace/ext-skill",
        "https://github.com/org/repo",
    ]
    assert staged.remote_mcp_configs == ["/workspace/google-developer-knowledge.json"]

    with tarfile.open(out_tar, "r:gz") as tf:
        names = set(tf.getnames())
    assert {
        "README.md",
        "examples/sample-task/task.toml",
        ".local/my-plugin/plugin.json",
        "ext-skill/SKILL.md",
        "google-developer-knowledge.json",
        ".trial_env.json",
    }.issubset(names)


def test_gitignore_gcloudignore_and_explicit_includes(tmp_path: pathlib.Path) -> None:
    (tmp_path / ".gitignore").write_text(
        "# Ignore local and logs\njobs/\n.local/\n*.log\n/ignored_root_only/\n",
        encoding="utf-8",
    )
    (tmp_path / ".gcloudignore").write_text(
        "#!include:.gitignore\nbuild_cache/\n",
        encoding="utf-8",
    )
    (tmp_path / "README.md").write_text("# Repo\n", encoding="utf-8")
    (tmp_path / "debug.log").write_text("log data\n", encoding="utf-8")
    (tmp_path / "jobs" / "old_job").mkdir(parents=True)
    (tmp_path / "jobs" / "old_job" / "result.json").write_text("{}", encoding="utf-8")
    (tmp_path / "build_cache").mkdir(parents=True)
    (tmp_path / "build_cache" / "blob.bin").write_text("bin", encoding="utf-8")
    (tmp_path / "ignored_root_only").mkdir(parents=True)
    (tmp_path / "ignored_root_only" / "skip.txt").write_text("skip", encoding="utf-8")
    (tmp_path / ".local" / "unreferenced").mkdir(parents=True)
    (tmp_path / ".local" / "unreferenced" / "secret.txt").write_text(
        "nope", encoding="utf-8"
    )

    task_dir = tmp_path / ".local" / "two-plugins" / "tasks" / "bq-task"
    task_dir.mkdir(parents=True)
    (task_dir / "task.toml").write_text('name = "bq-task"\n', encoding="utf-8")
    (task_dir / "instruction.md").write_text("# Task\n", encoding="utf-8")
    (task_dir / "__pycache__").mkdir(parents=True)
    (task_dir / "__pycache__" / "mod.pyc").write_bytes(b"123")

    extra_dir = tmp_path / ".local" / "shared-assets"
    extra_dir.mkdir(parents=True)
    (extra_dir / "data.json").write_text('{"ok": true}\n', encoding="utf-8")

    out_tar = tmp_path / "staged.tar.gz"
    staged = cbr.create_staged_archive(
        task_path=task_dir,
        skill_paths=[],
        mcp_config_paths=[],
        include_paths=[extra_dir],
        trial_env={},
        output_tar_gz=out_tar,
        workspace_root=tmp_path,
    )

    assert staged.remote_task_path == "/workspace/.local/two-plugins/tasks/bq-task"
    with tarfile.open(out_tar, "r:gz") as tf:
        names = set(tf.getnames())

    assert "README.md" in names
    assert ".local/two-plugins/tasks/bq-task/task.toml" in names
    assert ".local/shared-assets/data.json" in names
    for excluded in (
        "debug.log",
        "jobs/old_job/result.json",
        "build_cache/blob.bin",
        "ignored_root_only/skip.txt",
        ".local/unreferenced/secret.txt",
        ".local/two-plugins/tasks/bq-task/__pycache__/mod.pyc",
    ):
        assert excluded not in names


def test_skills_and_plugins_are_staged_separately(tmp_path: pathlib.Path) -> None:
    (tmp_path / ".gitignore").write_text(".local/\n", encoding="utf-8")
    task_dir = _sample_task(tmp_path)
    bundle = _plugin_bundle(tmp_path)
    native_skill = tmp_path / ".local" / "my-skill"
    native_skill.mkdir(parents=True)
    (native_skill / "SKILL.md").write_text("# Native Skill\n", encoding="utf-8")

    out_tar = tmp_path / "staged.tar.gz"
    staged = cbr.create_staged_archive(
        task_path=task_dir,
        plugin_paths=[bundle],
        skill_paths=[str(native_skill)],
        mcp_config_paths=[],
        trial_env={},
        output_tar_gz=out_tar,
        workspace_root=tmp_path,
        harbor_args=["-a", "antigravity-cli"],
    )
    names, spec, step_sh = _read_tar(out_tar)

    assert staged.remote_plugin_paths == ["/workspace/.local/two-plugins/argon"]
    assert staged.remote_skills == ["/workspace/.local/my-skill"]
    assert spec["remote_plugin_paths"] == ["/workspace/.local/two-plugins/argon"]
    assert ".local/two-plugins/argon/plugins/google-cloud/plugin.json" in names
    assert ".local/my-skill/SKILL.md" in names
    assert spec["harbor_args"][-2:] == ["--skill", "/workspace/.local/my-skill"]
    assert "/workspace/.local/two-plugins/argon" not in spec["harbor_args"]
    assert ".harbor_codex_plugins.toml" not in names
    assert 'export HARBOR_PLUGINS_DIR="${PLUGIN_HOST_DIR}"' in step_sh
    assert 'if spec.get("remote_plugin_paths"):' in step_sh
    assert "REMOTE_PLUGIN_PATH" not in step_sh
    assert 'tail -n +1 -F "${EFFECTIVE_WS}/jobs/${BUILD_ID}/job.log"' in step_sh


def test_plugin_bundle_passed_as_skill_is_rejected(tmp_path: pathlib.Path) -> None:
    task_dir = _sample_task(tmp_path)
    bundle = _plugin_bundle(tmp_path)
    with pytest.raises(cbr.ConfigError, match="--plugin"):
        cbr.create_staged_archive(
            task_path=task_dir,
            skill_paths=[str(bundle)],
            mcp_config_paths=[],
            trial_env={},
            output_tar_gz=tmp_path / "staged.tar.gz",
            workspace_root=tmp_path,
        )


def test_find_plugins_reads_manifests(tmp_path: pathlib.Path) -> None:
    bundle = _plugin_bundle(tmp_path)
    saas = tmp_path / "saas"
    saas.mkdir()
    (saas / "plugin.json").write_text(
        '{"name": "google-cloud-express"}', encoding="utf-8"
    )
    found = cbr.find_plugins([bundle, saas])
    assert [(p.name, p.version) for p in found] == [
        ("google-cloud", "1.2.3"),
        ("google-cloud-express", "0.0.0-local"),
    ]


@pytest.mark.parametrize(
    ("harbor_args", "expect_config"),
    [
        pytest.param(["-a", "codex"], True, id="codex-run"),
        pytest.param(
            ["-a", "codex", "--ak", "config=/x.toml"], False, id="codex-explicit-config"
        ),
        pytest.param(["-a", "antigravity-cli"], False, id="agy-run"),
    ],
)
def test_codex_runs_get_generated_plugin_config(
    tmp_path: pathlib.Path, harbor_args: list[str], expect_config: bool
) -> None:
    task_dir = _sample_task(tmp_path)
    bundle = _plugin_bundle(tmp_path)
    out_tar = tmp_path / "staged.tar.gz"
    cbr.create_staged_archive(
        task_path=task_dir,
        plugin_paths=[bundle],
        skill_paths=[],
        mcp_config_paths=[],
        trial_env={},
        output_tar_gz=out_tar,
        workspace_root=tmp_path,
        harbor_args=harbor_args,
    )
    with tarfile.open(out_tar, "r:gz") as tf:
        names = set(tf.getnames())
        spec = json.loads(_tar_member_bytes(tf, ".trial_spec.json"))
        toml = (
            _tar_member_bytes(tf, ".harbor_codex_plugins.toml").decode("utf-8")
            if ".harbor_codex_plugins.toml" in names
            else ""
        )
    generated = "config=/workspace/.harbor_codex_plugins.toml"
    assert (generated in spec["harbor_args"]) is expect_config
    if expect_config:
        assert "[marketplaces.harbor-local]" in toml
        assert 'source = "/agent_handoff/plugins"' in toml
        assert '[plugins."google-cloud@harbor-local"]' in toml


def test_local_binary_path_is_staged(tmp_path: pathlib.Path) -> None:
    (tmp_path / ".gitignore").write_text(".local/\n", encoding="utf-8")
    task_dir = _sample_task(tmp_path)
    binary = tmp_path / ".local" / "agy-patched" / "agy"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"ELF")
    out_tar = tmp_path / "staged.tar.gz"
    cbr.create_staged_archive(
        task_path=task_dir,
        skill_paths=[],
        mcp_config_paths=[],
        trial_env={},
        output_tar_gz=out_tar,
        workspace_root=tmp_path,
        harbor_args=[
            "-a",
            "antigravity-cli",
            "--ak",
            "binary_path=.local/agy-patched/agy",
        ],
    )
    names, spec, _ = _read_tar(out_tar)
    assert ".local/agy-patched/agy" in names
    assert "binary_path=/workspace/.local/agy-patched/agy" in spec["harbor_args"]


def test_derive_google_mcp_servers(tmp_path: pathlib.Path) -> None:
    a = tmp_path / "a.json"
    a.write_text('{"mcpServers": {"google-developer-knowledge": {}}}', encoding="utf-8")
    b = tmp_path / "b.json"
    b.write_text(
        '{"mcpServers": {"bigquery": {}, "google-developer-knowledge": {}}}',
        encoding="utf-8",
    )
    assert (
        cbr.derive_google_mcp_servers([a, b]) == "google-developer-knowledge,bigquery"
    )
    assert cbr.derive_google_mcp_servers([]) == ""


def test_run_context_redacts_secrets() -> None:
    env = {
        "AGY_ADC_AUTH": "true",
        "GEMINI_API_KEY": "auto",
        "OPENAI_API_KEY": "sk-secret",
        "GOOGLE_ADC_JSON": '{"refresh_token": "x"}',
        "GOOGLE_CLOUD_PROJECT": "sandbox-1",
        "JUDGE_MODEL": "gemini-4-argon",
        "HARBOR_RUN_CONTEXT": "ignored",
        "PATH": "/usr/bin",
    }
    argv = [
        "harbor",
        "run",
        "-a",
        "codex",
        "--ae",
        "OPENAI_API_KEY=sk-secret",
        "--ae",
        "FOO=bar",
    ]
    ctx = cbr.build_run_context(argv, env, extra={"cloud_build_id": "b1"})
    assert ctx["env"]["AGY_ADC_AUTH"] == "true"
    assert ctx["env"]["GEMINI_API_KEY"] == "auto"
    assert ctx["env"]["OPENAI_API_KEY"] == "[REDACTED]"
    assert ctx["env"]["GOOGLE_ADC_JSON"] == "[REDACTED]"
    assert ctx["env"]["GOOGLE_CLOUD_PROJECT"] == "sandbox-1"
    assert "HARBOR_RUN_CONTEXT" not in ctx["env"]
    assert "PATH" not in ctx["env"]
    assert "OPENAI_API_KEY=[REDACTED]" in ctx["harbor_command"]
    assert "FOO=bar" in ctx["harbor_command"]
    assert "sk-secret" not in json.dumps(ctx)
    assert ctx["cloud_build_id"] == "b1"


def test_cloudbuild_config_defaults_and_source() -> None:
    parsed_args = cbr.parse_args(["-p", "examples/gcs-bucket"])
    assert parsed_args.machine_type == "E2_HIGHCPU_8"

    default_cfg = cbr.build_cloudbuild_config(
        sa_project="worker-proj",
        sa_email="harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com",
        bucket_name="harbor-jobs-worker-proj",
        source_gcs_uri="gs://harbor-jobs-worker-proj/staging/abc123.tar.gz",
    )
    assert default_cfg["options"]["machineType"] == "E2_HIGHCPU_8"
    assert "_REMOTE_PLUGIN_PATH" not in default_cfg["substitutions"]
    assert default_cfg["source"] == {
        "storageSource": {
            "bucket": "harbor-jobs-worker-proj",
            "object": "staging/abc123.tar.gz",
        }
    }


@pytest.mark.parametrize(
    ("raw_mt", "expected_mt"),
    [
        ("E2_HIGHCPU_8", "E2_HIGHCPU_8"),
        ("e2-highcpu-8", "E2_HIGHCPU_8"),
        ("E2_HIGHCPU_32", "E2_HIGHCPU_32"),
        ("e2-standard-2", "E2_STANDARD_2"),
        ("E2_MEDIUM", "E2_MEDIUM"),
        ("N1_HIGHCPU_8", "N1_HIGHCPU_8"),
        ("N1_HIGHCPU_32", "N1_HIGHCPU_32"),
        ("UNSPECIFIED", None),
        ("unspecified", None),
        ("", None),
    ],
)
def test_cloudbuild_config_valid_machine_types(
    raw_mt: str, expected_mt: str | None
) -> None:
    cfg = cbr.build_cloudbuild_config(
        sa_project="worker-proj",
        sa_email="harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com",
        bucket_name="harbor-jobs-worker-proj",
        machine_type=raw_mt,
    )
    assert cfg["options"].get("machineType") == expected_mt


@pytest.mark.parametrize(
    "invalid_mt", ["E2_STANDARD_4", "e2-standard-4", "N2_STANDARD_8"]
)
def test_cloudbuild_config_rejects_invalid_machine_type(invalid_mt: str) -> None:
    with pytest.raises(cbr.ConfigError):
        cbr.build_cloudbuild_config(
            sa_project="worker-proj",
            sa_email="harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com",
            bucket_name="harbor-jobs-worker-proj",
            machine_type=invalid_mt,
        )


@pytest.mark.skipif(
    os.environ.get("HARBOR_TEST_GCLOUD_SDK") != "1" or shutil.which("gcloud") is None,
    reason="Opt-in Cloud SDK protobuf check (set HARBOR_TEST_GCLOUD_SDK=1 with authenticated gcloud)",
)
def test_cloudbuild_config_gcloud_sdk_proto_parsing() -> None:
    gcloud_bin = shutil.which("gcloud")
    assert gcloud_bin is not None
    sdk_lib = pathlib.Path(gcloud_bin).resolve().parent.parent / "lib"
    assert sdk_lib.is_dir()

    default_cfg = cbr.build_cloudbuild_config(
        sa_project="worker-proj",
        sa_email="harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com",
        bucket_name="harbor-jobs-worker-proj",
        source_gcs_uri="gs://harbor-jobs-worker-proj/staging/abc123.tar.gz",
    )
    check_code = (
        "import json, sys, tempfile\n"
        f"sys.path.insert(0, {str(sdk_lib)!r})\n"
        f"sys.path.insert(0, {str(sdk_lib / 'third_party')!r})\n"
        "from googlecloudsdk.command_lib.builds import submit_util\n"
        "from googlecloudsdk.generated_clients.apis.cloudbuild.v1 import cloudbuild_v1_messages as m\n"
        "cfg = json.loads(sys.stdin.read())\n"
        "with tempfile.NamedTemporaryFile('w', suffix='.json') as f:\n"
        "    json.dump(cfg, f); f.flush()\n"
        "    proto = submit_util.CreateBuildConfig(\n"
        "        tag=None, no_cache=False, messages=m,\n"
        "        substitutions={'_SANDBOX_PROJECT': 'sb-1'},\n"
        "        arg_config=f.name, is_specified_source=False,\n"
        "        no_source=True, source=None, gcs_source_staging_dir=None,\n"
        "        ignore_file=None, arg_gcs_log_dir=None, arg_machine_type=None,\n"
        "        arg_disk_size=None, arg_worker_pool=None, arg_dir=None,\n"
        "        arg_revision=None, arg_git_source_dir=None,\n"
        "        arg_git_source_revision=None, arg_service_account=None,\n"
        "        buildpack=None,\n"
        "    )\n"
        "    assert proto.source.storageSource.bucket == 'harbor-jobs-worker-proj'\n"
        "    assert proto.source.storageSource.object == 'staging/abc123.tar.gz'\n"
    )
    proc = subprocess.run(
        ["python3", "-c", check_code],
        input=json.dumps(default_cfg),
        text=True,
        capture_output=True,
        check=False,
        env={"CLOUDSDK_CORE_PROJECT": "worker-proj", **os.environ},
    )
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# 4. Pool Scheduler, Multi-Trial Assembly, pass@k, and Embedded Step Script
# ---------------------------------------------------------------------------


def test_scheduler_rotates_sandbox_projects_and_respects_concurrency() -> None:
    gcloud = FakeGcloud()
    gcloud.build_statuses = {
        "build-0001": ["WORKING", "SUCCESS"],
        "build-0002": ["WORKING", "WORKING", "FAILURE"],
        "build-0003": ["SUCCESS"],
        "build-0004": ["SUCCESS"],
    }
    sleeps: list[float] = []
    trials = [
        cbr.TrialBuildItem(
            task_name="task-a",
            attempt_index=idx,
            source_gcs_uri="gs://b/s.tar.gz",
            remote_task_path="/workspace/tasks/task-a",
        )
        for idx in range(1, 5)
    ]

    completed = cbr.run_builds_with_project_pool(
        trials=trials,
        sandbox_projects=["sb-proj-1", "sb-proj-2"],
        worker_project="worker-proj",
        region="us-central1",
        bucket_name="harbor-jobs-worker-proj",
        sa_email="harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com",
        machine_type="E2_HIGHCPU_8",
        disk_size_gb=100,
        timeout_sec=5400,
        worker_pool="",
        poll_interval_sec=10,
        gcloud=gcloud,
        sleep_fn=sleeps.append,
    )

    assert len(completed) == 4
    for sub_build in gcloud.submitted_builds:
        assert "--no-source" in sub_build["args"]
        assert "gs://b/s.tar.gz" not in sub_build["args"]
    assert all(s >= 30 for s in sleeps)
    assigned_projects = [c.sandbox_project for c in completed]
    assert assigned_projects.count("sb-proj-1") == 2
    assert assigned_projects.count("sb-proj-2") == 2
    assert [c.status for c in completed] == ["SUCCESS", "FAILURE", "SUCCESS", "SUCCESS"]


def _assemble_two_trial_fixture(
    root: pathlib.Path,
) -> tuple[pathlib.Path, dict[str, Any]]:
    build1_dir = root / "build_1"
    build2_dir = root / "build_2"
    assembled_dir = root / "jobs" / "assembled-job"

    _write_mock_single_trial_job(
        build1_dir,
        trial_name="sample-task__aaa111",
        rewards={"reward": 1.0, "deterministic_score": 1.0, "judge_score": 1.0},
        started_at="2026-10-21T10:00:00Z",
        finished_at="2026-10-21T10:05:00Z",
        n_input=1000,
        n_cache=800,
        n_output=200,
        cost_usd=0.05,
    )
    _write_mock_single_trial_job(
        build2_dir,
        trial_name="sample-task__bbb222",
        rewards={"reward": 0.0, "deterministic_score": 0.0, "judge_score": 0.5},
        started_at="2026-10-21T10:01:00Z",
        finished_at="2026-10-21T10:08:00Z",
        n_input=2000,
        n_cache=1500,
        n_output=300,
        cost_usd=0.10,
    )
    build_metadata = {
        "build_1": {
            "sandbox_project": "sb-proj-1",
            "worker_project": "worker-proj",
            "region": "europe-west4",
            "cloud_build_id": "build_1",
        },
        "build_2": {
            "sandbox_project": "sb-proj-2",
            "worker_project": "worker-proj",
            "region": "europe-west4",
            "cloud_build_id": "build_2",
        },
    }
    job_result = cbr.assemble_job_results(
        build_job_dirs=[build1_dir, build2_dir],
        output_job_dir=assembled_dir,
        n_concurrent_trials=2,
        build_metadata=build_metadata,
    )
    return assembled_dir, job_result


def test_assemble_multi_trial_job_results_and_stats(tmp_path: pathlib.Path) -> None:
    assembled_dir, job_result = _assemble_two_trial_fixture(tmp_path)

    assert job_result["n_total_trials"] == 2
    stats = job_result["stats"]
    assert stats["n_completed_trials"] == 2
    assert stats["n_errored_trials"] == 0
    assert stats["n_input_tokens"] == 3000
    assert stats["n_cache_tokens"] == 2300
    assert stats["n_output_tokens"] == 500
    assert stats["cost_usd"] == pytest.approx(0.15)

    eval_stats = stats["evals"]["antigravity-cli__gemini-4-argon-medium__adhoc"]
    assert eval_stats["n_trials"] == 2
    metrics = eval_stats["metrics"][0]
    assert metrics["reward"] == pytest.approx(0.5)
    assert metrics["deterministic_score"] == pytest.approx(0.5)
    assert metrics["judge_score"] == pytest.approx(0.75)

    for trial_name, expected_sb, expected_bid in (
        ("sample-task__aaa111", "sb-proj-1", "build_1"),
        ("sample-task__bbb222", "sb-proj-2", "build_2"),
    ):
        t_cfg = json.loads(
            (assembled_dir / trial_name / "config.json").read_text(encoding="utf-8")
        )
        t_res = json.loads(
            (assembled_dir / trial_name / "result.json").read_text(encoding="utf-8")
        )
        assert t_cfg["job_id"] == job_result["id"]
        assert t_cfg["trials_dir"] == str(assembled_dir)
        assert t_res["config"]["job_id"] == job_result["id"]
        assert t_res["config"]["trials_dir"] == str(assembled_dir)

        expected_kwargs = {
            "sandbox_project": expected_sb,
            "worker_project": "worker-proj",
            "region": "europe-west4",
            "cloud_build_id": expected_bid,
        }
        assert t_cfg["environment"].get("kwargs") == expected_kwargs
        assert t_res["config"]["environment"].get("kwargs") == expected_kwargs


@pytest.mark.skipif(
    importlib.util.find_spec("harbor") is None,
    reason="Harbor CLI package not installed in active venv (run `uv sync --group harbor`)",
)
def test_assemble_job_results_validates_against_harbor_models(
    tmp_path: pathlib.Path,
) -> None:
    import importlib

    JobResult = importlib.import_module("harbor.models.job.result").JobResult
    TrialConfig = importlib.import_module("harbor.models.trial.config").TrialConfig
    TrialResult = importlib.import_module("harbor.models.trial.result").TrialResult
    JobScanner = importlib.import_module("harbor.viewer.scanner").JobScanner

    assembled_dir, _ = _assemble_two_trial_fixture(tmp_path)
    parsed = JobResult.model_validate_json(
        (assembled_dir / "result.json").read_text(encoding="utf-8")
    )
    assert parsed.n_total_trials == 2
    for trial_name in ("sample-task__aaa111", "sample-task__bbb222"):
        tc = TrialConfig.model_validate_json(
            (assembled_dir / trial_name / "config.json").read_text(encoding="utf-8")
        )
        tr = TrialResult.model_validate_json(
            (assembled_dir / trial_name / "result.json").read_text(encoding="utf-8")
        )
        assert tc.environment.kwargs["region"] == "europe-west4"
        assert tr.config.environment.kwargs["worker_project"] == "worker-proj"
    scanner = JobScanner(tmp_path / "jobs")
    assert "assembled-job" in scanner.list_jobs()
    assert scanner.get_job_result("assembled-job") is not None
    assert len(scanner.list_trials("assembled-job")) == 2


@pytest.mark.parametrize(
    ("max_k", "expected_ks"),
    [
        (1, []),
        (2, [2]),
        (5, [2, 4, 5]),
        (10, [2, 4, 5, 8, 10]),
    ],
)
def test_eligible_k_values(max_k: int, expected_ks: list[int]) -> None:
    assert cbr._eligible_k_values(max_k) == expected_ks


def test_compute_pass_at_k_single_and_multi_metric_trials() -> None:
    # 5 binary single-metric trials: 1 success out of 5 -> pass@2 = 1 - (4/5)*(3/4) = 0.4, pass@5 = 1.0
    binary_trials = [
        {"task_name": "t1", "verifier_result": {"rewards": {"reward": r}}}
        for r in (1.0, 0.0, 0.0, 0.0, 0.0)
    ]
    pk = cbr._compute_pass_at_k_for_trials(binary_trials)
    assert set(pk.keys()) == {2, 4, 5}
    assert pk[2] == pytest.approx(0.4)
    assert pk[4] == pytest.approx(0.8)
    assert pk[5] == pytest.approx(1.0)

    # Multi-metric reward dicts return {} cleanly (matching Harbor's JobStats semantics)
    multi_trials = [
        {
            "task_name": "t1",
            "verifier_result": {"rewards": {"reward": 1.0, "judge_score": 1.0}},
        }
        for _ in range(4)
    ]
    assert cbr._compute_pass_at_k_for_trials(multi_trials) == {}


@pytest.mark.parametrize("base_name", ["2026-10-22__15-53-11", "my-custom-job"])
def test_unique_gcs_job_folder_name_generation(base_name: str) -> None:
    names = {cbr.generate_gcs_job_name(base_name) for _ in range(20)}
    assert len(names) == 20
    for gcs_name in names:
        assert gcs_name.startswith(f"{base_name}__")
        suffix = gcs_name.removeprefix(f"{base_name}__")
        assert len(suffix) == 7
        assert suffix.isalnum()


def test_embedded_scripts_syntax_and_python3_order() -> None:
    proc = subprocess.run(
        ["bash", "-n"],
        input=cbr.CLOUDBUILD_STEP_SCRIPT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "docker-cli" in cbr.CLOUDBUILD_STEP_SCRIPT
    assert "docker-compose" in cbr.CLOUDBUILD_STEP_SCRIPT
    assert "docker-buildx" in cbr.CLOUDBUILD_STEP_SCRIPT
    assert "docker-compose-v2" not in cbr.CLOUDBUILD_STEP_SCRIPT
    assert 'UV_INSTALL_DIR="/usr/local/bin"' in cbr.CLOUDBUILD_STEP_SCRIPT
    assert 'UV_TOOL_BIN_DIR="/usr/local/bin"' in cbr.CLOUDBUILD_STEP_SCRIPT
    assert (
        'nsenter -t 1 -m -- mount --bind /workspace "${HOST_WS}"'
        in cbr.CLOUDBUILD_STEP_SCRIPT
    )
    assert "harbor_host_metadata_relay" in cbr.CLOUDBUILD_STEP_SCRIPT
    assert "--net=host" in cbr.CLOUDBUILD_STEP_SCRIPT
    assert '-p "${RELAY_PORT}:${RELAY_PORT}"' not in cbr.CLOUDBUILD_STEP_SCRIPT
    assert (
        '-t nat -I PREROUTING 1 ! -i "\'"${CB_BR_NAME}"\'" -d 169.254.169.254/32 -j ACCEPT'
        in cbr.CLOUDBUILD_STEP_SCRIPT
    )

    apt_idx = cbr.CLOUDBUILD_STEP_SCRIPT.index("apt-get install")
    assert (
        re.search(
            r"\bpython3\b",
            cbr.CLOUDBUILD_STEP_SCRIPT[apt_idx + len("apt-get install") :],
        )
        is not None
    )
    assert re.search(r"\bpython3\b", cbr.CLOUDBUILD_STEP_SCRIPT[:apt_idx]) is None
    assert "nsenter -t 1 -m -- /usr/bin/python3 -c" in cbr.CLOUDBUILD_STEP_SCRIPT
