"""Unit tests for Celery trace_id signal propagation and CLI output isolation."""

import io
import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from codesight import __version__
from codesight.cli.main import app as cli_app
from codesight.core.logging import bind_trace_id, clear_trace_context, get_trace_id
from codesight.worker.celery_app import (
    MAX_TASK_RETRIES,
    celery_app,
    classify_retryable_exception,
    compute_retry_countdown,
    create_celery_app,
    inject_trace_id_header,
    on_task_postrun,
    on_task_prerun,
    on_worker_process_init,
    ping,
)


def test_celery_signals_propagate_and_clean_trace_id() -> None:
    clear_trace_context()
    bind_trace_id("http-to-celery-777")
    headers: dict[str, object] = {}
    inject_trace_id_header(headers=headers)
    assert headers["trace_id"] == "http-to-celery-777"

    preset_headers: dict[str, object] = {"trace_id": "already-present"}
    inject_trace_id_header(headers=preset_headers)
    assert preset_headers["trace_id"] == "already-present"
    clear_trace_context()

    inject_trace_id_header(headers=None)
    on_worker_process_init()

    dummy_task = SimpleNamespace(
        request=SimpleNamespace(headers={"trace_id": "http-to-celery-777"}),
    )

    on_task_prerun(task_id="task-fallback-1", task=dummy_task)
    result = ping()
    assert result == {"status": "pong", "trace_id": "http-to-celery-777"}
    on_task_postrun()
    assert get_trace_id() is None

    on_task_prerun(task_id="task-fallback-99", task=None)
    assert get_trace_id() == "task-fallback-99"
    on_task_postrun()
    assert get_trace_id() is None
    assert celery_app.main == "codesight"
    assert celery_app.conf.worker_hijack_root_logger is False
    assert celery_app.conf.worker_redirect_stdouts is False


