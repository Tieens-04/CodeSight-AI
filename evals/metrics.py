"""Pure deterministic KPI matching, suggestion re-validation, and benchmark metrics (CA-24)."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from codesight.agents.schemas import VerifiedFinding
from codesight.ast_engine.suggestion_validator import TreeSitterSuggestionValidator
from codesight.diff.file_filter import normalize_diff_path
from evals.loader import GoldenKPICategory, GroundTruthDefect, map_runtime_category

type BenchmarkMode = Literal["live", "cassette"]
type MatchOutcome = Literal["TP", "FP"]


class FindingMatchRecord(BaseModel):
    """Per-finding evaluation record pairing a runtime finding with optional matched GT defect."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    candidate_id: str
    file_path: str
    start_line: int
    end_line: int
    category: str
    mapped_category: GoldenKPICategory
    confidence: float
    outcome: MatchOutcome
    matched_defect_id: str | None = None
    geval_score: float | None = None
    faithfulness_score: float | None = None
    mismatch_reason: str | None = None


class PRBenchmarkResult(BaseModel):
    """Benchmark evaluation summary for a single Golden PR."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pr_id: str
    language: Literal["python", "typescript"]
    is_clean: bool
    tp: int = Field(ge=0)
    fp: int = Field(ge=0)
    fn: int = Field(ge=0)
    baseline_tokens: int = Field(ge=0)
    codesight_tokens: int = Field(ge=0)
    llm_input_tokens: int = Field(default=0, ge=0)
    valid_suggestions: int = Field(ge=0)
    total_suggestions: int = Field(ge=0)
    judge_errors: int = Field(default=0, ge=0)
    e2e_latency_seconds: float | None = None
    mean_faithfulness: float | None = None
    matches: tuple[FindingMatchRecord, ...] = ()
    unmatched_defect_ids: tuple[str, ...] = ()
    fn_reasons: dict[str, str] = Field(default_factory=dict)


class AggregateBenchmarkMetrics(BaseModel):
    """Aggregate KPI payload written to `evals/results/latest_benchmark.json`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    precision: float
    recall: float
    f1: float
    clean_pr_fp_rate: float
    suggestion_syntax_pass_rate: float
    valid_suggestions: int = Field(ge=0)
    total_suggestions: int = Field(ge=0)
    token_reduction: float
    baseline_tokens_total: int = Field(ge=0)
    codesight_tokens_total: int = Field(ge=0)
    llm_input_tokens_total: int = Field(default=0, ge=0)
    judge_errors: int = Field(default=0, ge=0)
    mean_faithfulness: float | None = None
    avg_e2e_latency_seconds: float | None = None
    p95_e2e_latency_seconds: float | None = None
    tp: int = Field(ge=0)
    fp: int = Field(ge=0)
    fn: int = Field(ge=0)


def _norm_path(path: str) -> str:
    return normalize_diff_path(path).rstrip("/") or path


def lines_overlap_with_tolerance(
    pred_start: int,
    pred_end: int,
    gt_start: int,
    gt_end: int,
    tolerance: int = 3,
) -> bool:
    """Return True when predicted line span overlaps ground-truth span within ±tolerance lines."""
    return pred_start <= gt_end + tolerance and pred_end >= gt_start - tolerance


def _is_structural_match(
    finding: VerifiedFinding,
    gt: GroundTruthDefect,
    *,
    line_tolerance: int = 3,
) -> bool:
    if _norm_path(finding.file_path) != _norm_path(gt.file_path):
        return False
    if map_runtime_category(finding.category, finding.role) != gt.category:
        return False
    gt_start, gt_end = gt.expected_line_range
    return lines_overlap_with_tolerance(
        finding.start_line,
        finding.end_line,
        gt_start,
        gt_end,
        tolerance=line_tolerance,
    )


def find_candidate_gt_pairs(
    findings: Sequence[VerifiedFinding],
    ground_truth: Sequence[GroundTruthDefect],
    *,
    is_clean: bool,
    line_tolerance: int = 3,
) -> list[tuple[VerifiedFinding, GroundTruthDefect]]:
    """Return `(finding, gt)` pairs passing deterministic file, line, and category checks."""
    if is_clean or not findings or not ground_truth:
        return []
    pairs: list[tuple[VerifiedFinding, GroundTruthDefect]] = []
    for finding in findings:
        for gt in ground_truth:
            if _is_structural_match(finding, gt, line_tolerance=line_tolerance):
                pairs.append((finding, gt))
    return pairs


