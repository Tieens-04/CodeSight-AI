"""Contract tests for GitHub Actions CI, MADR architecture docs, and portfolio README."""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import sys
import textwrap
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import SecretStr

import codesight
from codesight.core.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_EXAMPLE_PATH = REPO_ROOT / ".env.example"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
ADR_DIR = REPO_ROOT / "docs" / "adr"
ADR_INDEX_PATH = ADR_DIR / "README.md"
README_PATH = REPO_ROOT / "README.md"
BENCHMARK_REPORT_PATH = REPO_ROOT / "evals" / "results" / "latest_benchmark.json"
BENCHMARK_DOC_PATH = REPO_ROOT / "docs" / "benchmark_results.md"
DEMO_RUNBOOK_PATH = REPO_ROOT / "docs" / "demo_runbook.md"
DEMO_ASSET_PATHS: tuple[Path, ...] = (
    REPO_ROOT / "docs" / "assets" / "demo-github-pr-review.png",
    REPO_ROOT / "docs" / "assets" / "demo-radar-dashboard.png",
    REPO_ROOT / "docs" / "assets" / "demo-langfuse-trace.png",
)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

EXPECTED_ADR_FILES: tuple[str, ...] = (
    "001-zero-code-qdrant-persistence.md",
    "002-batch-grouped-parallel-langgraph.md",
    "003-hybrid-graph-lite-code-rag.md",
    "004-zero-422-and-treesitter-suggestion-guard.md",
    "005-hybrid-technical-debt-scoring.md",
)

_FENCE_RE = re.compile(r"^[ \t]*(`{3,})[^\n]*\n.*?^[ \t]*\1[ \t]*$", re.MULTILINE | re.DOTALL)
_INLINE_CODE_RE = re.compile(r"(`+)[^\n]+?\1")
_NESTED_IMAGE_LINK_RE = re.compile(r"\[!\[[^\]]*\]\([^)]+\)\]\(([^)]+)\)")
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_INLINE_PY_SCRIPT_RE = re.compile(r"uv\s+run\s+python\s+-c\s+'(.*?)'", re.DOTALL)
_SRC_PATH_RE = re.compile(r"`(src/codesight/[A-Za-z0-9_./-]+\.py)`")


def _strip_code_spans(markdown: str) -> str:
    without_fences = _FENCE_RE.sub("", markdown)
    return _INLINE_CODE_RE.sub("", without_fences)


def _extract_relative_links(markdown: str) -> list[str]:
    cleaned = _strip_code_spans(markdown)
    raw_targets = _NESTED_IMAGE_LINK_RE.findall(cleaned)
    without_nested = _NESTED_IMAGE_LINK_RE.sub("", cleaned)
    raw_targets.extend(_MD_LINK_RE.findall(without_nested))

    targets: list[str] = []
    for raw_target in raw_targets:
        target = raw_target.strip()
        if not target or target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        target_path = target.split("#", 1)[0].strip()
        if target_path:
            targets.append(target_path)
    return targets


def _all_step_runs(job: dict[str, Any]) -> str:
    steps = job.get("steps", [])
    assert isinstance(steps, list)
    return "\n".join(str(step.get("run", "")) for step in steps if isinstance(step, dict))


def _find_step_index(steps: list[dict[str, Any]], needle: str) -> int:
    for idx, step in enumerate(steps):
        if needle in str(step.get("run", "")):
            return idx
    raise AssertionError(f"Expected step containing {needle!r} in workflow job")


