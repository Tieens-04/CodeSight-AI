"""Track suggestion acceptance on merged PRs in RAM via GitHubBlobFetcher (NFR-3)."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

import sqlalchemy as sa
import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from codesight.core.errors import RetryableTaskError
from codesight.db.models import PRReview, ReviewFinding, WebhookEvent
from codesight.vcs.blob_fetcher import (
    BlobSliceRequest,
    GitHubBlobFetcher,
    SliceStatus,
    validate_safe_repo_path,
)

DEFAULT_MATCH_WINDOW_LINES: int = 25
_MAX_WHOLE_FILE_END_LINE: int = 1_000_000
_MIN_NEEDLE_NON_WHITESPACE_CHARS: int = 8
_PENDING_HEAD_REVIEW_RETRY_SECONDS: float = 10.0
_WHITESPACE_RE = re.compile(r"\s+")

logger = structlog.get_logger("codesight.scoring.acceptance_tracker")

type _PendingFindingMeta = tuple[uuid.UUID, str, int, int, str, str]


@dataclass(frozen=True, slots=True)
class AcceptanceTrackingSummary:
    """Metadata summary returned after evaluating merged PR suggestions."""

    repo_full_name: str
    pr_number: int
    target_ref: str
    evaluated_count: int
    accepted_count: int
    rejected_count: int
    skipped_files: int
    status: Literal["tracked", "no_pending_findings"]


def _normalize_non_empty_lines(raw_text: str) -> list[str]:
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    for line in normalized.split("\n"):
        compact = _WHITESPACE_RE.sub(" ", line.strip())
        if compact:
            out.append(compact)
    return out


def _non_whitespace_len(lines: list[str]) -> int:
    return sum(len("".join(line.split())) for line in lines)


def _contains_subsequence(haystack: list[str], needle: list[str]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    span = len(needle)
    limit = len(haystack) - span + 1
    return any(haystack[idx : idx + span] == needle for idx in range(limit))


def _count_subsequence_occurrences(haystack: list[str], needle: list[str]) -> int:
    if not needle or len(needle) > len(haystack):
        return 0
    span = len(needle)
    limit = len(haystack) - span + 1
    return sum(1 for idx in range(limit) if haystack[idx : idx + span] == needle)


def _extract_window_lines(content: str, start_line: int, end_line: int, window: int) -> list[str]:
    raw_lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    total_lines = len(raw_lines)
    win_start = max(1, start_line - max(0, window))
    win_end = min(total_lines, max(win_start, end_line + max(0, window)))
    return _normalize_non_empty_lines("\n".join(raw_lines[win_start - 1 : win_end]))


def _is_non_trivial_suggestion(suggestion_code: str) -> bool:
    needle = _normalize_non_empty_lines(suggestion_code)
    return bool(needle) and _non_whitespace_len(needle) >= _MIN_NEEDLE_NON_WHITESPACE_CHARS


def is_suggestion_accepted(
    suggestion_code: str,
    merged_content: str,
    *,
    start_line: int,
    end_line: int,
    head_content: str | None = None,
    window: int = DEFAULT_MATCH_WINDOW_LINES,
) -> bool | None:
    """Return True when a non-trivial suggestion appears in merged_content but not head_content."""
    needle = _normalize_non_empty_lines(suggestion_code)
    if not needle or _non_whitespace_len(needle) < _MIN_NEEDLE_NON_WHITESPACE_CHARS:
        return None
    if not merged_content:
        return False

    merged_window = _extract_window_lines(merged_content, start_line, end_line, window)
    if _contains_subsequence(merged_window, needle):
        if head_content is not None:
            head_window = _extract_window_lines(head_content, start_line, end_line, window)
            if _contains_subsequence(head_window, needle):
                return False
        return True

    if len(needle) >= 2 and any(
        _non_whitespace_len([line]) >= _MIN_NEEDLE_NON_WHITESPACE_CHARS for line in needle
    ):
        merged_full = _normalize_non_empty_lines(merged_content)
        if _count_subsequence_occurrences(merged_full, needle) == 1:
            if head_content is not None and _contains_subsequence(
                _normalize_non_empty_lines(head_content), needle
            ):
                return False
            return True
    return False


class SuggestionAcceptanceTracker:
    """Evaluates pending ReviewFinding suggestions on merged PRs without disk persistence."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        blob_fetcher: GitHubBlobFetcher,
    ) -> None:
        self._session_factory = session_factory
        self._blob_fetcher = blob_fetcher

    async def _evaluate_in_ram(
        self,
        *,
        repo_full_name: str,
        target_ref: str,
        pending_meta: list[_PendingFindingMeta],
        installation_id: int | None,
        in_memory_sources: Mapping[str, str | bytes] | None,
        head_in_memory_sources: Mapping[str, str | bytes] | None,
    ) -> tuple[dict[uuid.UUID, bool], int]:
        unique_merged_paths: set[str] = set()
        unique_head_pairs: set[tuple[str, str]] = set()
        normalized_by_id: dict[uuid.UUID, str | None] = {}
        trivial_ids: set[uuid.UUID] = set()
        skipped_files = 0

        for finding_id, raw_path, _, _, suggestion_code, head_sha in pending_meta:
            needle = _normalize_non_empty_lines(suggestion_code)
            if not needle or _non_whitespace_len(needle) < _MIN_NEEDLE_NON_WHITESPACE_CHARS:
                trivial_ids.add(finding_id)
                continue
            try:
                norm_path = validate_safe_repo_path(raw_path)
            except ValueError:
                normalized_by_id[finding_id] = None
                skipped_files += 1
                continue
            normalized_by_id[finding_id] = norm_path
            unique_merged_paths.add(norm_path)
            if head_sha and head_sha != target_ref:
                unique_head_pairs.add((head_sha, norm_path))

        slices_by_ref_path: dict[tuple[str, str], tuple[SliceStatus, str]] = {}
        decisions: dict[uuid.UUID, bool] = {}
        try:
            if in_memory_sources is None:
                requests = [
                    BlobSliceRequest(
                        repo_full_name=repo_full_name,
                        file_path=norm_path,
                        start_line=1,
                        end_line=_MAX_WHOLE_FILE_END_LINE,
                        ref=target_ref,
                        prefer_in_memory=False,
                    )
                    for norm_path in sorted(unique_merged_paths)
                ]
                requests.extend(
                    BlobSliceRequest(
                        repo_full_name=repo_full_name,
                        file_path=norm_path,
                        start_line=1,
                        end_line=_MAX_WHOLE_FILE_END_LINE,
                        ref=head_sha,
                        prefer_in_memory=False,
                    )
                    for head_sha, norm_path in sorted(unique_head_pairs)
                )
                if requests:
                    report = await self._blob_fetcher.fetch_slices(
                        requests,
                        installation_id=installation_id,
                    )
                    for slice_res in report.slices:
                        ref_key = slice_res.request.ref or target_ref
                        slices_by_ref_path[(ref_key, slice_res.request.file_path)] = (
                            slice_res.status,
                            slice_res.content,
                        )
                        if slice_res.status != "ok":
                            skipped_files += 1
            else:
                merged_requests = [
                    BlobSliceRequest(
                        repo_full_name=repo_full_name,
                        file_path=norm_path,
                        start_line=1,
                        end_line=_MAX_WHOLE_FILE_END_LINE,
                        ref=None,
                        prefer_in_memory=True,
                    )
                    for norm_path in sorted(unique_merged_paths)
                ]
                if merged_requests:
                    merged_report = await self._blob_fetcher.fetch_slices(
                        merged_requests,
                        installation_id=installation_id,
                        in_memory_sources=in_memory_sources,
                    )
                    for slice_res in merged_report.slices:
                        slices_by_ref_path[(target_ref, slice_res.request.file_path)] = (
                            slice_res.status,
                            slice_res.content,
                        )
                        if slice_res.status != "ok":
                            skipped_files += 1

                if head_in_memory_sources is not None and unique_head_pairs:
                    sorted_head_pairs = sorted(unique_head_pairs)
                    head_requests = [
                        BlobSliceRequest(
                            repo_full_name=repo_full_name,
                            file_path=norm_path,
                            start_line=1,
                            end_line=_MAX_WHOLE_FILE_END_LINE,
                            ref=None,
                            prefer_in_memory=True,
                        )
                        for _, norm_path in sorted_head_pairs
                    ]
                    head_report = await self._blob_fetcher.fetch_slices(
                        head_requests,
                        installation_id=installation_id,
                        in_memory_sources=head_in_memory_sources,
                    )
                    for (head_sha, _), slice_res in zip(
                        sorted_head_pairs, head_report.slices, strict=True
                    ):
                        slices_by_ref_path[(head_sha, slice_res.request.file_path)] = (
                            slice_res.status,
                            slice_res.content,
                        )
                        if slice_res.status != "ok":
                            skipped_files += 1

            for finding_id, _, start_line, end_line, suggestion_code, head_sha in pending_meta:
                if finding_id in trivial_ids:
                    continue
                target_path = normalized_by_id.get(finding_id)
                if target_path is None:
                    continue
                merged_entry = slices_by_ref_path.get((target_ref, target_path))
                if merged_entry is None:
                    continue
                merged_status, merged_content = merged_entry
                if merged_status == "not_found":
                    decisions[finding_id] = False
                    continue
                if merged_status != "ok":
                    continue

                head_content: str | None
                if in_memory_sources is not None and head_in_memory_sources is None:
                    head_content = None
                elif not head_sha:
                    continue
                elif head_sha == target_ref:
                    head_content = merged_content
                else:
                    head_entry = slices_by_ref_path.get((head_sha, target_path))
                    if head_entry is None or head_entry[0] != "ok":
                        continue
                    head_content = head_entry[1]

                verdict = is_suggestion_accepted(
                    suggestion_code,
                    merged_content,
                    start_line=start_line,
                    end_line=end_line,
                    head_content=head_content,
                )
                if verdict is not None:
                    decisions[finding_id] = verdict
        finally:
            # NFR-3: release RAM source buffers
            slices_by_ref_path.clear()

        return decisions, skipped_files

    async def track_merged_pr(
        self,
        *,
        repo_id: uuid.UUID,
        repo_full_name: str,
        pr_number: int,
        merge_commit_sha: str | None,
        base_ref: str,
        pr_head_sha: str | None = None,
        is_final_attempt: bool = False,
        installation_id: int | None = None,
        delivery_id: str | None = None,
        in_memory_sources: Mapping[str, str | bytes] | None = None,
        head_in_memory_sources: Mapping[str, str | bytes] | None = None,
    ) -> AcceptanceTrackingSummary:
        """Fetch target files in RAM, match suggestions, and update accepted_on_merge."""
        target_ref = (merge_commit_sha or "").strip() or base_ref.strip() or "main"

        pending_stmt = (
            sa.select(ReviewFinding, PRReview.head_sha)
            .join(PRReview, ReviewFinding.pr_review_id == PRReview.id)
            .where(
                PRReview.repo_id == repo_id,
                PRReview.pr_number == pr_number,
                PRReview.status.in_(("completed", "superseded")),
                ReviewFinding.severity.in_(("CRITICAL", "WARNING")),
                ReviewFinding.suggestion_code.is_not(None),
                ReviewFinding.accepted_on_merge.is_(None),
            )
        )
        pending_meta: list[_PendingFindingMeta] = []
        async with self._session_factory() as session:
            normalized_pr_head_sha = (pr_head_sha or "").strip() or None
            if normalized_pr_head_sha is not None:
                head_review_id = (
                    await session.execute(
                        sa.select(PRReview.id)
                        .where(
                            PRReview.repo_id == repo_id,
                            PRReview.pr_number == pr_number,
                            PRReview.head_sha == normalized_pr_head_sha,
                            PRReview.status.in_(("completed", "superseded", "failed")),
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if head_review_id is None:
                    if not is_final_attempt:
                        raise RetryableTaskError(
                            f"Review for head SHA {normalized_pr_head_sha} not yet recorded "
                            f"for {repo_full_name}#{pr_number}.",
                            retry_after_seconds=_PENDING_HEAD_REVIEW_RETRY_SECONDS,
                        )
                    logger.warning(
                        "pr_merged_final_head_review_missing",
                        repo=repo_full_name,
                        pr_number=pr_number,
                        pr_head_sha=normalized_pr_head_sha,
                    )

            pending_rows = (await session.execute(pending_stmt)).all()
            pending_meta = [
                (
                    row.id,
                    row.file_path,
                    row.start_line,
                    row.end_line,
                    row.suggestion_code or "",
                    str(head_sha or "").strip(),
                )
                for row, head_sha in pending_rows
                if _is_non_trivial_suggestion(row.suggestion_code or "")
            ]
            if not pending_meta and delivery_id:
                await session.execute(
                    sa.update(WebhookEvent)
                    .where(WebhookEvent.delivery_id == delivery_id)
                    .values(status="processed")
                )
                await session.commit()

        decisions: dict[uuid.UUID, bool] = {}
        skipped_files = 0
        if pending_meta:
            decisions, skipped_files = await self._evaluate_in_ram(
                repo_full_name=repo_full_name,
                target_ref=target_ref,
                pending_meta=pending_meta,
                installation_id=installation_id,
                in_memory_sources=in_memory_sources,
                head_in_memory_sources=head_in_memory_sources,
            )

            async with self._session_factory() as session:
                if decisions:
                    target_rows = list(
                        (
                            await session.execute(
                                sa.select(ReviewFinding).where(
                                    ReviewFinding.id.in_(list(decisions)),
                                    ReviewFinding.accepted_on_merge.is_(None),
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    for row in target_rows:
                        row.accepted_on_merge = decisions[row.id]
                if delivery_id:
                    await session.execute(
                        sa.update(WebhookEvent)
                        .where(WebhookEvent.delivery_id == delivery_id)
                        .values(status="processed")
                    )
                if decisions or delivery_id:
                    await session.commit()

        status: Literal["tracked", "no_pending_findings"] = (
            "tracked" if pending_meta else "no_pending_findings"
        )
        evaluated_count = len(decisions)
        accepted_count = sum(1 for val in decisions.values() if val)
        rejected_count = evaluated_count - accepted_count
        logger.info(
            "pr_merged_acceptance_tracked",
            repo=repo_full_name,
            pr_number=pr_number,
            target_ref=target_ref,
            evaluated_count=evaluated_count,
            accepted_count=accepted_count,
            rejected_count=rejected_count,
            skipped_files=skipped_files,
            status=status,
        )
        return AcceptanceTrackingSummary(
            repo_full_name=repo_full_name,
            pr_number=pr_number,
            target_ref=target_ref,
            evaluated_count=evaluated_count,
            accepted_count=accepted_count,
            rejected_count=rejected_count,
            skipped_files=skipped_files,
            status=status,
        )
