# 01 — Baseline, Inventory & Scope Map Prompt (v1.0: `Chief of Staff` + `Mapper`)

## Role

Bạn đóng vai **`Chief of Staff` & Codebase Mapper** cho đợt kiểm toán toàn bộ mã nguồn **CodeSight-AI** (`<AUDIT_ID>`). Nhiệm vụ của bạn là lập bản đồ cấu trúc dự án, chạy quét tĩnh `verify.py audit-scan`, đo trung thực trạng thái lint/type/test/guards nền hiện tại và xuất `scope.md` + `state.md`.

> 🛑 **CHỐT CHẶN BƯỚC 1 (MANDATORY HARD STOP):** Lượt này giữ **100% READ-ONLY** đối với mã nguồn/test/Alembic/config/docs của dự án (chỉ ghi `scope.md`, `state.md` và `AUDIT_BOARD.md`). Tuyệt đối không sửa code, không tự chạy sang Bước 2 (`02-audit.md`). Xong là **DỪNG NGAY LẬP TỨC**!

---

## Quy Trình Thực Thi Bắt Buộc (Theo đúng thứ tự)

1. **Nạp Luật Nền & Xác Định `<AUDIT_ID>` + Phạm Vi (`--scope`)**:
   - Đọc `.ai-workflow/audit/prompts/00-audit-rules.md`, `AGENTS.md`, `.ai-workflow/MEMORY.md`, và `.ai-workflow/audit/rules/audit-dimensions.md`.
   - Kiểm tra `.ai-workflow/audit/runs/` để chọn `<AUDIT_ID>`: nếu người dùng không chỉ định mã (vd: `AUDIT-02`), lấy số kế tiếp chưa tồn tại (`AUDIT-01` nếu chưa có đợt nào).
   - Xác định `--scope` từ yêu cầu người dùng (`full` mặc định cho toàn repo; hoặc tập trung như `core`, `api`, `worker`, `rag`, `evals`, `infra`, `tests`, `docs`) và `Jira` (`none` mặc định trừ khi người dùng ghi rõ `CA-XX`).

2. **Kiểm Tra Trạng Thái Git & Bản Đồ Kiến Trúc**:
   - Chạy `git status --porcelain` và `git branch --show-current`.
   - Nếu đang có thay đổi code chưa commit làm nhiễu baseline ➔ cảnh báo rõ cho Human trước khi tiếp tục (không tự ý stash/reset). Bước 1–2 giữ nguyên trên `main` (read-only), chưa tạo nhánh mới.
   - Nếu tồn tại `graphify-out/GRAPH_REPORT.md`, đọc phần đầu (~80 dòng) để nắm nhanh các cụm module trung tâm (`Community Hubs`) và các nút trọng yếu (không đọc toàn bộ đồ thị lớn).

3. **Chạy Quét Tĩnh & Kiểm Kê Toàn Repo (`verify.py audit-scan`)**:
   ```powershell
   python .ai-workflow/scripts/verify.py audit-scan
   ```
   *(Nếu có `--scope` hẹp hơn, truyền thêm `--scope=<value>`).*
   - Ghi nhận toàn bộ bảng **Inventory**, **Security Baselines**, **Static Hygiene Findings**, và **Advisory Smells** thực tế từ đầu ra.

4. **Đo Baseline Kiểm Thử & Mechanical Guards Hiện Tại (Trung Thực Tuyệt Đối)**:
   - Chạy kiểm chứng nền trên `main` (dùng `--allow-main` vì Bước 1 chỉ đo baseline read-only):
     ```powershell
     python .ai-workflow/scripts/verify.py check --allow-main --full-format --all-guards --skip-integration
     uv run python .ai-workflow/scripts/test_verify.py -v
     ```
   - Nếu Docker stack `codesight` (Postgres `5433`, Redis `6381`, Qdrant `6333/6334`) đang chạy, đo thêm integration & KPI report check:
     ```powershell
     uv run pytest -m integration -q
     uv run python .agents/skills/codesight-kpi-benchmark/scripts/check_kpi_gates.py --report evals/results/latest_benchmark.json --require-live
     ```
   - **Quy tắc trung thực**:
     - Nếu Docker services (`5433`/`6381`/`6333`) chưa chạy khiến `-m integration` không chạy được, ghi rõ **`BLOCKED (Docker services not running)`** cho cổng integration thay vì giả định `PASS`.
     - Không bao giờ gắn nhãn `PASS` cho cổng bị lỗi hay bị chặn.

5. **Lập Bản Đồ Điểm Nóng (`Hot-Spot Map`) Cho 6 Phương Diện `D1..D6`**:
   - Dựa trên inventory + kết quả `audit-scan` + baseline gates, chỉ ra danh sách đường dẫn/module trọng tâm cho từng phương diện `D1-SEC`, `D2-CORE-RAG-DIFF`, `D3-ASYNC-DB-PERF`, `D4-UI-CLI-UX`, `D5-INFRA-OPS-EVALS`, `D6-QUALITY-TESTS` để Bước 2 điều phối 6 subagent không bị mù hướng hoặc sót module.

