"""Celery asynchronous task worker, retry policy, and Cancel-on-Supersede lock."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from codesight.worker.celery_app import (
        MAX_TASK_RETRIES,
        RETRY_BASE_SECONDS,
        RETRY_CAP_SECONDS,
        CodeSightTask,
        compute_retry_countdown,
        create_celery_app,
        execute_pr_review_lifecycle,
        handle_pr_event,
        handle_push_event,
        ping,
        sync_default_branch,
    )
    from codesight.worker.lifecycle import (
        PRReviewLifecycleContext,
        classify_retryable_exception,
    )
    from codesight.worker.supersede_lock import (
        PR_SUPERSEDE_TTL_SECONDS,
        PR_SYNCHRONIZE_DEBOUNCE_SECONDS,
        AsyncSupersedeLock,
        PRSupersededError,
        SupersedeClaim,
        SyncSupersedeLock,
        is_pr_event_superseded,
        pr_active_ancestors_key,
        pr_active_sha_key,
        pr_active_task_key,
        pr_active_ts_key,
    )
    from codesight.worker.tasks.indexing_tasks import (
        PushSyncRunner,
        extract_push_coords,
        has_indexing_credentials,
        run_push_webhook_task,
    )

_EXPORT_MAP: Final[dict[str, tuple[str, str]]] = {
    "MAX_TASK_RETRIES": ("codesight.worker.celery_app", "MAX_TASK_RETRIES"),
    "PR_SUPERSEDE_TTL_SECONDS": ("codesight.worker.supersede_lock", "PR_SUPERSEDE_TTL_SECONDS"),
    "PR_SYNCHRONIZE_DEBOUNCE_SECONDS": (
        "codesight.worker.supersede_lock",
        "PR_SYNCHRONIZE_DEBOUNCE_SECONDS",
    ),
    "RETRY_BASE_SECONDS": ("codesight.worker.celery_app", "RETRY_BASE_SECONDS"),
    "RETRY_CAP_SECONDS": ("codesight.worker.celery_app", "RETRY_CAP_SECONDS"),
    "AsyncSupersedeLock": ("codesight.worker.supersede_lock", "AsyncSupersedeLock"),
    "CodeSightTask": ("codesight.worker.celery_app", "CodeSightTask"),
    "PRReviewLifecycleContext": ("codesight.worker.lifecycle", "PRReviewLifecycleContext"),
    "PRSupersededError": ("codesight.worker.supersede_lock", "PRSupersededError"),
    "PushSyncRunner": ("codesight.worker.tasks.indexing_tasks", "PushSyncRunner"),
    "SupersedeClaim": ("codesight.worker.supersede_lock", "SupersedeClaim"),
    "SyncSupersedeLock": ("codesight.worker.supersede_lock", "SyncSupersedeLock"),
    "classify_retryable_exception": (
        "codesight.worker.lifecycle",
        "classify_retryable_exception",
    ),
    "compute_retry_countdown": ("codesight.worker.celery_app", "compute_retry_countdown"),
    "create_celery_app": ("codesight.worker.celery_app", "create_celery_app"),
    "execute_pr_review_lifecycle": (
        "codesight.worker.celery_app",
        "execute_pr_review_lifecycle",
    ),
    "extract_push_coords": ("codesight.worker.tasks.indexing_tasks", "extract_push_coords"),
    "handle_pr_event": ("codesight.worker.celery_app", "handle_pr_event"),
    "handle_push_event": ("codesight.worker.celery_app", "handle_push_event"),
    "has_indexing_credentials": (
        "codesight.worker.tasks.indexing_tasks",
        "has_indexing_credentials",
    ),
    "is_pr_event_superseded": ("codesight.worker.supersede_lock", "is_pr_event_superseded"),
    "ping": ("codesight.worker.celery_app", "ping"),
    "pr_active_ancestors_key": ("codesight.worker.supersede_lock", "pr_active_ancestors_key"),
    "pr_active_sha_key": ("codesight.worker.supersede_lock", "pr_active_sha_key"),
    "pr_active_task_key": ("codesight.worker.supersede_lock", "pr_active_task_key"),
    "pr_active_ts_key": ("codesight.worker.supersede_lock", "pr_active_ts_key"),
    "run_push_webhook_task": ("codesight.worker.tasks.indexing_tasks", "run_push_webhook_task"),
    "sync_default_branch": ("codesight.worker.celery_app", "sync_default_branch"),
}

__all__ = [
    "MAX_TASK_RETRIES",
    "PR_SUPERSEDE_TTL_SECONDS",
    "PR_SYNCHRONIZE_DEBOUNCE_SECONDS",
    "RETRY_BASE_SECONDS",
    "RETRY_CAP_SECONDS",
    "AsyncSupersedeLock",
    "CodeSightTask",
    "PRReviewLifecycleContext",
    "PRSupersededError",
    "PushSyncRunner",
    "SupersedeClaim",
    "SyncSupersedeLock",
    "classify_retryable_exception",
    "compute_retry_countdown",
    "create_celery_app",
    "execute_pr_review_lifecycle",
    "extract_push_coords",
    "handle_pr_event",
    "handle_push_event",
    "has_indexing_credentials",
    "is_pr_event_superseded",
    "ping",
    "pr_active_ancestors_key",
    "pr_active_sha_key",
    "pr_active_task_key",
    "pr_active_ts_key",
    "run_push_webhook_task",
    "sync_default_branch",
]


def __getattr__(name: str) -> Any:
    target = _EXPORT_MAP.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
