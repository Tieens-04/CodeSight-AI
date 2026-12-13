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


def test_worker_celery_app_import_keeps_heavy_dependencies_lazy() -> None:
    script = """
import sys
import codesight.worker.celery_app as mod

expected_tasks = {
    "codesight.ping",
    "codesight.webhook.handle_pr_event",
    "codesight.webhook.handle_push_event",
    "codesight.indexing.sync_default_branch",
    "codesight.webhook.handle_pr_merged",
}
missing = expected_tasks - set(mod.celery_app.tasks)
assert not missing, f"Missing Celery tasks: {missing}"

forbidden = [
    "codesight.agents.llm_factory",
    "langchain_google_genai",
    "codesight.rag.qdrant_store",
    "codesight.rag.embedder",
    "codesight.worker.pr_review_runner",
    "codesight.worker.tasks.indexing_tasks",
    "codesight.worker.lifecycle",
    "sqlalchemy",
    "qdrant_client",
]
loaded = [name for name in forbidden if name in sys.modules]
assert not loaded, f"Heavy dependencies loaded eagerly at import: {loaded}"
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


def test_worker_lazy_exports_preserve_public_api() -> None:
    import codesight.worker as worker_pkg
    import codesight.worker.celery_app as celery_app_mod

    for name in worker_pkg.__all__:
        assert hasattr(worker_pkg, name)
    assert "handle_pr_event" in dir(worker_pkg)
    assert (
        importlib.import_module("codesight.worker").handle_pr_event
        is celery_app_mod.handle_pr_event
    )

    missing_worker_attr = "_nonexistent_worker_symbol"
    missing_celery_attr = "_nonexistent_celery_symbol"
    with pytest.raises(AttributeError):
        _ = getattr(worker_pkg, missing_worker_attr)
    with pytest.raises(AttributeError):
        _ = getattr(celery_app_mod, missing_celery_attr)
