"""Docker integration tests for pooled GET /health across Postgres, Redis, and Qdrant."""

from __future__ import annotations

import socket

import httpx
import pytest

from codesight.api.main import create_app
from codesight.core.config import Settings


def _allocate_unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.integration
@pytest.mark.asyncio
async def test_health_endpoint_pooled_live_services_ok_and_degraded(
    isolated_postgres_dsn: str,
) -> None:
    db_name = isolated_postgres_dsn.rsplit("/", 1)[-1]
    base_settings = Settings()
    ok_settings = base_settings.model_copy(update={"postgres_db": db_name})

    ok_app = create_app(settings=ok_settings)
    async with ok_app.router.lifespan_context(ok_app):
        assert ok_app.state.db_engine is not None
        assert ok_app.state.redis_client is not None

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ok_app),
            base_url="http://test",
        ) as client:
            ok_resp = await client.get("/health", headers={"X-Request-ID": "int-health-ok"})

    assert ok_resp.status_code == 200
    ok_body = ok_resp.json()
    assert ok_body["status"] == "ok"
    assert ok_body["trace_id"] == "int-health-ok"
    assert ok_resp.headers["x-trace-id"] == "int-health-ok"
    assert ok_body["checks"]["postgres"]["status"] == "up"
    assert ok_body["checks"]["redis"]["status"] == "up"
    assert ok_body["checks"]["qdrant"]["status"] == "up"

    unused_qdrant_port = _allocate_unused_local_port()
    degraded_settings = ok_settings.model_copy(
        update={
            "qdrant_http_port": unused_qdrant_port,
            "health_timeout_seconds": 0.5,
        }
    )
    degraded_app = create_app(settings=degraded_settings)
    async with degraded_app.router.lifespan_context(degraded_app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=degraded_app),
            base_url="http://test",
        ) as client:
            deg_resp = await client.get("/health", headers={"X-Request-ID": "int-health-deg"})

    assert deg_resp.status_code == 503
    deg_body = deg_resp.json()
    assert deg_body["status"] == "degraded"
    assert deg_body["trace_id"] == "int-health-deg"
    assert deg_resp.headers["x-trace-id"] == "int-health-deg"
    assert deg_body["checks"]["postgres"]["status"] == "up"
    assert deg_body["checks"]["redis"]["status"] == "up"
    assert deg_body["checks"]["qdrant"]["status"] == "down"