def test_ci_workflow_structure_and_gates() -> None:
    """Verify .github/workflows/ci.yml defines 3 parallel jobs, isolated ports, and >=80% gates."""
    assert CI_WORKFLOW_PATH.is_file(), f"Missing CI workflow at {CI_WORKFLOW_PATH}"
    raw_text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
    assert '"on":' in raw_text, (
        'Quote "on": in ci.yml so YAML 1.1 parsers do not turn it into True.'
    )

    workflow = yaml.safe_load(raw_text)
    assert isinstance(workflow, dict)
    assert "on" in workflow and True not in workflow

    on_cfg = workflow["on"]
    assert "main" in on_cfg["push"]["branches"]
    assert "feat/**" in on_cfg["push"]["branches"]
    assert "main" in on_cfg["pull_request"]["branches"]

    assert workflow.get("permissions") == {"contents": "read"}
    concurrency = workflow.get("concurrency", {})
    assert "github.head_ref || github.ref" in str(concurrency.get("group", ""))
    assert (
        str(concurrency.get("cancel-in-progress", ""))
        == "${{ github.event_name == 'pull_request' }}"
    )

    jobs = workflow.get("jobs", {})
    assert set(jobs.keys()) == {
        "lint-and-invariants",
        "pytest-and-coverage",
        "docker-compose-build",
    }
    for job_name, job_def in jobs.items():
        assert "needs" not in job_def, f"Job '{job_name}' should run in parallel without needs:"
        timeout = job_def.get("timeout-minutes")
        assert isinstance(timeout, int) and 1 <= timeout <= 30, (
            f"Job '{job_name}' must declare timeout-minutes in 1..30, got {timeout!r}"
        )

    lint_runs = _all_step_runs(jobs["lint-and-invariants"])
    for expected_cmd in (
        "uv run ruff check .",
        "uv run ruff format --check .",
        "uv run mypy src tests evals alembic",
        "audit_qdrant_zerocode.py --self-test",
        "validate_diff_and_payload.py --self-test",
        "check_kpi_gates.py --self-test",
        "check_kpi_gates.py --report evals/results/latest_benchmark.json --require-live",
    ):
        assert expected_cmd in lint_runs

    pytest_job = jobs["pytest-and-coverage"]
    services = pytest_job.get("services", {})
    assert set(services.keys()) == {"postgres", "redis", "qdrant"}
    assert "5433:5432" in services["postgres"]["ports"]
    assert "6381:6379" in services["redis"]["ports"]
    assert "6333:6333" in services["qdrant"]["ports"]
    assert "6334:6334" in services["qdrant"]["ports"]

    job_env = pytest_job.get("env", {})
    assert "CODESIGHT_QDRANT_CONTAINER" not in job_env, (
        "CODESIGHT_QDRANT_CONTAINER must be set at step level where job.services is valid"
    )
    assert str(job_env.get("LANGFUSE_TRACING_ENABLED", "")).lower() != "false", (
        "Do not set LANGFUSE_TRACING_ENABLED=false globally in CI; Langfuse SDK "
        "overrides tracing_enabled=True and silences in-memory RecordingSpanExporter tests."
    )
    assert "LANGFUSE_PUBLIC_KEY" not in job_env
    assert "LANGFUSE_SECRET_KEY" not in job_env
    assert str(job_env.get("POSTGRES_PORT")) == "5433"
    assert str(job_env.get("REDIS_PORT")) == "6381"
    assert str(job_env.get("QDRANT_HTTP_PORT")) == "6333"
    assert str(job_env.get("QDRANT_GRPC_PORT")) == "6334"

    steps = [s for s in pytest_job.get("steps", []) if isinstance(s, dict)]
    readyz_idx = _find_step_index(steps, "127.0.0.1:6333/readyz")
    alembic_idx = _find_step_index(steps, "uv run alembic upgrade head")
    pytest_idx = _find_step_index(steps, "uv run pytest")
    core_cov_idx = _find_step_index(steps, "core_packages")
    assert readyz_idx < alembic_idx < pytest_idx < core_cov_idx

    pytest_step = steps[pytest_idx]
    pytest_step_env = pytest_step.get("env", {})
    assert pytest_step_env.get("CODESIGHT_QDRANT_CONTAINER") == "${{ job.services.qdrant.id }}"
    pytest_step_run = str(pytest_step.get("run", ""))
    assert '-m "not live"' in pytest_step_run
    assert "--cov=src" in pytest_step_run
    assert "--cov-fail-under=80" in pytest_step_run
    assert "--cov-report=json:.coverage.json" in pytest_step_run

    core_cov_run = str(steps[core_cov_idx].get("run", ""))
    assert 'Path(".coverage.json")' in core_cov_run
    for core_pkg in ("diff", "ast_engine", "rag", "scoring"):
        assert f"src/codesight/{core_pkg}" in core_cov_run

    pytest_runs = _all_step_runs(pytest_job)
    inline_scripts = _INLINE_PY_SCRIPT_RE.findall(pytest_runs)
    assert len(inline_scripts) == 2
    for script in inline_scripts:
        ast.parse(textwrap.dedent(script))

    docker_runs = _all_step_runs(jobs["docker-compose-build"])
    assert "docker compose -f docker-compose.yml config -q" in docker_runs
    assert "docker compose -p codesight build" in docker_runs
    assert "docker run --rm codesight-ai:local codesight version" in docker_runs
    assert "load_benchmark_overlay" in docker_runs


