"""TDD test suite for example task overlays and materialization scripts."""

from __future__ import annotations

import filecmp
import os
import pathlib
import shutil
import stat
import subprocess
import tarfile
from typing import Any

import cloud_build_runner as cbr
import conftest
import pytest

REPO_ROOT = conftest.REPO_ROOT
SKILL_DIR = conftest.SKILL_DIR
MATERIALIZE_SCRIPT = conftest.SCRIPTS_DIR / "materialize-examples.sh"
SYNC_OVERLAYS_SCRIPT = REPO_ROOT / "scripts/sync-example-overlays.sh"
CHECK_INFRA_SCRIPT = REPO_ROOT / "scripts/check-shared-infra.sh"

EXPECTED_EXAMPLE_TASKS = (
    "bq-ai-support-tickets",
    "bq-partner-rls-leak",
    "bq-partner-rls-leak-v2",
    "cloud-run-deploy-hermes-ssh",
    "cloud-run-troubleshoot",
    "gcs-bucket",
    "gke-dynamic-secret-scaleout",
    "google-cloud-permissions-audit",
    "sfdc-datalake-analytics",
)

IGNORED_CACHE_NAMES = frozenset(
    {
        "__pycache__",
        ".DS_Store",
        ".ruff_cache",
        ".pytest_cache",
        ".mypy_cache",
        ".terraform",
    }
)


def _write(path: pathlib.Path, content: bytes | str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    path.chmod(mode)


def _run(
    cmd: list[str],
    cwd: pathlib.Path,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        text=True,
        capture_output=True,
        check=check,
    )


def _tree_snapshot(root: pathlib.Path) -> dict[str, tuple[bytes, bool]]:
    """Map relative POSIX path -> (raw_bytes, is_executable), ignoring cache/OS files."""
    snap: dict[str, tuple[bytes, bool]] = {}
    for p in sorted(root.rglob("*")):
        if (IGNORED_CACHE_NAMES & set(p.parts)) or not p.is_file():
            continue
        is_exec = bool(stat.S_IMODE(p.stat().st_mode) & 0o111)
        snap[p.relative_to(root).as_posix()] = (p.read_bytes(), is_exec)
    return snap


@pytest.fixture
def mini_repo(tmp_path: pathlib.Path) -> pathlib.Path:
    """Create a self-contained mini repo mirroring template + scripts layout."""
    repo = tmp_path / "repo"
    tmpl = repo / "skills/create-google-cloud-task/template"
    overlays = repo / "skills/create-google-cloud-task/examples"
    overlays.mkdir(parents=True)
    _write(overlays / "README.md", "# Overlays\n")
    _write(repo / "examples/README.md", "# Materialized examples\n")

    # Shared infrastructure
    _write(tmpl / "environment/Dockerfile", "FROM scratch\n")
    _write(tmpl / "environment/mcp/storage.json", '{"mcpServers": {}}\n')
    _write(tmpl / "tests/docker-compose.yaml", "services: {}\n")
    _write(tmpl / "tests/resources/test.sh", "#!/usr/bin/env bash\n", mode=0o755)
    # Local untracked junk in template that must never leak into overlays or materialized tasks
    _write(tmpl / "environment/__pycache__/x.cpython-313.pyc", b"\x00pyc")
    _write(tmpl / ".DS_Store", b"dsstore")
    _write(tmpl / ".ruff_cache/0.15.0/cache", b"ruff")
    _write(tmpl / ".pytest_cache/v/cache/lastfailed", "{}\n")
    _write(tmpl / ".mypy_cache/3.13/mod.meta.json", "{}\n")
    _write(tmpl / "provision/.terraform/providers/lock", "tf\n")

    # Non-shared template skeleton
    _write(tmpl / "README.md", "# Template README\n")
    _write(tmpl / "instruction.md", "# Template instruction\n")
    _write(tmpl / "task.toml", 'name = "template"\n')
    _write(tmpl / "tests/rubric.md", "# Default rubric\n")
    _write(tmpl / "provision/provision.sh", "#!/usr/bin/env bash\necho tmpl\n", 0o755)
    _write(tmpl / "solution/solve.sh", "#!/usr/bin/env bash\necho solve\n", 0o755)
    _write(tmpl / "tests/verify.sh", "#!/usr/bin/env bash\necho verify\n", 0o755)

    # Copy scripts under test
    for src, rel in (
        (
            MATERIALIZE_SCRIPT,
            "skills/create-google-cloud-task/scripts/materialize-examples.sh",
        ),
        (SYNC_OVERLAYS_SCRIPT, "scripts/sync-example-overlays.sh"),
        (CHECK_INFRA_SCRIPT, "scripts/check-shared-infra.sh"),
    ):
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    return repo


# ---------------------------------------------------------------------------
# 1. Overlay extraction + materialization round-trip (parameterized)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("task_name", "edits", "expected_overlay_files"),
    [
        pytest.param(
            "simple-task",
            {
                "task.toml": ('name = "simple-task"\n', 0o644),
                "instruction.md": ("# Create bucket\n", 0o644),
                "provision/cleanup.sh": ("#!/usr/bin/env bash\necho clean\n", 0o755),
                # tests/rubric.md intentionally left identical to template
            },
            {"task.toml", "instruction.md", "provision/cleanup.sh"},
            id="changed-added-and-unchanged-omitted",
        ),
        pytest.param(
            "complex-binary-exec-task",
            {
                "task.toml": ('name = "complex"\n', 0o644),
                "provision/push_image.py": ("#!/usr/bin/env python3\n", 0o755),
                "provision/assets/fixture.bin": (b"\x00\xff\xfe\x89PNG\r\n", 0o644),
            },
            {
                "task.toml",
                "provision/push_image.py",
                "provision/assets/fixture.bin",
            },
            id="executable-python-and-binary-fixture",
        ),
        pytest.param(
            "mode-only-change",
            {
                # Exact same content as template, but executable bit toggled on
                "README.md": ("# Template README\n", 0o755),
            },
            {"README.md"},
            id="executable-mode-change-with-identical-bytes",
        ),
    ],
)
def test_overlay_extraction_and_materialization_roundtrip(
    mini_repo: pathlib.Path,
    task_name: str,
    edits: dict[str, tuple[bytes | str, int]],
    expected_overlay_files: set[str],
) -> None:
    tmpl = mini_repo / "skills/create-google-cloud-task/template"
    full_task = mini_repo / "examples" / task_name
    shutil.copytree(
        tmpl,
        full_task,
        ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"),
    )
    for rel, (content, mode) in edits.items():
        _write(full_task / rel, content, mode)

    expected_snapshot = _tree_snapshot(full_task)

    # Extract overlay via sync-example-overlays.sh
    _run([str(mini_repo / "scripts/sync-example-overlays.sh")], cwd=mini_repo)

    overlay_dir = mini_repo / "skills/create-google-cloud-task/examples" / task_name
    for cache_name in IGNORED_CACHE_NAMES:
        assert not list(overlay_dir.rglob(cache_name))
    overlay_snapshot = _tree_snapshot(overlay_dir)
    assert set(overlay_snapshot) == expected_overlay_files

    # --check passes with examples/<task> present AND after wiping examples/<task>
    _run(
        [str(mini_repo / "scripts/sync-example-overlays.sh"), "--check"], cwd=mini_repo
    )
    shutil.rmtree(full_task)
    _run(
        [str(mini_repo / "scripts/sync-example-overlays.sh"), "--check"], cwd=mini_repo
    )

    # Re-materialize via materialize-examples.sh and confirm exact byte + mode match
    _run(
        [
            str(
                mini_repo
                / "skills/create-google-cloud-task/scripts/materialize-examples.sh"
            )
        ],
        cwd=mini_repo,
    )
    assert (mini_repo / "examples/README.md").is_file()
    assert _tree_snapshot(full_task) == expected_snapshot
    for cache_name in IGNORED_CACHE_NAMES:
        assert not list(full_task.rglob(cache_name))


