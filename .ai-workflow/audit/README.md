# CodeSight-AI — Full-Codebase Audit & Fix Workflow (`/ai-audit` v1.0)

Luồng kiểm toán toàn bộ codebase đa phương diện & vá lỗi tận gốc (**6 bước chuẩn, 1 lượt = 1 bước**) dành cho **CodeSight-AI** — tách biệt sạch với luồng phát triển tính năng Jira (`/ai-workflow CA-*`), dùng chung `verify.py`, `domain-review.md`, `MEMORY.md` và kỷ luật **Cross-Model + Token Economy**.

---

## 1. Các Lệnh Khởi Động Nhanh Trên Antigravity

| Mục đích | Câu lệnh gõ vào ô chat Antigravity |
| :--- | :--- |
| **Khởi động đợt audit toàn repo mới (Bước 1)** | `/ai-audit` *(hoặc `/ai-audit AUDIT-01`)* |
| **Audit theo phạm vi hẹp (Bước 1)** | `/ai-audit --scope=rag` *(hoặc `core` / `api` / `worker` / `evals` / `infra` / `tests` / `docs`)* |
| **Xem bảng tiến độ các đợt audit (`AUDIT_BOARD`)** | `/ai-audit board` *(hoặc chạy terminal: `python .ai-workflow/scripts/verify.py audit-board`)* |
| **Kiểm tra trạng thái 1 đợt audit đang làm dở** | `/ai-audit AUDIT-01` |
| **Chạy audit gắn kèm Jira ticket `CA-*` (tùy chọn)** | `/ai-audit AUDIT-01 --jira CA-29` |

---

## 2. Vòng Đời 6 Bước, 6 Phương Diện & Wave Fix Loop

```text
[BẠN gõ: "/ai-audit"]
       │
       ▼
[Bước 1: Baseline & Scope Map — Chief + Mapper (01-baseline.md)]  [READ-ONLY trên main]
  • Xác định AUDIT-XX & --scope (full | core | api | worker | rag | evals | infra | tests | docs)
  • Chạy `verify.py audit-scan` + đo baseline (`verify.py check --allow-main --full-format --all-guards --skip-integration`)
  • Xuất `scope.md` (Inventory, Security Baselines, Hot-Spot Map D1..D6) + `state.md`
       │
       ▼ ──► [GATE 1]: Mở New Chat sạch + Chọn Model Tier S (Gemini 4 Carbon / Claude Opus 5.5)
[Bước 2: Deep Multi-Dimension Audit — Audit Lead + 6 Subagents (02-audit.md)]  [READ-ONLY]
  • Khởi chạy song song tối đa 6 `research` subagents (`D1-SEC` .. `D6-QUALITY-TESTS`)
  • Audit Lead mở đọc trực tiếp `file:line` kiểm chứng 100% findings (Evidence Bar)
  • Khử trùng lặp ➔ xếp hạng `P0`..`P3` (mã `A01-01...`) ➔ `audit-report.md` + `state.md`
       │
       ▼ ──► [GATE 2]: Human Triage (chọn `P0+P1`, Wave, hoặc bỏ qua mã không cần sửa)
[Bước 3: Triage & Fix Wave Plan — Architect (03-triage-plan.md)]
  • Chia findings đã duyệt thành các Fix Waves ít xung đột merge
  • Tạo nhánh sạch từ `main` (`bugfix/audit-01-wave1-...` hoặc `chore/audit-...`)
  • Gắn Canonical Examples từ `MEMORY.md` + cờ Escalation (Alembic / `uv add`) ➔ `fix-plan.md`
       │
       ▼ ──► [GATE 3]: Duyệt Wave hiện tại ➔ Mở New Chat sạch + Đổi Model Engineer
[Bước 4: Root-Cause Fix — Engineer (04-fix.md)]
  • Đọc gọn `state.md` + `fix-plan.md` + chỉ các khối `A01-xx` thuộc Active Wave
  • TDD (`Red -> Green`): viết regression test thật trước ➔ vá gốc tối thiểu (`ponytail` + `Comment-Sicko`)
  • Chạy `verify.py check --full-format --all-guards ...` + cầu chì `2-Strike` ➔ `fix-report.md`
       │
       ▼ ──► [GATE 4]: BẮT BUỘC mở New Chat sạch + Đảo sang họ Model đối lập (Gemini ↔ Claude)
[Bước 5: Cross-Model Re-Audit & Final Gate — Final Checker + OPS (05-verify.md)]  [READ-ONLY]
  • Đọc full `git diff <merge-base>` + file mới `??` via `verify.py diff`
  • Tái xác minh từng finding `RESOLVED/UNRESOLVED` + quét hồi quy `D1..D6`
  • Chạy thật `verify.py audit-scan` + `verify.py check --full-format --all-guards ...` + 4-Step Prevention Audit
       │
   ┌───┴────────────────────────────────────────────────────────┐
   │ CHANGES REQUESTED (Strikes < 2)                            │ READY FOR DELIVER
   ▼ (quay lại Bước 4; Strikes >= 2 -> Blocked)                 ▼
                                                     [Bước 6: Deliver & Hardening (06-deliver.md)]
                                                       • 6.1 Pre-commit (`verify.py diff` + `MEMORY.md` + optional `docs/`)
                                                       • 6.2 Atomic Commits theo tầng (không `git add -A`)
                                                       • 6.3 Push ➔ 6.4 `gh pr create` ➔ 6.5 Sync `AUDIT_BOARD.md` (& Jira `CA-XX` nếu gắn)
                                                       • Nếu còn Wave PENDING: cập nhật `state.md` mở đường sang Wave kế tiếp!
```