def test_cli_help_and_version_keep_stdout_free_of_json_logs(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CliRunner()
    help_res = runner.invoke(cli_app, ["--help"])
    assert help_res.exit_code == 0
    assert "version" in help_res.stdout

    capsys.readouterr()
    ver_res = runner.invoke(cli_app, ["version"])
    captured_default = capsys.readouterr()
    assert ver_res.exit_code == 0
    assert __version__ in ver_res.stdout
    assert "5433" in ver_res.stdout and "8082" in ver_res.stdout
    assert "{" not in ver_res.stdout
    assert captured_default.err == ""
    assert getattr(ver_res, "stderr", "") == ""

    stderr_buf = io.StringIO()
    monkeypatch.setattr("sys.stderr", stderr_buf)
    verbose_res = runner.invoke(cli_app, ["--verbose", "version"])
    captured_verbose = capsys.readouterr()
    assert verbose_res.exit_code == 0
    assert "{" not in verbose_res.stdout
    stderr_out = getattr(verbose_res, "stderr", "") or stderr_buf.getvalue() or captured_verbose.err
    stderr_lines = [json.loads(line) for line in stderr_out.strip().splitlines()]
    assert any(
        entry["service"] == "codesight-cli" and entry["event"] == "cli_version_displayed"
        for entry in stderr_lines
    )


def test_celery_reliability_settings_retry_classification_and_jitter() -> None:
    import random

    import httpx
    import redis.exceptions

    from codesight.core.errors import RateLimitTaskError, RetryableTaskError
    from codesight.vcs.github_auth import GitHubAuthConfigError, GitHubAuthError
    from codesight.worker.supersede_lock import PRSupersededError

    assert celery_app.conf.task_acks_late is True
    assert celery_app.conf.task_reject_on_worker_lost is True
    assert celery_app.conf.worker_prefetch_multiplier == 1
    assert celery_app.conf.task_soft_time_limit == 60
    assert celery_app.conf.task_time_limit == 90
    assert MAX_TASK_RETRIES == 3

    req = httpx.Request("GET", "https://api.github.com/repos/o/r")
    assert classify_retryable_exception(RateLimitTaskError("429", retry_after_seconds=9.0)) == (
        True,
        9.0,
    )
    assert classify_retryable_exception(RetryableTaskError("503")) == (True, None)
    assert classify_retryable_exception(httpx.ReadTimeout("timeout", request=req)) == (True, None)
    assert classify_retryable_exception(redis.exceptions.ConnectionError("down")) == (True, None)
    assert classify_retryable_exception(GitHubAuthError("503", status_code=503)) == (True, None)

    resp_429 = httpx.Response(429, headers={"Retry-After": "11"}, request=req)
    assert classify_retryable_exception(
        httpx.HTTPStatusError("429", request=req, response=resp_429)
    ) == (True, 11.0)

    resp_403_rl = httpx.Response(403, headers={"Retry-After": "22"}, request=req)
    cause_403_rl = httpx.HTTPStatusError("403 rl", request=req, response=resp_403_rl)
    assert classify_retryable_exception(cause_403_rl) == (True, 22.0)

    gh_429_exc = GitHubAuthError("429 auth", status_code=429)
    gh_429_exc.__cause__ = httpx.HTTPStatusError("429", request=req, response=resp_429)
    assert classify_retryable_exception(gh_429_exc) == (True, 11.0)

    gh_403_rl_exc = GitHubAuthError("403 auth rl", status_code=403)
    gh_403_rl_exc.__cause__ = cause_403_rl
    assert classify_retryable_exception(gh_403_rl_exc) == (True, 22.0)

    resp_403_plain = httpx.Response(403, request=req)
    gh_403_plain = GitHubAuthError("403 forbidden", status_code=403)
    gh_403_plain.__cause__ = httpx.HTTPStatusError("403", request=req, response=resp_403_plain)
    assert classify_retryable_exception(gh_403_plain) == (False, None)

    resp_422 = httpx.Response(422, request=req)
    assert classify_retryable_exception(
        httpx.HTTPStatusError("422", request=req, response=resp_422)
    ) == (False, None)
    assert classify_retryable_exception(GitHubAuthConfigError("bad pem")) == (False, None)
    assert classify_retryable_exception(GitHubAuthError("401", status_code=401)) == (False, None)
    assert classify_retryable_exception(
        PRSupersededError(
            repo_id="r1",
            pr_number=1,
            head_sha="s1",
            active_head_sha="s2",
            stage="entry",
        )
    ) == (False, None)

    rng = random.Random(42)
    c0 = compute_retry_countdown(0, rng=rng)
    c1 = compute_retry_countdown(1, rng=rng)
    c2 = compute_retry_countdown(2, rng=rng)
    c_cap = compute_retry_countdown(10, rng=rng)
    c_ra = compute_retry_countdown(0, retry_after_seconds=12.0, rng=rng)
    assert 1.0 <= c0 <= 2.0
    assert 2.0 <= c1 <= 4.0
    assert 4.0 <= c2 <= 8.0
    assert 15.0 <= c_cap <= 30.0
    assert 12.0 <= c_ra <= 13.0


def test_codesight_task_retries_transient_errors_and_aborts_retry_when_superseded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import Any
    from unittest.mock import MagicMock

    from codesight.core.errors import RateLimitTaskError, RetryableTaskError

    local_app = create_celery_app()
    mode = "rate_limit"

    def _sample_pr_task_fn(payload: dict[str, Any]) -> dict[str, str]:
        if mode == "rate_limit":
            raise RateLimitTaskError("429 hit", retry_after_seconds=7.0)
        if mode == "transient":
            raise RetryableTaskError("502 gateway")
        raise ValueError("permanent invalid payload")

    sample_pr_task: Any = local_app.task(name="codesight.test.sample_pr_task")(_sample_pr_task_fn)

    # 1. Active worker delivery schedules retry with Retry-After + jitter
    monkeypatch.setattr(
        "codesight.worker.celery_app.is_pr_event_superseded", lambda *_, **__: False
    )
    retry_sentinel = RuntimeError("celery-retry-scheduled")
    retry_mock = MagicMock(side_effect=retry_sentinel)
    monkeypatch.setattr(sample_pr_task, "retry", retry_mock)

    sample_pr_task.push_request(id="worker-req-1", retries=0, called_directly=False)
    try:
        with pytest.raises(RuntimeError, match="celery-retry-scheduled"):
            sample_pr_task({"repo_id": "r1", "pr_number": 1, "head_sha": "s1"})
    finally:
        sample_pr_task.pop_request()
    _, kwargs = retry_mock.call_args
    assert 7.0 <= kwargs["countdown"] <= 8.0

    # 2. Exhausted retries (>= MAX_TASK_RETRIES) re-raises original RetryableTaskError
    mode = "transient"
    retry_mock.reset_mock()
    sample_pr_task.push_request(id="worker-req-2", retries=MAX_TASK_RETRIES, called_directly=False)
    try:
        with pytest.raises(RetryableTaskError, match="502 gateway"):
            sample_pr_task({"repo_id": "r1", "pr_number": 1, "head_sha": "s1"})
    finally:
        sample_pr_task.pop_request()
    retry_mock.assert_not_called()

    # 3. Permanent error fails immediately at retries=0 without scheduling retry
    mode = "permanent"
    sample_pr_task.push_request(id="worker-req-3", retries=0, called_directly=False)
    try:
        with pytest.raises(ValueError, match="permanent invalid payload"):
            sample_pr_task({"repo_id": "r1", "pr_number": 1, "head_sha": "s1"})
    finally:
        sample_pr_task.pop_request()
    retry_mock.assert_not_called()

    # 4. Superseded PR task aborts retry and returns status="superseded"
    mode = "rate_limit"
    monkeypatch.setattr("codesight.worker.celery_app.is_pr_event_superseded", lambda *_, **__: True)
    bind_trace_id("superseded-retry-trace")
    sample_pr_task.push_request(id="worker-req-4", retries=0, called_directly=False)
    try:
        res = sample_pr_task({"repo_id": "r1", "pr_number": 1, "head_sha": "s1"})
    finally:
        sample_pr_task.pop_request()
        clear_trace_context()
    assert res == {"status": "superseded", "trace_id": "superseded-retry-trace"}
    retry_mock.assert_not_called()

    # 5. Bound task preserves self.request (id, retries, called_directly=False) during run()
    def _bound_fn(self: Any, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": self.request.id,
            "retries": self.request.retries,
            "called_directly": self.request.called_directly,
            "ok": payload["ok"],
        }

    bound_task: Any = local_app.task(name="codesight.test.bound_task", bind=True)(_bound_fn)
    bound_task.push_request(id="live-worker-id-99", retries=2, called_directly=False)
    try:
        bound_res = bound_task({"ok": True})
    finally:
        bound_task.pop_request()
    assert bound_res == {
        "id": "live-worker-id-99",
        "retries": 2,
        "called_directly": False,
        "ok": True,
    }


async def test_soft_time_limit_exceeded_retryable_and_push_task_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uuid
    from typing import Any

    from billiard.exceptions import SoftTimeLimitExceeded
    from pydantic import SecretStr, ValidationError

    from codesight.core.config import Settings
    from codesight.worker.celery_app import handle_push_event, sync_default_branch
    from codesight.worker.tasks.indexing_tasks import PushSyncRunner

    # 1. SoftTimeLimitExceeded is classified as retryable with 5.0s delay
    assert classify_retryable_exception(SoftTimeLimitExceeded()) == (True, 5.0)

    # 2. Settings exposes index_task_soft_time_limit_seconds=300 and hard=360 with hard > soft
    defaults = Settings(_env_file=None)
    assert defaults.index_task_soft_time_limit_seconds == 300
    assert defaults.index_task_hard_time_limit_seconds == 360
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            index_task_soft_time_limit_seconds=300,
            index_task_hard_time_limit_seconds=300,
        )

    # 3. Dedicated push indexing tasks use 300s/360s limits while global defaults remain 60/90
    assert getattr(handle_push_event, "soft_time_limit", None) == 300
    assert getattr(handle_push_event, "time_limit", None) == 360
    assert getattr(sync_default_branch, "soft_time_limit", None) == 300
    assert getattr(sync_default_branch, "time_limit", None) == 360

    # 4. PushSyncRunner re-raises SoftTimeLimitExceeded on retry without marking failed prematurely
    recorded_statuses: list[str] = []
    runner = PushSyncRunner(
        settings=Settings(
            _env_file=None,
            github_token=SecretStr("ghp_test"),
            gemini_api_key=SecretStr("gem_test"),
        )
    )

    async def _fake_record(
        _delivery_id: str | None,
        *,
        webhook_status: str,
        trace_id: str,
    ) -> None:
        recorded_statuses.append(webhook_status)

    async def _raise_soft_limit(*_args: Any, **_kwargs: Any) -> Any:
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(runner, "_record_webhook_status", _fake_record)
    monkeypatch.setattr(
        "codesight.worker.tasks.indexing_tasks.IncrementalBranchSyncer.sync_push",
        _raise_soft_limit,
    )
    payload = {
        "delivery_id": "deliv-soft-timeout",
        "repo_id": str(uuid.uuid4()),
        "repo_full_name": "acme/timeout",
        "after_sha": "abc1234",
    }

    with pytest.raises(SoftTimeLimitExceeded):
        await runner.execute(payload, is_final_attempt=False)
    assert recorded_statuses == []

    with pytest.raises(SoftTimeLimitExceeded):
        await runner.execute(payload, is_final_attempt=True)
    assert recorded_statuses == ["failed"]


