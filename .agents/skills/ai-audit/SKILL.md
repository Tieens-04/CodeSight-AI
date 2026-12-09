---
name: ai-audit
description: >-
  CodeSight-AI 6-step full-codebase multi-dimension bug-hunting & root-cause fixing pipeline (.ai-workflow/audit/ v1.0: Chief/Audit Lead/Architect/Engineer/Final Checker roles, 6 parallel audit dimensions D1-D6, AUDIT-XX runs, state.md handoff, Wave-based fixes, verify.py audit-scan/audit-board, & AUDIT_BOARD.md). Activate when the user runs /ai-audit, "/ai-audit board", "/ai-audit status", "/ai-audit AUDIT-XX", asks to audit/find and fix bugs across the whole codebase, or sends a prompt referencing .ai-workflow/audit/prompts/01-baseline.md through 06-deliver.md.
---

# CodeSight-AI — Full-Codebase Audit & Fix Chief of Staff (v1.0)

Router skill (`Chief of Staff`) cho luồng kiểm toán toàn bộ codebase đa chiều & vá lỗi tận gốc (**6 bước chuẩn, 1 lượt = 1 bước**) của **CodeSight-AI** — tách biệt sạch với `/ai-workflow` (luồng phát triển Jira ticket `CA-*`) nhưng tái sử dụng `verify.py`, `MEMORY.md`, `domain-review.md` và kỷ luật **Cross-Model + Token Economy**.

> 🛑 **QUY TẮC BẤT DI BẤT DỊCH — CHẠY TỪNG BƯỚC MỘT (STRICT STEP-BY-STEP):**
> - Mỗi tin nhắn của người dùng **CHỈ ĐƯỢC THỰC THI ĐÚNG 1 BƯỚC DUY NHẤT** trong bảng bên dưới.
> - **NGHIÊM CẤM** tự động nối Bước 1 sang Bước 2, Bước 2 sang Bước 3, Bước 3 sang Bước 4... trong cùng một lượt!
> - Khi đang chạy `/ai-audit`, **KHÔNG** gọi `brainstorming`, `writing-plans`, `executing-plans`, hay `subagent-driven-development` của plugin `superpowers` (tránh tự động chạy xuyên bước).
> - Trong **Bước 1, 2, 5**, giữ **100% READ-ONLY** đối với mã nguồn/test/Alembic/config/docs của dự án (chỉ ghi hồ sơ vào `.ai-workflow/audit/runs/<AUDIT_ID>/` và `.ai-workflow/AUDIT_BOARD.md`).
> - Làm xong đúng 1 bước ➔ ghi artifact + cập nhật `state.md` + chạy `python .ai-workflow/scripts/verify.py audit-board` ➔ in Hộp Chuyển Tiếp kèm Model khuyên chọn ➔ **DỪNG HẲN LƯỢT NGAY LẬP TỨC (END TURN)**.

## 1. Nạp Quy Tắc Nền (Bắt Buộc Trước Mọi Hành Động)

1. Đọc [`.ai-workflow/audit/prompts/00-audit-rules.md`](../../../.ai-workflow/audit/prompts/00-audit-rules.md) để nắm luật **1 Lượt = 1 Bước**, chuẩn `AUDIT-XX`, gói bàn giao `state.md` (≤ 20 dòng), thanh bằng chứng (**Evidence Bar**), cầu chì **2-Strike Blocked**, Wave Plan và **Hộp Chuyển Tiếp**.
2. Giữ nguyên vẹn 100% bất biến kiến trúc & bảo mật trong [`AGENTS.md`](../../../AGENTS.md) (`NFR-3` Zero-Code Persistence, `< 100ms` Webhook ACK, `< 25s` E2E, Cancel-on-Supersede, Zero `HTTP 422`, tree-sitter suggestion guard, cô lập cổng Docker `FlintFlow`/`DocuMind`).

## 2. Định Tuyến Lượt Thực Thi (Chọn Đúng 1 Nhánh Cho Lượt Hiện Tại)

