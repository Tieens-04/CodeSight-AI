"""Redis Blob SHA Cache (`file_review:{repo_id}:{blob_sha}:{config_hash}`, 7d TTL, NFR-3)."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal

import redis.asyncio as redis_async
import redis.exceptions
import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from codesight.agents.prompts import (
    CRITIC_PROMPT_VERSION,
    PERF_ARCH_PROMPT_VERSION,
    SECURITY_PROMPT_VERSION,
)
from codesight.agents.schemas import VerifiedFinding
from codesight.core.config import Settings, effective_gemini_thinking_level
from codesight.diff.file_filter import estimate_tokens, normalize_diff_path
from codesight.diff.models import FilterMetrics, ParsedFileDiff, ParsedPullRequestDiff
from codesight.vcs._http import is_full_blob_sha as is_full_blob_sha

if TYPE_CHECKING:
    from codesight.rag.token_packer import TokenBudgetMetrics

DEFAULT_SHA_CACHE_TTL_SECONDS: Final[int] = 604_800  # 7 days
SHA_CACHE_KEY_PREFIX: Final[str] = "file_review"

type SHACacheContextMode = Literal["rag", "ast_only"]

logger = structlog.get_logger("codesight.worker.sha_cache")


def compute_review_profile_hash(
    settings: Settings,
    *,
    security_prompt_version: str | None = None,
    perf_arch_prompt_version: str | None = None,
    critic_prompt_version: str | None = None,
) -> str:
    """Hash LLM settings and prompt versions affecting review output (16-char hex)."""
    sec_ver = (
        security_prompt_version if security_prompt_version is not None else SECURITY_PROMPT_VERSION
    )
    perf_ver = (
        perf_arch_prompt_version
        if perf_arch_prompt_version is not None
        else PERF_ARCH_PROMPT_VERSION
    )
    critic_ver = (
        critic_prompt_version if critic_prompt_version is not None else CRITIC_PROMPT_VERSION
    )
    seed_parts: list[str] = [
        settings.llm_provider.strip().lower(),
        settings.auditor_model.strip(),
        settings.critic_model.strip(),
        f"{round(float(settings.critic_min_confidence), 6):.6f}",
        sec_ver.strip(),
        perf_ver.strip(),
        critic_ver.strip(),
    ]
    if (thinking_level := effective_gemini_thinking_level(settings)) is not None:
        seed_parts.append(f"thinking_level:{thinking_level}")
    seed = "\0".join(seed_parts)
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def compute_patch_fingerprint(parsed_file: ParsedFileDiff) -> str:
    """Compute a zero-code SHA-256 fingerprint over path, change type, and hunk diff lines."""
    hasher = hashlib.sha256()
    norm_path = normalize_diff_path(parsed_file.file_path).rstrip("/") or parsed_file.file_path
    norm_old = normalize_diff_path(parsed_file.old_path).rstrip("/") if parsed_file.old_path else ""
    hasher.update(f"{norm_path}\0{norm_old}\0{parsed_file.change_type}\n".encode())
    for hunk in parsed_file.hunks:
        header = f"|{hunk.old_start},{hunk.old_count},{hunk.new_start},{hunk.new_count}\n"
        hasher.update(header.encode("utf-8"))
        for line in hunk.lines:
            row = f"{line.kind}:{line.left_line}:{line.right_line}:{line.content}\n"
            hasher.update(row.encode("utf-8"))
    return hasher.hexdigest()[:32]


def _validate_key_segment(raw: str, *, name: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"{name} must not be empty.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch == ":" for ch in cleaned):
        raise ValueError(f"{name} contains invalid cache key characters.")
    return cleaned


def _normalize_profile_hash(review_profile_hash: str | None) -> str | None:
    if not isinstance(review_profile_hash, str):
        return None
    cleaned = review_profile_hash.strip().lower()
    return cleaned or None


def build_sha_cache_key(
    repo_id: str,
    blob_sha: str,
    config_hash: str,
    *,
    file_path: str | None = None,
    patch_fingerprint: str | None = None,
    context_mode: SHACacheContextMode = "ast_only",
    review_profile_hash: str | None = None,
) -> str:
    """Build deterministic Redis SHA cache key scoped by repo, blob, config, and context mode."""
    clean_repo = _validate_key_segment(repo_id, name="repo_id")
    clean_sha = _validate_key_segment(blob_sha, name="blob_sha").lower()
    clean_cfg = _validate_key_segment(config_hash, name="config_hash").lower()
    clean_profile = _normalize_profile_hash(review_profile_hash)
    base = f"{SHA_CACHE_KEY_PREFIX}:{clean_repo}:{clean_sha}:{clean_cfg}"
    if (
        file_path is None
        and patch_fingerprint is None
        and context_mode == "ast_only"
        and clean_profile is None
    ):
        return base
    norm_path = normalize_diff_path(file_path or "").rstrip("/")
    clean_fp = (patch_fingerprint or "").strip().lower()
    if clean_profile is not None:
        scope_seed = f"{norm_path}\0{clean_fp}\0{context_mode}\0{clean_profile}"
    elif context_mode == "ast_only":
        scope_seed = f"{norm_path}\0{clean_fp}"
    else:
        scope_seed = f"{norm_path}\0{clean_fp}\0{context_mode}"
    scope_digest = hashlib.sha256(scope_seed.encode()).hexdigest()[:16]
    return f"{base}:{scope_digest}"


class CachedFileReview(BaseModel):
    """NFR-3 compliant file-level review result cached in Redis (zero raw source/diff)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    file_path: str = Field(min_length=1)
    blob_sha: str = Field(min_length=1)
    config_hash: str = Field(min_length=1)
    patch_fingerprint: str | None = None
    context_mode: SHACacheContextMode = "ast_only"
    review_profile_hash: str | None = None
    findings: tuple[VerifiedFinding, ...] = ()
    net_delta_cc: int = 0
    high_cc_count: int = Field(default=0, ge=0)
    cached_at: str = Field(
        default_factory=lambda: datetime.now(UTC).isoformat().replace("+00:00", "Z")
    )


