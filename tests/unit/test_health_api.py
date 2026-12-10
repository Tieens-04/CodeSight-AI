"""Unit tests for FastAPI gateway, TraceIdMiddleware, and concurrent /health probes."""

import asyncio
import time
from collections.abc import MutableMapping
from typing import Any

import httpx
import pytest
import sqlalchemy.exc as sa_exc
from pydantic import SecretStr

from codesight.api.health import (
    DEFAULT_PROBES,
    probe_postgres,
    probe_qdrant,
    probe_redis,
    run_health_checks,
)
from codesight.api.main import TraceIdMiddleware, create_app
from codesight.core.config import Settings
from codesight.core.logging import clear_trace_context, get_trace_id


async def _ok_probe(_: Settings) -> None:
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_health_ok_and_trace_header_precedence() -> None:
    clear_trace_context()
    settings = Settings(_env_file=None)
    app = create_app(
        settings=settings,
        probes={"postgres": _ok_probe, "redis": _ok_probe, "qdrant": _ok_probe},
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp_gh = await client.get("/health", headers={"X-GitHub-Delivery": "delivery-guid-99"})
        resp_req = await client.get(
            "/health",
            headers={"X-Request-ID": "req-1", "X-GitHub-Delivery": "delivery-2"},
        )
        resp_trace = await client.get(
            "/health",
            headers={
                "X-Trace-ID": "trace-top",
                "X-Request-ID": "req-1",
                "X-GitHub-Delivery": "delivery-2",
            },
        )

    assert resp_gh.status_code == 200
    assert resp_gh.headers["x-trace-id"] == "delivery-guid-99"
    body = resp_gh.json()
    assert body["status"] == "ok"
    assert body["trace_id"] == "delivery-guid-99"
    assert set(body["checks"].keys()) == {"postgres", "redis", "qdrant"}
    assert resp_req.headers["x-trace-id"] == "req-1"
    assert resp_trace.headers["x-trace-id"] == "trace-top"
    assert get_trace_id() is None


@pytest.mark.asyncio
async def test_health_degraded_503_on_timeout_and_scrubs_secrets() -> None:
    secret_pw = "super_secret_pg_pw"
    settings = Settings(
        _env_file=None,
        postgres_password=SecretStr(secret_pw),
        health_timeout_seconds=0.05,
    )

    async def _slow_probe(_: Settings) -> None:
        await asyncio.sleep(0.5)

    async def _leaky_probe(s: Settings) -> None:
        raise ConnectionError(f"failed connecting to {s.postgres_dsn}")

    app = create_app(
        settings=settings,
        probes={"postgres": _leaky_probe, "redis": _slow_probe, "qdrant": _ok_probe},
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/health", headers={"X-Trace-ID": "bad\r\nheader"})

    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["checks"]["postgres"]["status"] == "down"
    assert body["checks"]["postgres"]["detail"] == "ConnectionError"
    assert secret_pw not in (body["checks"]["postgres"]["detail"] or "")
    assert body["checks"]["redis"]["status"] == "down"
    assert body["checks"]["redis"]["detail"] == "TimeoutError"
    assert body["checks"]["qdrant"]["status"] == "up"
    assert len(resp.headers["x-trace-id"]) == 32
    assert resp.headers["x-trace-id"].isalnum()
    assert get_trace_id() is None


@pytest.mark.asyncio
async def test_middleware_clears_trace_context_when_route_raises() -> None:
    app = create_app(
        settings=Settings(_env_file=None),
        probes={"postgres": _ok_probe, "redis": _ok_probe, "qdrant": _ok_probe},
    )

    @app.get("/boom")
    async def _boom() -> None:
        assert get_trace_id() == "req-boom-1"
        raise RuntimeError("kaboom")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/boom", headers={"X-Request-ID": "req-boom-1"})

    assert resp.status_code == 500
    assert get_trace_id() is None


@pytest.mark.asyncio
async def test_middleware_passes_through_non_http_scope() -> None:
    seen_types: list[str] = []

    async def _inner_app(scope: Any, receive: Any, send: Any) -> None:
        seen_types.append(scope["type"])

    middleware = TraceIdMiddleware(_inner_app)

    async def _noop_receive() -> dict[str, str]:
        return {"type": "lifespan.startup"}

    async def _noop_send(_: Any) -> None:
        return None

    await middleware({"type": "lifespan"}, _noop_receive, _noop_send)
    assert seen_types == ["lifespan"]
    assert get_trace_id() is None


@pytest.mark.asyncio
async def test_default_probes_execute_expected_client_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(_env_file=None)
    calls: list[str] = []

    class _FakePgConn:
        async def fetchval(self, query: str) -> int:
            calls.append(f"pg:{query}")
            return 1

        async def close(self, *, timeout: float | None = None) -> None:  # noqa: ASYNC109
            del timeout
            calls.append("pg:close")

        def terminate(self) -> None:
            calls.append("pg:terminate")

    async def _fake_pg_connect(**kwargs: Any) -> _FakePgConn:
        assert kwargs["dsn"] == settings.postgres_dsn
        assert kwargs["timeout"] == settings.health_timeout_seconds
        return _FakePgConn()

    class _FakeRedis:
        async def ping(self) -> bool:
            calls.append("redis:ping")
            return True

        async def aclose(self) -> None:
            calls.append("redis:close")

    def _fake_redis_from_url(
        url: str,
        *,
        socket_timeout: float,
        socket_connect_timeout: float | None = None,
    ) -> _FakeRedis:
        assert url == settings.redis_url
        assert socket_timeout == settings.health_timeout_seconds
        if socket_connect_timeout is not None:
            assert socket_connect_timeout == settings.health_timeout_seconds
        return _FakeRedis()

    class _FakeResponse:
        def raise_for_status(self) -> None:
            calls.append("qdrant:status_ok")

    class _FakeHttpClient:
        def __init__(self, *, timeout: float) -> None:
            assert timeout == settings.health_timeout_seconds

        async def __aenter__(self) -> "_FakeHttpClient":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def get(self, url: str) -> _FakeResponse:
            calls.append(f"qdrant:{url}")
            return _FakeResponse()

    monkeypatch.setattr("codesight.api.health.asyncpg.connect", _fake_pg_connect)
    monkeypatch.setattr("codesight.api.health.redis_async.from_url", _fake_redis_from_url)
    monkeypatch.setattr("codesight.api.health.httpx.AsyncClient", _FakeHttpClient)

    await probe_postgres(settings)
    await probe_redis(settings)
    await probe_qdrant(settings)

    assert calls == [
        "pg:SELECT 1",
        "pg:close",
        "redis:ping",
        "redis:close",
        f"qdrant:{settings.qdrant_http_url}/readyz",
        "qdrant:status_ok",
    ]


@pytest.mark.asyncio
async def test_radar_empty_query_params_and_validation_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codesight.api.routes.radar import RadarMetricsResponse, RadarSummaryKPIs

    captured_filters: list[tuple[str | None, int | None]] = []

    async def _fake_query_radar_metrics(
        session_factory: Any,
        settings: Settings,
        *,
        repo: str | None,
        days: int | None,
    ) -> RadarMetricsResponse:
        del session_factory, settings
        captured_filters.append((repo, days))
        return RadarMetricsResponse(
            filters_repo=repo.strip() if isinstance(repo, str) and repo.strip() else None,
            filters_days=days,
            available_repos=["Tieens-04/CodeSight-AI"],
            kpis=RadarSummaryKPIs(total_reviews=0),
            trend=[],
            hotspots=[],
            recent_prs=[],
            benchmark=None,
        )

    monkeypatch.setattr(
        "codesight.api.routes.radar._query_radar_metrics", _fake_query_radar_metrics
    )

    app_with_db = create_app(
        settings=Settings(_env_file=None),
        probes={"postgres": _ok_probe, "redis": _ok_probe, "qdrant": _ok_probe},
        session_factory=object(),  # type: ignore[arg-type]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_with_db),
        base_url="http://test",
    ) as client:
        r_api_empty = await client.get("/api/v1/metrics/radar", params={"repo": "", "days": ""})
        assert r_api_empty.status_code == 200
        assert r_api_empty.json()["filters_repo"] is None
        assert r_api_empty.json()["filters_days"] is None

        r_html_empty = await client.get("/radar", params={"repo": "", "days": ""})
        assert r_html_empty.status_code == 200
        assert "Technical Debt Radar" in r_html_empty.text

        for bad_days in ("0", "abc", "3651"):
            r_api_bad = await client.get("/api/v1/metrics/radar", params={"days": bad_days})
            r_html_bad = await client.get("/radar", params={"days": bad_days})
            assert r_api_bad.status_code == 422
            assert r_html_bad.status_code == 422

    assert captured_filters == [("", None), ("", None)]


@pytest.mark.asyncio
async def test_probe_postgres_hanging_close_terminates_within_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(_env_file=None, health_timeout_seconds=0.05)
    terminated = False
    observed_close_timeouts: list[float | None] = []

    class _HangingPgConn:
        async def fetchval(self, query: str) -> int:
            del query
            await asyncio.sleep(5.0)
            return 1  # pragma: no cover

        async def close(self, *, timeout: float | None = None) -> None:  # noqa: ASYNC109
            observed_close_timeouts.append(timeout)
            await asyncio.sleep(5.0)

        def terminate(self) -> None:
            nonlocal terminated
            terminated = True

    async def _fake_connect(**kwargs: Any) -> _HangingPgConn:
        del kwargs
        return _HangingPgConn()

    monkeypatch.setattr("codesight.api.health.asyncpg.connect", _fake_connect)

    app = create_app(
        settings=settings,
        probes={"postgres": probe_postgres, "redis": _ok_probe, "qdrant": _ok_probe},
    )
    started = time.perf_counter()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp = await client.get("/health")
    elapsed = time.perf_counter() - started

    assert elapsed < 0.5
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["checks"]["postgres"]["status"] == "down"
    assert body["checks"]["postgres"]["detail"] == "TimeoutError"
    assert terminated is True
    assert observed_close_timeouts and observed_close_timeouts[0] is not None
    assert observed_close_timeouts[0] <= 0.05


@pytest.mark.asyncio
async def test_sqlalchemy_error_handler_returns_503_json_with_trace_id_and_no_dsn_leak() -> None:
    class _FailingSession:
        async def __aenter__(self) -> "_FailingSession":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
            raise sa_exc.OperationalError(
                "SELECT 1",
                {},
                Exception("postgresql://user:super_secret_pw@db:5433/app"),
            )

    def _failing_session_factory() -> _FailingSession:
        return _FailingSession()

    app = create_app(
        settings=Settings(_env_file=None),
        probes={"postgres": _ok_probe, "redis": _ok_probe, "qdrant": _ok_probe},
        session_factory=_failing_session_factory,  # type: ignore[arg-type]
    )

    @app.get("/db-boom")
    async def _db_boom() -> None:
        raise sa_exc.OperationalError(
            "SELECT 1",
            {},
            Exception("postgresql://user:super_secret_pw@db:5433/app"),
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        r_api = await client.get("/api/v1/metrics/radar", headers={"X-Trace-ID": "req-db-503"})
        r_radar = await client.get("/radar", headers={"X-Trace-ID": "req-radar-503"})
        r_route = await client.get("/db-boom", headers={"X-Request-ID": "req-route-503"})

    for resp, expected_trace_id in (
        (r_api, "req-db-503"),
        (r_radar, "req-radar-503"),
        (r_route, "req-route-503"),
    ):
        assert resp.status_code == 503
        assert resp.headers["x-trace-id"] == expected_trace_id
        assert resp.json() == {
            "detail": "Database service temporarily unavailable.",
            "trace_id": expected_trace_id,
        }
        assert "super_secret_pw" not in resp.text
        assert "postgresql://" not in resp.text
    assert get_trace_id() is None


@pytest.mark.asyncio
async def test_middleware_500_json_trace_id_and_reraise_after_start() -> None:
    app = create_app(
        settings=Settings(_env_file=None),
        probes={"postgres": _ok_probe, "redis": _ok_probe, "qdrant": _ok_probe},
    )

    @app.get("/boom-json")
    async def _boom_json() -> None:
        assert get_trace_id() == "req-boom-1"
        raise RuntimeError("secret_internal_detail")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp = await client.get("/boom-json", headers={"X-Request-ID": "req-boom-1"})

    assert resp.status_code == 500
    assert resp.headers["x-trace-id"] == "req-boom-1"
    assert resp.json() == {"detail": "Internal server error.", "trace_id": "req-boom-1"}
    assert "secret_internal_detail" not in resp.text
    assert get_trace_id() is None

    async def _midstream_fail_app(scope: Any, receive: Any, send: Any) -> None:
        del scope, receive
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("midstream_failure")

    middleware = TraceIdMiddleware(_midstream_fail_app)
    sent_messages: list[MutableMapping[str, Any]] = []

    async def _noop_receive() -> dict[str, str]:
        return {"type": "http.request"}

    async def _capture_send(message: MutableMapping[str, Any]) -> None:
        sent_messages.append(message)

    with pytest.raises(RuntimeError, match="midstream_failure"):
        await middleware({"type": "http", "headers": []}, _noop_receive, _capture_send)
    assert len(sent_messages) == 1
    assert get_trace_id() is None


@pytest.mark.asyncio
async def test_run_health_checks_pooled_engine_and_redis_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(_env_file=None, health_timeout_seconds=0.5)
    monkeypatch.setitem(DEFAULT_PROBES, "qdrant", _ok_probe)
    executed_queries: list[str] = []

    class _FakeConn:
        def __init__(self, *, should_fail: bool) -> None:
            self._should_fail = should_fail

        async def __aenter__(self) -> "_FakeConn":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, stmt: Any) -> int:
            executed_queries.append(str(stmt))
            if self._should_fail:
                raise OSError("pg pooled down")
            return 1

    class _FakeEngine:
        def __init__(self, *, should_fail: bool = False) -> None:
            self._should_fail = should_fail

        def connect(self) -> _FakeConn:
            return _FakeConn(should_fail=self._should_fail)

    class _FakeRedis:
        def __init__(self, *, should_fail: bool = False) -> None:
            self._should_fail = should_fail
            self.ping_count = 0

        async def ping(self) -> bool:
            self.ping_count += 1
            if self._should_fail:
                raise ConnectionError("redis pooled down")
            return True

    ok_redis = _FakeRedis()
    ok_res = await run_health_checks(
        settings,
        db_engine=_FakeEngine(),  # type: ignore[arg-type]
        redis_client=ok_redis,  # type: ignore[arg-type]
    )
    assert ok_res.status == "ok"
    assert ok_res.checks["postgres"].status == "up"
    assert ok_res.checks["redis"].status == "up"
    assert ok_res.checks["qdrant"].status == "up"
    assert executed_queries == ["SELECT 1"]
    assert ok_redis.ping_count == 1

    fail_res = await run_health_checks(
        settings,
        db_engine=_FakeEngine(should_fail=True),  # type: ignore[arg-type]
        redis_client=_FakeRedis(should_fail=True),  # type: ignore[arg-type]
    )
    assert fail_res.status == "degraded"
    assert fail_res.checks["postgres"].status == "down"
    assert fail_res.checks["postgres"].detail == "OSError"
    assert fail_res.checks["redis"].status == "down"
    assert fail_res.checks["redis"].detail == "ConnectionError"
