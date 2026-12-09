# ADR-001: Zero-Code Persistence on Qdrant via Git `blob_sha` Pointers (`NFR-3`)

## Status

Accepted — 2026-12-04

## Context

Enterprise engineering teams reject AI code review bots that mirror proprietary source code into external vector databases, local disk clones, or observability logs. Storing raw source chunks in Qdrant creates a shadow copy of customer IP that drifts out of sync with Git history and widens breach blast radius. CodeSight-AI must deliver cross-file AST and semantic context while guaranteeing **`NFR-3` Zero-Code Persistence** across Qdrant payloads, PostgreSQL, Redis, disk, and telemetry spans.

## Considered Alternatives

1. **Store raw source code snippets inside Qdrant payloads (standard RAG):**
   - *Rejected*: Violates `NFR-3`, duplicates proprietary source code at rest, and leaks stale code when branches advance.
2. **Maintain persistent `git clone` workspaces on worker local disk:**
   - *Rejected*: Risks leaking customer code across ephemeral Celery tasks and creates disk I/O contention and cleanup race conditions.
3. **Store only AST structural metadata + Git `blob_sha` pointers in Qdrant, hydrating exact line ranges into RAM on demand:**
   - *Chosen*: Enforces zero source persistence at rest while resolving fresh, exact-commit code slices in memory.

## Decision & Implementation Pointers

CodeSight-AI stores **vectors + structural AST metadata only** in Qdrant and fetches exact source slices into RAM via the GitHub Git Blobs / Contents API at review time:

```mermaid
flowchart LR
    Repo["GitHub Repo (head_sha / blob_sha)"] -->|"RAM Blob Fetch (<= 512 KiB)"| RAM["In-Memory Buffer (blob_fetcher.py)"]
    RAM -->|"tree-sitter AST"| Meta["Metadata Allowlist (rag/models.py)"]
    Meta -->|"768-dim Vector + Pointers Only"| Qdrant["Qdrant (gRPC :6334)"]
    Qdrant -->|"file_path, blob_sha, start_line, end_line"| Slicer["RAM Line Slicer"]
    RAM --> Slicer
    Slicer -->|"Bounded Slice -> Prompt"| LLM["LangGraph Auditors"]
```

- **Strict Payload Allowlist & Forbidden Key Denylist (`src/codesight/rag/models.py`)**:
  - `ALLOWED_PAYLOAD_KEYS` restricts Qdrant payloads to `repo_id`, `repo_full_name`, `file_path`, `blob_sha`, `chunk_type`, `language`, `symbol_name`, `symbol_kind`, `start_line`, `end_line`, `signature`, `called_symbols`, `imports`, `cyclomatic_complexity`, and `indexed_at`.
  - `FORBIDDEN_PAYLOAD_KEYS` (`code`, `raw_code`, `source`, `content`, `body`, `text`, `document`, `snippet`, `docstring`) raises `ZeroCodeViolationError` on any violation.
- **In-Memory Blob Hydration & Path Safety (`src/codesight/vcs/blob_fetcher.py`)**:
  - `decode_github_base64_blob` enforces `MAX_BLOB_FETCH_BYTES = 512 * 1024`, rejects binary payloads, and `validate_safe_repo_path` / `validate_safe_blob_sha` prevent path traversal.
- **3-Layer Telemetry & Log Redaction (`src/codesight/core/observability.py`, `src/codesight/core/logging.py`)**:
  - `Langfuse` OTel span masking and `structlog` processors (`redact_sensitive_log_processor`, `contains_secret_leak`) scrub diffs, code snippets, and credentials before any log or trace leaves RAM.
- **Ephemeral Cleanup (`src/codesight/core/ephemeral.py`, `src/codesight/worker/lifecycle.py`)**: Any temporary directory required for PR review lifecycle workspaces or indexing is strictly cleaned inside `finally` blocks.

## Consequences & Quantitative Evidence

- **Zero customer source at rest**: `0` raw code bytes persisted in Qdrant, PostgreSQL (`review_findings.suggestion_code` stores AI-synthesized suggestion lines only), Redis, or Langfuse spans; `audit_qdrant_zerocode.py --self-test` validates the reference audit script in CI, while `pytest-and-coverage` enforces runtime `ZeroCodeViolationError` checks and live Qdrant disk-storage canary audits.
- **Trade-off**: On-demand GitHub Blob HTTP/2 reads (`DEFAULT_BLOB_FETCH_CONCURRENCY = 16`) add network I/O outside the graph, mitigated via parallel Stage-2 prefetching overlapped with architecture-doc retrieval (`ADR-002`). Independently, the in-memory LangGraph review path averages `19.69s` (excluding GitHub/Qdrant network I/O) with `56.47%` context token reduction.
