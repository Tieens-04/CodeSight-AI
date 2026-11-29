"""Schema, diff-coordinate, AST-syntax, and anti-leakage tests for CA-23 Golden PRs."""

from __future__ import annotations

import ast
import json
import posixpath
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from evals.loader import (
    DEFAULT_DATASET_DIR,
    GoldenDataset,
    GoldenPRFixture,
    GoldenPRGroundTruth,
    GroundTruthDefect,
    compute_baseline_tokens,
    load_golden_dataset,
    map_runtime_category,
    synthesize_unified_diff,
)
from pydantic import ValidationError
from tree_sitter import Parser

from codesight.agents.nodes._auditor_common import (
    _SECRET_ASSIGN_CAPTURE_RE,
    _SECRET_VALUE_REGEXES,
)
from codesight.agents.prompts.perf_arch_prompt import PERF_ARCH_CATEGORIES
from codesight.agents.prompts.security_prompt import OWASP_SECURITY_CATEGORIES
from codesight.ast_engine._ast_utils import count_syntax_error_nodes, resolve_ast_language
from codesight.ast_engine._python_ast import PYTHON_LANGUAGE
from codesight.ast_engine._typescript_ast import TSX_LANGUAGE, TYPESCRIPT_LANGUAGE
from codesight.ast_engine.registry import ASTParserRegistry
from codesight.config_reader.repo_config import RepoConfig, parse_repo_config_yaml
from codesight.diff.file_filter import FileFilter, estimate_tokens
from codesight.diff.models import FilterReason
from codesight.diff.smart_diff_parser import SmartDiffParser

_PARSERS = {
    "python": Parser(PYTHON_LANGUAGE),
    "typescript": Parser(TYPESCRIPT_LANGUAGE),
    "tsx": Parser(TSX_LANGUAGE),
}

_FORBIDDEN_LEAK_RE = re.compile(
    r"\b(?:sqli|sql_injection|xss|ssrf|n_plus_one|vuln|buggy|clean_code|"
    r"golden_pr|ground_truth|open_redirect|proto_pollution|unguarded|"
    r"without blocking|strictly inside|strictly from environment|"
    r"parameterized sql|sequential await|raw html)\b|"
    r"\bkeeping\b.*\bclean\b|\bpreserving\b.*\bcleanup\b|"
    r"\bbypasses\b|\bdrops\b.*\bcleanup\b",
    re.IGNORECASE,
)

_EXPECTED_PYTHON_IDS = tuple(f"py_{idx:02d}" for idx in range(1, 13))
_EXPECTED_TS_IDS = tuple(f"ts_{idx:02d}" for idx in range(1, 13))
_EXPECTED_CLEAN_IDS = frozenset({"py_11", "py_12", "ts_11", "ts_12"})
_EXPECTED_NOISE_REASONS: dict[str, set[FilterReason]] = {
    "py_09": {FilterReason.LOCKFILE},
    "py_10": {FilterReason.ASSET},
    "ts_09": {FilterReason.LOCKFILE},
    "ts_10": {FilterReason.LOCKFILE, FilterReason.ASSET},
}


@pytest.fixture(scope="module")
def golden_dataset() -> GoldenDataset:
    """Load the 24-PR Golden dataset once per test module."""
    return load_golden_dataset(DEFAULT_DATASET_DIR)


def _assert_tree_sitter_clean(file_path: str, source: str, *, label: str) -> None:
    lang = resolve_ast_language(file_path)
    if lang is None:
        return
    tree = _PARSERS[lang].parse(source.encode("utf-8"))
    assert not tree.root_node.has_error, f"tree-sitter syntax error in {label}"
    assert count_syntax_error_nodes(tree.root_node) == 0, (
        f"tree-sitter ERROR/MISSING nodes in {label}"
    )
    if lang == "python":
        ast.parse(source, filename=label)


def _write_manifest(
    root: Path,
    prs: list[dict[str, Any]],
) -> None:
    (root / "ground_truth.json").write_text(
        json.dumps({"version": "1.0", "prs": prs}),
        encoding="utf-8",
    )