@dataclass(frozen=True, slots=True)
class SHACacheLookupResult:
    """Batch Redis MGET lookup outcome partitioned into cache hits and uncached files."""

    hits: dict[str, CachedFileReview]
    misses: tuple[ParsedFileDiff, ...]
    elapsed_ms: float
    degraded: bool = False

    @property
    def hit_count(self) -> int:
        """Return number of PR files served directly from Redis SHA cache."""
        return len(self.hits)

    @property
    def miss_count(self) -> int:
        """Return number of PR files requiring fresh AI review."""
        return len(self.misses)


def _revalidate_cached_findings(
    parsed_file: ParsedFileDiff,
    cached_findings: Sequence[VerifiedFinding],
) -> tuple[VerifiedFinding, ...]:
    """Re-bind cached findings to current path and strip stale suggestions outside hunks."""
    norm_path = normalize_diff_path(parsed_file.file_path).rstrip("/") or parsed_file.file_path
    reconciled: list[VerifiedFinding] = []
    for finding in cached_findings:
        updates: dict[str, Any] = {}
        if normalize_diff_path(finding.file_path).rstrip("/") != norm_path:
            updates["file_path"] = norm_path
        if finding.suggestion is not None:
            s_start = finding.suggestion.start_line
            s_end = finding.suggestion.end_line
            in_hunk = (
                parsed_file.is_line_commentable(s_end)
                if s_start == s_end
                else parsed_file.is_range_commentable(s_start, s_end)
            )
            if not in_hunk:
                updates["suggestion"] = None
                updates["suggestion_stripped_reason"] = "cached_outside_current_hunk"
                if not finding.suggestion_explanation and finding.suggestion.explanation:
                    updates["suggestion_explanation"] = finding.suggestion.explanation
        reconciled.append(finding.model_copy(update=updates) if updates else finding)
    return tuple(reconciled)