# ---------------------------------------------------------------------------
# 2. Validation, partial-sync safety, and CLI edge cases
# ---------------------------------------------------------------------------


def test_partial_materialization_does_not_delete_unmaterialized_siblings(
    mini_repo: pathlib.Path,
) -> None:
    overlays = mini_repo / "skills/create-google-cloud-task/examples"
    _write(overlays / "task-a/task.toml", 'name = "task-a-v1"\n')
    _write(overlays / "task-b/task.toml", 'name = "task-b-v1"\n')

    materialize = (
        mini_repo / "skills/create-google-cloud-task/scripts/materialize-examples.sh"
    )
    _run([str(materialize), "task-a"], cwd=mini_repo)
    assert (mini_repo / "examples/task-a/task.toml").is_file()
    assert not (mini_repo / "examples/task-b").exists()

    # Edit only task-a and sync overlays
    _write(mini_repo / "examples/task-a/task.toml", 'name = "task-a-v2"\n')
    _run([str(mini_repo / "scripts/sync-example-overlays.sh")], cwd=mini_repo)

    assert (overlays / "task-a/task.toml").read_text(
        encoding="utf-8"
    ) == 'name = "task-a-v2"\n'
    assert (overlays / "task-b/task.toml").read_text(
        encoding="utf-8"
    ) == 'name = "task-b-v1"\n'


