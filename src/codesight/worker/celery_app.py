"""Celery application bootstrap, retry/backoff policy, and PR review lifecycle spine."""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import contextvars
import hashlib
import importlib
import os
import random
import threading
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from typing import TYPE_CHECKING, Any, Final, ParamSpec, Protocol, TypeVar, cast

import httpx
import redis as redis_sync
import redis.asyncio as redis_async
import redis.exceptions
import structlog
from celery import Celery, Task
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import (
    before_task_publish,
    setup_logging,
    task_postrun,
    task_prerun,
    worker_process_init,
    worker_process_shutdown,
)
from pydantic import BaseModel, Field, StrictInt, ValidationError

from codesight.core.config import Settings, effective_gemini_thinking_level, get_settings
from codesight.core.logging import (
    bind_trace_id,
    clear_trace_context,
    configure_logging,
    get_trace_id,
)
from codesight.worker.supersede_lock import AsyncSupersedeLock, PRSupersededError
from codesight.worker.supersede_lock import (
    is_pr_event_superseded as _is_pr_superseded_impl,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

    from codesight.agents.llm_factory import LLMFactory
    from codesight.config_reader.repo_config import RepoConfigLoader
    from codesight.rag.embedder import GeminiEmbedder
    from codesight.rag.qdrant_store import QdrantZeroCodeStore
    from codesight.vcs.github_auth import GitHubAuthProvider
    from codesight.worker.lifecycle import (
        PRReviewLifecycleContext,
        classify_retryable_exception,
    )

_LAZY_ATTRS: Final[dict[str, tuple[str, str | None]]] = {
    "sa": ("sqlalchemy", None),
    "LLMFactory": ("codesight.agents.llm_factory", "LLMFactory"),
    "bind_pr_sla_deadline": ("codesight.agents.llm_factory", "bind_pr_sla_deadline"),
    "RepoConfigLoader": ("codesight.config_reader.repo_config", "RepoConfigLoader"),
    "WebhookEvent": ("codesight.db.models", "WebhookEvent"),
    "create_db_engine": ("codesight.db.session", "create_db_engine"),
    "create_session_factory": ("codesight.db.session", "create_session_factory"),
    "GeminiEmbedder": ("codesight.rag.embedder", "GeminiEmbedder"),
    "QdrantZeroCodeStore": ("codesight.rag.qdrant_store", "QdrantZeroCodeStore"),
    "SuggestionAcceptanceTracker": (
        "codesight.scoring.acceptance_tracker",
        "SuggestionAcceptanceTracker",
    ),
    "build_http2_client": ("codesight.vcs._http", "build_http2_client"),
    "GitHubBlobFetcher": ("codesight.vcs.blob_fetcher", "GitHubBlobFetcher"),
    "GitHubAuthConfigError": ("codesight.vcs.github_auth", "GitHubAuthConfigError"),
    "GitHubAuthProvider": ("codesight.vcs.github_auth", "GitHubAuthProvider"),
    "PRReviewLifecycleContext": ("codesight.worker.lifecycle", "PRReviewLifecycleContext"),
    "classify_retryable_exception": (
        "codesight.worker.lifecycle",
        "classify_retryable_exception",
    ),
    "extract_pr_coords": ("codesight.worker.lifecycle", "extract_pr_coords"),
    "has_github_credentials": ("codesight.worker.lifecycle", "has_github_credentials"),
    "_execute_pr_review_lifecycle_impl": (
        "codesight.worker.lifecycle",
        "execute_pr_review_lifecycle",
    ),
    "Sprint3PRReviewRunner": ("codesight.worker.pr_review_runner", "Sprint3PRReviewRunner"),
    "Week1PRReviewRunner": ("codesight.worker.pr_review_runner", "Week1PRReviewRunner"),
    "can_run_live_push_sync": (
        "codesight.worker.tasks.indexing_tasks",
        "can_run_live_push_sync",
    ),
    "extract_push_coords": ("codesight.worker.tasks.indexing_tasks", "extract_push_coords"),
    "has_indexing_credentials": (
        "codesight.worker.tasks.indexing_tasks",
        "has_indexing_credentials",
    ),
    "log_push_stub_fallback": (
        "codesight.worker.tasks.indexing_tasks",
        "log_push_stub_fallback",
    ),
    "run_push_webhook_task": ("codesight.worker.tasks.indexing_tasks", "run_push_webhook_task"),
}


def _resolve_lazy(name: str) -> Any:
    if name in globals():
        return globals()[name]
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = importlib.import_module(module_name)
    value = module if attr_name is None else getattr(module, attr_name)
    globals()[name] = value
    return value


def __getattr__(name: str) -> Any:
    return _resolve_lazy(name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__) | set(_LAZY_ATTRS))


MAX_TASK_RETRIES: Final[int] = 3
RETRY_BASE_SECONDS: Final[float] = 2.0
RETRY_CAP_SECONDS: Final[float] = 30.0
TASK_SOFT_TIME_LIMIT_SECONDS: Final[int] = 60
TASK_HARD_TIME_LIMIT_SECONDS: Final[int] = 90
_QDRANT_EXISTS_TIMEOUT_SECONDS: Final[float] = 1.5

_P = ParamSpec("_P")
_R = TypeVar("_R")
_R_co = TypeVar("_R_co", covariant=True)
_SYSTEM_RNG: Final[random.Random] = random.SystemRandom()

logger = structlog.get_logger("codesight.worker")


class PRMergedWebhookDispatchPayload(BaseModel):
    """Typed payload enqueued to Celery when a pull_request is closed and merged."""

    delivery_id: str | None = None
    repo_id: str
    github_repo_id: int | None = None
    repo_full_name: str
    default_branch: str = "main"
    installation_id: StrictInt | None = None
    pr_number: StrictInt = Field(gt=0)
    merge_commit_sha: str | None = None
    base_ref: str | None = None
    pr_head_sha: str | None = None


