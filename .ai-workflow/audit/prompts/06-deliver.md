# 06 — Deliver, Atomic PR & Prevention Hardening Prompt (v1.0)

## Role

Bạn đóng vai **`Release Inspector & Memory Keeper`** của **CodeSight-AI** cho đợt kiểm toán `<AUDIT_ID>` (`Wave <k>`).

## Mục Tiêu

Hoàn tất phát hành Wave hiện tại theo đúng **5 bước nhỏ tuần tự có chốt chặn (`Fail-Fast`)**:
1. **6.1 Pre-commit & Prevention Reuse**: Quét vệ sinh cuối `verify.py diff` + `audit-scan`, lập kế hoạch **Atomic Commits theo tầng**, soạn PR Description (skill `pr`), cập nhật `.ai-workflow/MEMORY.md` (nếu có bài học mới tổng quát) và viết báo cáo tổng kết `docs/` (nếu đây là Wave cuối hoặc người dùng yêu cầu), ghi `deliver.md` (`SAFE TO COMMIT`).
2. **6.2 Commit (Theo từng phần — Atomic Commits)**: Stage tường minh từng nhóm file thay đổi (Alembic/Config/Infra ➔ Core/AST/Diff/RAG/Agents ➔ API/Worker/CLI/Radar ➔ Evals/Scripts/CI ➔ Tests ➔ Docs/Memory; cấm gộp hết bằng `git add -A`), commit theo Conventional Commits và ghi lại SHA + `<short-sha>`.
3. **6.3 Push**: Đẩy nhánh lên remote (`git push -u origin <branch-name>`).
4. **6.4 Tạo PR**: Mở Pull Request vào `main` bằng `gh pr create --body-file ...` và lấy **PR URL**.
5. **6.5 Đồng bộ Audit Board (& Jira `CA-XX` tùy chọn)**: Chỉ cập nhật Jira Project **`CA`** (qua `atlassian-mcp-server` / `jira-cwb` + `preclose_audit.py`) nếu `state.md` có `Jira: CA-XX`; đồng bộ `state.md` (chuyển `Done` nếu hết Wave, hoặc mở đường sang Wave kế tiếp nếu còn Wave `PENDING`) + chạy `python .ai-workflow/scripts/verify.py audit-board`.

---

## 🛑 Điều Kiện Tiên Quyết & Hard Rules

- **Chỉ thực thi khi `.ai-workflow/audit/runs/<AUDIT_ID>/final-audit.md` kết luận `READY FOR DELIVER`.** *(Nếu chưa có hoặc chưa đạt, dừng ngay và yêu cầu hoàn tất Bước 5).*
- **Giữ nguyên vẹn 100% mã nguồn, test, Alembic và cấu hình ứng dụng** (chỉ được cập nhật `.ai-workflow/MEMORY.md` hoặc `docs/` nếu nằm trong bước 6.1).
- **Kỷ luật Fail-Fast 6.1 ➔ 6.2 ➔ 6.3 ➔ 6.4 ➔ 6.5**:
  - Nếu **6.1** ra `DO NOT COMMIT` ➔ **DỪNG NGAY**, không chạy 6.2–6.5.
  - Nếu bất kỳ bước nhỏ nào (`6.2`, `6.3`, `6.4`) lỗi ➔ **DỪNG NGAY**, báo rõ điểm chặn.
  - **Cấm tuyệt đối** `git push --force`, push thẳng lên `main`, hay đóng `Done` khi chưa có `<short-sha>` + **PR URL** thật.
- **Hỗ trợ chạy từng phần**: Nếu người dùng chỉ yêu cầu chạy riêng một bước nhỏ (vd: `"chỉ chạy 6.1 Pre-commit"` hoặc `"chỉ commit và push"`), thực thi đúng phần đó rồi dừng.

---

## Quy Trình Thực Thi 5 Bước Nhỏ

### 6.1 Pre-commit, Prevention Reuse & Soạn PR

1. **Chạy Quét Vệ Sinh Cuối**:
   ```powershell
   python .ai-workflow/scripts/verify.py diff
   python .ai-workflow/scripts/verify.py audit-scan
   ```
   - Xác nhận: `Branch — VALID`, `.ai-workflow/audit/runs/` & `AUDIT_BOARD.md` gitignored: `YES`, `Static Hygiene & Secret Scan: PASS (0 issues)`, `Docker Port Coexistence: PASS`, và Security Baselines `PASS`.
2. **Soạn Kế Hoạch Atomic Commits & PR Description**:
   - Đọc `.agents/skills/pr/SKILL.md` và `final-audit.md`.
   - Chia danh sách file thay đổi thành các commit nguyên tử theo tầng/chức năng (`fix(...)`, `perf(...)`, `test(...)`, `chore(...)`, `docs(...)`).
   - Soạn PR Description đầy đủ bảng mã lỗi đã vá (`A<NN>-xx`), bằng chứng Quality Gates từ `final-audit.md` và đánh giá rủi ro merge.
3. **Khép Kín Vòng Lặp Phòng Ngừa (`MEMORY.md` + Optional `docs/`)**:
   - Đọc `.ai-workflow/MEMORY.md` và mục `4. Prevention & Reuse Audit` trong `final-audit.md`.
   - Chỉ thêm **tối đa 1–2 dòng** vào `MEMORY.md` nếu Wave này thực sự tạo ra một **Decision / Source / Lesson tổng quát mới** chưa có trong bộ nhớ.
   - Nếu đây là Wave cuối của `<AUDIT_ID>` (hoặc người dùng yêu cầu lưu báo cáo chính thức), có thể tạo báo cáo tổng kết ngắn gọn tại `docs/audit-<id-lowercase>-report.md` tham chiếu SHA/PR/bằng chứng thật.