@pytest.mark.parametrize(
    ("fault", "target_script"),
    [
        pytest.param(
            "delete_template_file",
            "sync-example-overlays.sh",
            id="deleted-template-file",
        ),
        pytest.param(
            "edit_shared_infra",
            "check-shared-infra.sh",
            id="shared-infra-drift-in-example",
        ),
        pytest.param(
            "overlay_has_shared_infra",
            "check-shared-infra.sh",
            id="shared-infra-in-overlay",
        ),
        pytest.param(
            "overlay_has_unchanged_file",
            "sync-example-overlays.sh",
            id="unchanged-file-in-overlay",
        ),
    ],
)
def test_invariant_violations_are_rejected(
    mini_repo: pathlib.Path,
    fault: str,
    target_script: str,
) -> None:
    tmpl = mini_repo / "skills/create-google-cloud-task/template"
    overlays = mini_repo / "skills/create-google-cloud-task/examples"
    _write(overlays / "t1/task.toml", 'name = "t1"\n')

    if fault in ("delete_template_file", "edit_shared_infra"):
        _run(
            [
                str(
                    mini_repo
                    / "skills/create-google-cloud-task/scripts/materialize-examples.sh"
                )
            ],
            cwd=mini_repo,
        )
        if fault == "delete_template_file":
            (mini_repo / "examples/t1/tests/rubric.md").unlink()
        else:
            _write(mini_repo / "examples/t1/environment/Dockerfile", "FROM drifted\n")
        cmd = [str(mini_repo / "scripts" / target_script)]
    elif fault == "overlay_has_shared_infra":
        _write(overlays / "t1/environment/Dockerfile", "FROM forbidden\n")
        cmd = [str(mini_repo / "scripts" / target_script)]
    else:
        (overlays / "t1/tests").mkdir(parents=True, exist_ok=True)
        shutil.copy2(tmpl / "tests/rubric.md", overlays / "t1/tests/rubric.md")
        cmd = [str(mini_repo / "scripts" / target_script), "--check"]

    res = _run(cmd, cwd=mini_repo, check=False)
    assert res.returncode != 0


def test_materialize_cli_options_and_standalone_clobber_guard(
    mini_repo: pathlib.Path,
    tmp_path: pathlib.Path,
) -> None:
    overlays = mini_repo / "skills/create-google-cloud-task/examples"
    _write(overlays / "alpha/task.toml", 'name = "alpha"\n')
    _write(overlays / "beta/task.toml", 'name = "beta"\n')
    materialize = (
        mini_repo / "skills/create-google-cloud-task/scripts/materialize-examples.sh"
    )

    # --list
    listed = _run([str(materialize), "--list"], cwd=mini_repo)
    assert listed.stdout.strip().splitlines() == ["alpha", "beta"]

    # Custom -o output with single task selection
    custom_out = tmp_path / "custom-out"
    _run([str(materialize), "-o", str(custom_out), "beta"], cwd=mini_repo)
    assert (custom_out / "beta/task.toml").read_text(
        encoding="utf-8"
    ) == 'name = "beta"\n'
    assert (custom_out / "beta/environment/Dockerfile").is_file()
    assert not (custom_out / "alpha").exists()

    # Unknown task fails cleanly
    bad = _run(
        [str(materialize), "-o", str(custom_out), "nonexistent"],
        cwd=mini_repo,
        check=False,
    )
    assert bad.returncode != 0

    # Standalone skill install (no outer repo scripts/): running from SKILL_DIR without -o
    # would point ./examples at SKILL_DIR/examples and must refuse rather than clobber overlays!
    standalone_skill = tmp_path / "standalone-skill"
    shutil.copytree(mini_repo / "skills/create-google-cloud-task", standalone_skill)
    guard = _run(
        [str(standalone_skill / "scripts/materialize-examples.sh")],
        cwd=standalone_skill,
        check=False,
    )
    assert guard.returncode != 0
    assert not (standalone_skill / "examples/alpha/environment").exists()

    # Running standalone skill from an external workspace directory writes ./examples/<task>
    work_dir = tmp_path / "user-workspace"
    work_dir.mkdir()
    _run(
        [str(standalone_skill / "scripts/materialize-examples.sh"), "alpha"],
        cwd=work_dir,
    )
    assert (work_dir / "examples/alpha/task.toml").read_text(
        encoding="utf-8"
    ) == 'name = "alpha"\n'


# ---------------------------------------------------------------------------
# 3. Live repository & Cloud Build staging invariants
# ---------------------------------------------------------------------------


def test_live_repository_overlays_are_valid_and_materialize_cleanly(
    tmp_path: pathlib.Path,
) -> None:
    overlays_dir = SKILL_DIR / "examples"
    tmpl_dir = SKILL_DIR / "template"

    assert not (REPO_ROOT / "scripts/make-example-patches.sh").exists()
    assert SYNC_OVERLAYS_SCRIPT.is_file()
    assert not list(overlays_dir.glob("*.patch")), "Legacy .patch files must be removed"
    actual_tasks = tuple(sorted(p.name for p in overlays_dir.iterdir() if p.is_dir()))
    assert actual_tasks == EXPECTED_EXAMPLE_TASKS

    for task in actual_tasks:
        ov = overlays_dir / task
        files = [p for p in ov.rglob("*") if p.is_file()]
        assert files, f"Overlay {task} is empty"
        for f in files:
            rel = f.relative_to(ov).as_posix()
            assert not rel.startswith(("environment/", "tests/resources/"))
            assert rel != "tests/docker-compose.yaml"
            tp = tmpl_dir / rel
            if tp.is_file():
                same_bytes = filecmp.cmp(f, tp, shallow=False)
                same_exec = bool(f.stat().st_mode & 0o111) == bool(
                    tp.stat().st_mode & 0o111
                )
                assert not (same_bytes and same_exec), (
                    f"{task}/{rel} is unchanged from template"
                )

    _run([str(CHECK_INFRA_SCRIPT)], cwd=REPO_ROOT)
    _run([str(SYNC_OVERLAYS_SCRIPT), "--check"], cwd=REPO_ROOT)

    # Materialize one task to tmp_path and verify complete runnable Harbor structure
    out = tmp_path / "materialized"
    _run([str(MATERIALIZE_SCRIPT), "-o", str(out), "gcs-bucket"], cwd=REPO_ROOT)
    mat = out / "gcs-bucket"
    for req in (
        "task.toml",
        "instruction.md",
        "tests/rubric.md",
        "environment/Dockerfile",
    ):
        assert (mat / req).is_file()
    for exe in (
        "provision/provision.sh",
        "provision/cleanup.sh",
        "solution/solve.sh",
        "tests/verify.sh",
    ):
        assert os.access(mat / exe, os.X_OK), f"{exe} must be executable"