---

## 3. Tổng Quan 6 Phương Diện Kiểm Toán (`audit-dimensions.md`)

| Mã | Phương diện | Trọng tâm kiểm tra trên CodeSight-AI |
| :--- | :--- | :--- |
| **`D1-SEC`** | Security, `NFR-3`, Webhook Auth & Supply-Chain | Zero-Code Persistence (đĩa, DB, Qdrant payload allowlist, 3 tầng Langfuse/structlog masking), `ephemeral.py` traversal & Windows cleanup, `HMAC-SHA256` (`hmac.compare_digest`), GitHub JWT cache, Trust-on-Default-Branch `.codesight.yaml`, Radar XSS & secrets |
| **`D2-CORE-RAG-DIFF`** | AST Engine, Qdrant Hybrid RAG, Diff & LangGraph | `tree-sitter` `.py`/`.ts`/`.tsx` AST & `signature <= 300`, Qdrant `768`/`COSINE`/UUIDv5/indexes + `google-genai` `BATCH_SIZE=64` `Semaphore(3)`, Unified Diff `hunk_id`/`\ No newline`/Zero `HTTP 422`/out-of-hunk downgrade, full-file RAM `suggestion` splice, LangGraph batching & `Decimal` debt score |
| **`D3-ASYNC-DB-PERF`** | FastAPI Async, Celery, Redis Locks, DB & SLA | Webhook `< 100ms` ACK/atomic `X-GitHub-Delivery` reclaim/commit-before-dispatch, Celery `task_acks_late`/Cancel-on-Supersede `5s` + Redis Lua CAS + `ensure_active`, `RedisBlobSHACache`, SQLAlchemy async/Alembic `downgrade()`, `httpx`/`429` `Retry-After`/SLA `22.0s`/event-loop safety |
| **`D4-UI-CLI-UX`** | Radar Dashboard (`/radar`), Typer CLI & API | `radar.py`/`radar.html` filter edge cases, empty/error states, Chart.js rendering, a11y, Playwright `--headed`, `/health` timeout, Typer CLI exit codes/UUID sync/Rich/Windows UTF-8, API error leak protection |
| **`D5-INFRA-OPS-EVALS`** | Docker, Port Coexistence, CI/CD, Evals & Docs | Cô lập tuyệt đối khỏi **FlintFlow** (`3001`, `6379`, `8080`) & **DocuMind** (`3002`, `5432`, `6380`, `8081`, `9000`, `9001`); giữ `5433`, `6381`, `6333/6334`, `8082`, `read_only`, non-root `USER codesight`, `.env.example` parity, CI 3 jobs, `evals/` `>= 24` PRs & `mode == "live"` anti-gaming, `docs/*` drift |
| **`D6-QUALITY-TESTS`** | Test Authenticity, Coverage, Dead Code & Lean | Fake mocks che lỗi PG/Redis/Qdrant trong integration tests, bare `@pytest.mark.skip`, flaky sleeps, negative paths `401..503`, `>= 80%` branch coverage trên `diff`/`ast_engine`/`rag`/`scoring`, `# type: ignore`/`# noqa`, swallowed `except`, dead code (`grep` toàn repo), `Comment-Sicko` + `Ponytail` |

---