def _write_fixture(root: Path, rel_path: str, payload: dict[str, Any]) -> None:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload), encoding="utf-8")


def test_synthesize_unified_diff_handles_added_modified_deleted_and_unchanged() -> None:
    base_files = {
        "src/unchanged.py": "def keep() -> int:\n    return 1\n",
        "src/modified.py": "def greet(name: str) -> str:\n    return f'hi {name}'\n",
        "src/removed.py": "OLD_FLAG = True\n",
    }
    head_files = {
        "src/unchanged.py": "def keep() -> int:\n    return 1\n",
        "src/modified.py": "def greet(name: str) -> str:\n    return f'hello {name}'\n",
        "src/added.py": "def ping() -> str:\n    return 'pong'\n",
    }
    raw_diff = synthesize_unified_diff(base_files, head_files)
    assert "src/unchanged.py" not in raw_diff
    assert "new file mode 100644" in raw_diff
    assert "deleted file mode 100644" in raw_diff

    parsed = SmartDiffParser().parse_diff(raw_diff)
    change_types = {f.file_path: f.change_type for f in parsed.files}
    assert change_types == {
        "src/added.py": "added",
        "src/modified.py": "modified",
        "src/removed.py": "deleted",
    }
    assert 2 in parsed.files[1].valid_commentable_lines


def test_synthesize_unified_diff_missing_eof_newline() -> None:
    scenarios = [
        ("x = 1\ny = 2", "x = 1\ny = 3\n"),
        ("x = 1\ny = 2\n", "x = 1\ny = 3"),
        ("x = 1\ny = 2", "x = 1\ny = 3"),
    ]
    parser = SmartDiffParser()
    for base_text, head_text in scenarios:
        raw_diff = synthesize_unified_diff({"a.py": base_text}, {"a.py": head_text})
        assert "\\ No newline at end of file\n" in raw_diff
        parsed = parser.parse_diff(raw_diff)
        assert len(parsed.files) == 1
        assert 2 in parsed.files[0].valid_commentable_lines


def test_compute_baseline_tokens_includes_lockfile_and_local_imports() -> None:
    service_v1 = "from src.app.repo import load_user\n\ndef run() -> int:\n    return 1\n"
    service_v2 = "from src.app.repo import load_user\n\ndef run() -> int:\n    return 2\n"
    page_v1 = "import { fmt } from './fmt';\nexport const Page = () => fmt();\n"
    page_v2 = f"{page_v1}// updated\n"
    base_files = {
        "src/app/service.py": service_v1,
        "src/app/repo.py": "def load_user() -> str:\n    return 'u1'\n",
        "src/web/page.tsx": page_v1,
        "src/web/fmt.ts": "export const fmt = (): string => 'ok';\n",
        "src/unused.py": "UNUSED = 123\n",
    }
    head_files = {
        **base_files,
        "src/app/service.py": service_v2,
        "src/web/page.tsx": page_v2,
        "uv.lock": "version = 1\n" * 10,
    }
    total_tokens, modified_paths, imported_paths = compute_baseline_tokens(base_files, head_files)
    assert modified_paths == ("src/app/service.py", "src/web/page.tsx", "uv.lock")
    assert imported_paths == ("src/app/repo.py", "src/web/fmt.ts")
    expected = (
        estimate_tokens(head_files["src/app/service.py"])
        + estimate_tokens(head_files["src/web/page.tsx"])
        + estimate_tokens(head_files["uv.lock"])
        + estimate_tokens(base_files["src/app/repo.py"])
        + estimate_tokens(base_files["src/web/fmt.ts"])
    )
    assert total_tokens == expected


