"""Shared internal HTTP helpers for GitHub VCS clients and CLI commands."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol
from urllib.parse import urljoin, urlsplit

import httpx

from codesight import __version__
from codesight.core.errors import (
    RateLimitTaskError,
    RetryableTaskError,
    is_rate_limited_403,
    parse_retry_after_header,
)
from codesight.core.errors import (
    validate_positive_int as validate_positive_int,
)
from codesight.diff.models import PatchFileEntry

GITHUB_API_VERSION: Final[str] = "2022-11-28"
GITHUB_ACCEPT_HEADER: Final[str] = "application/vnd.github+json"
REDIRECT_STATUSES: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})
METHOD_PRESERVING_REDIRECT_STATUSES: Final[frozenset[int]] = frozenset({307, 308})
DEFAULT_HTTP_LIMITS: Final[httpx.Limits] = httpx.Limits(
    max_connections=32,
    max_keepalive_connections=20,
)
_FULL_BLOB_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")


def is_full_blob_sha(raw: str | None) -> bool:
    """Return True if `raw` is a full 40-hex SHA-1 or 64-hex SHA-256 Git blob SHA."""
    if not isinstance(raw, str):
        return False
    return _FULL_BLOB_SHA_RE.fullmatch(raw.strip()) is not None


def is_github_too_large_response(status_code: int, body_bytes: bytes | None) -> bool:
    """Return True when GitHub Contents/Blobs API signals a >1 MiB 'too_large' error."""
    if status_code not in {403, 422} or not body_bytes:
        return False
    try:
        payload = json.loads(body_bytes)
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    errors = payload.get("errors")
    if isinstance(errors, list):
        for item in errors:
            if (
                isinstance(item, dict)
                and str(item.get("code") or "").strip().lower() == "too_large"
            ):
                return True
    message = payload.get("message")
    if isinstance(message, str):
        lower_msg = message.lower()
        if "too large" in lower_msg or "blobs up to 1 mb" in lower_msg:
            return True
    return False


def build_http2_client(*, timeout: float = 15.0) -> httpx.AsyncClient:
    """Create an async HTTP/2 client using the unified CodeSight connection pool limits."""
    return httpx.AsyncClient(
        http2=True,
        timeout=timeout,
        follow_redirects=False,
        limits=DEFAULT_HTTP_LIMITS,
    )


class _StatusLogger(Protocol):
    def warning(self, event: str, **kw: Any) -> Any: ...
    def error(self, event: str, **kw: Any) -> Any: ...


def public_github_headers() -> dict[str, str]:
    """Return unauthenticated GitHub REST API headers with pinned API version and User-Agent."""
    return {
        "Accept": GITHUB_ACCEPT_HEADER,
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
        "User-Agent": f"codesight-ai/{__version__}",
    }


def raise_for_github_status(
    status_code: int,
    headers: httpx.Headers,
    *,
    slug: str,
    context: str,
    auth_error_factory: Callable[[str, int | None], Exception],
    http_error_factory: Callable[[str, int | None], Exception],
    log_prefix: str,
    logger_obj: _StatusLogger,
    http_error_action: str = "request",
) -> None:
    """Map non-200 GitHub REST status codes to rate-limit, auth, retryable, or HTTP errors."""
    if status_code == 200:
        return
    if status_code == 429 or (status_code == 403 and is_rate_limited_403(headers)):
        delay = parse_retry_after_header(headers)
        logger_obj.warning(
            f"{log_prefix}_rate_limited",
            repo=slug,
            status_code=status_code,
            retry_after_seconds=delay,
        )
        raise RateLimitTaskError(
            f"GitHub rate limit ({status_code}) while fetching {context}.",
            retry_after_seconds=delay,
        )
    if status_code in {401, 403}:
        logger_obj.error(f"{log_prefix}_auth_error", repo=slug, status_code=status_code)
        raise auth_error_factory(
            f"GitHub API returned HTTP {status_code} while fetching {context}.",
            status_code,
        )
    if 500 <= status_code < 600:
        logger_obj.warning(f"{log_prefix}_server_error", repo=slug, status_code=status_code)
        raise RetryableTaskError(
            f"GitHub API returned HTTP {status_code} while fetching {context}."
        )
    logger_obj.error(f"{log_prefix}_http_error", repo=slug, status_code=status_code)
    raise http_error_factory(
        f"GitHub API rejected {http_error_action} for {context} with HTTP {status_code}.",
        status_code,
    )


def origin_tuple(url: str) -> tuple[str, str, int | None]:
    """Return normalized (scheme, host, port) tuple for same-origin redirect verification."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    return scheme, host, port


def resolve_same_origin_redirect(
    current_url: str,
    resp: httpx.Response,
    expected_origin: tuple[str, str, int | None],
    *,
    error_factory: Callable[[str, int], Exception],
) -> str:
    """Resolve a redirect Location header and block any cross-origin target."""
    location = resp.headers.get("location")
    if not isinstance(location, str) or not location:
        raise error_factory(
            "GitHub API returned redirect without Location header.",
            resp.status_code,
        )
    next_url = urljoin(current_url, location)
    if origin_tuple(next_url) != expected_origin:
        raise error_factory(
            "Blocked cross-origin redirect while contacting GitHub API.",
            resp.status_code,
        )
    return next_url


