"""Unit tests for SuggestionAcceptanceTracker, Langfuse trace URL, and matcher helpers."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog

from codesight.api.routes.radar import (
    _BENCHMARK_CACHE,
    RadarBenchmarkOverlay,
    load_benchmark_overlay,
)
from codesight.core.config import Settings
from codesight.core.errors import RateLimitTaskError, RetryableTaskError
from codesight.core.observability import build_langfuse_trace_url
from codesight.scoring.acceptance_tracker import (
    AcceptanceTrackingSummary,
    SuggestionAcceptanceTracker,
    is_suggestion_accepted,
)
from codesight.vcs.blob_fetcher import (
    BlobBatchFetchReport,
    BlobSliceRequest,
    BlobSliceResult,
    GitHubBlobFetcher,
)
from codesight.vcs.github_auth import GitHubAuthError
from codesight.worker.celery_app import (
    PRMergedWebhookDispatchPayload,
    is_pr_event_superseded,
    run_pr_merged_webhook_task,
)


def test_is_suggestion_accepted_exact_and_whitespace_normalized() -> None:
    merged = "\n".join(
        [
            "def fetch_user(db, user_id):",
            "    stmt = 'SELECT * FROM users WHERE id = :id'",
            "    return db.execute(stmt, {'id': user_id})",
        ]
    )
    assert (
        is_suggestion_accepted(
            "stmt = 'SELECT * FROM users WHERE id = :id'\nreturn db.execute(stmt, {'id': user_id})",
            merged,
            start_line=2,
            end_line=3,
        )
        is True
    )
    # Different indentation and extra spaces still match after normalization
    assert (
        is_suggestion_accepted(
            "        stmt   =  'SELECT * FROM users WHERE id = :id'\r\n",
            merged,
            start_line=2,
            end_line=2,
        )
        is True
    )


def test_is_suggestion_accepted_head_baseline_prevents_false_positives() -> None:
    head = "\n".join(
        [
            "def compute(x):",
            "    if x is None:",
            "        return handle_missing_value(x)",
            "    return x + 1",
        ]
    )
    # Indentation-only edit or pre-existing line in head_content must NOT count as accepted
    merged_same = "\n".join(
        [
            "def compute(x):",
            "    if x is None:",
            "      return handle_missing_value(x)",
            "    return x + 1",
        ]
    )
    assert (
        is_suggestion_accepted(
            "return handle_missing_value(x)",
            merged_same,
            start_line=3,
            end_line=3,
            head_content=head,
        )
        is False
    )

    # New suggestion not in head_content IS accepted
    merged_applied = "\n".join(
        [
            "def compute(x):",
            "    if x is None:",
            "        return raise_validation_error(x)",
            "    return x + 1",
        ]
    )
    assert (
        is_suggestion_accepted(
            "return raise_validation_error(x)",
            merged_applied,
            start_line=3,
            end_line=3,
            head_content=head,
        )
        is True
    )


def test_is_suggestion_accepted_window_bounds_and_multiline_fallback() -> None:
    lines = [f"line_{i} = {i}" for i in range(1, 101)]
    lines[79] = "safe_call(x)"
    lines[80] = "return safe_call_result(x)"
    merged = "\n".join(lines)

    # Single-line outside +-25 window around line 10 -> False
    assert (
        is_suggestion_accepted(
            "safe_call(x)",
            merged,
            start_line=10,
            end_line=10,
            window=25,
        )
        is False
    )

    # Single-line inside +-25 window around line 60 -> True
    assert (
        is_suggestion_accepted(
            "safe_call(x)",
            merged,
            start_line=60,
            end_line=60,
            window=25,
        )
        is True
    )

    # Multi-line (>=2 lines, >=1 non-trivial line) with unique occurrence matches full-file fallback
    assert (
        is_suggestion_accepted(
            "safe_call(x)\nreturn safe_call_result(x)",
            merged,
            start_line=5,
            end_line=6,
            head_content="def old():\n    pass\n",
            window=10,
        )
        is True
    )

    # Multi-line occurring twice in merged file is ambiguous -> False in full-file fallback
    dup_lines = list(lines)
    dup_lines[90] = "safe_call(x)"
    dup_lines[91] = "return safe_call_result(x)"
    assert (
        is_suggestion_accepted(
            "safe_call(x)\nreturn safe_call_result(x)",
            "\n".join(dup_lines),
            start_line=5,
            end_line=6,
            window=10,
        )
        is False
    )

    # Multi-line where all individual lines are trivial (<8 non-ws chars) -> False in fallback
    assert (
        is_suggestion_accepted(
            "else:\npass\nx = 1",
            "header = 1\n" + ("\n" * 40) + "else:\npass\nx = 1\n",
            start_line=1,
            end_line=1,
            window=5,
        )
        is False
    )

    # Unique fallback match already present in head_content -> False
    assert (
        is_suggestion_accepted(
            "safe_call(x)\nreturn safe_call_result(x)",
            merged,
            start_line=5,
            end_line=6,
            head_content=merged,
            window=10,
        )
        is False
    )


def test_is_suggestion_accepted_trivial_empty_or_non_matching() -> None:
    assert is_suggestion_accepted("   \n\n  ", "x = 1", start_line=1, end_line=1) is None
    assert is_suggestion_accepted("pass", "def f():\n    pass\n", start_line=2, end_line=2) is None
    assert is_suggestion_accepted("return\n}", "return\n}", start_line=1, end_line=2) is None
    assert is_suggestion_accepted("validate_input(x)", "", start_line=1, end_line=1) is False
    assert (
        is_suggestion_accepted(
            "validate_input(x)\nreturn sanitize_output(y)",
            "validate_input(x)\nreturn raw_output(y)",
            start_line=1,
            end_line=2,
        )
        is False
    )


@dataclass
class _FakeFindingRow:
    id: uuid.UUID
    file_path: str
    start_line: int
    end_line: int
    suggestion_code: str | None
    accepted_on_merge: bool | None = None
    head_sha: str = "headsha-1"
    severity: str = "WARNING"


class _FakeScalarResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeExecResult:
    def __init__(
        self,
        rows: list[Any],
        *,
        tuple_rows: list[tuple[Any, ...]] | None = None,
        scalar_one_or_none_val: Any = None,
    ) -> None:
        self._rows = rows
        self._tuple_rows = tuple_rows
        self._scalar_one_or_none_val = scalar_one_or_none_val

    def scalars(self) -> _FakeScalarResult:
        return _FakeScalarResult(self._rows)

    def all(self) -> list[Any]:
        if self._tuple_rows is not None:
            return list(self._tuple_rows)
        return list(self._rows)

    def scalar_one_or_none(self) -> Any:
        return self._scalar_one_or_none_val


class _FakeSession:
    def __init__(
        self,
        rows: list[_FakeFindingRow],
        *,
        known_head_shas: set[str] | None = None,
        update_statuses: list[str] | None = None,
    ) -> None:
        self._rows = rows
        self._known_head_shas = known_head_shas or set()
        self._update_statuses = update_statuses if update_statuses is not None else []
        self.executed: list[Any] = []
        self.committed = False

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, stmt: Any) -> _FakeExecResult:
        self.executed.append(stmt)
        sql_text = str(stmt)
        if getattr(stmt, "is_update", False):
            params = stmt.compile().params
            if "status" in params:
                self._update_statuses.append(str(params["status"]))
            return _FakeExecResult([])
        if "FROM pr_reviews" in sql_text and "JOIN" not in sql_text:
            params = stmt.compile().params
            matched_id = (
                uuid.uuid4()
                if any(
                    isinstance(val, str) and val in self._known_head_shas for val in params.values()
                )
                else None
            )
            return _FakeExecResult([], scalar_one_or_none_val=matched_id)
        if "JOIN pr_reviews" in sql_text:
            rows_out = self._rows
            if "review_findings.severity IN" in sql_text:
                compiled_params = stmt.compile().params
                allowed_severities = {
                    item
                    for key, val in compiled_params.items()
                    if key.startswith("severity") and isinstance(val, (list, tuple, set))
                    for item in val
                }
                rows_out = [row for row in rows_out if row.severity in allowed_severities]
            return _FakeExecResult(
                rows_out,
                tuple_rows=[(row, row.head_sha) for row in rows_out],
            )
        id_filter: set[uuid.UUID] = set()
        for val in stmt.compile().params.values():
            if isinstance(val, (list, tuple, set)):
                for item in val:
                    if isinstance(item, uuid.UUID):
                        id_filter.add(item)
        if id_filter:
            filtered = [
                row for row in self._rows if row.id in id_filter and row.accepted_on_merge is None
            ]
            return _FakeExecResult(filtered)
        return _FakeExecResult(self._rows)

    async def commit(self) -> None:
        self.committed = True


class _FakeSessionFactory:
    def __init__(
        self,
        rows: list[_FakeFindingRow],
        *,
        known_head_shas: set[str] | None = None,
    ) -> None:
        self.rows = rows
        self.known_head_shas = known_head_shas
        self.sessions: list[_FakeSession] = []
        self.update_statuses: list[str] = []

    def __call__(self) -> _FakeSession:
        sess = _FakeSession(
            self.rows,
            known_head_shas=self.known_head_shas,
            update_statuses=self.update_statuses,
        )
        self.sessions.append(sess)
        return sess


class _FakeBlobFetcher:
    def __init__(
        self,
        *,
        status_by_ref_path: dict[tuple[str | None, str], tuple[str, str]] | None = None,
        status_by_path: dict[str, tuple[str, str]] | None = None,
        raise_exc: Exception | None = None,
    ) -> None:
        self.status_by_ref_path = status_by_ref_path or {}
        self.status_by_path = status_by_path or {}
        self.raise_exc = raise_exc
        self.requests: list[BlobSliceRequest] = []

    async def fetch_slices(
        self,
        requests: list[BlobSliceRequest],
        *,
        installation_id: int | None = None,
        in_memory_sources: dict[str, str | bytes] | None = None,
    ) -> BlobBatchFetchReport:
        self.requests.extend(requests)
        if self.raise_exc is not None:
            raise self.raise_exc
        slices: list[BlobSliceResult] = []
        skipped = 0
        fetched = 0
        for req in requests:
            if (req.ref, req.file_path) in self.status_by_ref_path:
                status, content = self.status_by_ref_path[(req.ref, req.file_path)]
            else:
                status, content = self.status_by_path.get(req.file_path, ("not_found", ""))
            if status == "ok":
                fetched += 1
            else:
                skipped += 1
            slices.append(
                BlobSliceResult(
                    request=req,
                    status=status,  # type: ignore[arg-type]
                    resolved_blob_sha="abc123",
                    start_line=1,
                    end_line=max(1, len(content.splitlines())),
                    total_file_lines=max(0, len(content.splitlines())),
                    full_file_tokens=10,
                    content=content,
                    annotated_content="",
                )
            )
        return BlobBatchFetchReport(
            slices=tuple(slices),
            unique_blobs_requested=len(requests),
            unique_blobs_fetched=fetched,
            skipped_blobs=skipped,
            full_file_tokens_by_path={},
            elapsed_ms=1.0,
        )


@pytest.mark.asyncio
async def test_tracker_returns_zero_when_no_pending_findings() -> None:
    factory = _FakeSessionFactory([])
    fetcher = _FakeBlobFetcher()
    tracker = SuggestionAcceptanceTracker(factory, fetcher)  # type: ignore[arg-type]

    summary = await tracker.track_merged_pr(
        repo_id=uuid.uuid4(),
        repo_full_name="Tieens-04/CodeSight-AI",
        pr_number=10,
        merge_commit_sha="deadbeef1234",
        base_ref="main",
        delivery_id="deliv-empty-1",
    )

    assert summary == AcceptanceTrackingSummary(
        repo_full_name="Tieens-04/CodeSight-AI",
        pr_number=10,
        target_ref="deadbeef1234",
        evaluated_count=0,
        accepted_count=0,
        rejected_count=0,
        skipped_files=0,
        status="no_pending_findings",
    )
    assert fetcher.requests == []
    assert factory.sessions[-1].committed is True
    assert factory.update_statuses == ["processed"]


@pytest.mark.asyncio
async def test_tracker_evaluates_findings_spares_non_deleted_skips_and_checks_head() -> None:
    rows = [
        # Applied in merged, absent in head -> True
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/app.py",
            start_line=2,
            end_line=2,
            suggestion_code="return safe_val()",
            head_sha="head-sha-1",
        ),
        # Already existed in head -> False (prevents false positive)
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/app.py",
            start_line=3,
            end_line=3,
            suggestion_code="return existing_fallback()",
            head_sha="head-sha-1",
        ),
        # Not applied in merged -> False
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/app.py",
            start_line=5,
            end_line=5,
            suggestion_code="never_applied_call()",
            head_sha="head-sha-1",
        ),
        # Deleted file (not_found) -> False
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/deleted.py",
            start_line=1,
            end_line=1,
            suggestion_code="return deleted_val()",
            head_sha="head-sha-1",
        ),
        # Binary / oversize / empty / unsafe path / trivial needle -> must stay None (NULL)
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="assets/logo.png",
            start_line=1,
            end_line=1,
            suggestion_code="return non_trivial_val()",
            head_sha="head-sha-1",
        ),
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/huge.py",
            start_line=1,
            end_line=1,
            suggestion_code="return non_trivial_val()",
            head_sha="head-sha-1",
        ),
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/empty.py",
            start_line=1,
            end_line=1,
            suggestion_code="return non_trivial_val()",
            head_sha="head-sha-1",
        ),
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="../escape.py",
            start_line=1,
            end_line=1,
            suggestion_code="return non_trivial_val()",
            head_sha="head-sha-1",
        ),
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/app.py",
            start_line=1,
            end_line=1,
            suggestion_code="pass",
            head_sha="head-sha-1",
        ),
        # Head file missing (not_found) -> stay None (cannot establish baseline)
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/missing_head.py",
            start_line=1,
            end_line=1,
            suggestion_code="return missing_head_val()",
            head_sha="head-sha-1",
        ),
    ]
    factory = _FakeSessionFactory(rows)
    fetcher = _FakeBlobFetcher(
        status_by_ref_path={
            ("main", "src/app.py"): (
                "ok",
                "def run():\n    return safe_val()\n    return existing_fallback()\n",
            ),
            ("head-sha-1", "src/app.py"): (
                "ok",
                "def run():\n    return old_val()\n    return existing_fallback()\n",
            ),
            ("main", "src/deleted.py"): ("not_found", ""),
            ("head-sha-1", "src/deleted.py"): ("ok", "def old():\n    return deleted_val()\n"),
            ("main", "assets/logo.png"): ("binary", ""),
            ("head-sha-1", "assets/logo.png"): ("binary", ""),
            ("main", "src/huge.py"): ("oversize", ""),
            ("head-sha-1", "src/huge.py"): ("oversize", ""),
            ("main", "src/empty.py"): ("empty", ""),
            ("head-sha-1", "src/empty.py"): ("empty", ""),
            ("main", "src/missing_head.py"): ("ok", "return missing_head_val()\n"),
            ("head-sha-1", "src/missing_head.py"): ("not_found", ""),
        }
    )
    tracker = SuggestionAcceptanceTracker(factory, fetcher)  # type: ignore[arg-type]

    summary = await tracker.track_merged_pr(
        repo_id=uuid.uuid4(),
        repo_full_name="Tieens-04/CodeSight-AI",
        pr_number=25,
        merge_commit_sha=None,
        base_ref="main",
        installation_id=99,
        delivery_id="deliv-merge-25",
    )

    assert summary.target_ref == "main"
    assert summary.evaluated_count == 4
    assert summary.accepted_count == 1
    assert summary.rejected_count == 3
    assert summary.skipped_files >= 5
    assert summary.status == "tracked"

    assert rows[0].accepted_on_merge is True
    assert rows[1].accepted_on_merge is False
    assert rows[2].accepted_on_merge is False
    assert rows[3].accepted_on_merge is False
    assert rows[4].accepted_on_merge is None  # binary
    assert rows[5].accepted_on_merge is None  # oversize
    assert rows[6].accepted_on_merge is None  # empty
    assert rows[7].accepted_on_merge is None  # unsafe path
    assert rows[8].accepted_on_merge is None  # trivial needle
    assert rows[9].accepted_on_merge is None  # head missing
    assert factory.sessions[-1].committed is True
    assert factory.update_statuses == ["processed"]


@pytest.mark.asyncio
async def test_tracker_defers_when_pr_head_sha_review_missing_on_non_final_attempt() -> None:
    factory = _FakeSessionFactory([], known_head_shas=set())
    fetcher = _FakeBlobFetcher()
    tracker = SuggestionAcceptanceTracker(factory, fetcher)  # type: ignore[arg-type]

    with pytest.raises(RetryableTaskError, match="sha-in-flight") as exc_info:
        await tracker.track_merged_pr(
            repo_id=uuid.uuid4(),
            repo_full_name="Tieens-04/CodeSight-AI",
            pr_number=25,
            merge_commit_sha="deadbeef",
            base_ref="main",
            pr_head_sha="sha-in-flight",
            is_final_attempt=False,
        )
    assert exc_info.value.retry_after_seconds == 10.0
    assert fetcher.requests == []

    with pytest.raises(RetryableTaskError) as task_exc_info:
        await run_pr_merged_webhook_task(
            {
                "delivery_id": "deliv-wait-head",
                "repo_id": str(uuid.uuid4()),
                "repo_full_name": "Tieens-04/CodeSight-AI",
                "pr_number": 25,
                "merge_commit_sha": "deadbeef",
                "base_ref": "main",
                "pr_head_sha": "sha-in-flight",
            },
            settings=Settings(_env_file=None, app_env="development"),
            session_factory=factory,  # type: ignore[arg-type]
            is_final_attempt=False,
        )
    assert task_exc_info.value.retry_after_seconds == 10.0
    assert factory.update_statuses == []


@pytest.mark.asyncio
async def test_tracker_proceeds_with_warning_when_pr_head_sha_review_missing_on_final_attempt() -> (
    None
):
    rows = [
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/app.py",
            start_line=2,
            end_line=2,
            suggestion_code="return validate_payload()",
            head_sha="sha-prev",
        )
    ]
    factory = _FakeSessionFactory(rows, known_head_shas={"sha-prev"})
    fetcher = GitHubBlobFetcher(auth_provider=None)
    tracker = SuggestionAcceptanceTracker(factory, fetcher)  # type: ignore[arg-type]

    with structlog.testing.capture_logs() as captured:
        summary = await tracker.track_merged_pr(
            repo_id=uuid.uuid4(),
            repo_full_name="Tieens-04/CodeSight-AI",
            pr_number=25,
            merge_commit_sha="deadbeef",
            base_ref="main",
            pr_head_sha="sha-missing-final",
            is_final_attempt=True,
            delivery_id="deliv-final-missing",
            in_memory_sources={"src/app.py": "def fn():\n    return validate_payload()\n"},
            head_in_memory_sources={"src/app.py": "def fn():\n    return False\n"},
        )

    assert summary.status == "tracked"
    assert summary.accepted_count == 1
    assert rows[0].accepted_on_merge is True
    assert factory.update_statuses == ["processed"]
    assert any(
        entry.get("event") == "pr_merged_final_head_review_missing"
        and entry.get("pr_head_sha") == "sha-missing-final"
        for entry in captured
    )


@pytest.mark.asyncio
async def test_tracker_runs_immediately_when_pr_head_sha_review_exists() -> None:
    rows = [
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/app.py",
            start_line=2,
            end_line=2,
            suggestion_code="return validate_payload()",
            head_sha="sha-reviewed",
        )
    ]
    factory = _FakeSessionFactory(rows, known_head_shas={"sha-reviewed"})
    fetcher = GitHubBlobFetcher(auth_provider=None)
    tracker = SuggestionAcceptanceTracker(factory, fetcher)  # type: ignore[arg-type]

    summary = await tracker.track_merged_pr(
        repo_id=uuid.uuid4(),
        repo_full_name="Tieens-04/CodeSight-AI",
        pr_number=25,
        merge_commit_sha="deadbeef",
        base_ref="main",
        pr_head_sha="sha-reviewed",
        is_final_attempt=False,
        in_memory_sources={"src/app.py": "def fn():\n    return validate_payload()\n"},
        head_in_memory_sources={"src/app.py": "def fn():\n    return False\n"},
    )
    assert summary.status == "tracked"
    assert summary.accepted_count == 1
    assert rows[0].accepted_on_merge is True


def test_pr_merged_payload_uses_pr_head_sha_not_head_sha_for_supersede_safety() -> None:
    payload = PRMergedWebhookDispatchPayload(
        delivery_id="deliv-safe",
        repo_id="repo-1",
        repo_full_name="Tieens-04/CodeSight-AI",
        pr_number=25,
        merge_commit_sha="deadbeef",
        base_ref="main",
        pr_head_sha="sha-old",
    ).model_dump(mode="json")
    assert payload["pr_head_sha"] == "sha-old"
    assert "head_sha" not in payload
    assert is_pr_event_superseded(payload) is False


@pytest.mark.asyncio
async def test_tracker_propagates_retryable_errors_for_celery_retry() -> None:
    rows = [
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/app.py",
            start_line=1,
            end_line=1,
            suggestion_code="return validate_payload()",
        )
    ]
    factory = _FakeSessionFactory(rows)

    for exc in (
        RetryableTaskError("timeout"),
        RateLimitTaskError("rate limited", retry_after_seconds=5),
    ):
        fetcher = _FakeBlobFetcher(raise_exc=exc)
        tracker = SuggestionAcceptanceTracker(factory, fetcher)  # type: ignore[arg-type]
        with pytest.raises(type(exc)):
            await tracker.track_merged_pr(
                repo_id=uuid.uuid4(),
                repo_full_name="Tieens-04/CodeSight-AI",
                pr_number=25,
                merge_commit_sha="deadbeef",
                base_ref="main",
            )


@pytest.mark.asyncio
async def test_run_pr_merged_marks_failed_immediately_on_non_retryable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = _FakeSessionFactory(
        [
            _FakeFindingRow(
                id=uuid.uuid4(),
                file_path="src/app.py",
                start_line=1,
                end_line=1,
                suggestion_code="return validate_payload()",
            )
        ]
    )

    class _AuthFailFetcher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def fetch_slices(self, *args: object, **kwargs: object) -> BlobBatchFetchReport:
            raise GitHubAuthError("Bad credentials", status_code=401)

    monkeypatch.setattr("codesight.worker.celery_app.GitHubBlobFetcher", _AuthFailFetcher)

    with pytest.raises(GitHubAuthError):
        await run_pr_merged_webhook_task(
            {
                "delivery_id": "deliv-auth-fail",
                "repo_id": str(uuid.uuid4()),
                "repo_full_name": "Tieens-04/CodeSight-AI",
                "pr_number": 25,
                "base_ref": "main",
            },
            settings=Settings(_env_file=None, app_env="development"),
            session_factory=factory,  # type: ignore[arg-type]
            is_final_attempt=False,
        )
    assert factory.update_statuses == ["failed"]


@pytest.mark.asyncio
async def test_run_pr_merged_keeps_queued_on_non_final_retryable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = _FakeSessionFactory(
        [
            _FakeFindingRow(
                id=uuid.uuid4(),
                file_path="src/app.py",
                start_line=1,
                end_line=1,
                suggestion_code="return validate_payload()",
            )
        ]
    )

    class _RetryFailFetcher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def fetch_slices(self, *args: object, **kwargs: object) -> BlobBatchFetchReport:
            raise RetryableTaskError("GitHub 503")

    monkeypatch.setattr("codesight.worker.celery_app.GitHubBlobFetcher", _RetryFailFetcher)

    with pytest.raises(RetryableTaskError):
        await run_pr_merged_webhook_task(
            {
                "delivery_id": "deliv-retry-503",
                "repo_id": str(uuid.uuid4()),
                "repo_full_name": "Tieens-04/CodeSight-AI",
                "pr_number": 25,
                "base_ref": "main",
            },
            settings=Settings(_env_file=None, app_env="development"),
            session_factory=factory,  # type: ignore[arg-type]
            is_final_attempt=False,
        )
    assert factory.update_statuses == []


@pytest.mark.asyncio
async def test_tracker_works_with_real_github_blob_fetcher_in_memory() -> None:
    rows = [
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/demo.py",
            start_line=2,
            end_line=2,
            suggestion_code="return validate_ok()",
        )
    ]
    factory = _FakeSessionFactory(rows)
    fetcher = GitHubBlobFetcher(auth_provider=None)
    tracker = SuggestionAcceptanceTracker(factory, fetcher)  # type: ignore[arg-type]

    summary = await tracker.track_merged_pr(
        repo_id=uuid.uuid4(),
        repo_full_name="Tieens-04/CodeSight-AI",
        pr_number=31,
        merge_commit_sha="cafebabe",
        base_ref="main",
        in_memory_sources={"src/demo.py": "def ok():\n    return validate_ok()\n"},
        head_in_memory_sources={"src/demo.py": "def ok():\n    return False\n"},
    )
    assert summary.accepted_count == 1
    assert rows[0].accepted_on_merge is True


def test_build_langfuse_trace_url_variants() -> None:
    assert build_langfuse_trace_url(None) is None
    assert build_langfuse_trace_url("   ") is None
    assert build_langfuse_trace_url("-") is None

    hex_id = "0123456789abcdef0123456789abcdef"
    settings_with_proj = Settings(
        _env_file=None,
        langfuse_host="https://cloud.langfuse.com/",
        langfuse_project_id="proj-123",
    )
    assert (
        build_langfuse_trace_url(hex_id, settings_with_proj)
        == f"https://cloud.langfuse.com/project/proj-123/traces/{hex_id}"
    )

    settings_without_proj = Settings(
        _env_file=None,
        langfuse_host="https://langfuse.internal/",
        langfuse_project_id="  ",
    )
    url = build_langfuse_trace_url("delivery-seed-abc", settings_without_proj)
    assert url is not None
    assert url.startswith("https://langfuse.internal/trace/")
    assert len(url.rsplit("/", 1)[-1]) == 32


def test_load_benchmark_overlay_cache_missing_and_malformed(tmp_path: Path) -> None:
    _BENCHMARK_CACHE.clear()
    missing = tmp_path / "missing.json"
    assert load_benchmark_overlay(missing) is None

    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json", encoding="utf-8")
    assert load_benchmark_overlay(bad) is None
    # Subsequent call hits mtime cache and still safely returns None
    assert load_benchmark_overlay(bad) is None

    valid = tmp_path / "latest_benchmark.json"
    payload = {
        "run_id": "2026-12-01T08:42:37Z",
        "mode": "live",
        "golden_pr_count": 24,
        "metrics": {
            "precision": 0.894737,
            "recall": 0.85,
            "f1": 0.871795,
            "suggestion_syntax_pass_rate": 1.0,
            "token_reduction": 0.564663,
            "avg_e2e_latency_seconds": 19.6921,
        },
    }
    valid.write_text(json.dumps(payload), encoding="utf-8")
    overlay = load_benchmark_overlay(valid)
    assert overlay is not None
    assert overlay.golden_pr_count == 24
    assert overlay.precision == 0.8947
    assert overlay.avg_e2e_latency_seconds == 19.69
    # Second call uses cached object for same mtime
    assert load_benchmark_overlay(valid) is overlay


def test_audit04_04_load_benchmark_overlay_cassette_null_latency_and_warning_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _BENCHMARK_CACHE.clear()
    warnings_logged: list[tuple[str, dict[str, Any]]] = []

    class _SpyLogger:
        def warning(self, event: str, **kwargs: Any) -> None:
            warnings_logged.append((event, kwargs))

    monkeypatch.setattr("codesight.api.routes.radar.logger", _SpyLogger())

    missing = tmp_path / "missing.json"
    assert load_benchmark_overlay(missing) is None
    assert warnings_logged == []

    base_metrics: dict[str, Any] = {
        "precision": 0.9474,
        "recall": 0.9,
        "f1": 0.9231,
        "suggestion_syntax_pass_rate": 1.0,
        "token_reduction": 0.5647,
        "avg_e2e_latency_seconds": None,
    }
    cassette_null = tmp_path / "cassette_null.json"
    cassette_null.write_text(
        json.dumps(
            {
                "run_id": "2026-12-13T00:00:00Z",
                "mode": "cassette",
                "golden_pr_count": 24,
                "metrics": base_metrics,
            }
        ),
        encoding="utf-8",
    )
    overlay_null = load_benchmark_overlay(cassette_null)
    assert isinstance(overlay_null, RadarBenchmarkOverlay)
    assert overlay_null.mode == "cassette"
    assert overlay_null.golden_pr_count == 24
    assert overlay_null.avg_e2e_latency_seconds is None
    assert warnings_logged == []

    metrics_omitted = dict(base_metrics)
    metrics_omitted.pop("avg_e2e_latency_seconds")
    cassette_omitted = tmp_path / "cassette_omitted.json"
    cassette_omitted.write_text(
        json.dumps(
            {
                "run_id": "2026-12-13T00:00:01Z",
                "mode": "cassette",
                "golden_pr_count": 24,
                "metrics": metrics_omitted,
            }
        ),
        encoding="utf-8",
    )
    overlay_omitted = load_benchmark_overlay(cassette_omitted)
    assert isinstance(overlay_omitted, RadarBenchmarkOverlay)
    assert overlay_omitted.avg_e2e_latency_seconds is None
    assert warnings_logged == []

    malformed_cases: list[tuple[str, str, str]] = [
        ("invalid_json.json", "{not json", "JSONDecodeError"),
        ("non_dict_root.json", "[]", "ValueError"),
        (
            "non_dict_metrics.json",
            json.dumps(
                {
                    "run_id": "r",
                    "mode": "live",
                    "golden_pr_count": 24,
                    "metrics": None,
                }
            ),
            "ValueError",
        ),
        (
            "bool_latency.json",
            json.dumps(
                {
                    "run_id": "r",
                    "mode": "live",
                    "golden_pr_count": 24,
                    "metrics": {**base_metrics, "avg_e2e_latency_seconds": True},
                }
            ),
            "TypeError",
        ),
        (
            "bad_str_latency.json",
            json.dumps(
                {
                    "run_id": "r",
                    "mode": "live",
                    "golden_pr_count": 24,
                    "metrics": {**base_metrics, "avg_e2e_latency_seconds": "bad"},
                }
            ),
            "ValueError",
        ),
        (
            "nan_latency.json",
            (
                '{"run_id": "r", "mode": "live", "golden_pr_count": 24, '
                '"metrics": {"precision": 0.9, "recall": 0.9, "f1": 0.9, '
                '"suggestion_syntax_pass_rate": 1.0, "token_reduction": 0.5, '
                '"avg_e2e_latency_seconds": NaN}}'
            ),
            "ValidationError",
        ),
    ]

    for filename, raw_text, expected_error_type in malformed_cases:
        warnings_logged.clear()
        bad_file = tmp_path / filename
        bad_file.write_text(raw_text, encoding="utf-8")
        assert load_benchmark_overlay(bad_file) is None
        assert len(warnings_logged) == 1
        event, kwargs = warnings_logged[0]
        assert event == "radar_benchmark_overlay_invalid"
        assert kwargs["path"] == str(bad_file)
        assert kwargs["error_type"] == expected_error_type
        # Second call with same mtime hits cache and does not re-emit warning
        assert load_benchmark_overlay(bad_file) is None
        assert len(warnings_logged) == 1


@pytest.mark.asyncio
async def test_tracker_in_memory_sources_missing_files_do_not_call_github_api() -> None:
    def _fail_outbound_http(request: httpx.Request) -> httpx.Response:
        raise AssertionError(
            f"Unexpected outbound HTTP call in offline test: {request.method} {request.url}"
        )

    rows = [
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/applied.py",
            start_line=2,
            end_line=2,
            suggestion_code="return validate_ok()",
            head_sha="sha-head-offline",
        ),
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/deleted.py",
            start_line=2,
            end_line=2,
            suggestion_code="return cleanup_temp()",
            head_sha="sha-head-offline",
        ),
        _FakeFindingRow(
            id=uuid.uuid4(),
            file_path="src/missing_head.py",
            start_line=2,
            end_line=2,
            suggestion_code="return keep_safe()",
            head_sha="sha-head-offline",
        ),
    ]
    factory = _FakeSessionFactory(rows, known_head_shas={"sha-head-offline"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_fail_outbound_http)) as fail_client:
        fetcher = GitHubBlobFetcher(
            auth_provider=None,
            http_client=fail_client,
            allow_public_fallback=True,
        )
        tracker = SuggestionAcceptanceTracker(factory, fetcher)  # type: ignore[arg-type]

        summary = await tracker.track_merged_pr(
            repo_id=uuid.uuid4(),
            repo_full_name="Tieens-04/CodeSight-AI",
            pr_number=33,
            merge_commit_sha="deadbeef" * 5,
            base_ref="main",
            pr_head_sha="sha-head-offline",
            in_memory_sources={
                "src/applied.py": "def fn():\n    return validate_ok()\n",
                "src/missing_head.py": "def fn():\n    return keep_safe()\n",
            },
            head_in_memory_sources={
                "src/applied.py": "def fn():\n    return False\n",
                "src/deleted.py": "def cleanup():\n    return old_cleanup()\n",
            },
        )

    assert summary.status == "tracked"
    assert summary.evaluated_count == 2
    assert summary.accepted_count == 1
    assert summary.rejected_count == 1
    assert summary.skipped_files == 2
    assert rows[0].accepted_on_merge is True
    assert rows[1].accepted_on_merge is False
    assert rows[2].accepted_on_merge is None


@pytest.mark.asyncio
async def test_audit02_10_tracker_excludes_info_findings_in_sql_and_tracking() -> None:
    from typing import cast

    from sqlalchemy.dialects import postgresql

    warn_row = _FakeFindingRow(
        id=uuid.uuid4(),
        file_path="src/warn.py",
        start_line=2,
        end_line=2,
        suggestion_code="return validate_ok()",
        head_sha="sha-head-info-filter",
        severity="WARNING",
    )
    info_row = _FakeFindingRow(
        id=uuid.uuid4(),
        file_path="src/info.py",
        start_line=2,
        end_line=2,
        suggestion_code="return hidden_info_fix()",
        head_sha="sha-head-info-filter",
        severity="INFO",
    )
    factory = _FakeSessionFactory([warn_row, info_row], known_head_shas={"sha-head-info-filter"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(404))
    ) as client:
        fetcher = GitHubBlobFetcher(
            auth_provider=None,
            http_client=client,
            allow_public_fallback=True,
        )
        tracker = SuggestionAcceptanceTracker(factory, fetcher)  # type: ignore[arg-type]
        summary = await tracker.track_merged_pr(
            repo_id=uuid.uuid4(),
            repo_full_name="Tieens-04/CodeSight-AI",
            pr_number=34,
            merge_commit_sha="deadbeef" * 5,
            base_ref="main",
            pr_head_sha="sha-head-info-filter",
            in_memory_sources={
                "src/warn.py": "def fn():\n    return validate_ok()\n",
                "src/info.py": "def fn():\n    return original_info()\n",
            },
            head_in_memory_sources={
                "src/warn.py": "def fn():\n    return False\n",
                "src/info.py": "def fn():\n    return original_info()\n",
            },
        )

    join_stmts = [
        stmt
        for sess in factory.sessions
        for stmt in sess.executed
        if "JOIN pr_reviews" in str(stmt)
    ]
    assert len(join_stmts) == 1
    pg_dialect = cast(Any, postgresql.dialect)()
    rendered_sql = str(
        join_stmts[0].compile(dialect=pg_dialect, compile_kwargs={"literal_binds": True})
    )
    assert "review_findings.severity IN ('CRITICAL', 'WARNING')" in rendered_sql

    assert summary.evaluated_count == 1
    assert summary.accepted_count == 1
    assert summary.rejected_count == 0
    assert warn_row.accepted_on_merge is True
    assert info_row.accepted_on_merge is None
