"""Benchmark harness CLI evaluating CodeSight-AI against the 24 Golden PRs (CA-24)."""
# ruff: noqa: E402

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol

import structlog

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from codesight.agents.graph import run_pr_review_graph
from codesight.agents.llm_factory import LLMFactory
from codesight.agents.nodes.context_builder import PRReviewContext
from codesight.agents.nodes.critic_agent import MIN_CRITIC_CONFIDENCE
from codesight.agents.schemas import VerifiedFinding
from codesight.ast_engine.models import PRFileContext
from codesight.ast_engine.registry import ASTParserRegistry
from codesight.ast_engine.suggestion_validator import TreeSitterSuggestionValidator
from codesight.config_reader.repo_config import RepoConfig, parse_repo_config_yaml
from codesight.core.config import Settings
from codesight.core.errors import RetryableTaskError
from codesight.core.logging import configure_logging
from codesight.diff.file_filter import FileFilter, estimate_tokens, normalize_diff_path
from codesight.diff.models import ParsedPullRequestDiff
from codesight.diff.smart_diff_parser import SmartDiffParser
from codesight.rag.token_packer import ContextCandidateSlice, TokenBudgetPacker
from evals.cassette import CassetteRecorderInvoker, CassetteReplayInvoker
from evals.judge import DEFAULT_JUDGE_MODEL, AsyncRPMThrottle, DeepEvalJudge
from evals.loader import DEFAULT_DATASET_DIR, LoadedGoldenPR, load_golden_dataset
from evals.metrics import (
    AggregateBenchmarkMetrics,
    BenchmarkMode,
    PRBenchmarkResult,
    aggregate_benchmark_metrics,
    classify_fn_reasons,
    find_candidate_gt_pairs,
    match_findings_to_ground_truth,
    validate_finding_suggestions,
)

DEFAULT_CASSETTES_DIR: Final[Path] = Path(__file__).resolve().parent / "cassettes"
DEFAULT_RESULTS_PATH: Final[Path] = (
    Path(__file__).resolve().parent / "results" / "latest_benchmark.json"
)
DEFAULT_MARKDOWN_PATH: Final[Path] = (
    Path(__file__).resolve().parent.parent / "docs" / "benchmark_results.md"
)
_OUTER_SEMAPHORE_CAPACITY: Final[int] = 64
_PRESERVED_SECTION_RE: Final[re.Pattern[str]] = re.compile(r"(?m)^## 4\.")

logger = structlog.get_logger(__name__)


def merge_benchmark_markdown(rendered: str, existing: str | None) -> str:
    """Preserve manual Section 4+ (`CA-28`) blocks when regenerating benchmark markdown."""
    base = rendered.rstrip()
    if existing:
        match = _PRESERVED_SECTION_RE.search(existing)
        if match is not None:
            preserved = existing[match.start() :].strip()
            if preserved:
                return f"{base}\n\n{preserved}\n"
    return f"{base}\n"


class JudgeProtocol(Protocol):
    """Minimal async interface implemented by DeepEvalJudge and test fakes."""

    async def score_defect_alignment(self, finding: VerifiedFinding, gt_defect: Any) -> float: ...

    async def score_faithfulness(
        self, finding: VerifiedFinding, retrieval_context: Sequence[str]
    ) -> float: ...


type LLMFactoryBuilder = Callable[[LoadedGoldenPR, BenchmarkMode, Settings, Path], LLMFactory]


def _resolve_repo_config(base_files: Mapping[str, str]) -> RepoConfig:
    for name in (".codesight.yaml", ".codesight.yml"):
        raw = base_files.get(name)
        if raw is not None:
            return parse_repo_config_yaml(raw, source=name)
    return RepoConfig()


def _slice_lines(content: str, start_line: int, end_line: int) -> str:
    lines = content.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    if not lines:
        return ""
    lo = max(1, start_line)
    hi = min(len(lines), max(lo, end_line))
    return "\n".join(lines[lo - 1 : hi])


