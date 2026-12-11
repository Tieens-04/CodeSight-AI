"""FastAPI gateway application and pure ASGI TraceIdMiddleware."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import redis.asyncio as redis_async
import sqlalchemy.exc as sa_exc
import structlog
from fastapi import FastAPI, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from codesight import __version__
from codesight.api.health import HealthProbe, HealthResponse, run_health_checks
from codesight.api.routes.radar import router as radar_router
from codesight.api.routes.webhooks import (
    CeleryWebhookDispatcher,
    WebhookDispatcher,
)
from codesight.api.routes.webhooks import (
    router as webhooks_router,
)
from codesight.core.config import Settings, get_settings
from codesight.core.errors import DatabaseUnavailableError
from codesight.core.logging import (
    bind_trace_id,
    clear_trace_context,
    configure_logging,
    get_trace_id,
)
from codesight.db.session import create_db_engine, create_session_factory
from codesight.worker.celery_app import create_celery_app

_TRACE_HEADER_PRIORITY: tuple[bytes, ...] = (
    b"x-trace-id",
    b"x-request-id",
    b"x-github-delivery",
)
_STATIC_DIR = Path(__file__).resolve().parent / "static"

logger = structlog.get_logger("codesight.api")


class TraceIdMiddleware:
    """Pure ASGI middleware extracting, binding, and cleaning up request trace_id."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers_map: dict[bytes, bytes] = {}
        for raw_key, raw_value in scope.get("headers", ()):
            lowered = raw_key.lower()
            if lowered not in headers_map:
                headers_map[lowered] = raw_value

        candidate: str | None = None
        for key in _TRACE_HEADER_PRIORITY:
            if key in headers_map:
                candidate = headers_map[key].decode("latin-1")
                break

        trace_id = bind_trace_id(candidate)
        response_status = status.HTTP_500_INTERNAL_SERVER_ERROR
        response_started = False
        started = time.perf_counter()

        async def send_with_trace_id(message: Message) -> None:
            nonlocal response_status, response_started
            if message["type"] == "http.response.start":
                response_started = True
                response_status = int(message["status"])
                raw_headers = [
                    (k, v) for k, v in message.get("headers", ()) if k.lower() != b"x-trace-id"
                ]
                raw_headers.append((b"x-trace-id", trace_id.encode("ascii")))
                message["headers"] = raw_headers
            await send(message)

        try:
            await self.app(scope, receive, send_with_trace_id)
        except Exception as exc:
            logger.error(
                "http_request_unhandled_error",
                method=scope.get("method", ""),
                path=scope.get("path", ""),
                error_type=type(exc).__name__,
            )
            if response_started:
                raise
            error_response = JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"detail": "Internal server error.", "trace_id": trace_id},
            )
            await error_response(scope, receive, send_with_trace_id)
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
            logger.info(
                "http_request_completed",
                method=scope.get("method", ""),
                path=scope.get("path", ""),
                status_code=response_status,
                duration_ms=duration_ms,
            )
            clear_trace_context()


def create_app(
    settings: Settings | None = None,
    probes: Mapping[str, HealthProbe] | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    webhook_dispatcher: WebhookDispatcher | None = None,
) -> FastAPI:
    """Create and configure the CodeSight-AI FastAPI application."""
    active_settings = settings if settings is not None else get_settings()
    configure_logging(level=active_settings.log_level, service_name="codesight-api")

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        engine = None
        redis_client: redis_async.Redis | None = None
        if session_factory is None:
            engine = create_db_engine(active_settings)
            app_instance.state.db_engine = engine
            app_instance.state.session_factory = create_session_factory(engine)
        else:
            app_instance.state.db_engine = None
            app_instance.state.session_factory = session_factory

        if webhook_dispatcher is None:
            redis_client = redis_async.from_url(
                active_settings.redis_url,
                decode_responses=True,
                socket_timeout=active_settings.health_timeout_seconds,
                socket_connect_timeout=active_settings.health_timeout_seconds,
            )
            app_instance.state.redis_client = redis_client
            app_instance.state.webhook_dispatcher = CeleryWebhookDispatcher(
                app=create_celery_app(active_settings),
                redis_client=redis_client,
            )

        try:
            yield
        finally:
            try:
                if redis_client is not None:
                    await redis_client.aclose()
            finally:
                if engine is not None:
                    await engine.dispose()

    application = FastAPI(
        title="CodeSight-AI Gateway",
        version=__version__,
        lifespan=lifespan,
    )
    application.state.settings = active_settings
    application.state.db_engine = None
    application.state.redis_client = None
    application.state.session_factory = session_factory
    application.state.webhook_dispatcher = (
        webhook_dispatcher if webhook_dispatcher is not None else CeleryWebhookDispatcher()
    )
    application.add_middleware(TraceIdMiddleware)

    @application.exception_handler(sa_exc.SQLAlchemyError)
    @application.exception_handler(asyncpg.PostgresError)
    @application.exception_handler(asyncpg.InterfaceError)
    @application.exception_handler(DatabaseUnavailableError)
    async def _handle_database_error(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "database_request_failed",
            method=request.method,
            path=request.url.path,
            error_type=type(exc).__name__,
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "detail": "Database service temporarily unavailable.",
                "trace_id": get_trace_id() or "-",
            },
        )

    application.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    application.include_router(webhooks_router)
    application.include_router(radar_router)

    @application.get("/health", response_model=HealthResponse)
    async def health_check(response: Response) -> HealthResponse:
        result = await run_health_checks(
            active_settings,
            probes=probes,
            db_engine=getattr(application.state, "db_engine", None),
            redis_client=getattr(application.state, "redis_client", None),
        )
        if result.status != "ok":
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return result

    return application


app: FastAPI = create_app()
