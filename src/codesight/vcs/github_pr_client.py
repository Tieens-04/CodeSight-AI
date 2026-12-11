"""Async HTTP/2 GitHub Pull Request diff client with RAM-only bounds and retry mapping."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final, Literal, Self

import httpx
import structlog

from codesight.core.errors import RateLimitTaskError, RetryableTaskError
from codesight.diff.file_filter import FileFilter, normalize_diff_path
from codesight.diff.models import ParsedPullRequestDiff, PatchFileEntry
from codesight.diff.smart_diff_parser import SmartDiffParser
from codesight.vcs._http import (
    REDIRECT_STATUSES,
    build_http2_client,
    origin_tuple,
    parse_github_files_page,
    public_github_headers,
    raise_for_github_status,
    resolve_same_origin_redirect,
    stream_same_origin_bounded,
    validate_positive_int,
)
from codesight.vcs.github_auth import (
    GitHubAuthError,
    GitHubAuthProvider,
    refresh_auth_headers_on_401,
    validate_repo_full_name,
)
from codesight.vcs.github_publisher import GitHubPublishError

if TYPE_CHECKING:
    from codesight.config_reader.repo_config import RepoConfig

GITHUB_DIFF_ACCEPT_HEADER: Final[str] = "application/vnd.github.diff"
MAX_DIFF_BYTES: Final[int] = 20 * 1024 * 1024
MAX_FILE_PAGES: Final[int] = 30
PAGINATION_BATCH_SIZE: Final[int] = 4
_LINK_LAST_PAGE_RE: Final[re.Pattern[str]] = re.compile(r'<[^>]*[?&]page=(\d+)[^>]*>;\s*rel="last"')

logger = structlog.get_logger("codesight.vcs.pr_client")


@dataclass(frozen=True, slots=True)
class FetchedPullRequestDiff:
    """In-memory filtered PR diff bundle paired with the upstream fetch strategy used."""

    parsed_diff: ParsedPullRequestDiff
    diff_source: Literal["diff", "files_api"]


@dataclass(frozen=True, slots=True)
class RawPullRequestDiffPayload:
    """Unfiltered PR diff or patch entries fetched in RAM prior to RepoConfig FileFilter."""

    repo_full_name: str
    pull_number: int
    diff_source: Literal["diff", "files_api"]
    raw_diff_text: str | None = None
    patch_entries: tuple[PatchFileEntry, ...] = ()


def _make_publish_error(message: str, status_code: int | None) -> GitHubPublishError:
    return GitHubPublishError(message, status_code=status_code)


def _make_auth_error(message: str, status_code: int | None) -> GitHubAuthError:
    return GitHubAuthError(message, status_code=status_code)


class GitHubPullRequestClient:
    """Fetches PR unified diffs (with paginated /files fallback) in RAM over HTTP/2."""

    def __init__(
        self,
        auth_provider: GitHubAuthProvider | None,
        *,
        http_client: httpx.AsyncClient | None = None,
        base_url: str = "https://api.github.com",
        timeout_seconds: float = 15.0,
        max_diff_bytes: int = MAX_DIFF_BYTES,
        allow_public_fallback: bool = False,
    ) -> None:
        self._auth = auth_provider
        self._client = http_client
        self._owns_client = http_client is None
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._max_diff_bytes = max_diff_bytes
        self._allow_public_fallback = allow_public_fallback

    async def _resolve_headers(
        self,
        *,
        slug: str,
        installation_id: int | None = None,
    ) -> tuple[dict[str, str], bool]:
        if self._auth is None:
            if self._allow_public_fallback:
                return public_github_headers(), True
            raise GitHubAuthError("GitHub authentication provider is required.")
        try:
            headers = await self._auth.get_auth_headers(
                installation_id=installation_id,
                repo_full_name=slug,
            )
            return headers, False
        except GitHubAuthError:
            if self._allow_public_fallback:
                return public_github_headers(), True
            raise

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is not None and not self._owns_client and self._client.is_closed:
            raise RuntimeError("Injected HTTP client has been closed externally.")
        if self._client is None or (self._owns_client and self._client.is_closed):
            self._client = build_http2_client(timeout=self._timeout_seconds)
        return self._client

    async def __aenter__(self) -> Self:
        self._ensure_client()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the internally managed HTTP/2 client pool without closing injected clients."""
        if self._owns_client and self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    async def _get_same_origin(
        self,
        url: str,
        *,
        slug: str,
        headers: dict[str, str],
        max_redirects: int = 3,
    ) -> httpx.Response:
        client = self._ensure_client()
        expected_origin = origin_tuple(self._base_url)
        current_url = url
        for _ in range(max_redirects + 1):
            try:
                resp = await client.get(current_url, headers=headers, follow_redirects=False)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                logger.warning(
                    "github_pr_client_transport_error",
                    repo=slug,
                    error_type=type(exc).__name__,
                )
                raise RetryableTaskError(
                    f"Transient network failure calling GitHub GET {url}."
                ) from exc

            if resp.status_code not in REDIRECT_STATUSES:
                return resp
            current_url = resolve_same_origin_redirect(
                current_url,
                resp,
                expected_origin,
                error_factory=_make_publish_error,
            )
        raise GitHubPublishError("Exceeded maximum same-origin redirects contacting GitHub API.")

    async def _fetch_bounded_raw_diff(
        self,
        url: str,
        *,
        slug: str,
        pull_number: int,
        headers: dict[str, str],
        installation_id: int | None = None,
        max_redirects: int = 3,
    ) -> str | None:
        client = self._ensure_client()
        active_headers = headers
        diff_accept = headers.get("Accept", GITHUB_DIFF_ACCEPT_HEADER)
        for attempt in range(2):
            try:
                stream_res = await stream_same_origin_bounded(
                    client,
                    url,
                    headers=active_headers,
                    api_base=self._base_url,
                    max_bytes=self._max_diff_bytes,
                    error_factory=_make_publish_error,
                    max_redirects=max_redirects,
                    early_return_statuses=frozenset({406, 422}),
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                logger.warning(
                    "github_pr_client_transport_error",
                    repo=slug,
                    error_type=type(exc).__name__,
                )
                raise RetryableTaskError(
                    f"Transient network failure streaming diff for {slug}#{pull_number}."
                ) from exc

            if stream_res.status_code in {406, 422}:
                logger.info(
                    "github_pr_diff_fallback_to_files_api",
                    repo=slug,
                    pr_number=pull_number,
                    status_code=stream_res.status_code,
                )
                return None

            if (
                stream_res.status_code == 401
                and self._auth is not None
                and "Authorization" in active_headers
            ):
                refreshed_headers = await refresh_auth_headers_on_401(
                    self._auth,
                    installation_id=installation_id,
                    repo_full_name=slug,
                    failed_headers=active_headers,
                    allow_refresh=(attempt == 0),
                )
                if attempt == 0 and refreshed_headers is not None:
                    active_headers = {**refreshed_headers, "Accept": diff_accept}
                    continue
            break

        if stream_res.status_code != 200:
            raise_for_github_status(
                stream_res.status_code,
                stream_res.headers,
                slug=slug,
                context=f"PR {slug}#{pull_number} diff",
                auth_error_factory=_make_auth_error,
                http_error_factory=_make_publish_error,
                log_prefix="github_pr_client",
                logger_obj=logger,
                http_error_action="fetch",
            )

        if stream_res.exceeded_limit or stream_res.body_bytes is None:
            logger.warning(
                "github_pr_diff_exceeded_max_bytes",
                repo=slug,
                pr_number=pull_number,
                declared_bytes=stream_res.declared_bytes,
                received_bytes=stream_res.received_bytes,
                max_bytes=self._max_diff_bytes,
            )
            return None

        return stream_res.body_bytes.decode("utf-8", errors="replace")

    async def _fetch_files_page_items(
        self,
        *,
        slug: str,
        pull_number: int,
        page: int,
        headers: dict[str, str],
        installation_id: int | None = None,
        header_slot: list[dict[str, str]] | None = None,
        refresh_lock: asyncio.Lock | None = None,
    ) -> tuple[list[object], int | None, dict[str, str]]:
        url = f"{self._base_url}/repos/{slug}/pulls/{pull_number}/files?per_page=100&page={page}"
        active_headers = header_slot[0] if header_slot is not None else headers
        for attempt in range(2):
            resp = await self._get_same_origin(url, slug=slug, headers=active_headers)
            if (
                resp.status_code == 401
                and self._auth is not None
                and "Authorization" in active_headers
            ):
                failed_auth = active_headers.get("Authorization")
                refreshed_headers: dict[str, str] | None = None
                if refresh_lock is not None and header_slot is not None:
                    async with refresh_lock:
                        latest_headers = header_slot[0]
                        if (
                            latest_headers.get("Authorization") != failed_auth
                            and "Authorization" in latest_headers
                        ):
                            refreshed_headers = latest_headers
                        else:
                            refreshed_headers = await refresh_auth_headers_on_401(
                                self._auth,
                                installation_id=installation_id,
                                repo_full_name=slug,
                                failed_headers=active_headers,
                                allow_refresh=(attempt == 0),
                            )
                            if refreshed_headers is not None:
                                header_slot[0] = refreshed_headers
                else:
                    refreshed_headers = await refresh_auth_headers_on_401(
                        self._auth,
                        installation_id=installation_id,
                        repo_full_name=slug,
                        failed_headers=active_headers,
                        allow_refresh=(attempt == 0),
                    )
                    if refreshed_headers is not None and header_slot is not None:
                        header_slot[0] = refreshed_headers
                if attempt == 0 and refreshed_headers is not None:
                    active_headers = refreshed_headers
                    continue
            break
        raise_for_github_status(
            resp.status_code,
            resp.headers,
            slug=slug,
            context=f"PR {slug}#{pull_number} files",
            auth_error_factory=_make_auth_error,
            http_error_factory=_make_publish_error,
            log_prefix="github_pr_client",
            logger_obj=logger,
            http_error_action="fetch",
        )
        try:
            items = resp.json()
        except ValueError as exc:
            raise GitHubPublishError(
                "GitHub PR files endpoint returned invalid JSON.",
                status_code=resp.status_code,
            ) from exc

        if not isinstance(items, list):
            raise GitHubPublishError(
                "GitHub PR files endpoint returned non-list payload.",
                status_code=resp.status_code,
            )

        last_page: int | None = None
        link_header = resp.headers.get("link")
        if isinstance(link_header, str):
            match = _LINK_LAST_PAGE_RE.search(link_header)
            if match:
                parsed_last = int(match.group(1))
                if parsed_last >= 1:
                    last_page = min(parsed_last, MAX_FILE_PAGES)
        return items, last_page, active_headers

    async def _fetch_paginated_files(
        self,
        *,
        slug: str,
        pull_number: int,
        headers: dict[str, str],
        installation_id: int | None = None,
    ) -> list[PatchFileEntry]:
        entries: list[PatchFileEntry] = []
        header_slot: list[dict[str, str]] = [headers]
        refresh_lock = asyncio.Lock()
        first_items, known_last_page, active_headers = await self._fetch_files_page_items(
            slug=slug,
            pull_number=pull_number,
            page=1,
            headers=header_slot[0],
            installation_id=installation_id,
            header_slot=header_slot,
            refresh_lock=refresh_lock,
        )
        entries.extend(parse_github_files_page(first_items))
        if len(first_items) < 100 or known_last_page == 1:
            return entries

        if known_last_page is not None and known_last_page >= 2:
            # GitHub Link rel="last" gives exact upper bound so we can fetch batches of 4 safely.
            for batch_start in range(2, known_last_page + 1, PAGINATION_BATCH_SIZE):
                pages = list(
                    range(
                        batch_start,
                        min(known_last_page + 1, batch_start + PAGINATION_BATCH_SIZE),
                    )
                )
                page_tasks = [
                    asyncio.create_task(
                        self._fetch_files_page_items(
                            slug=slug,
                            pull_number=pull_number,
                            page=page_num,
                            headers=header_slot[0],
                            installation_id=installation_id,
                            header_slot=header_slot,
                            refresh_lock=refresh_lock,
                        )
                    )
                    for page_num in pages
                ]
                try:
                    page_results = await asyncio.gather(*page_tasks)
                except BaseException:
                    for task in page_tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*page_tasks, return_exceptions=True)
                    raise
                done = False
                for items, _, returned_headers in page_results:
                    if returned_headers is not active_headers:
                        active_headers = returned_headers
                    entries.extend(parse_github_files_page(items))
                    if len(items) < 100:
                        done = True
                        break
                if done:
                    break
        else:
            for page in range(2, MAX_FILE_PAGES + 1):
                items, _, active_headers = await self._fetch_files_page_items(
                    slug=slug,
                    pull_number=pull_number,
                    page=page,
                    headers=header_slot[0],
                    installation_id=installation_id,
                    header_slot=header_slot,
                    refresh_lock=refresh_lock,
                )
                entries.extend(parse_github_files_page(items))
                if len(items) < 100:
                    break

        if len(entries) >= MAX_FILE_PAGES * 100:
            logger.warning(
                "github_pr_files_pagination_cap_reached",
                repo=slug,
                pr_number=pull_number,
                max_pages=MAX_FILE_PAGES,
                fetched_files=len(entries),
            )

        return entries

    async def fetch_raw_pull_request_diff(
        self,
        repo_full_name: str,
        pull_number: int,
        *,
        installation_id: int | None = None,
    ) -> RawPullRequestDiffPayload:
        """Fetch PR unified diff (or paginated /files entries) in RAM prior to filtering."""
        slug = validate_repo_full_name(repo_full_name)
        valid_pr = validate_positive_int(pull_number, name="pull_number")
        json_headers, used_public = await self._resolve_headers(
            slug=slug,
            installation_id=installation_id,
        )

        async def _fetch_raw(
            active_headers: dict[str, str], active_installation_id: int | None
        ) -> RawPullRequestDiffPayload:
            diff_headers = {**active_headers, "Accept": GITHUB_DIFF_ACCEPT_HEADER}
            pr_url = f"{self._base_url}/repos/{slug}/pulls/{valid_pr}"
            raw_diff_text = await self._fetch_bounded_raw_diff(
                pr_url,
                slug=slug,
                pull_number=valid_pr,
                headers=diff_headers,
                installation_id=active_installation_id,
            )
            if raw_diff_text is None:
                entries = await self._fetch_paginated_files(
                    slug=slug,
                    pull_number=valid_pr,
                    headers=active_headers,
                    installation_id=active_installation_id,
                )
                return RawPullRequestDiffPayload(
                    repo_full_name=slug,
                    pull_number=valid_pr,
                    diff_source="files_api",
                    patch_entries=tuple(entries),
                )
            return RawPullRequestDiffPayload(
                repo_full_name=slug,
                pull_number=valid_pr,
                diff_source="diff",
                raw_diff_text=raw_diff_text,
            )

        try:
            return await _fetch_raw(json_headers, installation_id)
        except GitHubAuthError:
            if not self._allow_public_fallback or used_public:
                raise
            return await _fetch_raw(public_github_headers(), None)

    @staticmethod
    def parse_raw_pull_request_diff(
        raw_payload: RawPullRequestDiffPayload,
        *,
        repo_config: RepoConfig | None = None,
    ) -> FetchedPullRequestDiff:
        """Apply RepoConfig FileFilter and SmartDiffParser to an in-memory raw diff payload."""
        file_filter = (
            FileFilter.from_repo_config(repo_config) if repo_config is not None else FileFilter()
        )
        parser = SmartDiffParser(file_filter=file_filter)
        if raw_payload.diff_source == "files_api":
            parsed_diff = parser.parse_patch_entries(raw_payload.patch_entries)
        else:
            parsed_diff = parser.parse_diff(raw_payload.raw_diff_text or "")

        metrics = parsed_diff.metrics
        logger.info(
            "github_pr_diff_fetched",
            repo=raw_payload.repo_full_name,
            pr_number=raw_payload.pull_number,
            diff_source=raw_payload.diff_source,
            total_files=metrics.total_files,
            kept_files=metrics.kept_files,
            skipped_files=metrics.skipped_files,
            tokens_saved_pct=metrics.tokens_saved_pct,
        )
        return FetchedPullRequestDiff(parsed_diff=parsed_diff, diff_source=raw_payload.diff_source)

    async def fetch_pull_request_diff(
        self,
        repo_full_name: str,
        pull_number: int,
        *,
        repo_config: RepoConfig | None = None,
        installation_id: int | None = None,
    ) -> FetchedPullRequestDiff:
        """Fetch PR unified diff in RAM, falling back to /pulls/{pr}/files when needed."""
        raw_payload = await self.fetch_raw_pull_request_diff(
            repo_full_name,
            pull_number,
            installation_id=installation_id,
        )
        return self.parse_raw_pull_request_diff(raw_payload, repo_config=repo_config)

    async def fetch_pr_file_blob_shas(
        self,
        repo_full_name: str,
        pull_number: int,
        *,
        installation_id: int | None = None,
    ) -> dict[str, str]:
        """Fetch full 40-hex Git blob SHAs per normalized file path via `/pulls/{pr}/files`."""
        slug = validate_repo_full_name(repo_full_name)
        valid_pr = validate_positive_int(pull_number, name="pull_number")
        headers, used_public = await self._resolve_headers(
            slug=slug,
            installation_id=installation_id,
        )
        try:
            entries = await self._fetch_paginated_files(
                slug=slug,
                pull_number=valid_pr,
                headers=headers,
                installation_id=installation_id,
            )
        except GitHubAuthError:
            if not self._allow_public_fallback or used_public:
                raise
            entries = await self._fetch_paginated_files(
                slug=slug,
                pull_number=valid_pr,
                headers=public_github_headers(),
                installation_id=None,
            )
        sha_map: dict[str, str] = {}
        for entry in entries:
            if not entry.blob_sha:
                continue
            norm_path = normalize_diff_path(entry.filename).rstrip("/")
            if norm_path:
                sha_map[norm_path] = entry.blob_sha.strip().lower()
        return sha_map

    async def enrich_missing_blob_shas(
        self,
        repo_full_name: str,
        pull_number: int,
        parsed_diff: ParsedPullRequestDiff,
        *,
        installation_id: int | None = None,
    ) -> ParsedPullRequestDiff:
        """Enrich kept non-deleted files lacking full 40-hex blob_sha via `/pulls/{pr}/files`."""
        needs_enrichment = any(
            pf.change_type != "deleted" and len(pf.blob_sha or "") < 40 for pf in parsed_diff.files
        )
        if not needs_enrichment:
            return parsed_diff
        try:
            sha_map = await self.fetch_pr_file_blob_shas(
                repo_full_name,
                pull_number,
                installation_id=installation_id,
            )
        except RateLimitTaskError:
            raise
        except GitHubAuthError as exc:
            if not self._allow_public_fallback:
                raise
            logger.warning(
                "github_pr_blob_sha_enrichment_degraded",
                repo=repo_full_name,
                pr_number=pull_number,
                error_type=type(exc).__name__,
            )
            return parsed_diff
        except (RetryableTaskError, GitHubPublishError) as exc:
            logger.warning(
                "github_pr_blob_sha_enrichment_degraded",
                repo=repo_full_name,
                pr_number=pull_number,
                error_type=type(exc).__name__,
            )
            return parsed_diff
        return apply_blob_shas_to_parsed_diff(parsed_diff, sha_map)


def apply_blob_shas_to_parsed_diff(
    parsed_diff: ParsedPullRequestDiff,
    sha_map: Mapping[str, str],
) -> ParsedPullRequestDiff:
    """Return a copy of `parsed_diff` with missing/short `blob_sha` values filled from `sha_map`."""
    if not sha_map or not parsed_diff.files:
        return parsed_diff
    norm_shas = {
        normalize_diff_path(k).rstrip("/"): v.strip().lower()
        for k, v in sha_map.items()
        if isinstance(v, str) and v.strip()
    }
    updated_files = []
    changed = False
    for pf in parsed_diff.files:
        if pf.change_type != "deleted" and len(pf.blob_sha or "") < 40:
            norm_path = normalize_diff_path(pf.file_path).rstrip("/")
            resolved_sha = norm_shas.get(norm_path)
            if resolved_sha and resolved_sha != pf.blob_sha:
                updated_files.append(replace(pf, blob_sha=resolved_sha))
                changed = True
                continue
        updated_files.append(pf)
    if not changed:
        return parsed_diff
    return replace(parsed_diff, files=tuple(updated_files))