def _build_in_memory_review_context(
    pr: LoadedGoldenPR,
    parsed_diff: ParsedPullRequestDiff,
    ast_registry: ASTParserRegistry,
    repo_config: RepoConfig,
) -> PRReviewContext:
    """Assemble in-memory AST, caller/callee, and ADR context without Qdrant or GitHub."""
    reviewable_files = [
        pf
        for pf in parsed_diff.files
        if pf.change_type != "deleted" and pf.hunks and pf.annotated_diff.strip()
    ]
    file_contexts: list[PRFileContext] = []
    for pf in reviewable_files:
        norm_fp = normalize_diff_path(pf.file_path).rstrip("/") or pf.file_path
        file_contexts.append(
            ast_registry.resolve_pr_file(
                pf,
                after_source=pr.head_files.get(norm_fp),
                before_source=pr.base_files.get(norm_fp),
            )
        )

    candidates: list[ContextCandidateSlice] = []
    block_target_symbols: dict[tuple[str, str], tuple[str, ...]] = {}
    modified_symbol_names: set[str] = set()
    batch_called_symbols: set[str] = set()

    for fc in file_contexts:
        norm_fp = normalize_diff_path(fc.file_path).rstrip("/") or fc.file_path
        head_src = pr.head_files.get(norm_fp, "")
        full_tokens = estimate_tokens(head_src)
        for chunk in fc.touched_chunks:
            modified_symbol_names.add(chunk.symbol_name)
            batch_called_symbols.update(chunk.called_symbols)
            snippet = _slice_lines(head_src, chunk.start_line, chunk.end_line)
            if snippet:
                candidates.append(
                    ContextCandidateSlice(
                        tier="enclosing_symbol",
                        file_path=norm_fp,
                        source_key=f"head:{norm_fp}",
                        start_line=chunk.start_line,
                        end_line=chunk.end_line,
                        content=snippet,
                        symbol_name=chunk.symbol_name,
                        symbol_kind=chunk.symbol_kind,
                        signature=chunk.signature,
                        relevance_score=1.0,
                        full_file_tokens=full_tokens,
                    )
                )
        modified_symbol_names.update(fc.removed_symbols)

    modified_set = {normalize_diff_path(p).rstrip("/") for p in pr.modified_paths}
    for raw_path in sorted(pr.base_files):
        norm_path = normalize_diff_path(raw_path).rstrip("/") or raw_path
        if norm_path in modified_set or norm_path in {".codesight.yaml", ".codesight.yml"}:
            continue
        source = pr.base_files[raw_path]
        if norm_path.startswith("docs/") and norm_path.endswith(".md"):
            candidates.append(
                ContextCandidateSlice(
                    tier="architecture_doc",
                    file_path=norm_path,
                    source_key=f"doc:{norm_path}",
                    start_line=1,
                    end_line=max(1, len(source.splitlines())),
                    content=source,
                    symbol_name=Path(norm_path).stem,
                    symbol_kind="document",
                    signature=norm_path,
                    relevance_score=0.9,
                    full_file_tokens=estimate_tokens(source),
                    use_line_numbers=False,
                )
            )
            continue

        parsed_ast = ast_registry.parse_file(source, file_path=norm_path)
        if parsed_ast is None:
            continue
        file_tokens = estimate_tokens(source)
        for chunk in parsed_ast.chunks:
            matched_targets = tuple(
                sorted(sym for sym in chunk.called_symbols if sym in modified_symbol_names)
            )
            if matched_targets:
                snippet = _slice_lines(source, chunk.start_line, chunk.end_line)
                if snippet:
                    block_target_symbols[(norm_path, chunk.symbol_name)] = matched_targets
                    candidates.append(
                        ContextCandidateSlice(
                            tier="caller",
                            file_path=norm_path,
                            source_key=f"base:{norm_path}",
                            start_line=chunk.start_line,
                            end_line=chunk.end_line,
                            content=snippet,
                            symbol_name=chunk.symbol_name,
                            symbol_kind=chunk.symbol_kind,
                            signature=chunk.signature,
                            relevance_score=0.95,
                            full_file_tokens=file_tokens,
                        )
                    )
            elif chunk.symbol_name in batch_called_symbols:
                snippet = _slice_lines(source, chunk.start_line, chunk.end_line)
                if snippet:
                    candidates.append(
                        ContextCandidateSlice(
                            tier="callee",
                            file_path=norm_path,
                            source_key=f"base:{norm_path}",
                            start_line=chunk.start_line,
                            end_line=chunk.end_line,
                            content=snippet,
                            symbol_name=chunk.symbol_name,
                            symbol_kind=chunk.symbol_kind,
                            signature=chunk.signature,
                            relevance_score=0.85,
                            full_file_tokens=file_tokens,
                        )
                    )

    packed_bundle = TokenBudgetPacker().pack(
        candidates,
        diff_tokens=estimate_tokens(parsed_diff.annotated_diff),
        skipped_noise_tokens=parsed_diff.metrics.saved_estimated_tokens,
    )
    return PRReviewContext(
        file_contexts=tuple(file_contexts),
        packed_bundle=packed_bundle,
        repo_config=repo_config,
        block_target_symbols=block_target_symbols,
        after_sources_by_file=pr.head_files,
    )