def test_worker_runtime_soft_time_limit_cancels_coro_without_premature_failed_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import threading
    import uuid
    from concurrent.futures import Future
    from typing import Any
    from unittest.mock import patch

    from billiard.exceptions import SoftTimeLimitExceeded
    from pydantic import SecretStr

    from codesight.core.config import Settings
    from codesight.core.logging import configure_logging
    from codesight.worker.celery_app import _WorkerAsyncRuntime
    from codesight.worker.tasks.indexing_tasks import PushSyncRunner

    configure_logging()
    runtime = _WorkerAsyncRuntime()
    started_evt = threading.Event()
    cancelled_evt = threading.Event()
    recorded_statuses: list[str] = []

    async def _blocking_sync(*_args: Any, **_kwargs: Any) -> Any:
        started_evt.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled_evt.set()
            raise

    async def _fake_record(
        _self: Any,
        _delivery_id: str | None,
        *,
        webhook_status: str,
        trace_id: str,
    ) -> None:
        recorded_statuses.append(webhook_status)

    monkeypatch.setattr(
        "codesight.worker.tasks.indexing_tasks.IncrementalBranchSyncer.sync_push",
        _blocking_sync,
    )
    monkeypatch.setattr(PushSyncRunner, "_record_webhook_status", _fake_record)
    monkeypatch.setattr(
        runtime,
        "_ensure_pools",
        lambda _s: asyncio.sleep(0, result=(object(), object(), object())),
    )
    monkeypatch.setattr(
        runtime,
        "_ensure_rag_pools",
        lambda _s: asyncio.sleep(0, result=(object(), None)),
    )

    test_settings = Settings(
        _env_file=None,
        github_token=SecretStr("ghp_test"),
        gemini_api_key=SecretStr("gem_test"),
    )
    payload = {
        "delivery_id": "deliv-runtime-soft",
        "repo_id": str(uuid.uuid4()),
        "repo_full_name": "acme/runtime-soft",
        "after_sha": "abc1234",
    }

    orig_result = Future.result

    def _raise_soft_limit_on_main(self: Any, timeout: float | None = None) -> Any:
        if started_evt.wait(timeout=2.0):
            raise SoftTimeLimitExceeded()
        return orig_result(self, timeout=timeout)

    try:
        with patch.object(Future, "result", _raise_soft_limit_on_main):
            with pytest.raises(SoftTimeLimitExceeded):
                runtime.run_push_webhook_task_sync(
                    payload,
                    settings=test_settings,
                    is_final_attempt=False,
                )
        assert cancelled_evt.wait(timeout=2.0) is True
        assert recorded_statuses == []

        started_evt.clear()
        cancelled_evt.clear()
        with patch.object(Future, "result", _raise_soft_limit_on_main):
            with pytest.raises(SoftTimeLimitExceeded):
                runtime.run_push_webhook_task_sync(
                    payload,
                    settings=test_settings,
                    is_final_attempt=True,
                )
        assert cancelled_evt.wait(timeout=2.0) is True
        assert recorded_statuses == ["failed"]
    finally:
        runtime.shutdown()


def test_worker_runtime_pr_soft_time_limit_cancels_coro_without_premature_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import threading
    import uuid
    from concurrent.futures import Future
    from typing import Any
    from unittest.mock import patch

    import httpx
    from billiard.exceptions import SoftTimeLimitExceeded
    from pydantic import SecretStr

    from codesight.core.config import Settings
    from codesight.core.logging import configure_logging
    from codesight.db.models import PRReview
    from codesight.worker.celery_app import _WorkerAsyncRuntime
    from codesight.worker.supersede_lock import pr_active_sha_key

    configure_logging()
    runtime = _WorkerAsyncRuntime()
    started_evt = threading.Event()
    cancelled_evt = threading.Event()
    repo_uuid = str(uuid.uuid4())
    head_sha = "sha-pr-soft-limit"
    patch_bodies: list[dict[str, Any]] = []
    db_updates: list[dict[str, Any]] = []
    added_rows: list[Any] = []

    class _FakeRedis:
        def __init__(self) -> None:
            self._store: dict[str, str] = {pr_active_sha_key(repo_uuid, 44): head_sha}

        async def get(self, key: str) -> str | None:
            return self._store.get(key)

    class _FakeSession:
        async def __aenter__(self) -> "_FakeSession":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, stmt: Any) -> None:
            db_updates.append(dict(stmt.compile().params))

        async def scalar(self, stmt: Any) -> Any:
            if "webhook_events" in str(stmt):
                return "queued"
            return uuid.UUID(repo_uuid)

        def add(self, obj: Any) -> None:
            added_rows.append(obj)

        async def commit(self) -> None:
            return None

    def _gh_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        if request.url.path.endswith((".codesight.yaml", ".codesight.yml")):
            return httpx.Response(404)
        if request.url.path.endswith("/check-runs") and request.method == "POST":
            return httpx.Response(201, json={"id": 8101, "status": "in_progress"})
        if request.url.path.endswith("/check-runs/8101") and request.method == "PATCH":
            patch_bodies.append(body)
            return httpx.Response(200, json={"id": 8101, "status": "completed"})
        return httpx.Response(404)

    async def _blocking_fetch(*_args: Any, **_kwargs: Any) -> Any:
        started_evt.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled_evt.set()
            raise

    monkeypatch.setattr(
        "codesight.worker.pr_review_runner.GitHubPullRequestClient.fetch_pull_request_diff",
        _blocking_fetch,
    )

    test_settings = Settings(_env_file=None, github_token=SecretStr("ghp_test"))
    payload = {
        "delivery_id": "deliv-pr-runtime-soft",
        "repo_id": repo_uuid,
        "repo_full_name": "acme/pr-soft",
        "default_branch": "main",
        "pr_number": 44,
        "head_sha": head_sha,
    }
    fake_redis = _FakeRedis()
    orig_result = Future.result
    main_thread = threading.current_thread()

    def _raise_soft_limit_on_main(self: Any, timeout: float | None = None) -> Any:
        if threading.current_thread() is not main_thread:
            return orig_result(self, timeout=timeout)
        if started_evt.wait(timeout=5.0):
            raise SoftTimeLimitExceeded()
        raise TimeoutError("Timed out waiting for _blocking_fetch to start")

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(_gh_handler))

    async def _fake_ensure_pools(_s: Settings) -> tuple[Any, Any, Any]:
        return http_client, fake_redis, lambda: _FakeSession()

    monkeypatch.setattr(runtime, "_ensure_pools", _fake_ensure_pools)

    try:
        with patch.object(Future, "result", _raise_soft_limit_on_main):
            with pytest.raises(SoftTimeLimitExceeded):
                runtime.run_pr_webhook_task_sync(
                    payload,
                    settings=test_settings,
                    is_final_attempt=False,
                )
        assert cancelled_evt.wait(timeout=2.0) is True
        assert len(patch_bodies) == 1
        assert patch_bodies[0]["conclusion"] == "neutral"
        assert "Retry Scheduled" in patch_bodies[0]["output"]["title"]
        assert db_updates == []
        assert added_rows == []

        started_evt.clear()
        cancelled_evt.clear()
        patch_bodies.clear()
        with patch.object(Future, "result", _raise_soft_limit_on_main):
            with pytest.raises(SoftTimeLimitExceeded):
                runtime.run_pr_webhook_task_sync(
                    payload,
                    settings=test_settings,
                    is_final_attempt=True,
                )
        assert cancelled_evt.wait(timeout=2.0) is True
        assert len(patch_bodies) == 1
        assert patch_bodies[0]["conclusion"] == "failure"
        assert patch_bodies[0]["output"]["title"] == "CodeSight-AI Review Timed Out"
        assert len(db_updates) == 1 and db_updates[0].get("status") == "failed"
        assert len(added_rows) == 1 and isinstance(added_rows[0], PRReview)
        assert added_rows[0].status == "failed"
    finally:
        runtime.run_coro(http_client.aclose())
        runtime.shutdown()


