# CodeSight-AI v1.0.0 — 3-Minute Live Demo & Interview Runbook

Reproducible end-to-end live demonstration guide for **CodeSight-AI `v1.0.0`**, targeting the live demo sandbox [`Tieens-04/codesight-demo-sandbox`](https://github.com/Tieens-04/codesight-demo-sandbox).

## 1. Clean Stack Startup (Isolated Ports)

CodeSight-AI runs on dedicated host ports (`5433` Postgres, `6381` Redis, `6333/6334` Qdrant, `8082` FastAPI & `/radar`) via `-p codesight` so it never collides with adjacent Docker stacks:

```bash
# 1. Configure .env (GEMINI_API_KEY, GITHUB_TOKEN, GITHUB_WEBHOOK_SECRET, LANGFUSE_*)
cp .env.example .env

# 2. Clean build and boot all 6 services (postgres, redis, qdrant, migrate, api, worker)
docker compose -p codesight up -d --build

# 3. Verify v1.0.0 health & CLI version
curl -sf http://localhost:8082/health
uv run codesight version
```

## 2. Three-Minute Live Demo Script

1. **Zero-Code Index (`~11s`, Minute 0:00–0:45)**
   ```bash
   uv run codesight index https://github.com/Tieens-04/codesight-demo-sandbox
   ```
   - Point out that `Qdrant` stores **only AST metadata + `blob_sha` pointers + 768-dim architecture doc vectors** (`NFR-3` Zero-Code Persistence — zero raw customer code on disk or in Qdrant payloads).

2. **Cross-File PR Review & Syntax-Safe Suggestions (`< 25s`, Minute 0:45–1:45)**
   - Open [PR #1](https://github.com/Tieens-04/codesight-demo-sandbox/pull/1) introducing a cross-file SQL injection (`app/orders_repo.py`) and missing tenant authorization check (`app/orders_service.py`) violating `ARCHITECTURE.md` and `.codesight.yaml`.
   - Signed `HMAC-SHA256` webhook hits `POST http://localhost:8082/api/v1/webhooks/github` (`202 Accepted` in `56.8ms` warm internal duration).
   - Worker finishes in `15.75s` (`13.50s` AI pipeline) using **3 LLM calls** (`Security Auditor` // `Logic & Performance Auditor` -> `Critic`), posting Debt Score **`50/100`** (`Smart Gate FAIL`, min `60/100`) and **2 inline ```` ```suggestion ```` blocks** validated in-memory by `tree-sitter` (`0` HTTP 422 errors).

3. **Apply Suggestions, Merge & Inspect `/radar` + Langfuse (Minute 1:45–3:00)**
   - Commit both inline suggestions and merge PR #1; `pull_request.closed` (`merged=true`) runs RAM blob slicing (`0.69s` worker execution) and records **`2/2` (`100.0%`) Suggestion Acceptance Rate**.
   - Open [http://localhost:8082/radar](http://localhost:8082/radar) to show Debt Score trend (`50.0`), Top Debt Hotspots, and `100.0%` Acceptance Rate.
   - Open Langfuse Cloud trace `9e0ca4dcbe20eb3b4faa94293f31fb08` (seeded from correlation `trace_id` / `delivery_id` `84d59fde-baf3-4009-b52e-f7b9d0c9981d`) to inspect parallel auditor spans, token cost, and 3-layer `NFR-3` span masking.

## 3. Technical Interview Q&A Talking Points

- **How do you guarantee Zero-Code Persistence (`NFR-3`)?**
  Qdrant stores allowlisted AST metadata (`file_path`, `blob_sha`, `start_line`, `end_line`, `signature`, `called_symbols`) and 768-dim architecture doc vectors with single-line section headings only (no raw code or doc bodies/summaries persisted); runtime code slices are fetched into RAM via the GitHub Blob API (`<= 512 KiB`) and redacted across Structlog + OTel/Langfuse spans.
- **How do you stay under the `< 25s` E2E SLA and Free Tier RPM limits?**
  `Batch-Grouped Parallel` LangGraph keeps standard PRs to ~3 LLM calls, a per-loop `asyncio.Semaphore(3)` caps concurrency without deadlocking `Send()` fan-outs, Stage-2 overlaps architecture doc retrieval with RAM blob/AST extraction, and `Cancel-on-Supersede` aborts stale PR pushes.
- **How do you eliminate GitHub `HTTP 422` errors and broken inline suggestions?**
  `DiffHunkMapper` tracks `RIGHT`-side `hunk_id` line coordinates (`\ No newline...` safe) and `GitHubReviewPublisher` downgrades out-of-hunk findings to the PR summary, while `suggestion_validator.py` splices every suggestion into the full in-memory file buffer and parses it with `tree-sitter` (`not root_node.has_error`).
- **What happens if a repository has no Docker/Postgres/Qdrant running?**
  Tier 1 CLI (`codesight review <pr_url> --no-publish` or `--dry-run`) runs completely in memory with graceful fallback.

See [Portfolio README](../README.md) and [Benchmark Results](benchmark_results.md) for full KPI evidence.
