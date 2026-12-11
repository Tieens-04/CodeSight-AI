"""Unit tests for CeleryWebhookDispatcher, supersede stub tasks, and FastAPI lifespan."""

from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from pydantic import SecretStr

from codesight.api.main import create_app
from codesight.api.routes.webhooks import (
    CeleryWebhookDispatcher,
    PRMergedWebhookDispatchPayload,
    PRWebhookDispatchPayload,
    PushWebhookDispatchPayload,
)
from codesight.core.config import Settings
from codesight.core.logging import bind_trace_id, clear_trace_context
from codesight.worker.celery_app import (
    handle_pr_event,
    handle_push_event,
    is_pr_event_superseded,
)

TEST_WEBHOOK_SECRET = "super-secret-webhook-key-unit"


def _sign_body(raw_body: bytes, secret: str = TEST_WEBHOOK_SECRET) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _pr_payload(
    *,
    action: str = "opened",
    pr_number: int = 42,
    head_sha: str = "a1b2c3d4e5f6",
    repo_id: int = 9001,
    full_name: str = "Tieens-04/CodeSight-AI",
    default_branch: str = "main",
    installation_id: int = 555,
) -> dict[str, Any]:
    return {
        "action": action,
        "pull_request": {
            "number": pr_number,
            "head": {"sha": head_sha},
            "base": {"sha": "0000base"},
        },
        "repository": {
            "id": repo_id,
            "full_name": full_name,
            "default_branch": default_branch,
        },
        "installation": {"id": installation_id},
    }


class _SpyDispatcher:
    def __init__(self) -> None:
        self.pr_calls: list[PRWebhookDispatchPayload] = []
        self.pr_merged_calls: list[PRMergedWebhookDispatchPayload] = []
        self.push_calls: list[PushWebhookDispatchPayload] = []

    async def dispatch_pull_request(self, payload: PRWebhookDispatchPayload) -> str:
        self.pr_calls.append(payload)
        return f"task-pr-{len(self.pr_calls)}"

    async def dispatch_pull_request_merged(self, payload: PRMergedWebhookDispatchPayload) -> str:
        self.pr_merged_calls.append(payload)
        return f"task-pr-merged-{len(self.pr_merged_calls)}"

    async def dispatch_push(self, payload: PushWebhookDispatchPayload) -> str:
        self.push_calls.append(payload)
        return f"task-push-{len(self.push_calls)}"