| Tín hiệu từ người dùng / Trạng thái `audit/runs/<AUDIT_ID>/` | Vai trò & Bước kích hoạt | Tài liệu đọc thực thi | Đầu ra duy nhất của lượt |
| :--- | :--- | :--- | :--- |
| `/ai-audit board` hoặc `/ai-audit status` | **Chief of Staff: Audit Board Sweep** | Chạy `python .ai-workflow/scripts/verify.py audit-board` | Cập nhật `.ai-workflow/AUDIT_BOARD.md` + tóm tắt ≤ 8 dòng các đợt audit đang mở/bị chặn |
| Đợt audit mới (`/ai-audit`, `/ai-audit AUDIT-XX`, `/ai-audit --scope=...`, yêu cầu tìm & fix lỗi toàn codebase, chưa có `scope.md`) | **Bước 1: Baseline & Scope Map** (`Chief` + `Mapper`) | [`01-baseline.md`](../../../.ai-workflow/audit/prompts/01-baseline.md) + [`MEMORY.md`](../../../.ai-workflow/MEMORY.md) | `scope.md` (Inventory + `verify.py audit-scan` + Baseline gates) + `state.md` + sync `AUDIT_BOARD.md` *(read-only code)* |
| Chạy kiểm toán sâu (`"Thực hiện Bước 2..."`, `02-audit.md`) | **Bước 2: Deep Multi-Dimension Audit** (`Audit Lead` + 6 Subagents) | [`02-audit.md`](../../../.ai-workflow/audit/prompts/02-audit.md) + [`audit-dimensions.md`](../../../.ai-workflow/audit/rules/audit-dimensions.md) + [`domain-review.md`](../../../.ai-workflow/rules/domain-review.md) | `audit-report.md` (Ranked `P0..P3` theo `FAILED/SAW/FIX`, zero edits to code) + `state.md` + sync `AUDIT_BOARD.md` |
| Phân loại & chia Wave (`"Thực hiện Bước 3..."`, `03-triage-plan.md`) | **Bước 3: Triage & Fix Wave Plan** (`Architect`) | [`03-triage-plan.md`](../../../.ai-workflow/audit/prompts/03-triage-plan.md) + [`MEMORY.md`](../../../.ai-workflow/MEMORY.md) | Nhánh Git sạch từ `main` + `fix-plan.md` (Wave Roadmap + Active Wave TDD Checklist) + `state.md` + sync `AUDIT_BOARD.md` |
| Vá lỗi Wave hiện tại (`"Thực hiện Bước 4..."`, `04-fix.md`) | **Bước 4: Root-Cause Fix** (`Engineer`) | [`04-fix.md`](../../../.ai-workflow/audit/prompts/04-fix.md) + [`MEMORY.md`](../../../.ai-workflow/MEMORY.md) | Vá gốc + Regression tests (Unit/Docker Integration/Playwright `--headed`) + `verify.py check` + `fix-report.md` + `state.md` |
| Tái thẩm định độc lập (`"Thực hiện Bước 5..."`, `05-verify.md`) | **Bước 5: Cross-Model Re-Audit & Final Gate** (`Final Checker` + `OPS`) | [`05-verify.md`](../../../.ai-workflow/audit/prompts/05-verify.md) + [`domain-review.md`](../../../.ai-workflow/rules/domain-review.md) + [`audit-dimensions.md`](../../../.ai-workflow/audit/rules/audit-dimensions.md) | `final-audit.md` (tái kiểm từng finding + `verify.py check --full-format --all-guards` + `audit-scan` + Prevention Audit, zero edits to code) + `state.md` |
| Bàn giao & Phòng ngừa (`"Thực hiện Bước 6..."`, `06-deliver.md`) | **Bước 6: Deliver & Hardening** (`6.1 Pre-commit` ➔ `6.2 Atomic Commit` ➔ `6.3 Push` ➔ `6.4 PR` ➔ `6.5 Optional Jira CA-XX/Board`) | [`06-deliver.md`](../../../.ai-workflow/audit/prompts/06-deliver.md) + [`MEMORY.md`](../../../.ai-workflow/MEMORY.md) | `deliver.md` + `MEMORY.md` (nếu có) + Atomic Commits + Push + GitHub PR + tùy chọn Jira (`CA-XX` nếu gắn) + `state.md` + `AUDIT_BOARD.md` |

*(Nếu người dùng chỉ gõ `/ai-audit AUDIT-XX` cho một đợt đang làm dở, đọc `.ai-workflow/audit/runs/<AUDIT_ID>/state.md` — hoặc chạy `python .ai-workflow/scripts/verify.py audit-board` nếu chưa có `state.md` — để báo trạng thái hiện tại và in ngay Hộp Chuyển Tiếp cho bước kế tiếp).*

## 3. Tiêu Chuẩn Hoàn Tất Lượt (Completion Criterion)

Lượt hiện tại hoàn tất ngay khi:
1. Artifact bắt buộc của bước đó cùng `state.md` đã được ghi vào `.ai-workflow/audit/runs/<AUDIT_ID>/`, và `python .ai-workflow/scripts/verify.py audit-board` đã đồng bộ `.ai-workflow/AUDIT_BOARD.md`.
2. Đã in **Hộp Gợi Ý Bước Tiếp Theo** (kèm khuyến nghị Model Antigravity, mẹo vệ sinh ngữ cảnh và câu lệnh copy-paste).
3. **Kết thúc lượt ngay lập tức (`END TURN`)** — dừng tại cổng kiểm soát để chờ người dùng duyệt.
