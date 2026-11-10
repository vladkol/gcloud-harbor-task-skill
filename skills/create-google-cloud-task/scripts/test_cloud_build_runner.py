#!/usr/bin/env python3
"""TDD test suite for cloud_build_runner.py."""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tarfile
import tempfile
import unittest
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import cloud_build_runner as cbr


def _tar_member_bytes(tf: tarfile.TarFile, name: str) -> bytes:
    """Return the contents of regular-file member `name`, failing loudly if it is missing."""
    member = tf.extractfile(name)
    if member is None:
        raise AssertionError(f"{name} is not a regular file in the bundle")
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

        # gcloud config get-value <key>
        if args[:2] == ["config", "get-value"]:
            key = args[2]
            val = self.config_values.get(key, "")
            return val

        # gcloud services list --enabled --project=<p>
        if args[:2] == ["services", "list"]:
            proj = self._extract_flag(args, "--project")
            svcs = sorted(self.enabled_services.get(proj, set()))
            data = [{"config": {"name": s}} for s in svcs]
            return data if expect_json else json.dumps(data)

        # gcloud services enable ... --project=<p>
        if args[:2] == ["services", "enable"]:
            proj = self._extract_flag(args, "--project")
            svcs = [a for a in args[2:] if not a.startswith("-")]
            self.enabled_services.setdefault(proj, set()).update(svcs)
            return {} if expect_json else ""

        # gcloud iam service-accounts describe <email> --project=<p>
        if args[:3] == ["iam", "service-accounts", "describe"]:
            email = args[3]
            if email not in self.existing_sas:
                if check:
                    raise cbr.GcloudError(f"Service account {email} not found")
                return None
            res = {"email": email}
            return res if expect_json else json.dumps(res)

        # gcloud iam service-accounts create <id> --project=<p>
        if args[:3] == ["iam", "service-accounts", "create"]:
            account_id = args[3]
            proj = self._extract_flag(args, "--project")
            email = f"{account_id}@{proj}.iam.gserviceaccount.com"
            self.existing_sas.add(email)
            res = {"email": email}
            return res if expect_json else json.dumps(res)

        # gcloud iam service-accounts get-iam-policy <email>
        if args[:3] == ["iam", "service-accounts", "get-iam-policy"]:
            email = args[3]
            pol = self.sa_policies.setdefault(email, {"bindings": []})
            return pol if expect_json else json.dumps(pol)

        # gcloud iam service-accounts add-iam-policy-binding <email>
        if args[:3] == ["iam", "service-accounts", "add-iam-policy-binding"]:
            email = args[3]
            role = self._extract_flag(args, "--role")
            member = self._extract_flag(args, "--member")
            pol = self.sa_policies.setdefault(email, {"bindings": []})
            self._add_binding(pol, role, member)
            return pol if expect_json else json.dumps(pol)

        # gcloud projects get-iam-policy <proj>
        if args[:2] == ["projects", "get-iam-policy"]:
            proj = args[2]
            pol = self.project_policies.setdefault(proj, {"bindings": []})
            return pol if expect_json else json.dumps(pol)

        # gcloud projects add-iam-policy-binding <proj>
        if args[:2] == ["projects", "add-iam-policy-binding"]:
            proj = args[2]
            role = self._extract_flag(args, "--role")
            member = self._extract_flag(args, "--member")
            pol = self.project_policies.setdefault(proj, {"bindings": []})
            self._add_binding(pol, role, member)
            return pol if expect_json else json.dumps(pol)

        # gcloud storage buckets describe gs://<bucket>
        if args[:3] == ["storage", "buckets", "describe"]:
            bucket_uri = args[3]
            bucket = bucket_uri.removeprefix("gs://").rstrip("/")
            if bucket not in self.existing_buckets:
                if check:
                    raise cbr.GcloudError(f"Bucket {bucket_uri} not found")
                return None
            res = {"name": bucket}
            return res if expect_json else json.dumps(res)

        # gcloud storage buckets create gs://<bucket>
        if args[:3] == ["storage", "buckets", "create"]:
            bucket_uri = args[3]
            bucket = bucket_uri.removeprefix("gs://").rstrip("/")
            self.existing_buckets.add(bucket)
            res = {"name": bucket}
            return res if expect_json else json.dumps(res)

        # gcloud storage buckets get-iam-policy gs://<bucket>
        if args[:3] == ["storage", "buckets", "get-iam-policy"]:
            bucket_uri = args[3]
            bucket = bucket_uri.removeprefix("gs://").rstrip("/")
            pol = self.bucket_policies.setdefault(bucket, {"bindings": []})
            return pol if expect_json else json.dumps(pol)

        # gcloud storage buckets add-iam-policy-binding gs://<bucket>
        if args[:3] == ["storage", "buckets", "add-iam-policy-binding"]:
            bucket_uri = args[3]
            bucket = bucket_uri.removeprefix("gs://").rstrip("/")
            role = self._extract_flag(args, "--role")
            member = self._extract_flag(args, "--member")
            pol = self.bucket_policies.setdefault(bucket, {"bindings": []})
            self._add_binding(pol, role, member)
            return pol if expect_json else json.dumps(pol)

        # gcloud storage ls gs://...
        if args[:2] == ["storage", "ls"]:
            target = args[-1]
            if target in self.uploaded_files:
                return [target] if expect_json else target
            if check:
                raise cbr.GcloudError(f"Object {target} not found")
            return None

        # gcloud storage cp ...
        if args[:2] == ["storage", "cp"]:
            non_flags = [a for a in args[2:] if not a.startswith("-")]
            src, dst = non_flags[0], non_flags[1]
            if dst.startswith("gs://"):
                self.uploaded_files[dst] = pathlib.Path(src)
            return {} if expect_json else ""

        # gcloud builds submit ...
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

        # gcloud builds describe <id>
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