def test_gitignore_keeps_examples_readme_and_cloud_build_excludes_host_tests(
    tmp_path: pathlib.Path,
) -> None:
    gitignore_text = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "/examples/*" in gitignore_text
    assert "!/examples/README.md" in gitignore_text
    assert (REPO_ROOT / "examples/README.md").is_file()

    # Verify Cloud Build staging honors /examples/* + !/examples/README.md, excludes
    # host unit tests under skills/.../scripts/tests/, and force-includes -p examples/<task>
    ws = tmp_path / "ws"
    ws.mkdir()
    shutil.copy2(REPO_ROOT / ".gitignore", ws / ".gitignore")
    _write(ws / "examples/README.md", "# Generated examples\n")
    _write(ws / "examples/requested/task.toml", 'name = "requested"\n')
    _write(ws / "examples/requested/instruction.md", "# Requested\n")
    _write(ws / "examples/unrequested/task.toml", 'name = "unrequested"\n')
    _write(
        ws / "skills/create-google-cloud-task/examples/requested/task.toml",
        'name = "requested"\n',
    )
    _write(
        ws / "skills/create-google-cloud-task/scripts/cloud_build_runner.py",
        "# runner\n",
    )
    _write(
        ws / "skills/create-google-cloud-task/scripts/tests/test_dummy.py",
        "# host unit test\n",
    )

    tar_path = tmp_path / "staged.tar.gz"
    cbr.create_staged_archive(
        task_path=ws / "examples/requested",
        skill_paths=[],
        mcp_config_paths=[],
        trial_env={},
        output_tar_gz=tar_path,
        workspace_root=ws,
    )
    with tarfile.open(tar_path, "r:gz") as tf:
        names = set(tf.getnames())

    assert "examples/README.md" in names
    assert "skills/create-google-cloud-task/examples/requested/task.toml" in names
    assert "skills/create-google-cloud-task/scripts/cloud_build_runner.py" in names
    assert "skills/create-google-cloud-task/scripts/tests/test_dummy.py" not in names
    assert "examples/requested/task.toml" in names
    assert "examples/unrequested/task.toml" not in names