## 4. Công Cụ CLI Kiểm Chứng (`verify.py`)

```powershell
# 1. Quét kiểm kê + Security Baselines + Hygiene + Advisory Smells toàn repo:
python .ai-workflow/scripts/verify.py audit-scan
python .ai-workflow/scripts/verify.py audit-scan --scope=rag

# 2. Đồng bộ bảng theo dõi các đợt audit (.ai-workflow/AUDIT_BOARD.md):
python .ai-workflow/scripts/verify.py audit-board

# 3. Kiểm tra phạm vi diff & hygiene của Wave hiện tại:
python .ai-workflow/scripts/verify.py diff

# 4. Chạy trọn bộ Quality Gates (Ruff + Mypy strict + Pytest >=80% + Mechanical Guards + Integration):
python .ai-workflow/scripts/verify.py check --full-format --all-guards --integration all
```

---

## 5. Chiến Lược Chọn Model & Cắt Lịch Sử Chat (`Cross-Model`)

| Bước | Vai trò | Model Khuyên Dùng Số 1 | Phương Án Tiết Kiệm | Ngữ Cảnh Chat |
| :--- | :--- | :--- | :--- | :--- |
| **Bước 1: Baseline** | `Chief` + `Mapper` | **Gemini 4 Argon (High)** | **Gemini 4 Hydrogen (High)** | Mở chat mới cho mỗi đợt `AUDIT-XX` |
| **Bước 2: Audit** | `Audit Lead` + 6 Subagents | **Gemini 4 Carbon (High)** hoặc **Claude Opus 5.5 (High)** | **Gemini 4 Carbon (Medium)** | **Bắt buộc mở New Chat sạch** |
| **Bước 3: Triage & Plan** | `Architect` | **Gemini 4 Argon (High)** | **Claude Sonnet 5.5 (High)** | Mở New Chat sạch (hoặc `/compact`) |
| **Bước 4: Fix** | `Engineer` | **Claude Sonnet 5.5 (High/Medium)** *(hoặc **Orchestrator Carbon**)* | **Gemini 4 Argon (High)** | **Mở New Chat sạch** (chỉ nạp `state.md` + `fix-plan.md` + Active Wave) |
| **Bước 5: Verify** | `Final Checker` + `OPS` | **Đảo họ Tier S đối lập Bước 4:**<br>• Bước 4 Claude ➔ **Gemini 4 Carbon (High)**<br>• Bước 4 Gemini ➔ **Claude Opus 5.5 (High)** | **Gemini 4 Argon (High)** | **Bắt buộc mở New Chat sạch** |
| **Bước 6: Deliver** | `Release & Memory` | **Gemini 4 Hydrogen (Medium/High)** | **Gemini 3.8 Flash (High)** | Dùng ngay chat hiện tại |

---

## 6. Cấu Trúc Thư Mục `.ai-workflow/audit/`

```text
CodeSight-AI/
├── .agents/
│   └── skills/
│       └── ai-audit/
│           └── SKILL.md                           # Slash router `/ai-audit`
└── .ai-workflow/
    ├── AUDIT_BOARD.md                             # Bảng 5 trạng thái tự động đồng bộ (gitignored)
    ├── MEMORY.md                                  # Bộ nhớ dài hạn dùng chung (tracked in Git)
    ├── scripts/
    │   ├── verify.py                              # CLI: diff | check | board | audit-scan | audit-board
    │   └── test_verify.py                         # Unit tests cho verify.py
    └── audit/
        ├── README.md                              # Cẩm nang vận hành `/ai-audit` (tracked in Git)
        ├── rules/
        │   └── audit-dimensions.md                # Playbook 6 phương diện D1..D6 + Evidence Bar
        ├── prompts/                               # 7 file quy trình chuẩn v1.0 (tracked in Git)
        │   ├── 00-audit-rules.md
        │   ├── 01-baseline.md
        │   ├── 02-audit.md
        │   ├── 03-triage-plan.md
        │   ├── 04-fix.md
        │   ├── 05-verify.md
        │   └── 06-deliver.md
        └── runs/
            ├── .gitkeep                           # Giữ khung thư mục trên Git
            └── AUDIT-01/                          # Hồ sơ nháp từng đợt audit (gitignored)
                ├── state.md                       # Gói bàn giao gọn ≤ 20 dòng
                ├── scope.md
                ├── audit-report.md
                ├── fix-plan.md
                ├── fix-report.md
                ├── final-audit.md
                └── deliver.md
```
