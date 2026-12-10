# CodeSight-AI — 6-Dimension Full-Codebase Audit Playbook (`D1`–`D6`)

Sổ tay rà soát toàn diện mã nguồn **CodeSight-AI** trên cả **6 phương diện kỹ thuật**: bảo mật & Zero-Code (`NFR-3`), lõi AST / Qdrant RAG / Diff / LangGraph, xử lý bất đồng bộ Celery / Redis / PostgreSQL, giao diện `/radar` & CLI, hạ tầng Docker / CI / Evals, và chất lượng kiểm thử / code thừa. Được dùng bởi các subagent độc lập ở **Bước 2 (`02-audit.md`)** và tái kiểm ở **Bước 5 (`05-verify.md`)**.

---

## 0. Thanh Bằng Chứng Bắt Buộc (Strict Evidence Bar)

Mọi finding báo cáo từ bất kỳ chiều nào **PHẢI** thỏa đủ 4 điều kiện sau; nếu thiếu, **loại bỏ ngay**:

1. **Vị trí xác thực (`file:line`)**: Đọc trực tiếp dòng code/config thực tế (không suy đoán từ tên file hoặc trí nhớ).
2. **Kịch bản lỗi cụ thể (`SAW`)**: Chỉ ra chính xác input, chuỗi gọi hàm, trạng thái DB/Redis/Qdrant, hoặc điều kiện đồng thời nào dẫn tới sai kết quả / sập / rò rỉ / chậm / code thừa. Cấm viết chung chung *"nên cân nhắc..."* hay sở thích style cá nhân.
3. **Kiểm tra chéo lịch sử (`/why`)**: Với guard bảo mật/concurrency/Alembic, kiểm tra `git log -n 5 --oneline -- <file>` trước khi kết luận; trước khi gắn nhãn "dead code", `grep` toàn bộ repo (gồm `tests/`, `evals/`, `alembic/`, config, CLI entrypoints).
4. **Biện pháp sửa nhỏ nhất (`FIX`)**: Ưu tiên xóa code thừa hoặc vá đúng gốc nguyên nhân; không đề xuất thêm framework/layer/config ngoài phạm vi cần thiết (`ponytail`).

---

## 1. `D1-SEC` — Security, Zero-Code Persistence (`NFR-3`), Webhook Auth & Supply-Chain Safety

- **Zero-Code Persistence (`NFR-3`)**:
  - Đối chiếu `src/codesight/core/ephemeral.py`, `core/logging.py`, `core/observability.py`, `rag/models.py`, `rag/qdrant_store.py`, `db/models.py`, `worker/sha_cache.py`:
    - Không lưu mã nguồn thô khách hàng xuống đĩa, PostgreSQL, khóa Redis dài hạn, payload Qdrant (`code`, `raw_code`, `source`, `content`, `body`, `text`, `document`, `snippet`, `docstring` bị cấm trong Qdrant payload allowlist; `signature <= 300` ký tự không thân hàm/lớp).
    - Kiểm tra 3 tầng che lọc span/log trên OTel/Langfuse và `structlog`: không rò rỉ raw prompt, diff patch, installation token, GitHub PAT, Gemini/OpenAI/Anthropic API key, hay `Authorization` header.
    - Kiểm tra `ephemeral_workspace()`, `async_ephemeral_workspace()`, và `resolve_safe_subpath()`: dọn sạch trong `finally` (kể cả read-only bits trên Windows) và chặn path traversal (`..`, symlink escape).
- **Webhook HMAC-SHA256 & GitHub App Auth**:
  - Kiểm tra `src/codesight/api/routes/webhooks.py` và `src/codesight/vcs/github_auth.py`:
    - Phải đọc raw request body bytes và xác thực `X-Hub-Signature-256` bằng `hmac.compare_digest` trước khi parse JSON nghiệp vụ; trả `401`/`403` sạch không lộ secret hay stacktrace.
    - Kiểm tra quản lý JWT RS256 và Installation token cache (clock skew margin, thread/async lock, không cache token hết hạn).
- **Trust-on-Default-Branch `.codesight.yaml`**:
  - Kiểm tra `src/codesight/config_reader/repo_config.py` và `src/codesight/core/yaml_loader.py`:
    - Bắt buộc chỉ đọc `.codesight.yaml` từ default branch (cấm đọc từ PR head chưa tin cậy), dùng `yaml.safe_load`, giới hạn `<= 64 KiB`, fallback an toàn từng field sai kiểu/cú pháp và sinh `config_hash` 16-hex tất định.