class RedisBlobSHACache:
    """Fail-open Redis cache keyed by `(repo_id, blob_sha, config_hash)` with 7-day TTL."""

    def __init__(
        self,
        redis_client: redis_async.Redis,
        *,
        ttl_seconds: int = DEFAULT_SHA_CACHE_TTL_SECONDS,
    ) -> None:
        if isinstance(ttl_seconds, bool) or ttl_seconds < 1:
            raise ValueError("ttl_seconds must be a positive integer.")
        self._redis = redis_client
        self._ttl_seconds = ttl_seconds

    async def get_many(
        self,
        *,
        repo_id: str,
        config_hash: str,
        files: Sequence[ParsedFileDiff],
        context_mode: SHACacheContextMode = "ast_only",
        review_profile_hash: str | None = None,
    ) -> SHACacheLookupResult:
        """Fetch cached file reviews in a single Redis MGET round-trip (< 10ms typical)."""
        started = time.perf_counter()
        if not files:
            return SHACacheLookupResult(hits={}, misses=(), elapsed_ms=0.0)

        clean_profile = _normalize_profile_hash(review_profile_hash)
        lookup_targets: list[tuple[int, ParsedFileDiff, str]] = []
        for idx, pf in enumerate(files):
            if (
                pf.change_type == "deleted"
                or not pf.hunks
                or not pf.annotated_diff.strip()
                or not is_full_blob_sha(pf.blob_sha)
            ):
                continue
            try:
                assert pf.blob_sha is not None
                key = build_sha_cache_key(
                    repo_id,
                    pf.blob_sha,
                    config_hash,
                    file_path=pf.file_path,
                    patch_fingerprint=compute_patch_fingerprint(pf),
                    context_mode=context_mode,
                    review_profile_hash=clean_profile,
                )
            except ValueError:
                continue
            lookup_targets.append((idx, pf, key))

        if not lookup_targets:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
            return SHACacheLookupResult(hits={}, misses=tuple(files), elapsed_ms=elapsed_ms)

        try:
            raw_values = await self._redis.mget([key for _, _, key in lookup_targets])
        except (redis.exceptions.RedisError, TimeoutError, OSError) as exc:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
            logger.warning(
                "sha_cache_read_degraded",
                repo_id=repo_id,
                error_type=type(exc).__name__,
                elapsed_ms=elapsed_ms,
            )
            return SHACacheLookupResult(
                hits={},
                misses=tuple(files),
                elapsed_ms=elapsed_ms,
                degraded=True,
            )

        hits_by_idx: dict[int, CachedFileReview] = {}
        for (idx, pf, _), raw_val in zip(lookup_targets, raw_values, strict=True):
            if raw_val is None:
                continue
            raw_text = (
                raw_val.decode("utf-8", errors="replace")
                if isinstance(raw_val, bytes)
                else str(raw_val)
            )
            try:
                entry = CachedFileReview.model_validate_json(raw_text)
            except (ValidationError, ValueError) as exc:
                logger.warning(
                    "sha_cache_corrupt_entry_ignored",
                    repo_id=repo_id,
                    file_path=pf.file_path,
                    error_type=type(exc).__name__,
                )
                continue

            expected_sha = (pf.blob_sha or "").strip().lower()
            entry_profile = _normalize_profile_hash(entry.review_profile_hash)
            if (
                entry.blob_sha.strip().lower() != expected_sha
                or entry.config_hash.lower() != config_hash.strip().lower()
                or entry.context_mode != context_mode
                or entry_profile != clean_profile
            ):
                continue
            if entry.patch_fingerprint is not None and (
                entry.patch_fingerprint != compute_patch_fingerprint(pf)
            ):
                continue

            norm_path = normalize_diff_path(pf.file_path).rstrip("/") or pf.file_path
            revalidated_findings = _revalidate_cached_findings(pf, entry.findings)
            if entry.file_path != norm_path or revalidated_findings != entry.findings:
                entry = entry.model_copy(
                    update={"file_path": norm_path, "findings": revalidated_findings}
                )
            hits_by_idx[idx] = entry

        hits: dict[str, CachedFileReview] = {}
        misses: list[ParsedFileDiff] = []
        for idx, pf in enumerate(files):
            hit = hits_by_idx.get(idx)
            if hit is not None:
                norm_path = normalize_diff_path(pf.file_path).rstrip("/") or pf.file_path
                hits[norm_path] = hit
            else:
                misses.append(pf)

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        logger.info(
            "sha_cache_lookup",
            repo_id=repo_id,
            hit_count=len(hits),
            miss_count=len(misses),
            elapsed_ms=elapsed_ms,
        )
        return SHACacheLookupResult(
            hits=hits,
            misses=tuple(misses),
            elapsed_ms=elapsed_ms,
        )

    async def set_many(
        self,
        *,
        repo_id: str,
        config_hash: str,
        entries: Sequence[CachedFileReview],
        context_mode: SHACacheContextMode | None = None,
        review_profile_hash: str | None = None,
    ) -> int:
        """Persist file-level review caches via a single Redis pipeline SETEX batch."""
        if not entries:
            return 0

        clean_profile = _normalize_profile_hash(review_profile_hash)
        pairs: list[tuple[str, str]] = []
        for entry in entries:
            if not is_full_blob_sha(entry.blob_sha):
                continue
            effective_mode = context_mode if context_mode is not None else entry.context_mode
            effective_profile = (
                clean_profile
                if clean_profile is not None
                else _normalize_profile_hash(entry.review_profile_hash)
            )
            updates: dict[str, Any] = {}
            if entry.context_mode != effective_mode:
                updates["context_mode"] = effective_mode
            if entry.review_profile_hash != effective_profile:
                updates["review_profile_hash"] = effective_profile
            stored_entry = entry.model_copy(update=updates) if updates else entry
            try:
                key = build_sha_cache_key(
                    repo_id,
                    stored_entry.blob_sha,
                    config_hash,
                    file_path=stored_entry.file_path,
                    patch_fingerprint=stored_entry.patch_fingerprint,
                    context_mode=effective_mode,
                    review_profile_hash=effective_profile,
                )
            except ValueError:
                continue
            pairs.append((key, stored_entry.model_dump_json()))

        if not pairs:
            return 0

        try:
            async with self._redis.pipeline(transaction=False) as pipe:
                for key, payload_json in pairs:
                    pipe.set(key, payload_json, ex=self._ttl_seconds)
                await pipe.execute()
            return len(pairs)
        except (redis.exceptions.RedisError, TimeoutError, OSError) as exc:
            logger.warning(
                "sha_cache_write_degraded",
                repo_id=repo_id,
                entry_count=len(pairs),
                error_type=type(exc).__name__,
            )
            return 0