def inject_trace_id_header(
    headers: dict[str, Any] | None = None,
    **_: Any,
) -> None:
    """Propagate active trace_id into outbound Celery message headers."""
    if headers is None:
        return
    if "trace_id" not in headers:
        active_trace_id = get_trace_id()
        if active_trace_id is not None:
            headers["trace_id"] = active_trace_id


def on_worker_process_init(**_: Any) -> None:
    """Configure structured JSON logging and reset inherited runtime state on worker boot."""
    _WORKER_RUNTIME.shutdown()
    settings = get_settings()
    configure_logging(level=settings.log_level, service_name="codesight-worker")


def on_worker_process_shutdown(**_: Any) -> None:
    """Drain and close worker-level async pools and loop thread on shutdown."""
    _WORKER_RUNTIME.shutdown()


def on_task_prerun(
    task_id: str | None = None,
    task: Any = None,
    **_: Any,
) -> None:
    """Bind trace_id from Celery task headers (or task_id fallback) before execution."""
    request = getattr(task, "request", None)
    req_headers = getattr(request, "headers", None)
    raw_trace_id: str | None = None
    if isinstance(req_headers, Mapping) and req_headers.get("trace_id") is not None:
        raw_trace_id = str(req_headers["trace_id"])
    else:
        raw_trace_id = task_id
    bind_trace_id(raw_trace_id)


def on_task_postrun(**_: Any) -> None:
    """Clear trace context after task completion to prevent cross-task leakage."""
    clear_trace_context()


def is_pr_event_superseded(
    payload: Mapping[str, Any],
    *,
    redis_client: redis_sync.Redis | None = None,
) -> bool:
    """Return True if a newer head_sha has superseded this pull_request review task."""
    return _is_pr_superseded_impl(
        payload,
        redis_client=redis_client,
        redis_from_url=redis_sync.Redis.from_url,
    )


def compute_retry_countdown(
    retries: int,
    *,
    retry_after_seconds: float | None = None,
    rng: random.Random | None = None,
) -> float:
    """Compute jittered retry delay honoring Retry-After (<= 60s) or 2s->4s->8s backoff."""
    active_rng = rng if rng is not None else _SYSTEM_RNG
    if retry_after_seconds is not None:
        clamped = min(60.0, max(1.0, retry_after_seconds))
        return clamped + active_rng.uniform(0.0, 1.0)
    exp_cap = min(RETRY_CAP_SECONDS, RETRY_BASE_SECONDS * (2.0 ** max(0, retries)))
    return active_rng.uniform(exp_cap * 0.5, exp_cap)


class CodeSightTask(Task):  # type: ignore[misc]
    """Custom Celery Task base enforcing Retry-After backoff and supersede-before-retry."""

    abstract = True

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        req = getattr(self, "request", None)
        is_worker_delivery = not bool(getattr(req, "called_directly", True)) and bool(
            getattr(req, "id", None)
        )
        try:
            if is_worker_delivery:
                return self.run(*args, **kwargs)
            return super().__call__(*args, **kwargs)
        except Exception as exc:
            if not is_worker_delivery:
                raise

            should_retry, retry_after = cast(
                tuple[bool, float | None],
                _resolve_lazy("classify_retryable_exception")(exc),
            )
            current_retries = int(getattr(req, "retries", 0) or 0)
            if not should_retry:
                raise
            if current_retries >= MAX_TASK_RETRIES:
                logger.error(
                    "worker_task_retries_exhausted",
                    task_name=self.name,
                    retries=current_retries,
                    error_type=type(exc).__name__,
                )
                raise

            payload_arg = args[0] if args else kwargs.get("payload")
            if isinstance(payload_arg, Mapping) and is_pr_event_superseded(payload_arg):
                trace_id = get_trace_id() or "-"
                logger.info(
                    "worker_pr_retry_aborted_superseded",
                    task_name=self.name,
                    trace_id=trace_id,
                )
                _WORKER_RUNTIME.record_superseded_audit_sync(payload_arg, trace_id=trace_id)
                return {"status": "superseded", "trace_id": trace_id}

            countdown = compute_retry_countdown(
                current_retries,
                retry_after_seconds=retry_after,
            )
            logger.warning(
                "worker_task_retry_scheduled",
                task_name=self.name,
                attempt=current_retries + 1,
                countdown_seconds=round(countdown, 2),
                error_type=type(exc).__name__,
            )
            raise self.retry(
                exc=exc,
                countdown=countdown,
                max_retries=MAX_TASK_RETRIES,
            ) from exc


def create_celery_app(settings: Settings | None = None) -> Celery:
    """Create and configure the CodeSight-AI Celery application."""
    active_settings = settings if settings is not None else get_settings()
    app = Celery(
        "codesight",
        broker=active_settings.redis_url,
        backend=active_settings.redis_url,
        task_cls=CodeSightTask,
    )
    app.conf.update(
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        broker_connection_retry_on_startup=True,
        broker_connection_timeout=2.0,
        broker_transport_options={
            "socket_connect_timeout": 1.0,
            "socket_timeout": 1.0,
            "retry_on_timeout": False,
        },
        task_publish_retry=False,
        result_expires=300,
        worker_hijack_root_logger=False,
        worker_redirect_stdouts=False,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_soft_time_limit=TASK_SOFT_TIME_LIMIT_SECONDS,
        task_time_limit=TASK_HARD_TIME_LIMIT_SECONDS,
        task_default_retry_delay=int(RETRY_BASE_SECONDS),
    )
    return app


class _TypedCeleryTask(Protocol[_P, _R_co]):
    """Typing protocol exposing Celery runtime task helpers alongside direct call signature."""

    request: Any
    soft_time_limit: int | None
    time_limit: int | None

    def __call__(self, *args: _P.args, **kwargs: _P.kwargs) -> _R_co: ...
    def push_request(self, *args: Any, **kwargs: Any) -> Any: ...
    def pop_request(self) -> None: ...
    def retry(self, *args: Any, **kwargs: Any) -> Any: ...


