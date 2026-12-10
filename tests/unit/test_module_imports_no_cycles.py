"""Regression tests ensuring zero circular-import errors across standalone entrypoints."""

from __future__ import annotations

import importlib
import importlib.util
import pkgutil
import subprocess
import sys
from pathlib import Path

import pytest

import codesight

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "module_name",
    [
        "codesight.config_reader.repo_config",
        "codesight.rag.doc_chunker",
        "evals.m2_live_eval",
        "codesight.core.observability",
        "codesight.vcs.github_pr_client",
        "codesight.worker.sha_cache",
    ],
)
def test_standalone_module_imports_without_circular_import(module_name: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", f"import importlib; importlib.import_module({module_name!r})"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Failed importing {module_name}: {proc.stderr}"


def test_all_codesight_submodules_import_cleanly() -> None:
    module_names = sorted(
        (info.name for info in pkgutil.walk_packages(codesight.__path__, "codesight.")),
        reverse=True,
    )
    assert len(module_names) >= 70
    script = "import importlib, sys\nfor name in sys.argv[1:]:\n    importlib.import_module(name)\n"
    proc = subprocess.run(
        [sys.executable, "-c", script, *module_names],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_eval_m2_cli_help_runs_cleanly() -> None:
    assert not (REPO_ROOT / "src" / "codesight" / "rag" / "live_eval.py").exists()
    assert importlib.util.find_spec("codesight.rag.live_eval") is None
    proc = subprocess.run(
        [sys.executable, "evals/run_m2_eval.py", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_agents_lazy_exports_preserve_public_api() -> None:
    import codesight.agents as agents_pkg

    for name in agents_pkg.__all__:
        assert hasattr(agents_pkg, name)
    assert "LLMFactory" in dir(agents_pkg)
    assert importlib.import_module("codesight.agents").LLMFactory is agents_pkg.LLMFactory
