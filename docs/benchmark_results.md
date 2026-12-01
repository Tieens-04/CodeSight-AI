# CodeSight-AI Benchmark Results (`CA-24`)

- **Run ID (`UTC`)**: `2026-12-01T08:42:37Z`
- **Mode**: `live`
- **Commit SHA**: `3660966`
- **Models**: Auditor=`gemini-3.1-flash-lite`, Critic=`gemini-3.1-flash-lite`, Judge=`gemini-3.1-flash-lite`
- **Critic Min Confidence**: `0.90`
- **Dataset**: `24` Golden PRs (`4` clean)
- **Methodology Note**: Graph latency covers in-memory `run_pr_review_graph()` (excluding webhook/Celery/GitHub/Qdrant network I/O); auxiliary context uses the in-memory AST retriever instead of live Qdrant `rag/retriever.py`.

## 1. KPI Release Gate Summary

| KPI | Measured | Target Gate | Status |
| :--- | ---: | :--- | :--- |
| **Precision** (`min_conf=0.90`) | 89.47% | `>= 85.00%` | PASS |
| **Recall** | 85.00% | Diagnostic | TP=17, FN=3 |
| **F1-Score** | 87.18% | Diagnostic | FP=2 |
| **Clean PR False Positive Rate** | 0.00% | Lower is better | Clean PRs |
| **Suggestion Syntax Pass Rate** | 100.00% (17/17) | `== 100.00%` | PASS |
| **Token Reduction (Context Payload)** | 56.47% (12,189 payload vs 27,999 baseline; LLM input=70,043) | `>= 40.00%` | PASS |
| **Mean Faithfulness** | 0.9895 | DeepEval RAG/AST | judge_errors=0 |
| **Avg Graph Latency (live, in-memory)** | 19.6921s | `< 25.0s` | PASS |
| **P95 Graph Latency (live, in-memory)** | 30.2625s | Diagnostic | - |

## 2. Per-PR Breakdown

| PR ID | Lang | Clean | TP | FP | FN | Baseline Tok | CodeSight Tok | Syntax Valid | Graph Latency (s) | Faithfulness |
| :--- | :--- | :---: | ---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: |
| `py_01` | python | No | 1 | 0 | 0 | 647 | 469 | 1/1 | 14.63 | 1.00 |
| `py_02` | python | No | 1 | 0 | 0 | 728 | 350 | 1/1 | 24.63 | 1.00 |
| `py_03` | python | No | 1 | 0 | 0 | 740 | 416 | 1/1 | 14.11 | 1.00 |
| `py_04` | python | No | 1 | 0 | 0 | 678 | 379 | 1/1 | 17.27 | 1.00 |
| `py_05` | python | No | 1 | 0 | 0 | 666 | 490 | 1/1 | 30.26 | 1.00 |
| `py_06` | python | No | 1 | 0 | 0 | 626 | 439 | 1/1 | 26.30 | 1.00 |
| `py_07` | python | No | 1 | 0 | 0 | 675 | 745 | 1/1 | 21.47 | 1.00 |
| `py_08` | python | No | 0 | 0 | 1 | 623 | 614 | 0/0 | 22.77 | N/A |
| `py_09` | python | No | 1 | 0 | 0 | 2627 | 334 | 1/1 | 16.90 | 1.00 |
| `py_10` | python | No | 1 | 0 | 0 | 3607 | 462 | 1/1 | 21.27 | 1.00 |
| `py_11` | python | Yes | 0 | 0 | 0 | 675 | 875 | 0/0 | 7.54 | N/A |
| `py_12` | python | Yes | 0 | 0 | 0 | 643 | 190 | 0/0 | 11.77 | N/A |
| `ts_01` | typescript | No | 1 | 0 | 0 | 614 | 590 | 1/1 | 19.09 | 1.00 |
| `ts_02` | typescript | No | 1 | 0 | 0 | 646 | 276 | 0/0 | 22.15 | 1.00 |
| `ts_03` | typescript | No | 1 | 0 | 0 | 620 | 254 | 1/1 | 21.66 | 1.00 |
| `ts_04` | typescript | No | 1 | 0 | 0 | 632 | 457 | 1/1 | 15.16 | 1.00 |
| `ts_05` | typescript | No | 1 | 0 | 0 | 628 | 623 | 1/1 | 14.21 | 1.00 |
| `ts_06` | typescript | No | 1 | 0 | 0 | 623 | 536 | 1/1 | 25.66 | 1.00 |
| `ts_07` | typescript | No | 0 | 1 | 1 | 636 | 692 | 1/1 | 21.73 | 1.00 |
| `ts_08` | typescript | No | 1 | 0 | 0 | 890 | 1056 | 0/0 | 14.55 | 1.00 |
| `ts_09` | typescript | No | 0 | 1 | 1 | 2776 | 532 | 1/1 | 14.30 | 1.00 |
| `ts_10` | typescript | No | 1 | 0 | 0 | 5690 | 484 | 1/1 | 14.21 | 0.80 |
| `ts_11` | typescript | Yes | 0 | 0 | 0 | 675 | 661 | 0/0 | 52.76 | N/A |
| `ts_12` | typescript | Yes | 0 | 0 | 0 | 634 | 265 | 0/0 | 8.20 | N/A |

## 3. False Positive & False Negative Analysis

### False Positives
- **`ts_07`** `src/lib/pricingClient.ts:L36-L42` (`IDOR/Missing Authorization`, conf=0.90, reason=`category_mismatch (got=security, expected=correctness)`)
- **`ts_09`** `src/billing/ledgerFormat.ts:L17-L28` (`Signature Change`, conf=1.00, reason=`category_mismatch (got=performance, expected=correctness)`)

### False Negatives
- **`py_08`** unmatched ground-truth `py_08_d1` (reason=`no_findings_emitted`)
- **`ts_07`** unmatched ground-truth `ts_07_d1` (reason=`finding_in_same_file_wrong_line_or_category`)
- **`ts_09`** unmatched ground-truth `ts_09_d1` (reason=`finding_in_same_file_wrong_line_or_category`)