def _build_faithfulness_context(
    finding: VerifiedFinding,
    pr: LoadedGoldenPR,
    parsed_diff: ParsedPullRequestDiff,
    review_context: PRReviewContext,
) -> list[str]:
    ctx: list[str] = []
    if parsed_diff.annotated_diff.strip():
        ctx.append(parsed_diff.annotated_diff)
    if review_context.packed_bundle is not None:
        for block in review_context.packed_bundle.blocks:
            ctx.append(block.rendered_text)
    norm_path = normalize_diff_path(finding.file_path).rstrip("/")
    src = pr.head_files.get(norm_path) or pr.head_files.get(finding.file_path)
    if src:
        snippet = _slice_lines(src, max(1, finding.start_line - 5), finding.end_line + 5)
        if snippet:
            ctx.append(f"{norm_path}:L{max(1, finding.start_line - 5)}:\n{snippet}")
    return ctx


async def evaluate_single_pr(
    pr: LoadedGoldenPR,
    *,
    mode: BenchmarkMode,
    settings: Settings,
    llm_factory: LLMFactory,
    ast_registry: ASTParserRegistry,
    suggestion_validator: TreeSitterSuggestionValidator,
    judge: JudgeProtocol | None = None,
) -> PRBenchmarkResult:
    """Execute CodeSight review graph and KPI evaluation for a single Golden PR."""
    repo_config = _resolve_repo_config(pr.base_files)
    parser = SmartDiffParser(file_filter=FileFilter.from_repo_config(repo_config))
    parsed_diff = parser.parse_diff(pr.raw_diff)
    review_context = _build_in_memory_review_context(pr, parsed_diff, ast_registry, repo_config)

    started = time.perf_counter()
    final_state = await run_pr_review_graph(
        parsed_diff=parsed_diff,
        llm_factory=llm_factory,
        review_context=review_context,
        pr_id=pr.pr_id,
        settings=settings,
    )
    elapsed_seconds = time.perf_counter() - started if mode == "live" else None

    findings = list(final_state.verified_findings)
    codesight_tokens = (
        review_context.packed_bundle.metrics.codesight_tokens
        if review_context.packed_bundle is not None
        else estimate_tokens(parsed_diff.annotated_diff)
    )
    llm_input_tokens = sum(m.input_tokens for m in final_state.llm_metrics)

    geval_scores: dict[tuple[str, str], float | None] | None = None
    faithfulness_scores: dict[str, float | None] | None = None
    judge_errors = 0
    if judge is not None and findings:
        if not pr.is_clean and pr.ground_truth:
            geval_scores = {}
            for finding, gt in find_candidate_gt_pairs(findings, pr.ground_truth, is_clean=False):
                pair = (finding.candidate_id, gt.defect_id)
                try:
                    geval_scores[pair] = await judge.score_defect_alignment(finding, gt)
                except Exception as exc:
                    judge_errors += 1
                    geval_scores[pair] = None
                    logger.warning(
                        "benchmark.judge_geval_failed",
                        pr_id=pr.pr_id,
                        candidate_id=finding.candidate_id,
                        defect_id=gt.defect_id,
                        error=str(exc),
                    )
        faithfulness_scores = {}
        for finding in findings:
            ctx = _build_faithfulness_context(finding, pr, parsed_diff, review_context)
            try:
                faithfulness_scores[finding.candidate_id] = await judge.score_faithfulness(
                    finding, ctx
                )
            except Exception as exc:
                judge_errors += 1
                faithfulness_scores[finding.candidate_id] = None
                logger.warning(
                    "benchmark.judge_faithfulness_failed",
                    pr_id=pr.pr_id,
                    candidate_id=finding.candidate_id,
                    error=str(exc),
                )

    records, unmatched_gts = match_findings_to_ground_truth(
        findings,
        pr.ground_truth,
        is_clean=pr.is_clean,
        geval_scores=geval_scores,
        faithfulness_scores=faithfulness_scores,
    )
    fn_reasons = classify_fn_reasons(findings, pr.ground_truth, unmatched_gts)
    valid_sug, total_sug, _ = validate_finding_suggestions(
        findings,
        pr.head_files,
        validator=suggestion_validator,
    )

    tp = sum(1 for r in records if r.outcome == "TP")
    fp = sum(1 for r in records if r.outcome == "FP")
    fn = len(unmatched_gts)
    pr_faithfulness_vals = [
        r.faithfulness_score for r in records if r.faithfulness_score is not None
    ]
    mean_pr_faithfulness = (
        round(sum(pr_faithfulness_vals) / len(pr_faithfulness_vals), 6)
        if pr_faithfulness_vals
        else None
    )

    return PRBenchmarkResult(
        pr_id=pr.pr_id,
        language=pr.language,
        is_clean=pr.is_clean,
        tp=tp,
        fp=fp,
        fn=fn,
        baseline_tokens=pr.baseline_tokens,
        codesight_tokens=codesight_tokens,
        llm_input_tokens=llm_input_tokens,
        valid_suggestions=valid_sug,
        total_suggestions=total_sug,
        judge_errors=judge_errors,
        e2e_latency_seconds=round(elapsed_seconds, 4) if elapsed_seconds is not None else None,
        mean_faithfulness=mean_pr_faithfulness,
        matches=tuple(records),
        unmatched_defect_ids=unmatched_gts,
        fn_reasons=fn_reasons,
    )