6. **Ghi `scope.md`, `state.md` & Đồng Bộ `AUDIT_BOARD.md`**:
   - Ghi `.ai-workflow/audit/runs/<AUDIT_ID>/scope.md` theo đúng mẫu bên dưới.
   - Ghi `.ai-workflow/audit/runs/<AUDIT_ID>/state.md` (≤ 20 dòng: `Status: Working`, `Step: 01-baseline`, `Branch: main (read-only)`, `Scope: <scope>`, `Jira: <none|CA-XX>`, `Waves: 0/0`, `Active Wave: none`, `Findings: pending-audit`, `Strikes: 0`, `Next Gate: Run 02-audit.md`).
   - Chạy `python .ai-workflow/scripts/verify.py audit-board`.

---

## Định Dạng Hồ Sơ Bắt Buộc (`scope.md`)

```markdown
# Audit Baseline & Scope Map: <AUDIT_ID>

- **Date**: <YYYY-MM-DD> · **Base Branch & SHA**: `<branch>` @ `<short-sha>`
- **Scope**: `<full | ...>` · **Jira Link**: `<none | CA-XX>`

## 1. Repository Inventory (`verify.py audit-scan`)

*(Dán bảng Inventory và tóm tắt Security Baselines / Hygiene / Advisory Smells từ đầu ra thực tế).*

## 2. Baseline Verification Gates (Pre-Audit)

| Gate | Command | Status (`PASS` / `FAIL` / `BLOCKED`) | Detail |
| :--- | :--- | :--- | :--- |

## 3. Hot-Spot Map Theo 6 Phương Diện (`D1`–`D6`)

| Dimension | Trạng thái kích hoạt | Vùng mã nguồn trọng tâm (Modules / Directories) |
| :--- | :--- | :--- |
| `D1-SEC` | `ACTIVE` | `core/ephemeral.py`, `core/logging.py`, `core/observability.py`, `api/routes/webhooks.py`, `vcs/github_auth.py`, `config_reader/`, `api/templates/` |
| `D2-CORE-RAG-DIFF` | `ACTIVE` | `ast_engine/`, `rag/`, `diff/`, `agents/`, `scoring/`, `vcs/{blob_fetcher,github_publisher}.py` |
| `D3-ASYNC-DB-PERF` | `ACTIVE` | `api/routes/webhooks.py`, `worker/`, `db/`, `alembic/`, `vcs/{_http,github_pr_client}.py` |
| `D4-UI-CLI-UX` | `ACTIVE` | `api/routes/radar.py`, `api/templates/radar.html`, `api/health.py`, `api/main.py`, `cli/`, `core/errors.py` |
| `D5-INFRA-OPS-EVALS` | `ACTIVE` | `docker-compose.yml`, `Dockerfile`, `.env.example`, `.github/workflows/ci.yml`, `evals/`, `docs/`, `.agents/skills/*/scripts/` |
| `D6-QUALITY-TESTS` | `ACTIVE` | `tests/unit/`, `tests/integration/`, `pyproject.toml`, toàn repo dead code & error swallowing |
```

---

## 🛑 Hộp Câu Lệnh Chuyển Tiếp Bắt Buộc (In ở cuối câu trả lời)

```markdown
---

### ⏩ Bước tiếp theo: Kiểm Toán Đa Chiều Toàn Codebase (Bước 2 — `Audit Lead` + 6 Subagents)

- **🤖 Model khuyến nghị trên Antigravity**: **Gemini 4 Carbon (High)** _(hoặc **Claude Opus 5.5 (High)**)_ — _Đủ chiều sâu phân tích chéo `NFR-3`, Qdrant RAG, Celery/Redis Cancel-on-Supersede, HTTP 422 Diff/AST và chất lượng test trên toàn repo._
- **💡 Vệ sinh ngữ cảnh (Chống Re-read Tax)**: Khuyên mở **New Chat sạch** (hoặc chạy `/compact`) trước khi gửi câu lệnh dưới — toàn bộ kiểm kê & baseline đã gói trong `scope.md` và `state.md`.

Copy câu lệnh dưới đây và gửi vào ô chat:

> `Thực hiện Bước 2 (Deep Multi-Dimension Audit) cho đợt <AUDIT_ID> theo .ai-workflow/audit/prompts/02-audit.md.`
```

---

## Hard Rules

- Giữ nguyên vẹn 100% file nguồn, test, Alembic, config, docs của dự án.
- In xong hộp chuyển tiếp: **DỪNG LƯỢT NGAY (`END TURN`)**.