def test_compute_baseline_tokens_ast_imports_and_edge_cases() -> None:
    base_files = {
        "src/pkg/entry.py": (
            "from .helper import run\n"
            "from src.pkg.multi import (\n"
            "    alpha,\n"
            "    beta,\n"
            ")\n"
            "import src.pkg.alpha_mod, src.pkg.beta_mod\n"
            "def main() -> int:\n"
            "    return run() + alpha + beta\n"
        ),
        "src/pkg/helper.py": "def run() -> int:\n    return 1\n",
        "src/pkg/multi.py": "alpha = 1\nbeta = 2\n",
        "src/pkg/alpha_mod.py": "A = 1\n",
        "src/pkg/beta_mod.py": "B = 2\n",
        "src/web/app.ts": (
            "export interface Config { source: string; }\n"
            "// loaded from './comment_only'\n"
            "import { escapeTest } from '../../outside';\n"
            "import { ok } from './ok';\n"
            "export const val = ok();\n"
        ),
        "src/web/comment_only.ts": "export const NOPE = 1;\n",
        "src/web/ok.ts": "export const ok = (): number => 1;\n",
        "src/deleted.py": "REMOVED = True\n",
    }
    head_files = {k: v for k, v in base_files.items() if k != "src/deleted.py"}
    head_files["src/pkg/entry.py"] = base_files["src/pkg/entry.py"] + "X = 1\n"
    head_files["src/web/app.ts"] = base_files["src/web/app.ts"] + "export const z = 2;\n"

    total_tokens, modified_paths, imported_paths = compute_baseline_tokens(base_files, head_files)
    assert modified_paths == ("src/deleted.py", "src/pkg/entry.py", "src/web/app.ts")
    assert imported_paths == (
        "src/pkg/alpha_mod.py",
        "src/pkg/beta_mod.py",
        "src/pkg/helper.py",
        "src/pkg/multi.py",
        "src/web/ok.ts",
    )
    assert "src/web/comment_only.ts" not in imported_paths
    expected = (
        estimate_tokens(base_files["src/deleted.py"])
        + estimate_tokens(head_files["src/pkg/entry.py"])
        + estimate_tokens(head_files["src/web/app.ts"])
        + sum(estimate_tokens(base_files[p]) for p in imported_paths)
    )
    assert total_tokens == expected


def test_map_runtime_category_covers_auditor_taxonomies_and_fallbacks() -> None:
    for sec_cat in OWASP_SECURITY_CATEGORIES:
        assert map_runtime_category(sec_cat) == "security"
    for alias in (
        "sqli",
        "idor",
        "authz",
        "authorization",
        "cross_site_scripting",
        "directory_traversal",
        "cmd_injection",
        "os_command",
        "secret",
        "credential",
        "open_redirect",
        "unsafe_eval_or_proto_pollution",
    ):
        assert map_runtime_category(alias) == "security"

    assert map_runtime_category("n_plus_one_query") == "performance"
    assert map_runtime_category("blocking_io_in_async") == "performance"
    assert map_runtime_category("algorithmic_complexity") == "performance"
    assert map_runtime_category("resource_or_listener_leak") == "performance"

    for arch_alias in (
        "architecture_violation",
        "adr_violation",
        "custom_rule_violation",
        "layer_boundary",
        "architectural_violation",
    ):
        assert (
            map_runtime_category(arch_alias, auditor_role="logic_performance_auditor")
            == "architecture"
        )

    for corr_alias in (
        "broken_caller_contract",
        "broken_caller",
        "caller_contract",
        "signature_mismatch",
        "breaking_change",
        "logic",
    ):
        assert (
            map_runtime_category(corr_alias, auditor_role="logic_performance_auditor")
            == "correctness"
        )

    for cat in PERF_ARCH_CATEGORIES:
        assert map_runtime_category(cat) in {"performance", "architecture", "correctness"}

    assert map_runtime_category("unknown_cat", auditor_role="  Security_Auditor  ") == "security"
    assert (
        map_runtime_category("unknown_cat", auditor_role="logic_performance_auditor")
        == "performance"
    )
    assert map_runtime_category("unknown_cat") == "correctness"


