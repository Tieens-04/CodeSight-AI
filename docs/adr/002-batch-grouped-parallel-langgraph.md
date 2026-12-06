# ADR-002: Batch-Grouped Parallel `LangGraph` for Quota & `< 25s` Latency SLA

## Status

Accepted — 2026-12-04

## Context

Naive multi-agent PR reviewers invoke an LLM separately per file and per review dimension (`N files * M agents`), causing quadratic quota burn on Google AI Studio Free Tier RPM limits, prompt overhead duplication, and multi-round sequential latency overhead. CodeSight-AI targets **`< 25s` E2E review latency** while keeping LLM call count and rate-limit failures near zero.

## Considered Alternatives

1. **Per-file sequential or fan-out LLM calls (`2N + 1` calls per PR):**
   - *Rejected*: Exhausts Free Tier RPM quotas on multi-file PRs and triggers cascading `429` exponential backoff delays.
2. **Monolithic single-prompt reviewer (1 call for security + performance + critic):**
   - *Rejected*: Conflates security and architecture personas, degrades recall, and removes independent critic hallucination filtering.
3. **Batch-Grouped Parallel `LangGraph` with dual-mode `single_batch` / `Send()` Map-Reduce and loop-shared concurrency cap:**
   - *Chosen*: Runs specialized `security_auditor` and `logic_performance_auditor` in parallel per token-bounded batch, followed by a deterministic + LLM `critic_agent`.

## Decision & Implementation Pointers

`ReviewGraphConfig` (`src/codesight/agents/graph.py`) packs files into token-bounded batches (`DEFAULT_BATCH_DIFF_TOKEN_LIMIT = 12_000`, `DEFAULT_MAX_REQUEST_TOKENS = 24_000`, `max_batches = 5`) and routes dynamically:

```mermaid
flowchart TD
    CB["ContextBuilder (Zero-LLM)"] -->|"1 batch"| SB["Parallel Auditors (2 calls)"]
    CB -->|"2..5 batches via Send()"| MR["Map-Reduce Parallel Auditors"]
    SB --> Merge["Merge & Deduplicate Drafts"]
    MR --> Merge
    Merge --> Critic["Critic Agent (min_conf=0.90) + Tree-sitter Guard"]
    Critic --> Scorer["TechnicalDebtScorer & Smart Gate"]
```

- **~3 LLM Calls for Standard PRs (`src/codesight/agents/graph.py`)**:
  - When a PR fits within `DEFAULT_BATCH_DIFF_TOKEN_LIMIT`, `single_batch` invokes `security_auditor` and `logic_performance_auditor` concurrently (`2` calls) plus `critic_agent` (`1` call) = **`3` LLM calls total**. Large PRs fan out via LangGraph `Send()` up to `max_batches = 5`.
- **Per-Loop Shared Quota & SLA Deadline (`src/codesight/agents/llm_factory.py`)**:
  - `_SHARED_LOOP_SEMAPHORES` (`WeakKeyDictionary`) enforces `DEFAULT_LLM_MAX_CONCURRENCY = 3` across all concurrent LangGraph nodes sharing an event loop.
  - `bind_pr_sla_deadline` propagates a monotonic deadline (`22.0s` budget) via `contextvars` so retries fail fast rather than exceeding the `< 25s` SLA.
- **3-Stage Latency Overlap (`src/codesight/worker/ai_review_pipeline.py`)**:
  - `start_early_architecture_docs_task` dispatches architecture-doc embedding + Qdrant gRPC search concurrently with `_fetch_file_sources_in_ram` and `_resolve_ast_contexts` (`asyncio.to_thread`), while `DeferredTelemetryHandle` flushes Langfuse traces after PR comment publication.

## Consequences & Quantitative Evidence

- **Measured Live Benchmark (`evals/results/latest_benchmark.json`)**: `19.69s` average in-memory graph latency across `24` Golden PRs (`< 25.0s` gate PASS), `0` judge errors, and `89.47%` precision (`TP=17, FP=2, FN=3`).
- **Trade-off**: Capping PR scope at `max_batches = 5` and `40` risk-ranked files requires summarizing unreviewed overflow files in the PR report (`report_composer.py`) rather than silently dropping them.