def _typed_task(
    app_instance: Celery,
    *,
    name: str,
    soft_time_limit: int | None = None,
    time_limit: int | None = None,
) -> Callable[[Callable[_P, _R]], _TypedCeleryTask[_P, _R]]:
    task_opts: dict[str, Any] = {"name": name, "base": CodeSightTask}
    if soft_time_limit is not None:
        task_opts["soft_time_limit"] = soft_time_limit
    if time_limit is not None:
        task_opts["time_limit"] = time_limit

    def _decorator(fn: Callable[_P, _R]) -> _TypedCeleryTask[_P, _R]:
        registered = app_instance.task(**task_opts)(fn)
        return cast(_TypedCeleryTask[_P, _R], registered)

    return _decorator


before_task_publish.connect(inject_trace_id_header, weak=False)
setup_logging.connect(on_worker_process_init, weak=False)
worker_process_init.connect(on_worker_process_init, weak=False)
worker_process_shutdown.connect(on_worker_process_shutdown, weak=False)
task_prerun.connect(on_task_prerun, weak=False)
task_postrun.connect(on_task_postrun, weak=False)

celery_app: Celery = create_celery_app()


@_typed_task(celery_app, name="codesight.ping")
def ping() -> dict[str, str]:
    """Minimal worker health task verifying broker round-trip and trace_id propagation."""
    trace_id = get_trace_id() or "-"
    logger.info("worker_ping_executed", trace_id=trace_id)
    return {"status": "pong", "trace_id": trace_id}


async def execute_pr_review_lifecycle(
    payload: Mapping[str, Any],
    *,
    settings: Settings | None = None,
    supersede_lock: AsyncSupersedeLock | None = None,
    config_loader: RepoConfigLoader | None = None,
    review_fn: Callable[[PRReviewLifecycleContext], Awaitable[None]] | None = None,
    publish_fn: Callable[[PRReviewLifecycleContext], Awaitable[None]] | None = None,
    on_superseded_fn: Callable[[PRReviewLifecycleContext], Awaitable[None]] | None = None,
    check_entry_supersede: bool = True,
) -> dict[str, str]:
    """Delegate lifecycle execution while honoring monkeypatches on celery_app.redis_async."""
    return cast(
        dict[str, str],
        await _resolve_lazy("_execute_pr_review_lifecycle_impl")(
            payload,
            settings=settings,
            supersede_lock=supersede_lock,
            config_loader=config_loader,
            review_fn=review_fn,
            publish_fn=publish_fn,
            on_superseded_fn=on_superseded_fn,
            check_entry_supersede=check_entry_supersede,
            redis_from_url=redis_async.from_url,
        ),
    )


