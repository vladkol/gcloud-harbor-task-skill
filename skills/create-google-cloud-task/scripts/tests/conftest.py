"""Shared repository paths and script-loader helpers for host-side pytest tests."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
from types import ModuleType

TESTS_DIR = pathlib.Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent
SKILL_DIR = SCRIPTS_DIR.parent
REPO_ROOT = SKILL_DIR.parent.parent
TEMPLATE_DIR = SKILL_DIR / "template"
TEMPLATE_ENV_DIR = TEMPLATE_DIR / "environment"
METADATA_DIR = TEMPLATE_ENV_DIR / "metadata"
ENV_SCRIPTS_DIR = TEMPLATE_ENV_DIR / "scripts"
MCP_DIR = TEMPLATE_ENV_DIR / "mcp"
VERIFIER_RESOURCES_DIR = TEMPLATE_DIR / "tests/resources"

for _p in (SCRIPTS_DIR, METADATA_DIR, VERIFIER_RESOURCES_DIR):
    _s = str(_p)
    if _s not in sys.path:
        sys.path.insert(0, _s)


def load_script_module(module_name: str, script_path: pathlib.Path) -> ModuleType:
    """Import a Python script whose filename contains hyphens (e.g. google-cloud-mcp-proxy.py)."""
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    assert spec is not None and spec.loader is not None, f"Cannot load {script_path}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