- **Radar XSS & Secrets Hygiene**:
  - Kiểm tra `src/codesight/api/routes/radar.py` và `src/codesight/api/templates/radar.html`: bật Jinja2 autoescape cho mọi biến repo/PR/finding, escape JSON nhúng Chart.js đúng chuẩn, không để lộ token/credential trong mẫu config hoặc code.

---

## 2. `D2-CORE-RAG-DIFF` — AST Engine, Qdrant Hybrid RAG, Unified Diff (`Zero HTTP 422`), LangGraph & Scoring

- **Tree-sitter AST Engine (`src/codesight/ast_engine/`)**:
  - Kiểm tra `python_parser.py`, `typescript_parser.py`, `_python_ast.py`, `_typescript_ast.py`, `_ast_utils.py`, `complexity.py`, `registry.py`:
    - Dùng `tree-sitter >= 0.22` (`Parser(Language(...))` cho `.py`, `.ts`, `.tsx`), xử lý chuẩn UTF-8 byte offsets, đa dòng/decorator/nested symbol, trích xuất đúng `called_symbols` và `imports`, không cắt nhầm thân hàm vào `signature` (`<= 300` chars).
- **Qdrant Hybrid RAG & `gemini-embedding-001` (`src/codesight/rag/`, `vcs/blob_fetcher.py`)**:
  - Kiểm tra `qdrant_store.py`, `embedder.py`, `indexer.py`, `retriever.py`, `doc_chunker.py`, `token_packer.py`:
    - Qdrant ưu tiên gRPC (`6334`, HTTP `6333`), vector `size=768`, `Distance.COSINE`, UUIDv5 tất định từ `repo:file_path:blob_sha:symbol_name:start_line`, đánh đủ Keyword Payload Indexes (`repo_id`, `repo_full_name`, `file_path`, `symbol_name`, `called_symbols`, `blob_sha`, `chunk_type`).
    - Dùng `google-genai` (`from google import genai`), truyền `output_dimensionality=768` cho cả `RETRIEVAL_DOCUMENT` và `RETRIEVAL_QUERY`, gom lô `BATCH_SIZE = 64` chunks/call, dùng shared `asyncio.Semaphore(3)`.
    - Truy xuất blob/code context hoàn toàn trên RAM (`bytes`/`io.BytesIO`), tính chính xác token budget trong `TokenBudgetPacker`.
