# CodeSight-AI — Persistent Team Memory (`pstack` + Grok Bot Edition)

> Shared, rot-resistant engineering memory consulted at **Step 1 (Plan)**, **Step 2 (Implement)**, and **Step 6 (Deliver)**.
>
> **Write Policy (Lauren Tan's 4-Step Hierarchy)**:
>
> 1. Fix setup/tooling first.
> 2. Encode deterministic checks in `.ai-workflow/scripts/verify.py`, `preclose_audit.py`, `audit_qdrant_zerocode.py`, `validate_diff_and_payload.py`, `check_kpi_gates.py`, Ruff, or `mypy --strict`.
> 3. Encode domain review checklists in `.ai-workflow/rules/domain-review.md`.
> 4. Add to `MEMORY.md` **last** — max 2 lines per item, written as a **general principle + canonical source**, never an incident story.
>
> **Fetch, Never Remember**: Live Jira AC/comments (`atlassian-mcp-server` / `jira-cwb`), `AGENTS.md`, `src/codesight/db/models.py`, and `python .ai-workflow/scripts/verify.py diff` are always fetched fresh; never rely on memory for mutable schema or ticket state.

---

## 1. Decisions (Settled Architecture & Conventions)

- **Zero-Code Persistence (`NFR-3`)**: Keep customer blobs/diffs strictly in RAM (`src/codesight/vcs/blob_fetcher.py`), enforce Qdrant payload allowlists (`src/codesight/rag/models.py`, single-line `signature <= 300` chars), clean temp workspaces via `src/codesight/core/ephemeral.py` in `finally`, and apply 3-layer OTel/Langfuse span masking (`src/codesight/core/observability.py`).
- **Webhook `< 100ms` ACK & Cancel-on-Supersede**: Verify `HMAC-SHA256` with `hmac.compare_digest` over raw bytes, claim `X-GitHub-Delivery` idempotency atomically, `commit()` DB state before Celery dispatch (`src/codesight/api/routes/webhooks.py`), and enforce `AsyncSupersedeLock.ensure_active(stage="pre_publish")` (`src/codesight/worker/supersede_lock.py`).
- **Shared per-loop RPM & `< 25s` SLA guard**: Share `asyncio.Semaphore(3)` per event loop via `WeakKeyDictionary` (`src/codesight/agents/llm_factory.py`), batch `gemini-embedding-001` at `64` chunks/call with `output_dimensionality=768` (`src/codesight/rag/embedder.py`), disable overlapping SDK retries (`max_retries=1`), and fail-fast when `Retry-After` exceeds the remaining SLA deadline.
- **Tolerant per-item LLM wire parsing**: Parse LLM outputs into tolerant draft schemas (`extra="ignore"`) and validate/normalize each finding or verdict individually (`src/codesight/agents/schemas.py`, `src/codesight/agents/graph.py`) so one malformed candidate never crashes the whole PR review.
- **Zero `HTTP 422` & full-buffer AST suggestion splice**: Track `hunk_id` (`\ No newline...` never advances line counters), omit `start_line`/`start_side` for single-line comments, downgrade out-of-hunk findings to PR Summary, and splice every ```` ```suggestion ```` into the full in-memory file buffer verified with `not tree.root_node.has_error` (`src/codesight/vcs/github_publisher.py`).
- **Non-blocking async telemetry & task cancellation**: Never invoke synchronous network/flush calls (e.g., `get_trace_url()`, sync `flush()`) on the `asyncio` event loop; cancel sibling tasks cleanly on failure and isolate bounded telemetry flushes via `asyncio.to_thread` (`src/codesight/core/observability.py`, `src/codesight/agents/graph.py`).
- **Trust-on-Default-Branch `.codesight.yaml`**: Read `.codesight.yaml` (`<= 64 KiB`, `yaml.safe_load`) exclusively from the repository default branch with field-level fallback and deterministic 16-hex SHA-256 `config_hash` (`src/codesight/config_reader/repo_config.py`).
- **Batch-scoped context & evidence grounding**: Scope batch auxiliary context by both `right_line_hunks_by_file` and `left_deleted_hunks_by_file` (`src/codesight/agents/nodes/context_builder.py`), drop auditor drafts lacking anchored or file-linked `<reference_context>` code identifiers, mask credential literals (including multi-word passphrases while sparing error-message keys), and re-align suggestion indentation (`src/codesight/agents/nodes/security_auditor.py`).
- **Shared Auditor Guardrails & Indentation Scaling**: Reuse `run_auditor_node` and `validate_auditor_findings` (enclosing-symbol + optional `LEFT` deleted-symbol caller linking, same-hunk suggestion enforcement, batch-wide `RIGHT`+`LEFT`+TS-backtick secret masking, and delta-based 2/4-space scaling) (`src/codesight/agents/nodes/_auditor_common.py`, `src/codesight/agents/nodes/perf_arch_auditor.py`).
- **Single-Source Gemini Model Catalog & Pricing**: Define supported Gemini models and USD/1M token rates once in `GEMINI_MODEL_PRICING_USD_PER_1M` (`src/codesight/core/config.py`) and derive `ALLOWED_GEMINI_CRITIC_MODELS` and `MODEL_PRICING_PER_1M_TOKENS` (`src/codesight/core/observability.py`) from it.
- **Zero-Noise Critic & RAM Tree-Sitter Suggestion Guard**: Keep raw `merged_findings` alongside `verified_findings` (`confidence >= 0.75`, empty/all-truncated short-circuit, redacted-evidence re-grounding, canonical-group dedup), mask secrets before LF-only `tree-sitter` + `ast.parse(bytes)` splice checks, and neutralize CommonMark §4.5 `suggestion` fences in prose (`src/codesight/agents/nodes/critic_agent.py`, `src/codesight/ast_engine/suggestion_validator.py`, `src/codesight/agents/schemas.py`).
- **Deterministic Scoring, Smart Gate & 7d NFR-3 SHA Cache**: Use `Decimal` `TechnicalDebtScorer` (`70/20/15` caps), route `INFO` to `<details>` with `REQUEST_CHANGES -> COMMENT` self-review `422` fallback (`pre_422_fallback` supersede check), and key `RedisBlobSHACache` on full 40/64-hex `blob_sha` + `patch_fingerprint` while fetching RAM `after_sources` for cached suggestions and skipping writes on degraded RAG or truncated batches (`src/codesight/scoring/debt_scorer.py`, `src/codesight/scoring/report_composer.py`, `src/codesight/worker/sha_cache.py`, `src/codesight/worker/ai_review_pipeline.py`).
- **Caller-owned OTel `SpanExporter` & Pre-cache CLI UUID Sync**: Pass `close_inner=False` on caller-injected `SpanExporter` and guard `LangfuseResourceManager._instances` with `_CLIENT_CACHE_LOCK` (`src/codesight/core/observability.py`); upsert `Repository` and read `repo_row.id` before `commit()` in CLI (`src/codesight/cli/commands/review.py`) so Webhook and CLI share canonical PostgreSQL UUID cache keys.
- **Golden PR Benchmark Dataset & Dual-Layer Taxonomy**: Store synthetic PRs as self-contained JSON bundles under `evals/dataset/{python,typescript}/` hydrated in RAM via `evals/loader.py` (SHA-1 unified diff with `\ No newline` handling, AST/`tree-sitter` naive-import `baseline_tokens`, taxonomy-derived `map_runtime_category()`, and `StrictInt` line-range validation).
- **Context Payload KPI & Production Critic Floor**: Measure KPI `token_reduction` via `TokenBudgetPacker` context payload vs baseline while logging `llm_input_tokens_total` for diagnostics, and default `Settings.critic_min_confidence=0.90` (`evals/run_benchmark.py`, `src/codesight/core/config.py`, `.agents/skills/codesight-kpi-benchmark/SKILL.md`).
- **3-Stage Latency Overlap, Dual PR Safety Caps & Dual-Layer Log Redaction**: Overlap Stage-1 pre-review HTTP/2 (`Limits(32, 20)`), Stage-2 `start_early_architecture_docs_task` (`fast_fail=True`) // RAM Blobs+AST, and Stage-3 deferred `DeferredTelemetryHandle` (`abort()` on cancel, `flush()` post-publish); enforce risk-ranked `max_reviewable_files=40` (computing `test_companion` pre-cap) + `max_diff_batches=5` + `bind_pr_sla_deadline(22.0s)` and shared `redact_sensitive_log_processor` / `contains_secret_leak` (`src/codesight/worker/pr_review_runner.py`, `src/codesight/core/logging.py`).

---

## 2. Sources (Canonical Repo Examples for `plan.md` Startup Checklist)

- **Webhook Gateway, HMAC, Idempotency & Supersede Lock**: `src/codesight/api/routes/webhooks.py`, `src/codesight/worker/supersede_lock.py`, `src/codesight/worker/lifecycle.py`
- **Ephemeral `NFR-3` Guard, Settings & Masked Langfuse Tracing**: `src/codesight/core/ephemeral.py`, `src/codesight/core/config.py`, `src/codesight/core/observability.py`
- **Tree-sitter AST Engine (`py` / `ts` / `tsx`) & Removed Symbols**: `src/codesight/ast_engine/python_parser.py`, `src/codesight/ast_engine/typescript_parser.py`, `src/codesight/ast_engine/registry.py`
- **Batched Embeddings, Zero-Code Qdrant & Hybrid RAG Packing**: `src/codesight/rag/embedder.py`, `src/codesight/rag/qdrant_store.py`, `src/codesight/rag/retriever.py`, `src/codesight/rag/token_packer.py`
- **Smart Diff Mapping, `Zero HTTP 422` & Suggestion Guard**: `src/codesight/diff/hunk_mapper.py`, `src/codesight/vcs/github_publisher.py`, `tests/unit/test_github_publisher_422_guard.py`
- **LangGraph Batch-Grouped Parallel / `Send()` & `LLMFactory`**: `src/codesight/agents/llm_factory.py`, `src/codesight/agents/schemas.py`, `src/codesight/agents/graph.py`, `tests/unit/test_langgraph_batching_and_rate_limit.py`
- **Zero-LLM Context Builder & Grounded Security Auditor**: `src/codesight/agents/nodes/context_builder.py`, `src/codesight/agents/nodes/security_auditor.py`, `src/codesight/agents/prompts/security_prompt.py`, `tests/unit/test_context_builder_formatting.py`, `tests/integration/test_security_auditor.py`
- **Parallel Auditors, Shared Guardrails & Live Timing Gate**: `src/codesight/agents/nodes/_auditor_common.py`, `src/codesight/agents/nodes/perf_arch_auditor.py`, `src/codesight/agents/prompts/perf_arch_prompt.py`, `tests/integration/test_parallel_auditors.py`
- **Zero-Noise Critic & RAM Suggestion Validator**: `src/codesight/agents/nodes/critic_agent.py`, `src/codesight/agents/prompts/critic_prompt.py`, `src/codesight/ast_engine/suggestion_validator.py`, `tests/unit/test_suggestion_syntax_validator.py`, `tests/integration/test_critic_zero_noise.py`
- **Technical Debt Scorer, Smart Gate, SHA Cache & Shared Pipeline**: `src/codesight/scoring/debt_scorer.py`, `src/codesight/scoring/report_composer.py`, `src/codesight/worker/sha_cache.py`, `src/codesight/worker/ai_review_pipeline.py`, `tests/unit/test_debt_scorer_formula.py`, `tests/unit/test_redis_blob_sha_cache.py`, `tests/unit/test_sprint3_runner_and_cli_review.py`
- **Hermetic Live Docker Integration Suites (`5433` / `6381` / `6333-6334`)**: `tests/integration/test_week1_webhook_to_worker_e2e.py`, `tests/integration/test_week2_dual_lang_rag_e2e.py`, `tests/integration/test_week3_full_pipeline_e2e.py`, `tests/_helpers.py`
- **Golden PR Dataset & 5-Gate Schema Tests**: `evals/loader.py`, `evals/dataset/ground_truth.json`, `tests/unit/test_eval_dataset_schema.py`
- **DeepEval Benchmark Harness & Cassette Replay**: `evals/metrics.py`, `evals/judge.py`, `evals/cassette.py`, `evals/run_benchmark.py`, `docs/benchmark_results.md`, `tests/unit/test_eval_benchmark_harness.py`
- **3-Stage Latency Hardening, PR Safety Caps & Structlog `NFR-3` Redaction**: `src/codesight/vcs/_http.py`, `src/codesight/core/logging.py`, `src/codesight/diff/file_filter.py`, `tests/unit/test_logging_redaction_and_pr_caps.py`, `tests/integration/test_latency_budget_and_fault_tolerance.py`
- **3-Job GitHub Actions CI, MADR Architecture Docs & Portfolio README Contracts**: `.github/workflows/ci.yml`, `docs/adr/README.md`, `README.md`, `tests/unit/test_ci_and_docs_contracts.py`
- **v1.0.0 Release, Live Demo Runbook & Portfolio Assets**: `docs/demo_runbook.md`, `docs/assets/demo-*.png`, `docs/benchmark_results.md`, `tests/unit/test_ci_and_docs_contracts.py`

---

## 3. Prompts & Role Delegation Patterns (4-Role Specialist Team)

- **`Researcher` (`/how` + `/why` via `research` subagent in Step 1)**: Delegate multi-file exploration to a read-only `research` subagent that maps live execution (`/how`), checks `git log -n 5` / `git log -S` on concurrency/security guards (`/why`), and returns `file:line` citations + 1–2 canonical repo examples in ≤ 30 lines.
- **`Engineer` Specialist Split (Large Cross-Subsystem Tickets in Step 2)**: When `plan.md` spans complex backend async/LangGraph/RAG pipelines AND `/radar` Jinja2/Chart.js UI or CLI/evals, isolate `Pipeline & Infra Specialist` (`src/codesight/{agents,rag,worker,db}/**`) from `Surface, UI & Eval Specialist` (`src/codesight/{api,cli,scoring}/**`, `evals/**`).
- **`Checker` (`FAILED / SAW / FIX` + `Comment-Sicko` in Step 3)**: Dispatch 3 independent `research` subagents (`Standards & Domain`, `Spec & Test`, `Ponytail & Comment-Sicko`) over `python .ai-workflow/scripts/verify.py diff` output; strip AI-generated comment narration, dead code, and speculative abstractions.

---

## 4. Lessons (Generalizable Guardrails)

- **Uncommitted working-tree diff**: Steps 2 and 4 do not commit; always collect review scope via `python .ai-workflow/scripts/verify.py diff` + `git diff HEAD` + direct reads of `??` untracked files (three-dot `main...HEAD` returns empty).
- **Branch coverage (`branch = true`)**: `pyproject.toml` enforces `>= 80%` **branch** coverage across `src/codesight`; unit tests must exercise both truthy and fallback/error branches rather than happy paths alone.
- **Credential-gated live tests & env isolation**: Gate external API smoke tests (`GEMINI_API_KEY`, `LANGFUSE_*`, GitHub PAT) with `@pytest.mark.skipif(...)` at decorator level so disabled runs skip zero-cost without provisioning DBs, and clear ambient `.env` keys via `monkeypatch.delenv` in unit tests.
- **Docker port coexistence & hermetic teardown**: Scope Compose commands strictly with `docker compose -p codesight ...` (`5433`, `6381`, `6333/6334`, `8082`), never touch `flintflow-*` or `documind-*`, and isolate integration DB/Redis/Qdrant teardown in independent `try ... finally` blocks.
- **Headed Playwright execution**: Always run Playwright browser checks for `/radar` UI in headed mode (`--headed` / `headless: false`) so browser execution stays visible on screen.
- **Independent ground-truth evaluation**: Keep answer hints out of fixture snippets and assert strict 1-to-1 `(file_path, start_line, end_line)` spans (rejecting over-wide spans, duplicates, and safe-control false positives) (`tests/integration/test_security_auditor.py`).
- **Non-deadlocking `LLMFactory` wrapper**: When wrapping an inner `LLMFactory` via `structured_invoker=`, assign the outer factory an unshared `asyncio.Semaphore` and `max_retries=0` so multi-batch `Send()` fan-outs never deadlock on the loop-shared `Semaphore(3)` or multiply retries (`evals/run_benchmark.py`).
- **Status guard parity with DB writers**: Match status guards (`WHERE status IN ...`) strictly to states producers actually `INSERT`/`UPDATE`, and never seed fixture states production code cannot emit (`src/codesight/scoring/acceptance_tracker.py`, `src/codesight/worker/pr_review_runner.py`).
- **GitHub Actions service-container env & Markdown contract guards**: Bind `${{ job.services.<name>.id }}` at step-level `env:` (invalid at job-level), emit `.coverage.json` (gitignored via `.coverage.*`), never set `LANGFUSE_TRACING_ENABLED=false` in CI `env:` (overrides `tracing_enabled=True` in `RecordingSpanExporter` tests), and test `README.md` KPI/link parity (`tests/unit/test_ci_and_docs_contracts.py`).
- **Hermetic CLI/Qdrant unit tests**: Always stub `QdrantZeroCodeStore` (via shared `_StubQdrantStore`) in unit tests invoking `run_cli_ai_review(..., qdrant_store=None)` so a running local Docker Qdrant never triggers live Qdrant/Gemini calls (`tests/unit/test_sprint3_runner_and_cli_review.py`).