def test_loader_rejects_invalid_manifest_and_fixture_contracts(
    tmp_path: Path,
    golden_dataset: GoldenDataset,
) -> None:
    with pytest.raises(ValidationError):
        GroundTruthDefect(
            defect_id="d1",
            file_path="src/a.py",
            expected_line_range=(10, 5),
            severity="CRITICAL",
            category="security",
            subcategory="sql_injection",
            description="bad range",
        )

    with pytest.raises(ValidationError):
        GroundTruthDefect(
            defect_id="d_zero",
            file_path="src/a.py",
            expected_line_range=(0, 1),
            severity="CRITICAL",
            category="security",
            subcategory="sql_injection",
            description="zero start",
        )

    with pytest.raises(ValidationError):
        GroundTruthDefect(
            defect_id="d_bool",
            file_path="src/a.py",
            expected_line_range=(True, True),
            severity="CRITICAL",
            category="security",
            subcategory="sql_injection",
            description="bool range",
        )

    with pytest.raises(ValidationError):
        GoldenPRFixture(
            pr_id="py_01",
            language="python",
            title="t",
            description="d",
            base_files={"src/a.py": "x = 1\n"},
            head_files={"src/a.py": "x = 2\n"},
            extra_field="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        GoldenPRGroundTruth(
            pr_id="py_clean",
            language="python",
            fixture_path="python/py_01.json",
            is_clean=True,
            defects=(
                GroundTruthDefect(
                    defect_id="d_bad",
                    file_path="src/app.py",
                    expected_line_range=(1, 1),
                    severity="INFO",
                    category="correctness",
                    subcategory="broken_caller_contract",
                    description="bad clean entry",
                ),
            ),
        )

    with pytest.raises(ValidationError):
        GoldenPRGroundTruth(
            pr_id="py_defective_empty",
            language="python",
            fixture_path="python/py_01.json",
            is_clean=False,
            defects=(),
        )

    with pytest.raises(FileNotFoundError):
        load_golden_dataset(tmp_path / "missing_dir")

    base_defect = {
        "defect_id": "py_01_d1",
        "file_path": "src/missing.py",
        "expected_line_range": [1, 1],
        "severity": "CRITICAL",
        "category": "security",
        "subcategory": "sql_injection",
        "description": "missing file",
    }
    _write_manifest(
        tmp_path,
        [
            {
                "pr_id": "py_01",
                "language": "python",
                "fixture_path": "python/py_01.json",
                "is_clean": False,
                "defects": [base_defect],
            }
        ],
    )
    with pytest.raises(FileNotFoundError):
        load_golden_dataset(tmp_path)

    _write_fixture(
        tmp_path,
        "python/py_01.json",
        {
            "pr_id": "py_01",
            "language": "python",
            "title": "Demo",
            "description": "Demo",
            "base_files": {"src/app.py": "x = 1\n"},
            "head_files": {"src/app.py": "x = 2\n"},
        },
    )
    with pytest.raises(ValueError, match="missing in head_files"):
        load_golden_dataset(tmp_path)

    _write_manifest(
        tmp_path,
        [
            {
                "pr_id": "py_01",
                "language": "python",
                "fixture_path": "python/py_01.json",
                "is_clean": False,
                "defects": [
                    {**base_defect, "file_path": "src/app.py", "expected_line_range": [1, 5]}
                ],
            }
        ],
    )
    with pytest.raises(ValueError, match=r"exceeds src/app\.py"):
        load_golden_dataset(tmp_path)

    _write_manifest(
        tmp_path,
        [
            {
                "pr_id": "py_01",
                "language": "python",
                "fixture_path": "python/py_01.json",
                "is_clean": False,
                "defects": [
                    {
                        **base_defect,
                        "file_path": "src/app.py",
                        "category": "performance",
                        "subcategory": "sql_injection",
                    }
                ],
            }
        ],
    )
    with pytest.raises(ValueError, match="maps to 'security'"):
        load_golden_dataset(tmp_path)

    _write_manifest(
        tmp_path,
        [
            {
                "pr_id": "py_01",
                "language": "python",
                "fixture_path": "python/py_01.json",
                "is_clean": False,
                "defects": [{**base_defect, "file_path": "src/app.py"}],
            },
            {
                "pr_id": "py_01",
                "language": "python",
                "fixture_path": "python/py_01.json",
                "is_clean": True,
                "defects": [],
            },
        ],
    )
    with pytest.raises(ValueError, match="Duplicate pr_id"):
        load_golden_dataset(tmp_path)

    _write_fixture(
        tmp_path,
        "python/py_02.json",
        {
            "pr_id": "py_02",
            "language": "python",
            "title": "Demo 2",
            "description": "Demo 2",
            "base_files": {"src/app.py": "x = 1\n"},
            "head_files": {"src/app.py": "x = 2\n"},
        },
    )
    _write_manifest(
        tmp_path,
        [
            {
                "pr_id": "py_01",
                "language": "python",
                "fixture_path": "python/py_01.json",
                "is_clean": False,
                "defects": [{**base_defect, "file_path": "src/app.py"}],
            },
            {
                "pr_id": "py_02",
                "language": "python",
                "fixture_path": "python/py_02.json",
                "is_clean": False,
                "defects": [{**base_defect, "file_path": "src/app.py"}],
            },
        ],
    )
    with pytest.raises(ValueError, match="Duplicate defect_id"):
        load_golden_dataset(tmp_path)

    _write_fixture(
        tmp_path,
        "python/py_01.json",
        {
            "pr_id": "wrong_id",
            "language": "python",
            "title": "Demo",
            "description": "Demo",
            "base_files": {"src/app.py": "x = 1\n"},
            "head_files": {"src/app.py": "x = 2\n"},
        },
    )
    _write_manifest(
        tmp_path,
        [
            {
                "pr_id": "py_01",
                "language": "python",
                "fixture_path": "python/py_01.json",
                "is_clean": True,
                "defects": [],
            }
        ],
    )
    with pytest.raises(ValueError, match="Fixture metadata mismatch"):
        load_golden_dataset(tmp_path)

    _write_manifest(
        tmp_path,
        [
            {
                "pr_id": "py_01",
                "language": "python",
                "fixture_path": "../escape.json",
                "is_clean": False,
                "defects": [{**base_defect, "file_path": "src/app.py"}],
            }
        ],
    )
    with pytest.raises(ValueError, match="Unsafe fixture_path"):
        load_golden_dataset(tmp_path)

    with pytest.raises(KeyError):
        golden_dataset.get("nonexistent_pr")


