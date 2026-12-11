"""Unit tests for CodeSight-AI .ai-workflow/scripts/verify.py (v4.0)."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

SCRIPT_PATH = Path(__file__).resolve().parent / "verify.py"


def _load_verify_module() -> Any:
    spec = importlib.util.spec_from_file_location("codesight_ai_workflow_verify", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise ModuleNotFoundError(f"Cannot load {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


verify = _load_verify_module()


class VerifyWorkflowCliTests(unittest.TestCase):
    def test_validate_branch_name_enforces_codesight_ca_convention(self) -> None:
        self.assertEqual(
            verify.validate_branch_name("feat/ca-18-security-auditor-node"),
            (True, None),
        )
        self.assertEqual(
            verify.validate_branch_name("feat/ca-18-security-auditor-node", ticket="CA-18"),
            (True, None),
        )
        # Mismatched ticket number must fail
        ok_mismatch, reason_mismatch = verify.validate_branch_name(
            "feat/ca-18-security-auditor-node",
            ticket="CA-19",
        )
        self.assertFalse(ok_mismatch)
        self.assertIn("CA-19", reason_mismatch or "")

        for invalid in [
            "main",
            "master",
            "codex/ca-18-fix",
            "feature/ca-18-fix",
            "bugfix/ca-18-fix",
            "chore/ca-18-fix",
            "feat/CA-18-uppercase",
            "feat/cwb-18-wrong-project",
            "",
            "HEAD",
        ]:
            ok, reason = verify.validate_branch_name(invalid)
            self.assertFalse(ok, f"Expected branch '{invalid}' to be rejected")
            self.assertTrue(reason)

    def test_parse_git_status_and_classify_scopes_handle_tracked_and_untracked_files(self) -> None:
        porcelain = "\n".join(
            [
                " M .gitignore",
                " M src/codesight/agents/graph.py",
                "A  alembic/versions/20261124_01_add_index.py",
                "D  src/codesight/diff/legacy.py",
                "R  src/codesight/rag/old.py -> src/codesight/rag/new.py",
                "?? tests/unit/test_security_auditor.py",
                "?? docs/specs/ca-18.md",
                "?? .ai-workflow/tasks/CA-18/state.md",
                "?? .ai-workflow/BOARD.md",
            ]
        )
        parsed = verify.parse_git_status_porcelain(porcelain)
        self.assertEqual(
            parsed.modified,
            [
                ".gitignore",
                "src/codesight/agents/graph.py",
                "alembic/versions/20261124_01_add_index.py",
                "src/codesight/rag/new.py",
            ],
        )
        self.assertEqual(parsed.deleted, ["src/codesight/diff/legacy.py"])
        self.assertEqual(
            parsed.untracked,
            [
                "tests/unit/test_security_auditor.py",
                "docs/specs/ca-18.md",
            ],
        )

        scopes = verify.classify_scopes(parsed.live_files, parsed.deleted)
        self.assertTrue(scopes.touches_api_worker_db)
        self.assertTrue(scopes.touches_alembic)
        self.assertTrue(scopes.touches_ast_rag)
        self.assertTrue(scopes.touches_diff_agents)
        self.assertTrue(scopes.touches_docs)
        self.assertEqual(
            scopes.python_files,
            [
                "src/codesight/agents/graph.py",
                "alembic/versions/20261124_01_add_index.py",
                "src/codesight/rag/new.py",
                "tests/unit/test_security_auditor.py",
            ],
        )

    def test_scan_cleanliness_catches_env_keys_debuggers_bare_print_skip_and_secrets(self) -> None:
        dirty = verify.scan_cleanliness(
            live_files=[
                ".env.local",
                "certs/app.pem",
                "debug.log",
                "src/codesight/agents/graph.py",
                "tests/unit/test_graph.py",
            ],
            added_lines_by_file={
                "src/codesight/agents/graph.py": [
                    (40, '    print("debug state", state)'),
                    (41, "    breakpoint()"),
                    (42, '    token = "ghp_1234567890abcdefghijklmnopqrstuvwxyzABCD"'),
                ],
                "tests/unit/test_graph.py": [
                    (12, '@pytest.mark.skip("temporarily disabled")'),
                ],
            },
        )
        self.assertFalse(dirty.ok)
        joined = "\n".join(dirty.issues)
        self.assertIn(".env.local", joined)
        self.assertIn("certs/app.pem", joined)
        self.assertIn("debug.log", joined)
        self.assertIn("print(", joined)
        self.assertIn("breakpoint()", joined)
        self.assertIn("secret", joined)
        self.assertIn("@pytest.mark.skip", joined)

        # Rich console.print in CLI, @pytest.mark.skipif in tests, and .env.example must PASS
        clean = verify.scan_cleanliness(
            live_files=[
                ".env.example",
                "src/codesight/cli/commands/review.py",
                "tests/integration/test_smoke.py",
            ],
            added_lines_by_file={
                ".env.example": [
                    (5, "GEMINI_API_KEY=your-key-here"),
                ],
                "src/codesight/cli/commands/review.py": [
                    (88, '    console.print("[green]Done[/green]")'),
                ],
                "tests/integration/test_smoke.py": [
                    (10, '@pytest.mark.skipif(not HAS_KEY, reason="opt-in live smoke")'),
                    (15, '    settings = Settings(github_token=SecretStr("ghp_test_token"))'),
                ],
            },
        )
        self.assertTrue(clean.ok, f"Unexpected cleanliness issues: {clean.issues}")
        self.assertEqual(clean.issues, [])

    def test_parse_state_markdown_and_infer_ticket_state_support_v4_v3_and_merged_main(
        self,
    ) -> None:
        self.assertEqual(
            verify.CANONICAL_STATUSES,
            ("Todo", "Working", "Blocked", "Ready for Review", "Done"),
        )
        parsed = verify.parse_state_markdown(
            "\n".join(
                [
                    "# Handoff State: CA-18",
                    "- **Status**: Working",
                    "- **Step**: 02-implement",
                    "- **Branch**: `feat/ca-18-security-auditor`",
                    "- **Objective**: Implement Security & NFR-3 Auditor node",
                    "- **Strikes**: 1",
                    "- **Next Gate**: Run 03-review.md",
                ]
            )
        )
        self.assertEqual(parsed.status, "Working")
        self.assertEqual(parsed.step, "02-implement")
        self.assertEqual(parsed.branch, "feat/ca-18-security-auditor")
        self.assertEqual(parsed.strikes, 1)

        # Legacy v3 folder with plan.md only -> Working
        legacy_plan = verify.infer_ticket_state(
            ticket_id="CA-18",
            files=["jira.md", "plan.md"],
            state_content=None,
            plan_content=(
                "# Implementation Plan: CA-18 — Security Auditor\n- **Branch**: `feat/ca-18-sec`\n"
            ),
            merged_tickets={"CA-17"},
            current_branch="feat/ca-18-sec",
        )
        self.assertEqual(legacy_plan.status, "Working")
        self.assertIn("02-implement", legacy_plan.next_gate)

        # Unmerged ticket at Step 6 precommit.md -> Ready for Review (awaiting Step 7 close)
        step6_waiting = verify.infer_ticket_state(
            ticket_id="CA-18",
            files=["jira.md", "plan.md", "final-review.md", "precommit.md"],
            state_content=None,
            precommit_content="**`SAFE TO COMMIT`**\n",
            merged_tickets=set(),
            current_branch="feat/ca-18-sec",
        )
        self.assertEqual(step6_waiting.status, "Ready for Review")
        self.assertIn("close", step6_waiting.next_gate.lower())

        # Ticket with Jira Closure Record in precommit.md OR merged in main -> Done
        closed_jira = verify.infer_ticket_state(
            ticket_id="CA-18",
            files=["jira.md", "plan.md", "final-review.md", "precommit.md"],
            state_content=None,
            precommit_content="**`SAFE TO COMMIT`**\n\n## 8. Jira Closure Record\n- Done (41)\n",
            merged_tickets=set(),
            current_branch="feat/ca-18-sec",
        )
        self.assertEqual(closed_jira.status, "Done")

        merged_legacy = verify.infer_ticket_state(
            ticket_id="CA-17",
            files=["jira.md", "plan.md", "review-01.md", "final-review.md", "precommit.md"],
            state_content=None,
            merged_tickets={"CA-17"},
            current_branch="main",
        )
        self.assertEqual(merged_legacy.status, "Done")

    def test_build_board_from_disk_prioritizes_blocked_and_separates_done_archive(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ca-board-test-") as tmp:
            root = Path(tmp)
            tasks_dir = root / ".ai-workflow" / "tasks"
            (tasks_dir / "CA-17").mkdir(parents=True)
            (tasks_dir / "CA-18").mkdir(parents=True)
            (tasks_dir / "CA-19").mkdir(parents=True)

            (tasks_dir / "CA-17" / "plan.md").write_text(
                "# Implementation Plan: CA-17 — LLMFactory & LangGraph\n",
                encoding="utf-8",
            )
            (tasks_dir / "CA-17" / "precommit.md").write_text(
                "**`SAFE TO COMMIT`**\n",
                encoding="utf-8",
            )

            (tasks_dir / "CA-18" / "jira.md").write_text("# CA-18\n", encoding="utf-8")
            (tasks_dir / "CA-18" / "plan.md").write_text(
                "# Implementation Plan: CA-18 — Security Auditor\n",
                encoding="utf-8",
            )

            (tasks_dir / "CA-19" / "state.md").write_text(
                "\n".join(
                    [
                        "# Handoff State: CA-19",
                        "- **Status**: Blocked",
                        "- **Step**: 04-fix",
                        "- **Branch**: `feat/ca-19-critic`",
                        "- **Objective**: Critic synthesis node",
                        "- **Strikes**: 2",
                        "- **Next Gate**: Human decision on schema strictness",
                    ]
                ),
                encoding="utf-8",
            )

            board = verify.build_board_from_disk(
                repo_root=root,
                merged_tickets={"CA-17"},
                current_branch="feat/ca-18-security-auditor",
                write_to_disk=True,
            )
            self.assertEqual(len(board.active), 2)
            self.assertEqual(board.active[0].ticket_id, "CA-19")  # Blocked surfaces first
            self.assertEqual(board.active[1].ticket_id, "CA-18")
            self.assertEqual(len(board.done), 1)
            self.assertEqual(board.done[0].ticket_id, "CA-17")

            board_path = root / ".ai-workflow" / "BOARD.md"
            self.assertTrue(board_path.exists())
            written = board_path.read_text(encoding="utf-8")
            self.assertIn("CA-19", written)
            self.assertIn("Blocked", written)
            self.assertEqual(written, verify.render_board_markdown(board))

    def test_summarize_pytest_output_ignores_trailing_atexit_stderr_noise(self) -> None:
        noisy = "\n".join(
            [
                "TOTAL      3100    210    980    110    90%",
                "================= 508 passed, 2 skipped in 189.61s =================",
                "--- Logging error ---",
                "ValueError: I/O operation on closed file.",
            ]
        )
        self.assertEqual(
            verify.summarize_pytest_output(noisy),
            "508 passed, 2 skipped in 189.61s · cov 90%",
        )

    def test_validate_branch_name_supports_audit_branches_without_weakening_ca_rules(
        self,
    ) -> None:
        for valid_audit in [
            "bugfix/audit-01-wave1-sec",
            "chore/audit-02-lean",
            "audit/audit-01-full",
            "docs/audit-01-report",
        ]:
            self.assertEqual(
                verify.validate_branch_name(valid_audit),
                (True, None),
                f"Expected audit branch '{valid_audit}' to pass",
            )

        ok_mismatch, reason_mismatch = verify.validate_branch_name(
            "bugfix/audit-01-wave1-sec",
            ticket="CA-18",
        )
        self.assertFalse(ok_mismatch)
        self.assertIn("CA-18", reason_mismatch or "")

        for invalid_audit in [
            "codex/audit-01-fix",
            "feature/audit-01-fix",
            "bugfix/ca-18-fix",
            "chore/ca-18-fix",
            "bugfix/AUDIT-01-uppercase",
        ]:
            ok, reason = verify.validate_branch_name(invalid_audit)
            self.assertFalse(ok, f"Expected branch '{invalid_audit}' to fail")
            self.assertTrue(reason)

    def test_scan_repository_audit_passes_clean_repo_and_flags_security_hygiene_and_smells(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="ca-audit-scan-clean-") as tmp:
            root = Path(tmp)
            (root / "src/codesight/rag").mkdir(parents=True)
            (root / "tests/unit").mkdir(parents=True)
            (root / "alembic/versions").mkdir(parents=True)
            (root / "evals/dataset/python").mkdir(parents=True)
            (root / "docs").mkdir(parents=True)
            (root / "graphify-out").mkdir(parents=True)

            (root / ".gitignore").write_text(
                "\n".join(
                    [
                        ".ai-workflow/BOARD.md",
                        ".ai-workflow/tasks/*",
                        ".ai-workflow/AUDIT_BOARD.md",
                        ".ai-workflow/audit/runs/*",
                    ]
                ),
                encoding="utf-8",
            )
            (root / "docker-compose.yml").write_text(
                "\n".join(
                    [
                        "services:",
                        "  codesight-api:",
                        "    ports:",
                        '      - "127.0.0.1:${API_PORT:-8082}:8000"',
                        "    read_only: true",
                        "    security_opt:",
                        "      - no-new-privileges:true",
                        "    tmpfs:",
                        "      - /tmp:size=128m,mode=1777",
                    ]
                ),
                encoding="utf-8",
            )
            (root / "Dockerfile").write_text(
                "FROM python:3.12-slim\nUSER codesight\n",
                encoding="utf-8",
            )
            (root / ".env.example").write_text(
                "API_PORT=8082\nPOSTGRES_PORT=5433\nREDIS_PORT=6381\n"
                "QDRANT_HTTP_PORT=6333\nQDRANT_GRPC_PORT=6334\n",
                encoding="utf-8",
            )
            (root / "src/codesight/rag/retriever.py").write_text(
                "\n".join(
                    [
                        "from google import genai",
                        "import yaml",
                        "def run() -> None:",
                        "    # TODO: tune hybrid weight",
                        '    _ = yaml.load("a: 1", Loader=NoAliasSafeLoader)',
                        "    try:",
                        "        pass",
                        "    except Exception:",
                        "        pass  # silent",
                        "    x = 1  # type: ignore[assignment]",
                        "    y = 2  # noqa: F841",
                    ]
                ),
                encoding="utf-8",
            )
            (root / "tests/unit/test_retriever.py").write_text(
                "def test_ok() -> None:\n    assert True\n",
                encoding="utf-8",
            )
            (root / "evals/dataset/python/pr_01.json").write_text(
                '{"fake_leak": "AIzaSyDummyGoldenDatasetPattern1234567890"}',
                encoding="utf-8",
            )
            (root / "graphify-out/GRAPH_REPORT.md").write_text("# Graph\n", encoding="utf-8")

            tracked = [
                ".gitignore",
                "docker-compose.yml",
                "Dockerfile",
                ".env.example",
                "src/codesight/rag/retriever.py",
                "tests/unit/test_retriever.py",
                "alembic/versions/001_init.py",
                "evals/dataset/python/pr_01.json",
                "docs/demo_runbook.md",
            ]
            clean_res = verify.scan_repository_audit(
                repo_root=root,
                tracked_files=tracked,
                scope="all",
            )
            self.assertTrue(clean_res.ok, f"Clean repo failed: {clean_res.security_baselines}")
            self.assertEqual(clean_res.inventory.src_ast_diff_rag, 1)
            self.assertEqual(clean_res.inventory.unit_tests, 1)
            self.assertTrue(clean_res.inventory.has_graph_report)
            self.assertEqual(clean_res.advisories.todo_fixme.count, 1)
            self.assertEqual(clean_res.advisories.silent_except.count, 1)
            self.assertEqual(clean_res.advisories.type_ignore.count, 1)
            self.assertEqual(clean_res.advisories.noqa.count, 1)

            rag_res = verify.scan_repository_audit(
                repo_root=root,
                tracked_files=tracked,
                scope="rag",
            )
            self.assertEqual(rag_res.inventory.total_files, 1)
            self.assertEqual(rag_res.inventory.unit_tests, 0)

        with tempfile.TemporaryDirectory(prefix="ca-audit-scan-dirty-") as tmp_dirty:
            dirty_root = Path(tmp_dirty)
            (dirty_root / "src/codesight/core").mkdir(parents=True)
            (dirty_root / ".gitignore").write_text(".ai-workflow/BOARD.md\n", encoding="utf-8")
            (dirty_root / "docker-compose.yml").write_text(
                'services:\n  api:\n    ports:\n      - "${API_PORT:-8080}:8000"\n',
                encoding="utf-8",
            )
            (dirty_root / "Dockerfile").write_text("FROM python:3.12-slim\n", encoding="utf-8")
            (dirty_root / ".env.example").write_text("REDIS_PORT=6379\n", encoding="utf-8")
            (dirty_root / "src/codesight/core/bad.py").write_text(
                "\n".join(
                    [
                        "import yaml",
                        "import google.generativeai as genai",
                        "def broken(raw: str) -> object:",
                        "    print('debug')",
                        "    breakpoint()",
                        '    tok = "ghp_1234567890abcdefghijklmnopqrstuvwxyzABCD"',
                        "    return yaml.load(raw)",
                    ]
                ),
                encoding="utf-8",
            )
            dirty_res = verify.scan_repository_audit(
                repo_root=dirty_root,
                tracked_files=[
                    ".gitignore",
                    ".env.prod",
                    "docker-compose.yml",
                    "Dockerfile",
                    ".env.example",
                    "src/codesight/core/bad.py",
                ],
                scope="all",
            )
            self.assertFalse(dirty_res.ok)
            sec_joined = "\n".join(dirty_res.security_baselines.issues)
            hyg_joined = "\n".join(dirty_res.hygiene.issues)
            self.assertIn(".env.prod", sec_joined)
            self.assertIn("8080", sec_joined)
            self.assertIn("REDIS_PORT=6379", sec_joined)
            self.assertIn("yaml.load", sec_joined)
            self.assertIn("google.generativeai", sec_joined)
            self.assertIn("audit/runs/*", sec_joined)
            self.assertIn("print(", hyg_joined)
            self.assertIn("breakpoint()", hyg_joined)
            self.assertIn("secret", hyg_joined)

    def test_audit_board_state_inference_and_sorting(self) -> None:
        parsed = verify.parse_audit_state_markdown(
            "\n".join(
                [
                    "# Audit Handoff State: AUDIT-02",
                    "- **Status**: Blocked",
                    "- **Step**: 05-verify",
                    "- **Branch**: `bugfix/audit-02-wave1-sec`",
                    "- **Scope**: full",
                    "- **Waves**: 1/2",
                    "- **Findings**: total=5, P0=1, P1=2, P2=2, P3=0",
                    "- **Strikes**: 2",
                    "- **Next Gate**: Human decision on Alembic migration",
                ]
            )
        )
        self.assertEqual(parsed.status, "Blocked")
        self.assertEqual(parsed.strikes, 2)
        self.assertEqual(parsed.waves, "1/2")

        # Pending wave keeps deliver.md in Working rather than Done
        partial_deliver = verify.infer_audit_state(
            audit_id="AUDIT-03",
            files=["scope.md", "audit-report.md", "fix-plan.md", "deliver.md"],
            state_content=None,
            fix_plan_content=(
                "- **Branch**: `bugfix/audit-03-wave1`\n| Wave 2 | `PENDING` | `A03-04` | Evals |\n"
            ),
            deliver_content="**`DELIVERED — PR CREATED`**\n",
        )
        self.assertEqual(partial_deliver.status, "Working")
        self.assertIn("Wave", partial_deliver.next_gate)

        # Final wave delivered with no PENDING rows -> Done
        full_deliver = verify.infer_audit_state(
            audit_id="AUDIT-01",
            files=["scope.md", "audit-report.md", "fix-plan.md", "deliver.md"],
            state_content=None,
            audit_report_content="- **Scope**: `rag` · **Base**: `main`\n- **Total**: 2",
            fix_plan_content=(
                "- **Branch**: `bugfix/audit-01-wave1`\n| Wave 1 | `DONE` | `A01-01` | RAG |\n"
            ),
            deliver_content="**`DELIVERED — PR CREATED`**\n",
        )
        self.assertEqual(full_deliver.status, "Done")
        self.assertEqual(full_deliver.scope, "rag")

        with tempfile.TemporaryDirectory(prefix="ca-audit-board-") as tmp:
            root = Path(tmp)
            runs_dir = root / ".ai-workflow" / "audit" / "runs"
            (runs_dir / "AUDIT-01").mkdir(parents=True)
            (runs_dir / "AUDIT-02").mkdir(parents=True)
            (runs_dir / "AUDIT-03").mkdir(parents=True)

            (runs_dir / "AUDIT-01" / "fix-plan.md").write_text(
                "| Wave 1 | `DONE` | `A01-01` | Core |\n",
                encoding="utf-8",
            )
            (runs_dir / "AUDIT-01" / "deliver.md").write_text(
                "**`DELIVERED — PR CREATED`**\n",
                encoding="utf-8",
            )
            (runs_dir / "AUDIT-02" / "state.md").write_text(
                "\n".join(
                    [
                        "# Audit Handoff State: AUDIT-02",
                        "- **Status**: Blocked",
                        "- **Step**: 05-verify",
                        "- **Scope**: full",
                        "- **Waves**: 1/2",
                        "- **Branch**: `bugfix/audit-02-wave1`",
                        "- **Strikes**: 2",
                        "- **Findings**: total=4, P0=1",
                        "- **Next Gate**: Human escalation",
                    ]
                ),
                encoding="utf-8",
            )
            (runs_dir / "AUDIT-03" / "final-audit.md").write_text(
                "Verdict: CHANGES REQUESTED\n",
                encoding="utf-8",
            )

            board = verify.build_audit_board_from_disk(
                repo_root=root,
                current_branch="bugfix/audit-02-wave1",
                write_to_disk=True,
            )
            self.assertEqual(len(board.active), 2)
            self.assertEqual(board.active[0].audit_id, "AUDIT-02")
            self.assertEqual(board.active[1].audit_id, "AUDIT-03")
            self.assertEqual(len(board.done), 1)
            self.assertEqual(board.done[0].audit_id, "AUDIT-01")

            board_path = root / ".ai-workflow" / "AUDIT_BOARD.md"
            self.assertTrue(board_path.exists())
            written = board_path.read_text(encoding="utf-8")
            self.assertIn("AUDIT-02", written)
            self.assertEqual(written, verify.render_audit_board_markdown(board))

    def test_build_pytest_and_kpi_gate_commands(self) -> None:
        gate4_default, gate5_default = verify.build_pytest_gate_commands(
            "uv", skip_integration=False, integration_targets=None
        )
        self.assertEqual(
            gate4_default,
            ["uv", "run", "pytest", "-m", "not live", "--cov=src", "--cov-fail-under=80"],
        )
        self.assertIsNone(gate5_default)

        gate4_skip, gate5_skip = verify.build_pytest_gate_commands(
            "uv", skip_integration=True, integration_targets=None
        )
        self.assertEqual(
            gate4_skip,
            [
                "uv",
                "run",
                "pytest",
                "-m",
                "not integration and not live",
                "--cov=src",
                "--cov-fail-under=80",
            ],
        )
        self.assertIsNone(gate5_skip)

        gate4_all, gate5_all = verify.build_pytest_gate_commands(
            "uv", skip_integration=False, integration_targets=["all"]
        )
        self.assertEqual(
            gate4_all,
            [
                "uv",
                "run",
                "pytest",
                "-m",
                "not integration and not live",
                "--cov=src",
                "--cov-fail-under=80",
            ],
        )
        self.assertEqual(
            gate5_all,
            ["uv", "run", "pytest", "-m", "integration and not live"],
        )

        _, gate5_targeted = verify.build_pytest_gate_commands(
            "uv",
            skip_integration=False,
            integration_targets=["tests/integration/test_a.py"],
        )
        self.assertEqual(
            gate5_targeted,
            [
                "uv",
                "run",
                "pytest",
                "-m",
                "integration and not live",
                "tests/integration/test_a.py",
            ],
        )

        with tempfile.TemporaryDirectory(prefix="ca-kpi-cmds-") as tmp:
            root = Path(tmp)
            self.assertEqual(verify.build_kpi_guard_commands(sys.executable, root), [])

            kpi_script = (
                root / ".agents" / "skills" / "codesight-kpi-benchmark" / "scripts" / "check_kpi_gates.py"
            )
            kpi_script.parent.mkdir(parents=True, exist_ok=True)
            kpi_script.write_text("# stub\n", encoding="utf-8")

            cmds_no_report = verify.build_kpi_guard_commands(sys.executable, root)
            self.assertEqual(len(cmds_no_report), 1)
            self.assertEqual(cmds_no_report[0][1], "check_kpi_gates.py --self-test")

            report_file = root / "evals" / "results" / "latest_benchmark.json"
            report_file.parent.mkdir(parents=True, exist_ok=True)
            report_file.write_text("{}\n", encoding="utf-8")

            cmds_with_report = verify.build_kpi_guard_commands(sys.executable, root)
            self.assertEqual(len(cmds_with_report), 2)
            self.assertEqual(
                cmds_with_report[1][1],
                "check_kpi_gates.py --report evals/results/latest_benchmark.json --require-live",
            )
            self.assertEqual(
                cmds_with_report[1][2],
                [sys.executable, str(kpi_script), "--report", str(report_file), "--require-live"],
            )

    def test_parse_git_name_status_ignores_crlf_warnings_and_handles_renames(self) -> None:
        sample = "\n".join(
            [
                "M\tdocker-compose.yml",
                "A\ttests/unit/new_test.py",
                "D\tsrc/codesight/old_mod.py",
                "R100\tdocs/old.md\tdocs/new.md",
                (
                    "warning: in the working copy of "
                    "'.agents/skills/codesight-kpi-benchmark/scripts/check_kpi_gates.py', "
                    "LF will be replaced by CRLF the next time Git touches it"
                ),
                "warning:\twith_tab_noise",
                "M\t.ai-workflow/scripts/verify.py",
            ]
        )
        modified, deleted = verify.parse_git_name_status(sample)
        self.assertEqual(
            modified,
            ["docker-compose.yml", "tests/unit/new_test.py", "docs/new.md"],
        )
        self.assertEqual(deleted, ["src/codesight/old_mod.py"])

    def test_check_security_baselines_enforces_per_service_docker_hardening_and_final_stage_user(
        self,
    ) -> None:
        base_gitignore = (
            ".ai-workflow/BOARD.md\n.ai-workflow/tasks/*\n"
            ".ai-workflow/AUDIT_BOARD.md\n.ai-workflow/audit/runs/*\n"
        )
        base_env = (
            "API_PORT=8082\nPOSTGRES_PORT=5433\nREDIS_PORT=6381\n"
            "QDRANT_HTTP_PORT=6333\nQDRANT_GRPC_PORT=6334\n"
        )
        good_compose = "\n".join(
            [
                "services:",
                "  codesight-postgres:",
                "    image: postgres:16-alpine",
                "    ports:",
                '      - "127.0.0.1:5433:5432"',
                "  codesight-api:",
                "    build:",
                "      context: .",
                "    ports:",
                '      - "127.0.0.1:${API_PORT:-8082}:8000"',
                "    read_only: true",
                "    security_opt:",
                "      - no-new-privileges:true",
                "    tmpfs:",
                "      - /tmp:size=128m,mode=1777",
                "  codesight-worker:",
                "    build:",
                "      context: .",
                "    read_only: true",
                "    security_opt:",
                "      - no-new-privileges:true",
                "    tmpfs:",
                "      - /tmp:size=128m,mode=1777",
            ]
        )
        good_dockerfile = "\n".join(
            [
                "FROM python:3.12-slim AS builder",
                "RUN echo build",
                "FROM python:3.12-slim AS runtime",
                "USER codesight",
                'CMD ["uvicorn"]',
            ]
        )

        def run_case(compose_txt: str, dockerfile_txt: str) -> Any:
            with tempfile.TemporaryDirectory(prefix="ca-docker-hardening-") as tmp:
                root = Path(tmp)
                (root / ".gitignore").write_text(base_gitignore, encoding="utf-8")
                (root / ".env.example").write_text(base_env, encoding="utf-8")
                (root / "docker-compose.yml").write_text(compose_txt, encoding="utf-8")
                (root / "Dockerfile").write_text(dockerfile_txt, encoding="utf-8")
                return verify.check_security_baselines(
                    root,
                    tracked_files=[".gitignore", ".env.example", "docker-compose.yml", "Dockerfile"],
                )

        ok_res = run_case(good_compose, good_dockerfile)
        self.assertTrue(ok_res.ok, f"Expected multi-service + multi-stage case to pass: {ok_res.issues}")

        missing_worker_hardening = "\n".join(
            [
                "services:",
                "  codesight-postgres:",
                "    image: postgres:16-alpine",
                "    ports:",
                '      - "127.0.0.1:5433:5432"',
                "  codesight-api:",
                "    build: .",
                "    ports:",
                '      - "127.0.0.1:${API_PORT:-8082}:8000"',
                "    read_only: true",
                "    security_opt:",
                "      - no-new-privileges:true",
                "    tmpfs:",
                "      - /tmp:size=128m,mode=1777",
                "  codesight-worker:",
                "    build: .",
                "    security_opt:",
                "      - no-new-privileges:true",
            ]
        )
        worker_res = run_case(missing_worker_hardening, good_dockerfile)
        self.assertFalse(worker_res.ok)
        worker_issues = "\n".join(worker_res.issues)
        self.assertIn("codesight-worker", worker_issues)
        self.assertIn("read_only", worker_issues)
        self.assertIn("/tmp", worker_issues)

        public_port_compose = good_compose.replace(
            '"127.0.0.1:${API_PORT:-8082}:8000"',
            '"${API_PORT:-8082}:8000"',
        )
        port_res = run_case(public_port_compose, good_dockerfile)
        self.assertFalse(port_res.ok)
        self.assertIn("127.0.0.1:", "\n".join(port_res.issues))

        builder_user_only_dockerfile = "\n".join(
            [
                "FROM python:3.12-slim AS builder",
                "USER codesight",
                "FROM python:3.12-slim AS runtime",
                'CMD ["uvicorn"]',
            ]
        )
        no_final_user_res = run_case(good_compose, builder_user_only_dockerfile)
        self.assertFalse(no_final_user_res.ok)
        self.assertIn("USER", "\n".join(no_final_user_res.issues))

        for bad_user in ("USER root", "USER root:root", "USER 0:0"):
            reverted_root_dockerfile = "\n".join(
                [
                    "FROM python:3.12-slim AS builder",
                    "USER codesight",
                    "FROM python:3.12-slim AS runtime",
                    "USER codesight",
                    bad_user,
                ]
            )
            root_res = run_case(good_compose, reverted_root_dockerfile)
            self.assertFalse(root_res.ok, f"Expected {bad_user} in final stage to fail")
            self.assertIn("USER", "\n".join(root_res.issues))

    def test_gate4_5_parity_and_core_package_coverage_enforcement(self) -> None:
        cov_json = Path("/tmp/cov.json")
        gate4_cov, gate5_cov = verify.build_pytest_gate_commands(
            "uv",
            skip_integration=True,
            integration_targets=None,
            cov_json_path=cov_json,
        )
        self.assertEqual(
            gate4_cov,
            [
                "uv",
                "run",
                "pytest",
                "-m",
                "not integration and not live",
                "--cov=src",
                "--cov-fail-under=80",
                f"--cov-report=json:{cov_json}",
            ],
        )
        self.assertIsNone(gate5_cov)

        gate5_pass = verify.resolve_implicit_integration_gate(
            gate4_marker="not live",
            gate4_passed=True,
            needs_integration=True,
            skip_integration=False,
        )
        self.assertEqual(gate5_pass.status, "PASS")
        self.assertIn('Covered by Gate 4 (-m "not live")', gate5_pass.detail)

        gate5_fail = verify.resolve_implicit_integration_gate(
            gate4_marker="not live",
            gate4_passed=False,
            needs_integration=True,
            skip_integration=False,
        )
        self.assertEqual(gate5_fail.status, "FAIL")

        gate5_skipped = verify.resolve_implicit_integration_gate(
            gate4_marker="not integration and not live",
            gate4_passed=True,
            needs_integration=True,
            skip_integration=True,
        )
        self.assertEqual(gate5_skipped.status, "SKIPPED")

        gate5_na = verify.resolve_implicit_integration_gate(
            gate4_marker="not integration and not live",
            gate4_passed=True,
            needs_integration=False,
            skip_integration=True,
        )
        self.assertEqual(gate5_na.status, "N/A")

        with tempfile.TemporaryDirectory(prefix="ca-verify-core-cov-") as tmp:
            root = Path(tmp)
            missing_ok, missing_detail, missing_errs = verify.check_core_package_coverage(
                root / "does_not_exist.json"
            )
            self.assertFalse(missing_ok)
            self.assertIn("missing", missing_detail.lower())
            self.assertTrue(missing_errs)

            pass_payload = {
                "files": {
                    "src\\codesight\\diff\\parser.py": {
                        "summary": {
                            "covered_lines": 80,
                            "num_statements": 90,
                            "covered_branches": 10,
                            "num_branches": 10,
                        }
                    },
                    "src/codesight/ast_engine/registry.py": {
                        "summary": {
                            "covered_lines": 40,
                            "num_statements": 45,
                            "covered_branches": 5,
                            "num_branches": 5,
                        }
                    },
                    "src/codesight/rag/retriever.py": {
                        "summary": {
                            "covered_lines": 40,
                            "num_statements": 45,
                            "covered_branches": 5,
                            "num_branches": 5,
                        }
                    },
                    "src/codesight/scoring/debt_scorer.py": {
                        "summary": {
                            "covered_lines": 40,
                            "num_statements": 45,
                            "covered_branches": 5,
                            "num_branches": 5,
                        }
                    },
                }
            }
            pass_path = root / "cov_pass.json"
            pass_path.write_text(json.dumps(pass_payload), encoding="utf-8")
            ok, detail, errs = verify.check_core_package_coverage(pass_path)
            self.assertTrue(ok, f"Expected pass, got {detail} / {errs}")
            self.assertEqual(errs, [])
            self.assertIn("diff", detail)
            self.assertIn("ast_engine", detail)
            self.assertIn("rag", detail)
            self.assertIn("scoring", detail)

            low_payload = json.loads(json.dumps(pass_payload))
            low_payload["files"]["src/codesight/rag/retriever.py"]["summary"] = {
                "covered_lines": 60,
                "num_statements": 80,
                "covered_branches": 10,
                "num_branches": 20,
            }
            low_path = root / "cov_low.json"
            low_path.write_text(json.dumps(low_payload), encoding="utf-8")
            low_ok, low_detail, low_errs = verify.check_core_package_coverage(low_path)
            self.assertFalse(low_ok)
            self.assertIn("src/codesight/rag", "\n".join(low_errs))
            self.assertIn("70.0%", low_detail)

            missing_pkg_payload = json.loads(json.dumps(pass_payload))
            del missing_pkg_payload["files"]["src/codesight/scoring/debt_scorer.py"]
            missing_pkg_path = root / "cov_missing_pkg.json"
            missing_pkg_path.write_text(json.dumps(missing_pkg_payload), encoding="utf-8")
            mp_ok, _, mp_errs = verify.check_core_package_coverage(missing_pkg_path)
            self.assertFalse(mp_ok)
            self.assertIn("src/codesight/scoring", "\n".join(mp_errs))


if __name__ == "__main__":
    unittest.main()