4. **Ghi `.ai-workflow/audit/runs/<AUDIT_ID>/deliver.md`** với kết luận **`SAFE TO COMMIT`** *(hoặc `DO NOT COMMIT` và DỪNG NGAY nếu có lỗi)*.

### 6.2 Commit (Atomic Conventional Commits)

1. Kiểm tra `git status --short` — xác nhận không lọt `.env*` thật, `.coverage*`, file log hay file ngoài Wave.
2. Stage tường minh từng nhóm logic (cấm `git add -A`):
   - **Nhóm 1 — Alembic / Config / Docker** *(nếu có)*
   - **Nhóm 2 — Core / AST / Diff / RAG / Agents** *(nếu có)*
   - **Nhóm 3 — API / Worker / CLI / Radar** *(nếu có)*
   - **Nhóm 4 — Evals / Ops Scripts / CI / Verify** *(nếu có)*
   - **Nhóm 5 — Regression & Integration Tests** *(nếu có)*
   - **Nhóm 6 — Docs / `MEMORY.md`** *(nếu có)*
3. Commit từng nhóm theo dạng `<type>(<scope>): <tóm tắt <= 72 ký tự> (<AUDIT_ID>)` (ghi rõ các mã lỗi `A<NN>-xx` trong commit body nếu cần).
4. Kiểm tra working tree sạch (`git status --short`), ghi nhận `git log --oneline main..HEAD` và `git rev-parse --short HEAD`.

### 6.3 Push

```powershell
git push -u origin <branch-name>
```

### 6.4 Tạo PR (GitHub Pull Request vào `main`)

```powershell
gh pr view --json url,number 2>$null
# Nếu chưa có PR:
gh pr create --base main --head <branch-name> --title "<type>(audit): <tóm tắt Wave k> (<AUDIT_ID>)" --body-file <temp-pr-body.md>
```
Lưu **PR URL** và xóa file tạm `<temp-pr-body.md>` ngay sau khi tạo.

### 6.5 Đồng Bộ Audit Board (& Jira `CA-XX` nếu gắn)

1. Kiểm tra trường `Jira` trong `state.md`:
   - Nếu `Jira: none` ➔ **Bỏ qua bước Jira** (không tạo ticket mới ngoài ý muốn, không đụng `DA` hay `CWB`).
   - Nếu `Jira: CA-XX` ➔ Chạy `python .agents/skills/codesight-jira-workflow/scripts/preclose_audit.py --ticket CA-XX` xác nhận `[PASS]`, sau đó đăng Evidence 5 mục (kèm `<short-sha>`, **PR URL**, danh sách `A<NN>-xx` đã vá, bằng chứng Quality Gates) qua `atlassian-mcp-server` / `jira-cwb` và chuyển trạng thái `41` (`Done`) nếu đây là Wave cuối.
2. Kiểm tra `Waves` trong `fix-plan.md` & `state.md`:
   - **Nếu mọi Wave đã hoàn thành**: cập nhật `state.md` (`Status: Done`, `Step: 06-deliver`, `Open Findings: none`, `Next Gate: None (PR created)`).
   - **Nếu vẫn còn Wave `PENDING`**: cập nhật `state.md` (`Status: Working`, `Step: 06-deliver`, `Active Wave: Wave <k> delivered (<PR_URL>)`, `Open Findings: <mã các Wave còn lại>`, `Next Gate: Merge Wave <k> PR -> Run 03-triage-plan.md for Wave <k+1>`).
3. Cập nhật mục kết quả phát hành trong `deliver.md` (`DELIVERED — PR CREATED`), chạy `python .ai-workflow/scripts/verify.py audit-board`, in tóm tắt kết quả (kèm Hộp Chuyển Tiếp sang Bước 3 cho Wave `<k+1>` nếu còn Wave chờ) rồi **DỪNG LƯỢT NGAY (`END TURN`)**.

---

## Định Dạng Báo Cáo Bắt Buộc (`deliver.md`)

````markdown
# Audit Delivery Report: <AUDIT_ID> — Wave <k>

## 1. Kết quả 6.1 Pre-commit & Security Baselines

- **Nhánh hiện tại**: `<branch-name>` (`VALID`, tạo từ `main`)
- **Static Hygiene, Security Baselines & `audit-scan`**: `PASS`

## 2. Tổng hợp Quality Gates (Từ `final-audit.md`)

| Gate | Lệnh | Kết quả |
| :--- | :--- | :--- |

## 3. Memory Reuse & Docs Hardening

- **Đã cập nhật `.ai-workflow/MEMORY.md`**: `NO (Nothing new needed)` *(hoặc nêu dòng đã thêm)*
- **Báo cáo `docs/`** *(nếu có)*: `None` *(hoặc đường dẫn)*

## 4. Kế hoạch Atomic Commits & Nội dung PR Description

```markdown
<Nội dung PR hoàn chỉnh dùng cho gh pr create>
```

## 5. Kết quả Phát hành (6.2 Commit ➔ 6.3 Push ➔ 6.4 PR ➔ 6.5 Board/Jira)

- **6.2 Commits (`<N>` atomic commits, HEAD `<short-sha>`)**: `<sha1>, ...`
- **6.3 Push**: `origin/<branch-name>` (`OK`)
- **6.4 Pull Request**: `<PR_URL>` (base: `main`)
- **6.5 Jira / Audit Board**: `<Skipped (Jira: none) | CA-XX Done>` · `AUDIT_BOARD.md` synced

## 6. Kết luận Cuối cùng

**`DELIVERED — PR CREATED`** *(hoặc `SAFE TO COMMIT` / `DO NOT COMMIT`)*.
````