def build_reduced_parsed_diff(
    parsed_diff: ParsedPullRequestDiff,
    uncached_files: Sequence[ParsedFileDiff],
) -> ParsedPullRequestDiff:
    """Build a reduced ParsedPullRequestDiff containing only uncached files for LLM review."""
    total_kept_annotated = sum(
        estimate_tokens(pf.annotated_diff) for pf in parsed_diff.files if pf.annotated_diff
    )
    uncached_annotated = sum(
        estimate_tokens(pf.annotated_diff) for pf in uncached_files if pf.annotated_diff
    )
    kept_tokens = (
        round(
            parsed_diff.metrics.kept_estimated_tokens * (uncached_annotated / total_kept_annotated)
        )
        if total_kept_annotated > 0
        else 0
    )
    annotated_diff = "\n\n".join(pf.annotated_diff for pf in uncached_files if pf.annotated_diff)
    raw_tokens = parsed_diff.metrics.raw_estimated_tokens
    saved_tokens = max(0, raw_tokens - kept_tokens)
    tokens_saved_pct = round((saved_tokens / raw_tokens) * 100.0, 2) if raw_tokens > 0 else 0.0
    reduced_metrics = FilterMetrics(
        total_files=parsed_diff.metrics.total_files,
        kept_files=len(uncached_files),
        skipped_files=max(0, parsed_diff.metrics.total_files - len(uncached_files)),
        skipped_by_reason=dict(parsed_diff.metrics.skipped_by_reason),
        raw_lines=parsed_diff.metrics.raw_lines,
        kept_lines=parsed_diff.metrics.kept_lines,
        skipped_lines=parsed_diff.metrics.skipped_lines,
        raw_bytes=parsed_diff.metrics.raw_bytes,
        kept_bytes=parsed_diff.metrics.kept_bytes,
        skipped_bytes=parsed_diff.metrics.skipped_bytes,
        raw_estimated_tokens=raw_tokens,
        kept_estimated_tokens=kept_tokens,
        saved_estimated_tokens=saved_tokens,
        tokens_saved_pct=tokens_saved_pct,
    )
    return ParsedPullRequestDiff(
        files=tuple(uncached_files),
        skipped_files=parsed_diff.skipped_files,
        metrics=reduced_metrics,
        annotated_diff=annotated_diff,
    )


