# ADR-003: Hybrid Graph-Lite (`called_symbols` Index) + Dense Architecture RAG

## Status

Accepted — 2026-12-04

## Context

Pure dense vector search retrieves lexically similar functions (`process_payment` vs `process_refund`) while missing exact call-graph dependencies across files—such as a caller passing unvalidated input into a modified function or an invariant documented in `docs/specs/`. Conversely, feeding full repository files into the LLM blows up context tokens and causes prompt distraction.

## Considered Alternatives

1. **Naive full-file / naive-import context stuffing:**
   - *Rejected*: Wastes `~2.3x` more prompt tokens (`27,999` baseline tokens vs `12,189` packed payload tokens across the Golden PR suite) and crowds out high-signal callers/callees.
2. **Dedicated external Graph DB (Neo4j / Memgraph) alongside Qdrant:**
   - *Rejected*: Adds operational footprint, sync drift, and extra container memory overhead when exact 1-hop symbol resolution can run directly inside Qdrant.
3. **Hybrid Graph-Lite via Qdrant Keyword Payload Indexes + Dense `architecture_doc` Vector Search + Tiered `TokenBudgetPacker`:**
   - *Chosen*: Achieves deterministic 1-hop caller/callee resolution and semantic doc retrieval in a single Qdrant collection.

## Decision & Implementation Pointers

CodeSight-AI pairs exact Qdrant payload keyword matching for code graphs with `768`-dim dense cosine similarity for Markdown architecture documentation (`src/codesight/rag/models.py`, `src/codesight/rag/qdrant_store.py`, `src/codesight/rag/retriever.py`, `src/codesight/rag/token_packer.py`):

```mermaid
flowchart LR
    AST["Modified Symbols & Calls (tree-sitter)"] --> Callers["find_by_called_symbols (Keyword Index)"]
    AST --> Callees["find_by_symbol_names (Keyword Index)"]
    Diff["Diff Metadata"] --> Docs["search_similar chunk_type=architecture_doc (768-dim)"]
    Callers --> Packer["TokenBudgetPacker (3,500 tok budget)"]
    Callees --> Packer
    Docs --> Packer
    Packer --> Context["Tiered Reference Context -> Auditors"]
```

- **Qdrant Payload Keyword Indexes (`src/codesight/rag/models.py`, `src/codesight/rag/qdrant_store.py`)**:
  - `REQUIRED_KEYWORD_INDEX_FIELDS` indexes `repo_id`, `repo_full_name`, `file_path`, `symbol_name`, `called_symbols`, `blob_sha`, and `chunk_type`.
  - `find_by_called_symbols` and `find_by_symbol_names` execute exact `scroll` lookups (deterministic 1-hop callers and callees without vector approximation error).
  - `search_similar` queries normalized `768`-dim `gemini-embedding-001` vectors (`chunk_type="architecture_doc"`) over gRPC (`:6334`).
- **3-Way Parallel Retrieval & Graceful Degradation (`src/codesight/rag/retriever.py`, `src/codesight/worker/ai_review_pipeline.py`)**:
  - `HybridContextRetriever.retrieve` (`src/codesight/rag/retriever.py`) runs Callers, Callees, and pre-started `start_early_architecture_docs_task` concurrently, setting `doc_search_degraded=True` when architecture-doc search fails.
  - `execute_ai_pr_review` (`src/codesight/worker/ai_review_pipeline.py`) catches Qdrant caller/callee retrieval failures and sets `effective_rag_degraded=True` to degrade cleanly to AST-only context and skip SHA cache writes.
- **Priority-Tiered Packing (`src/codesight/rag/token_packer.py`)**:
  - `TokenBudgetPacker` enforces `DEFAULT_AUX_TOKEN_BUDGET = 3500` tokens across ordered priority tiers: `enclosing_symbol` -> `caller` / `callee` -> `architecture_doc`, deduplicating overlapping line ranges.

## Consequences & Quantitative Evidence

- **Measured KPI (`evals/results/latest_benchmark.json`)**:
  - **Token Reduction**: **`56.47%`** (`12,189` CodeSight payload tokens vs `27,999` naive-import baseline; gate `>= 40.00%` PASS).
  - **RAG Faithfulness**: **`0.9895`** mean DeepEval faithfulness across `24` Golden PRs.
  - *Methodology caveat*: These benchmark metrics ([`docs/benchmark_results.md`](../benchmark_results.md)) evaluate the in-memory AST retriever rather than a live Qdrant `rag/retriever.py` instance.
- **Trade-off**: Graph-lite resolution covers 1-hop direct callers/callees via `called_symbols`; multi-hop taint tracking across dynamic dispatch requires explicit `architecture_doc` rules or multi-hunk diff context.