def _span_distance(finding: VerifiedFinding, gt: GroundTruthDefect) -> float:
    pred_mid = (finding.start_line + finding.end_line) / 2.0
    gt_mid = (gt.expected_line_range[0] + gt.expected_line_range[1]) / 2.0
    return abs(pred_mid - gt_mid)


def _classify_fp_reason(
    finding: VerifiedFinding,
    ground_truth: Sequence[GroundTruthDefect],
    matched_gt_ids: set[str],
    geval_scores: Mapping[tuple[str, str], float | None] | None,
    geval_threshold: float,
    line_tolerance: int,
) -> str:
    norm_fp = _norm_path(finding.file_path)
    mapped_cat = map_runtime_category(finding.category, finding.role)

    unmatched_structural = [
        gt
        for gt in ground_truth
        if gt.defect_id not in matched_gt_ids
        and _is_structural_match(finding, gt, line_tolerance=line_tolerance)
    ]
    if unmatched_structural and geval_scores is not None:
        scores = [
            geval_scores.get((finding.candidate_id, gt.defect_id)) for gt in unmatched_structural
        ]
        if any(s is None for s in scores):
            return "judge_error"
        best = max(s for s in scores if s is not None)
        return f"geval_below_threshold ({best:.2f} < {geval_threshold:.2f})"

    if any(
        gt.defect_id in matched_gt_ids
        and _is_structural_match(finding, gt, line_tolerance=line_tolerance)
        for gt in ground_truth
    ):
        return "duplicate_of_matched_defect"

    same_file_gts = [gt for gt in ground_truth if _norm_path(gt.file_path) == norm_fp]
    if not same_file_gts:
        return "unmatched_file_or_no_gt"

    overlapping_gts = [
        gt
        for gt in same_file_gts
        if lines_overlap_with_tolerance(
            finding.start_line,
            finding.end_line,
            gt.expected_line_range[0],
            gt.expected_line_range[1],
            tolerance=line_tolerance,
        )
    ]
    if overlapping_gts:
        expected_cats = ",".join(sorted({gt.category for gt in overlapping_gts}))
        return f"category_mismatch (got={mapped_cat}, expected={expected_cats})"
    return "line_range_mismatch"


def classify_fn_reasons(
    findings: Sequence[VerifiedFinding],
    ground_truth: Sequence[GroundTruthDefect],
    unmatched_defect_ids: Sequence[str],
) -> dict[str, str]:
    """Explain why each unmatched ground-truth defect was missed."""
    if not unmatched_defect_ids:
        return {}
    gt_by_id = {gt.defect_id: gt for gt in ground_truth}
    finding_files = {_norm_path(f.file_path) for f in findings}
    reasons: dict[str, str] = {}
    for defect_id in unmatched_defect_ids:
        if not findings:
            reasons[defect_id] = "no_findings_emitted"
            continue
        gt = gt_by_id.get(defect_id)
        if gt is not None and _norm_path(gt.file_path) in finding_files:
            reasons[defect_id] = "finding_in_same_file_wrong_line_or_category"
        else:
            reasons[defect_id] = "defect_not_detected"
    return reasons


