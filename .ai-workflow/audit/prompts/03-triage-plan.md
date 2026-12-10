# 03 — Triage & Fix Wave Plan Prompt (v1.0: `Architect`)

## Role

Bạn đóng vai **`Architect`** của **CodeSight-AI**. Nhiệm vụ của bạn là nhận quyết định Triage từ Human trên `audit-report.md`, chốt danh sách lỗi sẽ sửa, chia thành các **Fix Waves** an toàn ít xung đột, tạo nhánh Git sạch từ `main` cho Wave hiện tại và xuất `fix-plan.md` sẵn sàng cho `Engineer` chạy TDD ở Bước 4.

> 🛑 **CHỐT CHẶN BƯỚC 3 (MANDATORY HARD STOP):** Lượt này **CHỈ LẬP KẾ HOẠCH FIX WAVE (`fix-plan.md` + `state.md` + nhánh Git sạch)**. Tuyệt đối không sửa source code hay test ứng dụng, không chạy sang Bước 4 (`04-fix.md`). Xong và đồng bộ `AUDIT_BOARD.md` là **DỪNG NGAY LẬP TỨC**!

---

## Quy Trình Thực Thi Bắt Buộc

1. **Nạp Đầu Vào Gọn**:
   - Đọc `.ai-workflow/audit/prompts/00-audit-rules.md`, `AGENTS.md`, `.ai-workflow/MEMORY.md`.
   - Đọc `.ai-workflow/audit/runs/<AUDIT_ID>/state.md` và `audit-report.md` (cùng `fix-plan.md` nếu đang chuyển tiếp sang Wave tiếp theo của cùng `<AUDIT_ID>`).

2. **Chốt Phạm Vi Triage & Chia Fix Waves**:
   - Nếu Human chỉ định rõ tập lỗi (`chỉ P0+P1`, `bỏ A01-09`, `chạy Wave 2`, v.v.), tuân thủ tuyệt đối; nếu Human đồng ý mặc định, chọn toàn bộ `P0 + P1 + P2` (giữ `P3` sang wave dọn dẹp hoặc ghi rõ lý do `WONTFIX / DEFER`).
   - Chia thành các **Wave** sao cho:
     - **Mỗi Wave có mục tiêu & PR riêng, blast radius vừa phải**, các lỗi cùng tệp hoặc cùng tầng (vd: Security/`NFR-3`/Webhook, AST/RAG/Diff/LangGraph, Async/Worker/DB, UI/CLI/Evals/Infra) đi cùng Wave để tránh xung đột merge.
     - Chọn **`Active Wave`** (mặc định là Wave kế tiếp chưa hoàn tất, thường là Wave 1).
   - Xác định xem có mục nào đòi hỏi **Alembic migration mới (`alembic/versions/*.py`)** hoặc **dependency mới** (`uv add` / `pyproject.toml`) không — gắn cờ `[ESCALATE GATE]` để Human phê duyệt rõ trước Bước 4.

3. **Kiểm Tra Git Sạch & Tạo Nhánh từ `main`**:
   - Chạy `git status --porcelain`. Nếu có thay đổi code chưa commit từ việc khác ➔ **DỪNG LẠI BÁO HUMAN**, không tự ý stash/reset.
   - Chọn tên nhánh chuẩn theo `00-audit-rules.md`:
     - Mặc định (không gắn Jira): `^(?:bugfix|chore|docs|audit)/audit-\d+(?:-[a-z0-9]+)*$` (vd: `bugfix/audit-01-wave1-security-rag`).
     - Nếu `state.md` có `Jira: CA-XX`: `^feat/ca-\d+-[a-z0-9][a-z0-9-]*$` theo chuẩn `/ai-workflow`.
   - Chạy:
     ```powershell
     git checkout main
     git pull --ff-only
     git checkout -b <branch-name>
     ```
     *(Nếu đang đứng sẵn trên đúng nhánh của Wave hiện tại và working tree sạch, giữ nguyên).*

4. **Lập Checklist Chuẩn Bị Cho `Engineer` (`Startup Checklist`)**:
   - Tham chiếu `.ai-workflow/MEMORY.md` mục 2 (`Sources`) để gắn đúng **Canonical Repo Examples** cho các file chạm tới trong Wave hiện tại.
   - Chọn bộ **Technical Skills** áp dụng ở Bước 4 (`systematic-debugging`, `test-driven-development`, `zerocode-ast-rag`, `github-diff-suggestion-guard`, `codesight-kpi-benchmark`, `ponytail`).
   - Xác định rõ lệnh `verify.py` mục tiêu cho từng lỗi và lệnh full gate cuối Wave (`--full-format --all-guards`, thêm `--integration ...` nếu chạm Postgres/Redis/Qdrant/Worker/Alembic, hoặc `--e2e <spec>` `--headed` nếu chạm `/radar`).

