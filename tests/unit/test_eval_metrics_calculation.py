"""Unit tests for deterministic Golden PR matching, syntax checks, and KPI formulas (CA-24)."""

from __future__ import annotations

import pytest
from evals.loader import GoldenKPICategory, GroundTruthDefect, map_runtime_category
from evals.metrics import (
    PRBenchmarkResult,
    aggregate_benchmark_metrics,
    classify_fn_reasons,
    compute_f1,
    compute_precision,
    compute_recall,
    compute_token_reduction,
    find_candidate_gt_pairs,
    lines_overlap_with_tolerance,
    match_findings_to_ground_truth,
    validate_finding_suggestions,
)

from codesight.agents.schemas import (
    AuditorRole,
    CodeSuggestion,
    FindingSeverity,
    VerifiedFinding,
)


def _make_finding(
    *,
    candidate_id: str = "c1",
    role: AuditorRole = "security_auditor",
    file_path: str = "src/app.py",
    start_line: int = 10,
    end_line: int = 12,
    severity: FindingSeverity = "CRITICAL",
    category: str = "sql_injection",
    confidence: float = 0.90,
    suggestion: CodeSuggestion | None = None,
) -> VerifiedFinding:
    return VerifiedFinding(
        candidate_id=candidate_id,
        role=role,
        batch_index=0,
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
        severity=severity,
        category=category,
        title="Sample defect",
        evidence="cursor.execute(f'SELECT * FROM t WHERE id={uid}')",
        confidence=confidence,
        rationale="Unsanitized input reaches SQL sink.",
        suggestion=suggestion,
    )


def _make_gt(
    *,
    defect_id: str = "d1",
    file_path: str = "src/app.py",
    line_range: tuple[int, int] = (10, 12),
    category: GoldenKPICategory = "security",
    subcategory: str = "sql_injection",
) -> GroundTruthDefect:
    return GroundTruthDefect(
        defect_id=defect_id,
        file_path=file_path,
        expected_line_range=line_range,
        severity="CRITICAL",
        category=category,
        subcategory=subcategory,
        description="Unsanitized SQL interpolation.",
    )


def test_lines_overlap_with_tolerance_boundaries() -> None:
    assert lines_overlap_with_tolerance(10, 10, 10, 10, tolerance=3) is True
    assert lines_overlap_with_tolerance(7, 7, 10, 12, tolerance=3) is True
    assert lines_overlap_with_tolerance(15, 16, 10, 12, tolerance=3) is True
    assert lines_overlap_with_tolerance(6, 6, 10, 12, tolerance=3) is False
    assert lines_overlap_with_tolerance(16, 17, 10, 12, tolerance=3) is False


def test_match_findings_greedy_one_to_one_and_duplicates_become_fp() -> None:
    gt = [_make_gt(defect_id="d1", line_range=(20, 22))]
    low_conf = _make_finding(candidate_id="c_low", start_line=20, end_line=22, confidence=0.80)
    high_conf = _make_finding(candidate_id="c_high", start_line=21, end_line=21, confidence=0.95)
    wrong_file = _make_finding(
        candidate_id="c_other",
        file_path="src/other.py",
        start_line=20,
        end_line=22,
        confidence=0.99,
    )

    records, unmatched = match_findings_to_ground_truth(
        [low_conf, wrong_file, high_conf],
        gt,
        is_clean=False,
    )
    by_id = {r.candidate_id: r for r in records}
    assert by_id["c_high"].outcome == "TP"
    assert by_id["c_high"].matched_defect_id == "d1"
    assert by_id["c_low"].outcome == "FP"
    assert by_id["c_low"].matched_defect_id is None
    assert by_id["c_other"].outcome == "FP"
    assert unmatched == ()


def test_match_findings_geval_threshold_and_category_mapping() -> None:
    gt = [
        _make_gt(
            defect_id="d_perf",
            file_path="src/worker.py",
            line_range=(30, 32),
            category="performance",
            subcategory="blocking_io_in_async",
        )
    ]
    f1 = _make_finding(
        candidate_id="c1",
        role="logic_performance_auditor",
        file_path="./src/worker.py",
        start_line=33,
        end_line=35,
        category="custom_perf_issue",
        confidence=0.90,
    )
    pairs = find_candidate_gt_pairs([f1], gt, is_clean=False)
    assert len(pairs) == 1

    # GEval < 0.70 rejects match -> FP and unmatched FN.
    records_fail, unmatched_fail = match_findings_to_ground_truth(
        [f1], gt, is_clean=False, geval_scores={("c1", "d_perf"): 0.69}, geval_threshold=0.70
    )
    assert records_fail[0].outcome == "FP"
    assert unmatched_fail == ("d_perf",)

    # GEval >= 0.70 accepts match -> TP.
    records_pass, unmatched_pass = match_findings_to_ground_truth(
        [f1], gt, is_clean=False, geval_scores={("c1", "d_perf"): 0.70}, geval_threshold=0.70
    )
    assert records_pass[0].outcome == "TP"
    assert records_pass[0].geval_score == pytest.approx(0.70)
    assert unmatched_pass == ()