def test_codesight_task_schedules_retry_on_soft_time_limit_for_pr_and_push_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import Any
    from unittest.mock import MagicMock

    from billiard.exceptions import SoftTimeLimitExceeded
    from pydantic import SecretStr

    from codesight.core.config import Settings
    from codesight.worker.celery_app import _WORKER_RUNTIME, handle_pr_event, handle_push_event

    test_settings = Settings(
        _env_file=None,
        github_token=SecretStr("ghp_test"),
        gemini_api_key=SecretStr("gem_test"),
    )
    monkeypatch.setattr("codesight.worker.celery_app.get_settings", lambda: test_settings)
    monkeypatch.setattr(
        "codesight.worker.celery_app.is_pr_event_superseded",
        lambda *_args, **_kwargs: False,
    )

    pr_final_flags: list[bool] = []
    push_final_flags: list[bool] = []

    def _raise_pr_soft_limit(
        _payload: Any,
        *,
        settings: Settings | None = None,
        is_final_attempt: bool = False,
    ) -> dict[str, str]:
        pr_final_flags.append(is_final_attempt)
        raise SoftTimeLimitExceeded()

    def _raise_push_soft_limit(
        _payload: Any,
        *,
        settings: Settings | None = None,
        is_final_attempt: bool = False,
    ) -> dict[str, str]:
        push_final_flags.append(is_final_attempt)
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(_WORKER_RUNTIME, "run_pr_webhook_task_sync", _raise_pr_soft_limit)
    monkeypatch.setattr(_WORKER_RUNTIME, "run_push_webhook_task_sync", _raise_push_soft_limit)

    retry_sentinel = RuntimeError("celery-retry-scheduled")
    pr_retry_mock = MagicMock(side_effect=retry_sentinel)
    push_retry_mock = MagicMock(side_effect=retry_sentinel)
    monkeypatch.setattr(handle_pr_event, "retry", pr_retry_mock)
    monkeypatch.setattr(handle_push_event, "retry", push_retry_mock)

    pr_payload = {
        "delivery_id": "deliv-pr-task-soft",
        "repo_id": "repo-pr-1",
        "repo_full_name": "acme/pr-app",
        "pr_number": 7,
        "head_sha": "sha-pr-7",
    }
    push_payload = {
        "delivery_id": "deliv-push-task-soft",
        "repo_id": "repo-push-1",
        "repo_full_name": "acme/push-app",
        "ref": "refs/heads/main",
        "default_branch": "main",
        "after_sha": "sha-push-1",
    }

    # 1. Non-final attempt on handle_pr_event schedules Celery retry with SoftTimeLimitExceeded
    handle_pr_event.push_request(id="pr-task-1", retries=0, called_directly=False)
    try:
        with pytest.raises(RuntimeError, match="celery-retry-scheduled"):
            handle_pr_event(pr_payload)
    finally:
        handle_pr_event.pop_request()
    assert pr_final_flags == [False]
    pr_retry_mock.assert_called_once()
    _, pr_kwargs = pr_retry_mock.call_args
    assert isinstance(pr_kwargs["exc"], SoftTimeLimitExceeded)
    assert 5.0 <= pr_kwargs["countdown"] <= 6.0
    assert pr_kwargs["max_retries"] == MAX_TASK_RETRIES

    # 2. Final attempt on handle_pr_event sets is_final_attempt=True and does not schedule retry
    pr_retry_mock.reset_mock()
    handle_pr_event.push_request(
        id="pr-task-final", retries=MAX_TASK_RETRIES, called_directly=False
    )
    try:
        with pytest.raises(SoftTimeLimitExceeded):
            handle_pr_event(pr_payload)
    finally:
        handle_pr_event.pop_request()
    assert pr_final_flags == [False, True]
    pr_retry_mock.assert_not_called()

    # 3. Non-final attempt on handle_push_event schedules Celery retry with SoftTimeLimitExceeded
    handle_push_event.push_request(id="push-task-1", retries=0, called_directly=False)
    try:
        with pytest.raises(RuntimeError, match="celery-retry-scheduled"):
            handle_push_event(push_payload)
    finally:
        handle_push_event.pop_request()
    assert push_final_flags == [False]
    push_retry_mock.assert_called_once()
    _, push_kwargs = push_retry_mock.call_args
    assert isinstance(push_kwargs["exc"], SoftTimeLimitExceeded)
    assert 5.0 <= push_kwargs["countdown"] <= 6.0
    assert push_kwargs["max_retries"] == MAX_TASK_RETRIES

    # 4. Final attempt on handle_push_event sets is_final_attempt=True and does not schedule retry
    push_retry_mock.reset_mock()
    handle_push_event.push_request(
        id="push-task-final", retries=MAX_TASK_RETRIES, called_directly=False
    )
    try:
        with pytest.raises(SoftTimeLimitExceeded):
            handle_push_event(push_payload)
    finally:
        handle_push_event.pop_request()
    assert push_final_flags == [False, True]
    push_retry_mock.assert_not_called()