class DotenvAndResolutionTests(unittest.TestCase):
    """Tests for .env parsing, project, region, and service account resolution."""

    def test_parse_dotenv_variants(self) -> None:
        content = '# Comment line\nexport GOOGLE_CLOUD_PROJECT="worker-from-dotenv"\nexport GOOGLE_CLOUD_REGION=\'europe-west4\'\nAGY_ADC_AUTH=true\nGOOGLE_ADC_JSON="$(cat ~/.config/gcloud/application_default_credentials.json)"\nEMPTY_VAR='
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / ".env"
            env_file.write_text(content, encoding="utf-8")
            parsed = cbr.parse_dotenv(env_file)

        self.assertEqual(parsed["GOOGLE_CLOUD_PROJECT"], "worker-from-dotenv")
        self.assertEqual(parsed["GOOGLE_CLOUD_REGION"], "europe-west4")
        self.assertEqual(parsed["AGY_ADC_AUTH"], "true")
        self.assertEqual(parsed["EMPTY_VAR"], "")
        # Command substitutions like $(cat ...) are not evaluated as literal JSON
        self.assertNotIn("GOOGLE_ADC_JSON", parsed)

    def test_resolve_worker_project_priority(self) -> None:
        cases = [
            (
                "cli-proj",
                {"GOOGLE_CLOUD_PROJECT": "env-proj"},
                "gcloud-proj",
                "cli-proj",
            ),
            (None, {"GOOGLE_CLOUD_PROJECT": "env-proj"}, "gcloud-proj", "env-proj"),
            ("", {"GOOGLE_CLOUD_PROJECT": ""}, "gcloud-proj", "gcloud-proj"),
        ]
        for cli_val, env_map, gcloud_val, expected in cases:
            with self.subTest(cli_val=cli_val, env_map=env_map, gcloud_val=gcloud_val):
                gcloud = FakeGcloud(config_values={"project": gcloud_val})
                actual = cbr.resolve_worker_project(cli_val, env_map, gcloud)
                self.assertEqual(actual, expected)

    def test_resolve_worker_project_fails_when_unset(self) -> None:
        gcloud = FakeGcloud(config_values={"project": "(unset)"})
        with self.assertRaises(cbr.ConfigError):
            cbr.resolve_worker_project(None, {}, gcloud)

    def test_resolve_agy_auth_env(self) -> None:
        # (case, harbor_args, env, expected (AGY_ADC_AUTH, GOOGLE_GENAI_USE_ENTERPRISE))
        cases = [
            (
                "cli without key",
                ["-a", "antigravity-cli"],
                {},
                ("true", "true"),
            ),
            (
                "sdk without key",
                ["--agent", "antigravity-sdk"],
                {},
                ("true", "true"),
            ),
            (
                "agent=value form",
                ["--agent=antigravity-cli"],
                {},
                ("true", "true"),
            ),
            (
                "cli with key",
                ["-a", "antigravity-cli"],
                {"GEMINI_API_KEY": "k"},
                (None, None),
            ),
            (
                "cli with GOOGLE_API_KEY alias",
                ["-a", "antigravity-cli"],
                {"GOOGLE_API_KEY": "k"},
                (None, None),
            ),
            (
                "cli with empty key",
                ["-a", "antigravity-cli"],
                {"GEMINI_API_KEY": " "},
                ("true", "true"),
            ),
            (
                "cli with --ae key",
                ["-a", "antigravity-cli", "--ae", "GEMINI_API_KEY=k"],
                {},
                (None, None),
            ),
            (
                "other agent",
                ["-a", "claude-code"],
                {},
                (None, None),
            ),
            (
                "enterprise switch on any agent",
                ["-a", "claude-code"],
                {"GOOGLE_GENAI_USE_ENTERPRISE": "True"},
                ("true", "true"),
            ),
            (
                "enterprise true beats a key and explicit false",
                ["-a", "antigravity-cli"],
                {
                    "GOOGLE_GENAI_USE_ENTERPRISE": "1",
                    "AGY_ADC_AUTH": "false",
                    "GEMINI_API_KEY": "k",
                },
                ("true", "true"),
            ),
            (
                "enterprise false overrides AGY_ADC_AUTH and default",
                ["-a", "antigravity-cli"],
                {"GOOGLE_GENAI_USE_ENTERPRISE": "false"},
                ("false", "false"),
            ),
            (
                "explicit AGY_ADC_AUTH=true sets GOOGLE_GENAI_USE_ENTERPRISE=true",
                ["-a", "antigravity-cli"],
                {"AGY_ADC_AUTH": "yes", "GEMINI_API_KEY": "k"},
                ("true", "true"),
            ),
            (
                "explicit AGY_ADC_AUTH=false sets GOOGLE_GENAI_USE_ENTERPRISE=false",
                ["-a", "antigravity-cli"],
                {"AGY_ADC_AUTH": "false"},
                ("false", "false"),
            ),
            (
                "GOOGLE_GENAI_USE_ENTERPRISE=true beats GOOGLE_GENAI_USE_VERTEXAI=false",
                ["-a", "antigravity-cli"],
                {
                    "GOOGLE_GENAI_USE_ENTERPRISE": "true",
                    "GOOGLE_GENAI_USE_VERTEXAI": "false",
                },
                ("true", "true"),
            ),
            (
                "GOOGLE_GENAI_USE_ENTERPRISE=false beats GOOGLE_GENAI_USE_VERTEXAI=true",
                ["-a", "antigravity-cli"],
                {
                    "GOOGLE_GENAI_USE_ENTERPRISE": "false",
                    "GOOGLE_GENAI_USE_VERTEXAI": "true",
                },
                ("false", "false"),
            ),
            (
                "GOOGLE_GENAI_USE_VERTEXAI=true used when GOOGLE_GENAI_USE_ENTERPRISE unset",
                ["-a", "antigravity-cli"],
                {
                    "GOOGLE_GENAI_USE_VERTEXAI": "true",
                    "AGY_ADC_AUTH": "false",
                    "GEMINI_API_KEY": "k",
                },
                ("true", "true"),
            ),
            (
                "GOOGLE_GENAI_USE_VERTEXAI=false used when GOOGLE_GENAI_USE_ENTERPRISE unset",
                ["-a", "antigravity-cli"],
                {"GOOGLE_GENAI_USE_VERTEXAI": "false"},
                ("false", "false"),
            ),
            (
                "GOOGLE_GENAI_USE_VERTEXAI=true on gemini-cli when ENTERPRISE unset",
                ["-a", "gemini-cli"],
                {"GOOGLE_GENAI_USE_VERTEXAI": "1"},
                ("true", "true"),
            ),
            (
                "vertex_ai/ model prefix selects Gemini platform ADC",
                ["-a", "antigravity-cli", "-m", "vertex_ai/gemini-4-argon-medium"],
                {"AGY_ADC_AUTH": "false"},
                ("true", "true"),
            ),
            (
                "gemini/ model prefix selects Gemini API mode",
                ["-a", "antigravity-cli", "-m", "gemini/gemini-4-argon-medium"],
                {"AGY_ADC_AUTH": "true", "GEMINI_API_KEY": "k"},
                ("false", "false"),
            ),
        ]
        for name, harbor_args, env_map, expected in cases:
            with self.subTest(name):
                self.assertEqual(
                    cbr.resolve_agy_auth_env(harbor_args, env_map), expected
                )
                self.assertEqual(
                    cbr.resolve_agy_adc_auth(harbor_args, env_map), expected[0]
                )

    def test_normalize_harbor_model_args(self) -> None:
        ok_cases = [
            (
                "antigravity-cli default model has no google/ prefix",
                ["-a", "antigravity-cli"],
                {},
                ["-a", "antigravity-cli", "-m", "gemini-4-argon-medium"],
                None,
            ),
            (
                "antigravity-sdk default model and reasoning_effort",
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
            ),
            (
                "antigravity-cli strips vertex_ai/ prefix for Harbor",
                ["-a", "antigravity-cli", "-m", "vertex_ai/gemini-4-argon-medium"],
                {"GEMINI_API_KEY": "ambient-ignored"},
                ["-a", "antigravity-cli", "-m", "gemini-4-argon-medium"],
                "vertex_ai",
            ),
            (
                "antigravity-cli strips --model=vertex_ai/ form",
                ["-a", "antigravity-cli", "--model=vertex_ai/gemini-4-argon-high"],
                {},
                ["-a", "antigravity-cli", "--model=gemini-4-argon-high"],
                "vertex_ai",
            ),
            (
                "gemini-cli preserves vertex_ai/ prefix",
                ["-a", "gemini-cli", "-m", "vertex_ai/gemini-2.5-pro"],
                {},
                ["-a", "gemini-cli", "-m", "vertex_ai/gemini-2.5-pro"],
                "vertex_ai",
            ),
            (
                "antigravity-cli preserves gemini/ prefix when key provided",
                ["-a", "antigravity-cli", "-m", "gemini/gemini-4-argon-medium"],
                {"GEMINI_API_KEY": "auto"},
                ["-a", "antigravity-cli", "-m", "gemini/gemini-4-argon-medium"],
                "gemini",
            ),
            (
                "google/ prefix allowed only when --skip-model-parsing passed",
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
            ),
        ]
        for name, raw_args, env_map, expected_args, expected_provider in ok_cases:
            with self.subTest(name):
                actual_args, provider = cbr.normalize_harbor_model_args(
                    raw_args, env_map
                )
                self.assertEqual(actual_args, expected_args)
                self.assertEqual(provider, expected_provider)

        err_cases = [
            (
                "google/ prefix rejected with actionable error",
                ["-a", "antigravity-cli", "-m", "google/gemini-4-argon-medium"],
                {},
                "google/",
            ),
            (
                "gemini/ prefix without API key rejected",
                ["-a", "antigravity-cli", "-m", "gemini/gemini-4-argon-medium"],
                {},
                "GEMINI_API_KEY",
            ),
            (
                "vertex_ai/ prefix conflicts with explicit --ae GEMINI_API_KEY",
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
            ),
        ]
        for name, raw_args, env_map, expected_substr in err_cases:
            with self.subTest(name):
                with self.assertRaises(cbr.ConfigError) as ctx:
                    cbr.normalize_harbor_model_args(raw_args, env_map)
                self.assertIn(expected_substr, str(ctx.exception))

    def test_cloud_build_console_url(self) -> None:
        cases = [
            (
                "regional",
                ("c86a20ae-a4a1", "europe-west4", "worker-proj"),
                "https://console.cloud.google.com/cloud-build/builds;region=europe-west4/c86a20ae-a4a1?project=worker-proj",
            ),
            (
                "global fallback",
                ("b1", "", "worker-proj"),
                "https://console.cloud.google.com/cloud-build/builds;region=global/b1?project=worker-proj",
            ),
        ]
        for name, args, expected in cases:
            with self.subTest(name):
                self.assertEqual(cbr.cloud_build_console_url(*args), expected)

    def test_resolve_region_behaviors(self) -> None:
        # 1. Explicit CLI flag
        gcloud = FakeGcloud(config_values={"compute/region": "europe-west1"})
        warnings: list[str] = []
        region = cbr.resolve_region(
            "us-east4",
            gcloud=gcloud,
            assume_yes=False,
            prompt_fn=lambda _: "unused",
            warn_fn=warnings.append,
        )
        self.assertEqual(region, "us-east4")
        self.assertEqual(warnings, [])

        # 2. Fallback to compute/region emits big warning
        warnings.clear()
        region = cbr.resolve_region(
            None,
            gcloud=gcloud,
            assume_yes=False,
            prompt_fn=lambda _: "unused",
            warn_fn=warnings.append,
        )
        self.assertEqual(region, "europe-west1")
        self.assertEqual(len(warnings), 1)
        self.assertIn("compute/region", warnings[0])
        self.assertIn("europe-west1", warnings[0])

        # 3. No CLI flag and no compute/region -> prompts user with default us-central1
        gcloud_empty = FakeGcloud(config_values={"compute/region": ""})
        region = cbr.resolve_region(
            None,
            gcloud=gcloud_empty,
            assume_yes=False,
            prompt_fn=lambda _: "",
            warn_fn=warnings.append,
        )
        self.assertEqual(region, "us-central1")

        # 4. User enters custom region at prompt
        region = cbr.resolve_region(
            None,
            gcloud=gcloud_empty,
            assume_yes=False,
            prompt_fn=lambda _: "asia-east1",
            warn_fn=warnings.append,
        )
        self.assertEqual(region, "asia-east1")

        # 5. With -y/--yes, uses us-central1 without calling prompt_fn
        prompt_called = False

        def fail_prompt(_: str) -> str:
            nonlocal prompt_called
            prompt_called = True
            return ""

        region = cbr.resolve_region(
            None,
            gcloud=gcloud_empty,
            assume_yes=True,
            prompt_fn=fail_prompt,
            warn_fn=warnings.append,
        )
        self.assertEqual(region, "us-central1")
        self.assertFalse(prompt_called)

    def test_resolve_service_account(self) -> None:
        cases = [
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
        ]
        for raw, worker_proj, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(
                    cbr.resolve_service_account(raw, worker_proj), expected
                )