async def get_same_origin(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    api_base: str,
    error_factory: Callable[[str, int | None], Exception],
    max_redirects: int = 3,
) -> httpx.Response:
    """Perform an async GET following only same-origin redirects up to `max_redirects`."""
    expected_origin = origin_tuple(api_base)
    current_url = url
    for _ in range(max_redirects + 1):
        resp = await client.get(current_url, headers=headers, follow_redirects=False)
        if resp.status_code not in REDIRECT_STATUSES:
            return resp
        current_url = resolve_same_origin_redirect(
            current_url,
            resp,
            expected_origin,
            error_factory=error_factory,
        )
    raise error_factory("Exceeded maximum same-origin redirects contacting GitHub API.", None)


@dataclass(frozen=True, slots=True)
class BoundedStreamResult:
    """Decoded in-memory result of a same-origin bounded HTTP GET stream."""

    status_code: int
    headers: httpx.Headers
    body_bytes: bytes | None
    exceeded_limit: bool = False
    declared_bytes: int | None = None
    received_bytes: int | None = None


async def stream_same_origin_bounded(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    api_base: str,
    max_bytes: int,
    error_factory: Callable[[str, int | None], Exception],
    max_redirects: int = 3,
    early_return_statuses: frozenset[int] = frozenset(),
) -> BoundedStreamResult:
    """Stream a GET response in RAM with same-origin redirect checks and hard byte ceiling.

    Always consumes already-decompressed bytes directly from `resp.aiter_bytes()` /
    `resp.aread()` without reconstructing `httpx.Response` with `Content-Encoding` headers,
    eliminating double-gunzip `httpx.DecodingError` crashes on gzipped responses.
    """
    expected_origin = origin_tuple(api_base)
    current_url = url
    for _ in range(max_redirects + 1):
        async with client.stream(
            "GET",
            current_url,
            headers=headers,
            follow_redirects=False,
        ) as resp:
            if resp.status_code in REDIRECT_STATUSES:
                current_url = resolve_same_origin_redirect(
                    current_url,
                    resp,
                    expected_origin,
                    error_factory=error_factory,
                )
                continue

            if resp.status_code in early_return_statuses:
                return BoundedStreamResult(
                    status_code=resp.status_code,
                    headers=resp.headers,
                    body_bytes=None,
                )

            if resp.status_code != 200:
                err_body = await resp.aread()
                return BoundedStreamResult(
                    status_code=resp.status_code,
                    headers=resp.headers,
                    body_bytes=err_body,
                )

            raw_len = resp.headers.get("content-length")
            if raw_len is not None:
                try:
                    declared_len = int(raw_len.strip())
                except ValueError:
                    declared_len = -1
                if declared_len > max_bytes:
                    return BoundedStreamResult(
                        status_code=200,
                        headers=resp.headers,
                        body_bytes=None,
                        exceeded_limit=True,
                        declared_bytes=declared_len,
                    )

            chunks: list[bytes] = []
            total_bytes = 0
            async for chunk in resp.aiter_bytes():
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    return BoundedStreamResult(
                        status_code=200,
                        headers=resp.headers,
                        body_bytes=None,
                        exceeded_limit=True,
                        received_bytes=total_bytes,
                    )
                chunks.append(chunk)

            return BoundedStreamResult(
                status_code=200,
                headers=resp.headers,
                body_bytes=b"".join(chunks),
                received_bytes=total_bytes,
            )

    raise error_factory("Exceeded maximum same-origin redirects contacting GitHub API.", None)


def parse_github_files_page(items: Sequence[Any]) -> list[PatchFileEntry]:
    """Parse one page of GitHub `GET /pulls/{number}/files` JSON items into PatchFileEntry list."""
    entries: list[PatchFileEntry] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        filename = item.get("filename")
        if not isinstance(filename, str) or not filename:
            continue
        raw_patch = item.get("patch")
        patch_str = raw_patch if isinstance(raw_patch, str) else None
        raw_prev = item.get("previous_filename")
        prev_str = raw_prev if isinstance(raw_prev, str) else None
        raw_sha = item.get("sha")
        blob_sha = raw_sha.strip() if isinstance(raw_sha, str) and raw_sha.strip() else None
        raw_changes = item.get("changes")
        changes = (
            raw_changes
            if (
                isinstance(raw_changes, int)
                and not isinstance(raw_changes, bool)
                and raw_changes >= 0
            )
            else None
        )
        entries.append(
            PatchFileEntry(
                filename=filename,
                status=str(item.get("status") or "modified"),
                previous_filename=prev_str,
                patch=patch_str,
                blob_sha=blob_sha,
                changes=changes,
            )
        )
    return entries