class _WorkerAsyncRuntime:
    """Fork-safe persistent event loop thread and pooled HTTP/Redis/DB resources per worker."""

    def __init__(self) -> None:
        self._state_lock = threading.Lock()
        self._pid: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._pool_lock: asyncio.Lock | None = None
        self._http_client: httpx.AsyncClient | None = None
        self._redis_client: redis_async.Redis | None = None
        self._redis_url: str | None = None
        self._db_engine: AsyncEngine | None = None
        self._session_factory: async_sessionmaker[AsyncSession] | None = None
        self._db_dsn: str | None = None
        self._qdrant_store: QdrantZeroCodeStore | None = None
        self._qdrant_key: tuple[str, int, int, str] | None = None
        self._embedder: GeminiEmbedder | None = None
        self._embedder_key_hash: str | None = None
        self._auth_provider: GitHubAuthProvider | None = None
        self._auth_key: tuple[str, str, str, str] | None = None
        self._llm_factory: LLMFactory | None = None
        self._llm_key: tuple[str, str, str, str | None, int, str] | None = None

    def _reset_fields(self) -> None:
        self._pid = None
        self._loop = None
        self._thread = None
        self._pool_lock = None
        self._http_client = None
        self._redis_client = None
        self._redis_url = None
        self._db_engine = None
        self._session_factory = None
        self._db_dsn = None
        self._qdrant_store = None
        self._qdrant_key = None
        self._embedder = None
        self._embedder_key_hash = None
        self._auth_provider = None
        self._auth_key = None
        self._llm_factory = None
        self._llm_key = None

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._state_lock:
            current_pid = os.getpid()
            if self._pid is not None and self._pid != current_pid:
                self._reset_fields()

            if (
                self._loop is not None
                and self._thread is not None
                and self._thread.is_alive()
                and not self._loop.is_closed()
            ):
                return self._loop

            ready = threading.Event()
            loop_holder: list[asyncio.AbstractEventLoop] = []

            def _loop_thread() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop_holder.append(loop)
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    loop.close()

            thread = threading.Thread(
                target=_loop_thread,
                name=f"codesight-worker-loop-{current_pid}",
                daemon=True,
            )
            thread.start()
            ready.wait()
            self._pid = current_pid
            self._loop = loop_holder[0]
            self._thread = thread
            self._pool_lock = None
            return self._loop

    def run_coro[T](self, coro: Coroutine[Any, Any, T]) -> T:
        loop = self._ensure_loop()
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            coro.close()
            raise RuntimeError("Cannot call run_coro synchronously from inside worker event loop.")

        ctx = contextvars.copy_context()
        result_future: concurrent.futures.Future[T] = concurrent.futures.Future()
        task_holder: list[asyncio.Task[T]] = []

        def _schedule() -> None:
            if not result_future.set_running_or_notify_cancel():
                coro.close()
                return
            task = loop.create_task(coro, context=ctx)
            task_holder.append(task)

            def _on_done(done_task: asyncio.Task[T]) -> None:
                if result_future.done():
                    return
                if done_task.cancelled():
                    result_future.set_exception(asyncio.CancelledError())
                    return
                exc = done_task.exception()
                if exc is not None:
                    result_future.set_exception(exc)
                else:
                    result_future.set_result(done_task.result())

            task.add_done_callback(_on_done)

        try:
            loop.call_soon_threadsafe(_schedule)
        except RuntimeError:
            coro.close()
            raise

        try:
            return result_future.result()
        except BaseException as exc:
            cancel_msg = (
                f"Cancelled due to {type(exc).__name__}"
                if isinstance(exc, SoftTimeLimitExceeded)
                else None
            )

            def _cancel_running() -> None:
                if task_holder and not task_holder[0].done():
                    task_holder[0].cancel(cancel_msg)
                else:
                    result_future.cancel()

            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(_cancel_running)
                    concurrent.futures.wait((result_future,), timeout=3.0)
                except Exception:
                    pass
            raise

    async def _ensure_pools(
        self, settings: Settings
    ) -> tuple[httpx.AsyncClient, redis_async.Redis, async_sessionmaker[AsyncSession]]:
        if self._pool_lock is None:
            self._pool_lock = asyncio.Lock()

        async with self._pool_lock:
            if self._http_client is None or self._http_client.is_closed:
                self._http_client = cast(
                    httpx.AsyncClient,
                    _resolve_lazy("build_http2_client")(timeout=15.0),
                )

            if self._redis_client is None or self._redis_url != settings.redis_url:
                if self._redis_client is not None:
                    try:
                        await self._redis_client.aclose()
                    except (redis.exceptions.RedisError, OSError):
                        pass
                self._redis_client = redis_async.from_url(
                    settings.redis_url,
                    decode_responses=True,
                    socket_timeout=0.5,
                    socket_connect_timeout=0.5,
                    max_connections=10,
                )
                self._redis_url = settings.redis_url

            dsn = settings.sqlalchemy_async_dsn
            if self._session_factory is None or self._db_dsn != dsn:
                if self._db_engine is not None:
                    try:
                        await self._db_engine.dispose()
                    except Exception:
                        pass
                self._db_engine = cast(
                    "AsyncEngine",
                    _resolve_lazy("create_db_engine")(settings),
                )
                self._session_factory = cast(
                    "async_sessionmaker[AsyncSession]",
                    _resolve_lazy("create_session_factory")(self._db_engine),
                )
                self._db_dsn = dsn

            return self._http_client, self._redis_client, self._session_factory

    async def _ensure_qdrant_store(self, settings: Settings) -> QdrantZeroCodeStore:
        if self._pool_lock is None:
            self._pool_lock = asyncio.Lock()

        async with self._pool_lock:
            q_key = (
                settings.qdrant_host,
                settings.qdrant_http_port,
                settings.qdrant_grpc_port,
                settings.qdrant_collection_name,
            )
            if self._qdrant_store is None or self._qdrant_key != q_key:
                if self._qdrant_store is not None:
                    try:
                        await self._qdrant_store.aclose()
                    except Exception:
                        pass
                self._qdrant_store = cast(
                    "QdrantZeroCodeStore",
                    _resolve_lazy("QdrantZeroCodeStore")(settings=settings),
                )
                self._qdrant_key = q_key
            return self._qdrant_store

    async def _ensure_gemini_embedder(self, settings: Settings) -> GeminiEmbedder:
        if self._pool_lock is None:
            self._pool_lock = asyncio.Lock()

        async with self._pool_lock:
            raw_gemini = (
                settings.gemini_api_key.get_secret_value().strip()
                if settings.gemini_api_key is not None
                else ""
            )
            key_hash = hashlib.sha256(raw_gemini.encode("utf-8")).hexdigest()
            if self._embedder is None or self._embedder_key_hash != key_hash:
                if self._embedder is not None:
                    try:
                        await self._embedder.aclose()
                    except Exception:
                        pass
                self._embedder = cast(
                    "GeminiEmbedder",
                    _resolve_lazy("GeminiEmbedder")(settings=settings),
                )
                self._embedder_key_hash = key_hash
            return self._embedder

    async def _ensure_llm_factory(self, settings: Settings) -> LLMFactory:
        if self._pool_lock is None:
            self._pool_lock = asyncio.Lock()

        async with self._pool_lock:
            if settings.llm_provider == "gemini":
                secret = settings.gemini_api_key
            elif settings.llm_provider == "openai":
                secret = settings.openai_api_key
            else:
                secret = settings.anthropic_api_key
            raw_key = secret.get_secret_value().strip() if secret is not None else ""
            key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
            llm_key = (
                settings.llm_provider,
                settings.auditor_model,
                settings.critic_model,
                effective_gemini_thinking_level(settings),
                settings.llm_max_concurrency,
                key_hash,
            )
            if self._llm_factory is None or self._llm_key != llm_key:
                if self._llm_factory is not None:
                    try:
                        await self._llm_factory.aclose()
                    except Exception:
                        pass
                self._llm_factory = cast(
                    "LLMFactory",
                    _resolve_lazy("LLMFactory")(settings=settings),
                )
                self._llm_key = llm_key
            return self._llm_factory

    async def _ensure_rag_pools(
        self, settings: Settings
    ) -> tuple[QdrantZeroCodeStore, GeminiEmbedder]:
        store = await self._ensure_qdrant_store(settings)
        embedder = await self._ensure_gemini_embedder(settings)
        return store, embedder

    async def _ensure_pr_rag_pools(
        self, settings: Settings
    ) -> tuple[QdrantZeroCodeStore | None, GeminiEmbedder | None]:
        """Resolve Qdrant store independently of GEMINI_API_KEY and return None when unindexed."""
        store = await self._ensure_qdrant_store(settings)
        exists = await asyncio.wait_for(
            store.client.collection_exists(settings.qdrant_collection_name),
            timeout=_QDRANT_EXISTS_TIMEOUT_SECONDS,
        )
        if not exists:
            return None, None
        embedder = (
            await self._ensure_gemini_embedder(settings) if settings.has_gemini_api_key else None
        )
        return store, embedder

    async def _aclose_pools(self) -> None:
        if self._llm_factory is not None:
            try:
                await self._llm_factory.aclose()
            except Exception:
                pass
            self._llm_factory = None
            self._llm_key = None
        if self._embedder is not None:
            try:
                await self._embedder.aclose()
            except Exception:
                pass
            self._embedder = None
            self._embedder_key_hash = None
        if self._qdrant_store is not None:
            try:
                await self._qdrant_store.aclose()
            except Exception:
                pass
            self._qdrant_store = None
            self._qdrant_key = None
        if self._redis_client is not None:
            try:
                await self._redis_client.aclose()
            except (redis.exceptions.RedisError, OSError):
                pass
            self._redis_client = None
            self._redis_url = None
        if self._http_client is not None:
            try:
                if not self._http_client.is_closed:
                    await self._http_client.aclose()
            except (httpx.HTTPError, OSError):
                pass
            self._http_client = None
        if self._db_engine is not None:
            try:
                await self._db_engine.dispose()
            except Exception:
                pass
            self._db_engine = None
            self._session_factory = None
            self._db_dsn = None
        self._auth_provider = None
        self._auth_key = None

    def shutdown(self) -> None:
        with self._state_lock:
            loop = self._loop
            thread = self._thread
            pid = self._pid
            if loop is None or thread is None:
                self._reset_fields()
                return
            if pid != os.getpid():
                self._reset_fields()
                return

        if not loop.is_closed() and thread.is_alive():
            close_done: concurrent.futures.Future[None] = concurrent.futures.Future()

            def _schedule_close() -> None:
                if not close_done.set_running_or_notify_cancel():
                    return
                task = loop.create_task(self._aclose_pools())

                def _after_close(done_task: asyncio.Task[None]) -> None:
                    exc = done_task.exception() if not done_task.cancelled() else None
                    if exc is not None:
                        close_done.set_exception(exc)
                    else:
                        close_done.set_result(None)
                    loop.stop()

                task.add_done_callback(_after_close)

            try:
                loop.call_soon_threadsafe(_schedule_close)
                close_done.result(timeout=5.0)
            except Exception:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=5.0)

        with self._state_lock:
            self._reset_fields()

    def record_superseded_audit_sync(
        self,
        payload: Mapping[str, Any],
        *,
        trace_id: str,
        settings: Settings | None = None,
    ) -> None:
        """Best-effort DB audit persistence when retry is aborted due to supersede."""
        active_settings = settings if settings is not None else get_settings()
        if not _resolve_lazy("has_github_credentials")(active_settings) or (
            _resolve_lazy("extract_pr_coords")(payload) is None
        ):
            return

        async def _persist() -> None:
            _, _, session_factory = await self._ensure_pools(active_settings)
            runner = _resolve_lazy("Week1PRReviewRunner")(
                settings=active_settings,
                session_factory=session_factory,
            )
            await runner.record_superseded_audit(payload, trace_id=trace_id)

        try:
            self.run_coro(_persist())
        except Exception as exc:
            logger.warning(
                "worker_superseded_audit_dispatch_failed",
                trace_id=trace_id,
                error_type=type(exc).__name__,
            )

    async def _ensure_auth_provider(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient,
        redis_client: redis_async.Redis,
    ) -> GitHubAuthProvider:
        app_id = (settings.github_app_id or "").strip()
        priv_raw = (
            settings.github_private_key.get_secret_value()
            if settings.github_private_key is not None
            else ""
        )
        tok_raw = (
            settings.github_token.get_secret_value() if settings.github_token is not None else ""
        )
        key_fp = (
            app_id,
            hashlib.sha256(priv_raw.encode()).hexdigest(),
            hashlib.sha256(tok_raw.encode()).hexdigest(),
            settings.redis_url,
        )
        if self._auth_provider is None or self._auth_key != key_fp:
            self._auth_provider = cast(
                "GitHubAuthProvider",
                _resolve_lazy("GitHubAuthProvider")(
                    settings,
                    redis_client=redis_client,
                    http_client=http_client,
                ),
            )
            self._auth_key = key_fp
        return self._auth_provider

    def run_pr_webhook_task_sync(
        self,
        payload: Mapping[str, Any],
        *,
        settings: Settings | None = None,
        is_final_attempt: bool = False,
    ) -> dict[str, str]:
        async def _dispatch() -> dict[str, str]:
            active_settings = settings if settings is not None else get_settings()
            coords = cast(
                tuple[str, int, str] | None,
                _resolve_lazy("extract_pr_coords")(payload),
            )
            repo_full_name = payload.get("repo_full_name")
            has_repo_slug = isinstance(repo_full_name, str) and bool(repo_full_name.strip())
            if (
                coords is not None
                and has_repo_slug
                and _resolve_lazy("has_github_credentials")(active_settings)
            ):
                repo_id, pr_number, head_sha = coords
                raw_delivery = payload.get("delivery_id")
                delivery_id = (
                    raw_delivery.strip()
                    if isinstance(raw_delivery, str) and raw_delivery.strip()
                    else None
                )
                active_trace_id = get_trace_id() or delivery_id or "-"

                http_client, redis_client, session_factory = await self._ensure_pools(
                    active_settings
                )
                if session_factory is not None and delivery_id:
                    try:
                        sa_mod = _resolve_lazy("sa")
                        webhook_event_cls = _resolve_lazy("WebhookEvent")
                        async with session_factory() as idemp_session:
                            evt_status = await idemp_session.scalar(
                                sa_mod.select(webhook_event_cls.status).where(
                                    webhook_event_cls.delivery_id == delivery_id
                                )
                            )
                        if evt_status == "processed":
                            logger.info(
                                "worker_pr_delivery_already_processed",
                                trace_id=active_trace_id,
                                repo=repo_full_name,
                                pr_number=pr_number,
                                head_sha=head_sha,
                            )
                            return {"status": "completed", "trace_id": active_trace_id}
                    except Exception as exc:
                        logger.warning(
                            "worker_delivery_idempotency_check_failed",
                            trace_id=active_trace_id,
                            error_type=type(exc).__name__,
                        )

                entry_superseded = False
                if redis_client is not None:
                    try:
                        await AsyncSupersedeLock(redis_client).ensure_active(
                            repo_id,
                            pr_number,
                            head_sha,
                            stage="entry",
                        )
                    except PRSupersededError:
                        entry_superseded = True

                auth_provider = await self._ensure_auth_provider(
                    active_settings,
                    http_client=http_client,
                    redis_client=redis_client,
                )
                with _resolve_lazy("bind_pr_sla_deadline")(
                    active_settings.pr_review_sla_budget_seconds
                ):
                    store: QdrantZeroCodeStore | None = None
                    embedder: GeminiEmbedder | None = None
                    rag_degraded = False
                    llm_factory: LLMFactory | None = None
                    if not entry_superseded:
                        try:
                            store, embedder = await self._ensure_pr_rag_pools(active_settings)
                        except Exception as rag_exc:
                            rag_degraded = True
                            logger.warning(
                                "worker_pr_rag_pools_degraded",
                                trace_id=get_trace_id() or "-",
                                error_type=type(rag_exc).__name__,
                            )
                        if active_settings.has_active_llm_api_key:
                            llm_factory = await self._ensure_llm_factory(active_settings)
                    return await run_pr_webhook_task(
                        payload,
                        settings=active_settings,
                        http_client=http_client,
                        session_factory=session_factory,
                        redis_client=redis_client,
                        qdrant_store=store,
                        embedder=embedder,
                        rag_degraded=rag_degraded,
                        llm_factory=llm_factory,
                        auth_provider=auth_provider,
                        is_final_attempt=is_final_attempt,
                    )
            return await run_pr_webhook_task(
                payload,
                settings=active_settings,
                is_final_attempt=is_final_attempt,
            )

        return self.run_coro(_dispatch())

    def run_push_webhook_task_sync(
        self,
        payload: Mapping[str, Any],
        *,
        settings: Settings | None = None,
        is_final_attempt: bool = False,
    ) -> dict[str, str]:
        async def _dispatch() -> dict[str, str]:
            active_settings = settings if settings is not None else get_settings()
            coords = _resolve_lazy("extract_push_coords")(payload)
            has_creds = bool(_resolve_lazy("has_indexing_credentials")(active_settings))
            if coords is not None and (
                _resolve_lazy("can_run_live_push_sync")(active_settings)
                or active_settings.app_env == "production"
            ):
                http_client, redis_client, session_factory = await self._ensure_pools(
                    active_settings
                )
                store: QdrantZeroCodeStore | None = None
                embedder: GeminiEmbedder | None = None
                if has_creds:
                    store, embedder = await self._ensure_rag_pools(active_settings)
                return cast(
                    dict[str, str],
                    await _resolve_lazy("run_push_webhook_task")(
                        payload,
                        settings=active_settings,
                        http_client=http_client,
                        session_factory=session_factory,
                        redis_client=redis_client,
                        store=store,
                        embedder=embedder,
                        is_final_attempt=is_final_attempt,
                    ),
                )
            return cast(
                dict[str, str],
                await _resolve_lazy("run_push_webhook_task")(
                    payload,
                    settings=active_settings,
                    is_final_attempt=is_final_attempt,
                ),
            )

        return self.run_coro(_dispatch())

    def run_pr_merged_webhook_task_sync(
        self,
        payload: Mapping[str, Any],
        *,
        settings: Settings | None = None,
        is_final_attempt: bool = False,
    ) -> dict[str, str]:
        async def _dispatch() -> dict[str, str]:
            active_settings = settings if settings is not None else get_settings()
            if (
                _resolve_lazy("has_github_credentials")(active_settings)
                or active_settings.app_env == "production"
            ):
                http_client, redis_client, session_factory = await self._ensure_pools(
                    active_settings
                )
                auth_provider = await self._ensure_auth_provider(
                    active_settings,
                    http_client=http_client,
                    redis_client=redis_client,
                )
                return await run_pr_merged_webhook_task(
                    payload,
                    settings=active_settings,
                    http_client=http_client,
                    session_factory=session_factory,
                    auth_provider=auth_provider,
                    is_final_attempt=is_final_attempt,
                )
            return await run_pr_merged_webhook_task(
                payload,
                settings=active_settings,
                is_final_attempt=is_final_attempt,
            )

        return self.run_coro(_dispatch())