def test_gate_1_dataset_balance_and_taxonomy(golden_dataset: GoldenDataset) -> None:
    assert len(golden_dataset.prs) == 24
    assert golden_dataset.clean_pr_count == 4
    assert golden_dataset.defective_pr_count == 20

    py_prs = [pr for pr in golden_dataset.prs if pr.language == "python"]
    ts_prs = [pr for pr in golden_dataset.prs if pr.language == "typescript"]
    assert tuple(pr.pr_id for pr in py_prs) == _EXPECTED_PYTHON_IDS
    assert tuple(pr.pr_id for pr in ts_prs) == _EXPECTED_TS_IDS

    clean_ids = {pr.pr_id for pr in golden_dataset.prs if pr.is_clean}
    assert clean_ids == _EXPECTED_CLEAN_IDS

    for pr in golden_dataset.prs:
        for defect in pr.ground_truth:
            assert map_runtime_category(defect.subcategory) == defect.category, (
                f"{pr.pr_id} defect {defect.defect_id} subcategory {defect.subcategory} "
                f"does not map to {defect.category}"
            )

    categories = {d.category for pr in golden_dataset.prs for d in pr.ground_truth}
    assert categories == {"security", "performance", "architecture", "correctness"}

    subcategories = {d.subcategory for pr in golden_dataset.prs for d in pr.ground_truth}
    assert {
        "sql_injection",
        "hardcoded_secret",
        "ssrf",
        "broken_access_control",
        "n_plus_one_query",
        "blocking_io_in_async",
        "algorithmic_complexity",
        "broken_caller_contract",
        "path_traversal",
        "xss",
        "open_redirect",
        "unsafe_eval_or_proto_pollution",
        "resource_or_listener_leak",
        "architecture_violation",
    }.issubset(subcategories)