- **Unified Diff Mapping & Syntax-Safe Suggestions (`src/codesight/diff/`, `ast_engine/suggestion_validator.py`, `vcs/github_publisher.py`)**:
  - Kiểm tra `smart_diff_parser.py`, `hunk_mapper.py`, `file_filter.py`, `suggestion_validator.py`, `github_publisher.py`:
    - Hunk rút gọn (`@@ -10 +10 @@`) tương đương count `= 1`; `,0` (`@@ -1,5 +0,0 @@`) tương đương count `= 0`; dòng `\ No newline at end of file` không làm lệch `left_line`/`right_line`.
    - Comment 1 dòng bắt buộc lược bỏ `start_line` và `start_side`; comment nhiều dòng không bắc cầu 2 `hunk_id` khác nhau; finding ngoài `valid_right_lines` tự động hạ cấp xuống PR Summary.
    - Kiểm định ```` ```suggestion ```` bằng cách **splice vào toàn văn file trên RAM** (LF normalization nhất quán), parse qua `tree-sitter` kiểm tra `not tree.root_node.has_error` (và `ast.parse` cho Python), trung hòa hàng rào CommonMark khi rơi về diagnostic prose.
- **LangGraph Multi-Agent, `LLMFactory` & Technical Debt Scoring (`src/codesight/agents/`, `scoring/`)**:
  - Kiểm tra `graph.py`, `llm_factory.py`, `schemas.py`, `nodes/*`, `prompts/*`, `scoring/{debt_scorer.py, acceptance_tracker.py, report_composer.py}`:
    - Batch-grouped parallel (~3 LLM calls/PR), structured output Pydantic v2 chịu lỗi từng phần tử (`extra="ignore"`), ngưỡng `critic_min_confidence` / re-grounding evidence, Langfuse degrade mượt khi mất mạng/thiếu khóa.
    - `Decimal` math chính xác trong `TechnicalDebtScorer` (caps `70/20/15`), trạng thái `acceptance_tracker.py` khớp 100% DB writers, `REQUEST_CHANGES -> COMMENT` fallback khi tự review chính mình (`422`).

---

## 3. `D3-ASYNC-DB-PERF` — FastAPI Async, Celery Worker, Redis Locks, PostgreSQL/Alembic & Latency Budget

- **Webhook `< 100ms` ACK, Idempotency & Commit-Before-Dispatch**:
  - Kiểm tra `src/codesight/api/routes/webhooks.py`, `db/repositories.py`, `db/session.py`:
    - Claim `X-GitHub-Delivery` nguyên tử, hỗ trợ stale event reclaim khi enqueue lỗi, luôn `commit()` DB trước khi gọi `celery_app.send_task` / `.delay()`, không gọi GitHub/Qdrant/Gemini đồng bộ trong handler.
- **Celery Reliability & Cancel-on-Supersede (`src/codesight/worker/`)**:
  - Kiểm tra `celery_app.py`, `pr_review_runner.py`, `ai_review_pipeline.py`, `supersede_lock.py`, `sha_cache.py`, `lifecycle.py`, `tasks/indexing_tasks.py`:
    - `task_acks_late=True`, `opened`/`reopened` (`countdown=0`) vs `synchronize` (`countdown=5` + Redis Lua CAS nguyên tử trên `pr_active:{repo_id}:{pr_number}`).
    - Gọi `ensure_active(stage="pre_publish")` (và `pre_422_fallback`) ngay trước khi gọi GitHub Review API; không retry `PRSupersededError`; bảo vệ out-of-order SHA; truyền xuyên suốt `trace_id`/`delivery_id` qua `structlog.contextvars`.
    - Kiểm tra `RedisBlobSHACache`: key theo `blob_sha` đầy đủ + `patch_fingerprint` + `config_hash`, không ghi cache khi RAG degraded hoặc batch bị cắt ngắn.
- **SQLAlchemy 2.0 Async & Alembic (`src/codesight/db/`, `alembic/versions/`)**:
  - Không có sync blocking I/O hay lazy-load ẩn ngoài session async; dùng `INSERT ... ON CONFLICT` cho upserts đồng thời (`repositories`, `pull_requests`, `deliveries`); mọi Alembic revision có `downgrade()` đối xứng, index chuẩn, không query N+1.
- **HTTP Client, Quota Backoff & SLA Budget (`< 25s` E2E)**:
  - Kiểm tra `vcs/_http.py`, `vcs/github_pr_client.py`, `rag/embedder.py`, `agents/llm_factory.py`:
    - `httpx` limits/timeouts/close sạch sẽ; tôn trọng `Retry-After` / `X-RateLimit-Reset` với exponential backoff + jitter; fail-fast khi `Retry-After` vượt deadline SLA còn lại (`22.0s`); không gọi sync flush/HTTP trên `asyncio` event loop; tránh deadlock `Semaphore` trong nested `Send()`.

---

## 4. `D4-UI-CLI-UX` — Radar Dashboard (`/radar`), Typer CLI (`codesight`), API Health & Ergonomics

- **Radar Dashboard (`src/codesight/api/routes/radar.py`, `api/templates/radar.html`, `api/health.py`, `api/main.py`)**:
  - Kiểm tra lọc repo/thời gian, phân trang/bounds query, trạng thái rỗng (`empty state`), Chart.js canvas/responsive/tooltip khi có ký tự đặc biệt, semantic HTML/a11y cơ bản, tương thích Playwright `--headed`.
  - Kiểm tra `/health`: timeout thực tế (`HEALTH_TIMEOUT_SECONDS=1.5`), báo đúng tình trạng Postgres/Redis/Qdrant mà không treo request.
- **Typer CLI (`src/codesight/cli/main.py`, `cli/commands/index.py`, `cli/commands/review.py`)**:
  - Kiểm tra exit code khác `0` khi lỗi, thông báo rõ ràng khi thiếu `GITHUB_TOKEN`/`GEMINI_API_KEY`/DB, đồng bộ `Repository` UUID giữa CLI và Webhook trước khi lưu cache, xử lý an toàn đường dẫn Windows/UTF-8, dùng Rich `console.print` thay `print(` trần.
- **API Exception Handling (`api/main.py`, `core/errors.py`)**:
  - Phân tách rõ lỗi client (`400`/`401`/`403`/`404`/`422`) và server (`500`/`503`), không làm rò rỉ stacktrace hoặc secret trong JSON response.

---

## 5. `D5-INFRA-OPS-EVALS` — Docker, Port Coexistence, CI/CD, Evals/KPIs & Docs Drift

- **Docker, Ports & Environment Parity**:
  - Kiểm tra `docker-compose.yml`, `Dockerfile`, `.dockerignore`, `.env.example`, `.codesight.example.yaml`, `src/codesight/core/config.py`:
    - Cô lập tuyệt đối khỏi **FlintFlow** (`3001`, `6379`, `8080`) và **DocuMind** (`3002`, `5432`, `6380`, `8081`, `9000`, `9001`); giữ chuẩn CodeSight (`5433`, `6381`, `6333`/`6334`, `8082`).
    - Giữ `127.0.0.1:` port binding, `read_only: true`, `no-new-privileges:true`, `/tmp` tmpfs `128m`, non-root `USER codesight`, healthchecks thật cho api & worker, parity biến môi trường giữa `.env.example`, `docker-compose.yml`, và `Settings`.
- **CI/CD & Mechanical Guards (`.github/workflows/ci.yml`, `.agents/skills/*/scripts/*.py`, `.ai-workflow/scripts/verify.py`)**:
  - Kiểm tra 3 jobs CI (`lint-and-invariants`, `pytest-and-coverage`, `docker-compose-build`): lệnh Ruff/Mypy/self-tests/coverage `>= 80%` trên từng core package (`diff`, `ast_engine`, `rag`, `scoring`), step-level `env:` hợp lệ.
- **Golden PR Evals & Anti-Gaming (`evals/`)**:
  - Kiểm tra `evals/run_benchmark.py`, `run_m2_eval.py`, `loader.py`, `metrics.py`, `judge.py`, `cassette.py`, `dataset/*`, `results/*`:
    - Đủ `>= 24` Golden PRs (`>= 12` Python + `>= 12` TS/TSX + `>= 4` clean zero-defect), ngưỡng `Precision >= 85%`, `Syntax Pass = 100%`, `Token Reduction >= 40%`, `Average E2E Latency < 25s` chỉ công nhận ở `mode == "live"`.
- **Docs Drift (`README.md`, `docs/adr/*`, `docs/benchmark_results.md`, `docs/demo_runbook.md`, `docs/github_app_setup.md`)**:
  - Phát hiện thông số KPI, đường dẫn, tên biến env, port hoặc lệnh CLI trong docs bị lệch so với mã nguồn hiện tại.

---

## 6. `D6-QUALITY-TESTS` — Test Authenticity, Coverage Blind Spots, Strict Typing, Dead Code & Lean (`Ponytail` + `Comment-Sicko`)

- **Test Authenticity & Coverage Blind Spots (`tests/unit/`, `tests/integration/`, `tests/conftest.py`, `tests/_helpers.py`)**:
  - Vạch trần integration test mock giả (che lỗi thật của PostgreSQL/Alembic, Redis Lua CAS, hoặc Qdrant payload filter), bare `@pytest.mark.skip` không `skipif`, sleep dễ flaky, hoặc thiếu test negative paths (`401`/`403`/`422`/`429`/`503`, out-of-order SHA, corrupted `.codesight.yaml`, suggestion syntax error).
  - Kiểm tra `pyproject.toml`: `branch = true`, `>= 80%` branch coverage trên core packages, kiểm tra `# type: ignore` hoặc `# noqa` che giấu bug type/async thật.
- **Dead Code, Duplication, Swallowed Errors & AI Slop (`Ponytail` + `Comment-Sicko`)**:
  - Tìm class/function/route/CLI command/config field không còn caller (`grep` toàn repo trước khi kết luận).
  - Tìm `except Exception: pass` / `return None` nuốt lỗi hệ thống âm thầm, logic trùng lặp giữa các node/client dễ lệch nhau, wrapper YAGNI thừa và comment tường thuật hiển nhiên do AI sinh ra.