def _default_factory_builder(
    pr: LoadedGoldenPR,
    mode: BenchmarkMode,
    settings: Settings,
    cassettes_dir: Path,
    *,
    throttle: AsyncRPMThrottle | None = None,
) -> LLMFactory:
    cassette_path = cassettes_dir / f"{pr.pr_id}.json"
    # Outer factory uses an unshared semaphore and max_retries=0 so multi-batch Send() fan-outs
    # never deadlock on the loop-shared inner Semaphore(3) or multiply inner retries.
    outer_semaphore = asyncio.Semaphore(_OUTER_SEMAPHORE_CAPACITY)
    if mode == "cassette":
        invoker = CassetteReplayInvoker(pr_id=pr.pr_id, cassette_path=cassette_path)
        return LLMFactory(
            settings=settings,
            structured_invoker=invoker,
            semaphore=outer_semaphore,
            max_retries=0,
        )

    live_inner = LLMFactory(settings=settings, max_total_wait_seconds=45.0)
    recorder = CassetteRecorderInvoker(
        pr_id=pr.pr_id,
        cassette_path=cassette_path,
        live_factory=live_inner,
        throttle=throttle,
    )
    return LLMFactory(
        settings=settings,
        structured_invoker=recorder,
        semaphore=outer_semaphore,
        max_retries=0,
    )


def _git_short_sha() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except OSError:
        pass
    return "unknown"


def _format_pct(value: float | None) -> str:
    return "N/A" if value is None else f"{value:.2%}"


def _format_float(value: float | None, suffix: str = "") -> str:
    return "N/A" if value is None else f"{value:.4f}{suffix}"