@pytest.mark.asyncio
async def test_celery_dispatcher_and_stub_tasks_with_fake_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_trace_context()
    bind_trace_id("webhook-trace-999")
    try:
        sent: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        revoked: list[tuple[str, bool]] = []

        class _FakeControl:
            def revoke(self, task_id: str, *, terminate: bool = False) -> None:
                revoked.append((task_id, terminate))

        class _FakeCelery:
            def __init__(self) -> None:
                self.control = _FakeControl()

            def send_task(
                self,
                name: str,
                *,
                args: tuple[Any, ...] = (),
                kwargs: dict[str, Any] | None = None,
                headers: dict[str, Any] | None = None,
                countdown: int = 0,
            ) -> SimpleNamespace:
                sent.append(
                    (name, args, {"kwargs": kwargs, "headers": headers, "countdown": countdown})
                )
                return SimpleNamespace(id=f"celery-id-{len(sent)}")

        class _FakeRedisAsync:
            def __init__(self) -> None:
                self.store: dict[str, str] = {}

            async def get(self, key: str) -> str | None:
                return self.store.get(key)

            async def set(self, key: str, value: str, *, ex: int | None = None) -> bool:
                self.store[key] = value
                return True

            async def delete(self, key: str) -> int:
                return 1 if self.store.pop(key, None) is not None else 0

        fake_async_redis = _FakeRedisAsync()
        dispatcher = CeleryWebhookDispatcher(
            app=_FakeCelery(),
            redis_client=fake_async_redis,  # type: ignore[arg-type]
        )
        pr_task_id = await dispatcher.dispatch_pull_request(
            PRWebhookDispatchPayload(
                delivery_id="webhook-trace-999",
                repo_id="repo-uuid-1",
                github_repo_id=1,
                repo_full_name="org/repo",
                default_branch="main",
                installation_id=2,
                pr_number=5,
                head_sha="sha-1",
                action="opened",
            )
        )
        pr_sync_1 = await dispatcher.dispatch_pull_request(
            PRWebhookDispatchPayload(
                delivery_id="webhook-trace-1000",
                repo_id="repo-uuid-1",
                github_repo_id=1,
                repo_full_name="org/repo",
                default_branch="main",
                installation_id=2,
                pr_number=5,
                head_sha="sha-2",
                action="synchronize",
            )
        )
        pr_sync_2 = await dispatcher.dispatch_pull_request(
            PRWebhookDispatchPayload(
                delivery_id="webhook-trace-1001",
                repo_id="repo-uuid-1",
                github_repo_id=1,
                repo_full_name="org/repo",
                default_branch="main",
                installation_id=2,
                pr_number=5,
                head_sha="sha-3",
                action="synchronize",
            )
        )
        push_task_id = await dispatcher.dispatch_push(
            PushWebhookDispatchPayload(
                delivery_id="webhook-trace-999",
                repo_id="repo-uuid-1",
                github_repo_id=1,
                repo_full_name="org/repo",
                default_branch="main",
                installation_id=2,
                ref="refs/heads/main",
                after_sha="def",
            )
        )
        assert pr_task_id == "celery-id-1"
        assert pr_sync_1 == "celery-id-2"
        assert pr_sync_2 == "celery-id-3"
        assert push_task_id == "celery-id-4"
        assert sent[0][0] == "codesight.webhook.handle_pr_event"
        assert sent[0][2]["countdown"] == 0
        assert sent[1][2]["countdown"] == 5
        assert sent[2][2]["countdown"] == 5
        assert sent[3][0] == "codesight.webhook.handle_push_event"
        assert fake_async_redis.store["pr_active:repo-uuid-1:5"] == "sha-3"
        assert fake_async_redis.store["pr_active_task:repo-uuid-1:5"] == "celery-id-3"
        assert revoked == [("celery-id-1", False), ("celery-id-2", False)]

        class _FakeSyncRedis:
            def __init__(self, data: dict[str, str]) -> None:
                self._data = data
                self.closed = False

            def get(self, key: str) -> str | None:
                return self._data.get(key)

            def close(self) -> None:
                self.closed = True

        sync_redis = _FakeSyncRedis(fake_async_redis.store)
        assert (
            is_pr_event_superseded(
                {"repo_id": "repo-uuid-1", "pr_number": 5, "head_sha": "sha-2"},
                redis_client=sync_redis,  # type: ignore[arg-type]
            )
            is True
        )
        assert (
            is_pr_event_superseded(
                {"repo_id": "repo-uuid-1", "pr_number": 5, "head_sha": "sha-3"},
                redis_client=sync_redis,  # type: ignore[arg-type]
            )
            is False
        )
        monkeypatch.setattr(
            "codesight.worker.celery_app.redis_sync.Redis.from_url",
            lambda *_, **__: sync_redis,
        )
        assert handle_pr_event(
            {
                "repo_id": "repo-uuid-1",
                "repo_full_name": "org/repo",
                "pr_number": 5,
                "head_sha": "sha-2",
            }
        ) == {"status": "superseded", "trace_id": "webhook-trace-999"}
        assert sync_redis.closed is True

        assert handle_pr_event({"repo_full_name": "org/repo", "pr_number": 5}) == {
            "status": "accepted",
            "trace_id": "webhook-trace-999",
        }
        assert handle_push_event({"repo_full_name": "org/repo", "ref": "refs/heads/main"}) == {
            "status": "accepted",
            "trace_id": "webhook-trace-999",
        }
    finally:
        clear_trace_context()