def compute_combined_tokens_saved_pct(
    parsed_diff: ParsedPullRequestDiff,
    *,
    cached_files: Sequence[ParsedFileDiff] = (),
    packed_metrics: TokenBudgetMetrics | None = None,
    uncached_source_tokens: int = 0,
    uncached_aux_tokens: int = 0,
) -> float:
    """Compute combined token reduction across noise filter, SHA cache, and AST/RAG slicing."""
    total_kept_annotated = sum(
        estimate_tokens(pf.annotated_diff) for pf in parsed_diff.files if pf.annotated_diff
    )
    cached_annotated = sum(
        estimate_tokens(pf.annotated_diff) for pf in cached_files if pf.annotated_diff
    )
    uncached_annotated = max(0, total_kept_annotated - cached_annotated)
    raw_tokens = parsed_diff.metrics.raw_estimated_tokens
    if raw_tokens <= 0 and (packed_metrics is None or packed_metrics.baseline_tokens <= 0):
        if uncached_source_tokens <= 0 and uncached_annotated <= 0:
            return 0.0
    cached_raw_share = (
        parsed_diff.metrics.kept_estimated_tokens * (cached_annotated / total_kept_annotated)
        if total_kept_annotated > 0
        else 0.0
    )
    noise_tokens = float(parsed_diff.metrics.saved_estimated_tokens)

    if packed_metrics is not None:
        uncached_diff_tokens = max(0, packed_metrics.diff_tokens)
        packed_file_baseline = max(
            0, packed_metrics.baseline_tokens - packed_metrics.skipped_noise_tokens
        )
        uncached_baseline = float(
            max(uncached_diff_tokens, packed_file_baseline, uncached_source_tokens)
        )
        total_baseline = noise_tokens + cached_raw_share + uncached_baseline
        if total_baseline <= 0:
            return 0.0
        codesight_uncached = float(max(0, packed_metrics.codesight_tokens))
        total_saved = max(0.0, min(total_baseline, total_baseline - codesight_uncached))
        return round((total_saved / total_baseline) * 100.0, 2)

    if uncached_source_tokens > 0 or (uncached_annotated > 0 and uncached_aux_tokens > 0):
        uncached_diff_f = float(uncached_annotated)
        uncached_baseline_f = max(uncached_diff_f, float(max(0, uncached_source_tokens)))
        total_baseline = noise_tokens + cached_raw_share + uncached_baseline_f
        if total_baseline <= 0:
            return 0.0
        codesight_uncached = (
            uncached_diff_f + float(max(0, uncached_aux_tokens))
            if uncached_diff_f > 0 or uncached_aux_tokens > 0
            else 0.0
        )
        total_saved = max(0.0, min(total_baseline, total_baseline - codesight_uncached))
        return round((total_saved / total_baseline) * 100.0, 2)

    if raw_tokens <= 0:
        return 0.0
    total_saved = min(
        float(raw_tokens),
        noise_tokens + cached_raw_share,
    )
    return round((total_saved / raw_tokens) * 100.0, 2)