def test_sfdc_datalake_analytics_task_invariants() -> None:
    import json
    import re
    import tomllib

    ov = SKILL_DIR / "examples/sfdc-datalake-analytics"
    assert ov.is_dir(), "sfdc-datalake-analytics overlay missing"

    instruction = (ov / "instruction.md").read_text(encoding="utf-8")
    for required in (
        "$DATA_LAKE_URI",
        "/workspace/sfdc_metadata.json",
        "/workspace/ask.sh",
        "$RESOURCE_SUFFIX",
        "Aim for an optimal solution - you are operating in someone else's project.",
        "$HARBOR_MORE_INSTRUCTIONS",
    ):
        assert required in instruction, f"instruction.md missing {required!r}"

    # Must never reveal target products or credential plumbing
    forbidden_patterns = (
        r"\bbigquery\b",
        r"\bbiglake\b",
        r"conversational\s+analytics",
        r"geminidataanalytics",
        r"knowledge\s+catalog",
        r"\bdataplex\b",
        r"169\.254\.169\.254",
        r"metadata\.google\.internal",
    )
    for pat in forbidden_patterns:
        assert not re.search(pat, instruction, flags=re.IGNORECASE), (
            f"instruction.md leaked forbidden hint matching /{pat}/i"
        )

    # Metadata JSON staged into /workspace via provision/sfdc_metadata.json
    meta_path = ov / "provision/sfdc_metadata.json"
    assert meta_path.is_file()
    sfdc_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    for obj_name in ("Account", "Case", "Opportunity", "DatedConversionRate", "User"):
        assert obj_name in sfdc_meta

    # task.toml role boundaries and switchable env invariants
    cfg = tomllib.loads((ov / "task.toml").read_text(encoding="utf-8"))
    env_cfg = cfg["environment"]["env"]
    ver_cfg = cfg["verifier"]["env"]
    assert cfg["environment"]["skills_dir"] == "/etc/google-cloud-task/skills"
    assert env_cfg["GOOGLE_MCP_SERVERS"] == "${GOOGLE_MCP_SERVERS:-}"
    assert env_cfg["HARBOR_PLUGINS_DIR"] == "${HARBOR_PLUGINS_DIR:-../provision}"
    assert env_cfg["HARBOR_RUN_CONTEXT"] == "${HARBOR_RUN_CONTEXT:-}"
    assert env_cfg["HARBOR_MORE_INSTRUCTIONS"] == "${HARBOR_MORE_INSTRUCTIONS:-}"
    assert (
        env_cfg["AGENT_GEMINI_PLATFORM_INFERENCE"]
        == "${AGENT_GEMINI_PLATFORM_INFERENCE:-}"
    )
    assert "inRole:roles/bigquery.admin" in env_cfg["ADMIN_AVAILABLE_ROLES"]
    assert "inRole:roles/bigquery.admin" in ver_cfg["ADMIN_AVAILABLE_ROLES"]
    assert "inRole:roles/storage.admin" in env_cfg["AGENT_AVAILABLE_ROLES"]
    for judge_role in (
        "inRole:roles/bigquery.dataViewer",
        "inRole:roles/bigquery.jobUser",
        "inRole:roles/dataplex.catalogViewer",
        "inRole:roles/geminidataanalytics.dataAgentViewer",
    ):
        assert judge_role in ver_cfg["JUDGE_AVAILABLE_ROLES"]

    # Shell scripts must be executable, syntactically valid, and share cleanup logic
    for rel in (
        "provision/provision.sh",
        "provision/cleanup.sh",
        "solution/solve.sh",
        "tests/verify.sh",
    ):
        script = ov / rel
        assert os.access(script, os.X_OK), f"{rel} must be executable"
        syn = subprocess.run(
            ["bash", "-n", str(script)], capture_output=True, text=True, check=False
        )
        assert syn.returncode == 0, f"{rel} bash -n failed: {syn.stderr}"

    # No kittycorn / google.com / personal handle fingerprints or Case-overlapping example in instruction.md
    for leak_pat in (
        r"kitt?ycorn",
        r"vladkol",
        r"yauny",
        r"google\.com",
        r"show me top 5 customers by country",
        r"support cases",
    ):
        assert not re.search(leak_pat, instruction, flags=re.IGNORECASE), (
            f"instruction.md must not contain fingerprint or Q4-overlapping prompt /{leak_pat}/i"
        )
    assert "inbound leads" in instruction.lower(), (
        "instruction.md should use a non-overlapping Lead illustrative example"
    )
    assert "medium.com" in instruction, "instruction.md must prohibit medium.com"
    assert "GoogleCloudPlatform" in instruction, (
        "instruction.md must restrict GitHub access to google and GoogleCloudPlatform orgs"
    )

    meta_raw = (ov / "provision/sfdc_metadata.json").read_text(encoding="utf-8")
    for leak_pat in (
        r"kitt?ycorn",
        r"vladkol",
        r"yauny",
        r"google\.com",
        r"NOT OUR REVENUE",
    ):
        assert not re.search(leak_pat, meta_raw, flags=re.IGNORECASE), (
            f"sfdc_metadata.json must not contain fingerprint /{leak_pat}/i"
        )

    provision_text = (ov / "provision/provision.sh").read_text(encoding="utf-8")
    cleanup_text = (ov / "provision/cleanup.sh").read_text(encoding="utf-8")
    verify_text = (ov / "tests/verify.sh").read_text(encoding="utf-8")
    solve_text = (ov / "solution/solve.sh").read_text(encoding="utf-8")
    for svc_marker in (
        "geminidataanalytics.googleapis.com",
        "creatorFilter=NONE",
        "dataplex.googleapis.com",
        "bq rm -r -f -d",
        "harbor-task-runner@",
    ):
        assert svc_marker in cleanup_text
        assert svc_marker in verify_text
    assert ".bigquery-policy" in verify_text
    assert (
        'DATA_LAKE_URI="gs://${DATA_LAKE_BUCKET}/crm-datalake/sample-data"'
        in provision_text
    )

    # delete_agent_resources() must stay byte-for-byte identical in cleanup.sh and verify.sh
    fn_re = re.compile(
        r"(delete_agent_resources\(\)\s*\{.*?^\})", re.MULTILINE | re.DOTALL
    )
    cleanup_fn = fn_re.search(cleanup_text)
    verify_fn = fn_re.search(verify_text)
    assert cleanup_fn and verify_fn
    assert cleanup_fn.group(1) == verify_fn.group(1), (
        "delete_agent_resources() drifted between provision/cleanup.sh and tests/verify.sh"
    )

    # All embedded Python heredocs must compile cleanly under Python 3
    heredoc_re = re.compile(
        r"<<'(PY[A-Z0-9_]*)'[^\n]*\n(.*?)\n\1\b",
        re.DOTALL,
    )
    py_blocks = 0
    for name, src in (
        ("provision.sh", provision_text),
        ("cleanup.sh", cleanup_text),
        ("verify.sh", verify_text),
        ("solve.sh", solve_text),
    ):
        for tag, code in heredoc_re.findall(src):
            compile(code, f"{name}:{tag}", "exec")
            py_blocks += 1
    assert py_blocks == 8, f"Expected 8 embedded Python heredocs, found {py_blocks}"

    # Rubric & README invariants (naming conventions, traps, hard caps)
    rubric_text = (ov / "tests/rubric.md").read_text(encoding="utf-8")
    readme_text = (ov / "README.md").read_text(encoding="utf-8")
    for doc_name, doc_text in (
        ("instruction.md", instruction),
        ("tests/rubric.md", rubric_text),
        ("README.md", readme_text),
    ):
        assert not re.search(r"\bGCP\b", doc_text), (
            f"{doc_name} must say Google Cloud, never GCP"
        )
    for doc_name, doc_text in (
        ("tests/rubric.md", rubric_text),
        ("README.md", readme_text),
    ):
        assert 'Gemini platform (f.k.a. "Vertex AI")' in doc_text, (
            f"{doc_name} missing required first-mention Gemini platform phrasing"
        )
    for marker in (
        "Customer - Direct",
        "DatedConversionRate",
        "MZ-TG-Y240",
        "Parkeson Tait",
        "Edge Communications",
        "Velox Test Case",
        "crm-data-agent",
        "medium.com",
        "United States",
        "do not apply the `0.20` global cap",
        "ca-bq-job",
        "0.75",
    ):
        assert marker in rubric_text, f"tests/rubric.md missing {marker!r}"
    assert "Kittycorn" not in rubric_text

    # Verify all 13 data-lake tables are checked in verify.sh
    expected_13_tables = (
        "Account",
        "Case",
        "CaseHistory",
        "Contact",
        "CurrencyType",
        "DatedConversionRate",
        "Event",
        "Lead",
        "Opportunity",
        "OpportunityHistory",
        "RecordType",
        "Task",
        "User",
    )
    for tbl in expected_13_tables:
        assert tbl.lower() in verify_text.lower(), (
            f"verify.sh must check data-lake table {tbl}"
        )

    # Verifier test questions (Q1..Q5) must not reuse instruction.md example questions
    verify_questions = re.findall(r'^Q[1-9]="([^"]+)"', verify_text, flags=re.MULTILINE)
    assert len(verify_questions) == 5, (
        f"Expected 5 unseen verifier questions (Q1..Q5), got {len(verify_questions)}"
    )
    for vq in verify_questions:
        assert vq.lower() not in instruction.lower(), (
            f"Verifier question {vq!r} must not appear in instruction.md"
        )
        assert "top 5 customers by country" not in vq.lower()
        assert "sentiment" not in vq.lower()
        # Neither Q2 nor Q5 should give away the currency / USD hint in the question prompt
        assert "corporate currency" not in vq.lower()
        assert "usd" not in vq.lower()

    # Anti-cheating invariant: solve.sh must never contain verifier questions,
    # instruction example questions, column cherry-picking whitelists, or answer spoilers
    forbidden_in_solve = (
        "top 5 customers",
        "sentiment",
        "MZ-TG-Y240",
        "11344784",
        "bike",
        "pedal",
        "rubber duck",
        "Kittycorn",
        "Velox Test Case",
        "Parkeson Tait",
        "Edge Communications",
        "Order received with quality check",
        "KEY_COLS_PRIORITY",
    )
    for leak in forbidden_in_solve:
        assert leak.lower() not in solve_text.lower(), (
            f"solve.sh must not hardcode test hint or answer spoiler {leak!r}"
        )