def render_benchmark_markdown(report: Mapping[str, Any]) -> str:
    """Render an interview-ready Markdown benchmark report from the benchmark JSON payload."""
    metrics = report["metrics"]
    config = report["config"]
    per_pr: list[dict[str, Any]] = report["per_pr"]
    total_suggestions = metrics.get("total_suggestions", 0)
    syntax_passed = (
        isinstance(total_suggestions, int)
        and not isinstance(total_suggestions, bool)
        and total_suggestions > 0
        and metrics["suggestion_syntax_pass_rate"] >= 1.0
    )

    lines = [
        "# CodeSight-AI Benchmark Results (`CA-24`)",
        "",
        f"- **Run ID (`UTC`)**: `{report['run_id']}`",
        f"- **Mode**: `{report['mode']}`",
        f"- **Commit SHA**: `{config['commit_sha']}`",
        f"- **Models**: Auditor=`{config['auditor_model']}`, Critic=`{config['critic_model']}`, "
        f"Judge=`{config['judge_model'] or 'disabled'}`",
        f"- **Critic Min Confidence**: `{config['critic_min_confidence']:.2f}`",
        f"- **Dataset**: `{report['golden_pr_count']}` Golden PRs "
        f"(`{report['clean_pr_count']}` clean)",
        "- **Methodology Note**: Graph latency covers in-memory `run_pr_review_graph()` "
        "(excluding webhook/Celery/GitHub/Qdrant network I/O); auxiliary context uses the "
        "in-memory AST retriever instead of live Qdrant `rag/retriever.py`.",
        "",
        "## 1. KPI Release Gate Summary",
        "",
        "| KPI | Measured | Target Gate | Status |",
        "| :--- | ---: | :--- | :--- |",
        (
            f"| **Precision** (`min_conf={config['critic_min_confidence']:.2f}`) | "
            f"{_format_pct(metrics['precision'])} | `>= 85.00%` | "
            f"{'PASS' if metrics['precision'] >= 0.85 else 'FAIL'} |"
        ),
        (
            f"| **Recall** | {_format_pct(metrics['recall'])} | Diagnostic | "
            f"TP={metrics['tp']}, FN={metrics['fn']} |"
        ),
        f"| **F1-Score** | {_format_pct(metrics['f1'])} | Diagnostic | FP={metrics['fp']} |",
        (
            f"| **Clean PR False Positive Rate** | {_format_pct(metrics['clean_pr_fp_rate'])} | "
            "Lower is better | Clean PRs |"
        ),
        (
            "| **Suggestion Syntax Pass Rate** | "
            f"{_format_pct(metrics['suggestion_syntax_pass_rate'])} "
            f"({metrics['valid_suggestions']}/{metrics['total_suggestions']}) | `== 100.00%` | "
            f"{'PASS' if syntax_passed else 'FAIL'} |"
        ),
        (
            f"| **Token Reduction (Context Payload)** | {_format_pct(metrics['token_reduction'])} "
            f"({metrics['codesight_tokens_total']:,} payload vs "
            f"{metrics['baseline_tokens_total']:,} baseline; "
            f"LLM input={metrics.get('llm_input_tokens_total', 0):,}) | `>= 40.00%` | "
            f"{'PASS' if metrics['token_reduction'] >= 0.40 else 'FAIL'} |"
        ),
        (
            f"| **Mean Faithfulness** | {_format_float(metrics.get('mean_faithfulness'))} | "
            f"DeepEval RAG/AST | judge_errors={metrics.get('judge_errors', 0)} |"
        ),
        (
            "| **Avg Graph Latency (live, in-memory)** | "
            f"{_format_float(metrics.get('avg_e2e_latency_seconds'), 's')} | `< 25.0s` | "
            + (
                "N/A (cassette)"
                if report["mode"] != "live"
                else (
                    "PASS" if (metrics.get("avg_e2e_latency_seconds") or 999.0) < 25.0 else "FAIL"
                )
            )
            + " |"
        ),
        (
            "| **P95 Graph Latency (live, in-memory)** | "
            f"{_format_float(metrics.get('p95_e2e_latency_seconds'), 's')} | Diagnostic | - |"
        ),
        "",
        "## 2. Per-PR Breakdown",
        "",
        "| PR ID | Lang | Clean | TP | FP | FN | Baseline Tok | CodeSight Tok | "
        "Syntax Valid | Graph Latency (s) | Faithfulness |",
        "| :--- | :--- | :---: | ---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: |",
    ]

    for row in per_pr:
        lat_str = (
            "N/A" if row["e2e_latency_seconds"] is None else f"{row['e2e_latency_seconds']:.2f}"
        )
        faith_str = "N/A" if row["mean_faithfulness"] is None else f"{row['mean_faithfulness']:.2f}"
        lines.append(
            f"| `{row['pr_id']}` | {row['language']} | {'Yes' if row['is_clean'] else 'No'} | "
            f"{row['tp']} | {row['fp']} | {row['fn']} | {row['baseline_tokens']} | "
            f"{row['codesight_tokens']} | {row['valid_suggestions']}/{row['total_suggestions']} | "
            f"{lat_str} | {faith_str} |"
        )

    lines.extend(["", "## 3. False Positive & False Negative Analysis", ""])
    fp_items: list[str] = []
    fn_items: list[str] = []
    for row in per_pr:
        for match in row["matches"]:
            if match["outcome"] == "FP":
                loc = f"{match['file_path']}:L{match['start_line']}-L{match['end_line']}"
                reason = match.get("mismatch_reason") or "unspecified"
                fp_items.append(
                    f"- **`{row['pr_id']}`** `{loc}` "
                    f"(`{match['category']}`, conf={match['confidence']:.2f}, reason=`{reason}`)"
                )
        fn_reasons: dict[str, str] = row.get("fn_reasons") or {}
        for defect_id in row["unmatched_defect_ids"]:
            reason = fn_reasons.get(defect_id, "defect_not_detected")
            fn_items.append(
                f"- **`{row['pr_id']}`** unmatched ground-truth `{defect_id}` (reason=`{reason}`)"
            )

    lines.append("### False Positives")
    lines.extend(fp_items if fp_items else ["- None."])
    lines.append("")
    lines.append("### False Negatives")
    lines.extend(fn_items if fn_items else ["- None."])
    lines.append("")
    return "\n".join(lines)