class BootstrapTests(unittest.TestCase):
    """Tests for bootstrapping worker project, SA, bucket, and sandbox project permissions."""

    def test_bootstrap_default_sa_and_new_bucket_needs_no_confirmation(self) -> None:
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

        # No confirmation needed when creating a new bucket and using default SA
        self.assertEqual(confirm_prompts, [])
        self.assertIn(sa_spec.email, gcloud.existing_sas)
        self.assertIn("harbor-jobs-worker-proj", gcloud.existing_buckets)

        # SA has Editor + IAM Security Admin on both sandbox projects
        sa_member = f"serviceAccount:{sa_spec.email}"
        for sb in ("sandbox-1", "sandbox-2"):
            bindings = {
                b["role"]: b["members"] for b in gcloud.project_policies[sb]["bindings"]
            }
            self.assertIn(sa_member, bindings["roles/editor"])
            self.assertIn(sa_member, bindings["roles/iam.securityAdmin"])

        # Current user has Token Creator + Service Account User on the SA
        sa_bindings = {
            b["role"]: b["members"]
            for b in gcloud.sa_policies[sa_spec.email]["bindings"]
        }
        self.assertIn(
            "user:alice@example.com",
            sa_bindings["roles/iam.serviceAccountTokenCreator"],
        )
        self.assertIn(
            "user:alice@example.com", sa_bindings["roles/iam.serviceAccountUser"]
        )

        # SA has write access to the jobs bucket
        bucket_bindings = {
            b["role"]: b["members"]
            for b in gcloud.bucket_policies["harbor-jobs-worker-proj"]["bindings"]
        }
        self.assertIn(sa_member, bucket_bindings["roles/storage.objectAdmin"])
        self.assertIn(sa_member, bucket_bindings["roles/storage.legacyBucketReader"])

    def test_existing_bucket_requires_confirmation_before_granting_sa_access(
        self,
    ) -> None:
        gcloud = FakeGcloud(
            config_values={"account": "alice@example.com"},
            existing_buckets={"existing-bucket"},
        )
        confirm_prompts: list[str] = []
        sa_spec = cbr.resolve_service_account(None, "worker-proj")

        # Declining confirmation aborts granting bucket IAM
        with self.assertRaises(cbr.ConfigError):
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
        self.assertEqual(len(confirm_prompts), 1)
        self.assertIn("existing-bucket", confirm_prompts[0])

    def test_custom_sa_requires_confirmation_for_user_token_creator_grant(self) -> None:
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

        # Prompted specifically for granting token creator / actAs on custom SA
        self.assertEqual(len(confirm_prompts), 1)
        self.assertIn(
            "custom-sa@worker-proj.iam.gserviceaccount.com", confirm_prompts[0]
        )
        # Sandbox project roles were granted
        sa_member = f"serviceAccount:{sa_email}"
        sb_bindings = {
            b["role"]: b["members"]
            for b in gcloud.project_policies["sandbox-1"]["bindings"]
        }
        self.assertIn(sa_member, sb_bindings["roles/editor"])
        self.assertIn(sa_member, sb_bindings["roles/iam.securityAdmin"])


