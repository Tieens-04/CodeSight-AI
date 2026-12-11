"""Mechanical gate checker for CodeSight-AI benchmark results (`evals/results/latest_benchmark.json`)."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token!r}")


def _parse_finite_float(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    return val if math.isfinite(val) else None


def evaluate_report(report: dict[str, Any], require_live: bool = False) -> list[str]:
    errors: list[str] = []
    mode = report.get("mode")
    pr_count = report.get("golden_pr_count", 0)
    clean_count = report.get("clean_pr_count", 0)
    raw_metrics = report.get("metrics")
    metrics: dict[str, Any] = raw_metrics if isinstance(raw_metrics, dict) else {}

    valid_pr_count: int | None = None
    if isinstance(pr_count, bool) or not isinstance(pr_count, int) or pr_count < 24:
        errors.append(f"`golden_pr_count` is {pr_count!r} (minimum required: 24 Golden PRs).")
    else:
        valid_pr_count = pr_count

    valid_clean_count: int | None = None
    if isinstance(clean_count, bool) or not isinstance(clean_count, int) or clean_count < 4:
        errors.append(
            f"`clean_pr_count` is {clean_count!r} (minimum required: 4 zero-defect PRs to guard FP)."
        )
    else:
        valid_clean_count = clean_count

    per_pr = report.get("per_pr")
    if per_pr is None:
        if require_live:
            errors.append("`per_pr` is required for live sign-off (must be a non-empty list).")
    elif not isinstance(per_pr, list) or len(per_pr) == 0:
        errors.append("`per_pr` must be a non-empty list of per-PR evaluation rows.")
    else:
        invalid_rows = 0
        invalid_id_rows = 0
        unique_pr_ids: set[str] = set()
        duplicate_ids: list[str] = []
        py_count = 0
        ts_count = 0
        clean_rows = 0
        for row in per_pr:
            if not isinstance(row, dict):
                invalid_rows += 1
                continue
            pr_id = row.get("pr_id")
            if not isinstance(pr_id, str) or not pr_id.strip():
                invalid_id_rows += 1
            elif pr_id in unique_pr_ids:
                duplicate_ids.append(pr_id)
            else:
                unique_pr_ids.add(pr_id)
            lang = row.get("language")
            if lang == "python":
                py_count += 1
            elif lang == "typescript":
                ts_count += 1
            if row.get("is_clean") is True:
                clean_rows += 1

        if invalid_rows:
            errors.append(f"`per_pr` contains {invalid_rows} non-object row(s).")
        if invalid_id_rows:
            errors.append(f"`per_pr` has {invalid_id_rows} row(s) missing non-empty `pr_id`.")
        if duplicate_ids:
            errors.append(f"`per_pr` contains duplicate `pr_id` value(s): {', '.join(duplicate_ids[:5])}.")
        if len(unique_pr_ids) < 24:
            errors.append(f"`per_pr` has {len(unique_pr_ids)} unique `pr_id` row(s) (minimum required: 24).")
        if valid_pr_count is not None and len(unique_pr_ids) != valid_pr_count:
            errors.append(
                f"`per_pr` unique `pr_id` count ({len(unique_pr_ids)}) != `golden_pr_count` ({valid_pr_count})."
            )
        if py_count < 12:
            errors.append(f"`per_pr` has {py_count} Python PRs (minimum required: 12).")
        if ts_count < 12:
            errors.append(f"`per_pr` has {ts_count} TypeScript PRs (minimum required: 12).")
        if clean_rows < 4:
            errors.append(f"`per_pr` has {clean_rows} `is_clean` PR(s) (minimum required: 4).")
        if valid_clean_count is not None and clean_rows != valid_clean_count:
            errors.append(
                f"`per_pr` `is_clean` row count ({clean_rows}) != `clean_pr_count` ({valid_clean_count})."
            )

    if require_live and mode != "live":
        errors.append(f"Latency/release sign-off requires `mode == 'live'`, got {mode!r} (mock/cassette ineligible).")

    raw_precision = metrics.get("precision")
    precision = _parse_finite_float(raw_precision)
    if precision is None:
        errors.append(f"Precision is {raw_precision!r} (requires finite number >= 85.00%).")
    elif precision < 0.85:
        errors.append(f"Precision {precision:.2%} < 85.00% target.")

    raw_syntax = metrics.get("suggestion_syntax_pass_rate")
    syntax_rate = _parse_finite_float(raw_syntax)
    if syntax_rate is None:
        errors.append(f"Suggestion Syntax Pass Rate is {raw_syntax!r} (requires finite number >= 100.00%).")
    elif syntax_rate < 1.0:
        errors.append(f"Suggestion Syntax Pass Rate {syntax_rate:.2%} < 100.00% target.")

    if require_live or "total_suggestions" in metrics:
        raw_total = metrics.get("total_suggestions")
        if isinstance(raw_total, bool) or not isinstance(raw_total, int) or raw_total <= 0:
            errors.append(
                f"`total_suggestions` is {raw_total!r} (must be > 0 so 100% syntax pass cannot be trivially achieved)."
            )

    raw_token_red = metrics.get("token_reduction")
    token_red = _parse_finite_float(raw_token_red)
    if token_red is None:
        errors.append(f"Token Reduction is {raw_token_red!r} (requires finite number >= 40.00%).")
    elif token_red < 0.40:
        errors.append(f"Token Reduction {token_red:.2%} < 40.00% target.")

    raw_lat = metrics.get("avg_e2e_latency_seconds")
    avg_lat = _parse_finite_float(raw_lat)
    if mode == "live" or require_live:
        if avg_lat is None:
            errors.append(
                f"Average E2E Latency is {raw_lat!r} (requires finite numeric live latency `< 25.0s` (> 0s))."
            )
        elif avg_lat >= 25.0 or avg_lat <= 0.0:
            errors.append(f"Average E2E Latency {avg_lat:.2f}s violates `< 25.0s` (> 0s) live SLA.")
    elif raw_lat is not None and avg_lat is None:
        errors.append(f"Average E2E Latency is {raw_lat!r} (must be finite numeric or null).")

    return errors


def _make_per_pr(py: int = 12, ts: int = 12, clean: int = 4) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for idx in range(py):
        rows.append({"pr_id": f"py_{idx + 1:02d}", "language": "python", "is_clean": False})
    for idx in range(ts):
        rows.append({"pr_id": f"ts_{idx + 1:02d}", "language": "typescript", "is_clean": False})
    for idx in range(min(clean, len(rows))):
        rows[idx]["is_clean"] = True
    return rows


def run_self_test() -> int:
    valid_live = {
        "mode": "live",
        "golden_pr_count": 24,
        "clean_pr_count": 4,
        "per_pr": _make_per_pr(),
        "metrics": {
            "precision": 0.88,
            "suggestion_syntax_pass_rate": 1.0,
            "total_suggestions": 17,
            "token_reduction": 0.51,
            "avg_e2e_latency_seconds": 17.6,
        },
    }
    assert evaluate_report(valid_live, require_live=True) == []

    mocked_cheat = {
        "mode": "cassette",
        "golden_pr_count": 24,
        "clean_pr_count": 4,
        "per_pr": _make_per_pr(),
        "metrics": {
            "precision": 0.90,
            "suggestion_syntax_pass_rate": 1.0,
            "total_suggestions": 17,
            "token_reduction": 0.55,
            "avg_e2e_latency_seconds": 0.4,
        },
    }
    assert evaluate_report(mocked_cheat, require_live=False) == []
    cheat_errs = evaluate_report(mocked_cheat, require_live=True)
    assert len(cheat_errs) == 1 and "live" in cheat_errs[0]

    weak_metrics = {
        "mode": "live",
        "golden_pr_count": 10,
        "clean_pr_count": 0,
        "per_pr": _make_per_pr(),
        "metrics": {
            "precision": 0.80,
            "suggestion_syntax_pass_rate": 0.95,
            "total_suggestions": 17,
            "token_reduction": 0.35,
            "avg_e2e_latency_seconds": 28.2,
        },
    }
    weak_errs = evaluate_report(weak_metrics, require_live=True)
    assert len(weak_errs) >= 6

    cassette_null_lat = {
        "mode": "cassette",
        "golden_pr_count": 24,
        "clean_pr_count": 4,
        "per_pr": _make_per_pr(),
        "metrics": {
            "precision": 0.90,
            "suggestion_syntax_pass_rate": 1.0,
            "total_suggestions": 10,
            "token_reduction": 0.55,
            "avg_e2e_latency_seconds": None,
        },
    }
    assert evaluate_report(cassette_null_lat, require_live=False) == []
    null_lat_errs = evaluate_report(cassette_null_lat, require_live=True)
    assert any("live" in err for err in null_lat_errs)
    assert any("Average E2E Latency" in err for err in null_lat_errs)

    imbalanced_report = {
        **valid_live,
        "per_pr": _make_per_pr(py=14, ts=10, clean=4),
    }
    imbalanced_errs = evaluate_report(imbalanced_report, require_live=True)
    assert len(imbalanced_errs) == 1 and "TypeScript" in imbalanced_errs[0]

    assert evaluate_report(valid_live, require_live=True) == []

    zero_suggestion_report = {
        **valid_live,
        "metrics": {
            **valid_live["metrics"],
            "total_suggestions": 0,
            "suggestion_syntax_pass_rate": 1.0,
        },
    }
    zero_sugg_errs = evaluate_report(zero_suggestion_report, require_live=True)
    assert len(zero_sugg_errs) == 1 and "total_suggestions" in zero_sugg_errs[0]

    for bad_num in (float("nan"), float("inf"), float("-inf")):
        for metric_key in (
            "precision",
            "suggestion_syntax_pass_rate",
            "token_reduction",
            "avg_e2e_latency_seconds",
        ):
            bad_report = {
                **valid_live,
                "metrics": {**valid_live["metrics"], metric_key: bad_num},
            }
            assert evaluate_report(bad_report, require_live=False), f"Expected {metric_key}={bad_num} to fail (non-live)"
            assert evaluate_report(bad_report, require_live=True), f"Expected {metric_key}={bad_num} to fail (live)"

    for bad_json_literal in ("NaN", "Infinity", "-Infinity"):
        try:
            json.loads(f'{{"precision": {bad_json_literal}}}', parse_constant=_reject_non_finite_constant)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected parse_constant to reject {bad_json_literal}")

    missing_per_pr = {k: v for k, v in valid_live.items() if k != "per_pr"}
    assert any("per_pr" in e for e in evaluate_report(missing_per_pr, require_live=True))

    missing_suggestions = {
        **valid_live,
        "metrics": {k: v for k, v in valid_live["metrics"].items() if k != "total_suggestions"},
    }
    assert any("total_suggestions" in e for e in evaluate_report(missing_suggestions, require_live=True))

    dup_prs = _make_per_pr()
    dup_prs[-1]["pr_id"] = dup_prs[0]["pr_id"]
    dup_errs = evaluate_report({**valid_live, "per_pr": dup_prs}, require_live=True)
    assert any("duplicate" in e.lower() or "pr_id" in e for e in dup_errs)

    too_few_clean = {**valid_live, "per_pr": _make_per_pr(py=12, ts=12, clean=2)}
    clean_errs = evaluate_report(too_few_clean, require_live=True)
    assert any("is_clean" in e for e in clean_errs)

    print("[PASS] codesight-kpi-benchmark self-test passed (live gate, cassette anti-cheat, finite/per_pr checks).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify CodeSight-AI benchmark KPI gates.")
    parser.add_argument("--self-test", action="store_true", help="Run built-in assertions")
    parser.add_argument("--report", type=Path, help="Path to benchmark JSON report")
    parser.add_argument("--require-live", action="store_true", help="Require `mode == 'live'` for latency sign-off")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()
    if not args.report or not args.report.exists():
        print(f"[FAIL] Benchmark report not found: {args.report}")
        return 1

    try:
        data = json.loads(
            args.report.read_text(encoding="utf-8"),
            parse_constant=_reject_non_finite_constant,
        )
    except ValueError as exc:
        print(f"[FAIL] Invalid benchmark JSON report: {exc}")
        return 1
    if not isinstance(data, dict):
        print("[FAIL] Benchmark JSON report must be a JSON object.")
        return 1

    errors = evaluate_report(data, require_live=args.require_live)
    if errors:
        print("[FAIL] Benchmark KPI gate check failed:")
        for err in errors:
            print(f"  - {err}")
        return 1

    print("[PASS] All CodeSight-AI KPI gates satisfied.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
