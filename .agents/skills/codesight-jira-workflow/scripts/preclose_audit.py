"""Pre-close mechanical gate for CodeSight-AI Jira tickets (CA-*).

Checks:
1. Git repository exists, active branch matches `feat/ca-<N>-<slug>`, no secret files untracked/staged.
2. Docker coexistence: ensures no `codesight-*` container binds reserved FlintFlow/DocuMind host ports.
3. Quality gates via `uv run` (`ruff`, `mypy`, `pytest --cov`) once `pyproject.toml` exists.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

RESERVED_HOST_PORTS = {
    "3001": "flintflow",
    "6379": "flintflow-redis",
    "8080": "flintflow",
    "3002": "documind",
    "5432": "documind-postgres",
    "6380": "documind-redis",
    "8081": "documind",
    "9000": "documind-minio",
    "9001": "documind-minio-console",
}
SECRET_FILE_PATTERNS = re.compile(r"(^|/)\.env($|\.(?!example$|sample$|template$))|\.pem$|\.key$", re.IGNORECASE)
CORE_COVERAGE_PACKAGES: tuple[str, ...] = (
    "src/codesight/diff",
    "src/codesight/ast_engine",
    "src/codesight/rag",
    "src/codesight/scoring",
)
CORE_COVERAGE_MIN_PCT = 80.0


def run_cmd(cmd: list[str], cwd: Path, *, strip: bool = True) -> tuple[int, str]:
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (proc.stdout + "\n" + proc.stderr).strip() if strip else proc.stdout.rstrip("\r\n")
    return proc.returncode, out


def resolve_uv() -> str | None:
    found = shutil.which("uv")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv")
    return str(fallback) if fallback.exists() else None


def check_git(repo_root: Path, ticket: str | None) -> list[str]:
    errors: list[str] = []
    rc, branch = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo_root)
    if rc != 0:
        errors.append("Git repository is not initialized or has no commits (`git rev-parse HEAD` failed).")
        return errors

    expected_prefix = f"feat/{ticket.lower()}-" if ticket else "feat/ca-"
    if not re.match(r"^feat/ca-\d+-[a-z0-9][a-z0-9-]*$", branch):
        errors.append(f"Active Git branch '{branch}' must match 'feat/ca-<number>-<short-slug>'.")
    elif ticket and not branch.startswith(expected_prefix):
        errors.append(f"Active Git branch '{branch}' does not match ticket '{ticket}' (expected '{expected_prefix}*').")

    rc, status_out = run_cmd(["git", "status", "--porcelain=v1", "-uall"], repo_root, strip=False)
    if rc == 0 and status_out:
        for line in status_out.splitlines():
            if len(line) < 4:
                continue
            path_part = line[3:].strip()
            if " -> " in path_part:
                path_part = path_part.split(" -> ", 1)[1].strip()
            path_part = path_part.strip('"')
            if SECRET_FILE_PATTERNS.search(path_part):
                errors.append(f"Secret/credential file exposed in git workspace: '{path_part}'. Add to .gitignore!")
    return errors


def check_docker_ports(repo_root: Path) -> list[str]:
    errors: list[str] = []
    if not shutil.which("docker"):
        return errors
    rc, out = run_cmd(["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"], repo_root)
    if rc != 0:
        return errors
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 1)
        name = parts[0].strip()
        ports = parts[1] if len(parts) > 1 else ""
        if not name.lower().startswith("codesight"):
            continue
        for host_port, owner in RESERVED_HOST_PORTS.items():
            if f":{host_port}->" in ports:
                errors.append(f"Container '{name}' collides with reserved host port {host_port} ({owner})!")
    return errors


def build_pytest_cov_cmd(
    uv_bin: str,
    *,
    include_live_gemini: bool,
    has_src: bool,
    cov_json_path: Path | None = None,
) -> list[str]:
    cov_args = [uv_bin, "run", "pytest"]
    if not include_live_gemini:
        cov_args.extend(["-m", "not live"])
    if has_src:
        cov_args.extend(["--cov=src", "--cov-fail-under=80"])
        if cov_json_path is not None:
            cov_args.append(f"--cov-report=json:{cov_json_path}")
    return cov_args


def check_core_package_coverage(
    coverage_json_path: Path,
    *,
    min_pct: float = CORE_COVERAGE_MIN_PCT,
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    summaries: list[str] = []
    if not coverage_json_path.is_file():
        errors.append(f"Coverage JSON report missing at {coverage_json_path}.")
        return errors, summaries

    data = json.loads(coverage_json_path.read_text(encoding="utf-8"))
    files = {
        k.replace("\\", "/"): v["summary"]
        for k, v in (data.get("files") or {}).items()
        if isinstance(v, dict) and isinstance(v.get("summary"), dict)
    }
    for pkg in CORE_COVERAGE_PACKAGES:
        matched = [
            s
            for path, s in files.items()
            if path.startswith(pkg + "/") or f"/{pkg}/" in path
        ]
        if not matched:
            errors.append(f"{pkg}: no coverage entries found")
            summaries.append(f"{pkg}: FAIL (no coverage entries)")
            continue
        covered = sum(
            int(s.get("covered_lines", 0)) + int(s.get("covered_branches", 0))
            for s in matched
        )
        total = sum(
            int(s.get("num_statements", 0)) + int(s.get("num_branches", 0))
            for s in matched
        )
        pct = (covered / total * 100.0) if total else 100.0
        status = "PASS" if pct >= min_pct else "FAIL"
        summaries.append(f"{pkg}: {status} ({pct:.2f}% {covered}/{total})")
        if pct < min_pct:
            errors.append(f"Core package '{pkg}' coverage {pct:.2f}% < {min_pct:.2f}% minimum.")
    return errors, summaries


def check_python_gates(
    repo_root: Path,
    *,
    include_live_gemini: bool = False,
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    summaries: list[str] = []
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.exists():
        errors.append("Missing `pyproject.toml` at repository root.")
        return errors, summaries

    uv_bin = resolve_uv()
    if not uv_bin:
        errors.append("`uv` executable not found on PATH or `~/.local/bin`.")
        return errors, summaries

    rc, out = run_cmd([uv_bin, "run", "ruff", "check", "."], repo_root)
    summaries.append(f"ruff: {'PASS' if rc == 0 else 'FAIL'} ({out.splitlines()[-1] if out else 'ok'})")
    if rc != 0:
        errors.append(f"`uv run ruff check .` failed:\n{out}")

    rc, out = run_cmd([uv_bin, "run", "ruff", "format", "--check", "."], repo_root)
    summaries.append(
        f"ruff-format: {'PASS' if rc == 0 else 'FAIL'} ({out.splitlines()[-1] if out else 'ok'})"
    )
    if rc != 0:
        errors.append(f"`uv run ruff format --check .` failed:\n{out}")

    mypy_targets = [d for d in ("src", "tests", "evals", "alembic") if (repo_root / d).exists()]
    if not mypy_targets:
        mypy_targets = ["."]
    rc, out = run_cmd([uv_bin, "run", "mypy", *mypy_targets], repo_root)
    summaries.append(f"mypy: {'PASS' if rc == 0 else 'FAIL'} ({out.splitlines()[-1] if out else 'ok'})")
    if rc != 0:
        errors.append(f"`uv run mypy {' '.join(mypy_targets)}` failed:\n{out}")

    if (repo_root / "tests").exists():
        has_src = (repo_root / "src").exists()
        cov_json_path: Path | None = None
        if has_src:
            with tempfile.NamedTemporaryFile(
                prefix="codesight-preclose-cov-",
                suffix=".json",
                delete=False,
            ) as tmp_cov:
                cov_json_path = Path(tmp_cov.name)
        try:
            cov_args = build_pytest_cov_cmd(
                uv_bin,
                include_live_gemini=include_live_gemini,
                has_src=has_src,
                cov_json_path=cov_json_path,
            )
            rc, out = run_cmd(cov_args, repo_root)
            summaries.append(f"pytest: {'PASS' if rc == 0 else 'FAIL'} ({out.splitlines()[-1] if out else 'ok'})")
            if rc != 0:
                errors.append(f"`{' '.join(cov_args)}` failed:\n{out}")
            elif cov_json_path is not None:
                core_errs, core_summaries = check_core_package_coverage(cov_json_path)
                summaries.extend(core_summaries)
                errors.extend(core_errs)
        finally:
            if cov_json_path is not None:
                cov_json_path.unlink(missing_ok=True)
    else:
        errors.append("Missing `tests/` directory — unit tests are required before closing a ticket.")

    return errors, summaries


def main() -> int:
    parser = argparse.ArgumentParser(description="Run CodeSight-AI pre-close Jira quality gate.")
    parser.add_argument("--ticket", default=None, help="Jira key, e.g., CA-5")
    parser.add_argument("--repo-root", default=".", help="Path to repository root")
    parser.add_argument(
        "--include-live-gemini",
        action="store_true",
        help="Include live external Gemini API tests instead of filtering them out for deterministic pre-close runs.",
    )
    args = parser.parse_args()

    repo_root = Path(args.repo_root).resolve()
    all_errors: list[str] = []
    all_errors.extend(check_git(repo_root, args.ticket))
    all_errors.extend(check_docker_ports(repo_root))
    py_errors, summaries = check_python_gates(
        repo_root,
        include_live_gemini=args.include_live_gemini,
    )
    all_errors.extend(py_errors)

    for s in summaries:
        print(f"[GATE] {s}")

    if all_errors:
        print("\n[BLOCKED] Pre-close audit failed — keep Jira ticket in '31' (Verify / Test):")
        for idx, err in enumerate(all_errors, 1):
            print(f"  {idx}. {err}")
        return 1

    print("\n[PASS] All CodeSight-AI pre-close gates passed. Ready for `jira_add_comment` -> transition `41` (Done).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