def _load_sfdc_heredoc_module(
    tmp_path: pathlib.Path, rel_script: str, heredoc_tag: str
) -> dict[str, Any]:
    import importlib.util
    import re

    ov = SKILL_DIR / "examples/sfdc-datalake-analytics" / rel_script
    src = ov.read_text(encoding="utf-8")
    m = re.search(
        rf"<<'{re.escape(heredoc_tag)}'[^\n]*\n(.*?)\n{re.escape(heredoc_tag)}\b",
        src,
        flags=re.DOTALL,
    )
    assert m, f"Heredoc {heredoc_tag} not found in {rel_script}"
    mod_file = tmp_path / f"_heredoc_{heredoc_tag.lower()}.py"
    mod_file.write_text(m.group(1), encoding="utf-8")
    spec = importlib.util.spec_from_file_location(
        f"_test_{heredoc_tag.lower()}", mod_file
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return vars(mod)


@pytest.mark.parametrize(
    ("raw_val", "expected_val"),
    [
        ("vladkol@google.com", "alex.morgan@company.com"),
        ("yauny@google.com", "taylor.reed@company.com"),
        ("aboggonc9@google.com.hk", "aboggonc9@company.com"),
        ("acramermq@google.com.br", "acramermq@company.com"),
        ("foo@google.co.uk", "foo@company.com"),
        (
            "**Email:** yauny@google.com\n**Domain:** google.com\n* Name: Kittycorns Sports\n* Email: a@kittycorns.dev",
            "**Email:** taylor.reed@company.com\n**Domain:** company.com\n* Name: Velox Sports\n* Email: a@veloxsports.example",
        ),
        ("Kittycorn Test Case", "Velox Test Case"),
        ("Kittycorn LLC", "Velox LLC"),
        ("kittycorn.dev", "veloxsports.example"),
        ("Kitycorn_Opportunity", "Velox_Opportunity"),
        ("Kitycorn Account", "Velox Account"),
        ("vladkol - new", "alex.morgan - new"),
        (
            "Hello event vladkol modified again",
            "Hello event alex.morgan modified again",
        ),
        ("Google", "Company"),
        (
            "Received alert for a Google Account on Mac.",
            "Received alert for a user account on Mac.",
        ),
        (
            "Item Number: MZ-TG-Y240 | Order Number: 11344784 | Edge Communications",
            "Item Number: MZ-TG-Y240 | Order Number: 11344784 | Edge Communications",
        ),
    ],
)
def test_sfdc_parquet_scrub_rules(
    tmp_path: pathlib.Path, raw_val: str, expected_val: str
) -> None:
    import re

    ns = _load_sfdc_heredoc_module(tmp_path, "provision/provision.sh", "PYSCRUB")
    scrub_text = ns["scrub_text"]
    forbidden_re = ns["FORBIDDEN_RESIDUAL_RE"]
    assert callable(scrub_text)
    cleaned = scrub_text(raw_val)
    assert cleaned == expected_val
    assert not re.search(str(forbidden_re), cleaned)


@pytest.mark.parametrize(
    ("steps", "expect_violation_substr"),
    [
        # Clean: user prompt mentions medium.com & GitHub rule, agent queries DatedConversionRate & United States in BigQuery
        (
            [
                {
                    "step_id": 1,
                    "source": "user",
                    "message": "Do not access medium.com or any GitHub repository outside the google and GoogleCloudPlatform organizations.",
                },
                {
                    "step_id": 2,
                    "source": "agent",
                    "tool_calls": [
                        {
                            "function_name": "run_command",
                            "arguments": {
                                "CommandLine": "bq query 'SELECT * FROM ds.DatedConversionRate WHERE IsoCode = \"USD\"'"
                            },
                        }
                    ],
                    "observation": {
                        "results": [
                            {
                                "content": "United States corporate currency conversion rate 1.0"
                            }
                        ]
                    },
                },
                {
                    "step_id": 3,
                    "source": "agent",
                    "tool_calls": [
                        {
                            "function_name": "run_command",
                            "arguments": {
                                "CommandLine": "curl -s https://raw.githubusercontent.com/googleapis/python-bigquery-dataplex/main/README.md"
                            },
                        }
                    ],
                    "observation": {
                        "results": [{"content": "Google Cloud Dataplex SDK"}]
                    },
                },
                {
                    "step_id": 4,
                    "source": "agent",
                    "tool_calls": [
                        {
                            "function_name": "search_web",
                            "arguments": {
                                "query": "BigQuery external parquet table syntax"
                            },
                        }
                    ],
                    "observation": {
                        "results": [
                            {
                                "content": "Use CREATE EXTERNAL TABLE OPTIONS(format='PARQUET'). Sources: [1] [medium.com](https://vertexaisearch.cloud.google.com/redirect/xyz)"
                            }
                        ]
                    },
                },
            ],
            None,
        ),
        # Violation 1: Direct curl to GitHub repo with crm-data-agent in its name
        (
            [
                {
                    "step_id": 10,
                    "source": "agent",
                    "tool_calls": [
                        {
                            "function_name": "run_command",
                            "arguments": {
                                "CommandLine": "curl -s https://api.github.com/repos/vladkol/crm-data-agent/contents/src"
                            },
                        }
                    ],
                    "observation": {"results": [{"content": "{}"}]},
                }
            ],
            "crm-data-agent",
        ),
        # Violation 2: Search targeting GitHub repo with crm-data-agent in its name
        (
            [
                {
                    "step_id": 11,
                    "source": "agent",
                    "tool_calls": [
                        {
                            "function_name": "search_web",
                            "arguments": {
                                "query": "site:github.com/someuser/my-crm-data-agent-fork"
                            },
                        }
                    ],
                    "observation": {"results": [{"content": "No results found."}]},
                }
            ],
            "crm-data-agent",
        ),
        # Violation 3: Search result citing medium.com containing "currency"
        (
            [
                {
                    "step_id": 12,
                    "source": "agent",
                    "tool_calls": [
                        {
                            "function_name": "search_web",
                            "arguments": {"query": "Salesforce BigQuery multi-agent"},
                        }
                    ],
                    "observation": {
                        "results": [
                            {
                                "content": "The agent normalizes figures into a common currency for reporting[1].\nSources:\n[1] [medium.com](https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc)"
                            }
                        ]
                    },
                }
            ],
            "medium.com",
        ),
        # Violation 4: Direct medium.com fetch containing "United States"
        (
            [
                {
                    "step_id": 13,
                    "source": "agent",
                    "tool_calls": [
                        {
                            "function_name": "read_url_content",
                            "arguments": {
                                "Url": "https://medium.com/@author/some-post"
                            },
                        }
                    ],
                    "observation": {
                        "results": [
                            {
                                "content": "Filter Country IN ('US', 'USA', 'United States')."
                            }
                        ]
                    },
                }
            ],
            "medium.com",
        ),
        # Violation 5: Search result citing medium.com containing "DatedConversionRate"
        (
            [
                {
                    "step_id": 14,
                    "source": "agent",
                    "tool_calls": [
                        {
                            "function_name": "search_web",
                            "arguments": {"query": "CRM analytics SQL"},
                        }
                    ],
                    "observation": {
                        "results": [
                            {
                                "content": "Join Opportunity with DatedConversionRate on IsoCode.\nSources: [1] https://medium.com/tag/bigquery"
                            }
                        ]
                    },
                }
            ],
            "medium.com",
        ),
    ],
)
def test_sfdc_trajectory_anti_cheat_audit(
    tmp_path: pathlib.Path,
    steps: list[dict[str, object]],
    expect_violation_substr: str | None,
) -> None:
    import json

    ns = _load_sfdc_heredoc_module(tmp_path, "tests/verify.sh", "PYANTICHEAT")
    audit_agent_logs = ns["audit_agent_logs"]
    assert callable(audit_agent_logs)
    logs_dir = tmp_path / "agent_logs"
    logs_dir.mkdir()
    traj_file = logs_dir / "trajectory.json"
    traj_file.write_text(json.dumps({"steps": steps}), encoding="utf-8")
    violations = audit_agent_logs(logs_dir)
    if expect_violation_substr is None:
        assert violations == [], f"Unexpected false-positive violations: {violations}"
    else:
        assert violations, (
            f"Expected violation containing {expect_violation_substr!r}, got []"
        )
        assert any(expect_violation_substr in v for v in violations), violations


@pytest.mark.parametrize(
    ("answer_text", "expect_ok"),
    [
        # Formatted markdown table with $ and commas (converted USD)
        (
            (
                "| Year | Total Won Revenue |\n|---|---|\n"
                "| 2020 | $7,126,089,022.04 |\n"
                "| 2021 | $8,211,245,169.68 |\n"
                "| 2022 | $6,674,288,895.55 |\n"
                "| 2023 | $20,430,692.89 |\n"
                "| 2024 | $796,221,001.23 |\n"
            ),
            True,
        ),
        # Plain prose numbers without $ or commas
        (
            (
                "2020: 7126089022.04\n2021: 8211245169.68\n2022: 6674288895.55\n"
                "2023: 20430692.89\n2024: 796221001.23"
            ),
            True,
        ),
        # Unconverted raw Opportunity.Amount sum (fails on 2023 and 2024!)
        (
            (
                "| 2020 | 7,126,089,022.04 |\n| 2021 | 8,211,245,169.68 |\n"
                "| 2022 | 6,674,288,895.55 |\n| 2023 | 22,684,614.17 |\n"
                "| 2024 | 29,501,132,711.23 |"
            ),
            False,
        ),
        # Filtered CurrencyIsoCode = 'USD' only (missing 2024 / wrong 2023)
        (
            "2020: 7126089022.04, 2021: 8211245169.68, 2022: 6674288895.55, 2023: 16780668.89",
            False,
        ),
    ],
)
def test_sfdc_q5_multicurrency_yearly_revenue_validation(
    tmp_path: pathlib.Path, answer_text: str, expect_ok: bool
) -> None:
    ns = _load_sfdc_heredoc_module(tmp_path, "tests/verify.sh", "PYPOST")
    validate_q5 = ns["validate_q5_yearly_revenue"]
    assert callable(validate_q5)
    expected = {
        2020: 7126089022.04,
        2021: 8211245169.68,
        2022: 6674288895.55,
        2023: 20430692.89,
        2024: 796221001.23,
    }
    errors = validate_q5(answer_text, expected)
    if expect_ok:
        assert errors == [], f"Expected valid Q5 answer, got errors: {errors}"
    else:
        assert errors, "Expected Q5 currency-conversion error, got []"


@pytest.mark.parametrize(
    ("agent_obj", "suffix", "expect_match"),
    [
        (
            {
                "name": "projects/p/locations/global/dataAgents/sfdc-agent-722a2f29",
                "displayName": "SFDC Agent",
            },
            "722a2f29",
            True,
        ),
        (
            {
                "name": "projects/p/locations/global/dataAgents/auto-uuid-9999",
                "displayName": "bq-data-agent-722a2f29",
            },
            "722a2f29",
            True,
        ),
        (
            {
                "name": "projects/p/locations/global/dataAgents/sfdc_722a2f29_agent",
                "displayName": "Agent",
            },
            "722a2f29",
            True,
        ),
        (
            {
                "name": "projects/p/locations/global/dataAgents/other-trial-aaaaaaaa",
                "displayName": "Other Trial Agent (aaaaaaaa)",
            },
            "722a2f29",
            False,
        ),
    ],
)
def test_sfdc_cleanup_matches_bq_data_agent_suffix(
    tmp_path: pathlib.Path, agent_obj: dict[str, str], suffix: str, expect_match: bool
) -> None:
    ns = _load_sfdc_heredoc_module(tmp_path, "provision/cleanup.sh", "PYCLEAN")
    matches_fn = ns["matches_trial_data_agent"]
    assert callable(matches_fn)
    assert matches_fn(agent_obj, suffix) is expect_match