@pytest.mark.asyncio
async def test_create_app_lifespan_wires_default_dispatcher_and_returns_503_without_session_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeLifespanRedis:
        def __init__(self) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    lifespan_redis = _FakeLifespanRedis()
    monkeypatch.setattr("codesight.api.main.redis_async.from_url", lambda *_, **__: lifespan_redis)
    app_default_disp = create_app(
        settings=Settings(_env_file=None),
        session_factory=MagicMock(),
    )
    async with app_default_disp.router.lifespan_context(app_default_disp):
        assert isinstance(app_default_disp.state.webhook_dispatcher, CeleryWebhookDispatcher)
    assert lifespan_redis.closed is True

    uninit_app = create_app(
        settings=Settings(
            _env_file=None,
            github_webhook_secret=SecretStr(TEST_WEBHOOK_SECRET),
        ),
        session_factory=None,
        webhook_dispatcher=_SpyDispatcher(),
    )
    valid_raw = json.dumps(_pr_payload()).encode("utf-8")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=uninit_app),
        base_url="http://test",
    ) as client:
        r_uninit = await client.post(
            "/api/v1/webhooks/github",
            content=valid_raw,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-no-db",
                "X-Hub-Signature-256": _sign_body(valid_raw),
            },
        )
    assert r_uninit.status_code == 503


@pytest.mark.asyncio
async def test_audit02_07_webhook_maps_db_connect_errors_to_503_with_trace_id() -> None:
    """[A02-07] Closed port and asyncpg connect errors on POST /webhooks/github return 503."""
    import socket

    import asyncpg

    from codesight.db.session import create_db_engine, create_session_factory

    probe_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe_sock.bind(("127.0.0.1", 0))
    closed_port = int(probe_sock.getsockname()[1])
    probe_sock.close()

    closed_settings = Settings(
        _env_file=None,
        github_webhook_secret=SecretStr(TEST_WEBHOOK_SECRET),
        postgres_host="127.0.0.1",
        postgres_port=closed_port,
    )
    closed_engine = create_db_engine(closed_settings)
    pr_raw = json.dumps(_pr_payload()).encode("utf-8")
    ping_raw = json.dumps({"zen": "Keep it logically awesome."}).encode("utf-8")

    try:
        closed_app = create_app(
            settings=closed_settings,
            session_factory=create_session_factory(closed_engine),
            webhook_dispatcher=_SpyDispatcher(),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=closed_app),
            base_url="http://test",
        ) as client:
            r_pr = await client.post(
                "/api/v1/webhooks/github",
                content=pr_raw,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": "deliv-closed-pr",
                    "X-Hub-Signature-256": _sign_body(pr_raw),
                },
            )
            r_ping = await client.post(
                "/api/v1/webhooks/github",
                content=ping_raw,
                headers={
                    "X-GitHub-Event": "ping",
                    "X-GitHub-Delivery": "deliv-closed-ping",
                    "X-Hub-Signature-256": _sign_body(ping_raw),
                },
            )
        assert r_pr.status_code == 503
        assert r_pr.headers["x-trace-id"] == "deliv-closed-pr"
        assert r_pr.json()["detail"] == "Database service temporarily unavailable."
        assert r_ping.status_code == 503
        assert r_ping.headers["x-trace-id"] == "deliv-closed-ping"
    finally:
        await closed_engine.dispose()

    for exc_to_raise in (
        asyncpg.InvalidPasswordError("password authentication failed"),
        asyncpg.InterfaceError("connection is closed"),
    ):

        class _RaisingSession:
            def __init__(self, err: BaseException) -> None:
                self._err = err

            async def __aenter__(self) -> _RaisingSession:
                raise self._err

            async def __aexit__(self, *_: object) -> None:
                return None

        err_app = create_app(
            settings=Settings(
                _env_file=None,
                github_webhook_secret=SecretStr(TEST_WEBHOOK_SECRET),
            ),
            session_factory=lambda e=exc_to_raise: _RaisingSession(e),  # type: ignore[arg-type]
            webhook_dispatcher=_SpyDispatcher(),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=err_app),
            base_url="http://test",
        ) as client:
            r_err = await client.post(
                "/api/v1/webhooks/github",
                content=pr_raw,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": "deliv-asyncpg-503",
                    "X-Hub-Signature-256": _sign_body(pr_raw),
                },
            )
        assert r_err.status_code == 503
        assert r_err.headers["x-trace-id"] == "deliv-asyncpg-503"
        assert r_err.json()["detail"] == "Database service temporarily unavailable."