async def test_pr_task_timeouts_and_truncated_push_sync_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-06a & P2-06a: PR task limits are configurable and truncated tree marks failed."""
    from types import SimpleNamespace
    from typing import Any
    from unittest.mock import MagicMock

    import httpx
    from pydantic import SecretStr, ValidationError

    from codesight.core.config import Settings
    from codesight.worker.celery_app import handle_pr_event
    from codesight.worker.tasks.indexing_tasks import PushSyncRunner

    defaults = Settings(_env_file=None)
    assert defaults.pr_task_soft_time_limit_seconds == 120
    assert defaults.pr_task_hard_time_limit_seconds == 150
    assert getattr(handle_pr_event, "soft_time_limit", None) == 120
    assert getattr(handle_pr_event, "time_limit", None) == 150
    with pytest.raises(ValidationError, match="PR_TASK_HARD_TIME_LIMIT_SECONDS"):
        Settings(
            _env_file=None,
            pr_task_soft_time_limit_seconds=120,
            pr_task_hard_time_limit_seconds=120,
        )

    recorded: list[str] = []

    class _TruncatedSyncer:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def sync_push(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(
                mode="full_bootstrap",
                changed_files=100,
                upserted_points=50,
                elapsed_ms=25.0,
                truncated_tree=True,
                persisted_cursor=False,
            )

    runner = PushSyncRunner(
        settings=Settings(
            _env_file=None,
            github_token=SecretStr("ghp_test"),
            gemini_api_key=SecretStr("gem_test"),
        ),
        http_client=httpx.AsyncClient(),
        redis_client=MagicMock(),
        store=MagicMock(),
        embedder=MagicMock(),
    )

    async def _rec(delivery_id: str | None, *, webhook_status: str, trace_id: str) -> None:
        _ = delivery_id, trace_id
        recorded.append(webhook_status)

    monkeypatch.setattr(runner, "_record_webhook_status", _rec)
    monkeypatch.setattr(
        "codesight.worker.tasks.indexing_tasks.IncrementalBranchSyncer",
        _TruncatedSyncer,
    )
    out = await runner.execute(
        {
            "delivery_id": "deliv-trunc",
            "repo_id": "repo-1",
            "repo_full_name": "acme/big",
            "after_sha": "a" * 40,
            "default_branch": "main",
            "pushed_ref": "refs/heads/main",
        }
    )
    assert out["status"] == "incomplete"
    assert recorded == ["failed"]
    await runner._http_client.aclose()  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_m1_worker_log_keys_stage3_cancel_audit_and_pr_merged_auth_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import uuid
    from typing import Any

    import httpx
    from pydantic import SecretStr

    from codesight.config_reader.repo_config import RepoConfig
    from codesight.core.config import Settings
    from codesight.core.logging import clear_trace_context, configure_logging
    from codesight.diff.smart_diff_parser import SmartDiffParser
    from codesight.scoring.debt_scorer import TechnicalDebtScorer
    from codesight.scoring.report_composer import evaluate_smart_quality_gate
    from codesight.vcs.github_auth import GitHubAuthConfigError
    from codesight.worker.ai_review_pipeline import PRReviewExecutionResult
    from codesight.worker.celery_app import run_pr_merged_webhook_task
    from codesight.worker.pr_review_runner import Sprint3PRReviewRunner
    from codesight.worker.supersede_lock import pr_active_sha_key
    from codesight.worker.tasks.indexing_tasks import log_push_stub_fallback

    # 1. log_push_stub_fallback emits unredacted boolean github_auth_configured / gemini_configured
    log_stream = io.StringIO()
    configure_logging(level="INFO", service_name="test-push-stub-flags", stream=log_stream)
    try:
        log_push_stub_fallback(
            {"repo_full_name": "acme/repo", "ref": "refs/heads/main"},
            settings=Settings(_env_file=None),
            trace_id="trace-push-flags",
        )
    finally:
        configure_logging()
        clear_trace_context()

    log_records = [
        json.loads(line) for line in log_stream.getvalue().strip().splitlines() if line.strip()
    ]
    skip_rec = next(
        rec for rec in log_records if rec.get("event") == "push_sync_skipped_missing_credentials"
    )
    assert skip_rec["github_auth_configured"] is False
    assert skip_rec["gemini_configured"] is False

    # 2. Sprint3PRReviewRunner Stage-3 CancelledError after audit_task skips duplicate failed audit
    repo_uuid = str(uuid.uuid4())
    head_sha = "a" * 40
    audit_calls: list[tuple[str, str]] = []

    class _FakeRedis:
        def __init__(self) -> None:
            self._store: dict[str, str] = {pr_active_sha_key(repo_uuid, 91): head_sha}

        async def get(self, key: str) -> str | None:
            return self._store.get(key)

        async def set(self, key: str, value: str, **_kwargs: Any) -> bool:
            self._store[key] = value
            return True

    class _FakeSession:
        async def __aenter__(self) -> "_FakeSession":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def scalar(self, stmt: Any) -> Any:
            if "webhook_events" in str(stmt):
                return "queued"
            return uuid.UUID(repo_uuid)

        async def execute(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def add(self, _obj: Any) -> None:
            return None

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

    class _CancellingTelemetryHandle:
        async def flush(self) -> None:
            await asyncio.sleep(0.05)
            raise asyncio.CancelledError("Stage-3 telemetry cancelled")

        def abort(self) -> None:
            return None

    raw_diff = (
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    )
    parsed_diff = SmartDiffParser().parse_diff(raw_diff)
    breakdown = TechnicalDebtScorer().score([], parsed_diff=parsed_diff)
    gate = evaluate_smart_quality_gate(breakdown, RepoConfig())

    async def _fake_ai_exec(**_kwargs: Any) -> PRReviewExecutionResult:
        return PRReviewExecutionResult(
            parsed_diff=parsed_diff,
            verified_findings=(),
            inline_drafts=(),
            info_findings=(),
            breakdown=breakdown,
            gate=gate,
            summary_markdown="Clean PR",
            cache_hits=0,
            cache_misses=1,
            tokens_saved_pct=50.0,
            latency_ms=10,
            after_sources_by_file={},
            llm_calls=1,
            trace_id="deliv-stage3-cancel",
            pending_telemetry_flush=_CancellingTelemetryHandle(),  # type: ignore[arg-type]
        )

    def _gh_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith((".codesight.yaml", ".codesight.yml")):
            return httpx.Response(404)
        if path == "/repos/acme/app/check-runs":
            return httpx.Response(201, json={"id": 9101, "status": "in_progress"})
        if path == "/repos/acme/app/check-runs/9101":
            return httpx.Response(200, json={"id": 9101, "status": "completed"})
        if path == "/repos/acme/app/pulls/91":
            if "vnd.github.diff" in request.headers.get("accept", ""):
                return httpx.Response(200, text=raw_diff)
            return httpx.Response(200, json=[])
        if path == "/repos/acme/app/pulls/91/files":
            return httpx.Response(200, json=[])
        if path == "/repos/acme/app/pulls/91/reviews":
            return httpx.Response(200, json={"id": 9102, "state": "COMMENTED"})
        return httpx.Response(404)

    monkeypatch.setattr("codesight.worker.pr_review_runner.execute_ai_pr_review", _fake_ai_exec)
    async with httpx.AsyncClient(transport=httpx.MockTransport(_gh_handler)) as http_client:
        runner_s3 = Sprint3PRReviewRunner(
            settings=Settings(_env_file=None, github_token=SecretStr("ghp_test")),
            http_client=http_client,
            session_factory=lambda: _FakeSession(),  # type: ignore[arg-type]
            redis_client=_FakeRedis(),  # type: ignore[arg-type]
        )
        orig_audit = runner_s3._record_audit_best_effort

        async def _spy_audit(**kwargs: Any) -> None:
            audit_calls.append((kwargs["review_status"], kwargs["webhook_status"]))
            await orig_audit(**kwargs)

        monkeypatch.setattr(runner_s3, "_record_audit_best_effort", _spy_audit)
        with pytest.raises(asyncio.CancelledError):
            await runner_s3.execute(
                {
                    "delivery_id": "deliv-stage3-cancel",
                    "repo_id": repo_uuid,
                    "repo_full_name": "acme/app",
                    "pr_number": 91,
                    "head_sha": head_sha,
                    "default_branch": "main",
                },
                is_final_attempt=True,
            )

    assert audit_calls == [("completed", "processed")]

    # 3. run_pr_merged_webhook_task marks WebhookEvent failed on production GitHubAuthConfigError
    merged_updates: list[dict[str, Any]] = []

    class _FailUpdateSession:
        async def __aenter__(self) -> "_FailUpdateSession":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, stmt: Any) -> None:
            merged_updates.append(dict(stmt.compile().params))

        async def commit(self) -> None:
            return None

    with pytest.raises(GitHubAuthConfigError):
        await run_pr_merged_webhook_task(
            {
                "delivery_id": "deliv-merged-prod-auth",
                "repo_id": repo_uuid,
                "repo_full_name": "acme/app",
                "pr_number": 91,
                "base_ref": "main",
            },
            settings=Settings(
                _env_file=None,
                app_env="production",
                postgres_password=SecretStr("real_prod_pw"),
            ),
            session_factory=lambda: _FailUpdateSession(),  # type: ignore[arg-type]
        )
    assert len(merged_updates) == 1
    assert merged_updates[0].get("status") == "failed"


@pytest.mark.asyncio
async def test_llm_factory_aclose_handles_async_sync_and_isolated_errors() -> None:
    """[A01-08] LLMFactory.aclose() closes async/sync models, isolates errors, and clears cache."""
    from typing import Any

    from pydantic import SecretStr

    from codesight.agents.llm_factory import LLMFactory
    from codesight.core.config import Settings

    events: list[str] = []

    class _AsyncFailModel:
        async def aclose(self) -> None:
            events.append("async_fail")
            raise RuntimeError("close boom")

    class _AsyncOkModel:
        async def aclose(self) -> None:
            events.append("async_ok")

    class _SyncOkModel:
        def close(self) -> None:
            events.append("sync_ok")

    models_by_role: dict[str, Any] = {
        "security_auditor": _AsyncFailModel(),
        "logic_performance_auditor": _AsyncOkModel(),
        "critic": _SyncOkModel(),
    }
    settings = Settings(_env_file=None, gemini_api_key=SecretStr("fake-key"))
    factory = LLMFactory(
        settings=settings,
        chat_model_builder=lambda role, _model: models_by_role[role],
    )
    factory._get_or_build_chat_model("security_auditor")
    factory._get_or_build_chat_model("logic_performance_auditor")
    factory._get_or_build_chat_model("critic")
    assert len(factory._chat_model_cache) == 3

    await factory.aclose()
    assert factory._chat_model_cache == {}
    assert set(events) == {"async_fail", "async_ok", "sync_ok"}


@pytest.mark.asyncio
async def test_worker_runtime_pools_llm_factory_and_skips_rag_when_superseded_or_processed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[A01-08/A01-09] Pool LLMFactory across tasks and check idempotency/supersede before RAG."""
    import asyncio
    import uuid
    from typing import Any

    from pydantic import SecretStr

    from codesight.agents.llm_factory import get_remaining_pr_sla_seconds
    from codesight.core.config import Settings
    from codesight.worker import celery_app as celery_mod
    from codesight.worker.supersede_lock import pr_active_sha_key

    closed_factories: list[int] = []
    created_factories: list[Any] = []

    class _SpyLLMFactory:
        def __init__(self, *, settings: Settings) -> None:
            self.settings = settings
            self.idx = len(created_factories) + 1
            created_factories.append(self)

        async def aclose(self) -> None:
            closed_factories.append(self.idx)

    monkeypatch.setattr(celery_mod, "LLMFactory", _SpyLLMFactory)

    runtime = celery_mod._WorkerAsyncRuntime()
    s1 = Settings(
        _env_file=None,
        github_token=SecretStr("ghp_test"),
        gemini_api_key=SecretStr("gem-key-1"),
        auditor_model="gemini-2.5-flash",
    )
    s2 = Settings(
        _env_file=None,
        github_token=SecretStr("ghp_test"),
        gemini_api_key=SecretStr("gem-key-2"),
        auditor_model="gemini-2.5-flash",
    )

    f1 = await runtime._ensure_llm_factory(s1)
    f1_again = await runtime._ensure_llm_factory(s1)
    assert f1 is f1_again
    assert len(created_factories) == 1

    f2 = await runtime._ensure_llm_factory(s2)
    assert f2 is not f1
    assert closed_factories == [1]

    # Pre-RAG idempotency & supersede guard tests
    repo_uuid = str(uuid.uuid4())
    rag_calls = 0
    captured_runs: list[dict[str, Any]] = []
    delivery_status = "processed"
    active_sha = "sha-current"

    class _GuardRedis:
        async def get(self, key: str) -> str | None:
            if key == pr_active_sha_key(repo_uuid, 77):
                return active_sha
            return None

    class _GuardSession:
        async def __aenter__(self) -> "_GuardSession":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def scalar(self, _stmt: Any) -> Any:
            return delivery_status

    async def _fake_ensure_pools(_cfg: Settings) -> tuple[Any, Any, Any]:
        return object(), _GuardRedis(), lambda: _GuardSession()

    async def _fake_ensure_auth(_cfg: Settings, **_kw: Any) -> Any:
        return object()

    async def _spy_rag_pools(_cfg: Settings) -> tuple[Any, Any]:
        nonlocal rag_calls
        rag_calls += 1
        return object(), object()

    async def _spy_run_pr_task(payload: Any, **kwargs: Any) -> dict[str, str]:
        captured_runs.append(
            {
                "payload": payload,
                "kwargs": kwargs,
                "sla_remaining": get_remaining_pr_sla_seconds(),
            }
        )
        return {"status": "superseded" if kwargs.get("qdrant_store") is None else "completed"}

    monkeypatch.setattr(runtime, "_ensure_pools", _fake_ensure_pools)
    monkeypatch.setattr(runtime, "_ensure_auth_provider", _fake_ensure_auth)
    monkeypatch.setattr(runtime, "_ensure_pr_rag_pools", _spy_rag_pools)
    monkeypatch.setattr(celery_mod, "run_pr_webhook_task", _spy_run_pr_task)

    try:
        # 1. Already processed delivery returns early with 0 Qdrant calls and 0 runner calls
        res_done = await asyncio.to_thread(
            runtime.run_pr_webhook_task_sync,
            {
                "delivery_id": "deliv-done",
                "repo_id": repo_uuid,
                "repo_full_name": "acme/app",
                "pr_number": 77,
                "head_sha": "sha-current",
            },
            settings=s2,
        )
        assert res_done["status"] == "completed"
        assert rag_calls == 0
        assert captured_runs == []

        # 2. Superseded SHA skips _ensure_pr_rag_pools (0 Qdrant calls) but delegates audit
        delivery_status = "queued"
        active_sha = "sha-newer"
        res_sup = await asyncio.to_thread(
            runtime.run_pr_webhook_task_sync,
            {
                "delivery_id": "deliv-sup",
                "repo_id": repo_uuid,
                "repo_full_name": "acme/app",
                "pr_number": 77,
                "head_sha": "sha-stale",
            },
            settings=s2,
        )
        assert res_sup["status"] == "superseded"
        assert rag_calls == 0
        assert len(captured_runs) == 1
        assert captured_runs[0]["kwargs"]["qdrant_store"] is None
        assert captured_runs[0]["kwargs"]["embedder"] is None
        assert captured_runs[0]["kwargs"]["llm_factory"] is None

        # 3. Active PR attaches pooled llm_factory and binds outer PR SLA deadline
        active_sha = "sha-live"
        res_live = await asyncio.to_thread(
            runtime.run_pr_webhook_task_sync,
            {
                "delivery_id": "deliv-live",
                "repo_id": repo_uuid,
                "repo_full_name": "acme/app",
                "pr_number": 77,
                "head_sha": "sha-live",
            },
            settings=s2,
        )
        assert res_live["status"] == "completed"
        assert rag_calls == 1
        assert len(captured_runs) == 2
        assert captured_runs[1]["kwargs"]["llm_factory"] is f2
        assert captured_runs[1]["sla_remaining"] is not None
        assert captured_runs[1]["sla_remaining"] > 0.0
    finally:
        runtime.shutdown()

    assert closed_factories == [1, 2]


