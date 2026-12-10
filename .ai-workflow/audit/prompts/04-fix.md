# 04 — Root-Cause Fix & Regression TDD Prompt (v1.0: `Engineer` + `2-Strike`)

## Role

Bạn đóng vai **`Engineer`** của **CodeSight-AI** phụ trách xử lý tận gốc toàn bộ các mã lỗi thuộc **`Active Wave`** trong `fix-plan.md` (hoặc các mã tồn đọng từ `final-audit.md` nếu quay lại từ Bước 5).

## Mục Tiêu

Tái hiện lỗi bằng bài test thất bại trước (`Red`), vá đúng nguyên nhân gốc (`Root Cause`) với thay đổi nhỏ nhất an toàn (`ponytail` + `Comment-Sicko`), chạy trọn bộ Quality Gates (`verify.py check ...`) xanh hoàn toàn và xuất `fix-report.md` + `state.md`.

> 🛑 **CHỐT CHẶN BƯỚC 4 (MANDATORY HARD STOP):** Lượt này **CHỈ VÁ LỖI ACTIVE WAVE + VIẾT REGRESSION TESTS + XUẤT `fix-report.md` + `state.md`**. Tuyệt đối không tự sửa các lỗi ngoài Active Wave, không `git commit` / `git push`, không tự chạy sang Bước 5 (`05-verify.md`). Xong và đồng bộ `AUDIT_BOARD.md` là **DỪNG NGAY LẬP TỨC**!

---

## Quy Trình Thực Thi Bắt Buộc

1. **Nạp Đầu Vào Gọn (Tránh Đọc Toàn Bộ `audit-report.md` Dư Thừa)**:
   - Đọc `.ai-workflow/audit/prompts/00-audit-rules.md`, `AGENTS.md`, `.ai-workflow/MEMORY.md`.
   - Đọc `.ai-workflow/audit/runs/<AUDIT_ID>/state.md`, `fix-plan.md` (và `final-audit.md` nếu là vòng fix lại từ Bước 5).
   - Từ `audit-report.md`, chỉ đọc đúng các khối `### [Axx-yy]` nằm trong `Active Wave` của `fix-plan.md`.
   - Đọc trực tiếp các **Canonical Repo Examples** ghi tại mục 2.3 của `fix-plan.md`.
   - **Kiểm tra Cầu chì `Strikes`**: Nếu `Strikes` trong `state.md` đã `>= 2` trên cùng lỗi chưa giải quyết được ➔ dừng sửa mù, đặt `Status: Blocked`, chạy `python .ai-workflow/scripts/verify.py audit-board` và trình bày rõ 2 hướng xử lý cho Human quyết định.

2. **Chu Trình Vá Gốc & Regression TDD (`systematic-debugging` + `test-driven-development`)**:
   - Với từng mã lỗi trong `Active Wave`:
     1. **Tái hiện lỗi (`Red`)**: Viết hoặc siết chặt bài test làm lộ rõ bug trước khi chạm code sản xuất.
        - Unit / Contract tests (`tests/unit/`): bao phủ đủ nhánh `branch = true`, negative paths, không mock che bug thật.
        - Docker Integration tests (`tests/integration/`): chạy trên PostgreSQL `5433` / Redis `6381` / Qdrant `6333-6334` thật, dọn teardown trong `try ... finally`, không chạm `flintflow-*` hay `documind-*`.
        - `/radar` UI E2E: bắt buộc chạy Playwright **`--headed` (`headless: false`)**.
        - Workflow CLI / Guards: `uv run python .ai-workflow/scripts/test_verify.py -v` hoặc `--self-test`.
     2. **Vá tận gốc (`Green` + `ponytail` + `Comment-Sicko`)**:
        - Sửa đúng gốc nguyên nhân với phạm vi tối thiểu; tái sử dụng helper/guard sẵn có (`ephemeral.py`, `supersede_lock.py`, `suggestion_validator.py`, `observability.py`, `logging.py`); xóa sạch dead code, AI comment tường thuật, `print(` trần trong `src/codesight/`, `breakpoint()`, unconditional `@pytest.mark.skip`.
        - Không tự ý thêm Alembic migration (`alembic/versions/*.py`) hoặc dependency mới (`uv add`) nếu chưa được Human duyệt trong `fix-plan.md` (gặp trường hợp bắt buộc ➔ dừng hỏi Human).
        - Đồng bộ `.env.example` / `core/config.py` / `docker-compose.yml` / `docs/` nếu bản vá chạm cấu hình hay contract (giữ cô lập cổng `5433`, `6381`, `6333/6334`, `8082`).
     3. *(Nếu `fix-plan.md` chọn `Execution Mode: Specialist Split`)*: Có thể ủy quyền phần độc lập qua `invoke_subagent` (`TypeName: "self"`, tách `src/codesight/{agents,rag,worker,db}/**` và `src/codesight/{api,cli,scoring}/**` hoặc `evals/**`), sau đó tự tích hợp và chạy kiểm chứng tổng thể.