def test_gate_2_zero_tree_sitter_and_python_ast_errors(golden_dataset: GoldenDataset) -> None:
    for pr in golden_dataset.prs:
        for file_path, content in pr.base_files.items():
            _assert_tree_sitter_clean(file_path, content, label=f"{pr.pr_id}:base:{file_path}")
        for file_path, content in pr.head_files.items():
            _assert_tree_sitter_clean(file_path, content, label=f"{pr.pr_id}:head:{file_path}")


def test_gate_3_smart_diff_parser_noise_filtering_and_single_hunk_anchorability(
    golden_dataset: GoldenDataset,
) -> None:
    allowed_cfg_fields = set(RepoConfig.model_fields)
    for pr in golden_dataset.prs:
        for side, files in (("base", pr.base_files), ("head", pr.head_files)):
            assert ".codesight.yaml" in files, f"{pr.pr_id} {side} missing .codesight.yaml"
            raw_cfg = yaml.safe_load(files[".codesight.yaml"])
            assert isinstance(raw_cfg, dict), f"{pr.pr_id} {side} .codesight.yaml not a mapping"
            invalid_keys = set(raw_cfg) - allowed_cfg_fields
            assert set(raw_cfg) <= allowed_cfg_fields, (
                f"{pr.pr_id} {side} .codesight.yaml has invalid keys: {invalid_keys}"
            )
            parsed_cfg = parse_repo_config_yaml(files[".codesight.yaml"])
            assert parsed_cfg.config_hash

        parser = SmartDiffParser(file_filter=FileFilter())
        parsed = parser.parse_diff(pr.raw_diff)
        assert parsed.files, f"{pr.pr_id} produced zero kept diff files"

        expected_reasons = _EXPECTED_NOISE_REASONS.get(pr.pr_id)
        if expected_reasons is not None:
            reasons = {rec.reason for rec in parsed.skipped_files}
            assert reasons == expected_reasons, (
                f"{pr.pr_id} expected skip reasons {expected_reasons}, got {reasons}"
            )
            assert parsed.metrics.saved_estimated_tokens > 0

        kept_by_path = {f.file_path: f for f in parsed.files}
        for defect in pr.ground_truth:
            assert defect.file_path in kept_by_path, (
                f"{pr.pr_id} defect {defect.defect_id} target {defect.file_path} not in kept files"
            )
            parsed_file = kept_by_path[defect.file_path]
            start_line, end_line = defect.expected_line_range
            line_span = range(start_line, end_line + 1)
            for line_no in line_span:
                assert line_no in parsed_file.valid_commentable_lines, (
                    f"{pr.pr_id} line {line_no} not commentable on RIGHT side"
                )
            hunk_ids = {parsed_file.right_line_to_hunk[line_no] for line_no in line_span}
            assert len(hunk_ids) == 1, (
                f"{pr.pr_id} defect {defect.defect_id} spans multiple hunks: {hunk_ids}"
            )