_WORKER_RUNTIME = _WorkerAsyncRuntime()
atexit.register(_WORKER_RUNTIME.shutdown)


async def run_pr_webhook_task(
    payload: Mapping[str, Any],
    *,
    settings: Settings | None = None,
    http_client: httpx.AsyncClient | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    redis_client: redis_async.Redis | None = None,
    qdrant_store: QdrantZeroCodeStore | None = None,
    embedder: GeminiEmbedder | None = None,
    rag_degraded: bool = False,
    llm_factory: LLMFactory | None = None,
    auth_provider: GitHubAuthProvider | None = None,
    api_base_url: str = "https://api.github.com",
    is_final_attempt: bool = False,
) -> dict[str, str]:
    """Execute Sprint 3 AI PR review when active LLM credentials exist, else Week 1 runner."""
    active_settings = settings if settings is not None else get_settings()
    coords = _resolve_lazy("extract_pr_coords")(payload)
    repo_full_name = payload.get("repo_full_name")
    has_repo_slug = isinstance(repo_full_name, str) and bool(repo_full_name.strip())
    has_creds = bool(_resolve_lazy("has_github_credentials")(active_settings))
    if coords is not None and has_repo_slug and has_creds:
        if active_settings.has_active_llm_api_key or llm_factory is not None:
            sprint3_runner = _resolve_lazy("Sprint3PRReviewRunner")(
                settings=active_settings,
                http_client=http_client,
                session_factory=session_factory,
                redis_client=redis_client,
                qdrant_store=qdrant_store,
                embedder=embedder,
                rag_degraded=rag_degraded,
                llm_factory=llm_factory,
                auth_provider=auth_provider,
                api_base_url=api_base_url,
            )
            return cast(
                dict[str, str],
                await sprint3_runner.execute(payload, is_final_attempt=is_final_attempt),
            )
        runner = _resolve_lazy("Week1PRReviewRunner")(
            settings=active_settings,
            http_client=http_client,
            session_factory=session_factory,
            redis_client=redis_client,
            auth_provider=auth_provider,
            api_base_url=api_base_url,
        )
        return cast(
            dict[str, str],
            await runner.execute(payload, is_final_attempt=is_final_attempt),
        )

    if (
        coords is not None
        and has_repo_slug
        and active_settings.app_env == "production"
        and not has_creds
    ):
        raise _resolve_lazy("GitHubAuthConfigError")(
            "GitHub App credentials are required in production worker mode."
        )

    return await execute_pr_review_lifecycle(
        payload,
        settings=active_settings,
        check_entry_supersede=False,
    )