@pytest.mark.asyncio
async def test_push_sync_persist_webhook_event_status_is_monotonic_against_processed() -> None:
    """[A01-21] _persist_webhook_event_status does not overwrite 'processed' with 'failed'."""
    from typing import Any, cast

    from sqlalchemy.dialects import postgresql

    from codesight.worker.tasks.indexing_tasks import _persist_webhook_event_status

    pg_dialect = cast(Any, postgresql.dialect)()
    executed_stmts: list[tuple[str, dict[str, Any]]] = []

    class _RecordingSession:
        async def __aenter__(self) -> "_RecordingSession":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, stmt: Any) -> None:
            compiled = stmt.compile(dialect=pg_dialect)
            executed_stmts.append((str(compiled), dict(compiled.params)))

        async def commit(self) -> None:
            return None

    await _persist_webhook_event_status(
        lambda: _RecordingSession(),  # type: ignore[arg-type]
        "deliv-push-1",
        webhook_status="failed",
        trace_id="t-push-1",
    )
    assert len(executed_stmts) == 1
    fail_sql, fail_params = executed_stmts[0]
    assert "UPDATE webhook_events" in fail_sql
    assert "webhook_events.status !=" in fail_sql
    assert "processed" in fail_params.values()
    assert "failed" in fail_params.values()

    await _persist_webhook_event_status(
        lambda: _RecordingSession(),  # type: ignore[arg-type]
        "deliv-push-2",
        webhook_status="processed",
        trace_id="t-push-2",
    )
    assert len(executed_stmts) == 2
    ok_sql, ok_params = executed_stmts[1]
    assert "UPDATE webhook_events" in ok_sql
    assert "webhook_events.status !=" not in ok_sql
    assert "processed" in ok_params.values()