def test_adr_index_and_five_madr_files() -> None:
    """Verify docs/adr/README.md and ADR-001..005 exist, follow MADR, and cite real files."""
    assert ADR_INDEX_PATH.is_file(), f"Missing ADR index at {ADR_INDEX_PATH}"
    index_text = ADR_INDEX_PATH.read_text(encoding="utf-8")

    for filename in EXPECTED_ADR_FILES:
        assert filename in index_text, f"ADR index must link to {filename}"
        adr_path = ADR_DIR / filename
        assert adr_path.is_file(), f"Missing ADR document at {adr_path}"
        content = adr_path.read_text(encoding="utf-8")

        for section in ("Status", "Context", "Considered Alternatives", "Decision"):
            assert re.search(rf"^##\s+.*{re.escape(section)}", content, re.MULTILINE), (
                f"{filename} is missing MADR section '{section}'"
            )
        assert re.search(r"^##\s+.*(Consequences|Quantitative)", content, re.MULTILINE), (
            f"{filename} is missing Consequences / Quantitative section"
        )
        assert "```mermaid" in content, f"{filename} must include at least one Mermaid diagram"

        cited_paths = _SRC_PATH_RE.findall(content)
        assert cited_paths, f"{filename} must cite at least one src/codesight/*.py module"
        for rel_src in cited_paths:
            assert (REPO_ROOT / rel_src).is_file(), f"{filename} cites missing file: {rel_src}"


def test_portfolio_readme_contract_and_kpi_parity() -> None:
    """Verify README.md two-tier quickstart, isolated ports, ADR links, and DeepEval KPIs."""
    assert README_PATH.is_file(), f"Missing portfolio README at {README_PATH}"
    readme_text = README_PATH.read_text(encoding="utf-8")

    assert "```mermaid" in readme_text

    for required_token in (
        "GEMINI_API_KEY",
        "GITHUB_TOKEN",
        "codesight review https://github.com/Tieens-04/CodeSight-AI/pull/26 --no-publish",
        "--dry-run",
        "docker compose -p codesight up -d --build",
        "curl -sf http://localhost:8082/health",
        "codesight index",
        "http://localhost:8082/radar",
        'uv run pytest -m "not live" --cov=src --cov-fail-under=80',
        "5433",
        "6381",
        "6333",
        "6334",
        "8082",
        "docs/github_app_setup.md",
        "docs/benchmark_results.md",
        "docs/adr/README.md",
        ".codesight.example.yaml",
    ):
        assert required_token in readme_text, (
            f"README.md missing expected content: {required_token}"
        )

    report = json.loads(BENCHMARK_REPORT_PATH.read_text(encoding="utf-8"))
    metrics = report["metrics"]
    expected_kpi_rows = (
        ("Precision", f"{metrics['precision'] * 100:.2f}%"),
        ("Recall", f"{metrics['recall'] * 100:.2f}%"),
        ("F1-Score", f"{metrics['f1'] * 100:.2f}%"),
        ("Clean PR False Positive Rate", f"{metrics['clean_pr_fp_rate'] * 100:.2f}%"),
        ("Suggestion Syntax Pass Rate", f"{metrics['suggestion_syntax_pass_rate'] * 100:.2f}%"),
        ("Token Reduction", f"{metrics['token_reduction'] * 100:.2f}%"),
        ("Mean RAG Faithfulness", f"{metrics['mean_faithfulness']:.4f}"),
        ("Avg Graph Latency", f"{metrics['avg_e2e_latency_seconds']:.2f}s"),
        ("P95 Graph Latency", f"{metrics['p95_e2e_latency_seconds']:.2f}s"),
    )
    table_lines = [line for line in readme_text.splitlines() if line.lstrip().startswith("|")]
    for row_label, metric_str in expected_kpi_rows:
        matching_rows = [line for line in table_lines if row_label in line]
        assert matching_rows, f"README.md KPI table missing row for {row_label!r}"
        assert any(metric_str in line for line in matching_rows), (
            f"README.md KPI row {row_label!r} out of sync: missing {metric_str}"
        )