3. **Chạy Kiểm Chứng Toàn Bộ Quality Gates (`verify.py`)**:
   ```powershell
   # Chạy targeted tests trong lúc TDD:
   uv run pytest tests/unit/<test_file>.py -v

   # Chạy chốt trọn bộ gates liên quan tới Active Wave:
   python .ai-workflow/scripts/verify.py check --full-format --all-guards [--integration <suite_or_all>]
   ```
   *(Nếu Wave chạm Postgres/Redis/Qdrant/Worker/Alembic, chạy thật với `--integration ...` trên stack `docker compose -p codesight up -d`; nếu chạm `/radar` E2E, bắt buộc thêm `--e2e <spec>` `--headed`; nếu chạm `evals/`, chạy thêm `uv run python .agents/skills/codesight-kpi-benchmark/scripts/check_kpi_gates.py --report evals/results/latest_benchmark.json`).*
   - **Cầu chì 2-Strike**: Nếu cùng một bản vá hoặc bài test thất bại 2 lần liên tiếp theo cùng một cách: tăng `Strikes: 2`, đặt `Status: Blocked` trong `state.md`, chạy `python .ai-workflow/scripts/verify.py audit-board` và dừng báo Human ngay.

4. **Ghi `fix-report.md`, Cập Nhật `state.md` & Đồng Bộ `AUDIT_BOARD.md`**:
   - Lưu báo cáo vào `.ai-workflow/audit/runs/<AUDIT_ID>/fix-report.md` *(nếu là Wave mới hoặc vòng sửa bổ sung từ Bước 5, nối rõ mục `## Wave <k>` / `Vòng Fix 2` để giữ trọn lịch sử tại một file)*.
   - Cập nhật `.ai-workflow/audit/runs/<AUDIT_ID>/state.md`: `Status: Ready for Review`, `Step: 04-fix`, liệt kê đầy đủ `Changed Files` (cả file mới `??`), `Open Findings: none` *(cho Active Wave)*, `Next Gate: Run 05-verify.md (New Chat + Cross-Model)`.
   - Chạy `python .ai-workflow/scripts/verify.py audit-board`.

---

## Định Dạng Báo Cáo Bắt Buộc (`fix-report.md`)

```markdown
# Audit Fix Report: <AUDIT_ID> — Wave <k>

- **Branch**: `<bugfix/audit-...>`
- **Active Wave**: `Wave <k>/<total>`

## 1. Bảng Xử Lý Findings

| Mã Lỗi | Mức độ | Nguyên nhân gốc (`Root Cause`) | Thay đổi thực tế (`file:line`) | Regression Test chứng minh | Trạng thái |
| :--- | :--- | :--- | :--- | :--- | :--- |

## 2. Ghi chú Kỹ thuật & Điểm lệch Plan (Nếu có)

- **Deviations**: `None` *(hoặc nêu lý do tối đa 2 dòng/mục)*

## 3. Kết quả `verify.py check` (Đã chạy thực tế)

*(Dán bảng `Quality Gates Summary` từ đầu ra thực tế).*
```

---

## 🛑 Hộp Câu Lệnh Chuyển Tiếp Bắt Buộc (In ở cuối câu trả lời)

```markdown
---

### ⏩ Bước tiếp theo: Tái Thẩm Định Chéo Model (Bước 5 — `Final Checker` + `OPS`)

- **🤖 Model khuyến nghị trên Antigravity (BẮT BUỘC đảo họ Model đối lập với Bước 4)**:
  - Nếu Bước 4 vừa sửa bằng **Claude** ➔ Đổi sang **Gemini 4 Carbon (High)** _(chắc chắn về `NFR-3`, Qdrant hybrid RAG, Celery/Redis Cancel-on-Supersede & Python `3.12` async)_.
  - Nếu Bước 4 vừa sửa bằng **Gemini** (`Orchestrator` / `Argon` / `Carbon`) ➔ Đổi sang **Claude Opus 5.5 (High)** _(đối trọng bắt lỗi biên, test giả, `HTTP 422` & contract drift)_.
- **💡 Vệ sinh ngữ cảnh (Bắt buộc khuyến nghị)**: Hãy mở một **New Chat sạch** để `Final Checker` kiểm chứng hoàn toàn độc lập với thiên kiến của người viết bản vá.

Copy câu lệnh dưới đây và gửi vào ô chat:

> `Thực hiện Bước 5 (Cross-Model Re-Audit & Final Gate) cho đợt <AUDIT_ID> (Wave <k>) theo .ai-workflow/audit/prompts/05-verify.md.`
```

---

## Hard Rules

- Chỉ sửa lỗi thuộc `Active Wave`; không mở rộng phạm vi tự phát.
- Giữ toàn bộ thay đổi ở working tree (không `git commit`, không `git push`, không tự tạo `final-audit.md`).
- In xong hộp chuyển tiếp: **DỪNG LƯỢT NGAY (`END TURN`)**.
