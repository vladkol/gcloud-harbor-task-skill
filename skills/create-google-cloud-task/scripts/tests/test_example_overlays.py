"""TDD test suite for example task overlays and materialization scripts."""

from __future__ import annotations

import filecmp
import os
import pathlib
import shutil
import stat
import subprocess
import tarfile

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