def test_markdown_link_extractor_handles_inline_fences_and_nested_badges() -> None:
    """Verify inline multi-backtick spans and nested badge links are parsed accurately."""
    sample = "\n".join(
        [
            "[![CI](https://example.com/badge.svg)](.github/workflows/ci.yml)",
            "",
            "Inline ```` ```suggestion ```` prose followed by [real link](docs/real.md).",
            "",
            "```mermaid",
            "flowchart LR",
            "  A --> B",
            "```",
            "",
            "Tail [ignored](inside/inline/code) is `not [ignored](docs/fake.md)`.",
        ]
    )
    assert _extract_relative_links(sample) == [
        ".github/workflows/ci.yml",
        "docs/real.md",
        "inside/inline/code",
    ]


def test_markdown_relative_links_resolve() -> None:
    """Verify every relative Markdown link across README, demo docs, and ADRs resolves on disk."""
    markdown_files = [
        README_PATH,
        DEMO_RUNBOOK_PATH,
        BENCHMARK_DOC_PATH,
        ADR_INDEX_PATH,
        *(ADR_DIR / name for name in EXPECTED_ADR_FILES),
    ]
    for md_file in markdown_files:
        assert md_file.is_file(), f"Missing markdown file {md_file}"
        text = md_file.read_text(encoding="utf-8")
        for target in _extract_relative_links(text):
            resolved = (md_file.parent / target).resolve()
            assert resolved.exists(), f"Broken link in {md_file.relative_to(REPO_ROOT)}: {target}"


def test_package_version_is_v1_release() -> None:
    """Verify package runtime version matches pyproject.toml at 1.0.0."""
    pyproject_data = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    assert pyproject_data["project"]["version"] == "1.0.0"
    assert codesight.__version__ == "1.0.0"


def test_live_demo_assets_and_runbook_contracts() -> None:
    """Verify v1.0.0 demo runbook, valid PNG assets, and README walkthrough references."""
    assert DEMO_RUNBOOK_PATH.is_file(), f"Missing demo runbook at {DEMO_RUNBOOK_PATH}"
    runbook_text = DEMO_RUNBOOK_PATH.read_text(encoding="utf-8")
    for required_token in (
        "docker compose -p codesight up -d --build",
        "codesight index",
        "http://localhost:8082/radar",
        "Tieens-04/codesight-demo-sandbox",
        "768-dim architecture doc vectors with single-line section headings only",
        "9e0ca4dcbe20eb3b4faa94293f31fb08",
        "84d59fde-baf3-4009-b52e-f7b9d0c9981d",
        "0.69s",
        "DiffHunkMapper",
        "GitHubReviewPublisher",
        "Logic & Performance Auditor",
    ):
        assert required_token in runbook_text, f"demo_runbook.md missing {required_token!r}"

    for forbidden_token in (
        "architecture doc summaries",
        "`HunkMapper`",
        "Perf & Arch Auditor",
        "0.64s",
    ):
        assert forbidden_token not in runbook_text, (
            f"demo_runbook.md still contains stale token {forbidden_token!r}"
        )

    for asset_path in DEMO_ASSET_PATHS:
        assert asset_path.is_file(), f"Missing demo screenshot at {asset_path}"
        data = asset_path.read_bytes()
        assert len(data) > 1024, (
            f"Demo screenshot {asset_path} is unexpectedly small ({len(data)} bytes)"
        )
        assert data.startswith(PNG_SIGNATURE), f"Demo screenshot {asset_path} is not a valid PNG"

    readme_text = README_PATH.read_text(encoding="utf-8")
    for required_readme_ref in (
        "v1.0.0",
        "docs/assets/demo-github-pr-review.png",
        "docs/assets/demo-radar-dashboard.png",
        "docs/assets/demo-langfuse-trace.png",
        "docs/demo_runbook.md",
        "9e0ca4dcbe20eb3b4faa94293f31fb08",
        "84d59fde-baf3-4009-b52e-f7b9d0c9981d",
    ):
        assert required_readme_ref in readme_text, (
            f"README.md missing live demo reference {required_readme_ref!r}"
        )

    benchmark_text = BENCHMARK_DOC_PATH.read_text(encoding="utf-8")
    for required_benchmark_ref in (
        "9e0ca4dcbe20eb3b4faa94293f31fb08",
        "84d59fde-baf3-4009-b52e-f7b9d0c9981d",
        "0.69s",
    ):
        assert required_benchmark_ref in benchmark_text, (
            f"docs/benchmark_results.md missing {required_benchmark_ref!r}"
        )


