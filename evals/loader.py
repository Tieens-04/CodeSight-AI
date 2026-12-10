"""Golden PR dataset loader, unified diff synthesizer, and baseline token calculator (CA-23)."""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import posixpath
from collections.abc import Mapping
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator
from tree_sitter import Node, Parser

from codesight.agents.nodes.critic_agent import _ISSUE_GROUP_ALIASES
from codesight.agents.prompts.perf_arch_prompt import PERF_ARCH_CATEGORIES
from codesight.agents.prompts.security_prompt import OWASP_SECURITY_CATEGORIES
from codesight.agents.schemas import FindingSeverity
from codesight.ast_engine._typescript_ast import TSX_LANGUAGE, TYPESCRIPT_LANGUAGE
from codesight.diff.file_filter import count_text_lines, estimate_tokens

DEFAULT_DATASET_DIR: Final[Path] = Path(__file__).resolve().parent / "dataset"

type GoldenKPICategory = Literal["security", "performance", "architecture", "correctness"]
type GoldenLanguage = Literal["python", "typescript"]

_TS_PARSER: Final[Parser] = Parser(TYPESCRIPT_LANGUAGE)
_TSX_PARSER: Final[Parser] = Parser(TSX_LANGUAGE)

_ALIAS_GROUP_BUCKETS: Final[dict[str, GoldenKPICategory]] = {
    "sql_injection": "security",
    "command_injection": "security",
    "xss": "security",
    "ssrf": "security",
    "path_traversal": "security",
    "hardcoded_secret": "security",
    "broken_access_control": "security",
    "n_plus_one": "performance",
    "async_blocking": "performance",
    "quadratic_complexity": "performance",
    "resource_leak": "performance",
    "broken_caller": "correctness",
}


def _normalize_category_key(value: str) -> str:
    return value.strip().lower().replace("-", "_").replace(" ", "_")


def _build_category_map() -> dict[str, GoldenKPICategory]:
    mapping: dict[str, GoldenKPICategory] = {}
    for sec_cat in OWASP_SECURITY_CATEGORIES:
        mapping[_normalize_category_key(sec_cat)] = "security"
    for perf_cat in PERF_ARCH_CATEGORIES:
        if perf_cat == "architecture_violation":
            mapping[_normalize_category_key(perf_cat)] = "architecture"
        elif perf_cat == "broken_caller_contract":
            mapping[_normalize_category_key(perf_cat)] = "correctness"
        else:
            mapping[_normalize_category_key(perf_cat)] = "performance"
    for group_name, aliases in _ISSUE_GROUP_ALIASES:
        bucket = _ALIAS_GROUP_BUCKETS.get(group_name)
        if bucket is None:
            continue
        for alias in aliases:
            mapping[_normalize_category_key(alias)] = bucket

    extra_buckets: dict[GoldenKPICategory, tuple[str, ...]] = {
        "security": (
            "security",
            "open_redirect",
            "unsafe_eval_or_proto_pollution",
            "prototype_pollution",
            "unsafe_eval",
        ),
        "performance": ("performance",),
        "architecture": (
            "architecture",
            "layer_violation",
            "adr_violation",
            "custom_rule_violation",
            "layer_boundary",
            "architectural_violation",
        ),
        "correctness": (
            "correctness",
            "type_mismatch",
            "broken_caller",
            "caller_contract",
            "signature_mismatch",
            "breaking_change",
            "logic",
            "signature_change",
            "api_breaking_change",
            "contract_mismatch",
            "broken_caller_contract",
            "interface_mismatch",
        ),
    }
    for bucket, keys in extra_buckets.items():
        for key in keys:
            mapping[_normalize_category_key(key)] = bucket
    return mapping


_CATEGORY_MAP: Final[dict[str, GoldenKPICategory]] = _build_category_map()