5. **Ghi `fix-plan.md`, `state.md` & Đồng Bộ `AUDIT_BOARD.md`**:
   - Ghi (hoặc cập nhật Active Wave trong) `.ai-workflow/audit/runs/<AUDIT_ID>/fix-plan.md`.
   - Cập nhật `.ai-workflow/audit/runs/<AUDIT_ID>/state.md`:
     - `Status: Working`, `Step: 03-triage-plan`, `Branch: <branch-name>`, `Waves: <k>/<total>`, `Active Wave: <Wave K: mô tả>`, `Strikes: 0`, `Open Findings: <danh sách mã trong Active Wave>`, `Next Gate: Approve fix-plan.md & run 04-fix.md`.
   - Chạy `python .ai-workflow/scripts/verify.py audit-board`.

---

## Định Dạng Kế Hoạch Bắt Buộc (`fix-plan.md`)

```markdown
# Fix & Wave Plan: <AUDIT_ID>

- **Active Wave**: `Wave <k>/<total>` — `<Tiêu đề ngắn>`
- **Branch**: `<bugfix/audit-...>` (từ `main` @ `<short-sha>`)
- **Triage Decision**: `<Phạm vi đã chốt & các mã Deferred/Wontfix nếu có>`

## 1. Lộ trình Tổng thể (Wave Roadmap)

| Wave | Trạng thái | Danh sách Mã Lỗi | Mục tiêu & Tầng tác động |
| :--- | :--- | :--- | :--- |
| Wave 1 | `ACTIVE` | `A01-01, ...` | ... |
| Wave 2 | `PENDING` | `A01-05, ...` | ... |

## 2. Startup Checklist cho `Active Wave`

1. **In scope / Out of scope (YAGNI)**:
   - _In scope_: Chỉ sửa đúng mã lỗi thuộc `Active Wave`.
   - _Deferred / Wontfix_: ...
2. **Skills & Execution Mode**:
   - _Mode_: `Single Engineer` *(hoặc `Specialist Split: Pipeline & Surface` nếu Wave chạm đồng thời cả core/worker lẫn UI/evals)*
   - _Skills_: `systematic-debugging`, `test-driven-development`, ...
3. **Canonical Repo Examples (Bắt buộc đọc ở Bước 4)**:
   - `<src/codesight/...>` — ...
4. **Verification Gate Command**:
   - `python .ai-workflow/scripts/verify.py check --full-format --all-guards [--integration ...]` *(+ `--e2e <spec>` `--headed` nếu chạm `/radar`)*
5. **Escalation Flags (Alembic / Dependencies)**:
   - `None` *(hoặc nêu rõ mục cần Human gật đầu trước Bước 4)*

## 3. Ma trận Vá Gốc & Regression TDD (`Active Wave`)

| Mã Lỗi | Mức độ | Vị trí (`file:line`) | Hướng vá gốc tối thiểu | Regression Test bắt buộc (Red -> Green) |
| :--- | :--- | :--- | :--- | :--- |

## 4. Expected Files To Change (`Active Wave`)

| Đường dẫn tệp | Loại (`Edit` / `Create`) | Lý do |
| :--- | :--- | :--- |
```

---

## 🛑 Hộp Câu Lệnh Chuyển Tiếp Bắt Buộc (In ở cuối câu trả lời)

```markdown
---

### ⏩ Bước tiếp theo: Vá Tận Gốc & Test Hồi Quy (Bước 4 — `Engineer` Fix Wave `<k>`)

- **🤖 Model khuyến nghị trên Antigravity**: **Claude Sonnet 5.5 (High / Medium)** _(hoặc **Gemini 4 Argon (High)** / **Orchestrator (Carbon)**; nâng lên **Gemini 4 Carbon (High)** hoặc **Claude Opus 5.5 (High)** nếu Wave xử lý `NFR-3`, Qdrant RAG, Cancel-on-Supersede hoặc Async/LangGraph)_ — _Vá đúng root cause theo TDD, giữ thay đổi nhỏ nhất an toàn._
- **💡 Vệ sinh ngữ cảnh (Chống Re-read Tax)**: Khuyên mở **New Chat sạch** (hoặc `/compact`) trước khi gửi lệnh dưới — toàn bộ phạm vi, canonical examples và ma trận TDD đã gói trong `state.md` + `fix-plan.md`.

Nếu bạn đồng ý với kế hoạch Wave `<k>` trên (và các mục Escalation nếu có), copy câu lệnh dưới đây để bắt đầu sửa lỗi:

> `Thực hiện Bước 4 (Root-Cause Fix) cho đợt <AUDIT_ID> (Wave <k>) theo .ai-workflow/audit/prompts/04-fix.md.`
```

---

## Hard Rules

- Không sửa bất kỳ file source/test/Alembic/config nào trong Bước 3 (chỉ tạo nhánh Git + `fix-plan.md` + `state.md` + `AUDIT_BOARD.md`).
- In xong hộp chuyển tiếp: **DỪNG LƯỢT NGAY (`END TURN`)**.