def test_audit02_01_worker_runtime_resolves_cancelled_coro_and_soft_limit_without_3s_stall() -> (
    None
):
    """[A02-01] Internal task cancel and SoftTimeLimitExceeded resolve result_future immediately."""
    import asyncio
    import threading
    import time
    from concurrent.futures import Future
    from typing import Any
    from unittest.mock import patch

    from billiard.exceptions import SoftTimeLimitExceeded

    from codesight.worker.celery_app import _WorkerAsyncRuntime

    runtime = _WorkerAsyncRuntime()
    try:

        async def _self_cancelling_coro() -> None:
            task = asyncio.current_task()
            assert task is not None
            task.cancel()
            await asyncio.sleep(0)

        outcome: list[BaseException] = []

        def _run_cancel() -> None:
            try:
                runtime.run_coro(_self_cancelling_coro())
            except BaseException as exc:
                outcome.append(exc)

        worker = threading.Thread(target=_run_cancel, daemon=True)
        t0 = time.perf_counter()
        worker.start()
        worker.join(timeout=1.5)
        elapsed_cancel = time.perf_counter() - t0
        assert not worker.is_alive(), "run_coro deadlocked on cancelled asyncio.Task"
        assert elapsed_cancel < 1.0
        assert len(outcome) == 1 and isinstance(outcome[0], asyncio.CancelledError)

        started_evt = threading.Event()
        cleaned_up_evt = threading.Event()

        async def _wait_until_cancelled() -> None:
            started_evt.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned_up_evt.set()

        orig_result = Future.result

        def _raise_soft_limit(self: Any, timeout: float | None = None) -> Any:
            if started_evt.wait(timeout=2.0):
                raise SoftTimeLimitExceeded()
            return orig_result(self, timeout=timeout)

        t1 = time.perf_counter()
        with patch.object(Future, "result", _raise_soft_limit):
            with pytest.raises(SoftTimeLimitExceeded):
                runtime.run_coro(_wait_until_cancelled())
        elapsed_soft = time.perf_counter() - t1

        assert cleaned_up_evt.wait(timeout=1.0) is True
        assert elapsed_soft < 1.0, f"SoftTimeLimitExceeded stalled for {elapsed_soft:.2f}s"
    finally:
        runtime.shutdown()