def match_findings_to_ground_truth(
    findings: Sequence[VerifiedFinding],
    ground_truth: Sequence[GroundTruthDefect],
    *,
    is_clean: bool,
    geval_scores: Mapping[tuple[str, str], float | None] | None = None,
    geval_threshold: float = 0.70,
    line_tolerance: int = 3,
    faithfulness_scores: Mapping[str, float | None] | None = None,
) -> tuple[list[FindingMatchRecord], tuple[str, ...]]:
    """Strict 1-to-1 greedy matcher sorted by confidence desc, returning records & unmatched GTs."""
    sorted_findings = sorted(
        findings,
        key=lambda f: (
            -f.confidence,
            _norm_path(f.file_path),
            f.start_line,
            f.end_line,
            f.candidate_id,
        ),
    )

    if is_clean:
        records = [
            FindingMatchRecord(
                candidate_id=f.candidate_id,
                file_path=_norm_path(f.file_path),
                start_line=f.start_line,
                end_line=f.end_line,
                category=f.category,
                mapped_category=map_runtime_category(f.category, f.role),
                confidence=f.confidence,
                outcome="FP",
                faithfulness_score=(
                    faithfulness_scores.get(f.candidate_id)
                    if faithfulness_scores is not None
                    else None
                ),
                mismatch_reason="clean_pr_false_positive",
            )
            for f in sorted_findings
        ]
        return records, ()

    matched_gt_ids: set[str] = set()
    records = []

    for f in sorted_findings:
        mapped_cat = map_runtime_category(f.category, f.role)
        eligible: list[tuple[GroundTruthDefect, float | None]] = []
        for gt in ground_truth:
            if gt.defect_id in matched_gt_ids:
                continue
            if not _is_structural_match(f, gt, line_tolerance=line_tolerance):
                continue
            score: float | None = None
            if geval_scores is not None:
                score = geval_scores.get((f.candidate_id, gt.defect_id))
                if score is None or score < geval_threshold:
                    continue
            eligible.append((gt, score))

        if eligible:
            best_gt, best_score = min(
                eligible,
                key=lambda item: (
                    -(item[1] if item[1] is not None else 0.0),
                    _span_distance(f, item[0]),
                    item[0].defect_id,
                ),
            )
            matched_gt_ids.add(best_gt.defect_id)
            records.append(
                FindingMatchRecord(
                    candidate_id=f.candidate_id,
                    file_path=_norm_path(f.file_path),
                    start_line=f.start_line,
                    end_line=f.end_line,
                    category=f.category,
                    mapped_category=mapped_cat,
                    confidence=f.confidence,
                    outcome="TP",
                    matched_defect_id=best_gt.defect_id,
                    geval_score=best_score,
                    faithfulness_score=(
                        faithfulness_scores.get(f.candidate_id)
                        if faithfulness_scores is not None
                        else None
                    ),
                )
            )
        else:
            reason = _classify_fp_reason(
                f,
                ground_truth,
                matched_gt_ids,
                geval_scores,
                geval_threshold,
                line_tolerance,
            )
            records.append(
                FindingMatchRecord(
                    candidate_id=f.candidate_id,
                    file_path=_norm_path(f.file_path),
                    start_line=f.start_line,
                    end_line=f.end_line,
                    category=f.category,
                    mapped_category=mapped_cat,
                    confidence=f.confidence,
                    outcome="FP",
                    faithfulness_score=(
                        faithfulness_scores.get(f.candidate_id)
                        if faithfulness_scores is not None
                        else None
                    ),
                    mismatch_reason=reason,
                )
            )

    unmatched = tuple(gt.defect_id for gt in ground_truth if gt.defect_id not in matched_gt_ids)
    return records, unmatched


def validate_finding_suggestions(
    findings: Sequence[VerifiedFinding],
    head_files: Mapping[str, str],
    *,
    validator: TreeSitterSuggestionValidator | None = None,
) -> tuple[int, int, float]:
    """Independently re-verify every published suggestion against head_files via tree-sitter."""
    active_validator = validator if validator is not None else TreeSitterSuggestionValidator()
    normalized_heads = {_norm_path(path): src for path, src in head_files.items()}
    total_suggestions = 0
    valid_suggestions = 0

    for finding in findings:
        if finding.suggestion is None:
            continue
        total_suggestions += 1
        norm_path = _norm_path(finding.file_path)
        source = normalized_heads.get(norm_path)
        if source is None:
            continue
        if active_validator.is_suggestion_syntax_safe(
            source,
            finding.suggestion.start_line,
            finding.suggestion.end_line,
            finding.suggestion.replacement_code,
            norm_path,
        ):
            valid_suggestions += 1

    pass_rate = 1.0 if total_suggestions == 0 else valid_suggestions / total_suggestions
    return valid_suggestions, total_suggestions, pass_rate


def compute_precision(tp: int, fp: int, fn: int) -> float:
    """Compute zero-division-safe precision (`1.0` only when `tp + fp == 0` and `fn == 0`)."""
    denom = tp + fp
    if denom == 0:
        return 1.0 if fn == 0 else 0.0
    return tp / denom


