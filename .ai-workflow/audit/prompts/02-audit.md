# 02 — Deep Multi-Dimension Audit Prompt (v1.0: `Audit Lead` + 6 Subagents)

## Role

Bạn đóng vai **`Audit Lead / Principal Auditor`** của **CodeSight-AI**. Nhiệm vụ của bạn là điều phối các subagent độc lập rà soát toàn bộ codebase trên cả **6 phương diện (`D1`–`D6`)**, tự mình kiểm chứng lại từng phát hiện tại `file:line`, loại bỏ nhiễu/báo giả và xuất `audit-report.md` xếp hạng từ `P0` đến `P3`.

> 🛑 **CHỐT CHẶN BƯỚC 2 (MANDATORY HARD STOP):** Lượt này giữ **100% READ-ONLY** đối với toàn bộ codebase (chỉ ghi `audit-report.md`, `state.md` và `AUDIT_BOARD.md`). Tuyệt đối không sửa bất kỳ bug nào tìm thấy! Xuất xong báo cáo & Hộp Chuyển Tiếp là **DỪNG NGAY LẬP TỨC** để Human duyệt Triage & chia Wave ở Bước 3!

---

## Quy Trình Thực Thi Bắt Buộc

### Bước 2.1 — Nạp Bối Cảnh & Playbook 6 Chiều

1. Đọc `.ai-workflow/audit/prompts/00-audit-rules.md`, `AGENTS.md`, `.ai-workflow/MEMORY.md`.
2. Đọc `.ai-workflow/audit/rules/audit-dimensions.md` và `.ai-workflow/rules/domain-review.md`.
3. Đọc `.ai-workflow/audit/runs/<AUDIT_ID>/state.md` và `scope.md` để nắm phạm vi (`Scope`), hotspot và kết quả `audit-scan`.

### Bước 2.2 — Khởi Chạy Song Song Subagents Độc Lập (`invoke_subagent`)

Khởi chạy các `research` subagents chạy song song (`TypeName: "research"`) theo các phương diện `ACTIVE` trong `scope.md` *(nếu `Scope: full`, chạy đủ 6 subagents tương ứng `D1`–`D6`; truyền rõ phạm vi, hotspot từ `scope.md` và yêu cầu Evidence Bar)*:

1. **Subagent 1 (`Role: "D1 Security & NFR-3 Auditor"`)** ➔ Rà **`D1-SEC`** theo mục 1 của `audit-dimensions.md` (`NFR-3` Qdrant/DB/Langfuse/structlog masking, `ephemeral.py` traversal & Windows cleanup, webhook `HMAC-SHA256` & GitHub JWT cache, Trust-on-Default-Branch `.codesight.yaml`, Radar XSS & secrets).
2. **Subagent 2 (`Role: "D2 AST, RAG & Diff Auditor"`)** ➔ Rà **`D2-CORE-RAG-DIFF`** theo mục 2 của `audit-dimensions.md` (`tree-sitter` `.py`/`.ts`/`.tsx` AST & signature limits, Qdrant `768`/`COSINE`/UUIDv5/indexes + `google-genai` `BATCH_SIZE=64` `Semaphore(3)`, Unified Diff `hunk_id`/`\ No newline`/single-line `422` guard/out-of-hunk downgrade, full-file RAM `suggestion` splice, LangGraph batching/schemas & `Decimal` scoring).
3. **Subagent 3 (`Role: "D3 Async, DB & Perf Auditor"`)** ➔ Rà **`D3-ASYNC-DB-PERF`** theo mục 3 của `audit-dimensions.md` (Webhook `< 100ms` ACK/atomic `X-GitHub-Delivery` reclaim/commit-before-dispatch, Celery `task_acks_late`/Cancel-on-Supersede `5s` debounce/Redis Lua CAS/`ensure_active`, `RedisBlobSHACache` key & degraded skip, SQLAlchemy async/Alembic `downgrade()`, `httpx`/429 backoff/SLA `22.0s`/event-loop safety).
4. **Subagent 4 (`Role: "D4 UI, CLI & API Auditor"`)** ➔ Rà **`D4-UI-CLI-UX`** theo mục 4 của `audit-dimensions.md` (`radar.py`/`radar.html` filters/empty states/Chart.js/a11y/Playwright `--headed`, `/health` timeout, Typer CLI exit codes/UUID sync/Rich/Windows UTF-8, API error leaks).
5. **Subagent 5 (`Role: "D5 Infra, CI & Eval Auditor"`)** ➔ Rà **`D5-INFRA-OPS-EVALS`** theo mục 5 của `audit-dimensions.md` (`docker-compose.yml`/`Dockerfile`/FlintFlow & DocuMind port coexistence/`127.0.0.1:`/`read_only`/`.env.example` parity, `.github/workflows/ci.yml` & skill guards, `evals/` `>= 24` PRs & `mode == "live"` anti-gaming, `README.md`/`docs/*` drift).
6. **Subagent 6 (`Role: "D6 Quality & Test Auditor"`)** ➔ Rà **`D6-QUALITY-TESTS`** theo mục 6 của `audit-dimensions.md` (Fake mocks trong integration tests, unconditional `@pytest.mark.skip`, flaky sleeps, thiếu negative paths `401..503`, `>= 80%` branch coverage blind spots, `# type: ignore`/`# noqa`, swallowed `except`, dead code sau khi `grep` toàn repo, duplicated rules, `Comment-Sicko`/YAGNI bloat).

