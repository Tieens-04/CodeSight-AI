# Architecture Decision Records (ADRs)

This directory documents the core architectural decisions behind **CodeSight-AI**, following the **MADR** (Markdown Architectural Decision Records) format. Each record captures the problem context, rejected alternatives with trade-offs, exact implementation pointers in `src/codesight/`, and measured production/benchmark impact.

| ADR | Decision | Key Invariant / Target | Status |
| :--- | :--- | :--- | :--- |
| [ADR-001](001-zero-code-qdrant-persistence.md) | Zero-Code Persistence on Qdrant via Git `blob_sha` Pointers | `NFR-3`: `0` raw source bytes stored on disk, DB, Qdrant, or telemetry | Accepted |
| [ADR-002](002-batch-grouped-parallel-langgraph.md) | Batch-Grouped Parallel `LangGraph` & Loop-Shared Quota Guard | `< 25s` E2E SLA (`19.69s` avg), ~3 LLM calls per standard PR | Accepted |
| [ADR-003](003-hybrid-graph-lite-code-rag.md) | Hybrid Graph-Lite (`called_symbols` Index) + Dense Architecture RAG | `56.47%` token reduction, `0.9895` DeepEval faithfulness | Accepted |
| [ADR-004](004-zero-422-and-treesitter-suggestion-guard.md) | `RIGHT`-Side Hunk Coordinate Guard & RAM `tree-sitter` Suggestion Validator | `0` GitHub `HTTP 422` errors, `100.00%` (`17/17`) suggestion syntax pass | Accepted |
| [ADR-005](005-hybrid-technical-debt-scoring.md) | Deterministic Hybrid Technical Debt Formula (`0–100`), Smart Gate & 7d SHA Cache | Reproducible `Decimal` scoring + 7-day `NFR-3` file cache | Accepted |

## Cross-Cutting Verification

Every invariant documented above is continuously enforced by automated checks in [the CI workflow](../../.github/workflows/ci.yml):
- `audit_qdrant_zerocode.py --self-test` verifies the reference Qdrant audit script, while `pytest-and-coverage` enforces runtime `ZeroCodeViolationError` allowlists and live Qdrant disk-storage canary scans (`ADR-001`).
- `validate_diff_and_payload.py --self-test` verifies the reference diff/payload validator script, while `pytest-and-coverage` enforces runtime `RIGHT`-side hunk mapping and RAM `tree-sitter` suggestion validation on `src/codesight` (`ADR-004`).
- `check_kpi_gates.py --report evals/results/latest_benchmark.json --require-live` verifies all `DeepEval` benchmark gates (`ADR-002`, `ADR-003`, `ADR-004`).
