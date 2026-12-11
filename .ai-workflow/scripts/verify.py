#!/usr/bin/env python3
"""Deterministic verification, scope/hygiene, audit-scan, and board CLI for CodeSight-AI.

Subcommands:
  - diff        : Fast (<0.2s) branch, gitignore, Docker port coexistence, tracked + untracked `??`
                  scope classification, whitespace (`git diff --check`), and hygiene/secret scan.
  - check       : Runs `diff` + Ruff format/lint + Mypy strict + Pytest (>=80% branch cov) +
                  optional live integration tests, domain mechanical guards, `preclose_audit.py`,
                  and Playwright `--headed` — summarized in one compact Markdown table.
  - board       : Syncs `.ai-workflow/BOARD.md` from `.ai-workflow/tasks/CA-*` + `main` git history
                  with 0 LLM tokens.
  - audit-scan  : Full-repo or scoped codebase inventory, security baselines, hygiene scan,
                  and non-blocking advisory smells for `/ai-audit`.
  - audit-board : Syncs `.ai-workflow/AUDIT_BOARD.md` from `.ai-workflow/audit/runs/AUDIT-*`.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

CANONICAL_STATUSES: tuple[str, ...] = (
    "Todo",
    "Working",
    "Blocked",
    "Ready for Review",
    "Done",
)

STATUS_PRIORITY: dict[str, int] = {
    "Blocked": 0,
    "Ready for Review": 1,
    "Working": 2,
    "Todo": 3,
    "Done": 4,
}

RESERVED_HOST_PORTS: dict[str, str] = {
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

CANONICAL_HOST_PORT_ENV_KEYS: frozenset[str] = frozenset(
    {
        "API_PORT",
        "POSTGRES_PORT",
        "REDIS_PORT",
        "QDRANT_HTTP_PORT",
        "QDRANT_GRPC_PORT",
    }
)

CORE_COVERAGE_PACKAGES: tuple[str, ...] = (
    "src/codesight/diff",
    "src/codesight/ast_engine",
    "src/codesight/rag",
    "src/codesight/scoring",
)
CORE_COVERAGE_MIN_PCT: float = 80.0

AUDIT_SCOPES: frozenset[str] = frozenset(
    {
        "all",
        "full",
        "core",
        "api",
        "worker",
        "rag",
        "evals",
        "infra",
        "tests",
        "docs",
    }
)

TEXT_SCAN_EXT: frozenset[str] = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".html",
        ".jinja",
        ".jinja2",
        ".json",
        ".toml",
        ".yml",
        ".yaml",
        ".sql",
        ".ini",
        ".cfg",
        ".env",
    }
)

ADVISORY_EXT: frozenset[str] = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".html",
        ".jinja",
        ".jinja2",
        ".sql",
        ".yml",
        ".yaml",
        ".sh",
        ".ps1",
    }
)

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Private key header",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    ),
    ("GitHub PAT/App token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("GitHub fine-grained PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{50,}\b")),
    ("Google AI Studio key", re.compile(r"\bAIzaSy[A-Za-z0-9_-]{33}\b")),
    ("OpenAI/API sk- token", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9]{32,}\b")),
)

BRANCH_RE = re.compile(r"^feat/ca-\d+-[a-z0-9][a-z0-9-]*$")
AUDIT_BRANCH_RE = re.compile(r"^(?:bugfix|chore|docs|audit)/audit-\d+(?:-[a-z0-9]+)*$")
HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
DEBUGGER_RE = re.compile(r"\b(?:breakpoint|pdb\.set_trace|ipdb\.set_trace)\s*\(")
BARE_PRINT_RE = re.compile(r"(?<![.\w])print\s*\(")
UNCONDITIONAL_SKIP_RE = re.compile(r"@pytest\.mark\.skip\b(?!if)")
TODO_FIXME_RE = re.compile(r"\b(?:TODO|FIXME|HACK|XXX)\b")
SILENT_EXCEPT_RE = re.compile(r"^\s*except(?:\s+Exception)?(?:\s+as\s+\w+)?\s*:\s*(?:#.*)?$")
SILENT_EXCEPT_BODY_RE = re.compile(r"^(?:pass|\.\.\.|return\s+None)\s*(?:#.*)?$")
LEGACY_GENAI_RE = re.compile(r"^\s*(?:import|from)\s+google\.generativeai\b")
UNSAFE_YAML_LOAD_RE = re.compile(r"\byaml\.load\s*\(")


@dataclass(frozen=True)
class ParsedGitStatus:
    modified: list[str]
    deleted: list[str]
    untracked: list[str]
    live_files: list[str]


@dataclass(frozen=True)
class ScopeSummary:
    touches_api_worker_db: bool
    touches_alembic: bool
    touches_ast_rag: bool
    touches_diff_agents: bool
    touches_scoring_radar_evals: bool
    touches_docs: bool
    python_files: list[str]


@dataclass(frozen=True)
class CleanlinessResult:
    ok: bool
    issues: list[str]


@dataclass(frozen=True)
class ParsedState:
    status: str | None
    step: str | None
    branch: str | None
    objective: str | None
    strikes: int
    next_gate: str | None


@dataclass(frozen=True)
class TicketBoardRow:
    ticket_id: str
    status: str
    step: str
    branch: str
    objective: str
    strikes: int
    next_gate: str


@dataclass(frozen=True)
class BoardSnapshot:
    active: list[TicketBoardRow]
    done: list[TicketBoardRow]
    current_branch: str


@dataclass(frozen=True)
class WorkingTreeContext:
    branch: str
    branch_ok: bool
    branch_reason: str | None
    parsed_status: ParsedGitStatus
    scopes: ScopeSummary
    whitespace_issues: list[str]
    docker_issues: list[str]
    cleanliness: CleanlinessResult
    workflow_ignored: bool
    audit_runs_ignored: bool = True


@dataclass(frozen=True)
class GateRecord:
    name: str
    command: str
    status: str
    detail: str


@dataclass(frozen=True)
class SecurityBaselineCheck:
    name: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class SecurityBaselineResult:
    ok: bool
    checks: list[SecurityBaselineCheck]
    issues: list[str]


@dataclass(frozen=True)
class AdvisoryBucket:
    count: int
    samples: list[str]


@dataclass(frozen=True)
class AuditAdvisorySummary:
    todo_fixme: AdvisoryBucket
    silent_except: AdvisoryBucket
    type_ignore: AdvisoryBucket
    noqa: AdvisoryBucket


@dataclass(frozen=True)
class AuditInventory:
    total_files: int
    src_total: int
    src_core_api_db_cli: int
    src_ast_diff_rag: int
    src_agents_scoring_vcs_worker: int
    alembic_migrations: int
    unit_tests: int
    integration_tests: int
    evals: int
    infra_ci: int
    docs: int
    has_graph_report: bool


@dataclass(frozen=True)
class AuditScanResult:
    scope: str
    inventory: AuditInventory
    security_baselines: SecurityBaselineResult
    hygiene: CleanlinessResult
    advisories: AuditAdvisorySummary
    ok: bool


@dataclass(frozen=True)
class ParsedAuditState:
    status: str | None
    step: str | None
    branch: str | None
    scope: str | None
    jira: str | None
    waves: str | None
    active_wave: str | None
    findings: str | None
    strikes: int
    open_findings: str | None
    next_gate: str | None


@dataclass(frozen=True)
class AuditBoardRow:
    audit_id: str
    status: str
    step: str
    scope: str
    waves: str
    branch: str
    strikes: int
    findings: str
    next_gate: str


@dataclass(frozen=True)
class AuditBoardSnapshot:
    active: list[AuditBoardRow]
    done: list[AuditBoardRow]
    current_branch: str


def normalize_slashes(file_path: str) -> str:
    return file_path.replace("\\", "/")


def unquote_git_path(raw: str) -> str:
    trimmed = raw.strip()
    if len(trimmed) >= 2 and trimmed.startswith('"') and trimmed.endswith('"'):
        return trimmed[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return trimmed


def validate_branch_name(branch: str, ticket: str | None = None) -> tuple[bool, str | None]:
    name = (branch or "").strip()
    if not name or name == "HEAD":
        return (
            False,
            "Detached or empty HEAD; expected feat/ca-<number>-<short-slug> "
            "or <type>/audit-<id>-<slug>",
        )
    if name in {"main", "master"}:
        return (
            False,
            f'On default branch "{name}"; create feat/ca-<number>-<slug> '
            "or an audit branch from main first",
        )
    for bad_prefix in ("codex/", "feature/"):
        if name.startswith(bad_prefix):
            return (
                False,
                f'Forbidden prefix on "{name}"; CodeSight-AI allows only '
                "feat/ca-<number>-<slug> or (bugfix|chore|docs|audit)/audit-<id>-<slug>",
            )

    if AUDIT_BRANCH_RE.match(name):
        if ticket:
            expected_prefix = f"feat/{ticket.strip().lower()}-"
            return (
                False,
                f'Branch "{name}" is an audit branch and does not match ticket '
                f'"{ticket.upper()}" (expected "{expected_prefix}*")',
            )
        return True, None

    for bad_ticket_prefix in ("bugfix/", "chore/", "docs/"):
        if name.startswith(bad_ticket_prefix):
            return (
                False,
                f'Forbidden prefix on "{name}"; CodeSight-AI requires feat/ca-<number>-<slug> '
                "for CA-* tickets or <type>/audit-<id>-<slug> for /ai-audit",
            )
    if not BRANCH_RE.match(name):
        return (
            False,
            f'Branch "{name}" must match ^feat/ca-<number>-<lowercase-slug>$ '
            "or ^(?:bugfix|chore|docs|audit)/audit-<id>-<slug>$",
        )
    if ticket:
        expected_prefix = f"feat/{ticket.strip().lower()}-"
        if not name.startswith(expected_prefix):
            return (
                False,
                f'Branch "{name}" does not match ticket "{ticket.upper()}" '
                f'(expected "{expected_prefix}*")',
            )
    return True, None


def _is_ignored_workflow_path(file_path: str) -> bool:
    return (
        file_path in {".ai-workflow/BOARD.md", ".ai-workflow/AUDIT_BOARD.md"}
        or file_path.startswith(".ai-workflow/")
        or file_path.startswith(".agents/")
    )


def parse_git_status_porcelain(porcelain_output: str) -> ParsedGitStatus:
    modified: list[str] = []
    deleted: list[str] = []
    untracked: list[str] = []

    for raw_line in (porcelain_output or "").splitlines():
        if len(raw_line) < 4:
            continue
        status = raw_line[:2]
        target = raw_line[3:]

        if status == "??":
            file_path = normalize_slashes(unquote_git_path(target))
            if not _is_ignored_workflow_path(file_path):
                untracked.append(file_path)
            continue

        if " -> " in target:
            target = target.split(" -> ")[-1]
        file_path = normalize_slashes(unquote_git_path(target))
        if _is_ignored_workflow_path(file_path):
            continue

        if "D" in status:
            deleted.append(file_path)
        else:
            modified.append(file_path)

    return ParsedGitStatus(
        modified=modified,
        deleted=deleted,
        untracked=untracked,
        live_files=[*modified, *untracked],
    )


GIT_NAME_STATUS_CODES: frozenset[str] = frozenset({"A", "M", "D", "R", "C", "T", "U"})


def parse_git_name_status(name_status_output: str) -> tuple[list[str], list[str]]:
    modified: list[str] = []
    deleted: list[str] = []
    modified_seen: set[str] = set()
    deleted_seen: set[str] = set()

    for raw_line in (name_status_output or "").splitlines():
        if not raw_line.strip():
            continue
        parts = raw_line.split("\t")
        if len(parts) < 2:
            continue
        code = parts[0].strip()
        if not code or code[0] not in GIT_NAME_STATUS_CODES:
            continue
        if code[0] in {"R", "C"}:
            if len(parts) < 3 or not (len(code) == 1 or code[1:].isdigit()):
                continue
        elif len(code) != 1:
            continue

        file_path = normalize_slashes(unquote_git_path(parts[-1]))
        if not file_path or _is_ignored_workflow_path(file_path):
            continue

        if code[0] == "D":
            if file_path in modified_seen:
                modified_seen.remove(file_path)
                modified = [f for f in modified if f != file_path]
            if file_path not in deleted_seen:
                deleted_seen.add(file_path)
                deleted.append(file_path)
        elif file_path not in modified_seen:
            modified_seen.add(file_path)
            modified.append(file_path)

    return modified, deleted


def classify_scopes(live_files: list[str], deleted_files: list[str] | None = None) -> ScopeSummary:
    all_files = [normalize_slashes(f) for f in [*live_files, *(deleted_files or [])]]

    touches_alembic = any(f.startswith("alembic/") for f in all_files)
    touches_api_worker_db = touches_alembic or any(
        f.startswith(
            (
                "src/codesight/api/",
                "src/codesight/worker/",
                "src/codesight/db/",
                "src/codesight/vcs/",
                "src/codesight/config_reader/",
            )
        )
        for f in all_files
    )
    touches_ast_rag = any(
        f.startswith(("src/codesight/ast_engine/", "src/codesight/rag/"))
        or f.endswith("audit_qdrant_zerocode.py")
        for f in all_files
    )
    touches_diff_agents = any(
        f.startswith(("src/codesight/diff/", "src/codesight/agents/"))
        or f == "src/codesight/vcs/github_publisher.py"
        or f.endswith("validate_diff_and_payload.py")
        for f in all_files
    )
    touches_scoring_radar_evals = any(
        f.startswith(("src/codesight/scoring/", "evals/")) or "/radar" in f for f in all_files
    )
    touches_docs = any(f.startswith("docs/") or f == "README.md" for f in all_files)
    python_files = [normalize_slashes(f) for f in live_files if f.lower().endswith(".py")]

    return ScopeSummary(
        touches_api_worker_db=touches_api_worker_db,
        touches_alembic=touches_alembic,
        touches_ast_rag=touches_ast_rag,
        touches_diff_agents=touches_diff_agents,
        touches_scoring_radar_evals=touches_scoring_radar_evals,
        touches_docs=touches_docs,
        python_files=python_files,
    )


def _is_test_file(file_path: str) -> bool:
    norm = normalize_slashes(file_path)
    base = norm.rsplit("/", 1)[-1]
    return (
        norm.startswith("tests/")
        or "/tests/" in norm
        or base.startswith("test_")
        or base.endswith("_test.py")
    )


def _is_runtime_python_source(file_path: str) -> bool:
    norm = normalize_slashes(file_path)
    return norm.startswith("src/codesight/") and norm.endswith(".py") and not _is_test_file(norm)


def _is_example_env_file(base_name: str) -> bool:
    lower = base_name.lower()
    return lower.endswith((".example", ".sample", ".template"))


def _is_synthetic_eval_fixture(file_path: str) -> bool:
    norm = normalize_slashes(file_path)
    return norm.startswith(("evals/dataset/", "evals/cassettes/", "evals/results/"))


def _extract_compose_service_blocks(compose_content: str) -> dict[str, str]:
    blocks: dict[str, list[str]] = {}
    in_services = False
    service_indent: int | None = None
    current_service: str | None = None

    for line in (compose_content or "").splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)

        if not in_services:
            if indent == 0 and re.match(r"^services\s*:\s*(?:#.*)?$", line):
                in_services = True
            continue

        if indent == 0:
            break

        if service_indent is None:
            service_indent = indent

        if indent == service_indent:
            svc_match = re.match(r"^\s*([A-Za-z0-9_.-]+)\s*:\s*(?:#.*)?$", line)
            if svc_match:
                current_service = svc_match.group(1)
                blocks.setdefault(current_service, [])
            else:
                current_service = None
            continue

        if current_service is not None and indent > service_indent:
            blocks[current_service].append(line)

    return {name: "\n".join(lines) for name, lines in blocks.items()}


def _check_dockerfile_final_stage_user(dockerfile_content: str) -> str | None:
    stages: list[list[str]] = []
    for line in (dockerfile_content or "").splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        if re.match(r"^\s*FROM\b", line, re.IGNORECASE):
            stages.append([])
        elif stages:
            stages[-1].append(line)

    if not stages:
        return "Dockerfile missing FROM stage"

    final_stage = stages[-1]
    last_user: str | None = None
    for line in final_stage:
        user_match = re.match(r"^\s*USER\s+(\S+)", line, re.IGNORECASE)
        if user_match:
            last_user = user_match.group(1).split("#", 1)[0].strip().strip("'\"")

    if last_user is None:
        return "Dockerfile final stage missing non-root USER"

    user_part = last_user.split(":", 1)[0].strip().lower()
    if user_part in {"", "root", "0"}:
        return f"Dockerfile final stage runs as root USER ({last_user})"
    return None


def extract_host_ports_from_compose(compose_content: str) -> list[tuple[int, int, str]]:
    host_ports: list[tuple[int, int, str]] = []
    lines = (compose_content or "").splitlines()
    in_ports = False
    ports_indent = -1

    for idx, line in enumerate(lines, start=1):
        if line.lstrip().startswith("#") or not line.strip():
            continue
        indent = len(line) - len(line.lstrip())

        if re.match(r"^\s*ports\s*:\s*(?:#.*)?$", line):
            in_ports = True
            ports_indent = indent
            continue

        if not in_ports:
            continue
        if indent <= ports_indent:
            in_ports = False
            continue

        item_match = re.match(r"^\s*-\s*(.+)$", line)
        if not item_match:
            continue
        raw = re.sub(r"\s+#.*$", "", item_match.group(1)).strip()
        if len(raw) >= 2 and (
            (raw.startswith('"') and raw.endswith('"'))
            or (raw.startswith("'") and raw.endswith("'"))
        ):
            raw = raw[1:-1]

        resolved = re.sub(r"\$\{[^:}]+:-([^}]+)\}", r"\1", raw)
        resolved = re.sub(r"\$\{[^:}]+:([^}]+)\}", r"\1", resolved)
        resolved = re.sub(r"\$\{[^}]+\}", "", resolved)
        resolved = re.sub(r"^\[[^\]]+\]:", "", resolved)

        segments = resolved.split(":")
        host_part: str | None = None
        if len(segments) >= 3:
            host_part = segments[-2]
        elif len(segments) == 2:
            host_part = segments[0]
        if host_part and host_part.strip().isdigit():
            host_ports.append((idx, int(host_part.strip()), raw))

    return host_ports


def check_security_baselines(
    repo_root: Path,
    tracked_files: list[str] | None = None,
) -> SecurityBaselineResult:
    issues: list[str] = []
    checks: list[SecurityBaselineCheck] = []
    normalized_tracked = [normalize_slashes(f) for f in (tracked_files or [])]

    tracked_secrets: list[str] = []
    for f in normalized_tracked:
        base = f.rsplit("/", 1)[-1].lower()
        is_real_env = (base == ".env" or base.startswith(".env.")) and not _is_example_env_file(
            base
        )
        if is_real_env or base.endswith((".pem", ".key")):
            tracked_secrets.append(f)
    checks.append(
        SecurityBaselineCheck(
            name="No tracked .env* or private keys",
            ok=len(tracked_secrets) == 0,
            detail=(
                "0 tracked .env*/.pem/.key files"
                if not tracked_secrets
                else ", ".join(tracked_secrets)
            ),
        )
    )
    for secret_file in tracked_secrets:
        issues.append(f"{secret_file}: real .env* or private key file is tracked in Git")

    port_collisions: list[str] = []
    compose_ports_count = 0
    compose_ports: list[tuple[int, int, str]] = []
    compose_path = repo_root / "docker-compose.yml"
    compose_content = _read_optional_utf8(compose_path)
    if compose_content:
        compose_ports = extract_host_ports_from_compose(compose_content)
        compose_ports_count = len(compose_ports)
        for line_no, port, raw in compose_ports:
            owner = RESERVED_HOST_PORTS.get(str(port))
            if owner:
                msg = f"docker-compose.yml:{line_no}: port {port} ({raw}) collides with {owner}"
                port_collisions.append(f"compose:{port}({owner})")
                issues.append(msg)

    env_example_content = _read_optional_utf8(repo_root / ".env.example")
    if env_example_content:
        for line_no, raw_line in enumerate(env_example_content.splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, val = (part.strip() for part in stripped.split("=", 1))
            if key in CANONICAL_HOST_PORT_ENV_KEYS and val.isdigit():
                owner = RESERVED_HOST_PORTS.get(str(int(val)))
                if owner:
                    port_collisions.append(f".env.example:{key}={val}({owner})")
                    issues.append(
                        f".env.example:{line_no}: {key}={val} collides with {owner} host port"
                    )

    if compose_content or env_example_content:
        checks.append(
            SecurityBaselineCheck(
                name="Docker & .env.example port coexistence",
                ok=len(port_collisions) == 0,
                detail=(
                    f"{compose_ports_count} compose port binding(s) + .env.example clear"
                    if not port_collisions
                    else ", ".join(port_collisions)
                ),
            )
        )

    dockerfile_content = _read_optional_utf8(repo_root / "Dockerfile")
    if compose_content or dockerfile_content:
        hardening_gaps: list[str] = []
        if compose_content:
            if compose_ports:
                for line_no, _port, raw in compose_ports:
                    if not raw.strip().startswith("127.0.0.1:"):
                        hardening_gaps.append(
                            f"docker-compose.yml:{line_no}: port '{raw}' missing 127.0.0.1: host bind"
                        )
            elif "127.0.0.1:" not in compose_content:
                hardening_gaps.append("missing 127.0.0.1: host bind")

            service_blocks = _extract_compose_service_blocks(compose_content)
            build_services = {
                name: blk
                for name, blk in service_blocks.items()
                if re.search(r"^\s*build\s*:", blk, re.MULTILINE)
            }
            target_services = build_services if build_services else service_blocks
            if not target_services:
                hardening_gaps.append("missing services section")
            else:
                for svc_name, blk in target_services.items():
                    if not re.search(r"^\s*read_only\s*:\s*true\b", blk, re.MULTILINE):
                        hardening_gaps.append(f"service '{svc_name}' missing read_only: true")
                    if not re.search(r"no-new-privileges\s*:\s*true\b", blk):
                        hardening_gaps.append(
                            f"service '{svc_name}' missing no-new-privileges:true"
                        )
                    if not (re.search(r"^\s*tmpfs\s*:", blk, re.MULTILINE) and "/tmp:" in blk):
                        hardening_gaps.append(f"service '{svc_name}' missing /tmp: tmpfs mount")
        if dockerfile_content:
            dockerfile_err = _check_dockerfile_final_stage_user(dockerfile_content)
            if dockerfile_err:
                hardening_gaps.append(dockerfile_err)
        checks.append(
            SecurityBaselineCheck(
                name="Docker hardening (read_only, non-root, loopback)",
                ok=len(hardening_gaps) == 0,
                detail=(
                    "read_only, no-new-privileges, 127.0.0.1 bind, /tmp tmpfs, non-root USER"
                    if not hardening_gaps
                    else "; ".join(hardening_gaps)
                ),
            )
        )
        for gap in hardening_gaps:
            issues.append(f"Docker hardening: {gap}")

    unsafe_yaml_hits: list[str] = []
    legacy_genai_hits: list[str] = []
    for file_path in normalized_tracked:
        if not _is_runtime_python_source(file_path):
            continue
        content = _read_optional_utf8(repo_root / file_path)
        if not content:
            continue
        for line_no, text in enumerate(content.splitlines(), start=1):
            stripped = text.lstrip()
            if stripped.startswith("#"):
                continue
            if UNSAFE_YAML_LOAD_RE.search(text) and not re.search(
                r"\bLoader\s*=\s*(?:yaml\.)?\w*SafeLoader\b",
                text,
            ):
                loc = f"{file_path}:{line_no}"
                unsafe_yaml_hits.append(loc)
                issues.append(f"{loc}: unsafe yaml.load( without SafeLoader (use yaml.safe_load)")
            if LEGACY_GENAI_RE.search(text):
                loc = f"{file_path}:{line_no}"
                legacy_genai_hits.append(loc)
                issues.append(
                    f"{loc}: legacy google.generativeai import (use `from google import genai`)"
                )

    checks.append(
        SecurityBaselineCheck(
            name="Safe YAML & modern google-genai SDK",
            ok=not unsafe_yaml_hits and not legacy_genai_hits,
            detail=(
                "0 unsafe yaml.load() / legacy google.generativeai imports"
                if not unsafe_yaml_hits and not legacy_genai_hits
                else ", ".join([*unsafe_yaml_hits, *legacy_genai_hits])
            ),
        )
    )

    gitignore_content = _read_optional_utf8(repo_root / ".gitignore")
    if gitignore_content:
        required_ignores = (
            ".ai-workflow/tasks/*",
            ".ai-workflow/BOARD.md",
            ".ai-workflow/audit/runs/*",
            ".ai-workflow/AUDIT_BOARD.md",
        )
        missing_ignores = [entry for entry in required_ignores if entry not in gitignore_content]
        checks.append(
            SecurityBaselineCheck(
                name="Workflow & audit artifacts gitignored",
                ok=len(missing_ignores) == 0,
                detail=(
                    "tasks/*, BOARD.md, audit/runs/*, AUDIT_BOARD.md covered"
                    if not missing_ignores
                    else "missing: " + ", ".join(missing_ignores)
                ),
            )
        )
        for missing in missing_ignores:
            issues.append(f".gitignore: missing ignore rule for {missing}")

    return SecurityBaselineResult(ok=len(issues) == 0, checks=checks, issues=issues)


def _matches_audit_scope(file_path: str, scope: str) -> bool:
    norm = normalize_slashes(file_path)
    if not scope or scope in {"all", "full"}:
        return True
    if scope == "core":
        return norm.startswith(
            (
                "src/codesight/core/",
                "src/codesight/ast_engine/",
                "src/codesight/diff/",
                "src/codesight/config_reader/",
                "src/codesight/scoring/",
            )
        )
    if scope == "api":
        return norm.startswith(("src/codesight/api/", "src/codesight/cli/"))
    if scope == "worker":
        return norm.startswith(
            (
                "src/codesight/worker/",
                "src/codesight/db/",
                "src/codesight/vcs/",
                "alembic/",
            )
        )
    if scope == "rag":
        return norm.startswith(
            (
                "src/codesight/rag/",
                "src/codesight/ast_engine/",
                "src/codesight/agents/",
            )
        )
    if scope == "evals":
        return norm.startswith("evals/")
    if scope == "infra":
        return norm in {
            "docker-compose.yml",
            "Dockerfile",
            ".dockerignore",
            ".env.example",
            ".codesight.example.yaml",
            "pyproject.toml",
            "alembic.ini",
        } or norm.startswith(".github/")
    if scope == "tests":
        return norm.startswith("tests/")
    if scope == "docs":
        return norm.startswith("docs/") or norm in {"README.md", "AGENTS.md"}
    return True


def scan_repository_audit(
    *,
    repo_root: Path,
    tracked_files: list[str],
    scope: str = "all",
) -> AuditScanResult:
    raw_scope = (scope or "all").strip().lower()
    normalized_scope = raw_scope if raw_scope in AUDIT_SCOPES else "all"
    all_tracked = [normalize_slashes(f) for f in tracked_files]
    scoped_files = [f for f in all_tracked if _matches_audit_scope(f, normalized_scope)]

    src_total = 0
    src_core_api_db_cli = 0
    src_ast_diff_rag = 0
    src_agents_scoring_vcs_worker = 0
    alembic_migrations = 0
    unit_tests = 0
    integration_tests = 0
    evals_count = 0
    infra_ci = 0
    docs_count = 0

    for file_path in scoped_files:
        if file_path.startswith("src/codesight/") and file_path.endswith(".py"):
            src_total += 1
            if file_path.startswith(
                (
                    "src/codesight/api/",
                    "src/codesight/cli/",
                    "src/codesight/config_reader/",
                    "src/codesight/core/",
                    "src/codesight/db/",
                )
            ):
                src_core_api_db_cli += 1
            elif file_path.startswith(
                (
                    "src/codesight/ast_engine/",
                    "src/codesight/diff/",
                    "src/codesight/rag/",
                )
            ):
                src_ast_diff_rag += 1
            elif file_path.startswith(
                (
                    "src/codesight/agents/",
                    "src/codesight/scoring/",
                    "src/codesight/vcs/",
                    "src/codesight/worker/",
                )
            ):
                src_agents_scoring_vcs_worker += 1
        elif (
            file_path.startswith("alembic/versions/")
            and file_path.endswith(".py")
            and not file_path.endswith("__init__.py")
        ):
            alembic_migrations += 1
        elif file_path.startswith("tests/unit/") and file_path.endswith(".py"):
            unit_tests += 1
        elif file_path.startswith("tests/integration/") and file_path.endswith(".py"):
            integration_tests += 1
        elif file_path.startswith("evals/"):
            evals_count += 1
        elif file_path in {
            "docker-compose.yml",
            "Dockerfile",
            ".dockerignore",
            ".env.example",
            ".codesight.example.yaml",
            "pyproject.toml",
            "alembic.ini",
        } or file_path.startswith(".github/"):
            infra_ci += 1
        elif file_path.startswith("docs/") or file_path in {"README.md", "AGENTS.md"}:
            docs_count += 1

    inventory = AuditInventory(
        total_files=len(scoped_files),
        src_total=src_total,
        src_core_api_db_cli=src_core_api_db_cli,
        src_ast_diff_rag=src_ast_diff_rag,
        src_agents_scoring_vcs_worker=src_agents_scoring_vcs_worker,
        alembic_migrations=alembic_migrations,
        unit_tests=unit_tests,
        integration_tests=integration_tests,
        evals=evals_count,
        infra_ci=infra_ci,
        docs=docs_count,
        has_graph_report=(repo_root / "graphify-out" / "GRAPH_REPORT.md").is_file(),
    )

    security_baselines = check_security_baselines(repo_root, all_tracked)

    scannable_live_files: list[str] = []
    added_lines_by_file: dict[str, list[tuple[int, str]]] = {}

    todo_samples: list[str] = []
    todo_count = 0
    silent_except_samples: list[str] = []
    silent_except_count = 0
    type_ignore_samples: list[str] = []
    type_ignore_count = 0
    noqa_samples: list[str] = []
    noqa_count = 0

    for file_path in scoped_files:
        if file_path.startswith((".ai-workflow/", ".agents/", "graphify-out/")):
            continue
        scannable_live_files.append(file_path)

        suffix = Path(file_path).suffix.lower()
        base = Path(file_path).name.lower()
        if (
            suffix not in TEXT_SCAN_EXT
            and suffix not in ADVISORY_EXT
            and not base.startswith(".env")
        ):
            continue
        abs_path = repo_root / file_path
        if not abs_path.is_file():
            continue
        try:
            lines = abs_path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue

        if (suffix in TEXT_SCAN_EXT or base.startswith(".env")) and not _is_synthetic_eval_fixture(
            file_path
        ):
            added_lines_by_file[file_path] = [(idx + 1, ln) for idx, ln in enumerate(lines)]

        if suffix not in ADVISORY_EXT:
            continue

        is_runtime_py = _is_runtime_python_source(file_path)
        for idx, text in enumerate(lines):
            line_no = idx + 1
            loc = f"{file_path}:{line_no}"
            if TODO_FIXME_RE.search(text):
                todo_count += 1
                if len(todo_samples) < 5:
                    todo_samples.append(loc)

            if is_runtime_py:
                if "# type: ignore" in text:
                    type_ignore_count += 1
                    if len(type_ignore_samples) < 5:
                        type_ignore_samples.append(loc)
                if "# noqa" in text:
                    noqa_count += 1
                    if len(noqa_samples) < 5:
                        noqa_samples.append(loc)
                if SILENT_EXCEPT_RE.match(text):
                    next_non_empty = ""
                    for lookahead in lines[idx + 1 : idx + 5]:
                        stripped_la = lookahead.strip()
                        if stripped_la and not stripped_la.startswith("#"):
                            next_non_empty = stripped_la
                            break
                    if SILENT_EXCEPT_BODY_RE.match(next_non_empty):
                        silent_except_count += 1
                        if len(silent_except_samples) < 5:
                            silent_except_samples.append(loc)

    hygiene = scan_cleanliness(
        live_files=scannable_live_files,
        added_lines_by_file=added_lines_by_file,
    )
    advisories = AuditAdvisorySummary(
        todo_fixme=AdvisoryBucket(count=todo_count, samples=todo_samples),
        silent_except=AdvisoryBucket(count=silent_except_count, samples=silent_except_samples),
        type_ignore=AdvisoryBucket(count=type_ignore_count, samples=type_ignore_samples),
        noqa=AdvisoryBucket(count=noqa_count, samples=noqa_samples),
    )

    return AuditScanResult(
        scope=normalized_scope,
        inventory=inventory,
        security_baselines=security_baselines,
        hygiene=hygiene,
        advisories=advisories,
        ok=security_baselines.ok and hygiene.ok,
    )


def scan_cleanliness(
    *,
    live_files: list[str],
    added_lines_by_file: dict[str, list[tuple[int, str]]],
) -> CleanlinessResult:
    issues: list[str] = []

    for raw_file in live_files:
        file_path = normalize_slashes(raw_file)
        base = file_path.rsplit("/", 1)[-1]
        lower_base = base.lower()
        if (lower_base == ".env" or lower_base.startswith(".env.")) and not _is_example_env_file(
            lower_base
        ):
            issues.append(f"{file_path}: real .env* file must never be tracked or left unignored")
        if lower_base.endswith((".pem", ".key")):
            issues.append(f"{file_path}: credential/private-key file (*.pem/*.key) in working tree")
        if lower_base.endswith(".log"):
            issues.append(f"{file_path}: unexpected *.log artifact in working tree")
        if lower_base == ".coverage" or lower_base.startswith(".coverage."):
            issues.append(f"{file_path}: coverage artifact exposed in working tree")

    for raw_file, lines in added_lines_by_file.items():
        file_path = normalize_slashes(raw_file)
        base = file_path.rsplit("/", 1)[-1]
        is_test = _is_test_file(file_path)
        is_runtime_py = _is_runtime_python_source(file_path)
        is_example = _is_example_env_file(base)

        for line_no, text in lines:
            stripped = text.lstrip()
            is_comment = stripped.startswith("#")

            if not is_comment and not is_test:
                dbg_match = DEBUGGER_RE.search(text)
                if dbg_match:
                    issues.append(
                        f"{file_path}:{line_no}: leftover debugger statement ({dbg_match.group(0)})"
                    )

            if not is_comment and is_runtime_py and BARE_PRINT_RE.search(text):
                issues.append(
                    f"{file_path}:{line_no}: added bare print( in runtime source "
                    "(use structlog or Rich console.print)"
                )

            if not is_comment and is_test and UNCONDITIONAL_SKIP_RE.search(text):
                issues.append(
                    f"{file_path}:{line_no}: unconditional @pytest.mark.skip in test file "
                    "(use @pytest.mark.skipif with explicit credential/env guard)"
                )

            if not is_test and not is_example:
                for secret_name, secret_re in SECRET_PATTERNS:
                    if secret_re.search(text):
                        issues.append(
                            f"{file_path}:{line_no}: potential secret detected ({secret_name})"
                        )

    return CleanlinessResult(ok=len(issues) == 0, issues=issues)


def parse_unified_zero_added_lines(diff_text: str) -> dict[str, list[tuple[int, str]]]:
    added: dict[str, list[tuple[int, str]]] = {}
    current_file: str | None = None
    current_new_line = 0

    for line in (diff_text or "").splitlines():
        if line.startswith("+++ b/"):
            current_file = normalize_slashes(unquote_git_path(line[6:]))
            continue
        if line.startswith("+++ /dev/null"):
            current_file = None
            continue
        hunk_match = HUNK_HEADER_RE.match(line)
        if hunk_match:
            current_new_line = int(hunk_match.group(1))
            continue
        if not current_file or _is_ignored_workflow_path(current_file):
            continue
        if line.startswith("+") and not line.startswith("+++"):
            added.setdefault(current_file, []).append((current_new_line, line[1:]))
            current_new_line += 1

    return added


def parse_state_markdown(markdown: str | None) -> ParsedState:
    if not markdown:
        return ParsedState(
            status=None,
            step=None,
            branch=None,
            objective=None,
            strikes=0,
            next_gate=None,
        )

    def _extract(label: str) -> str | None:
        pattern = re.compile(
            rf"^\s*[-*]\s*\*\*{re.escape(label)}\*\*:\s*(.+)$",
            re.IGNORECASE | re.MULTILINE,
        )
        match = pattern.search(markdown)
        if not match:
            return None
        return match.group(1).strip().strip("`")

    raw_status = _extract("Status")
    canonical_status: str | None = None
    if raw_status:
        for candidate in CANONICAL_STATUSES:
            if candidate.lower() == raw_status.lower():
                canonical_status = candidate
                break

    raw_strikes = _extract("Strikes")
    strikes = int(raw_strikes) if raw_strikes and raw_strikes.isdigit() else 0

    return ParsedState(
        status=canonical_status,
        step=_extract("Step"),
        branch=_extract("Branch"),
        objective=_extract("Objective"),
        strikes=strikes,
        next_gate=_extract("Next Gate"),
    )


def infer_ticket_state(
    *,
    ticket_id: str,
    files: list[str],
    state_content: str | None,
    final_review_content: str = "",
    review_content: str = "",
    plan_content: str = "",
    precommit_content: str = "",
    merged_tickets: set[str] | None = None,
    active_branch_tickets: set[str] | None = None,
    current_branch: str = "",
) -> TicketBoardRow:
    file_set = set(files)
    parsed = parse_state_markdown(state_content)
    upper_id = ticket_id.upper()
    merged = merged_tickets or set()

    title = parsed.objective or ""
    if not title and plan_content:
        heading = re.search(
            r"^#\s+(?:Implementation Plan:\s*)?[A-Z]+-\d+\s*[\u2014\u2013:-]\s*(.+)$",
            plan_content,
            re.MULTILINE,
        )
        if heading:
            title = heading.group(1).strip()

    branch_from_plan = parsed.branch or ""
    if not branch_from_plan and plan_content:
        branch_match = re.search(
            r"^\s*[-*]\s*\*\*Branch\*\*:\s*`([^`]+)`",
            plan_content,
            re.MULTILINE,
        )
        if branch_match:
            branch_from_plan = branch_match.group(1).strip()

    if upper_id in merged:
        return TicketBoardRow(
            ticket_id=upper_id,
            status="Done",
            step="07-close-jira (merged)",
            branch=branch_from_plan or "main",
            objective=title or "Merged to main",
            strikes=parsed.strikes,
            next_gate="None (merged)",
        )

    if parsed.status:
        inferred_branch = branch_from_plan or (
            current_branch if upper_id.lower() in current_branch.lower() else "-"
        )
        return TicketBoardRow(
            ticket_id=upper_id,
            status=parsed.status,
            step=parsed.step or "unknown",
            branch=inferred_branch,
            objective=title or "-",
            strikes=parsed.strikes,
            next_gate=parsed.next_gate or "-",
        )

    if (
        active_branch_tickets is not None
        and upper_id not in active_branch_tickets
        and upper_id.lower() not in current_branch.lower()
        and "review-01.md" in file_set
    ):
        return TicketBoardRow(
            ticket_id=upper_id,
            status="Done",
            step="07-close-jira (archived)",
            branch=branch_from_plan or "main",
            objective=title or "Completed (legacy)",
            strikes=0,
            next_gate="None (archived)",
        )

    if "precommit.md" in file_set:
        if "Jira Closure Record" in precommit_content:
            return TicketBoardRow(
                ticket_id=upper_id,
                status="Done",
                step="07-close-jira",
                branch=branch_from_plan or "-",
                objective=title or "Closed on Jira (41 Done)",
                strikes=0,
                next_gate="None (Jira Done 41)",
            )
        return TicketBoardRow(
            ticket_id=upper_id,
            status="Ready for Review",
            step="06-precommit -> 07-close-jira",
            branch=branch_from_plan or "-",
            objective=title or "Ready to commit",
            strikes=0,
            next_gate=f"Human git commit & /ai-workflow close {upper_id}",
        )

    if "final-review.md" in file_set:
        changes_requested = "CHANGES REQUESTED" in final_review_content
        return TicketBoardRow(
            ticket_id=upper_id,
            status="Working" if changes_requested else "Ready for Review",
            step="04-fix (re-opened)" if changes_requested else "05-final-review -> 06-precommit",
            branch=branch_from_plan or "-",
            objective=title or "-",
            strikes=1 if changes_requested else 0,
            next_gate="Run 04-fix.md" if changes_requested else "Run 06-precommit.md",
        )

    if "fix-report.md" in file_set:
        return TicketBoardRow(
            ticket_id=upper_id,
            status="Ready for Review",
            step="04-fix -> 05-final-review",
            branch=branch_from_plan or "-",
            objective=title or "-",
            strikes=0,
            next_gate="Run 05-final-review.md",
        )

    if "review-01.md" in file_set:
        approved = bool(re.search(r"\bAPPROVED\b", review_content)) and (
            "CHANGES REQUESTED" not in review_content
        )
        return TicketBoardRow(
            ticket_id=upper_id,
            status="Ready for Review" if approved else "Working",
            step="03-review -> 05-final-review" if approved else "03-review -> 04-fix",
            branch=branch_from_plan or "-",
            objective=title or "-",
            strikes=0,
            next_gate="Run 05-final-review.md" if approved else "Run 04-fix.md",
        )

    if "implementation-report.md" in file_set:
        return TicketBoardRow(
            ticket_id=upper_id,
            status="Ready for Review",
            step="02-implement -> 03-review",
            branch=branch_from_plan or "-",
            objective=title or "-",
            strikes=0,
            next_gate="Run 03-review.md (New Chat + Cross-Model)",
        )

    if "plan.md" in file_set:
        return TicketBoardRow(
            ticket_id=upper_id,
            status="Working",
            step="01-plan -> 02-implement",
            branch=branch_from_plan or "-",
            objective=title or "-",
            strikes=0,
            next_gate="Gate 1: Approve plan & run 02-implement.md",
        )

    return TicketBoardRow(
        ticket_id=upper_id,
        status="Todo",
        step="01-plan",
        branch="-",
        objective=title or "Initialized",
        strikes=0,
        next_gate="Run 01-plan.md",
    )


def _ticket_sort_key(row: TicketBoardRow) -> tuple[int, int]:
    priority = STATUS_PRIORITY.get(row.status, 99)
    num_match = re.search(r"(\d+)$", row.ticket_id)
    number = int(num_match.group(1)) if num_match else 0
    return (priority, -number)


def _escape_cell(text: str) -> str:
    return (text or "-").replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def render_board_markdown(board: BoardSnapshot) -> str:
    lines: list[str] = [
        "# CodeSight-AI — AI Workflow Board",
        "",
        "> Auto-synced by `python .ai-workflow/scripts/verify.py board`. "
        "Statuses: `Todo` | `Working` | `Blocked` | `Ready for Review` | `Done`.",
        f"> Current Git branch: `{board.current_branch or 'unknown'}` · "
        f"Active tickets: **{len(board.active)}** · Completed archive: **{len(board.done)}**",
        "",
        "## 1. Active Queue (`Blocked` / `Ready for Review` / `Working` / `Todo`)",
        "",
    ]

    if not board.active:
        lines.extend(["_No active tickets in flight. Start one with `/ai-workflow CA-XX`._", ""])
    else:
        lines.extend(
            [
                "| Ticket | Status | Step | Branch | Strikes | Objective | Next Gate |",
                "| :--- | :--- | :--- | :--- | ---: | :--- | :--- |",
            ]
        )
        for row in board.active:
            lines.append(
                f"| **{_escape_cell(row.ticket_id)}** | `{_escape_cell(row.status)}` | "
                f"{_escape_cell(row.step)} | `{_escape_cell(row.branch)}` | {row.strikes} | "
                f"{_escape_cell(row.objective)} | {_escape_cell(row.next_gate)} |"
            )
        lines.append("")

    lines.extend([f"## 2. Completed Tickets (`Done` — {len(board.done)} total)", ""])
    if not board.done:
        lines.extend(["_None yet._", ""])
    else:
        recent_done = board.done[:15]
        lines.extend(["| Ticket | Step | Objective |", "| :--- | :--- | :--- |"])
        for row in recent_done:
            lines.append(
                f"| {_escape_cell(row.ticket_id)} | {_escape_cell(row.step)} | "
                f"{_escape_cell(row.objective)} |"
            )
        if len(board.done) > len(recent_done):
            older = len(board.done) - len(recent_done)
            lines.extend(["", f"_Plus {older} older completed tickets in `.ai-workflow/tasks/`._"])
        lines.append("")

    return "\n".join(lines)


def _read_optional_utf8(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def build_board_from_disk(
    *,
    repo_root: Path,
    merged_tickets: set[str],
    active_branch_tickets: set[str] | None = None,
    current_branch: str = "",
    write_to_disk: bool = True,
) -> BoardSnapshot:
    tasks_root = repo_root / ".ai-workflow" / "tasks"
    rows: list[TicketBoardRow] = []

    if tasks_root.is_dir():
        for entry in tasks_root.iterdir():
            if not entry.is_dir() or not re.match(r"^CA-\d+$", entry.name, re.IGNORECASE):
                continue
            files = [child.name for child in entry.iterdir() if child.is_file()]
            state_raw = _read_optional_utf8(entry / "state.md")
            rows.append(
                infer_ticket_state(
                    ticket_id=entry.name.upper(),
                    files=files,
                    state_content=state_raw or None,
                    final_review_content=_read_optional_utf8(entry / "final-review.md"),
                    review_content=_read_optional_utf8(entry / "review-01.md"),
                    plan_content=_read_optional_utf8(entry / "plan.md"),
                    precommit_content=_read_optional_utf8(entry / "precommit.md"),
                    merged_tickets=merged_tickets,
                    active_branch_tickets=active_branch_tickets,
                    current_branch=current_branch,
                )
            )

    rows.sort(key=_ticket_sort_key)
    snapshot = BoardSnapshot(
        active=[r for r in rows if r.status != "Done"],
        done=[r for r in rows if r.status == "Done"],
        current_branch=current_branch,
    )

    if write_to_disk:
        board_path = repo_root / ".ai-workflow" / "BOARD.md"
        board_path.parent.mkdir(parents=True, exist_ok=True)
        board_path.write_text(render_board_markdown(snapshot), encoding="utf-8")

    return snapshot


def parse_audit_state_markdown(markdown: str | None) -> ParsedAuditState:
    if not markdown:
        return ParsedAuditState(
            status=None,
            step=None,
            branch=None,
            scope=None,
            jira=None,
            waves=None,
            active_wave=None,
            findings=None,
            strikes=0,
            open_findings=None,
            next_gate=None,
        )

    def _extract(label: str) -> str | None:
        pattern = re.compile(
            rf"^\s*[-*]\s*\*\*{re.escape(label)}\*\*:\s*(.+)$",
            re.IGNORECASE | re.MULTILINE,
        )
        match = pattern.search(markdown)
        if not match:
            return None
        return match.group(1).strip().strip("`")

    raw_status = _extract("Status")
    canonical_status: str | None = None
    if raw_status:
        for candidate in CANONICAL_STATUSES:
            if candidate.lower() == raw_status.lower():
                canonical_status = candidate
                break

    raw_strikes = _extract("Strikes")
    strikes = int(raw_strikes) if raw_strikes and raw_strikes.isdigit() else 0

    return ParsedAuditState(
        status=canonical_status,
        step=_extract("Step"),
        branch=_extract("Branch"),
        scope=_extract("Scope"),
        jira=_extract("Jira"),
        waves=_extract("Waves"),
        active_wave=_extract("Active Wave"),
        findings=_extract("Findings"),
        strikes=strikes,
        open_findings=_extract("Open Findings"),
        next_gate=_extract("Next Gate"),
    )


def infer_audit_state(
    *,
    audit_id: str,
    files: list[str],
    state_content: str | None,
    final_audit_content: str = "",
    audit_report_content: str = "",
    fix_plan_content: str = "",
    deliver_content: str = "",
    current_branch: str = "",
) -> AuditBoardRow:
    file_set = set(files)
    parsed = parse_audit_state_markdown(state_content)
    upper_id = audit_id.upper()

    scope = parsed.scope or ""
    if not scope and audit_report_content:
        scope_match = re.search(
            r"^\s*[-*]\s*\*\*Scope\*\*:\s*`?([^`\r\n·]+)`?",
            audit_report_content,
            re.IGNORECASE | re.MULTILINE,
        )
        if scope_match:
            scope = scope_match.group(1).strip()

    findings = parsed.findings or ""
    if not findings and audit_report_content:
        findings_match = re.search(
            r"Total:\s*\d+[^)\r\n]*\)?",
            audit_report_content,
            re.IGNORECASE,
        )
        if findings_match:
            findings = findings_match.group(0).replace("`", "").strip()

    branch_from_plan = parsed.branch or ""
    if not branch_from_plan and fix_plan_content:
        branch_match = re.search(
            r"^\s*[-*]\s*\*\*Branch\*\*:\s*`([^`]+)`",
            fix_plan_content,
            re.MULTILINE,
        )
        if branch_match:
            branch_from_plan = branch_match.group(1).strip()

    if parsed.status:
        inferred_branch = branch_from_plan or (
            current_branch if upper_id.lower() in current_branch.lower() else "-"
        )
        return AuditBoardRow(
            audit_id=upper_id,
            status=parsed.status,
            step=parsed.step or "unknown",
            scope=scope or "full",
            waves=parsed.waves or "-",
            branch=inferred_branch,
            strikes=parsed.strikes,
            findings=findings or "-",
            next_gate=parsed.next_gate or "-",
        )

    if "deliver.md" in file_set:
        has_pending_waves = bool(
            re.search(r"\|\s*Wave\s+\d+\s*\|\s*`?PENDING`?", fix_plan_content, re.IGNORECASE)
        )
        delivered = bool(re.search(r"DELIVERED|SAFE TO COMMIT", deliver_content, re.IGNORECASE))
        return AuditBoardRow(
            audit_id=upper_id,
            status="Done" if (delivered and not has_pending_waves) else "Working",
            step="06-deliver (wave complete)" if has_pending_waves else "06-deliver",
            scope=scope or "full",
            waves=parsed.waves or "-",
            branch=branch_from_plan or "-",
            strikes=0,
            findings=findings or "-",
            next_gate=(
                "Merge PR -> Run 03-triage-plan.md for next Wave"
                if has_pending_waves
                else "None (delivered)"
            ),
        )

    if "final-audit.md" in file_set:
        blocked = bool(re.search(r"BLOCKED", final_audit_content, re.IGNORECASE))
        changes_requested = bool(
            re.search(r"CHANGES REQUESTED", final_audit_content, re.IGNORECASE)
        )
        status_val = (
            "Blocked" if blocked else ("Working" if changes_requested else "Ready for Review")
        )
        return AuditBoardRow(
            audit_id=upper_id,
            status=status_val,
            step=(
                "05-verify (blocked)"
                if blocked
                else ("04-fix (re-opened)" if changes_requested else "05-verify -> 06-deliver")
            ),
            scope=scope or "full",
            waves=parsed.waves or "-",
            branch=branch_from_plan or "-",
            strikes=2 if blocked else (1 if changes_requested else 0),
            findings=findings or "-",
            next_gate=(
                "Human decision required"
                if blocked
                else ("Run 04-fix.md" if changes_requested else "Run 06-deliver.md")
            ),
        )

    if "fix-report.md" in file_set:
        return AuditBoardRow(
            audit_id=upper_id,
            status="Ready for Review",
            step="04-fix -> 05-verify",
            scope=scope or "full",
            waves=parsed.waves or "-",
            branch=branch_from_plan or "-",
            strikes=0,
            findings=findings or "-",
            next_gate="Run 05-verify.md (New Chat + Cross-Model)",
        )

    if "fix-plan.md" in file_set:
        return AuditBoardRow(
            audit_id=upper_id,
            status="Working",
            step="03-triage-plan -> 04-fix",
            scope=scope or "full",
            waves=parsed.waves or "-",
            branch=branch_from_plan or "-",
            strikes=0,
            findings=findings or "-",
            next_gate="Approve Wave & run 04-fix.md",
        )

    if "audit-report.md" in file_set:
        return AuditBoardRow(
            audit_id=upper_id,
            status="Ready for Review",
            step="02-audit -> 03-triage-plan",
            scope=scope or "full",
            waves="0/0",
            branch=branch_from_plan or "main (read-only)",
            strikes=0,
            findings=findings or "-",
            next_gate="Human triage & run 03-triage-plan.md",
        )

    if "scope.md" in file_set:
        return AuditBoardRow(
            audit_id=upper_id,
            status="Working",
            step="01-baseline -> 02-audit",
            scope=scope or "full",
            waves="0/0",
            branch="main (read-only)",
            strikes=0,
            findings="pending-audit",
            next_gate="Run 02-audit.md",
        )

    return AuditBoardRow(
        audit_id=upper_id,
        status="Todo",
        step="01-baseline",
        scope=scope or "full",
        waves="0/0",
        branch="main (read-only)",
        strikes=0,
        findings="pending-audit",
        next_gate="Run 01-baseline.md",
    )


def _audit_sort_key(row: AuditBoardRow) -> tuple[int, int]:
    priority = STATUS_PRIORITY.get(row.status, 99)
    num_match = re.search(r"(\d+)$", row.audit_id)
    number = int(num_match.group(1)) if num_match else 0
    return (priority, -number)


def render_audit_board_markdown(board: AuditBoardSnapshot) -> str:
    lines: list[str] = [
        "# CodeSight-AI — Full-Codebase Audit Board",
        "",
        "> Auto-synced by `python .ai-workflow/scripts/verify.py audit-board`. "
        "Statuses: `Todo` | `Working` | `Blocked` | `Ready for Review` | `Done`.",
        f"> Current Git branch: `{board.current_branch or 'unknown'}` · "
        f"Active runs: **{len(board.active)}** · Completed archive: **{len(board.done)}**",
        "",
        "## 1. Active Audit Runs (`Blocked` / `Ready for Review` / `Working` / `Todo`)",
        "",
    ]

    if not board.active:
        lines.extend(["_No active audit runs. Start one with `/ai-audit`._", ""])
    else:
        lines.extend(
            [
                "| Audit ID | Status | Step | Scope | Waves | Branch | Strikes | Findings | "
                "Next Gate |",
                "| :--- | :--- | :--- | :--- | :--- | :--- | ---: | :--- | :--- |",
            ]
        )
        for row in board.active:
            lines.append(
                f"| **{_escape_cell(row.audit_id)}** | `{_escape_cell(row.status)}` | "
                f"{_escape_cell(row.step)} | {_escape_cell(row.scope)} | "
                f"{_escape_cell(row.waves)} | `{_escape_cell(row.branch)}` | {row.strikes} | "
                f"{_escape_cell(row.findings)} | {_escape_cell(row.next_gate)} |"
            )
        lines.append("")

    lines.extend([f"## 2. Completed Audit Runs (`Done` — {len(board.done)} total)", ""])
    if not board.done:
        lines.extend(["_None yet._", ""])
    else:
        recent_done = board.done[:15]
        lines.extend(
            [
                "| Audit ID | Step | Scope | Findings |",
                "| :--- | :--- | :--- | :--- |",
            ]
        )
        for row in recent_done:
            lines.append(
                f"| {_escape_cell(row.audit_id)} | {_escape_cell(row.step)} | "
                f"{_escape_cell(row.scope)} | {_escape_cell(row.findings)} |"
            )
        if len(board.done) > len(recent_done):
            older = len(board.done) - len(recent_done)
            lines.extend(
                ["", f"_Plus {older} older completed audit runs in `.ai-workflow/audit/runs/`._"]
            )
        lines.append("")

    return "\n".join(lines)


def build_audit_board_from_disk(
    *,
    repo_root: Path,
    current_branch: str = "",
    write_to_disk: bool = True,
) -> AuditBoardSnapshot:
    runs_root = repo_root / ".ai-workflow" / "audit" / "runs"
    rows: list[AuditBoardRow] = []

    if runs_root.is_dir():
        for entry in runs_root.iterdir():
            if not entry.is_dir() or not re.match(r"^AUDIT-\d+$", entry.name, re.IGNORECASE):
                continue
            files = [child.name for child in entry.iterdir() if child.is_file()]
            state_raw = _read_optional_utf8(entry / "state.md")
            rows.append(
                infer_audit_state(
                    audit_id=entry.name.upper(),
                    files=files,
                    state_content=state_raw or None,
                    final_audit_content=_read_optional_utf8(entry / "final-audit.md"),
                    audit_report_content=_read_optional_utf8(entry / "audit-report.md"),
                    fix_plan_content=_read_optional_utf8(entry / "fix-plan.md"),
                    deliver_content=_read_optional_utf8(entry / "deliver.md"),
                    current_branch=current_branch,
                )
            )

    rows.sort(key=_audit_sort_key)
    snapshot = AuditBoardSnapshot(
        active=[r for r in rows if r.status != "Done"],
        done=[r for r in rows if r.status == "Done"],
        current_branch=current_branch,
    )

    if write_to_disk:
        board_path = repo_root / ".ai-workflow" / "AUDIT_BOARD.md"
        board_path.parent.mkdir(parents=True, exist_ok=True)
        board_path.write_text(render_audit_board_markdown(snapshot), encoding="utf-8")

    return snapshot


def _run_proc(cmd: list[str], cwd: Path) -> tuple[int, str, float]:
    started = time.perf_counter()
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    elapsed = time.perf_counter() - started
    parts = [p.rstrip("\r\n") for p in (proc.stdout, proc.stderr) if p and p.strip()]
    return proc.returncode, "\n".join(parts), elapsed


def _resolve_uv() -> str | None:
    found = shutil.which("uv")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv")
    return str(fallback) if fallback.exists() else None


def check_docker_coexistence(repo_root: Path) -> list[str]:
    if not shutil.which("docker"):
        return []
    rc, out, _ = _run_proc(["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"], repo_root)
    if rc != 0:
        return []
    issues: list[str] = []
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
                issues.append(
                    f"Docker port collision: '{name}' binds reserved port {host_port} ({owner})"
                )
    return issues


def collect_git_branch_state(repo_root: Path) -> tuple[set[str], set[str]]:
    merged: set[str] = set()
    active_branches: set[str] = set()

    rc_log, log_out, _ = _run_proc(["git", "log", "main", "--oneline"], repo_root)
    if rc_log == 0:
        for match in re.finditer(r"\b(CA-\d+)\b", log_out, re.IGNORECASE):
            merged.add(match.group(1).upper())

    rc_sha, main_sha_raw, _ = _run_proc(["git", "rev-parse", "main"], repo_root)
    main_sha = main_sha_raw.strip() if rc_sha == 0 else ""

    rc_all, all_refs, _ = _run_proc(
        ["git", "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads/"],
        repo_root,
    )
    rc_merged, merged_refs, _ = _run_proc(
        [
            "git",
            "for-each-ref",
            "--merged=main",
            "--format=%(refname:short) %(objectname)",
            "refs/heads/",
        ],
        repo_root,
    )

    merged_ref_names: set[str] = set()
    if rc_merged == 0:
        for line in merged_refs.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] != main_sha:
                merged_ref_names.add(parts[0])

    if rc_all == 0:
        for line in all_refs.splitlines():
            parts = line.strip().split()
            if not parts:
                continue
            ref_name = parts[0]
            ticket_match = re.search(r"\b(ca-\d+)\b", ref_name, re.IGNORECASE)
            if not ticket_match:
                continue
            ticket_id = ticket_match.group(1).upper()
            if ref_name in merged_ref_names:
                merged.add(ticket_id)
            else:
                active_branches.add(ticket_id)

    return merged, active_branches


def collect_working_tree_context(repo_root: Path, ticket: str | None = None) -> WorkingTreeContext:
    _, branch_out, _ = _run_proc(["git", "branch", "--show-current"], repo_root)
    branch = branch_out.strip()
    branch_ok, branch_reason = validate_branch_name(branch, ticket=ticket)

    rc_mb, mb_out, _ = _run_proc(["git", "merge-base", "main", "HEAD"], repo_root)
    base_sha = mb_out.strip() if rc_mb == 0 and mb_out.strip() else "HEAD"

    _, status_out, _ = _run_proc(["git", "status", "--porcelain=v1", "-uall"], repo_root)
    parsed_status = parse_git_status_porcelain(status_out)

    modified_files: list[str] = list(parsed_status.modified)
    deleted_files: list[str] = list(parsed_status.deleted)
    if base_sha != "HEAD":
        rc_branch_diff, branch_diff_out, _ = _run_proc(
            ["git", "diff", "--name-status", base_sha],
            repo_root,
        )
        if rc_branch_diff == 0:
            diff_modified, diff_deleted = parse_git_name_status(branch_diff_out)
            modified_seen = set(modified_files)
            deleted_seen = set(deleted_files)
            for file_path in diff_deleted:
                if file_path in modified_seen:
                    modified_seen.remove(file_path)
                    modified_files = [f for f in modified_files if f != file_path]
                if file_path not in deleted_seen:
                    deleted_seen.add(file_path)
                    deleted_files.append(file_path)
            for file_path in diff_modified:
                if file_path not in modified_seen:
                    modified_seen.add(file_path)
                    modified_files.append(file_path)

    combined_status = ParsedGitStatus(
        modified=modified_files,
        deleted=deleted_files,
        untracked=parsed_status.untracked,
        live_files=[*modified_files, *parsed_status.untracked],
    )
    scopes = classify_scopes(combined_status.live_files, combined_status.deleted)

    rc_check, diff_check_out, _ = _run_proc(["git", "diff", base_sha, "--check"], repo_root)
    whitespace_issues = (
        [] if rc_check == 0 else [ln for ln in diff_check_out.splitlines() if ln.strip()][:10]
    )

    _, unified_out, _ = _run_proc(
        ["git", "diff", base_sha, "--unified=0", "--no-color"],
        repo_root,
    )
    added_lines = parse_unified_zero_added_lines(unified_out)

    for untracked_file in combined_status.untracked:
        suffix = Path(untracked_file).suffix.lower()
        base = Path(untracked_file).name.lower()
        if suffix not in TEXT_SCAN_EXT and not base.startswith(".env"):
            continue
        try:
            content = (repo_root / untracked_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        added_lines[untracked_file] = [(idx + 1, ln) for idx, ln in enumerate(content.splitlines())]

    cleanliness = scan_cleanliness(
        live_files=combined_status.live_files,
        added_lines_by_file=added_lines,
    )
    docker_issues = check_docker_coexistence(repo_root)

    rc_ig_tasks, _, _ = _run_proc(
        ["git", "check-ignore", "-q", "--no-index", ".ai-workflow/tasks/CA-0/state.md"],
        repo_root,
    )
    rc_ig_board, _, _ = _run_proc(
        ["git", "check-ignore", "-q", "--no-index", ".ai-workflow/BOARD.md"],
        repo_root,
    )
    workflow_ignored = rc_ig_tasks == 0 and rc_ig_board == 0

    rc_ig_runs, _, _ = _run_proc(
        ["git", "check-ignore", "-q", "--no-index", ".ai-workflow/audit/runs/AUDIT-999/state.md"],
        repo_root,
    )
    rc_ig_audit_board, _, _ = _run_proc(
        ["git", "check-ignore", "-q", "--no-index", ".ai-workflow/AUDIT_BOARD.md"],
        repo_root,
    )
    audit_runs_ignored = rc_ig_runs == 0 and rc_ig_audit_board == 0

    return WorkingTreeContext(
        branch=branch,
        branch_ok=branch_ok,
        branch_reason=branch_reason,
        parsed_status=combined_status,
        scopes=scopes,
        whitespace_issues=whitespace_issues,
        docker_issues=docker_issues,
        cleanliness=cleanliness,
        workflow_ignored=workflow_ignored,
        audit_runs_ignored=audit_runs_ignored,
    )


def print_diff_report(ctx: WorkingTreeContext) -> None:
    active_scopes = (
        ", ".join(
            label
            for flag, label in (
                (ctx.scopes.touches_api_worker_db, "api_worker_db"),
                (ctx.scopes.touches_alembic, "alembic"),
                (ctx.scopes.touches_ast_rag, "ast_rag"),
                (ctx.scopes.touches_diff_agents, "diff_agents"),
                (ctx.scopes.touches_scoring_radar_evals, "scoring_radar_evals"),
                (ctx.scopes.touches_docs, "docs"),
            )
            if flag
        )
        or "none (clean working tree)"
    )

    branch_label = "VALID" if ctx.branch_ok else f"INVALID ({ctx.branch_reason})"
    ig_label = "YES" if ctx.workflow_ignored else "NO (WARNING!)"
    audit_ig_label = "YES" if ctx.audit_runs_ignored else "NO (WARNING!)"
    docker_label = "PASS" if not ctx.docker_issues else f"FAIL ({len(ctx.docker_issues)} collision)"

    print("## AI-Workflow Working-Tree Scope & Hygiene")
    print(f"- **Branch**: `{ctx.branch or 'DETACHED'}` — {branch_label}")
    print(
        f"- **tasks/* & BOARD.md gitignored**: {ig_label} · "
        f"**audit/runs/* & AUDIT_BOARD.md gitignored**: {audit_ig_label}"
    )
    print(f"- **Docker Port Coexistence**: `{docker_label}`")
    print(f"- **Touched Scopes**: `{active_scopes}`")
    print(
        f"- **Files**: {len(ctx.parsed_status.modified)} modified/added · "
        f"{len(ctx.parsed_status.deleted)} deleted · "
        f"**{len(ctx.parsed_status.untracked)} untracked (`??`)**"
    )

    if ctx.parsed_status.modified:
        formatted = ", ".join(f"`{f}`" for f in ctx.parsed_status.modified)
        print(f"  - Tracked changed: {formatted}")
    if ctx.parsed_status.deleted:
        formatted = ", ".join(f"`{f}`" for f in ctx.parsed_status.deleted)
        print(f"  - Deleted: {formatted}")
    if ctx.parsed_status.untracked:
        formatted = ", ".join(f"`{f}`" for f in ctx.parsed_status.untracked)
        print(f"  - Untracked (`??`): {formatted}")

    all_issues = [
        *(f"git diff --check: {w}" for w in ctx.whitespace_issues),
        *ctx.docker_issues,
        *ctx.cleanliness.issues,
    ]
    if not all_issues:
        print("- **Static Hygiene & Secret Scan**: `PASS` (0 issues)")
    else:
        print(f"- **Static Hygiene & Secret Scan**: `FAIL` ({len(all_issues)} issue(s))")
        for issue in all_issues:
            print(f"  - {issue}")


def print_audit_scan_report(res: AuditScanResult) -> None:
    inv = res.inventory
    print(f"## AI-Audit Repository Scan (Scope: `{res.scope}`)\n")
    print("### 1. Codebase Inventory")
    print("| Area | Count | Area | Count |")
    print("| :--- | ---: | :--- | ---: |")
    print(f"| Tracked files (in scope) | {inv.total_files} | Evals (`evals/`) | {inv.evals} |")
    print(
        f"| Runtime Python (`src/codesight/`) | {inv.src_total} | "
        f"Infra & CI (`docker/env/gh`) | {inv.infra_ci} |"
    )
    print(
        f"| ↳ `api/cli/config/core/db` | {inv.src_core_api_db_cli} | "
        f"Docs (`docs/`, README, AGENTS) | {inv.docs} |"
    )
    print(
        f"| ↳ `ast_engine/diff/rag` | {inv.src_ast_diff_rag} | "
        f"Alembic (`alembic/versions/`) | {inv.alembic_migrations} |"
    )
    print(
        f"| ↳ `agents/scoring/vcs/worker` | {inv.src_agents_scoring_vcs_worker} | "
        f"Graph report (`graphify-out/`) | {'YES' if inv.has_graph_report else 'NO'} |"
    )
    print(
        f"| Unit tests (`tests/unit/`) | {inv.unit_tests} | "
        f"Integration tests (`tests/integration/`) | {inv.integration_tests} |"
    )

    sec = res.security_baselines
    print(f"\n### 2. Security Baselines: `{'PASS' if sec.ok else 'FAIL'}`")
    print("| Baseline Check | Status | Detail |")
    print("| :--- | :--- | :--- |")
    for check in sec.checks:
        print(
            f"| {_escape_cell(check.name)} | **{'PASS' if check.ok else 'FAIL'}** | "
            f"{_escape_cell(check.detail)} |"
        )

    hyg = res.hygiene
    hyg_label = "PASS" if hyg.ok else "FAIL"
    print(f"\n### 3. Static Hygiene Scan: `{hyg_label}` ({len(hyg.issues)} issue(s))")
    for issue in hyg.issues[:25]:
        print(f"- {issue}")
    if len(hyg.issues) > 25:
        print(f"- ... ({len(hyg.issues) - 25} more hygiene issue(s) omitted)")

    print("\n### 4. Advisory Smell Signals (Non-blocking — triage in Step 2)")
    print("| Signal | Count | Sample Locations (<= 5) |")
    print("| :--- | ---: | :--- |")
    for label, bucket in (
        ("`TODO`/`FIXME`/`HACK`/`XXX`", res.advisories.todo_fixme),
        ("Silent `except` (`pass`/`...`/`return None`)", res.advisories.silent_except),
        ("`# type: ignore` (runtime)", res.advisories.type_ignore),
        ("`# noqa` (runtime)", res.advisories.noqa),
    ):
        sample_text = ", ".join(f"`{s}`" for s in bucket.samples) if bucket.samples else "-"
        print(f"| {label} | {bucket.count} | {sample_text} |")


def _tail_lines(text: str, count: int = 35) -> str:
    non_empty = [ln for ln in (text or "").splitlines() if ln.strip()]
    if len(non_empty) <= count:
        return "\n".join(non_empty)
    omitted = len(non_empty) - count
    return f"... ({omitted} earlier lines omitted)\n" + "\n".join(non_empty[-count:])


def summarize_pytest_output(output: str) -> str:
    lines = [ln.strip() for ln in (output or "").splitlines() if ln.strip()]
    if not lines:
        return "ok"
    summary_line = ""
    cov_pct = ""
    for ln in reversed(lines):
        if not summary_line and re.search(r"\b\d+\s+(?:passed|failed|error|errors)\b", ln):
            summary_line = ln.strip("= ").strip()
        if not cov_pct:
            total_match = re.match(r"^TOTAL\s+\d+\s+\d+(?:\s+\d+\s+\d+)?\s+(\d+(?:\.\d+)?%)$", ln)
            if total_match:
                cov_pct = total_match.group(1)
        if summary_line and cov_pct:
            break
    if summary_line and cov_pct:
        return f"{summary_line} · cov {cov_pct}"
    return summary_line or lines[-1]


def build_pytest_gate_commands(
    uv_bin: str,
    *,
    skip_integration: bool,
    integration_targets: list[str] | None,
    cov_json_path: Path | None = None,
) -> tuple[list[str], list[str] | None]:
    """Build Gate 4 (`not live` / `not integration`) and Gate 5 (`integration and not live`) cmds."""
    gate4_marker = (
        "not integration and not live"
        if (skip_integration or integration_targets is not None)
        else "not live"
    )
    gate4_cmd = [uv_bin, "run", "pytest", "-m", gate4_marker, "--cov=src", "--cov-fail-under=80"]
    if cov_json_path is not None:
        gate4_cmd.append(f"--cov-report=json:{cov_json_path}")
    if integration_targets is None:
        return gate4_cmd, None
    targets = (
        []
        if (len(integration_targets) == 0 or integration_targets == ["all"])
        else list(integration_targets)
    )
    gate5_cmd = [uv_bin, "run", "pytest", "-m", "integration and not live", *targets]
    return gate4_cmd, gate5_cmd


def check_core_package_coverage(
    coverage_json_path: Path,
    *,
    min_pct: float = CORE_COVERAGE_MIN_PCT,
) -> tuple[bool, str, list[str]]:
    """Enforce >= 80% branch coverage per core package (diff, ast_engine, rag, scoring)."""
    if not coverage_json_path.is_file():
        msg = f"Coverage JSON report missing at {coverage_json_path}"
        return False, msg, [msg]

    data = json.loads(coverage_json_path.read_text(encoding="utf-8"))
    files = {
        normalize_slashes(k): v["summary"]
        for k, v in (data.get("files") or {}).items()
        if isinstance(v, dict) and isinstance(v.get("summary"), dict)
    }
    errors: list[str] = []
    parts: list[str] = []
    for pkg in CORE_COVERAGE_PACKAGES:
        pkg_short = pkg.rsplit("/", 1)[-1]
        matched = [
            s
            for path, s in files.items()
            if path.startswith(pkg + "/") or f"/{pkg}/" in path
        ]
        if not matched:
            errors.append(f"{pkg}: no coverage entries found")
            parts.append(f"{pkg_short}: missing")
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
        parts.append(f"{pkg_short}: {pct:.1f}%")
        if pct < min_pct:
            errors.append(f"{pkg}: {pct:.2f}% < {min_pct:.2f}%")
    return len(errors) == 0, ", ".join(parts), errors


def resolve_implicit_integration_gate(
    *,
    gate4_marker: str,
    gate4_passed: bool,
    needs_integration: bool,
    skip_integration: bool,
) -> GateRecord:
    """Resolve Gate 5 status when `--integration` targets were not explicitly passed."""
    if gate4_marker == "not live":
        return GateRecord(
            name="Live Integration Tests",
            command='uv run pytest -m "not live"',
            status="PASS" if gate4_passed else "FAIL",
            detail=(
                'Covered by Gate 4 (-m "not live")'
                if gate4_passed
                else 'Gate 4 (-m "not live") failed'
            ),
        )
    if needs_integration:
        return GateRecord(
            name="Live Integration Tests",
            command="pass --integration all or --integration <files>",
            status="SKIPPED" if skip_integration else "REQUIRED",
            detail=(
                "Explicitly skipped via --skip-integration"
                if skip_integration
                else "DB/Redis/Qdrant/Worker scope changed — pass --integration"
            ),
        )
    return GateRecord(
        name="Live Integration Tests",
        command="N/A",
        status="N/A",
        detail="Infra/DB/Qdrant scopes untouched",
    )


def build_kpi_guard_commands(python_bin: str, repo_root: Path) -> list[tuple[str, str, list[str]]]:
    """Build Gate 6 KPI self-test and committed live benchmark verification commands."""
    kpi_guard = repo_root / ".agents/skills/codesight-kpi-benchmark/scripts/check_kpi_gates.py"
    if not kpi_guard.exists():
        return []
    commands: list[tuple[str, str, list[str]]] = [
        (
            "KPI Gate Guard",
            "check_kpi_gates.py --self-test",
            [python_bin, str(kpi_guard), "--self-test"],
        )
    ]
    report_path = repo_root / "evals/results/latest_benchmark.json"
    if report_path.exists():
        commands.append(
            (
                "KPI Live Benchmark Guard",
                "check_kpi_gates.py --report evals/results/latest_benchmark.json --require-live",
                [python_bin, str(kpi_guard), "--report", str(report_path), "--require-live"],
            )
        )
    return commands


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CodeSight-AI .ai-workflow v4.0 verification, audit & board CLI."
    )
    parser.add_argument(
        "subcommand",
        nargs="?",
        default="check",
        choices=("check", "diff", "scope", "board", "audit-scan", "audit-board"),
        help="Subcommand to execute (default: check)",
    )
    parser.add_argument("--ticket", default=None, help="Jira key, e.g. CA-18")
    parser.add_argument(
        "--scope",
        default="all",
        help="Audit scope for audit-scan (all|full|core|api|worker|rag|evals|infra|tests|docs)",
    )
    parser.add_argument(
        "--full-format",
        action="store_true",
        help="Run `uv run ruff format --check .` across entire repository",
    )
    parser.add_argument(
        "--all-guards",
        action="store_true",
        help="Run all domain & KPI mechanical self-tests regardless of diff scope",
    )
    parser.add_argument(
        "--allow-main",
        action="store_true",
        help="Allow running diff/check while checked out on `main`",
    )
    parser.add_argument(
        "--skip-integration",
        action="store_true",
        help="Explicitly skip `-m integration` requirement during fast local iteration",
    )
    parser.add_argument(
        "--integration",
        nargs="*",
        default=None,
        help="Run live Docker integration suite (`all` or specific test file paths)",
    )
    parser.add_argument(
        "--preclose",
        action="store_true",
        help="Also run `preclose_audit.py --ticket <CA-XX>` mechanical gate",
    )
    parser.add_argument(
        "--e2e",
        nargs="*",
        default=None,
        help="Run Playwright tests in mandatory `--headed` mode for specified specs",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    repo_root = Path(__file__).resolve().parents[2]

    if args.subcommand == "board":
        _, branch_out, _ = _run_proc(["git", "branch", "--show-current"], repo_root)
        current_branch = branch_out.strip()
        merged_tickets, active_branches = collect_git_branch_state(repo_root)
        board = build_board_from_disk(
            repo_root=repo_root,
            merged_tickets=merged_tickets,
            active_branch_tickets=active_branches,
            current_branch=current_branch,
            write_to_disk=True,
        )
        print(
            f"[ai-workflow board] Synced .ai-workflow/BOARD.md — "
            f"Active: {len(board.active)}, Done: {len(board.done)}."
        )
        for row in board.active:
            print(
                f"  - {row.ticket_id} [{row.status}] ({row.step}) "
                f"branch={row.branch} -> {row.next_gate}"
            )
        return 0

    if args.subcommand == "audit-board":
        _, branch_out, _ = _run_proc(["git", "branch", "--show-current"], repo_root)
        current_branch = branch_out.strip()
        audit_board = build_audit_board_from_disk(
            repo_root=repo_root,
            current_branch=current_branch,
            write_to_disk=True,
        )
        print(
            f"[ai-audit board] Synced .ai-workflow/AUDIT_BOARD.md — "
            f"Active: {len(audit_board.active)}, Done: {len(audit_board.done)}."
        )
        for audit_row in audit_board.active:
            print(
                f"  - {audit_row.audit_id} [{audit_row.status}] ({audit_row.step}) "
                f"scope={audit_row.scope} waves={audit_row.waves} -> {audit_row.next_gate}"
            )
        return 0

    if args.subcommand == "audit-scan":
        _, tracked_out, _ = _run_proc(["git", "ls-files"], repo_root)
        tracked_files = [
            normalize_slashes(unquote_git_path(ln)) for ln in tracked_out.splitlines() if ln.strip()
        ]
        scan_res = scan_repository_audit(
            repo_root=repo_root,
            tracked_files=tracked_files,
            scope=args.scope,
        )
        print_audit_scan_report(scan_res)
        return 0 if scan_res.ok else 1

    ctx = collect_working_tree_context(repo_root, ticket=args.ticket)
    print_diff_report(ctx)

    branch_ok = args.allow_main or ctx.branch_ok
    hygiene_ok = (
        ctx.workflow_ignored
        and ctx.audit_runs_ignored
        and not ctx.whitespace_issues
        and not ctx.docker_issues
        and ctx.cleanliness.ok
    )

    if args.subcommand in {"diff", "scope"}:
        return 0 if (branch_ok and hygiene_ok) else 1

    uv_bin = _resolve_uv()
    if not uv_bin:
        print("\n[verify.py] ERROR: `uv` executable not found on PATH.", file=sys.stderr)
        return 1

    gates: list[GateRecord] = []
    failures: list[tuple[str, str]] = []

    hygiene_issue_count = (
        len(ctx.cleanliness.issues) + len(ctx.whitespace_issues) + len(ctx.docker_issues)
    )
    gates.append(
        GateRecord(
            name="Branch, Docker & Hygiene",
            command="verify.py diff",
            status="PASS" if (branch_ok and hygiene_ok) else "FAIL",
            detail=(
                f"{len(ctx.parsed_status.live_files)} live changed file(s), 0 hygiene/port issues"
                if (branch_ok and hygiene_ok)
                else (ctx.branch_reason or f"{hygiene_issue_count} issue(s)")
            ),
        )
    )

    # 1. Ruff Format Check
    if args.full_format:
        rc, out, sec = _run_proc([uv_bin, "run", "ruff", "format", "--check", "."], repo_root)
        gates.append(
            GateRecord(
                name="Ruff Format (Full)",
                command="uv run ruff format --check .",
                status="PASS" if rc == 0 else "FAIL",
                detail=f"{sec:.1f}s ({out.splitlines()[-1] if out else 'ok'})",
            )
        )
        if rc != 0:
            failures.append(("Ruff Format (Full)", out))
    elif ctx.scopes.python_files:
        rc, out, sec = _run_proc(
            [uv_bin, "run", "ruff", "format", "--check", *ctx.scopes.python_files],
            repo_root,
        )
        gates.append(
            GateRecord(
                name="Ruff Format (Scoped)",
                command=f"uv run ruff format --check ({len(ctx.scopes.python_files)} py file(s))",
                status="PASS" if rc == 0 else "FAIL",
                detail=f"{sec:.1f}s",
            )
        )
        if rc != 0:
            failures.append(("Ruff Format (Scoped)", out))
    else:
        gates.append(
            GateRecord(
                name="Ruff Format",
                command="uv run ruff format --check",
                status="N/A",
                detail="0 changed .py files",
            )
        )

    # 2. Ruff Lint
    rc_lint, out_lint, sec_lint = _run_proc([uv_bin, "run", "ruff", "check", "."], repo_root)
    gates.append(
        GateRecord(
            name="Ruff Lint",
            command="uv run ruff check .",
            status="PASS" if rc_lint == 0 else "FAIL",
            detail=f"{sec_lint:.1f}s ({out_lint.splitlines()[-1] if out_lint else 'ok'})",
        )
    )
    if rc_lint != 0:
        failures.append(("Ruff Lint", out_lint))

    # 3. Mypy Strict
    rc_mypy, out_mypy, sec_mypy = _run_proc(
        [uv_bin, "run", "mypy", "src", "tests", "evals", "alembic"], repo_root
    )
    gates.append(
        GateRecord(
            name="Mypy Strict",
            command="uv run mypy src tests evals alembic",
            status="PASS" if rc_mypy == 0 else "FAIL",
            detail=f"{sec_mypy:.1f}s ({out_mypy.splitlines()[-1] if out_mypy else 'ok'})",
        )
    )
    if rc_mypy != 0:
        failures.append(("Mypy Strict", out_mypy))

    # 4. Pytest + Branch Coverage >= 80% (global & per core package)
    with tempfile.TemporaryDirectory(prefix="codesight-verify-cov-") as cov_tmp_dir:
        cov_json_path = Path(cov_tmp_dir) / "coverage.json"
        pytest_cmd, int_cmd = build_pytest_gate_commands(
            uv_bin,
            skip_integration=args.skip_integration,
            integration_targets=args.integration,
            cov_json_path=cov_json_path,
        )
        gate4_marker = pytest_cmd[4]
        gate4_display = f'uv run pytest -m "{gate4_marker}" --cov=src --cov-fail-under=80'
        rc_cov, out_cov, sec_cov = _run_proc(pytest_cmd, repo_root)
        cov_tail = summarize_pytest_output(out_cov)
        gates.append(
            GateRecord(
                name="Pytest + Coverage (>=80%)",
                command=gate4_display,
                status="PASS" if rc_cov == 0 else "FAIL",
                detail=f"{sec_cov:.1f}s ({cov_tail})",
            )
        )
        if rc_cov != 0:
            failures.append(("Pytest + Coverage (>=80%)", out_cov))

        if cov_json_path.is_file():
            core_ok, core_detail, core_errors = check_core_package_coverage(cov_json_path)
            gates.append(
                GateRecord(
                    name="Core Package Coverage (>=80%)",
                    command="diff, ast_engine, rag, scoring >= 80%",
                    status="PASS" if core_ok else "FAIL",
                    detail=core_detail,
                )
            )
            if not core_ok:
                failures.append(("Core Package Coverage (>=80%)", "\n".join(core_errors)))
        else:
            gates.append(
                GateRecord(
                    name="Core Package Coverage (>=80%)",
                    command="diff, ast_engine, rag, scoring >= 80%",
                    status="FAIL",
                    detail="Coverage JSON not generated by Gate 4",
                )
            )
            if rc_cov == 0:
                failures.append(
                    ("Core Package Coverage (>=80%)", "Coverage JSON not generated by Gate 4")
                )

    # 5. Live Integration Tests (`-m "integration and not live"`)
    needs_integration = (
        ctx.scopes.touches_api_worker_db or ctx.scopes.touches_alembic or ctx.scopes.touches_ast_rag
    )
    if int_cmd is not None:
        targets_tail = int_cmd[5:]
        gate5_display = 'uv run pytest -m "integration and not live"' + (
            f" {' '.join(targets_tail)}" if targets_tail else ""
        )
        rc_int, out_int, sec_int = _run_proc(int_cmd, repo_root)
        gates.append(
            GateRecord(
                name="Live Integration Tests",
                command=gate5_display,
                status="PASS" if rc_int == 0 else "FAIL",
                detail=f"{sec_int:.1f}s ({summarize_pytest_output(out_int)})",
            )
        )
        if rc_int != 0:
            failures.append(("Live Integration Tests", out_int))
    else:
        gates.append(
            resolve_implicit_integration_gate(
                gate4_marker=gate4_marker,
                gate4_passed=(rc_cov == 0),
                needs_integration=needs_integration,
                skip_integration=args.skip_integration,
            )
        )

    # 6. Domain & KPI Mechanical Validators
    if ctx.scopes.touches_ast_rag or args.all_guards:
        auditor = repo_root / ".agents/skills/zerocode-ast-rag/scripts/audit_qdrant_zerocode.py"
        if auditor.exists():
            rc_zc, out_zc, sec_zc = _run_proc(
                [sys.executable, str(auditor), "--self-test"],
                repo_root,
            )
            gates.append(
                GateRecord(
                    name="Zero-Code Qdrant Guard",
                    command="audit_qdrant_zerocode.py --self-test",
                    status="PASS" if rc_zc == 0 else "FAIL",
                    detail=f"{sec_zc:.1f}s",
                )
            )
            if rc_zc != 0:
                failures.append(("Zero-Code Qdrant Guard", out_zc))

    if ctx.scopes.touches_diff_agents or args.all_guards:
        diff_guard = (
            repo_root
            / ".agents/skills/github-diff-suggestion-guard/scripts/validate_diff_and_payload.py"
        )
        if diff_guard.exists():
            rc_dg, out_dg, sec_dg = _run_proc(
                [sys.executable, str(diff_guard), "--self-test"],
                repo_root,
            )
            gates.append(
                GateRecord(
                    name="Diff & HTTP-422 Guard",
                    command="validate_diff_and_payload.py --self-test",
                    status="PASS" if rc_dg == 0 else "FAIL",
                    detail=f"{sec_dg:.1f}s",
                )
            )
            if rc_dg != 0:
                failures.append(("Diff & HTTP-422 Guard", out_dg))

    if ctx.scopes.touches_scoring_radar_evals or args.all_guards:
        for gate_name, gate_cmd_display, kpi_cmd in build_kpi_guard_commands(
            sys.executable, repo_root
        ):
            rc_kpi, out_kpi, sec_kpi = _run_proc(kpi_cmd, repo_root)
            gates.append(
                GateRecord(
                    name=gate_name,
                    command=gate_cmd_display,
                    status="PASS" if rc_kpi == 0 else "FAIL",
                    detail=f"{sec_kpi:.1f}s",
                )
            )
            if rc_kpi != 0:
                failures.append((gate_name, out_kpi))

    # 7. Pre-Close Audit (when --preclose passed)
    if args.preclose:
        preclose_script = (
            repo_root / ".agents/skills/codesight-jira-workflow/scripts/preclose_audit.py"
        )
        preclose_cmd = [sys.executable, str(preclose_script)]
        if args.ticket:
            preclose_cmd.extend(["--ticket", args.ticket])
        rc_pc, out_pc, sec_pc = _run_proc(preclose_cmd, repo_root)
        gates.append(
            GateRecord(
                name="Pre-Close Audit",
                command="preclose_audit.py" + (f" --ticket {args.ticket}" if args.ticket else ""),
                status="PASS" if rc_pc == 0 else "FAIL",
                detail=f"{sec_pc:.1f}s",
            )
        )
        if rc_pc != 0:
            failures.append(("Pre-Close Audit", out_pc))

    # 8. Headed Playwright E2E (always --headed per user rule!)
    if args.e2e is not None:
        e2e_targets = [] if args.e2e == ["all"] else list(args.e2e)
        e2e_cmd = [uv_bin, "run", "pytest", "--headed", *e2e_targets]
        rc_e2e, out_e2e, sec_e2e = _run_proc(e2e_cmd, repo_root)
        gates.append(
            GateRecord(
                name="Playwright E2E (Headed)",
                command=" ".join(["uv", "run", "pytest", "--headed", *e2e_targets]),
                status="PASS" if rc_e2e == 0 else "FAIL",
                detail=f"{sec_e2e:.1f}s",
            )
        )
        if rc_e2e != 0:
            failures.append(("Playwright E2E (Headed)", out_e2e))

    print("\n## Quality Gates Summary")
    print("| Gate | Command | Status | Detail |")
    print("| :--- | :--- | :--- | :--- |")
    for gate in gates:
        print(
            f"| {_escape_cell(gate.name)} | `{_escape_cell(gate.command)}` | "
            f"**{gate.status}** | {_escape_cell(gate.detail)} |"
        )

    for fail_name, fail_out in failures:
        print(f"\n### Failure Tail — {fail_name}\n```text\n{_tail_lines(fail_out)}\n```")

    all_passed = (
        branch_ok
        and hygiene_ok
        and not failures
        and not any(g.status in {"FAIL", "REQUIRED"} for g in gates)
    )
    verdict = "ALL GATES GREEN" if all_passed else "CHECK FAILED / INCOMPLETE"
    print(f"\n**VERDICT**: `{verdict}`")
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