class GroundTruthDefect(BaseModel):
    """Single labeled defect expectation inside a Golden PR."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    defect_id: str = Field(min_length=1)
    file_path: str = Field(min_length=1)
    expected_line_range: tuple[StrictInt, StrictInt]
    severity: FindingSeverity
    category: GoldenKPICategory
    subcategory: str = Field(min_length=1)
    description: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_line_range(self) -> GroundTruthDefect:
        start_line, end_line = self.expected_line_range
        if start_line < 1 or end_line < start_line:
            raise ValueError(
                f"Invalid expected_line_range {(start_line, end_line)} for {self.defect_id}"
            )
        return self


class GoldenPRGroundTruth(BaseModel):
    """Manifest entry linking a PR fixture JSON to its expected defects."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pr_id: str = Field(min_length=1)
    language: GoldenLanguage
    fixture_path: str = Field(min_length=1)
    is_clean: bool
    defects: tuple[GroundTruthDefect, ...]

    @model_validator(mode="after")
    def _validate_clean_consistency(self) -> GoldenPRGroundTruth:
        if self.is_clean and self.defects:
            raise ValueError(f"Clean PR {self.pr_id} must not declare ground-truth defects")
        if not self.is_clean and not self.defects:
            raise ValueError(f"Defective PR {self.pr_id} must declare at least one defect")
        return self


class GroundTruthManifest(BaseModel):
    """Top-level ground_truth.json manifest schema."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str = Field(min_length=1)
    prs: tuple[GoldenPRGroundTruth, ...]


class GoldenPRFixture(BaseModel):
    """Self-contained JSON bundle for one synthetic Golden PR."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pr_id: str = Field(min_length=1)
    language: GoldenLanguage
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    base_files: dict[str, str]
    head_files: dict[str, str]


class LoadedGoldenPR(BaseModel):
    """Hydrated Golden PR with synthesized unified diff and baseline token accounting."""

    model_config = ConfigDict(frozen=True)

    pr_id: str
    language: GoldenLanguage
    title: str
    description: str
    base_files: dict[str, str]
    head_files: dict[str, str]
    raw_diff: str
    ground_truth: tuple[GroundTruthDefect, ...]
    is_clean: bool
    baseline_tokens: int
    modified_paths: tuple[str, ...]
    naive_imported_paths: tuple[str, ...]


class GoldenDataset(BaseModel):
    """Validated collection of loaded Golden PRs."""

    model_config = ConfigDict(frozen=True)

    version: str
    prs: tuple[LoadedGoldenPR, ...]

    @property
    def clean_pr_count(self) -> int:
        """Return number of zero-defect Clean PRs in the dataset."""
        return sum(1 for pr in self.prs if pr.is_clean)

    @property
    def defective_pr_count(self) -> int:
        """Return number of defective PRs in the dataset."""
        return sum(1 for pr in self.prs if not pr.is_clean)

    def get(self, pr_id: str) -> LoadedGoldenPR:
        """Look up a loaded PR by its identifier."""
        for pr in self.prs:
            if pr.pr_id == pr_id:
                return pr
        raise KeyError(f"Unknown Golden PR id: {pr_id}")


def _git_blob_sha1(content: str) -> str:
    raw = content.encode("utf-8")
    header = f"blob {len(raw)}\0".encode("ascii")
    return hashlib.sha1(header + raw).hexdigest()


def synthesize_unified_diff(
    base_files: Mapping[str, str],
    head_files: Mapping[str, str],
    *,
    context_lines: int = 3,
) -> str:
    """Synthesize a Git-compatible unified diff with SHA-1 blob headers in RAM."""
    all_paths = sorted(set(base_files) | set(head_files))
    chunks: list[str] = []

    for file_path in all_paths:
        in_base = file_path in base_files
        in_head = file_path in head_files
        old_text = base_files.get(file_path, "")
        new_text = head_files.get(file_path, "")
        if in_base and in_head and old_text == new_text:
            continue

        old_sha = _git_blob_sha1(old_text) if in_base else "0" * 40
        new_sha = _git_blob_sha1(new_text) if in_head else "0" * 40
        from_file = "/dev/null" if not in_base else f"a/{file_path}"
        to_file = "/dev/null" if not in_head else f"b/{file_path}"

        udiff_lines = list(
            difflib.unified_diff(
                old_text.splitlines(keepends=True) if in_base else [],
                new_text.splitlines(keepends=True) if in_head else [],
                fromfile=from_file,
                tofile=to_file,
                n=context_lines,
            )
        )
        normalized_lines = [
            line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n"
            for line in udiff_lines
        ]
        body = "".join(normalized_lines)

        header_lines = [f"diff --git a/{file_path} b/{file_path}"]
        if not in_base:
            header_lines.append("new file mode 100644")
        elif not in_head:
            header_lines.append("deleted file mode 100644")
        header_lines.append(f"index {old_sha}..{new_sha} 100644")
        chunks.append("\n".join(header_lines) + "\n" + body)

    return "".join(chunks)


