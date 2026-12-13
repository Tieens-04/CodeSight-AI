"""GitHub webhook gateway route (<100ms ACK, HMAC-SHA256, Postgres idempotency)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Literal, Protocol, TypeGuard, cast

import redis.asyncio as redis_async
import structlog
from celery import Celery
from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import and_, func, or_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from codesight.core.config import Settings, get_settings
from codesight.core.errors import DatabaseUnavailableError
from codesight.db.models import Repository, WebhookEvent
from codesight.db.repositories import upsert_repository
from codesight.vcs.github_auth import GitHubAuthConfigError, validate_repo_full_name
from codesight.worker.celery_app import (
    PRMergedWebhookDispatchPayload as PRMergedWebhookDispatchPayload,
)
from codesight.worker.celery_app import celery_app
from codesight.worker.supersede_lock import (
    PR_SUPERSEDE_TTL_SECONDS,
    PR_SYNCHRONIZE_DEBOUNCE_SECONDS,
    AsyncSupersedeLock,
)

MAX_WEBHOOK_BODY_BYTES: Final[int] = 25 * 1024 * 1024  # 25 MiB ceiling for 512m container
ACTIONABLE_PR_ACTIONS: Final[frozenset[str]] = frozenset({"opened", "synchronize", "reopened"})
STALE_RECEIVED_SECONDS: Final[int] = 60
BROKER_PUBLISH_RETRY_DELAY_SECONDS: Final[float] = 0.05
REVOKE_TIMEOUT_SECONDS: Final[float] = 0.5
_ZERO_SHA: Final[str] = "0" * 40
_MAX_INT32: Final[int] = (1 << 31) - 1
_MAX_INT64: Final[int] = (1 << 63) - 1
_SIGNATURE_HEADER_RE: Final[re.Pattern[str]] = re.compile(r"^sha256=[0-9a-fA-F]{64}$")

logger = structlog.get_logger("codesight.api.webhooks")
router = APIRouter(prefix="/api/v1/webhooks", tags=["webhooks"])


class PRWebhookDispatchPayload(BaseModel):
    """Typed payload enqueued to Celery for actionable pull_request deliveries."""

    delivery_id: str
    repo_id: str
    github_repo_id: int | None
    repo_full_name: str
    default_branch: str
    installation_id: int | None
    pr_number: int
    head_sha: str
    base_sha: str | None = None
    before_sha: str | None = None
    updated_at_ms: int | None = None
    action: str


class PushWebhookDispatchPayload(BaseModel):
    """Typed payload enqueued to Celery for default-branch push deliveries."""

    delivery_id: str
    repo_id: str
    github_repo_id: int | None
    repo_full_name: str
    default_branch: str
    installation_id: int | None
    ref: str
    before_sha: str | None = None
    after_sha: str


class WebhookAckResponse(BaseModel):
    """Structured acknowledgment returned by POST /api/v1/webhooks/github."""

    status: Literal["queued", "superseded", "duplicate", "ignored", "pong"]
    delivery_id: str
    event: str
    task_id: str | None = None


class WebhookDispatcher(Protocol):
    """Protocol abstracting background dispatch for test injection."""

    async def dispatch_pull_request(self, payload: PRWebhookDispatchPayload) -> str | None:
        """Enqueue a pull_request review job and return its task ID, or None if stale."""
        ...

    async def dispatch_pull_request_merged(self, payload: PRMergedWebhookDispatchPayload) -> str:
        """Enqueue a merged-PR suggestion acceptance job and return its task ID."""
        ...

    async def dispatch_push(self, payload: PushWebhookDispatchPayload) -> str:
        """Enqueue a default-branch incremental sync job and return its task ID."""
        ...


class CeleryWebhookDispatcher:
    """Dispatches webhook jobs to Celery via asyncio.to_thread to keep ASGI non-blocking."""

    def __init__(
        self,
        app: Celery | None = None,
        *,
        redis_client: redis_async.Redis | None = None,
    ) -> None:
        self._app = app
        self._redis_client = redis_client
        self._lock = AsyncSupersedeLock(redis_client) if redis_client is not None else None

    async def _publish_task(
        self,
        target: Celery,
        task_name: str,
        payload_dict: dict[str, Any],
        *,
        countdown: int = 0,
    ) -> str:
        try:
            result = await asyncio.to_thread(
                target.send_task,
                task_name,
                args=(payload_dict,),
                countdown=countdown,
            )
        except Exception:
            await asyncio.sleep(BROKER_PUBLISH_RETRY_DELAY_SECONDS)
            result = await asyncio.to_thread(
                target.send_task,
                task_name,
                args=(payload_dict,),
                countdown=countdown,
            )
        return str(result.id)

    async def dispatch_pull_request(self, payload: PRWebhookDispatchPayload) -> str | None:
        target = self._app if self._app is not None else celery_app
        countdown = PR_SYNCHRONIZE_DEBOUNCE_SECONDS if payload.action == "synchronize" else 0
        lock = self._lock
        claim = (
            await lock.claim_active_sha(
                payload.repo_id,
                payload.pr_number,
                payload.head_sha,
                ttl_seconds=PR_SUPERSEDE_TTL_SECONDS,
                before_sha=payload.before_sha,
                event_ts_ms=payload.updated_at_ms,
            )
            if lock is not None
            else None
        )
        if claim is not None and claim.stale:
            logger.info(
                "webhook_pr_out_of_order_superseded",
                repo_id=payload.repo_id,
                pr_number=payload.pr_number,
                stale_head_sha=payload.head_sha,
                active_head_sha=claim.prev_sha,
            )
            return None

        try:
            task_id = await self._publish_task(
                target,
                "codesight.webhook.handle_pr_event",
                payload.model_dump(mode="json"),
                countdown=countdown,
            )
        except Exception:
            if lock is not None and claim is not None and claim.claimed:
                await lock.rollback_active_sha(
                    payload.repo_id,
                    payload.pr_number,
                    attempted_sha=payload.head_sha,
                    prev_sha=claim.prev_sha,
                    ttl_seconds=PR_SUPERSEDE_TTL_SECONDS,
                    added_ancestor=claim.added_ancestor,
                    removed_ancestor=claim.removed_ancestor,
                    prev_ts_ms=claim.prev_ts_ms,
                )
            raise

        async def _revoke_superseded(superseded_task_id: str) -> None:
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(
                        target.control.revoke,
                        superseded_task_id,
                        terminate=False,
                    ),
                    timeout=REVOKE_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                logger.warning(
                    "webhook_supersede_revoke_failed",
                    superseded_task_id=superseded_task_id,
                    error_type=type(exc).__name__,
                )

        if lock is not None:
            record_coro = lock.record_active_task(
                payload.repo_id,
                payload.pr_number,
                head_sha=payload.head_sha,
                task_id=task_id,
                ttl_seconds=PR_SUPERSEDE_TTL_SECONDS,
            )
            prev_task_id = claim.prev_task_id if claim is not None else None
            if prev_task_id and prev_task_id != task_id:
                await asyncio.gather(record_coro, _revoke_superseded(prev_task_id))
            else:
                await record_coro

        return task_id

    async def dispatch_pull_request_merged(self, payload: PRMergedWebhookDispatchPayload) -> str:
        target = self._app if self._app is not None else celery_app
        return await self._publish_task(
            target,
            "codesight.webhook.handle_pr_merged",
            payload.model_dump(mode="json"),
            countdown=0,
        )

    async def dispatch_push(self, payload: PushWebhookDispatchPayload) -> str:
        target = self._app if self._app is not None else celery_app
        return await self._publish_task(
            target,
            "codesight.webhook.handle_push_event",
            payload.model_dump(mode="json"),
        )


@dataclass(frozen=True)
class _IgnoredWebhook:
    ack_status: Literal["ignored", "pong"]
    action: str | None


@dataclass(frozen=True)
class _QueuedPRWebhook:
    action: str
    repo_full_name: str
    github_repo_id: int | None
    default_branch: str
    installation_id: int | None
    pr_number: int
    head_sha: str
    base_sha: str | None
    before_sha: str | None = None
    updated_at_ms: int | None = None


@dataclass(frozen=True)
class _QueuedPRMergedWebhook:
    action: str
    repo_full_name: str
    github_repo_id: int | None
    default_branch: str
    installation_id: int | None
    pr_number: int
    merge_commit_sha: str | None
    base_ref: str
    pr_head_sha: str | None = None


def _parse_iso_timestamp_ms(raw: Any) -> int | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = f"{cleaned[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    ts_ms = int(dt.timestamp() * 1000)
    return ts_ms if ts_ms > 0 else None


@dataclass(frozen=True)
class _QueuedPushWebhook:
    action: str | None
    repo_full_name: str
    github_repo_id: int | None
    default_branch: str
    installation_id: int | None
    ref: str
    before_sha: str | None
    after_sha: str


type _ClassifiedWebhook = (
    _IgnoredWebhook | _QueuedPRWebhook | _QueuedPRMergedWebhook | _QueuedPushWebhook
)


def verify_github_signature(
    raw_body: bytes,
    signature_header: str | None,
    secret: str,
) -> bool:
    """Verify GitHub X-Hub-Signature-256 HMAC-SHA256 signature in constant time."""
    if (
        not secret
        or not signature_header
        or not signature_header.startswith("sha256=")
        or not signature_header.isascii()
    ):
        return False
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    expected = f"sha256={digest}"
    return hmac.compare_digest(expected, signature_header)


def _validate_content_length(
    request: Request,
    *,
    max_bytes: int = MAX_WEBHOOK_BODY_BYTES,
) -> None:
    content_length_raw = request.headers.get("content-length")
    if content_length_raw is None:
        return
    try:
        declared_length = int(content_length_raw)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Content-Length header.",
        ) from exc
    if declared_length < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Content-Length header.",
        )
    if declared_length > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Webhook payload exceeds maximum allowed size.",
        )


async def read_bounded_body(
    request: Request,
    *,
    max_bytes: int = MAX_WEBHOOK_BODY_BYTES,
) -> bytes:
    """Read request body up to max_bytes, aborting oversize streams with HTTP 413."""
    _validate_content_length(request, max_bytes=max_bytes)

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="Webhook payload exceeds maximum allowed size.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _is_strict_positive_int(value: Any, *, max_value: int) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= max_value


def _has_ascii_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _reject_control_chars_if_str(value: Any, field_name: str) -> None:
    if isinstance(value, str) and _has_ascii_control_chars(value):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid webhook '{field_name}'.",
        )


def _extract_repo_meta(payload: dict[str, Any]) -> tuple[str, int | None, str, int | None]:
    repo_raw = payload.get("repository")
    if not isinstance(repo_raw, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook payload missing 'repository' object.",
        )
    full_name_raw = repo_raw.get("full_name")
    if not isinstance(full_name_raw, str):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook payload missing 'repository.full_name'.",
        )
    _reject_control_chars_if_str(full_name_raw, "repository.full_name")
    try:
        full_name = validate_repo_full_name(full_name_raw)
    except GitHubAuthConfigError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid 'repository.full_name'.",
        ) from exc

    gh_repo_id = repo_raw.get("id")
    if gh_repo_id is not None and not _is_strict_positive_int(gh_repo_id, max_value=_MAX_INT64):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid 'repository.id'.",
        )

    default_branch = repo_raw.get("default_branch")
    if default_branch is None:
        branch = "main"
    elif (
        not isinstance(default_branch, str)
        or _has_ascii_control_chars(default_branch)
        or len(default_branch.strip()) > 128
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid 'repository.default_branch'.",
        )
    else:
        branch = default_branch.strip() or "main"

    inst_raw = payload.get("installation")
    inst_id: int | None = None
    if isinstance(inst_raw, dict) and inst_raw.get("id") is not None:
        raw_inst_id = inst_raw["id"]
        if not _is_strict_positive_int(raw_inst_id, max_value=_MAX_INT64):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid 'installation.id'.",
            )
        inst_id = raw_inst_id
    return full_name, gh_repo_id, branch, inst_id


def _classify_webhook(event_type: str, payload: dict[str, Any]) -> _ClassifiedWebhook:
    raw_action = payload.get("action")
    action: str | None = None
    if raw_action is not None:
        if not isinstance(raw_action, str) or _has_ascii_control_chars(raw_action):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid webhook 'action'.",
            )
        cleaned_action = raw_action.strip()
        if len(cleaned_action) > 64:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Webhook 'action' exceeds 64 characters.",
            )
        action = cleaned_action or None

    if event_type == "ping":
        return _IgnoredWebhook(ack_status="pong", action=action)

    if event_type == "pull_request":
        if action == "closed":
            pr_raw = payload.get("pull_request")
            if not isinstance(pr_raw, dict) or pr_raw.get("merged") is not True:
                return _IgnoredWebhook(ack_status="ignored", action=action)
            full_name, gh_repo_id, default_branch, inst_id = _extract_repo_meta(payload)
            pr_number = pr_raw.get("number")
            if not _is_strict_positive_int(pr_number, max_value=_MAX_INT32):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Webhook payload missing pull_request number.",
                )
            merge_sha_raw = pr_raw.get("merge_commit_sha")
            _reject_control_chars_if_str(merge_sha_raw, "pull_request.merge_commit_sha")
            merge_sha_clean = merge_sha_raw.strip() if isinstance(merge_sha_raw, str) else ""
            merge_commit_sha = (
                merge_sha_clean if merge_sha_clean and len(merge_sha_clean) <= 64 else None
            )
            head_raw = pr_raw.get("head")
            head_sha_raw = head_raw.get("sha") if isinstance(head_raw, dict) else None
            _reject_control_chars_if_str(head_sha_raw, "pull_request.head.sha")
            head_sha_clean = head_sha_raw.strip() if isinstance(head_sha_raw, str) else ""
            pr_head_sha = (
                head_sha_clean
                if head_sha_clean and len(head_sha_clean) <= 64 and head_sha_clean != _ZERO_SHA
                else None
            )
            base_raw = pr_raw.get("base")
            base_ref_raw = base_raw.get("ref") if isinstance(base_raw, dict) else None
            _reject_control_chars_if_str(base_ref_raw, "pull_request.base.ref")
            if isinstance(base_ref_raw, str) and len(base_ref_raw.strip()) > 128:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid 'pull_request.base.ref'.",
                )
            base_ref = (
                base_ref_raw.strip()
                if isinstance(base_ref_raw, str) and base_ref_raw.strip()
                else default_branch
            )
            return _QueuedPRMergedWebhook(
                action=action,
                repo_full_name=full_name,
                github_repo_id=gh_repo_id,
                default_branch=default_branch,
                installation_id=inst_id,
                pr_number=pr_number,
                merge_commit_sha=merge_commit_sha,
                base_ref=base_ref,
                pr_head_sha=pr_head_sha,
            )

        if action is None or action not in ACTIONABLE_PR_ACTIONS:
            return _IgnoredWebhook(ack_status="ignored", action=action)

        full_name, gh_repo_id, default_branch, inst_id = _extract_repo_meta(payload)
        pr_raw = payload.get("pull_request")
        if not isinstance(pr_raw, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Webhook payload missing 'pull_request' object.",
            )
        pr_number = pr_raw.get("number")
        head_raw = pr_raw.get("head")
        head_sha_raw = head_raw.get("sha") if isinstance(head_raw, dict) else None
        base_raw = pr_raw.get("base")
        base_sha_raw = base_raw.get("sha") if isinstance(base_raw, dict) else None
        before_raw = payload.get("before")
        _reject_control_chars_if_str(head_sha_raw, "pull_request.head.sha")
        _reject_control_chars_if_str(base_sha_raw, "pull_request.base.sha")
        _reject_control_chars_if_str(before_raw, "before")
        head_sha = head_sha_raw.strip() if isinstance(head_sha_raw, str) else ""
        base_sha = base_sha_raw.strip() if isinstance(base_sha_raw, str) else None
        before_sha_clean = before_raw.strip() if isinstance(before_raw, str) else ""
        before_sha = (
            before_sha_clean
            if before_sha_clean and len(before_sha_clean) <= 64 and before_sha_clean != _ZERO_SHA
            else None
        )
        updated_at_ms = _parse_iso_timestamp_ms(pr_raw.get("updated_at"))
        if (
            not _is_strict_positive_int(pr_number, max_value=_MAX_INT32)
            or not head_sha
            or len(head_sha) > 64
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Webhook payload missing pull_request number or head SHA.",
            )
        return _QueuedPRWebhook(
            action=action,
            repo_full_name=full_name,
            github_repo_id=gh_repo_id,
            default_branch=default_branch,
            installation_id=inst_id,
            pr_number=pr_number,
            head_sha=head_sha,
            base_sha=base_sha if base_sha and len(base_sha) <= 64 else None,
            before_sha=before_sha,
            updated_at_ms=updated_at_ms,
        )

    if event_type == "push":
        repo_raw = payload.get("repository")
        if not isinstance(repo_raw, dict):
            return _IgnoredWebhook(ack_status="ignored", action=action)
        full_name, gh_repo_id, default_branch, inst_id = _extract_repo_meta(payload)
        ref = payload.get("ref")
        after_raw = payload.get("after")
        before_raw = payload.get("before")
        _reject_control_chars_if_str(after_raw, "after")
        _reject_control_chars_if_str(before_raw, "before")
        after_sha = after_raw.strip() if isinstance(after_raw, str) else ""
        before_sha = before_raw.strip() if isinstance(before_raw, str) else None
        deleted = payload.get("deleted") is True
        expected_ref = f"refs/heads/{default_branch}"
        if (
            not deleted
            and isinstance(ref, str)
            and ref == expected_ref
            and bool(after_sha)
            and len(after_sha) <= 64
            and after_sha != _ZERO_SHA
        ):
            return _QueuedPushWebhook(
                action=action,
                repo_full_name=full_name,
                github_repo_id=gh_repo_id,
                default_branch=default_branch,
                installation_id=inst_id,
                ref=ref,
                before_sha=(
                    before_sha
                    if before_sha and len(before_sha) <= 64 and before_sha != _ZERO_SHA
                    else None
                ),
                after_sha=after_sha,
            )
        return _IgnoredWebhook(ack_status="ignored", action=action)

    return _IgnoredWebhook(ack_status="ignored", action=action)


async def _upsert_repository(
    session: AsyncSession,
    *,
    github_repo_id: int | None,
    full_name: str,
    default_branch: str,
    installation_id: int | None,
) -> Repository:
    return await upsert_repository(
        session,
        github_repo_id=github_repo_id,
        full_name=full_name,
        default_branch=default_branch,
        installation_id=installation_id,
    )


def _get_runtime_settings(request: Request) -> Settings:
    app_settings = getattr(request.app.state, "settings", None)
    if isinstance(app_settings, Settings):
        return app_settings
    return get_settings()


def _get_dispatcher(request: Request) -> WebhookDispatcher:
    dispatcher = getattr(request.app.state, "webhook_dispatcher", None)
    if dispatcher is not None:
        return cast(WebhookDispatcher, dispatcher)
    return CeleryWebhookDispatcher()


async def _mark_webhook_post_dispatch_status(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    delivery_id: str,
    target_db_status: str,
) -> None:
    """Update a 'received' WebhookEvent status without opening an ORM BEGIN/COMMIT transaction."""
    stmt = (
        update(WebhookEvent)
        .where(
            WebhookEvent.delivery_id == delivery_id,
            WebhookEvent.status == "received",
        )
        .values(status=target_db_status)
    )
    kw = getattr(session_factory, "kw", None)
    bind = kw.get("bind") if isinstance(kw, dict) else None
    if isinstance(bind, AsyncEngine):
        async with bind.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
            await conn.execute(stmt)
        return

    async with session_factory() as complete_session:
        await complete_session.execute(stmt)
        await complete_session.commit()


def _get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory = getattr(request.app.state, "session_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database session factory is not initialized.",
        )
    return cast(async_sessionmaker[AsyncSession], factory)


@router.post(
    "/github",
    response_model=WebhookAckResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def receive_github_webhook(
    request: Request,
    response: Response,
) -> WebhookAckResponse:
    """Ingest GitHub webhooks with constant-time HMAC, atomic idempotency, and <100ms ACK."""
    active_settings = _get_runtime_settings(request)
    secret_obj = active_settings.github_webhook_secret
    secret = secret_obj.get_secret_value() if secret_obj is not None else ""
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GitHub webhook secret is not configured.",
        )

    # Fast-reject oversize Content-Length and missing/malformed signatures BEFORE buffering chunks
    _validate_content_length(request)

    sig_header = request.headers.get("x-hub-signature-256")
    if not sig_header or not _SIGNATURE_HEADER_RE.fullmatch(sig_header):
        logger.warning("webhook_signature_invalid")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid GitHub webhook signature.",
        )

    raw_body = await read_bounded_body(request)

    if not verify_github_signature(raw_body, sig_header, secret):
        logger.warning("webhook_signature_invalid")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid GitHub webhook signature.",
        )

    raw_delivery_id = request.headers.get("x-github-delivery") or ""
    raw_event_type = request.headers.get("x-github-event") or ""
    delivery_id = raw_delivery_id.strip()
    event_type = raw_event_type.strip()
    if (
        _has_ascii_control_chars(raw_delivery_id)
        or _has_ascii_control_chars(raw_event_type)
        or not delivery_id
        or len(delivery_id) > 128
        or not event_type
        or len(event_type) > 64
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing or invalid X-GitHub-Delivery / X-GitHub-Event headers.",
        )

    try:
        parsed_body = json.loads(raw_body)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook payload must be valid JSON.",
        ) from exc
    if not isinstance(parsed_body, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook payload must be a JSON object.",
        )

    classified = _classify_webhook(event_type, parsed_body)
    session_factory = _get_session_factory(request)

    if isinstance(classified, _IgnoredWebhook):
        try:
            async with session_factory() as session:
                insert_stmt = (
                    pg_insert(WebhookEvent)
                    .values(
                        delivery_id=delivery_id,
                        event_type=event_type,
                        action=classified.action,
                        status="ignored",
                    )
                    .on_conflict_do_nothing(index_elements=[WebhookEvent.delivery_id])
                    .returning(WebhookEvent.delivery_id)
                )
                inserted_delivery_id = (await session.execute(insert_stmt)).scalar_one_or_none()
                if inserted_delivery_id is None:
                    await session.rollback()
                    response.status_code = status.HTTP_200_OK
                    logger.info(
                        "webhook_duplicate_ignored",
                        delivery_id=delivery_id,
                        github_event=event_type,
                    )
                    return WebhookAckResponse(
                        status="duplicate",
                        delivery_id=delivery_id,
                        event=event_type,
                    )

                await session.commit()
                response.status_code = status.HTTP_200_OK
                logger.info(
                    "webhook_event_ignored",
                    delivery_id=delivery_id,
                    github_event=event_type,
                    action=classified.action,
                )
                return WebhookAckResponse(
                    status=classified.ack_status,
                    delivery_id=delivery_id,
                    event=event_type,
                )
        except (ConnectionError, TimeoutError, OSError) as exc:
            raise DatabaseUnavailableError("PostgreSQL connection failed.") from exc

    # Phase 1: Claim delivery ('received', reclaim 'failed' or stale 'received') + commit Repo
    stale_cutoff = func.now() - timedelta(seconds=STALE_RECEIVED_SECONDS)
    try:
        async with session_factory() as session:
            claim_stmt = (
                pg_insert(WebhookEvent)
                .values(
                    delivery_id=delivery_id,
                    event_type=event_type,
                    action=classified.action,
                    status="received",
                )
                .on_conflict_do_update(
                    index_elements=[WebhookEvent.delivery_id],
                    set_={
                        "status": "received",
                        "event_type": event_type,
                        "action": classified.action,
                        "received_at": func.now(),
                    },
                    where=or_(
                        WebhookEvent.status == "failed",
                        and_(
                            WebhookEvent.status == "received",
                            WebhookEvent.received_at < stale_cutoff,
                        ),
                    ),
                )
                .returning(WebhookEvent.delivery_id)
            )
            claimed_id = (await session.execute(claim_stmt)).scalar_one_or_none()
            if claimed_id is None:
                await session.rollback()
                response.status_code = status.HTTP_200_OK
                logger.info(
                    "webhook_duplicate_ignored",
                    delivery_id=delivery_id,
                    github_event=event_type,
                )
                return WebhookAckResponse(
                    status="duplicate",
                    delivery_id=delivery_id,
                    event=event_type,
                )

            repo = await _upsert_repository(
                session,
                github_repo_id=classified.github_repo_id,
                full_name=classified.repo_full_name,
                default_branch=classified.default_branch,
                installation_id=classified.installation_id,
            )
            repo_id_str = str(repo.id)
            repo_gh_id = repo.github_repo_id
            repo_full_name = repo.full_name
            repo_default_branch = repo.default_branch
            repo_inst_id = repo.installation_id
            await session.commit()
    except (ConnectionError, TimeoutError, OSError) as exc:
        raise DatabaseUnavailableError("PostgreSQL connection failed.") from exc

    # Phase 2: Dispatch to Celery outside the DB transaction so workers see committed state
    dispatcher = _get_dispatcher(request)
    task_id: str | None
    try:
        if isinstance(classified, _QueuedPRWebhook):
            task_id = await dispatcher.dispatch_pull_request(
                PRWebhookDispatchPayload(
                    delivery_id=delivery_id,
                    repo_id=repo_id_str,
                    github_repo_id=repo_gh_id,
                    repo_full_name=repo_full_name,
                    default_branch=repo_default_branch,
                    installation_id=repo_inst_id,
                    pr_number=classified.pr_number,
                    head_sha=classified.head_sha,
                    base_sha=classified.base_sha,
                    before_sha=classified.before_sha,
                    updated_at_ms=classified.updated_at_ms,
                    action=classified.action,
                )
            )
        elif isinstance(classified, _QueuedPRMergedWebhook):
            task_id = await dispatcher.dispatch_pull_request_merged(
                PRMergedWebhookDispatchPayload(
                    delivery_id=delivery_id,
                    repo_id=repo_id_str,
                    github_repo_id=repo_gh_id,
                    repo_full_name=repo_full_name,
                    default_branch=repo_default_branch,
                    installation_id=repo_inst_id,
                    pr_number=classified.pr_number,
                    merge_commit_sha=classified.merge_commit_sha,
                    base_ref=classified.base_ref,
                    pr_head_sha=classified.pr_head_sha,
                )
            )
        else:
            task_id = await dispatcher.dispatch_push(
                PushWebhookDispatchPayload(
                    delivery_id=delivery_id,
                    repo_id=repo_id_str,
                    github_repo_id=repo_gh_id,
                    repo_full_name=repo_full_name,
                    default_branch=repo_default_branch,
                    installation_id=repo_inst_id,
                    ref=classified.ref,
                    before_sha=classified.before_sha,
                    after_sha=classified.after_sha,
                )
            )
    except Exception as exc:
        try:
            await _mark_webhook_post_dispatch_status(
                session_factory,
                delivery_id=delivery_id,
                target_db_status="failed",
            )
        except Exception as cleanup_exc:
            logger.warning(
                "webhook_mark_failed_error",
                delivery_id=delivery_id,
                error_type=type(cleanup_exc).__name__,
            )
        logger.error(
            "webhook_dispatch_failed",
            delivery_id=delivery_id,
            github_event=event_type,
            error_type=type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Background task broker unavailable; please retry delivery.",
        ) from exc

    # Phase 3: Mark event 'queued' or 'ignored' (superseded) only if still 'received'
    target_db_status = "ignored" if task_id is None else "queued"
    try:
        await _mark_webhook_post_dispatch_status(
            session_factory,
            delivery_id=delivery_id,
            target_db_status=target_db_status,
        )
    except Exception as exc:
        logger.warning(
            "webhook_mark_queued_failed",
            delivery_id=delivery_id,
            error_type=type(exc).__name__,
        )

    if task_id is None:
        response.status_code = status.HTTP_200_OK
        logger.info(
            "webhook_event_superseded",
            delivery_id=delivery_id,
            github_event=event_type,
            action=classified.action,
        )
        return WebhookAckResponse(
            status="superseded",
            delivery_id=delivery_id,
            event=event_type,
            task_id=None,
        )

    response.status_code = status.HTTP_202_ACCEPTED
    logger.info(
        "webhook_event_queued",
        delivery_id=delivery_id,
        github_event=event_type,
        action=classified.action,
        task_id=task_id,
    )
    return WebhookAckResponse(
        status="queued",
        delivery_id=delivery_id,
        event=event_type,
        task_id=task_id,
    )