class StagingAndCloudBuildConfigTests(unittest.TestCase):
    """Tests for deterministic host-file staging and Cloud Build config generation."""

    def test_create_staged_archive_includes_task_plugin_skill_and_mcp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "README.md").write_text("# Workspace Root\n", encoding="utf-8")
            task_dir = root / "examples" / "sample-task"
            (task_dir / "environment").mkdir(parents=True)
            (task_dir / "task.toml").write_text(
                'name = "sample-task"\n', encoding="utf-8"
            )
            (task_dir / "instruction.md").write_text("# Sample\n", encoding="utf-8")

            plugin_dir = root / ".local" / "my-plugin"
            plugin_dir.mkdir(parents=True)
            (plugin_dir / "plugin.json").write_text(
                '{"name": "my-plugin"}', encoding="utf-8"
            )

            skill_dir = root / "ext-skill"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("# Skill\n", encoding="utf-8")

            mcp_file = root / "google-developer-knowledge.json"
            mcp_file.write_text('{"mcpServers": {}}', encoding="utf-8")

            out_tar = root / "staged.tar.gz"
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
                workspace_root=root,
            )

            self.assertEqual(staged.remote_task_path, "/workspace/examples/sample-task")
            self.assertEqual(staged.remote_plugin_path, "/workspace/.local/my-plugin")
            self.assertEqual(
                staged.remote_skills,
                ["/workspace/ext-skill", "https://github.com/org/repo"],
            )
            self.assertEqual(
                staged.remote_mcp_configs,
                ["/workspace/google-developer-knowledge.json"],
            )

            with tarfile.open(out_tar, "r:gz") as tf:
                names = set(tf.getnames())
            self.assertIn("README.md", names)
            self.assertIn("examples/sample-task/task.toml", names)
            self.assertIn(".local/my-plugin/plugin.json", names)
            self.assertIn("ext-skill/SKILL.md", names)
            self.assertIn("google-developer-knowledge.json", names)
            self.assertIn(".trial_env.json", names)

    def test_gitignore_gcloudignore_and_explicit_includes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / ".gitignore").write_text(
                "# Ignore local and logs\njobs/\n.local/\n*.log\n/ignored_root_only/\n",
                encoding="utf-8",
            )
            (root / ".gcloudignore").write_text(
                "#!include:.gitignore\nbuild_cache/\n",
                encoding="utf-8",
            )
            (root / "README.md").write_text("# Repo\n", encoding="utf-8")
            (root / "debug.log").write_text("log data\n", encoding="utf-8")
            (root / "jobs" / "old_job").mkdir(parents=True)
            (root / "jobs" / "old_job" / "result.json").write_text(
                "{}", encoding="utf-8"
            )
            (root / "build_cache").mkdir(parents=True)
            (root / "build_cache" / "blob.bin").write_text("bin", encoding="utf-8")
            (root / "ignored_root_only").mkdir(parents=True)
            (root / "ignored_root_only" / "skip.txt").write_text(
                "skip", encoding="utf-8"
            )

            # Ignored .local sibling that was NOT requested -> must stay excluded
            (root / ".local" / "unreferenced").mkdir(parents=True)
            (root / ".local" / "unreferenced" / "secret.txt").write_text(
                "nope", encoding="utf-8"
            )

            # Task inside .local -> automatically force-included at exact relative path
            task_dir = root / ".local" / "two-plugins" / "tasks" / "bq-task"
            task_dir.mkdir(parents=True)
            (task_dir / "task.toml").write_text('name = "bq-task"\n', encoding="utf-8")
            (task_dir / "instruction.md").write_text("# Task\n", encoding="utf-8")
            (task_dir / "__pycache__").mkdir(parents=True)
            (task_dir / "__pycache__" / "mod.pyc").write_bytes(b"123")

            # Explicitly included folder inside .local via include_paths (--include)
            extra_dir = root / ".local" / "shared-assets"
            extra_dir.mkdir(parents=True)
            (extra_dir / "data.json").write_text('{"ok": true}\n', encoding="utf-8")

            out_tar = root / "staged.tar.gz"
            staged = cbr.create_staged_archive(
                task_path=task_dir,
                skill_paths=[],
                mcp_config_paths=[],
                include_paths=[extra_dir],
                trial_env={},
                output_tar_gz=out_tar,
                workspace_root=root,
            )

            self.assertEqual(
                staged.remote_task_path,
                "/workspace/.local/two-plugins/tasks/bq-task",
            )
            with tarfile.open(out_tar, "r:gz") as tf:
                names = set(tf.getnames())

            self.assertIn("README.md", names)
            self.assertIn(".local/two-plugins/tasks/bq-task/task.toml", names)
            self.assertIn(".local/shared-assets/data.json", names)
            self.assertNotIn("debug.log", names)
            self.assertNotIn("jobs/old_job/result.json", names)
            self.assertNotIn("build_cache/blob.bin", names)
            self.assertNotIn("ignored_root_only/skip.txt", names)
            self.assertNotIn(".local/unreferenced/secret.txt", names)
            self.assertNotIn(
                ".local/two-plugins/tasks/bq-task/__pycache__/mod.pyc", names
            )

    def _sample_task(self, root: pathlib.Path) -> pathlib.Path:
        task_dir = root / "examples" / "sample-task"
        task_dir.mkdir(parents=True)
        (task_dir / "task.toml").write_text('name = "sample-task"\n', encoding="utf-8")
        (task_dir / "instruction.md").write_text("# Sample\n", encoding="utf-8")
        return task_dir

    def _plugin_bundle(self, root: pathlib.Path) -> pathlib.Path:
        # A marketplace-style folder: plugins/google-cloud with agy + Codex manifests.
        bundle = root / ".local" / "two-plugins" / "argon"
        plugin = bundle / "plugins" / "google-cloud"
        (plugin / "skills" / "dk").mkdir(parents=True)
        (plugin / ".codex-plugin").mkdir()
        (plugin / "plugin.json").write_text(
            '{"name": "google-cloud"}', encoding="utf-8"
        )
        (plugin / ".codex-plugin" / "plugin.json").write_text(
            '{"name": "google-cloud", "version": "1.2.3"}', encoding="utf-8"
        )
        (plugin / "skills" / "dk" / "SKILL.md").write_text(
            "---\nname: dk\n---\n# DK\n", encoding="utf-8"
        )
        return bundle

    def _read_tar(self, out_tar: pathlib.Path) -> tuple[set[str], dict[str, Any], str]:
        with tarfile.open(out_tar, "r:gz") as tf:
            names = set(tf.getnames())
            spec = json.loads(_tar_member_bytes(tf, ".trial_spec.json").decode("utf-8"))
            step_sh = _tar_member_bytes(tf, ".cloudbuild_runner_step.sh").decode(
                "utf-8"
            )
        return names, spec, step_sh

    def test_skills_and_plugins_are_staged_separately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / ".gitignore").write_text(".local/\n", encoding="utf-8")
            task_dir = self._sample_task(root)
            bundle = self._plugin_bundle(root)
            native_skill = root / ".local" / "my-skill"
            native_skill.mkdir(parents=True)
            (native_skill / "SKILL.md").write_text("# Native Skill\n", encoding="utf-8")

            out_tar = root / "staged.tar.gz"
            staged = cbr.create_staged_archive(
                task_path=task_dir,
                plugin_paths=[bundle],
                skill_paths=[str(native_skill)],
                mcp_config_paths=[],
                trial_env={},
                output_tar_gz=out_tar,
                workspace_root=root,
                harbor_args=["-a", "antigravity-cli"],
            )
            names, spec, step_sh = self._read_tar(out_tar)

        self.assertEqual(
            staged.remote_plugin_path, "/workspace/.local/two-plugins/argon"
        )
        self.assertEqual(staged.remote_skills, ["/workspace/.local/my-skill"])
        self.assertEqual(
            spec["remote_plugin_paths"], ["/workspace/.local/two-plugins/argon"]
        )
        self.assertIn(
            ".local/two-plugins/argon/plugins/google-cloud/plugin.json", names
        )
        self.assertIn(".local/my-skill/SKILL.md", names)
        self.assertEqual(
            spec["harbor_args"][-2:], ["--skill", "/workspace/.local/my-skill"]
        )
        self.assertNotIn("/workspace/.local/two-plugins/argon", spec["harbor_args"])
        # Not a Codex run: no generated Codex plugin config.
        self.assertNotIn(".harbor_codex_plugins.toml", names)
        self.assertIn('export HARBOR_PLUGINS_DIR="${PLUGIN_HOST_DIR}"', step_sh)
        self.assertNotIn("GOOGLE_CLOUD_DEVELOPER_PLUGIN", step_sh)
        self.assertIn(
            'tail -n +1 -F "${EFFECTIVE_WS}/jobs/${BUILD_ID}/job.log"', step_sh
        )

    def test_plugin_bundle_passed_as_skill_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            task_dir = self._sample_task(root)
            bundle = self._plugin_bundle(root)
            with self.assertRaisesRegex(cbr.ConfigError, "--plugin"):
                cbr.create_staged_archive(
                    task_path=task_dir,
                    skill_paths=[str(bundle)],
                    mcp_config_paths=[],
                    trial_env={},
                    output_tar_gz=root / "staged.tar.gz",
                    workspace_root=root,
                )

    def test_find_plugins_reads_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bundle = self._plugin_bundle(root)
            saas = root / "saas"
            saas.mkdir()
            (saas / "plugin.json").write_text(
                '{"name": "google-cloud-express"}', encoding="utf-8"
            )
            found = cbr.find_plugins([bundle, saas])
        self.assertEqual(
            [(p.name, p.version) for p in found],
            [("google-cloud", "1.2.3"), ("google-cloud-express", "0.0.0-local")],
        )

    def test_codex_runs_get_generated_plugin_config(self) -> None:
        cases = [
            ("codex run", ["-a", "codex"], True),
            (
                "codex with explicit config",
                ["-a", "codex", "--ak", "config=/x.toml"],
                False,
            ),
            ("agy run", ["-a", "antigravity-cli"], False),
        ]
        for name, harbor_args, expect_config in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                task_dir = self._sample_task(root)
                bundle = self._plugin_bundle(root)
                out_tar = root / "staged.tar.gz"
                cbr.create_staged_archive(
                    task_path=task_dir,
                    plugin_paths=[bundle],
                    skill_paths=[],
                    mcp_config_paths=[],
                    trial_env={},
                    output_tar_gz=out_tar,
                    workspace_root=root,
                    harbor_args=harbor_args,
                )
                with tarfile.open(out_tar, "r:gz") as tf:
                    names = set(tf.getnames())
                    spec = json.loads(_tar_member_bytes(tf, ".trial_spec.json"))
                    toml = (
                        _tar_member_bytes(tf, ".harbor_codex_plugins.toml").decode(
                            "utf-8"
                        )
                        if ".harbor_codex_plugins.toml" in names
                        else ""
                    )
                generated = "config=/workspace/.harbor_codex_plugins.toml"
                self.assertEqual(generated in spec["harbor_args"], expect_config)
                if expect_config:
                    self.assertIn("[marketplaces.harbor-local]", toml)
                    self.assertIn('source = "/agent_handoff/plugins"', toml)
                    self.assertIn('[plugins."google-cloud@harbor-local"]', toml)

    def test_local_binary_path_is_staged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / ".gitignore").write_text(".local/\n", encoding="utf-8")
            task_dir = self._sample_task(root)
            binary = root / ".local" / "agy-patched" / "agy"
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b"ELF")
            out_tar = root / "staged.tar.gz"
            cbr.create_staged_archive(
                task_path=task_dir,
                skill_paths=[],
                mcp_config_paths=[],
                trial_env={},
                output_tar_gz=out_tar,
                workspace_root=root,
                harbor_args=[
                    "-a",
                    "antigravity-cli",
                    "--ak",
                    "binary_path=.local/agy-patched/agy",
                ],
            )
            names, spec, _ = self._read_tar(out_tar)
        self.assertIn(".local/agy-patched/agy", names)
        self.assertIn(
            "binary_path=/workspace/.local/agy-patched/agy", spec["harbor_args"]
        )

    def test_derive_google_mcp_servers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            a = root / "a.json"
            a.write_text(
                '{"mcpServers": {"google-developer-knowledge": {}}}', encoding="utf-8"
            )
            b = root / "b.json"
            b.write_text(
                '{"mcpServers": {"bigquery": {}, "google-developer-knowledge": {}}}',
                encoding="utf-8",
            )
            self.assertEqual(
                cbr.derive_google_mcp_servers([a, b]),
                "google-developer-knowledge,bigquery",
            )
            self.assertEqual(cbr.derive_google_mcp_servers([]), "")

    def test_run_context_redacts_secrets(self) -> None:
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
        self.assertEqual(ctx["env"]["AGY_ADC_AUTH"], "true")
        self.assertEqual(ctx["env"]["GEMINI_API_KEY"], "auto")
        self.assertEqual(ctx["env"]["OPENAI_API_KEY"], "[REDACTED]")
        self.assertEqual(ctx["env"]["GOOGLE_ADC_JSON"], "[REDACTED]")
        self.assertEqual(ctx["env"]["GOOGLE_CLOUD_PROJECT"], "sandbox-1")
        self.assertNotIn("HARBOR_RUN_CONTEXT", ctx["env"])
        self.assertNotIn("PATH", ctx["env"])
        self.assertIn("OPENAI_API_KEY=[REDACTED]", ctx["harbor_command"])
        self.assertIn("FOO=bar", ctx["harbor_command"])
        self.assertNotIn("sk-secret", json.dumps(ctx))
        self.assertEqual(ctx["cloud_build_id"], "b1")

    def test_cloudbuild_config_machine_type_validation_and_proto_parsing(self) -> None:
        # 1. Default CLI and config machine_type must be E2_HIGHCPU_8
        parsed_args = cbr.parse_args(["-p", "examples/gcs-bucket"])
        self.assertEqual(parsed_args.machine_type, "E2_HIGHCPU_8")

        default_cfg = cbr.build_cloudbuild_config(
            sa_project="worker-proj",
            sa_email="harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com",
            bucket_name="harbor-jobs-worker-proj",
            source_gcs_uri="gs://harbor-jobs-worker-proj/staging/abc123.tar.gz",
        )
        self.assertEqual(default_cfg["options"]["machineType"], "E2_HIGHCPU_8")
        self.assertEqual(
            default_cfg["source"],
            {
                "storageSource": {
                    "bucket": "harbor-jobs-worker-proj",
                    "object": "staging/abc123.tar.gz",
                }
            },
        )

        # 2. Parameterized valid machine types (including lowercase/hyphenated and UNSPECIFIED)
        valid_cases = [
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
        ]
        for raw_mt, expected_mt in valid_cases:
            with self.subTest(machine_type=raw_mt):
                cfg = cbr.build_cloudbuild_config(
                    sa_project="worker-proj",
                    sa_email="harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com",
                    bucket_name="harbor-jobs-worker-proj",
                    machine_type=raw_mt,
                )
                self.assertEqual(cfg["options"].get("machineType"), expected_mt)

        # 3. Invalid machine types (e.g. E2_STANDARD_4) must raise ConfigError
        for invalid_mt in ("E2_STANDARD_4", "e2-standard-4", "N2_STANDARD_8"):
            with (
                self.subTest(invalid_machine_type=invalid_mt),
                self.assertRaises(cbr.ConfigError),
            ):
                cbr.build_cloudbuild_config(
                    sa_project="worker-proj",
                    sa_email="harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com",
                    bucket_name="harbor-jobs-worker-proj",
                    machine_type=invalid_mt,
                )

        # 4. Opt-in integration check (HARBOR_TEST_GCLOUD_SDK=1): validate against gcloud's own
        # protobuf parser + CreateBuildConfig(--no-source). It imports the host Cloud SDK, which
        # builds a real Cloud Storage client, so it needs authenticated gcloud credentials (and
        # `cffi` when context-aware mTLS is enabled). Skipped by default to keep unit tests hermetic.
        import shutil
        import subprocess

        gcloud_bin = shutil.which("gcloud")
        if gcloud_bin and os.environ.get("HARBOR_TEST_GCLOUD_SDK") == "1":
            sdk_lib = pathlib.Path(gcloud_bin).resolve().parent.parent / "lib"
            if sdk_lib.is_dir():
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
                # core/project only names the default staging bucket; keep the developer's
                # credentials so the SDK can construct its storage client.
                proc = subprocess.run(
                    ["python3", "-c", check_code],
                    input=json.dumps(default_cfg),
                    text=True,
                    capture_output=True,
                    check=False,
                    env={"CLOUDSDK_CORE_PROJECT": "worker-proj", **os.environ},
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)


