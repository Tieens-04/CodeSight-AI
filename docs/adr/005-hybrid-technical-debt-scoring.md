# ADR-005: Deterministic Hybrid Technical Debt Score (`0–100`), Smart Gate & 7d SHA Cache

## Status

Accepted — 2026-12-04

## Context

Pure LLM-assigned quality scores ("rate this PR 1–10") fluctuate across runs, cannot power reliable CI merge gates, and ignore objective structural signals like cyclomatic complexity spikes or missing unit test companions. CodeSight-AI needs a reproducible `0–100` Technical Debt Score, a configurable non-blocking/blocking PR gate, and deterministic caching that skips redundant LLM calls on unchanged files without violating `NFR-3`.

## Considered Alternatives

1. **LLM-generated holistic quality score:**
   - *Rejected*: Non-deterministic across identical diffs and susceptible to prompt anchoring bias.
2. **Uncapped additive penalties across findings and complexity:**
   - *Rejected*: A single noisy PR with many `INFO` hints or generated code could collapse the score to `0` and mask actual `CRITICAL` regressions.
3. **Bounded `Decimal` hybrid formula (`70/20/15` caps) + `SmartGateDecision` + 7-day `RedisBlobSHACache`:**
   - *Chosen*: Deterministic to the exact integer regardless of finding order, directly tied to `.codesight.yaml`, and cacheable per `(repo_id, blob_sha, config_hash)`.

## Decision & Implementation Pointers

`TechnicalDebtScorer` (`src/codesight/scoring/debt_scorer.py`) computes the PR health score from three bounded penalty components using `Decimal` arithmetic:

```mermaid
flowchart LR
    F["Verified Findings (CRITICAL=25, WARNING=10, INFO=2 * conf)"] -->|"cap 70"| Sum["100 - Findings - Complexity - Untested"]
    C["AST Complexity (1.5 * net_delta_cc + 3 * high_cc_count)"] -->|"cap 20"| Sum
    T["Missing Test Companion"] -->|"15 if untested else 0"| Sum
    Sum -->|"ROUND_HALF_UP clamp [0, 100]"| Gate["evaluate_smart_quality_gate (.codesight.yaml)"]
    Gate -->|"CRITICAL > 0 or score < min_debt_score"| Action["REQUEST_CHANGES or COMMENT"]
    Gate -->|"Pass"| Pass["COMMENT + Check Run: success"]
```

- **Hybrid Formula (`src/codesight/scoring/debt_scorer.py`)**:
  - `SEVERITY_WEIGHTS`: `CRITICAL = 25`, `WARNING = 10`, `INFO = 2` (multiplied by finding `confidence` in `Decimal`, capped at `MAX_FINDINGS_PENALTY = 70`).
  - Complexity penalty: `1.5 * max(0, net_delta_cc) + 3 * max(0, high_cc_count)` capped at `MAX_COMPLEXITY_PENALTY = 20`.
  - Untested penalty: `UNTESTED_PENALTY = 15` when `detect_missing_test_companion` flags added source logic without companion test changes.
- **Smart Quality Gate (`src/codesight/scoring/report_composer.py`)**:
  - `evaluate_smart_quality_gate` compares `breakdown.critical_count` and `breakdown.score < repo_config.min_debt_score` (`default=60`), emitting `REQUEST_CHANGES` (`failure`) or `COMMENT` (`neutral`/`failure`) with automatic `422` self-review fallback.
- **7-Day `NFR-3` Blob SHA Cache (`src/codesight/worker/sha_cache.py`)**:
  - Keys `file_review:{repo_id}:{blob_sha}:{config_hash}:{scope_digest}` (`DEFAULT_SHA_CACHE_TTL_SECONDS = 604_800`; falling back to the 4-segment `file_review:{repo_id}:{blob_sha}:{config_hash}` form only when `file_path`, `patch_fingerprint`, and non-default `context_mode` are omitted) on full 40/64-hex Git `blob_sha` plus zero-code `compute_patch_fingerprint`, storing `VerifiedFinding` metadata only and skipping writes on degraded RAG or truncated batches.

## Consequences & Quantitative Evidence

- **Deterministic Scoring**: Identical verified findings and AST deltas produce the exact same integer score (`0–100`) regardless of parallel LLM task completion order (`Decimal` accumulation avoids float drift).
- **Low-Noise Review UX**: `INFO` findings collapse into `<details>` blocks in the PR summary while `CRITICAL` findings and `min_debt_score` breaches drive deterministic GitHub Check Run conclusions (`/radar` trend telemetry).