def _resolve_python_import_paths(module_name: str, base_files: Mapping[str, str]) -> list[str]:
    rel_base = module_name.replace(".", "/")
    return [
        candidate
        for candidate in (f"{rel_base}.py", f"{rel_base}/__init__.py")
        if candidate in base_files
    ]


def _resolve_relative_python_module(source_path: str, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module
    package_dir = posixpath.dirname(source_path)
    parts = [part for part in package_dir.split("/") if part and part != "."]
    ascend = node.level - 1
    if ascend > len(parts):
        return None
    base_parts = parts[: len(parts) - ascend]
    if node.module:
        base_parts.extend(node.module.split("."))
    return ".".join(base_parts)


def _extract_python_imported_paths(
    path: str,
    content: str,
    base_files: Mapping[str, str],
) -> list[str]:
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return []
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.extend(_resolve_python_import_paths(alias.name, base_files))
        elif isinstance(node, ast.ImportFrom):
            base_mod = _resolve_relative_python_module(path, node)
            if base_mod is None:
                continue
            if base_mod:
                found.extend(_resolve_python_import_paths(base_mod, base_files))
            for alias in node.names:
                if alias.name == "*":
                    continue
                target_mod = f"{base_mod}.{alias.name}" if base_mod else alias.name
                found.extend(_resolve_python_import_paths(target_mod, base_files))
    return found


def _resolve_ts_relative_import(
    source_path: str,
    specifier: str,
    base_files: Mapping[str, str],
) -> list[str]:
    source_dir = posixpath.dirname(source_path)
    joined = posixpath.normpath(posixpath.join(source_dir, specifier))
    if joined.startswith("../"):
        return []
    candidates = (
        joined,
        f"{joined}.ts",
        f"{joined}.tsx",
        f"{joined}/index.ts",
        f"{joined}/index.tsx",
    )
    return [candidate for candidate in candidates if candidate in base_files]


def _extract_ts_imported_paths(
    path: str,
    content: str,
    base_files: Mapping[str, str],
) -> list[str]:
    parser = _TSX_PARSER if path.endswith(".tsx") else _TS_PARSER
    source_bytes = content.encode("utf-8")
    tree = parser.parse(source_bytes)
    found: list[str] = []
    stack: list[Node] = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type in {"import_statement", "export_statement"}:
            source_node = node.child_by_field_name("source")
            if source_node is not None:
                raw_spec = source_bytes[source_node.start_byte : source_node.end_byte].decode(
                    "utf-8", errors="ignore"
                )
                specifier = raw_spec.strip().strip("'\"`")
                if specifier.startswith("."):
                    found.extend(_resolve_ts_relative_import(path, specifier, base_files))
        stack.extend(reversed(node.children))
    return found


def _find_naive_imported_paths(
    modified_paths: tuple[str, ...],
    base_files: Mapping[str, str],
    head_files: Mapping[str, str],
) -> tuple[str, ...]:
    modified_set = set(modified_paths)
    imported: set[str] = set()

    for path in modified_paths:
        content = head_files.get(path, base_files.get(path, ""))
        if path.endswith(".py"):
            imported.update(_extract_python_imported_paths(path, content, base_files))
        elif path.endswith((".ts", ".tsx")):
            imported.update(_extract_ts_imported_paths(path, content, base_files))

    return tuple(sorted(imported - modified_set))


def compute_baseline_tokens(
    base_files: Mapping[str, str],
    head_files: Mapping[str, str],
) -> tuple[int, tuple[str, ...], tuple[str, ...]]:
    """Compute naive baseline input tokens (all modified files pre-filter + local imports)."""
    modified_paths = tuple(
        sorted(
            path
            for path in set(base_files) | set(head_files)
            if base_files.get(path) != head_files.get(path)
        )
    )
    naive_imported_paths = _find_naive_imported_paths(modified_paths, base_files, head_files)

    total_tokens = 0
    for path in modified_paths:
        text = head_files[path] if path in head_files else base_files[path]
        total_tokens += estimate_tokens(text)
    for path in naive_imported_paths:
        total_tokens += estimate_tokens(base_files[path])

    return total_tokens, modified_paths, naive_imported_paths


def map_runtime_category(
    category: str,
    auditor_role: str | None = None,
) -> GoldenKPICategory:
    """Normalize runtime Auditor category/role into the 4 KPI benchmark buckets."""
    normalized = _normalize_category_key(category)
    mapped = _CATEGORY_MAP.get(normalized)
    if mapped is not None:
        return mapped
    role = auditor_role.strip().lower() if auditor_role else None
    if role == "security_auditor":
        return "security"
    if role == "logic_performance_auditor":
        return "performance"
    return "correctness"


def load_golden_dataset(dataset_dir: Path | None = None) -> GoldenDataset:
    """Load and cross-validate ground_truth.json and all Golden PR JSON fixtures."""
    root = (dataset_dir or DEFAULT_DATASET_DIR).resolve()
    manifest_path = root / "ground_truth.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing ground-truth manifest: {manifest_path}")

    manifest_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest = GroundTruthManifest.model_validate(manifest_raw)

    seen_pr_ids: set[str] = set()
    seen_defect_ids: set[str] = set()
    loaded_prs: list[LoadedGoldenPR] = []

    for entry in manifest.prs:
        if entry.pr_id in seen_pr_ids:
            raise ValueError(f"Duplicate pr_id in ground_truth.json: {entry.pr_id}")
        seen_pr_ids.add(entry.pr_id)

        fixture_file = (root / entry.fixture_path).resolve()
        if not fixture_file.is_relative_to(root):
            raise ValueError(f"Unsafe fixture_path outside dataset_dir: {entry.fixture_path}")
        if not fixture_file.is_file():
            raise FileNotFoundError(f"Missing fixture file for {entry.pr_id}: {fixture_file}")

        fixture_raw = json.loads(fixture_file.read_text(encoding="utf-8"))
        fixture = GoldenPRFixture.model_validate(fixture_raw)
        if fixture.pr_id != entry.pr_id or fixture.language != entry.language:
            raise ValueError(
                f"Fixture metadata mismatch for {entry.pr_id}: "
                f"got ({fixture.pr_id}, {fixture.language})"
            )

        for defect in entry.defects:
            if defect.defect_id in seen_defect_ids:
                raise ValueError(f"Duplicate defect_id in ground_truth.json: {defect.defect_id}")
            seen_defect_ids.add(defect.defect_id)
            if defect.file_path not in fixture.head_files:
                raise ValueError(
                    f"{entry.pr_id} defect {defect.defect_id} target {defect.file_path} "
                    "is missing in head_files"
                )
            mapped_cat = map_runtime_category(defect.subcategory)
            if mapped_cat != defect.category:
                raise ValueError(
                    f"{entry.pr_id} defect {defect.defect_id} subcategory {defect.subcategory!r} "
                    f"maps to {mapped_cat!r}, expected {defect.category!r}"
                )
            max_line = count_text_lines(fixture.head_files[defect.file_path])
            if defect.expected_line_range[1] > max_line:
                raise ValueError(
                    f"{entry.pr_id} defect {defect.defect_id} line range "
                    f"{defect.expected_line_range} exceeds {defect.file_path} ({max_line} lines)"
                )

        raw_diff = synthesize_unified_diff(fixture.base_files, fixture.head_files)
        baseline_tokens, modified_paths, naive_imported_paths = compute_baseline_tokens(
            fixture.base_files, fixture.head_files
        )
        loaded_prs.append(
            LoadedGoldenPR(
                pr_id=fixture.pr_id,
                language=fixture.language,
                title=fixture.title,
                description=fixture.description,
                base_files=fixture.base_files,
                head_files=fixture.head_files,
                raw_diff=raw_diff,
                ground_truth=entry.defects,
                is_clean=entry.is_clean,
                baseline_tokens=baseline_tokens,
                modified_paths=modified_paths,
                naive_imported_paths=naive_imported_paths,
            )
        )

    return GoldenDataset(version=manifest.version, prs=tuple(loaded_prs))