def test_pyproject_declares_live_pytest_marker() -> None:
    """Verify pyproject.toml registers the `live` marker for strict_markers=true."""
    pyproject_data = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    markers = pyproject_data["tool"]["pytest"]["ini_options"]["markers"]
    assert any(isinstance(m, str) and m.startswith("live:") for m in markers)


def test_dockerfile_and_dockerignore_contracts() -> None:
    """Verify pinned uv tag, benchmark JSON copy in runtime image, and slim build context."""
    dockerfile_text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert ":latest" not in dockerfile_text
    assert "ghcr.io/astral-sh/uv:0.13.8" in dockerfile_text
    assert "evals/results/latest_benchmark.json" in dockerfile_text

    ignore_raw = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    ignore_lines = {ln.strip() for ln in ignore_raw.splitlines() if ln.strip()}
    for excluded in ("graphify-out", "evals/cassettes", "evals/dataset"):
        assert excluded in ignore_lines, f".dockerignore missing {excluded!r}"
    assert "evals" not in ignore_lines
    assert "evals/results" not in ignore_lines


def test_docker_compose_hardening_and_redis_password_contracts() -> None:
    """Verify codesight-migrate hardening and codesight-redis conditional REDIS_PASSWORD support."""
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]

    migrate = services["codesight-migrate"]
    assert migrate.get("read_only") is True
    assert "no-new-privileges:true" in migrate.get("security_opt", [])
    assert any(str(entry).startswith("/tmp:") for entry in migrate.get("tmpfs", []))

    redis_svc = services["codesight-redis"]
    assert "127.0.0.1:${REDIS_PORT:-6381}:6379" in redis_svc.get("ports", [])
    redis_env = redis_svc.get("environment", {})
    assert isinstance(redis_env, dict) and "REDIS_PASSWORD" in redis_env

    raw_cmd = redis_svc.get("command")
    cmd_text = (
        " ".join(str(part) for part in raw_cmd) if isinstance(raw_cmd, list) else str(raw_cmd)
    )
    assert "--requirepass" in cmd_text
    assert "REDIS_PASSWORD" in cmd_text
    assert "exec docker-entrypoint.sh" in cmd_text

    hc_test = redis_svc.get("healthcheck", {}).get("test", [])
    hc_text = " ".join(str(part) for part in hc_test) if isinstance(hc_test, list) else str(hc_test)
    assert "REDISCLI_AUTH" in hc_text
    assert "REDIS_PASSWORD" in hc_text
    assert "PONG" in hc_text
    assert "= PONG" in hc_text


def test_preclose_audit_marker_filter_and_core_package_coverage(tmp_path: Path) -> None:
    """Verify preclose_audit.py filters `-m not live` and checks >=80% per core package."""
    script_path = (
        REPO_ROOT
        / ".agents"
        / "skills"
        / "codesight-jira-workflow"
        / "scripts"
        / "preclose_audit.py"
    )
    spec = importlib.util.spec_from_file_location("test_preclose_audit_mod", script_path)
    assert spec is not None and spec.loader is not None
    mod: Any = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    cov_json = tmp_path / "cov.json"
    cmd_filtered = mod.build_pytest_cov_cmd(
        "uv", include_live_gemini=False, has_src=True, cov_json_path=cov_json
    )
    assert "-m" in cmd_filtered
    m_idx = cmd_filtered.index("-m")
    assert cmd_filtered[m_idx + 1] == "not live"
    assert "--cov=src" in cmd_filtered
    assert "--cov-fail-under=80" in cmd_filtered
    assert f"--cov-report=json:{cov_json}" in cmd_filtered

    cmd_live = mod.build_pytest_cov_cmd("uv", include_live_gemini=True, has_src=True)
    assert "-m" not in cmd_live

    pass_payload = {
        "files": {
            "src\\codesight\\diff\\parser.py": {
                "summary": {
                    "covered_lines": 80,
                    "num_statements": 90,
                    "covered_branches": 10,
                    "num_branches": 10,
                }
            },
            "src/codesight/ast_engine/registry.py": {
                "summary": {
                    "covered_lines": 40,
                    "num_statements": 45,
                    "covered_branches": 5,
                    "num_branches": 5,
                }
            },
            "src/codesight/rag/retriever.py": {
                "summary": {
                    "covered_lines": 40,
                    "num_statements": 45,
                    "covered_branches": 5,
                    "num_branches": 5,
                }
            },
            "src/codesight/scoring/debt_scorer.py": {
                "summary": {
                    "covered_lines": 40,
                    "num_statements": 45,
                    "covered_branches": 5,
                    "num_branches": 5,
                }
            },
        }
    }
    pass_path = tmp_path / "cov_pass.json"
    pass_path.write_text(json.dumps(pass_payload), encoding="utf-8")
    errors_ok, summaries_ok = mod.check_core_package_coverage(pass_path)
    assert errors_ok == []
    assert len(summaries_ok) == 4

    fail_payload = json.loads(json.dumps(pass_payload))
    fail_payload["files"]["src/codesight/rag/retriever.py"]["summary"] = {
        "covered_lines": 60,
        "num_statements": 80,
        "covered_branches": 10,
        "num_branches": 20,
    }
    fail_path = tmp_path / "cov_fail.json"
    fail_path.write_text(json.dumps(fail_payload), encoding="utf-8")
    errors_fail, _ = mod.check_core_package_coverage(fail_path)
    assert len(errors_fail) == 1
    assert "src/codesight/rag" in errors_fail[0]