def test_match_findings_clean_pr_always_fp() -> None:
    f1 = _make_finding(candidate_id="c_clean_fp", confidence=0.92)
    records, unmatched = match_findings_to_ground_truth(
        [f1], [], is_clean=True, faithfulness_scores={"c_clean_fp": 0.85}
    )
    assert len(records) == 1
    assert records[0].outcome == "FP"
    assert records[0].faithfulness_score == pytest.approx(0.85)
    assert unmatched == ()
    assert find_candidate_gt_pairs([f1], [], is_clean=True) == []


def test_validate_finding_suggestions_rechecks_tree_sitter() -> None:
    valid_src = "def greet(name: str) -> str:\n    return f'hi {name}'\n"
    head_files = {"src/app.py": valid_src}

    # 0 suggestions -> 1.0 pass rate
    no_sugg = [_make_finding(candidate_id="c0", suggestion=None)]
    assert validate_finding_suggestions(no_sugg, head_files) == (0, 0, 1.0)

    good_sugg = _make_finding(
        candidate_id="c1",
        start_line=2,
        end_line=2,
        suggestion=CodeSuggestion(
            start_line=2,
            end_line=2,
            replacement_code="    return f'hello {name}'",
        ),
    )
    bad_sugg = _make_finding(
        candidate_id="c2",
        start_line=2,
        end_line=2,
        suggestion=CodeSuggestion(
            start_line=2,
            end_line=2,
            replacement_code="    return (broken syntax",
        ),
    )
    missing_file_sugg = _make_finding(
        candidate_id="c3",
        file_path="src/missing.py",
        start_line=1,
        end_line=1,
        suggestion=CodeSuggestion(start_line=1, end_line=1, replacement_code="x = 1"),
    )

    valid_cnt, total_cnt, rate = validate_finding_suggestions(
        [good_sugg, bad_sugg, missing_file_sugg], head_files
    )
    assert valid_cnt == 1
    assert total_cnt == 3
    assert rate == pytest.approx(1.0 / 3.0)


def test_zero_division_kpi_formulas() -> None:
    assert compute_precision(0, 0, 0) == 1.0
    assert compute_precision(0, 0, 2) == 0.0
    assert compute_precision(8, 2, 1) == pytest.approx(0.8)

    assert compute_recall(0, 0, 0) == 1.0
    assert compute_recall(0, 1, 0) == 0.0
    assert compute_recall(3, 0, 1) == pytest.approx(0.75)

    assert compute_f1(0.0, 0.0) == 0.0
    assert compute_f1(0.8, 0.8) == pytest.approx(0.8)

    assert compute_token_reduction(0, 100) == 0.0
    assert compute_token_reduction(1000, 400) == pytest.approx(0.6)
    assert compute_token_reduction(100, 150) == pytest.approx(-0.5)


