# CodeSight-AI

[![Version: v1.0.0](https://img.shields.io/badge/release-v1.0.0-16A34A)](docs/demo_runbook.md)
[![CI](https://github.com/Tieens-04/CodeSight-AI/actions/workflows/ci.yml/badge.svg)](.github/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB)
![Package Manager: uv](https://img.shields.io/badge/uv-managed-DE5FE9)
![Zero-Code Persistence](https://img.shields.io/badge/NFR--3-Zero--Code%20Persistence-0EA5E9)

**CodeSight-AI** is an autonomous GitHub Pull Request reviewer and Technical Debt Radar engineered for **zero customer source code persistence (`NFR-3`)**, **`< 25s` E2E review latency target** (`19.69s` measured avg in-memory graph latency), **zero `HTTP 422` inline comment failures**, and **100% syntax-verified code suggestions**.

It combines **Tree-sitter AST analysis** (`Python` + `TypeScript/TSX`), **Hybrid Graph-Lite Code RAG on Qdrant** (`called_symbols` keyword indexes + dense `768`-dim architecture docs), **Batch-Grouped Parallel LangGraph agents** (`Security Auditor` // `Logic & Performance Auditor` -> `Critic`), and a deterministic **0–100 Technical Debt Scorer & `/radar` Dashboard**.

---

## System Architecture

```mermaid
flowchart LR
    GH["GitHub PR Event / CLI"] -->|"HMAC-SHA256 (<100ms 202)"| API["FastAPI Gateway (:8082)"]
    API -->|"Idempotency + Supersede Lock"| Queue["Celery + Redis 7 (:6381)"]
    Queue -->|"RAM Blob Fetch (<=512 KiB)"| AST["Tree-sitter AST (py/ts/tsx)"]
    AST -->|"Metadata + blob_sha Only (NFR-3)"| Qdrant["Qdrant Hybrid RAG (:6333/:6334)"]
    AST --> Packer["TokenBudgetPacker (56.47% saved)"]
    Qdrant --> Packer
    Packer --> Graph["LangGraph Batch-Grouped Parallel"]
    Graph -->|"Parallel + Critic (conf >= 0.90)"| Guard["Hunk Guard + Tree-sitter Splice"]
    Guard -->|"Zero 422 + 100% Valid Suggestions"| Review["GitHub PR Review & Check Run"]
    Graph --> Scorer["Decimal Debt Scorer (0-100)"]
    Scorer --> PG["PostgreSQL 16 (:5433) -> /radar UI"]
```

---

## Quickstart

### Tier 1 — 30-Second Zero-Docker CLI Trial (`GEMINI_API_KEY` only)

Evaluate CodeSight-AI against a real public Pull Request in memory **without** Docker, PostgreSQL, Redis, Qdrant, or a `GITHUB_TOKEN`. The CLI gracefully degrades to RAM diff + Tree-sitter AST + LangGraph review when backing services are offline:

```bash
# 1. Install dependencies with uv (Python 3.12+)
uv sync

# 2. Run a full AI PR review in memory (prints findings & debt score locally, --no-publish)
GEMINI_API_KEY=your_gemini_api_key uv run codesight review https://github.com/Tieens-04/CodeSight-AI/pull/26 --no-publish
```

> **Zero-Key / Zero-LLM Preview (`--dry-run`):** Want to inspect noise filtering, token savings, and `RIGHT`-side hunk coordinate mapping without any API key? Run:
>
> ```bash
> uv run codesight review https://github.com/Tieens-04/CodeSight-AI/pull/26 --dry-run
> ```

---

### Tier 2 — 2-Minute Full Stack (`docker compose -p codesight`)

Launch the full production-mirrored stack (`codesight-api`, `codesight-worker`, `codesight-migrate`, PostgreSQL 16, Redis 7, and Qdrant) using strictly isolated host ports:

```bash
# 1. Configure environment variables
cp .env.example .env
# Add GEMINI_API_KEY, GITHUB_TOKEN (read-only PAT recommended for `codesight index` on repos >50 files due to GitHub's 60 req/hr unauthenticated limit), and optionally GITHUB_APP_ID / GITHUB_PRIVATE_KEY / GITHUB_WEBHOOK_SECRET

# 2. Boot the isolated Compose stack (< 2 minutes)
docker compose -p codesight up -d --build

# 3. Verify API health and configured port bindings
curl -sf http://localhost:8082/health
uv run codesight version

# 4. Index a repository into Qdrant (AST metadata + architecture docs only, NFR-3; GEMINI_API_KEY from Step 1 is required even when INDEX_EMBED_CODE_CHUNKS=false for architecture_doc embeddings; set GITHUB_TOKEN for >50 files)
uv run codesight index https://github.com/Tieens-04/CodeSight-AI
```

Open the live **Technical Debt Radar** dashboard at [http://localhost:8082/radar](http://localhost:8082/radar).

| Service | Container Name | Host Port | Purpose |
| :--- | :--- | :---: | :--- |
| FastAPI Gateway & `/radar` | `codesight-api` | `8082` | Webhook ingress (`202` ACK), REST API, `/radar` UI |
| PostgreSQL 16 | `codesight-postgres` | `5433` | Repositories, PR reviews, debt scores, delivery idempotency |
| Redis 7 | `codesight-redis` | `6381` | Celery broker, Cancel-on-Supersede Lua lock, 7d SHA cache |
| Qdrant (HTTP / gRPC) | `codesight-qdrant` | `6333` / `6334` | `768`-dim vectors + `called_symbols` / `blob_sha` keyword indexes |

For live GitHub PR webhook automation via `cloudflared`, follow the [GitHub App & Cloudflare Tunnel Setup Guide](docs/github_app_setup.md).

---

## DeepEval Benchmark Results (`24` Golden PRs)

Evaluated across `24` synthetic Python & TypeScript Golden PRs (`4` clean PRs, `20` defect-injected PRs) with `DeepEval` RAG Faithfulness & G-Eval Semantic Matching (`critic_min_confidence=0.90`, run `2026-12-01T08:42:37Z` in [`evals/results/latest_benchmark.json`](evals/results/latest_benchmark.json)):

| KPI | Measured | Release Gate | Status |
| :--- | ---: | :--- | :---: |
| **Precision** (`min_conf=0.90`) | **89.47%** | `>= 85.00%` | PASS |
| **Recall** | **85.00%** | Diagnostic (`TP=17, FN=3`) | - |
| **F1-Score** | **87.18%** | Diagnostic (`FP=2`) | - |
| **Clean PR False Positive Rate** | **0.00%** | `0/4` false positives | PASS |
| **Suggestion Syntax Pass Rate** | **100.00%** (`17/17`) | `== 100.00%` | PASS |
| **Token Reduction (Context Payload)** | **56.47%** (`12,189` vs `27,999`) | `>= 40.00%` | PASS |
| **Mean RAG Faithfulness** | **0.9895** (`judge_errors=0`) | DeepEval groundedness | PASS |
| **Avg Graph Latency (live, in-memory)** | **19.69s** (`19.6921s`) | `< 25.0s` | PASS |
| **P95 Graph Latency (live, in-memory)** | **30.26s** (`30.2625s`) | Diagnostic | - |

> *Methodology note: Graph latency measures in-memory `run_pr_review_graph()` execution with the in-memory AST retriever (excluding webhook/Celery/GitHub/Qdrant network I/O). See the full breakdown in [Benchmark Results](docs/benchmark_results.md).*

---

## Live Demo Walkthrough (`v1.0.0`)

Verified end-to-end on [`Tieens-04/codesight-demo-sandbox#1`](https://github.com/Tieens-04/codesight-demo-sandbox/pull/1) against a clean `docker compose -p codesight up -d --build` stack (`15.75s` worker E2E latency, Debt Score `50/100`, `2` syntax-validated inline suggestions, `0` HTTP 422 errors, and `100.0%` suggestion acceptance rate after merge). Reproduce in 3 minutes using the [Live Demo Runbook](docs/demo_runbook.md).

### 1. Autonomous GitHub PR Review, Debt Score & Inline Suggestions
![GitHub PR Review & Inline Suggestion](docs/assets/demo-github-pr-review.png)

### 2. Technical Debt Radar (`/radar`) & Suggestion Acceptance Tracking
![Technical Debt Radar Dashboard](docs/assets/demo-radar-dashboard.png)

### 3. Langfuse Cloud Observability Trace (`9e0ca4dcbe20eb3b4faa94293f31fb08` · seeded from `trace_id: 84d59fde-baf3-4009-b52e-f7b9d0c9981d`)
![Langfuse Cloud Trace](docs/assets/demo-langfuse-trace.png)

---

## Architecture Decision Records (ADRs)

Five MADR records explain the engineering trade-offs behind CodeSight-AI's security, latency, RAG, suggestion safety, and scoring subsystems. Browse the full index in [docs/adr/README.md](docs/adr/README.md):

| ADR | Topic | Core Guarantee |
| :--- | :--- | :--- |
| [ADR-001](docs/adr/001-zero-code-qdrant-persistence.md) | Zero-Code Persistence via Git `blob_sha` Pointers | Zero raw source bytes stored on disk, DB, Qdrant, or traces (`NFR-3`) |
| [ADR-002](docs/adr/002-batch-grouped-parallel-langgraph.md) | Batch-Grouped Parallel `LangGraph` | ~3 LLM calls per standard PR, loop-shared `Semaphore(3)`, `< 25s` SLA |
| [ADR-003](docs/adr/003-hybrid-graph-lite-code-rag.md) | Hybrid Graph-Lite (`called_symbols`) + Dense RAG | Exact 1-hop caller/callee resolution + `56.47%` token savings |
| [ADR-004](docs/adr/004-zero-422-and-treesitter-suggestion-guard.md) | `RIGHT`-Side Coordinate Guard & `tree-sitter` Validator | Zero GitHub `HTTP 422` errors + `100.00%` valid inline suggestions |
| [ADR-005](docs/adr/005-hybrid-technical-debt-scoring.md) | Hybrid Technical Debt Score (`0–100`) & 7d SHA Cache | Reproducible `Decimal` formula (`70/20/15` caps) + Smart Quality Gate |

---

## Repository Configuration (`.codesight.yaml`)

Repositories can customize quality gates, ignored paths, and architectural rules by placing `.codesight.yaml` on their default branch (read exclusively from the default branch to prevent untrusted PR config injection). Start from [`.codesight.example.yaml`](.codesight.example.yaml):

```yaml
min_debt_score: 60
review_action: COMMENT # or REQUEST_CHANGES
ignore_paths:
  - "docs/generated/**"
  - "**/*.snap"
  - "vendor/**"
custom_rules: |
  - Services and API route handlers must use SQLAlchemy AsyncSession.
```

---

## Quality Gates & Local Verification

All changes are verified via the 3-job parallel [CI workflow](.github/workflows/ci.yml) (`lint-and-invariants`, `pytest-and-coverage`, `docker-compose-build`) enforcing `>= 80%` branch coverage globally and across each core package (`diff`, `ast_engine`, `rag`, `scoring`):

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy src tests evals alembic
uv run pytest -k "not live_gemini and not opt_in_live and not ca26_live" --cov=src --cov-fail-under=80
docker compose -f docker-compose.yml config -q
```