_TASK_SETTINGS = get_settings()


def _is_final_attempt(task_obj: Any) -> bool:
    req = getattr(task_obj, "request", None)
    is_worker_delivery = not bool(getattr(req, "called_directly", True)) and bool(
        getattr(req, "id", None)
    )
    current_retries = int(getattr(req, "retries", 0) or 0)
    return (not is_worker_delivery) or (current_retries >= MAX_TASK_RETRIES)


@_typed_task(
    celery_app,
    name="codesight.webhook.handle_pr_event",
    soft_time_limit=_TASK_SETTINGS.pr_task_soft_time_limit_seconds,
    time_limit=_TASK_SETTINGS.pr_task_hard_time_limit_seconds,
)
def handle_pr_event(payload: dict[str, Any]) -> dict[str, str]:
    """Handle pull_request webhook events through the Day 3-6 Supersede + Review spine."""
    trace_id = get_trace_id() or "-"
    active_settings = get_settings()
    coords = _resolve_lazy("extract_pr_coords")(payload)
    repo_full_name = payload.get("repo_full_name")
    has_repo_slug = isinstance(repo_full_name, str) and bool(repo_full_name.strip())

    # In configured live mode, delegate entry-supersede to pooled async runner so DB audit
    # ('superseded' / 'processed') is recorded without opening per-task sync Redis sockets.
    if (
        coords is not None
        and has_repo_slug
        and _resolve_lazy("has_github_credentials")(active_settings)
    ):
        return _WORKER_RUNTIME.run_pr_webhook_task_sync(
            payload,
            settings=active_settings,
            is_final_attempt=_is_final_attempt(handle_pr_event),
        )

    if is_pr_event_superseded(payload):
        logger.info(
            "webhook_pr_superseded",
            trace_id=trace_id,
            repo=str(payload.get("repo_full_name", "")),
            pr_number=payload.get("pr_number"),
            head_sha=str(payload.get("head_sha", "")),
        )
        return {"status": "superseded", "trace_id": trace_id}
    return _WORKER_RUNTIME.run_pr_webhook_task_sync(payload, settings=active_settings)