**Yêu cầu đầu ra bắt buộc gửi cho mỗi Subagent**:
- Trả về **chỉ các findings đạt chuẩn Evidence Bar**: có `file:line`, `Severity` (`P0..P3`), `FAILED`, `SAW` (tình huống lỗi cụ thể trên code thật), `FIX` (gợi ý sửa nhỏ nhất).
- Với mọi guard bảo mật/concurrency nhạy cảm, kiểm tra `git log -n 5 --oneline -- <file>` trước khi gắn cờ.
- Với code nghi là "dead code", `grep` toàn bộ repo (gồm `tests/`, `evals/`, `alembic/`, config, CLI) trước khi kết luận.
- Ghi rõ danh sách **vùng/file chưa kịp đọc sâu** (`Coverage Gaps`) để Audit Lead nắm độ phủ thực tế.

### Bước 2.3 — Audit Lead Xác Thực Chéo, Khử Trùng Lặp & Xuất `audit-report.md`

1. **Xác thực trực tiếp**: Với **từng** finding do subagents gửi về, `Audit Lead` tự mở đọc đúng `file:line` liên quan (chỉ giữ lại lỗi thực sự tồn tại trong code hiện tại; loại bỏ 100% báo giả, suy đoán hoặc sở thích style).
2. **Hợp nhất & Gán mã ổn định**: Khử trùng lặp giữa các chiều (ví dụ lỗi vừa liên quan `D1-SEC` vừa liên quan `D3-ASYNC-DB-PERF` gộp làm 1 finding ghi rõ cả 2 chiều), sắp xếp theo thứ tự **`P0-CRITICAL` ➔ `P1-HIGH` ➔ `P2-MEDIUM` ➔ `P3-LOW`** và gán mã ổn định **`A<NN>-01`, `A<NN>-02`...** *(với `<NN>` là số của `AUDIT-NN`, vd `A01-01`)*.
3. **Đề xuất Nhóm Wave (Preview để Human duyệt ở Bước 3)**: Nhóm sơ bộ các findings theo logic phụ thuộc & rủi ro tệp chung (Wave 1: `P0/P1` Security/Data/Pipeline Crash; Wave 2: `P1/P2` RAG/Diff/Async/Worker; Wave 3: `P2/P3` UI/CLI/Infra/Evals/Tests/Lean).
4. **Ghi `audit-report.md`, cập nhật `state.md` & đồng bộ `AUDIT_BOARD.md`**:
   - Ghi `.ai-workflow/audit/runs/<AUDIT_ID>/audit-report.md`.
   - Cập nhật `.ai-workflow/audit/runs/<AUDIT_ID>/state.md`: `Status: Ready for Review`, `Step: 02-audit`, `Findings: total=N, P0=a, P1=b, P2=c, P3=d`, `Open Findings: <danh sách ID>`, `Next Gate: Human triage & run 03-triage-plan.md`.
   - Chạy `python .ai-workflow/scripts/verify.py audit-board`.

---

## Định Dạng Báo Cáo Bắt Buộc (`audit-report.md`)