async def run_benchmark(
    *,
    mode: BenchmarkMode = "live",
    use_judge: bool = True,
    min_confidence: float | None = None,
    rpm: float = 10.0,
    judge_model: str = DEFAULT_JUDGE_MODEL,
    dataset_dir: Path | None = None,
    cassettes_dir: Path | None = None,
    output_path: Path | None = None,
    markdown_output_path: Path | None = None,
    pr_ids: Sequence[str] | None = None,
    settings: Settings | None = None,
    factory_builder: LLMFactoryBuilder | None = None,
    judge: JudgeProtocol | None = None,
    throttle: AsyncRPMThrottle | None = None,
) -> dict[str, Any]:
    """Run the full Golden PR benchmark, write JSON & Markdown artifacts, and return the report."""
    base_settings = settings if settings is not None else Settings()
    if min_confidence is not None:
        eff_settings = Settings.model_validate(
            {**base_settings.model_dump(), "critic_min_confidence": min_confidence}
        )
    else:
        eff_settings = base_settings

    resolved_cassettes = cassettes_dir if cassettes_dir is not None else DEFAULT_CASSETTES_DIR
    resolved_output = output_path if output_path is not None else DEFAULT_RESULTS_PATH
    resolved_markdown = (
        markdown_output_path if markdown_output_path is not None else DEFAULT_MARKDOWN_PATH
    )

    dataset = load_golden_dataset(dataset_dir)
    selected_prs = list(dataset.prs)
    if pr_ids:
        wanted = {pid.strip() for pid in pr_ids if pid.strip()}
        selected_prs = [pr for pr in selected_prs if pr.pr_id in wanted]
        if not selected_prs:
            raise ValueError(f"No Golden PRs matched --pr-ids={sorted(wanted)}.")

    active_throttle = throttle if throttle is not None else AsyncRPMThrottle(rpm=rpm)
    active_judge = judge if use_judge else None
    if active_judge is None and use_judge:
        api_key = (
            eff_settings.gemini_api_key.get_secret_value()
            if eff_settings.gemini_api_key is not None
            else os.environ.get("GEMINI_API_KEY")
        )
        active_judge = DeepEvalJudge(
            api_key=api_key,
            model_name=judge_model,
            throttle=active_throttle,
        )

    builder: LLMFactoryBuilder = (
        factory_builder
        if factory_builder is not None
        else (lambda pr, m, s, c: _default_factory_builder(pr, m, s, c, throttle=active_throttle))
    )
    ast_registry = ASTParserRegistry()
    suggestion_validator = TreeSitterSuggestionValidator(registry=ast_registry)

    pr_results: list[PRBenchmarkResult] = []
    for pr in selected_prs:
        llm_factory = builder(pr, mode, eff_settings, resolved_cassettes)
        for attempt in range(2):
            try:
                res = await evaluate_single_pr(
                    pr,
                    mode=mode,
                    settings=eff_settings,
                    llm_factory=llm_factory,
                    ast_registry=ast_registry,
                    suggestion_validator=suggestion_validator,
                    judge=active_judge,
                )
                break
            except RetryableTaskError:
                if mode != "live" or attempt >= 1:
                    raise
                await asyncio.sleep(5.0)
                llm_factory = builder(pr, mode, eff_settings, resolved_cassettes)
        pr_results.append(res)

    agg: AggregateBenchmarkMetrics = aggregate_benchmark_metrics(pr_results, mode=mode)
    now_utc = datetime.now(tz=UTC)
    run_id = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    clean_count = sum(1 for pr in selected_prs if pr.is_clean)

    report: dict[str, Any] = {
        "run_id": run_id,
        "mode": mode,
        "golden_pr_count": len(selected_prs),
        "clean_pr_count": clean_count,
        "config": {
            "auditor_model": eff_settings.auditor_model,
            "critic_model": eff_settings.critic_model,
            "critic_min_confidence": eff_settings.critic_min_confidence,
            "judge_enabled": active_judge is not None,
            "judge_model": judge_model if active_judge is not None else None,
            "rpm": rpm,
            "commit_sha": _git_short_sha(),
        },
        "metrics": agg.model_dump(mode="json"),
        "per_pr": [r.model_dump(mode="json") for r in pr_results],
    }

    resolved_output.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(report, indent=2) + "\n"
    resolved_output.write_text(serialized, encoding="utf-8")

    runs_dir = resolved_output.parent / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    stamp = now_utc.strftime("%Y%m%d_%H%M%SZ")
    (runs_dir / f"benchmark_{stamp}_{mode}.json").write_text(serialized, encoding="utf-8")

    if resolved_markdown is not None:
        resolved_markdown.parent.mkdir(parents=True, exist_ok=True)
        existing_markdown = (
            resolved_markdown.read_text(encoding="utf-8") if resolved_markdown.is_file() else None
        )
        resolved_markdown.write_text(
            merge_benchmark_markdown(render_benchmark_markdown(report), existing_markdown),
            encoding="utf-8",
        )

    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run CodeSight-AI Golden PR benchmark with DeepEval & cassette replay."
    )
    parser.add_argument(
        "--mode",
        choices=("live", "cassette"),
        default="live",
        help="Execution mode: live Gemini calls (records cassettes) or zero-quota replay.",
    )
    parser.add_argument(
        "--judge",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable/disable DeepEval GEval + Faithfulness scoring (--no-judge saves quota).",
    )
    parser.add_argument(
        "--min-confidence",
        type=float,
        default=None,
        help=(
            "Optional override for Settings.critic_min_confidence within "
            f"[{MIN_CRITIC_CONFIDENCE}, 1.0]."
        ),
    )
    parser.add_argument(
        "--rpm",
        type=float,
        default=10.0,
        help="Per-call requests-per-minute throttle across live review and judge calls.",
    )
    parser.add_argument(
        "--judge-model",
        default=DEFAULT_JUDGE_MODEL,
        help="Gemini judge model used by DeepEval.",
    )
    parser.add_argument("--dataset-dir", type=Path, default=DEFAULT_DATASET_DIR)
    parser.add_argument("--cassettes-dir", type=Path, default=DEFAULT_CASSETTES_DIR)
    parser.add_argument("--output", type=Path, default=DEFAULT_RESULTS_PATH)
    parser.add_argument("--markdown-output", type=Path, default=DEFAULT_MARKDOWN_PATH)
    parser.add_argument(
        "--pr-ids",
        default=None,
        help="Optional comma-separated PR IDs subset (e.g. py_01,ts_01).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    configure_logging("INFO")
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    pr_ids = [item.strip() for item in args.pr_ids.split(",")] if args.pr_ids else None
    report = asyncio.run(
        run_benchmark(
            mode=args.mode,
            use_judge=args.judge,
            min_confidence=args.min_confidence,
            rpm=args.rpm,
            judge_model=args.judge_model,
            dataset_dir=args.dataset_dir,
            cassettes_dir=args.cassettes_dir,
            output_path=args.output,
            markdown_output_path=args.markdown_output,
            pr_ids=pr_ids,
        )
    )
    m = report["metrics"]
    print(
        f"[CA-24 Benchmark] mode={report['mode']} prs={report['golden_pr_count']} "
        f"precision={m['precision']:.2%} recall={m['recall']:.2%} f1={m['f1']:.2%} "
        f"syntax={m['suggestion_syntax_pass_rate']:.2%} "
        f"token_red={m['token_reduction']:.2%} "
        f"avg_lat={m.get('avg_e2e_latency_seconds')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