class SchedulerAndAssemblyTests(unittest.TestCase):
    """Tests for sandbox project rotation, polling interval enforcement, and multi-trial job assembly."""

    def test_scheduler_rotates_sandbox_projects_and_respects_concurrency(self) -> None:
        gcloud = FakeGcloud()
        # 4 trials across 2 sandbox projects
        # Build 1 finishes on poll 1; Build 2 finishes on poll 2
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
                attempt_index=1,
                source_gcs_uri="gs://b/s.tar.gz",
                remote_task_path="/workspace/tasks/task-a",
            ),
            cbr.TrialBuildItem(
                task_name="task-a",
                attempt_index=2,
                source_gcs_uri="gs://b/s.tar.gz",
                remote_task_path="/workspace/tasks/task-a",
            ),
            cbr.TrialBuildItem(
                task_name="task-a",
                attempt_index=3,
                source_gcs_uri="gs://b/s.tar.gz",
                remote_task_path="/workspace/tasks/task-a",
            ),
            cbr.TrialBuildItem(
                task_name="task-a",
                attempt_index=4,
                source_gcs_uri="gs://b/s.tar.gz",
                remote_task_path="/workspace/tasks/task-a",
            ),
        ]

        completed = cbr.run_builds_with_project_pool(
            trials=trials,
            sandbox_projects=["sb-proj-1", "sb-proj-2"],
            worker_project="worker-proj",
            region="us-central1",
            bucket_name="harbor-jobs-worker-proj",
            sa_email="harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com",
            harbor_args=["-a", "oracle"],
            remote_plugin_path="",
            machine_type="E2_HIGHCPU_8",
            disk_size_gb=100,
            timeout_sec=5400,
            worker_pool="",
            poll_interval_sec=10,  # should be clamped to >= 30s!
            gcloud=gcloud,
            sleep_fn=sleeps.append,
        )

        self.assertEqual(len(completed), 4)
        # Every submitted build must pass --no-source so gcloud does not re-stage to <project>_cloudbuild
        for sub_build in gcloud.submitted_builds:
            self.assertIn("--no-source", sub_build["args"])
            self.assertNotIn("gs://b/s.tar.gz", sub_build["args"])
        # Polling interval must never be less than 30 seconds
        self.assertTrue(all(s >= 30 for s in sleeps))
        # Check that sandbox projects were rotated across the 4 builds
        assigned_projects = [c.sandbox_project for c in completed]
        self.assertEqual(assigned_projects.count("sb-proj-1"), 2)
        self.assertEqual(assigned_projects.count("sb-proj-2"), 2)
        self.assertEqual(
            [c.status for c in completed], ["SUCCESS", "FAILURE", "SUCCESS", "SUCCESS"]
        )

    def test_assemble_multi_trial_job_results_and_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            build1_dir = root / "build_1"
            build2_dir = root / "build_2"
            assembled_dir = root / "jobs" / "assembled-job"

            self._write_mock_single_trial_job(
                build1_dir,
                trial_name="sample-task__aaa111",
                reward=1.0,
                det_score=1.0,
                judge_score=1.0,
                started_at="2026-10-21T10:00:00Z",
                finished_at="2026-10-21T10:05:00Z",
                n_input=1000,
                n_cache=800,
                n_output=200,
                cost_usd=0.05,
            )
            self._write_mock_single_trial_job(
                build2_dir,
                trial_name="sample-task__bbb222",
                reward=0.0,
                det_score=0.0,
                judge_score=0.5,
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

            self.assertEqual(job_result["n_total_trials"], 2)
            stats = job_result["stats"]
            self.assertEqual(stats["n_completed_trials"], 2)
            self.assertEqual(stats["n_errored_trials"], 0)
            self.assertEqual(stats["n_input_tokens"], 3000)
            self.assertEqual(stats["n_cache_tokens"], 2300)
            self.assertEqual(stats["n_output_tokens"], 500)
            self.assertAlmostEqual(stats["cost_usd"], 0.15)

            eval_stats = stats["evals"]["antigravity-cli__gemini-4-argon__adhoc"]
            self.assertEqual(eval_stats["n_trials"], 2)
            metrics = eval_stats["metrics"][0]
            self.assertAlmostEqual(metrics["reward"], 0.5)
            self.assertAlmostEqual(metrics["deterministic_score"], 0.5)
            self.assertAlmostEqual(metrics["judge_score"], 0.75)

            # Verify trial directories were copied and trial config.json / result.json updated
            # with unified job_id and project/region tags in environment.kwargs
            for trial_name, expected_sb, expected_bid in (
                ("sample-task__aaa111", "sb-proj-1", "build_1"),
                ("sample-task__bbb222", "sb-proj-2", "build_2"),
            ):
                with self.subTest(trial=trial_name):
                    t_cfg = json.loads(
                        (assembled_dir / trial_name / "config.json").read_text(
                            encoding="utf-8"
                        )
                    )
                    t_res = json.loads(
                        (assembled_dir / trial_name / "result.json").read_text(
                            encoding="utf-8"
                        )
                    )
                    self.assertEqual(t_cfg["job_id"], job_result["id"])
                    self.assertEqual(t_cfg["trials_dir"], str(assembled_dir))
                    self.assertEqual(t_res["config"]["job_id"], job_result["id"])
                    self.assertEqual(t_res["config"]["trials_dir"], str(assembled_dir))

                    expected_kwargs = {
                        "sandbox_project": expected_sb,
                        "worker_project": "worker-proj",
                        "region": "europe-west4",
                        "cloud_build_id": expected_bid,
                    }
                    self.assertEqual(
                        t_cfg["environment"].get("kwargs"), expected_kwargs
                    )
                    self.assertEqual(
                        t_res["config"]["environment"].get("kwargs"), expected_kwargs
                    )

            # Validate against Harbor's actual Pydantic models and JobScanner if available
            # (Harbor is optional).
            try:
                from harbor.models.job.result import (  # ty: ignore[unresolved-import]
                    JobResult,
                )
                from harbor.models.trial.config import (  # ty: ignore[unresolved-import]
                    TrialConfig,
                )
                from harbor.models.trial.result import (  # ty: ignore[unresolved-import]
                    TrialResult,
                )
                from harbor.viewer.scanner import (  # ty: ignore[unresolved-import]
                    JobScanner,
                )
            except ImportError:
                pass
            else:
                parsed = JobResult.model_validate_json(
                    (assembled_dir / "result.json").read_text(encoding="utf-8")
                )
                self.assertEqual(parsed.n_total_trials, 2)
                for trial_name in ("sample-task__aaa111", "sample-task__bbb222"):
                    tc = TrialConfig.model_validate_json(
                        (assembled_dir / trial_name / "config.json").read_text(
                            encoding="utf-8"
                        )
                    )
                    tr = TrialResult.model_validate_json(
                        (assembled_dir / trial_name / "result.json").read_text(
                            encoding="utf-8"
                        )
                    )
                    self.assertEqual(tc.environment.kwargs["region"], "europe-west4")
                    self.assertEqual(
                        tr.config.environment.kwargs["worker_project"], "worker-proj"
                    )
                scanner = JobScanner(root / "jobs")
                self.assertIn("assembled-job", scanner.list_jobs())
                self.assertIsNotNone(scanner.get_job_result("assembled-job"))
                self.assertEqual(len(scanner.list_trials("assembled-job")), 2)

    def test_unique_gcs_job_folder_name_generation(self) -> None:
        for base_name in ("2026-10-22__15-53-11", "my-custom-job"):
            with self.subTest(base_name=base_name):
                names = {cbr.generate_gcs_job_name(base_name) for _ in range(20)}
                self.assertEqual(len(names), 20)
                for gcs_name in names:
                    self.assertTrue(gcs_name.startswith(f"{base_name}__"))
                    suffix = gcs_name.removeprefix(f"{base_name}__")
                    self.assertEqual(len(suffix), 7)
                    self.assertTrue(suffix.isalnum())

    def test_embedded_scripts_syntax(self) -> None:
        import re
        import subprocess

        # Embedded Cloud Build bash entrypoint must pass bash -n
        proc = subprocess.run(
            ["bash", "-n"],
            input=cbr.CLOUDBUILD_STEP_SCRIPT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        # gcr.io/google.com/cloudsdktool/google-cloud-cli:slim is Debian 13 (trixie):
        # must install docker-cli, docker-compose, and docker-buildx (not Ubuntu's docker-compose-v2)
        self.assertIn("docker-cli", cbr.CLOUDBUILD_STEP_SCRIPT)
        self.assertIn("docker-compose", cbr.CLOUDBUILD_STEP_SCRIPT)
        self.assertIn("docker-buildx", cbr.CLOUDBUILD_STEP_SCRIPT)
        self.assertNotIn("docker-compose-v2", cbr.CLOUDBUILD_STEP_SCRIPT)
        # Cloud Build sets HOME=/builder/home; uv and harbor must install to /usr/local/bin
        self.assertIn('UV_INSTALL_DIR="/usr/local/bin"', cbr.CLOUDBUILD_STEP_SCRIPT)
        self.assertIn('UV_TOOL_BIN_DIR="/usr/local/bin"', cbr.CLOUDBUILD_STEP_SCRIPT)
        # Must bind-mount /workspace onto HOST_WS when /workspace is a named Docker volume
        self.assertIn(
            'nsenter -t 1 -m -- mount --bind /workspace "${HOST_WS}"',
            cbr.CLOUDBUILD_STEP_SCRIPT,
        )
        # Must start host ADC relay container on --net=host for per-trial bridge networks
        self.assertIn("harbor_host_metadata_relay", cbr.CLOUDBUILD_STEP_SCRIPT)
        self.assertIn(
            "--net=host",
            cbr.CLOUDBUILD_STEP_SCRIPT,
        )
        self.assertNotIn(
            '-p "${RELAY_PORT}:${RELAY_PORT}"',
            cbr.CLOUDBUILD_STEP_SCRIPT,
        )
        # Must exempt per-trial bridges from Cloud Build's host PREROUTING 169.254.169.254 DNAT
        self.assertIn(
            '-t nat -I PREROUTING 1 ! -i "\'"${CB_BR_NAME}"\'" -d 169.254.169.254/32 -j ACCEPT',
            cbr.CLOUDBUILD_STEP_SCRIPT,
        )
        # google-cloud-cli:slim omits /usr/bin/python3 out of the box:
        # 1. apt-get install python3 must precede the first python3 invocation in the step script.
        apt_idx = cbr.CLOUDBUILD_STEP_SCRIPT.index("apt-get install")
        first_py_idx = re.search(
            r"\bpython3\b",
            cbr.CLOUDBUILD_STEP_SCRIPT[apt_idx + len("apt-get install") :],
        )
        self.assertIsNotNone(first_py_idx)
        pre_apt = cbr.CLOUDBUILD_STEP_SCRIPT[:apt_idx]
        self.assertIsNone(
            re.search(r"\bpython3\b", pre_apt),
            msg="CLOUDBUILD_STEP_SCRIPT invokes python3 before apt-get install python3",
        )
        # 2. cb-adc-relay runs a fresh google-cloud-cli:slim container and must enter the step
        #    container's mount namespace (`nsenter -t 1 -m -- /usr/bin/python3`) rather than
        #    assuming python3 exists inside the fresh slim image.
        self.assertIn(
            "nsenter -t 1 -m -- /usr/bin/python3 -c",
            cbr.CLOUDBUILD_STEP_SCRIPT,
        )

    @staticmethod
    def _write_mock_single_trial_job(
        job_dir: pathlib.Path,
        *,
        trial_name: str,
        reward: float,
        det_score: float,
        judge_score: float,
        started_at: str,
        finished_at: str,
        n_input: int,
        n_cache: int,
        n_output: int,
        cost_usd: float,
    ) -> None:
        trial_dir = job_dir / trial_name
        trial_dir.mkdir(parents=True)
        (job_dir / "config.json").write_text(
            json.dumps(
                {
                    "agents": [
                        {
                            "name": "antigravity-cli",
                            "model_name": "google/gemini-4-argon",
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
                    "harbor": {"version": "0.24.0", "is_editable": False},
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
                "model_name": "google/gemini-4-argon",
            },
            "environment": {"type": "docker"},
            "verifier": {"disable": False},
            "job_id": "00000000-0000-0000-0000-000000000001",
        }
        (trial_dir / "config.json").write_text(
            json.dumps(trial_config), encoding="utf-8"
        )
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
                "version": "1.4.4",
                "model_info": {"name": "gemini-4-argon", "provider": "google"},
            },
            "agent_result": {
                "n_input_tokens": n_input,
                "n_cache_tokens": n_cache,
                "n_output_tokens": n_output,
                "cost_usd": cost_usd,
            },
            "verifier_result": {
                "rewards": {
                    "reward": reward,
                    "deterministic_score": det_score,
                    "judge_score": judge_score,
                }
            },
            "verifier_environment_mode": "separate",
            "exception_info": None,
            "started_at": started_at,
            "finished_at": finished_at,
        }
        (trial_dir / "result.json").write_text(
            json.dumps(trial_result), encoding="utf-8"
        )


class MetadataIsolationAndAmbientAdcTests(unittest.TestCase):
    """Tests for ambient GCE metadata support, host relay credentials, and strict metadata routing isolation."""

    def test_ambient_metadata_fallback_and_host_member(self) -> None:
        from unittest import mock

        meta_dir = SCRIPT_DIR.parent / "template" / "environment" / "metadata"
        if str(meta_dir) not in sys.path:
            sys.path.insert(0, str(meta_dir))
        import task_identity

        fake_creds = mock.MagicMock()
        fake_creds.service_account_email = (
            "harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com"
        )

        with mock.patch(
            "google.auth.compute_engine.Credentials", return_value=fake_creds
        ) as mock_ce:
            creds, info = task_identity.load_host_credentials("")

        mock_ce.assert_called_once_with()
        fake_creds.refresh.assert_called_once()
        self.assertIs(creds, fake_creds)
        self.assertEqual(
            info,
            {
                "client_email": "harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com"
            },
        )
        self.assertEqual(
            task_identity.host_member(creds, info, "ya29.fake"),
            "serviceAccount:harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com",
        )

    def test_host_relay_credentials_refresh_and_fallback(self) -> None:
        from unittest import mock

        meta_dir = SCRIPT_DIR.parent / "template" / "environment" / "metadata"
        if str(meta_dir) not in sys.path:
            sys.path.insert(0, str(meta_dir))
        import task_identity

        route_table = (
            "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
            "eth0\t00000000\t010012AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
        )
        with mock.patch("builtins.open", mock.mock_open(read_data=route_table)):
            gw_ip = task_identity._default_gateway_ip()
        self.assertEqual(gw_ip, "172.18.0.1")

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
        fake_resp = mock.MagicMock()
        fake_resp.__enter__.return_value.read.return_value = json.dumps(
            {
                "access_token": "ya29.refreshed",
                "expires_in": 3599,
            }
        ).encode("utf-8")
        with (
            mock.patch.object(
                task_identity, "_default_gateway_ip", return_value="172.18.0.1"
            ),
            mock.patch.object(
                task_identity.urllib.request, "urlopen", return_value=fake_resp
            ) as mock_urlopen,
        ):
            creds, info = task_identity.load_host_credentials(relay_payload)
            creds.refresh(None)

        self.assertEqual(creds.token, "ya29.refreshed")
        self.assertEqual(
            info["client_email"],
            "harbor-cloud-build-runner@worker-proj.iam.gserviceaccount.com",
        )
        req_arg = mock_urlopen.call_args[0][0]
        self.assertEqual(req_arg.full_url, "http://172.18.0.1:49152/token")
        self.assertEqual(req_arg.get_header("X-harbor-relay-secret"), "sec-123")

        # 2. If relay endpoint is temporarily unreachable, falls back to unexpired initial token
        with (
            mock.patch.object(
                task_identity, "_default_gateway_ip", return_value="172.18.0.1"
            ),
            mock.patch.object(
                task_identity.urllib.request,
                "urlopen",
                side_effect=RuntimeError("connection refused"),
            ),
            mock.patch.object(task_identity.time, "sleep"),
        ):
            creds2, _ = task_identity.load_host_credentials(relay_payload)
            creds2.refresh(None)
        self.assertEqual(creds2.token, "ya29.initial")
        self.assertTrue(creds2.valid)

    def test_metadata_ip_alias_binds_loopback(self) -> None:
        from unittest import mock

        meta_dir = SCRIPT_DIR.parent / "template" / "environment" / "metadata"
        if str(meta_dir) not in sys.path:
            sys.path.insert(0, str(meta_dir))
        import server

        calls: list[list[str]] = []
        with mock.patch.object(
            server.subprocess, "run", side_effect=lambda cmd, **kw: calls.append(cmd)
        ):
            server._ensure_metadata_ip_alias()

        self.assertEqual(
            calls, [["ip", "addr", "add", "169.254.169.254/32", "dev", "lo"]]
        )

    def test_cleanup_client_ip_registration_and_isolation(self) -> None:
        meta_dir = SCRIPT_DIR.parent / "template" / "environment" / "metadata"
        if str(meta_dir) not in sys.path:
            sys.path.insert(0, str(meta_dir))
        import server

        with tempfile.TemporaryDirectory() as tmp:
            handoff_dir = pathlib.Path(tmp)
            cleanup_ip_file = handoff_dir / ".cleanup_ip"
            cleanup_ip_file.write_text("172.18.0.9\n", encoding="utf-8")

            orig_handoff = server.HANDOFF_DIR
            server.HANDOFF_DIR = handoff_dir
            try:
                dummy_broker = object.__new__(server.MultiStageTokenBroker)
                dummy_broker._cleanup_ips = set()

                # Legacy IP-only fallback: non-matching IP returns False while .cleanup_ip is ingested and unlinked
                self.assertFalse(dummy_broker._is_cleanup_client("172.18.0.5"))
                self.assertFalse(cleanup_ip_file.exists())

                # Registered cleanup IP returns True when no capability was registered
                self.assertTrue(dummy_broker._is_cleanup_client("172.18.0.9"))
            finally:
                server.HANDOFF_DIR = orig_handoff

    def test_stage_capability_authentication_and_snat_isolation(self) -> None:
        import threading

        meta_dir = SCRIPT_DIR.parent / "template" / "environment" / "metadata"
        if str(meta_dir) not in sys.path:
            sys.path.insert(0, str(meta_dir))
        import server

        prov_cap = "a" * 64
        cleanup_cap = "b" * 64

        with tempfile.TemporaryDirectory() as tmp:
            handoff_dir = pathlib.Path(tmp)
            prov_file = handoff_dir / ".provision_ip"
            cleanup_file = handoff_dir / ".cleanup_ip"
            done_file = handoff_dir / ".provision_done"

            prov_file.write_text(f"cap:{prov_cap}\n10.89.40.3\n", encoding="utf-8")
            cleanup_file.write_text(
                f"cap:{cleanup_cap}\n10.89.40.4\n", encoding="utf-8"
            )

            orig_handoff = server.HANDOFF_DIR
            orig_done = server.PROVISION_DONE_FILE
            server.HANDOFF_DIR = handoff_dir
            server.PROVISION_DONE_FILE = done_file
            try:
                broker = object.__new__(server.MultiStageTokenBroker)
                broker._mode_lock = threading.Lock()
                broker._initial_mode = "auto"
                broker._mode = "auto"
                broker._admin_roles = ("inRole:roles/editor",)
                broker._cleanup_ips = set()
                broker._cleanup_caps = set()
                broker._source_creds = None
                broker.project_id = "test-proj"
                broker._request = None

                pre_done_cases = [
                    # (label, client_ip, stage_cap, expected_mode)
                    (
                        "provision_cap_despite_podman_snat_ip",
                        "10.89.40.1",
                        prov_cap,
                        "admin",
                    ),
                    ("provision_ip_without_cap_rejected", "10.89.40.3", "", "agent"),
                    (
                        "wrong_cap_from_provision_ip_rejected",
                        "10.89.40.3",
                        "c" * 64,
                        "agent",
                    ),
                    ("main_container_without_cap", "10.89.40.5", "", "agent"),
                    (
                        "cleanup_cap_despite_podman_snat_ip",
                        "10.89.40.1",
                        cleanup_cap,
                        "cleanup",
                    ),
                    ("cleanup_ip_without_cap_rejected", "10.89.40.4", "", "agent"),
                ]
                for label, ip, cap, expected in pre_done_cases:
                    with self.subTest(phase="before_provision_done", case=label):
                        self.assertEqual(
                            broker.effective_mode(client_ip=ip, stage_cap=cap),
                            expected,
                        )

                # Once .provision_done appears, provision capability is permanently revoked and .provision_ip unlinked,
                # while cleanup capability continues to work for shutdown safety-net cleanup.
                done_file.write_text("", encoding="utf-8")
                post_done_cases = [
                    (
                        "provision_cap_revoked_after_done",
                        "10.89.40.3",
                        prov_cap,
                        "agent",
                    ),
                    ("main_container_gets_agent", "10.89.40.5", "", "agent"),
                    (
                        "cleanup_cap_still_granted_after_done",
                        "10.89.40.1",
                        cleanup_cap,
                        "cleanup",
                    ),
                    (
                        "cleanup_ip_without_cap_still_rejected",
                        "10.89.40.4",
                        "",
                        "agent",
                    ),
                ]
                for label, ip, cap, expected in post_done_cases:
                    with self.subTest(phase="after_provision_done", case=label):
                        self.assertEqual(
                            broker.effective_mode(client_ip=ip, stage_cap=cap),
                            expected,
                        )
                self.assertFalse(prov_file.exists())
                self.assertFalse(cleanup_file.exists())
            finally:
                server.HANDOFF_DIR = orig_handoff
                server.PROVISION_DONE_FILE = orig_done

    def test_handoff_watcher_unlinks_cleanup_registration_without_http_traffic(
        self,
    ) -> None:
        import threading

        meta_dir = SCRIPT_DIR.parent / "template" / "environment" / "metadata"
        if str(meta_dir) not in sys.path:
            sys.path.insert(0, str(meta_dir))
        import server

        cleanup_cap = "d" * 64
        with tempfile.TemporaryDirectory() as tmp:
            handoff_dir = pathlib.Path(tmp)
            cleanup_file = handoff_dir / ".cleanup_ip"
            cleanup_file.write_text(
                f"cap:{cleanup_cap}\n10.89.40.4\n", encoding="utf-8"
            )

            orig_handoff = server.HANDOFF_DIR
            orig_done = server.PROVISION_DONE_FILE
            server.HANDOFF_DIR = handoff_dir
            server.PROVISION_DONE_FILE = handoff_dir / ".provision_done"
            try:
                broker = object.__new__(server.MultiStageTokenBroker)
                broker._mode_lock = threading.Lock()
                broker._initial_mode = "auto"
                broker._mode = "auto"
                broker._cleanup_ips = set()
                broker._cleanup_caps = set()

                broker._poll_handoff_state_once()
                self.assertFalse(
                    cleanup_file.exists(),
                    ".cleanup_ip must be ingested and unlinked proactively even when AGENT_AVAILABLE_ROLES=none",
                )
                self.assertEqual(
                    broker.effective_mode(
                        client_ip="10.89.40.1", stage_cap=cleanup_cap
                    ),
                    "cleanup",
                )
            finally:
                server.HANDOFF_DIR = orig_handoff
                server.PROVISION_DONE_FILE = orig_done

    def test_metadata_handler_and_cleanup_helper_exchange_stage_capability_over_http(
        self,
    ) -> None:
        import importlib.util
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer
        from unittest import mock

        meta_dir = SCRIPT_DIR.parent / "template" / "environment" / "metadata"
        if str(meta_dir) not in sys.path:
            sys.path.insert(0, str(meta_dir))
        import server

        admin_token_path = (
            SCRIPT_DIR.parent
            / "template"
            / "environment"
            / "scripts"
            / "google-cloud-admin-token.py"
        )
        spec = importlib.util.spec_from_file_location(
            "google_cloud_admin_token", admin_token_path
        )
        assert spec and spec.loader
        admin_token_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(admin_token_mod)

        prov_cap = "e" * 64
        cleanup_cap = "f" * 64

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

        with tempfile.TemporaryDirectory() as tmp:
            handoff_dir = pathlib.Path(tmp)
            (handoff_dir / ".provision_ip").write_text(
                f"cap:{prov_cap}\n10.89.40.3\n", encoding="utf-8"
            )
            (handoff_dir / ".cleanup_ip").write_text(
                f"cap:{cleanup_cap}\n10.89.40.4\n", encoding="utf-8"
            )
            cap_file = handoff_dir / "cleanup_cap_local"
            cap_file.write_text(f"{cleanup_cap}\n", encoding="utf-8")

            orig_handoff = server.HANDOFF_DIR
            orig_done = server.PROVISION_DONE_FILE
            orig_broker = getattr(server.MetadataHandler, "broker", None)
            server.HANDOFF_DIR = handoff_dir
            server.PROVISION_DONE_FILE = handoff_dir / ".provision_done"

            broker = object.__new__(server.MultiStageTokenBroker)
            broker._mode_lock = threading.Lock()
            broker._initial_mode = "auto"
            broker._mode = "auto"
            broker._allow_identity_token = False
            broker._judge_unlock_secret = None
            broker._admin_roles = ("inRole:roles/editor",)
            broker._cleanup_ips = set()
            broker._cleanup_caps = set()
            broker._source_creds = None
            broker._request = None
            broker._admin_set = _StaticCredSet("ya29.admin-stage1")
            broker._agent_set = _StaticCredSet("ya29.agent-stage2")
            broker._judge_set = _StaticCredSet("ya29.judge")
            broker.principal_email = "runner@test-proj.iam.gserviceaccount.com"
            broker.project_id = "test-proj"
            broker.numeric_project_id = "123456789"
            broker.zone = "europe-west4-a"

            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.MetadataHandler)
            port = httpd.server_address[1]
            server.MetadataHandler.broker = broker
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                token_url = f"http://127.0.0.1:{port}/computeMetadata/v1/instance/service-accounts/default/token"

                # 1. Request without X-Metadata-Stage-Cap gets agent token even from 127.0.0.1 once cap is registered
                req_no_cap = urllib.request.Request(
                    token_url, headers={"Metadata-Flavor": "Google"}
                )
                with urllib.request.urlopen(req_no_cap, timeout=5) as resp:
                    self.assertEqual(
                        json.loads(resp.read())["access_token"], "ya29.agent-stage2"
                    )

                # 2. Request with provision X-Metadata-Stage-Cap gets admin token
                req_prov = urllib.request.Request(
                    token_url,
                    headers={
                        "Metadata-Flavor": "Google",
                        server.STAGE_CAP_HEADER: prov_cap,
                    },
                )
                with urllib.request.urlopen(req_prov, timeout=5) as resp:
                    self.assertEqual(
                        json.loads(resp.read())["access_token"], "ya29.admin-stage1"
                    )

                # 3. google-cloud-admin-token.py sends cleanup capability header and receives cleanup admin token
                with (
                    mock.patch.object(admin_token_mod, "METADATA_TOKEN_URL", token_url),
                    mock.patch.object(
                        admin_token_mod, "CLEANUP_CAP_FILE", str(cap_file)
                    ),
                    mock.patch.object(
                        server,
                        "ScopedCredentialSet",
                        lambda *a, **kw: _StaticCredSet("ya29.cleanup-admin"),
                    ),
                ):
                    self.assertEqual(
                        admin_token_mod._fetch_from_sidecar(), "ya29.cleanup-admin"
                    )
            finally:
                httpd.shutdown()
                httpd.server_close()
                if orig_broker is not None:
                    server.MetadataHandler.broker = orig_broker
                server.HANDOFF_DIR = orig_handoff
                server.PROVISION_DONE_FILE = orig_done

    def test_non_metadata_entrypoints_block_direct_host_metadata(self) -> None:
        template_dir = SCRIPT_DIR.parent / "template"
        scripts_to_check = [
            template_dir
            / "environment"
            / "scripts"
            / "setup-google-cloud-metadata-route.sh",
            template_dir
            / "environment"
            / "scripts"
            / "google-cloud-provision-entrypoint.sh",
            template_dir
            / "environment"
            / "scripts"
            / "google-cloud-main-entrypoint.sh",
            template_dir
            / "environment"
            / "scripts"
            / "google-cloud-cleanup-entrypoint.sh",
            template_dir / "tests" / "resources" / "test.sh",
            template_dir / "tests" / "resources" / "Dockerfile",
        ]
        for script_path in scripts_to_check:
            content = script_path.read_text(encoding="utf-8")
            self.assertIn(
                "ip route replace unreachable 169.254.169.254/32",
                content,
                msg=f"{script_path.name} must block direct access to 169.254.169.254/32",
            )
            self.assertNotIn(
                "ip route del 169.254.169.254/32",
                content,
                msg=f"{script_path.name} must never delete the 169.254.169.254/32 route (would expose host metadata on GCE)",
            )
            self.assertNotIn(
                "ip route replace 169.254.169.254/32 via",
                content,
                msg=(
                    f"{script_path.name} must never route 169.254.169.254/32 over the bridge "
                    "(triggers Podman netavark MASQUERADE SNAT; use loopback forwarder instead)"
                ),
            )

    def test_dns_forwarder_udp_and_tcp(self) -> None:
        import socket
        import threading

        meta_dir = SCRIPT_DIR.parent / "template" / "environment" / "metadata"
        if str(meta_dir) not in sys.path:
            sys.path.insert(0, str(meta_dir))
        import server

        # Start fake upstream UDP and TCP DNS servers on 127.0.0.1
        upstream_udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        upstream_udp.bind(("127.0.0.1", 0))
        up_port = upstream_udp.getsockname()[1]

        upstream_tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        upstream_tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            upstream_tcp.bind(("127.0.0.1", up_port))
        except OSError:
            upstream_udp.close()
            upstream_tcp.close()
            return
        upstream_tcp.listen(5)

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

        # Find a free port for the forwarder
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        fwd_port = probe.getsockname()[1]
        probe.close()

        orig_upstreams = server.DNS_UPSTREAMS
        server.DNS_UPSTREAMS = (("127.0.0.1", up_port),)
        try:
            server._start_dns_forwarder(bind_host="127.0.0.1", port=fwd_port)

            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as cli_udp:
                cli_udp.settimeout(3.0)
                cli_udp.sendto(b"query1", ("127.0.0.1", fwd_port))
                resp, _ = cli_udp.recvfrom(4096)
                self.assertEqual(resp, b"UDP_OK:query1")

            with socket.create_connection(
                ("127.0.0.1", fwd_port), timeout=3.0
            ) as cli_tcp:
                cli_tcp.settimeout(3.0)
                cli_tcp.sendall(b"query2")
                resp_tcp = cli_tcp.recv(4096)
                self.assertEqual(resp_tcp, b"TCP_OK:query2")
        finally:
            server.DNS_UPSTREAMS = orig_upstreams
            upstream_udp.close()
            upstream_tcp.close()


if __name__ == "__main__":
    unittest.main()