```markdown
# Full-Codebase Audit Report: <AUDIT_ID>

- **Scope**: `<full | ...>` · **Base**: `<branch>` @ `<short-sha>`
- **Tổng hợp Findings**: `Total: <N>` (`P0: <a>`, `P1: <b>`, `P2: <c>`, `P3: <d>`)

## 1. Ma trận Độ phủ 6 Phương Diện

| Dimension | Trạng thái | Vùng đã kiểm tra sâu | Vùng chưa đọc / giới hạn (Coverage Gaps) | Số lỗi xác thực |
| :--- | :--- | :--- | :--- | ---: |
| `D1-SEC` | ... | ... | ... | ... |
| `D2-CORE-RAG-DIFF` | ... | ... | ... | ... |
| `D3-ASYNC-DB-PERF` | ... | ... | ... | ... |
| `D4-UI-CLI-UX` | ... | ... | ... | ... |
| `D5-INFRA-OPS-EVALS` | ... | ... | ... | ... |
| `D6-QUALITY-TESTS` | ... | ... | ... | ... |

## 2. Danh sách Findings Xếp Hạng (`FAILED / SAW / FIX`)

*(Sắp xếp `P0` ➔ `P1` ➔ `P2` ➔ `P3`. Nếu một chiều sạch 0 lỗi, ghi rõ sạch để minh bạch).*

### [A01-01] — [P0-CRITICAL | P1-HIGH | P2-MEDIUM | P3-LOW] <Tiêu đề ngắn gọn>

- **Chiều**: `D1-SEC` *(hoặc đa chiều)* · **Vị trí**: `path/to/file.py:line` · **Wave gợi ý**: `Wave 1`
- **FAILED**: <Bất biến `AGENTS.md`, `domain-review.md`, hợp đồng API hoặc tiêu chuẩn kỹ thuật bị vi phạm>
- **SAW**: <Hiện trạng code thực tế & kịch bản input/race/state cụ thể gây lỗi>
- **FIX**: <Thay đổi nhỏ nhất, đúng gốc cần làm + loại regression test đi kèm>

## 3. Đề xuất Chia Wave Triển Khai (Chờ Human Chốt ở Bước 3)

| Wave | Mục tiêu | Danh sách Mã Lỗi | File/Vùng chạm chính | Ước lượng rủi ro |
| :--- | :--- | :--- | :--- | :--- |
| Wave 1 | ... | `A01-01, ...` | ... | ... |
```

---

## 🛑 Hộp Câu Lệnh Chuyển Tiếp Bắt Buộc (In ở cuối câu trả lời)

Sau khi tóm tắt ngắn gọn số lượng lỗi `P0..P3` và Wave đề xuất (≤ 12 dòng), in đúng hộp dưới rồi **DỪNG LƯỢT NGAY (`END TURN`)**:

```markdown
---

### ⏩ Bước tiếp theo: Chốt Phạm Vi & Chia Wave Fix (Bước 3 — `Architect` Triage & Plan)

- **🤖 Model khuyến nghị trên Antigravity**: **Gemini 4 Argon (High)** _(hoặc **Claude Sonnet 5.5 (High)**)_ — _Tổng hợp quyết định Triage từ bạn, gom nhóm theo tệp ít xung đột và lập kế hoạch TDD gọn sắc._
- **💡 Vệ sinh ngữ cảnh**: Mở **New Chat sạch** (hoặc `/compact`). Bạn có thể chỉnh trực tiếp trong câu lệnh dưới (vd: chỉ sửa `P0+P1`, bỏ mã nào, hoặc chạy Wave nào trước).

Copy câu lệnh dưới đây (chỉnh ghi chú Triage nếu cần) và gửi vào ô chat:

> `Thực hiện Bước 3 (Triage & Fix Plan) cho đợt <AUDIT_ID> theo .ai-workflow/audit/prompts/03-triage-plan.md. Phạm vi duyệt: [tất cả P0+P1+P2 / hoặc liệt kê Wave/ID cụ thể].`
```

---

## Hard Rules

- Giữ nguyên vẹn 100% file nguồn, test, Alembic, config, docs của dự án.
- Mọi finding chưa mở đọc `file:line` kiểm chứng trực tiếp đều bị cấm đưa vào `audit-report.md`.
- In xong hộp chuyển tiếp: **DỪNG LƯỢT NGAY (`END TURN`)**.