def compute_recall(tp: int, fp: int, fn: int) -> float:
    """Compute zero-division-safe recall (`1.0` only when `tp + fn == 0` and `fp == 0`)."""
    denom = tp + fn
    if denom == 0:
        return 1.0 if fp == 0 else 0.0
    return tp / denom


def compute_f1(precision: float, recall: float) -> float:
    """Compute harmonic mean F1-Score, returning `0.0` when `precision + recall == 0`."""
    denom = precision + recall
    if denom == 0.0:
        return 0.0
    return (2.0 * precision * recall) / denom


def compute_token_reduction(baseline_tokens: int, codesight_tokens: int) -> float:
    """Compute relative token savings `(baseline - codesight) / baseline`."""
    if baseline_tokens <= 0:
        return 0.0
    return (baseline_tokens - codesight_tokens) / baseline_tokens


def _nearest_rank_percentile(sorted_values: Sequence[float], quantile: float) -> float:
    idx = max(0, min(len(sorted_values) - 1, math.ceil(quantile * len(sorted_values)) - 1))
    return sorted_values[idx]


def aggregate_benchmark_metrics(
    pr_results: Sequence[PRBenchmarkResult],
    *,
    mode: BenchmarkMode,
) -> AggregateBenchmarkMetrics:
    """Aggregate per-PR counts, token savings, syntax safety, faithfulness, and latency."""
    tp = sum(r.tp for r in pr_results)
    fp = sum(r.fp for r in pr_results)
    fn = sum(r.fn for r in pr_results)

    precision = compute_precision(tp, fp, fn)
    recall = compute_recall(tp, fp, fn)
    f1 = compute_f1(precision, recall)

    clean_prs = [r for r in pr_results if r.is_clean]
    clean_prs_with_fp = sum(1 for r in clean_prs if r.fp > 0)
    clean_pr_fp_rate = clean_prs_with_fp / len(clean_prs) if clean_prs else 0.0

    valid_suggestions = sum(r.valid_suggestions for r in pr_results)
    total_suggestions = sum(r.total_suggestions for r in pr_results)
    syntax_pass_rate = 1.0 if total_suggestions == 0 else valid_suggestions / total_suggestions

    baseline_total = sum(r.baseline_tokens for r in pr_results)
    codesight_total = sum(r.codesight_tokens for r in pr_results)
    llm_input_total = sum(r.llm_input_tokens for r in pr_results)
    judge_errors_total = sum(r.judge_errors for r in pr_results)
    token_reduction = compute_token_reduction(baseline_total, codesight_total)

    faithfulness_vals = [
        m.faithfulness_score
        for r in pr_results
        for m in r.matches
        if m.faithfulness_score is not None
    ]
    mean_faithfulness = (
        sum(faithfulness_vals) / len(faithfulness_vals) if faithfulness_vals else None
    )

    avg_latency: float | None = None
    p95_latency: float | None = None
    if mode == "live":
        latencies = sorted(
            r.e2e_latency_seconds for r in pr_results if r.e2e_latency_seconds is not None
        )
        if latencies:
            avg_latency = sum(latencies) / len(latencies)
            p95_latency = _nearest_rank_percentile(latencies, 0.95)

    return AggregateBenchmarkMetrics(
        precision=round(precision, 6),
        recall=round(recall, 6),
        f1=round(f1, 6),
        clean_pr_fp_rate=round(clean_pr_fp_rate, 6),
        suggestion_syntax_pass_rate=round(syntax_pass_rate, 6),
        valid_suggestions=valid_suggestions,
        total_suggestions=total_suggestions,
        token_reduction=round(token_reduction, 6),
        baseline_tokens_total=baseline_total,
        codesight_tokens_total=codesight_total,
        llm_input_tokens_total=llm_input_total,
        judge_errors=judge_errors_total,
        mean_faithfulness=round(mean_faithfulness, 6) if mean_faithfulness is not None else None,
        avg_e2e_latency_seconds=round(avg_latency, 4) if avg_latency is not None else None,
        p95_e2e_latency_seconds=round(p95_latency, 4) if p95_latency is not None else None,
        tp=tp,
        fp=fp,
        fn=fn,
    )