def _dispatch_push_task(task_obj: Any, payload: dict[str, Any]) -> dict[str, str]:
    trace_id = get_trace_id() or "-"
    active_settings = get_settings()
    coords = _resolve_lazy("extract_push_coords")(payload)
    if coords is not None and (
        _resolve_lazy("can_run_live_push_sync")(active_settings)
        or active_settings.app_env == "production"
    ):
        return _WORKER_RUNTIME.run_push_webhook_task_sync(
            payload,
            settings=active_settings,
            is_final_attempt=_is_final_attempt(task_obj),
        )

    _resolve_lazy("log_push_stub_fallback")(payload, settings=active_settings, trace_id=trace_id)
    return {"status": "accepted", "trace_id": trace_id}


_PUSH_TASK_SETTINGS = _TASK_SETTINGS


@_typed_task(
    celery_app,
    name="codesight.webhook.handle_push_event",
    soft_time_limit=_PUSH_TASK_SETTINGS.index_task_soft_time_limit_seconds,
    time_limit=_PUSH_TASK_SETTINGS.index_task_hard_time_limit_seconds,
)
def handle_push_event(payload: dict[str, Any]) -> dict[str, str]:
    """Handle default-branch push webhook events via FR-07 IncrementalBranchSyncer."""
    return _dispatch_push_task(handle_push_event, payload)


@_typed_task(
    celery_app,
    name="codesight.indexing.sync_default_branch",
    soft_time_limit=_PUSH_TASK_SETTINGS.index_task_soft_time_limit_seconds,
    time_limit=_PUSH_TASK_SETTINGS.index_task_hard_time_limit_seconds,
)
def sync_default_branch(payload: dict[str, Any]) -> dict[str, str]:
    """Named Celery entrypoint for incremental default-branch Qdrant synchronization."""
    return _dispatch_push_task(sync_default_branch, payload)