def test_preclose_audit_check_git_detects_first_line_modified_env_renames_and_untracked_secrets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify check_git preserves leading spaces on line 1, expands -uall, and inspects renames."""
    script_path = (
        REPO_ROOT
        / ".agents"
        / "skills"
        / "codesight-jira-workflow"
        / "scripts"
        / "preclose_audit.py"
    )
    spec = importlib.util.spec_from_file_location("test_preclose_audit_git_mod", script_path)
    assert spec is not None and spec.loader is not None
    mod: Any = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    rc_raw, out_raw = mod.run_cmd([sys.executable, "-c", "print(' M .env')"], tmp_path, strip=False)
    assert rc_raw == 0
    assert out_raw == " M .env"

    rc_stripped, out_stripped = mod.run_cmd([sys.executable, "-c", "print(' M .env')"], tmp_path)
    assert rc_stripped == 0
    assert out_stripped == "M .env"

    recorded_calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run_cmd(cmd: list[str], cwd: Path, **kwargs: Any) -> tuple[int, str]:
        assert cwd == tmp_path
        recorded_calls.append((cmd, kwargs))
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "feat/ca-10-test"
        if cmd[:2] == ["git", "status"]:
            assert "-uall" in cmd
            assert "--porcelain=v1" in cmd
            assert kwargs.get("strip") is False
            return (
                0,
                "\n".join(
                    [
                        " M .env",
                        "?? secrets/app.pem",
                        "R  old.txt -> .env.prod",
                        '?? "certs/my key.key"',
                        " M .env.example",
                    ]
                ),
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(mod, "run_cmd", fake_run_cmd)
    errors = mod.check_git(tmp_path, ticket="CA-10")
    assert len(recorded_calls) == 2
    assert len(errors) == 4
    joined = "\n".join(errors)
    assert "'.env'" in joined
    assert "'secrets/app.pem'" in joined
    assert "'.env.prod'" in joined
    assert "'certs/my key.key'" in joined
    assert ".env.example" not in joined


def test_audit03_06_env_example_parity_with_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify .env.example covers every Settings field once and active defaults match."""
    line_re = re.compile(r"^(#\s*)?([A-Z][A-Z0-9_]+)=(.*)$")
    seen_keys: list[str] = []
    active_keys: set[str] = set()

    for raw_line in ENV_EXAMPLE_PATH.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        match = line_re.match(stripped)
        if not match:
            continue
        is_commented, key, _value = match.groups()
        seen_keys.append(key)
        if is_commented is None:
            active_keys.add(key)

    assert len(seen_keys) == len(set(seen_keys))
    expected_keys = {name.upper() for name in Settings.model_fields}
    assert set(seen_keys) == expected_keys

    for env_key in expected_keys:
        monkeypatch.delenv(env_key, raising=False)

    default_cfg = Settings(_env_file=None)
    example_cfg = Settings(_env_file=ENV_EXAMPLE_PATH)
    for key in sorted(active_keys):
        field_name = key.lower()
        actual = getattr(example_cfg, field_name)
        expected = getattr(default_cfg, field_name)
        if isinstance(actual, SecretStr) and isinstance(expected, SecretStr):
            assert actual.get_secret_value() == expected.get_secret_value(), key
        else:
            assert actual == expected, key