def test_deterministic_fp_and_fn_mismatch_reasons() -> None:
    gt_sec = _make_gt(defect_id="d_sec", file_path="src/app.py", line_range=(10, 12))
    gt_perf = _make_gt(
        defect_id="d_perf",
        file_path="src/worker.py",
        line_range=(40, 42),
        category="performance",
        subcategory="n_plus_one",
    )

    f_tp = _make_finding(candidate_id="c_tp", start_line=10, end_line=12, confidence=0.98)
    f_dup = _make_finding(candidate_id="c_dup", start_line=11, end_line=11, confidence=0.92)
    f_cat = _make_finding(
        candidate_id="c_cat",
        role="logic_performance_auditor",
        file_path="src/app.py",
        start_line=10,
        end_line=12,
        category="latency",
        confidence=0.89,
    )
    f_line = _make_finding(
        candidate_id="c_line",
        file_path="src/app.py",
        start_line=80,
        end_line=82,
        confidence=0.88,
    )
    f_file = _make_finding(
        candidate_id="c_file",
        file_path="src/other.py",
        start_line=10,
        end_line=12,
        confidence=0.87,
    )
    f_judge_err = _make_finding(
        candidate_id="c_err",
        role="logic_performance_auditor",
        file_path="src/worker.py",
        start_line=40,
        end_line=42,
        category="n_plus_one",
        confidence=0.95,
    )

    records, unmatched = match_findings_to_ground_truth(
        [f_tp, f_dup, f_cat, f_line, f_file, f_judge_err],
        [gt_sec, gt_perf],
        is_clean=False,
        geval_scores={("c_tp", "d_sec"): 0.90, ("c_err", "d_perf"): None},
    )
    by_id = {r.candidate_id: r for r in records}
    assert by_id["c_tp"].outcome == "TP"
    assert by_id["c_tp"].mismatch_reason is None
    assert by_id["c_dup"].mismatch_reason == "duplicate_of_matched_defect"
    assert (
        by_id["c_cat"].mismatch_reason == "category_mismatch (got=performance, expected=security)"
    )
    assert by_id["c_line"].mismatch_reason == "line_range_mismatch"
    assert by_id["c_file"].mismatch_reason == "unmatched_file_or_no_gt"
    assert by_id["c_err"].mismatch_reason == "judge_error"
    assert unmatched == ("d_perf",)

    fn_reasons = classify_fn_reasons(
        [f_tp],
        [gt_sec, gt_perf],
        unmatched,
    )
    assert fn_reasons == {"d_perf": "defect_not_detected"}
    assert classify_fn_reasons([], [gt_sec], ("d_sec",)) == {"d_sec": "no_findings_emitted"}
    assert classify_fn_reasons([f_line], [gt_sec], ("d_sec",)) == {
        "d_sec": "finding_in_same_file_wrong_line_or_category"
    }

    geval_fail, _ = match_findings_to_ground_truth(
        [f_tp], [gt_sec], is_clean=False, geval_scores={("c_tp", "d_sec"): 0.50}
    )
    assert geval_fail[0].mismatch_reason == "geval_below_threshold (0.50 < 0.70)"

    clean_records, _ = match_findings_to_ground_truth([f_tp], [], is_clean=True)
    assert clean_records[0].mismatch_reason == "clean_pr_false_positive"


def test_aggregate_benchmark_metrics_live_vs_cassette_latency() -> None:
    pr_rows = [
        PRBenchmarkResult(
            pr_id="py_01",
            language="python",
            is_clean=False,
            tp=1,
            fp=0,
            fn=0,
            baseline_tokens=1000,
            codesight_tokens=400,
            valid_suggestions=1,
            total_suggestions=1,
            e2e_latency_seconds=4.0,
            mean_faithfulness=0.9,
        ),
        PRBenchmarkResult(
            pr_id="py_11",
            language="python",
            is_clean=True,
            tp=0,
            fp=1,
            fn=0,
            baseline_tokens=500,
            codesight_tokens=200,
            valid_suggestions=0,
            total_suggestions=0,
            e2e_latency_seconds=6.0,
            mean_faithfulness=None,
        ),
    ]

    live_agg = aggregate_benchmark_metrics(pr_rows, mode="live")
    assert live_agg.precision == pytest.approx(0.5)
    assert live_agg.recall == pytest.approx(1.0)
    assert live_agg.clean_pr_fp_rate == pytest.approx(1.0)
    assert live_agg.suggestion_syntax_pass_rate == pytest.approx(1.0)
    assert live_agg.token_reduction == pytest.approx(0.6)
    assert live_agg.avg_e2e_latency_seconds == pytest.approx(5.0)
    assert live_agg.p95_e2e_latency_seconds == pytest.approx(6.0)

    cassette_agg = aggregate_benchmark_metrics(pr_rows, mode="cassette")
    assert cassette_agg.avg_e2e_latency_seconds is None
    assert cassette_agg.p95_e2e_latency_seconds is None


def test_map_runtime_category_maps_breaking_contract_labels_to_correctness() -> None:
    assert map_runtime_category("Signature Change", "logic_performance_auditor") == "correctness"
    assert map_runtime_category("API_BREAKING_CHANGE", "logic_performance_auditor") == "correctness"
    assert map_runtime_category("contract_mismatch", "logic_performance_auditor") == "correctness"
    assert (
        map_runtime_category("broken_caller_contract", "logic_performance_auditor") == "correctness"
    )
    assert map_runtime_category("interface_mismatch", "logic_performance_auditor") == "correctness"