def test_gate_4_anti_leakage_and_secret_scanner_hygiene(golden_dataset: GoldenDataset) -> None:
    for pr in golden_dataset.prs:
        assert _FORBIDDEN_LEAK_RE.search(pr.title) is None, (
            f"{pr.pr_id} title leaks answer token: {pr.title}"
        )
        assert _FORBIDDEN_LEAK_RE.search(pr.description) is None, (
            f"{pr.pr_id} description leaks answer token: {pr.description}"
        )

        if pr.pr_id in {"py_02", "ts_02"}:
            assert _SECRET_ASSIGN_CAPTURE_RE.search(pr.raw_diff) is not None, (
                f"{pr.pr_id} raw_diff must trigger _SECRET_ASSIGN_CAPTURE_RE"
            )

        all_files = [*pr.base_files.items(), *pr.head_files.items()]
        for file_path, content in all_files:
            lowered = file_path.lower()
            assert not lowered.endswith((".pem", ".key"))
            assert ".env" not in lowered
            assert _FORBIDDEN_LEAK_RE.search(file_path) is None, (
                f"{pr.pr_id} path leaks answer token: {file_path}"
            )
            for pattern, _ in _SECRET_VALUE_REGEXES:
                assert pattern.search(content) is None, (
                    f"{pr.pr_id} {file_path} tripped secret value scanner"
                )

            if file_path.endswith(".py"):
                tree = ast.parse(content)
                for node in ast.walk(tree):
                    if isinstance(
                        node,
                        (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
                    ):
                        doc = ast.get_docstring(node)
                        if doc:
                            assert _FORBIDDEN_LEAK_RE.search(doc) is None, (
                                f"{pr.pr_id} {file_path} docstring leaks answer token: {doc}"
                            )

            for line in content.splitlines():
                stripped = line.strip()
                if stripped.startswith(("#", "//", "/*", "*")):
                    assert _FORBIDDEN_LEAK_RE.search(stripped) is None, (
                        f"{pr.pr_id} {file_path} comment leaks answer token: {stripped}"
                    )
                elif "#" in line and file_path.endswith(".py"):
                    comment_part = line.split("#", 1)[1]
                    assert _FORBIDDEN_LEAK_RE.search(comment_part) is None, (
                        f"{pr.pr_id} {file_path} inline comment leaks answer token: {comment_part}"
                    )


def test_gate_5_realistic_module_scale_and_cross_file_context(
    golden_dataset: GoldenDataset,
) -> None:
    registry = ASTParserRegistry()
    for pr in golden_dataset.prs:
        assert pr.baseline_tokens >= 600, (
            f"{pr.pr_id} baseline_tokens too small: {pr.baseline_tokens}"
        )
        modified_code_paths = [
            path for path in pr.modified_paths if path.endswith((".py", ".ts", ".tsx"))
        ]
        assert modified_code_paths, f"{pr.pr_id} has no modified code files"
        for code_path in modified_code_paths:
            line_count = len(pr.head_files[code_path].splitlines())
            assert line_count >= 75, f"{pr.pr_id} {code_path} has only {line_count} lines (< 75)"

        if pr.pr_id in _EXPECTED_NOISE_REASONS:
            parsed = SmartDiffParser().parse_diff(pr.raw_diff)
            ratio = parsed.metrics.saved_estimated_tokens / pr.baseline_tokens
            assert ratio >= 0.40, f"{pr.pr_id} noise ratio {ratio:.2f} < 0.40"

    for cross_id in ("py_04", "py_08", "ts_07", "ts_08", "ts_09"):
        cross_pr = golden_dataset.get(cross_id)
        code_paths = [p for p in cross_pr.base_files if p.endswith((".py", ".ts", ".tsx"))]
        assert len(code_paths) >= 2, f"{cross_id} needs >= 2 code files, got {code_paths}"

        parsed_by_path = {
            path: parsed_ast
            for path in code_paths
            if (parsed_ast := registry.parse_file(cross_pr.base_files[path], file_path=path))
            is not None
        }
        modified_code = [p for p in cross_pr.modified_paths if p in parsed_by_path]
        other_code = [p for p in parsed_by_path if p not in modified_code]
        assert modified_code and other_code, f"{cross_id} missing unmodified companion code file"

        mod_symbols = {
            chunk.symbol_name for mod_p in modified_code for chunk in parsed_by_path[mod_p].chunks
        }
        mod_stems = {posixpath.splitext(posixpath.basename(mod_p))[0] for mod_p in modified_code}
        other_stems = {posixpath.splitext(posixpath.basename(p))[0] for p in other_code}

        linked = False
        for oth_p in other_code:
            oth_parsed = parsed_by_path[oth_p]
            oth_calls = {sym for chunk in oth_parsed.chunks for sym in chunk.called_symbols}
            oth_imports = set(oth_parsed.imports)
            if (mod_symbols & oth_calls) or any(
                stem in imp for stem in mod_stems for imp in oth_imports
            ):
                linked = True
                break
        if not linked:
            for mod_p in modified_code:
                mod_imports = set(parsed_by_path[mod_p].imports)
                if any(stem in imp for stem in other_stems for imp in mod_imports):
                    linked = True
                    break
        assert linked, f"{cross_id} has no AST cross-file caller/import linkage"

    assert any(path.startswith("docs/adr/") for path in golden_dataset.get("ts_08").base_files)