async def run_pr_merged_webhook_task(
    payload: Mapping[str, Any],
    *,
    settings: Settings | None = None,
    http_client: httpx.AsyncClient | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    auth_provider: GitHubAuthProvider | None = None,
    is_final_attempt: bool = False,
    in_memory_sources: Mapping[str, str | bytes] | None = None,
    head_in_memory_sources: Mapping[str, str | bytes] | None = None,
) -> dict[str, str]:
    """Evaluate merged PR suggestions in RAM and mark accepted_on_merge flags."""
    active_settings = settings if settings is not None else get_settings()
    trace_id = get_trace_id() or "-"

    try:
        parsed = PRMergedWebhookDispatchPayload.model_validate(payload)
    except ValidationError:
        logger.warning("pr_merged_invalid_payload", trace_id=trace_id)
        return {"status": "ignored", "trace_id": trace_id}

    repo_slug = parsed.repo_full_name.strip()
    if not repo_slug:
        logger.warning("pr_merged_invalid_payload", trace_id=trace_id)
        return {"status": "ignored", "trace_id": trace_id}
    try:
        repo_uuid = uuid.UUID(parsed.repo_id)
    except ValueError:
        logger.warning("pr_merged_invalid_repo_id", trace_id=trace_id)
        return {"status": "ignored", "trace_id": trace_id}

    delivery_id = (
        parsed.delivery_id.strip() if parsed.delivery_id and parsed.delivery_id.strip() else None
    )

    async def _mark_webhook_failed(sf: async_sessionmaker[AsyncSession]) -> None:
        if not delivery_id:
            return
        try:
            sa_mod = _resolve_lazy("sa")
            webhook_event_cls = _resolve_lazy("WebhookEvent")
            async with sf() as fail_session:
                await fail_session.execute(
                    sa_mod.update(webhook_event_cls)
                    .where(
                        webhook_event_cls.delivery_id == delivery_id,
                        webhook_event_cls.status != "processed",
                    )
                    .values(status="failed")
                )
                await fail_session.commit()
        except Exception:
            logger.warning(
                "pr_merged_mark_failed_error",
                trace_id=trace_id,
                delivery_id=delivery_id,
            )

    if (
        active_settings.app_env == "production"
        and auth_provider is None
        and not _resolve_lazy("has_github_credentials")(active_settings)
    ):
        if session_factory is not None:
            await _mark_webhook_failed(session_factory)
        raise _resolve_lazy("GitHubAuthConfigError")(
            "GitHub App credentials are required in production worker mode."
        )

    merge_commit_sha = (
        parsed.merge_commit_sha.strip()
        if parsed.merge_commit_sha and parsed.merge_commit_sha.strip()
        else None
    )
    base_ref = (parsed.base_ref or parsed.default_branch or "main").strip() or "main"
    pr_head_sha = (
        parsed.pr_head_sha.strip() if parsed.pr_head_sha and parsed.pr_head_sha.strip() else None
    )

    owned_engine: AsyncEngine | None = None
    owned_client: httpx.AsyncClient | None = None
    active_session_factory = session_factory
    active_http = http_client
    try:
        if active_session_factory is None:
            owned_engine = cast(
                "AsyncEngine",
                _resolve_lazy("create_db_engine")(active_settings),
            )
            active_session_factory = cast(
                "async_sessionmaker[AsyncSession]",
                _resolve_lazy("create_session_factory")(owned_engine),
            )
        if active_http is None:
            owned_client = cast(
                httpx.AsyncClient,
                _resolve_lazy("build_http2_client")(timeout=15.0),
            )
            active_http = owned_client

        fetcher = _resolve_lazy("GitHubBlobFetcher")(
            auth_provider,
            http_client=active_http,
            allow_public_fallback=active_settings.app_env != "production",
        )
        tracker = _resolve_lazy("SuggestionAcceptanceTracker")(active_session_factory, fetcher)
        try:
            summary = await tracker.track_merged_pr(
                repo_id=repo_uuid,
                repo_full_name=repo_slug,
                pr_number=parsed.pr_number,
                merge_commit_sha=merge_commit_sha,
                base_ref=base_ref,
                pr_head_sha=pr_head_sha,
                is_final_attempt=is_final_attempt,
                installation_id=parsed.installation_id,
                delivery_id=delivery_id,
                in_memory_sources=in_memory_sources,
                head_in_memory_sources=head_in_memory_sources,
            )
        except asyncio.CancelledError:
            if is_final_attempt:
                await _mark_webhook_failed(active_session_factory)
            raise
        except Exception as exc:
            retryable, _ = cast(
                tuple[bool, float | None],
                _resolve_lazy("classify_retryable_exception")(exc),
            )
            if is_final_attempt or not retryable:
                await _mark_webhook_failed(active_session_factory)
            raise
        return {
            "status": summary.status,
            "trace_id": trace_id,
            "evaluated": str(summary.evaluated_count),
            "accepted": str(summary.accepted_count),
        }
    finally:
        if owned_client is not None:
            await owned_client.aclose()
        if owned_engine is not None:
            await owned_engine.dispose()


@_typed_task(
    celery_app,
    name="codesight.webhook.handle_pr_merged",
    soft_time_limit=_TASK_SETTINGS.pr_task_soft_time_limit_seconds,
    time_limit=_TASK_SETTINGS.pr_task_hard_time_limit_seconds,
)
def handle_pr_merged(payload: dict[str, Any]) -> dict[str, str]:
    """Handle pull_request.closed (merged=true) webhook events for acceptance tracking."""
    active_settings = get_settings()
    return _WORKER_RUNTIME.run_pr_merged_webhook_task_sync(
        payload,
        settings=active_settings,
        is_final_attempt=_is_final_attempt(handle_pr_merged),
    )


__all__ = [
    "MAX_TASK_RETRIES",
    "RETRY_BASE_SECONDS",
    "RETRY_CAP_SECONDS",
    "TASK_HARD_TIME_LIMIT_SECONDS",
    "TASK_SOFT_TIME_LIMIT_SECONDS",
    "CodeSightTask",
    "PRMergedWebhookDispatchPayload",
    "PRReviewLifecycleContext",
    "celery_app",
    "classify_retryable_exception",
    "compute_retry_countdown",
    "create_celery_app",
    "execute_pr_review_lifecycle",
    "handle_pr_event",
    "handle_pr_merged",
    "handle_push_event",
    "inject_trace_id_header",
    "is_pr_event_superseded",
    "on_task_postrun",
    "on_task_prerun",
    "on_worker_process_init",
    "on_worker_process_shutdown",
    "ping",
    "redis_async",
    "redis_sync",
    "run_pr_merged_webhook_task",
    "run_pr_webhook_task",
    "sync_default_branch",
]