@pytest.mark.asyncio
async def test_audit02_03_pr_merged_webhook_marks_failed_on_final_cancelled_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[A02-03] CancelledError in run_pr_merged_webhook_task marks failed only on final attempt."""
    import asyncio
    import uuid
    from typing import Any, cast

    from pydantic import SecretStr
    from sqlalchemy.dialects import postgresql

    from codesight.core.config import Settings
    from codesight.worker.celery_app import run_pr_merged_webhook_task

    pg_dialect = cast(Any, postgresql.dialect)()
    executed_stmts: list[tuple[str, dict[str, Any]]] = []
    webhook_rows: dict[str, str] = {}

    class _FakeSession:
        async def __aenter__(self) -> "_FakeSession":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, stmt: Any) -> None:
            compiled = stmt.compile(dialect=pg_dialect)
            params = dict(compiled.params)
            executed_stmts.append((str(compiled), params))
            target_id = params.get("delivery_id_1")
            new_status = params.get("status")
            if isinstance(target_id, str) and isinstance(new_status, str):
                if webhook_rows.get(target_id) != "processed":
                    webhook_rows[target_id] = new_status

        async def commit(self) -> None:
            return None

    async def _cancelled_track(*_args: Any, **_kwargs: Any) -> Any:
        raise asyncio.CancelledError("SoftTimeLimitExceeded")

    monkeypatch.setattr(
        "codesight.worker.celery_app.SuggestionAcceptanceTracker.track_merged_pr",
        _cancelled_track,
    )

    test_settings = Settings(_env_file=None, github_token=SecretStr("ghp_test"))
    repo_uuid = str(uuid.uuid4())
    base_payload: dict[str, Any] = {
        "repo_id": repo_uuid,
        "repo_full_name": "acme/app",
        "pr_number": 91,
        "base_ref": "main",
    }

    # 1. Non-final attempt keeps 'queued' so Celery can retry
    webhook_rows["deliv-retry"] = "queued"
    with pytest.raises(asyncio.CancelledError):
        await run_pr_merged_webhook_task(
            {**base_payload, "delivery_id": "deliv-retry"},
            settings=test_settings,
            session_factory=lambda: _FakeSession(),  # type: ignore[arg-type]
            is_final_attempt=False,
        )
    assert webhook_rows["deliv-retry"] == "queued"
    assert executed_stmts == []

    # 2. Final attempt transitions 'queued' -> 'failed'
    webhook_rows["deliv-final"] = "queued"
    with pytest.raises(asyncio.CancelledError):
        await run_pr_merged_webhook_task(
            {**base_payload, "delivery_id": "deliv-final"},
            settings=test_settings,
            session_factory=lambda: _FakeSession(),  # type: ignore[arg-type]
            is_final_attempt=True,
        )
    assert webhook_rows["deliv-final"] == "failed"
    assert len(executed_stmts) == 1
    sql_text, params = executed_stmts[0]
    assert "UPDATE webhook_events" in sql_text
    assert "webhook_events.status !=" in sql_text
    assert "processed" in params.values()
    assert "failed" in params.values()

    # 3. Final attempt never downgrades an already 'processed' delivery
    webhook_rows["deliv-processed"] = "processed"
    with pytest.raises(asyncio.CancelledError):
        await run_pr_merged_webhook_task(
            {**base_payload, "delivery_id": "deliv-processed"},
            settings=test_settings,
            session_factory=lambda: _FakeSession(),  # type: ignore[arg-type]
            is_final_attempt=True,
        )
    assert webhook_rows["deliv-processed"] == "processed"


@pytest.mark.asyncio
async def test_audit03_09_worker_runtime_recreates_llm_factory_on_thinking_level_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[A03-09] Worker LLMFactory pool invalidates on Gemini 3+/4+ thinking_level changes only."""
    from typing import Any

    from pydantic import SecretStr

    from codesight.core.config import Settings
    from codesight.worker import celery_app as celery_mod

    closed_factories: list[int] = []
    created_factories: list[Any] = []

    class _SpyLLMFactory:
        def __init__(self, *, settings: Settings) -> None:
            self.settings = settings
            self.idx = len(created_factories) + 1
            created_factories.append(self)

        async def aclose(self) -> None:
            closed_factories.append(self.idx)

    monkeypatch.setattr(celery_mod, "LLMFactory", _SpyLLMFactory)

    runtime = celery_mod._WorkerAsyncRuntime()
    try:
        g3_low = Settings(
            _env_file=None,
            gemini_api_key=SecretStr("gem-key"),
            auditor_model="gemini-3.5-flash-lite",
            critic_model="gemini-4-hydrogen",
            gemini_thinking_level="low",
        )
        g3_high = g3_low.model_copy(update={"gemini_thinking_level": "high"})
        g3_none = g3_low.model_copy(update={"gemini_thinking_level": None})

        f1 = await runtime._ensure_llm_factory(g3_low)
        assert await runtime._ensure_llm_factory(g3_low) is f1

        f2 = await runtime._ensure_llm_factory(g3_high)
        assert f2 is not f1
        assert closed_factories == [1]

        f3 = await runtime._ensure_llm_factory(g3_none)
        assert f3 is not f2
        assert closed_factories == [1, 2]

        g25_low = Settings(
            _env_file=None,
            gemini_api_key=SecretStr("gem-key"),
            auditor_model="gemini-2.5-flash",
            critic_model="gemini-2.5-pro",
            gemini_thinking_level="low",
        )
        f4 = await runtime._ensure_llm_factory(g25_low)
        assert closed_factories == [1, 2, 3]
        assert (
            await runtime._ensure_llm_factory(
                g25_low.model_copy(update={"gemini_thinking_level": "high"})
            )
            is f4
        )
        assert (
            await runtime._ensure_llm_factory(
                g25_low.model_copy(update={"gemini_thinking_level": None})
            )
            is f4
        )
        assert closed_factories == [1, 2, 3]
    finally:
        await runtime._aclose_pools()
        runtime.shutdown()

    assert closed_factories == [1, 2, 3, 4]
