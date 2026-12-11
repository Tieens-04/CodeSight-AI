"""CA-26 Deliverable: Latency Budget (< 22s E2E) & Hard Fault-Tolerance Hardening Suite."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import random
import statistics
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import redis.asyncio as redis_async
import sqlalchemy as sa
from alembic import command
from google.genai import errors as genai_errors
from langchain_core.messages import HumanMessage
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from codesight.agents.llm_factory import (
    LLMFactory,
    StructuredInvocationResult,
    bind_pr_sla_deadline,
)
from codesight.agents.schemas import LLMAuditorDraftOutput, LLMCriticDraftOutput
from codesight.api.main import create_app
from codesight.api.routes.webhooks import CeleryWebhookDispatcher
from codesight.ast_engine.registry import ASTParserRegistry
from codesight.cli.commands.index import run_cli_index
from codesight.config_reader.repo_config import RepoConfig
from codesight.core.config import Settings
from codesight.core.ephemeral import DEFAULT_EPHEMERAL_PREFIX, async_ephemeral_workspace
from codesight.core.errors import RetryableTaskError
from codesight.core.logging import configure_logging
from codesight.core.observability import _normalize_langfuse_trace_id
from codesight.db.models import PRReview
from codesight.db.session import create_session_factory
from codesight.diff.models import (
    DiffHunk,
    DiffLine,
    FilterMetrics,
    ParsedFileDiff,
    ParsedPullRequestDiff,
)
from codesight.rag.embedder import GeminiEmbedder
from codesight.rag.models import EMBEDDING_DIMENSIONS, QdrantZeroCodePoint
from codesight.rag.qdrant_store import QdrantZeroCodeStore
from codesight.rag.retriever import HybridContextRetriever
from codesight.worker.celery_app import CodeSightTask, create_celery_app
from codesight.worker.pr_review_runner import Sprint3PRReviewRunner
from codesight.worker.sha_cache import SHA_CACHE_KEY_PREFIX
from codesight.worker.supersede_lock import AsyncSupersedeLock
from tests._helpers import (
    RecordingCelery,
    b64_encode,
    generate_ephemeral_rsa_pair,
    make_alembic_config,
    sha1_blob,
    sign_github_body,
)
from tests.integration.test_week3_full_pipeline_e2e import (
    ALL_M3_CANARIES,
    E2E_WEBHOOK_SECRET,
    PY_GH_ID,
    PY_REPO_SLUG,
    TS_GH_ID,
    TS_REPO_SLUG,
    SlidingWindowRPMPacer,
    _build_10_pr_scenarios,
    _build_python_base_repo,
    _build_ts_base_repo,
    _cleanup_m3_resources,
    _fetch_langfuse_trace_with_retry,
    _MockGitHubHub,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


@asynccontextmanager
async def _isolated_session_factory(dsn: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    await asyncio.to_thread(command.upgrade, make_alembic_config(dsn, REPO_ROOT), "head")
    engine = create_async_engine(dsn, pool_size=5, pool_pre_ping=True)
    factory = create_session_factory(engine)
    try:
        yield factory
    finally:
        await engine.dispose()


def _make_sample_diff(file_path: str, *, before_text: str, after_text: str) -> str:
    after_lines = after_text.splitlines()
    before_lines = before_text.splitlines()
    hunk_lines = [f"-{line}" for line in before_lines] + [f"+{line}" for line in after_lines]
    body = "\n".join(hunk_lines)
    old_short = sha1_blob(before_text.encode())[:7]
    new_short = sha1_blob(after_text.encode())[:7]
    return (
        f"diff --git a/{file_path} b/{file_path}\n"
        f"index {old_short}..{new_short} 100644\n"
        f"--- a/{file_path}\n"
        f"+++ b/{file_path}\n"
        f"@@ -1,{len(before_lines)} +1,{len(after_lines)} @@\n"
        f"{body}\n"
    )


def _build_hermetic_runner_transport(
    *,
    files_after: Mapping[str, str],
    diff_text: str,
    config_yaml: str | None = None,
    stage_delay: float = 0.0,
    timeline: list[tuple[str, float, float]] | None = None,
    published_reviews: list[dict[str, Any]] | None = None,
    completed_checks: list[dict[str, Any]] | None = None,
) -> httpx.AsyncBaseTransport:
    sha_to_content = {sha1_blob(src.encode("utf-8")): src for src in files_after.values()}
    path_shas = {path: sha1_blob(src.encode("utf-8")) for path, src in files_after.items()}

    async def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        started_ts = time.perf_counter()
        if stage_delay > 0:
            await asyncio.sleep(stage_delay)

        def _finish(resp: httpx.Response) -> httpx.Response:
            if timeline is not None:
                timeline.append((f"{request.method}:{path}", started_ts, time.perf_counter()))
            return resp

        if path.endswith("/contents/.codesight.yaml"):
            if config_yaml is None:
                return _finish(httpx.Response(404, json={"message": "Not Found"}))
            return _finish(
                httpx.Response(
                    200,
                    json={
                        "type": "file",
                        "size": len(config_yaml.encode("utf-8")),
                        "encoding": "base64",
                        "content": b64_encode(config_yaml.encode("utf-8")),
                    },
                )
            )
        if path.endswith("/contents/.codesight.yml"):
            return _finish(httpx.Response(404, json={"message": "Not Found"}))
        if path.endswith("/check-runs") and request.method == "POST":
            return _finish(httpx.Response(201, json={"id": 901, "status": "in_progress"}))
        if "/check-runs/" in path and request.method == "PATCH":
            if completed_checks is not None:
                completed_checks.append(json.loads(request.content.decode("utf-8")))
            return _finish(httpx.Response(200, json={"id": 901, "status": "completed"}))
        if path.endswith("/pulls/1") and request.method == "GET":
            accept = request.headers.get("accept", "")
            if "diff" in accept:
                return _finish(
                    httpx.Response(
                        200,
                        content=diff_text.encode("utf-8"),
                        headers={"content-type": "text/plain"},
                    )
                )
            return _finish(httpx.Response(200, json={"number": 1}))
        if path.endswith("/pulls/1/files"):
            page = int(parse_qs(urlsplit(str(request.url)).query).get("page", ["1"])[0])
            if page > 1:
                return _finish(httpx.Response(200, json=[]))
            return _finish(
                httpx.Response(
                    200,
                    json=[
                        {"filename": fp, "status": "modified", "sha": sha}
                        for fp, sha in path_shas.items()
                    ],
                )
            )
        if "/git/blobs/" in path:
            blob_sha = path.rsplit("/", 1)[-1]
            src = sha_to_content.get(blob_sha, "")
            return _finish(
                httpx.Response(
                    200,
                    json={"encoding": "base64", "content": b64_encode(src.encode("utf-8"))},
                )
            )
        if path.endswith("/reviews") and request.method == "POST":
            payload = json.loads(request.content.decode("utf-8"))
            if published_reviews is not None:
                published_reviews.append(payload)
            return _finish(
                httpx.Response(
                    201,
                    json={
                        "id": 777,
                        "html_url": "https://github.com/acme/repo/pull/1#pullrequestreview-777",
                        "state": "COMMENTED",
                    },
                )
            )
        return _finish(httpx.Response(404, json={"message": f"Unhandled {request.method} {path}"}))

    return httpx.MockTransport(_handler)


def _make_hermetic_llm_factory(settings: Settings) -> LLMFactory:
    async def _fake_invoker(
        role: str,
        model_name: str,
        schema: type[Any],
        messages: Sequence[Any],
        config: Any,
    ) -> StructuredInvocationResult[Any]:
        _ = (model_name, schema, messages, config)
        if role == "critic":
            return StructuredInvocationResult(
                parsed=LLMCriticDraftOutput(verdicts=[]),
                model_name="gemini-2.5-flash",
                input_tokens=50,
                output_tokens=10,
                total_tokens=60,
                estimated_cost_usd=0.0,
                latency_ms=5.0,
                attempts=1,
            )
        return StructuredInvocationResult(
            parsed=LLMAuditorDraftOutput(findings=[]),
            model_name="gemini-2.5-flash",
            input_tokens=80,
            output_tokens=15,
            total_tokens=95,
            estimated_cost_usd=0.0,
            latency_ms=5.0,
            attempts=1,
        )

    return LLMFactory(settings=settings, structured_invoker=_fake_invoker, rng=random.Random(42))


async def _cleanup_repo_redis_keys(redis_client: redis_async.Redis, repo_id: str) -> None:
    for pattern in (
        f"{SHA_CACHE_KEY_PREFIX}:{repo_id}:*",
        f"pr_active*:{repo_id}:*",
        f"pr_publish_receipt:{repo_id}:*",
    ):
        keys = [str(k) async for k in redis_client.scan_iter(match=pattern)]
        if keys:
            await redis_client.delete(*keys)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_ca26_3stage_concurrency_overlap_and_deferred_flush(
    isolated_qdrant_collection: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove 3-stage concurrency overlaps and phase timing JSON log labels + trace_id."""
    before_src = "def calc(x: int) -> int:\n    return x + 1\n"
    after_src = "def calc(x: int) -> int:\n    return x + 2\n"
    diff_text = _make_sample_diff("src/calc.py", before_text=before_src, after_text=after_src)

    log_buf = io.StringIO()
    configure_logging(level="INFO", service_name="codesight-ca26-stage", stream=log_buf)

    settings = Settings(
        _env_file=None,
        github_token=SecretStr("ghp_hermetic_stage_token_123456"),
        gemini_api_key=SecretStr("gemini-hermetic-key-123456"),
        qdrant_collection_name=isolated_qdrant_collection,
        langfuse_tracing_enabled=False,
    )
    timeline: list[tuple[str, float, float]] = []
    published_reviews: list[dict[str, Any]] = []
    completed_checks: list[dict[str, Any]] = []
    flush_events: list[tuple[str, float]] = []

    class _DelayedEmbedder(GeminiEmbedder):
        async def embed_query(
            self,
            query_text: str,
            *,
            fast_fail: bool = False,
            timeout_seconds: float = 4.0,
        ) -> tuple[float, ...]:
            _ = (query_text, fast_fail, timeout_seconds)
            flush_events.append(("embed_query_start", time.perf_counter()))
            await asyncio.sleep(0.15)
            flush_events.append(("embed_query_end", time.perf_counter()))
            return tuple([1.0 / (EMBEDDING_DIMENSIONS**0.5)] * EMBEDDING_DIMENSIONS)

    class _DelayedTelemetrySession:
        def __init__(self) -> None:
            self.callbacks: tuple[Any, ...] = ()
            self.telemetry_status = SimpleNamespace(
                enabled=True,
                status="disabled",
                trace_id="t1",
                exporter="none",
            )

        def abort_and_close(self) -> None:
            flush_events.append(("abort", time.perf_counter()))

        async def aflush_and_close(self, *, timeout_seconds: float = 2.0) -> Any:
            _ = timeout_seconds
            flush_events.append(("flush_start", time.perf_counter()))
            await asyncio.sleep(0.12)
            flush_events.append(("flush_end", time.perf_counter()))
            return self.telemetry_status

    import codesight.agents.graph as graph_mod

    monkeypatch.setattr(
        graph_mod,
        "create_langfuse_trace_session",
        lambda **_kw: _DelayedTelemetrySession(),
    )

    transport = _build_hermetic_runner_transport(
        files_after={"src/calc.py": after_src},
        diff_text=diff_text,
        config_yaml="min_debt_score: 60\nreview_action: COMMENT\n",
        stage_delay=0.12,
        timeline=timeline,
        published_reviews=published_reviews,
        completed_checks=completed_checks,
    )
    redis_client = redis_async.Redis.from_url(
        settings.redis_url, decode_responses=True, socket_timeout=1.5
    )
    qdrant_store = QdrantZeroCodeStore(settings=settings)
    embedder = _DelayedEmbedder(
        client=SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace())),  # type: ignore[arg-type]
    )
    delivery_id = f"ca26-stage-{int(time.time() * 1000)}"
    repo_id = str(uuid.uuid4())

    try:
        async with httpx.AsyncClient(transport=transport) as http_client:
            runner = Sprint3PRReviewRunner(
                settings=settings,
                http_client=http_client,
                redis_client=redis_client,
                qdrant_store=qdrant_store,
                embedder=embedder,
                llm_factory=_make_hermetic_llm_factory(settings),
            )
            res = await runner.execute(
                {
                    "repo_id": repo_id,
                    "repo_full_name": "acme/repo",
                    "pr_number": 1,
                    "head_sha": "b" * 40,
                    "base_sha": "c" * 40,
                    "default_branch": "main",
                    "delivery_id": delivery_id,
                }
            )
            assert res["status"] == "completed"
    finally:
        try:
            await qdrant_store.aclose()
        finally:
            try:
                await _cleanup_repo_redis_keys(redis_client, repo_id)
            finally:
                await redis_client.aclose()

    assert len(published_reviews) == 1
    assert len(completed_checks) == 1
    stage1_starts = [
        start_ts
        for label, start_ts, _ in timeline
        if (
            label.endswith("/contents/.codesight.yaml")
            or label.endswith("/check-runs")
            or label.endswith("/pulls/1")
            or label.endswith("/pulls/1/files")
        )
    ]
    assert len(stage1_starts) >= 4
    assert (max(stage1_starts) - min(stage1_starts)) < 0.25

    _, post_review_start, post_review_end = next(
        item for item in timeline if item[0].endswith("/reviews")
    )
    _ = post_review_start
    _, blob_start, blob_end = next(item for item in timeline if "/git/blobs/" in item[0])
    _, patch_start, patch_end = next(
        item for item in timeline if item[0].startswith("PATCH:") and "/check-runs/" in item[0]
    )
    flush_start_ts = next(ts for label, ts in flush_events if label == "flush_start")
    flush_end_ts = next(ts for label, ts in flush_events if label == "flush_end")
    embed_start_ts = next(ts for label, ts in flush_events if label == "embed_query_start")
    embed_end_ts = next(ts for label, ts in flush_events if label == "embed_query_end")

    # Stage-2 overlap: [embed_start, embed_end] overlaps [blob_start, blob_end].
    assert embed_start_ts < blob_end
    assert blob_start < embed_end_ts
    # Stage-3 overlap: deferred flush runs AFTER POST /reviews and overlaps PATCH /check-runs.
    assert flush_start_ts >= post_review_end
    assert patch_start < flush_end_ts
    assert flush_start_ts < patch_end

    # Verify JSON phase timing labels + trace_id in structured logs.
    log_records = [
        json.loads(line) for line in log_buf.getvalue().splitlines() if line.strip().startswith("{")
    ]
    ai_timings = next(r for r in log_records if r.get("event") == "ai_pipeline_phase_timings")
    runner_done = next(r for r in log_records if r.get("event") == "worker_pr_review_completed")
    assert ai_timings["trace_id"] == delivery_id
    assert runner_done["trace_id"] == delivery_id
    assert isinstance(ai_timings["rag_ast_ms"], int)
    assert isinstance(ai_timings["llm_graph_ms"], int)
    assert isinstance(runner_done["pre_review_ms"], int)
    assert isinstance(runner_done["publish_ms"], int)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_ca26_fault_tolerance_429_timeout_celery_retry_and_supersede(
    isolated_qdrant_collection: str,
) -> None:
    """Verify 429/Timeout Qdrant survival, SLA Celery retry, and real Redis supersede."""
    settings = Settings(
        _env_file=None,
        qdrant_collection_name=isolated_qdrant_collection,
        gemini_api_key=SecretStr("gemini-fault-test-123456"),
    )

    class _FaultEmbedClient:
        def __init__(self, mode: str) -> None:
            self.mode = mode
            self.aio = SimpleNamespace(models=self)

        async def embed_content(self, **_kwargs: Any) -> Any:
            if self.mode == "hang":
                await asyncio.sleep(1.0)
                return SimpleNamespace(
                    embeddings=[SimpleNamespace(values=[1.0] * EMBEDDING_DIMENSIONS)]
                )
            if self.mode == "timeout_err":
                raise httpx.ReadTimeout("simulated embedding timeout")
            raise genai_errors.ClientError(
                429,
                {"error": {"message": "429 Too Many Requests", "details": []}},
                SimpleNamespace(headers={"Retry-After": "30"}),
            )

    qdrant_store = QdrantZeroCodeStore(settings=settings)
    await qdrant_store.ensure_collection()
    caller_vec = tuple([1.0 / (EMBEDDING_DIMENSIONS**0.5)] * EMBEDDING_DIMENSIONS)
    await qdrant_store.upsert_points(
        [
            QdrantZeroCodePoint(
                point_id=str(uuid.uuid4()),
                vector=caller_vec,
                payload={
                    "repo_full_name": "acme/repo",
                    "file_path": "src/auth_caller.py",
                    "blob_sha": "c" * 40,
                    "chunk_type": "code",
                    "language": "python",
                    "symbol_name": "login_handler",
                    "symbol_kind": "function",
                    "start_line": 10,
                    "end_line": 22,
                    "signature": "def login_handler(token: str) -> bool:",
                    "called_symbols": ["check_token"],
                    "imports": ["from src.auth import check_token"],
                    "cyclomatic_complexity": 2,
                },
            )
        ]
    )

    pf = ParsedFileDiff(
        file_path="src/auth.py",
        old_path="src/auth.py",
        new_path="src/auth.py",
        change_type="modified",
        hunks=(
            DiffHunk(
                hunk_id=1,
                old_start=1,
                old_count=0,
                new_start=1,
                new_count=2,
                section_header="def check_token(tok: str) -> bool:",
                lines=(
                    DiffLine(
                        kind="add",
                        content="def check_token(tok: str) -> bool:",
                        hunk_id=1,
                        left_line=None,
                        right_line=1,
                        llm_text="L1: +def check_token(tok: str) -> bool:",
                    ),
                    DiffLine(
                        kind="add",
                        content="    return bool(tok)",
                        hunk_id=1,
                        left_line=None,
                        right_line=2,
                        llm_text="L2: +    return bool(tok)",
                    ),
                ),
                annotated_text=(
                    "@@ -1,0 +1,2 @@ def check_token(tok: str) -> bool:\n"
                    "L1: +def check_token(tok: str) -> bool:\n"
                    "L2: +    return bool(tok)"
                ),
            ),
        ),
        annotated_diff="--- a/src/auth.py\n+++ b/src/auth.py",
        valid_commentable_lines={1, 2},
        right_line_to_hunk={1: 1, 2: 1},
    )
    parsed_diff = ParsedPullRequestDiff(
        files=(pf,),
        skipped_files=(),
        metrics=FilterMetrics(total_files=1, kept_files=1),
        annotated_diff=pf.annotated_diff,
    )
    file_ctx = ASTParserRegistry().resolve_pr_file(
        pf,
        after_source="def check_token(tok: str) -> bool:\n    return bool(tok)\n",
        before_source="",
    )

    try:
        # 1. Verify 429 fast-fail degrades doc_search while Qdrant gRPC callers survive.
        embedder_429 = GeminiEmbedder(
            client=_FaultEmbedClient("429"),  # type: ignore[arg-type]
            max_retries=5,
        )
        retriever_429 = HybridContextRetriever(store=qdrant_store, embedder=embedder_429)
        early_429 = retriever_429.start_early_architecture_docs_task(
            [pf], repo_full_name="acme/repo"
        )
        assert early_429 is not None
        retrieval_429 = await retriever_429.retrieve(
            [file_ctx],
            repo_full_name="acme/repo",
            parsed_diff=parsed_diff,
            prefetched_docs_task=early_429,
        )
        assert retrieval_429.doc_search_degraded is True
        assert retrieval_429.architecture_docs == ()
        assert any(c.symbol_name == "login_handler" for c in retrieval_429.callers)

        # 2. Verify Timeout fast-fail degrades doc_search cleanly while keeping callers.
        embedder_hang = GeminiEmbedder(
            client=_FaultEmbedClient("hang"),  # type: ignore[arg-type]
            max_retries=1,
        )
        t0 = time.perf_counter()
        with pytest.raises(RetryableTaskError):
            await embedder_hang.embed_query("check_token", fast_fail=True, timeout_seconds=0.05)

        embedder_to = GeminiEmbedder(
            client=_FaultEmbedClient("timeout_err"),  # type: ignore[arg-type]
            max_retries=1,
            retry_base_seconds=0.01,
            retry_cap_seconds=0.02,
        )
        retriever_to = HybridContextRetriever(store=qdrant_store, embedder=embedder_to)
        early_to = retriever_to.start_early_architecture_docs_task([pf], repo_full_name="acme/repo")
        assert early_to is not None
        retrieval_to = await retriever_to.retrieve(
            [file_ctx],
            repo_full_name="acme/repo",
            parsed_diff=parsed_diff,
            prefetched_docs_task=early_to,
        )
        assert retrieval_to.doc_search_degraded is True
        assert any(c.symbol_name == "login_handler" for c in retrieval_to.callers)
        assert (time.perf_counter() - t0) < 2.5
    finally:
        await qdrant_store.aclose()

    # 3. Verify LLMFactory + bind_pr_sla_deadline triggers Celery retry and real Redis supersede.
    class _RetryCalled(Exception):
        def __init__(self, countdown: float) -> None:
            self.countdown = countdown

    class _RateLimitModel:
        def with_structured_output(self, _schema: Any, **_kw: Any) -> Any:
            return self

        async def ainvoke(self, _messages: Sequence[Any], **_kw: Any) -> dict[str, Any]:
            raise genai_errors.ClientError(
                429,
                {"error": {"message": "429 Too Many Requests", "details": []}},
                SimpleNamespace(headers={"Retry-After": "9"}),
            )

    llm_factory = LLMFactory(
        settings=settings,
        max_retries=3,
        retry_cap_seconds=15.0,
        rng=random.Random(42),
        chat_model_builder=lambda _r, _m: _RateLimitModel(),  # type: ignore[arg-type, return-value]
    )

    class _SLATask(CodeSightTask):
        name = "codesight.test.sla_retry"

        def run(self, payload: Mapping[str, Any]) -> dict[str, str]:
            _ = payload

            async def _invoke_under_sla() -> None:
                with bind_pr_sla_deadline(2.0):
                    await llm_factory.invoke_structured(
                        role="security_auditor",
                        schema=LLMAuditorDraftOutput,
                        messages=[HumanMessage(content="check")],
                    )

            asyncio.run(_invoke_under_sla())
            return {"status": "completed"}

        def retry(self, *, exc: Exception, countdown: float, max_retries: int) -> Any:
            _ = (exc, max_retries)
            return _RetryCalled(countdown)

    repo_id = f"ca26-fault-{uuid.uuid4().hex[:8]}"
    old_sha = "a" * 40
    newer_sha = "b" * 40
    redis_client = redis_async.Redis.from_url(
        settings.redis_url, decode_responses=True, socket_timeout=1.5
    )
    supersede_lock = AsyncSupersedeLock(redis_client)
    task = _SLATask()
    task.bind(create_celery_app())

    def _exec_celery_delivery(payload: Mapping[str, Any]) -> dict[str, str]:
        task.push_request(id="task-req-ca26", retries=0, called_directly=False)
        try:
            return cast(dict[str, str], task(payload))
        finally:
            task.pop_request()

    try:
        await supersede_lock.claim_active_sha(repo_id, 1, old_sha)
        with pytest.raises(_RetryCalled) as retry_exc:
            await asyncio.to_thread(
                _exec_celery_delivery,
                {"repo_id": repo_id, "pr_number": 1, "head_sha": old_sha},
            )
        assert 9.0 <= retry_exc.value.countdown <= 10.0

        await supersede_lock.claim_active_sha(repo_id, 1, newer_sha, before_sha=old_sha)
        superseded_res = await asyncio.to_thread(
            _exec_celery_delivery,
            {"repo_id": repo_id, "pr_number": 1, "head_sha": old_sha},
        )
        assert superseded_res["status"] == "superseded"
    finally:
        try:
            keys = [str(k) async for k in redis_client.scan_iter(match=f"pr_active*:{repo_id}:*")]
            if keys:
                await redis_client.delete(*keys)
        finally:
            await redis_client.aclose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_ca26_huge_pr_over_40_files_risk_cap_max_batches_and_no_sha_cache() -> None:
    """Verify >40 file risk cap, max_diff_batches cap, no untested penalty, and 0 SHA writes."""
    files_after: dict[str, str] = {
        "src/auth/jwt_guard.py": "def verify_jwt(tok: str) -> bool:\n    return bool(tok)\n",
        "src/db/payment_repo.py": "def charge_card(cid: str) -> bool:\n    return True\n",
        "docs/readme_extra.md": "# Notes\nLine 1\n",
        "tests/test_extra.py": "def test_ok():\n    total = 1 + 2\n    assert total == 3\n",
    }
    for i in range(46):
        files_after[f"src/modules/mod_{i:02d}.py"] = (
            f"def fn_{i:02d}(x: int) -> int:\n"
            + "\n".join(
                f"    x += {j} * 1000001  # large_pr_batch_padding_segment_{i:02d}"
                for j in range(90)
            )
            + "\n    return x\n"
        )

    diff_chunks = [
        _make_sample_diff(fp, before_text="", after_text=src) for fp, src in files_after.items()
    ]
    full_diff = "".join(diff_chunks)

    settings = Settings(
        _env_file=None,
        github_token=SecretStr("ghp_huge_pr_token_123456"),
        gemini_api_key=SecretStr("gemini-huge-pr-key-123456"),
        max_reviewable_files=40,
        max_diff_batches=2,
        langfuse_tracing_enabled=False,
    )
    published_reviews: list[dict[str, Any]] = []
    transport = _build_hermetic_runner_transport(
        files_after=files_after,
        diff_text=full_diff,
        published_reviews=published_reviews,
    )
    redis_client = redis_async.Redis.from_url(
        settings.redis_url, decode_responses=True, socket_timeout=1.5
    )
    repo_id = "22222222-2222-2222-2222-222222222222"
    head_sha = "d" * 40
    await _cleanup_repo_redis_keys(redis_client, repo_id)

    try:
        async with httpx.AsyncClient(transport=transport) as http_client:
            runner = Sprint3PRReviewRunner(
                settings=settings,
                http_client=http_client,
                redis_client=redis_client,
                llm_factory=_make_hermetic_llm_factory(settings),
            )
            res = await runner.execute(
                {
                    "repo_id": repo_id,
                    "repo_full_name": "acme/repo",
                    "pr_number": 1,
                    "head_sha": head_sha,
                    "base_sha": "e" * 40,
                    "default_branch": "main",
                    "delivery_id": f"ca26-huge-{int(time.time() * 1000)}",
                }
            )
            assert res["status"] == "completed"

        assert len(published_reviews) == 1
        summary = published_reviews[0]["body"]
        assert "Large PR Safety Cap Applied" in summary
        assert "`10` lower-risk overflow file(s) skipped" in summary
        assert "max_diff_batches" in summary
        assert "Test Coverage Guard" not in summary
        assert "Untested: `-0.00`" in summary
        assert "src/auth/jwt_guard.py" in summary
        assert "src/db/payment_repo.py" in summary
        assert "docs/readme_extra.md" not in summary

        written_keys = [
            k async for k in redis_client.scan_iter(match=f"{SHA_CACHE_KEY_PREFIX}:{repo_id}:*")
        ]
        assert written_keys == []
    finally:
        try:
            await _cleanup_repo_redis_keys(redis_client, repo_id)
        finally:
            await redis_client.aclose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_ca26_malformed_yaml_and_nfr3_zero_secret_logs_and_zero_temp_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Audit malformed YAML fallback, 0 secret leaks in JSON logs, and 0 leftover temp dirs."""
    secret_gemini = "AIzaSyHermeticSecretLeakCheck123456"
    secret_github = "ghp_HermeticSecretGitHubToken987654"
    secret_langfuse = "sk-lf-HermeticSecretLangfuse555666"
    secret_db_dsn = "postgresql+asyncpg://csuser:SuperDbSecretPass99@localhost:5433/codesight"
    secret_redis_url = "redis://:SuperRedisSecretPass88@localhost:6381/0"
    monkeypatch.setenv("GEMINI_API_KEY", secret_gemini)
    monkeypatch.setenv("GITHUB_TOKEN", secret_github)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", secret_langfuse)
    monkeypatch.setenv("DATABASE_URL", secret_db_dsn)
    monkeypatch.setenv("REDIS_URL", secret_redis_url)

    log_buf = io.StringIO()
    configure_logging(level="INFO", service_name="codesight-audit", stream=log_buf)

    temp_root = Path(tempfile.gettempdir())
    before_temp_entries = await asyncio.to_thread(
        lambda: {p.name for p in temp_root.glob(f"{DEFAULT_EPHEMERAL_PREFIX}*")}
    )

    # Exercise ephemeral workspace under normal exit, CancelledError, and TimeoutError.
    async with async_ephemeral_workspace() as ws_ok:
        (ws_ok / "temp.py").write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(asyncio.CancelledError):
        async with async_ephemeral_workspace() as ws_cancel:
            (ws_cancel / "cancel.py").write_text("x = 2\n", encoding="utf-8")
            raise asyncio.CancelledError()
    with pytest.raises(TimeoutError):
        async with async_ephemeral_workspace() as ws_to:
            (ws_to / "timeout.py").write_text("x = 3\n", encoding="utf-8")
            raise TimeoutError("simulated workspace timeout")

    src = "def ping() -> str:\n    return 'pong'\n"
    diff_text = _make_sample_diff("src/ping.py", before_text="", after_text=src)
    settings = Settings(
        _env_file=None,
        github_token=SecretStr(secret_github),
        gemini_api_key=SecretStr(secret_gemini),
        langfuse_secret_key=SecretStr(secret_langfuse),
        langfuse_tracing_enabled=False,
    )
    published_reviews: list[dict[str, Any]] = []
    transport = _build_hermetic_runner_transport(
        files_after={"src/ping.py": src},
        diff_text=diff_text,
        config_yaml="min_debt_score: [invalid_yaml\nreview_action: INVALID\n",
        published_reviews=published_reviews,
    )
    redis_client = redis_async.Redis.from_url(
        settings.redis_url, decode_responses=True, socket_timeout=1.5
    )
    repo_id = str(uuid.uuid4())

    try:
        async with httpx.AsyncClient(transport=transport) as http_client:
            runner = Sprint3PRReviewRunner(
                settings=settings,
                http_client=http_client,
                redis_client=redis_client,
                llm_factory=_make_hermetic_llm_factory(settings),
            )
            res = await runner.execute(
                {
                    "repo_id": repo_id,
                    "repo_full_name": "acme/repo",
                    "pr_number": 1,
                    "head_sha": "f" * 40,
                    "base_sha": "0" * 40,
                    "default_branch": "main",
                    "delivery_id": f"ca26-audit-{int(time.time() * 1000)}",
                }
            )
            assert res["status"] == "completed"
    finally:
        try:
            await _cleanup_repo_redis_keys(redis_client, repo_id)
        finally:
            await redis_client.aclose()

    # Emit real log + exception records containing all 5 secrets to verify redaction actually runs.
    audit_log = logging.getLogger("codesight.ca26.audit_probe")
    try:
        raise RuntimeError(
            f"Leak test {secret_gemini} {secret_github} {secret_langfuse} "
            f"{secret_db_dsn} {secret_redis_url}"
        )
    except RuntimeError:
        audit_log.exception("nfr3_secret_probe %s", secret_db_dsn)

    after_temp_entries = await asyncio.to_thread(
        lambda: {p.name for p in temp_root.glob(f"{DEFAULT_EPHEMERAL_PREFIX}*")}
    )
    assert after_temp_entries == before_temp_entries

    raw_logs = log_buf.getvalue()
    assert "[REDACTED]" in raw_logs
    for leaked_secret in (
        secret_gemini,
        secret_github,
        secret_langfuse,
        "SuperDbSecretPass99",
        "SuperRedisSecretPass88",
    ):
        assert leaked_secret not in raw_logs
    assert "repo_config_invalid_fallback" in raw_logs
    assert len(published_reviews) == 1
    assert RepoConfig().config_hash in published_reviews[0]["body"]


@pytest.mark.live
@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    os.getenv("CODESIGHT_RUN_LIVE_CA26_LATENCY") != "1",
    reason=(
        "Opt-in live Gemini + Langfuse 10-PR E2E latency benchmark "
        "(CODESIGHT_RUN_LIVE_CA26_LATENCY=1)."
    ),
)
async def test_ca26_live_10_pr_full_webhook_to_publish_e2e_latency_under_22s(
    isolated_postgres_dsn: str,
    isolated_qdrant_collection: str,
    guard_validator: Any,
) -> None:
    """Measure live 10-PR Webhook-to-Publish E2E latency (cold SHA cache) asserting mean < 22.0s."""
    b64_pem, _ = generate_ephemeral_rsa_pair()
    live_settings = Settings().model_copy(
        update={
            "qdrant_collection_name": isolated_qdrant_collection,
            "github_app_id": "10026",
            "github_private_key": SecretStr(b64_pem),
            "github_webhook_secret": SecretStr(E2E_WEBHOOK_SECRET),
            "github_token": SecretStr("ghp_ca26_live_mock_pub"),
            "index_embed_code_chunks": True,
        }
    )
    assert live_settings.has_gemini_api_key, "GEMINI_API_KEY is required for live CA-26 gate."
    assert live_settings.has_langfuse_credentials, (
        "LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are required for live CA-26 gate."
    )

    py_base = _build_python_base_repo()
    ts_base = _build_ts_base_repo()
    scenarios = _build_10_pr_scenarios(py_base, ts_base)
    scenarios_by_id = {sc.pr_id: sc for sc in scenarios}
    hub = _MockGitHubHub(
        repos_base={PY_REPO_SLUG: py_base, TS_REPO_SLUG: ts_base},
        scenarios=scenarios,
    )
    pacer = SlidingWindowRPMPacer(max_calls_per_window=8, window_seconds=60.0)
    live_llm = LLMFactory(settings=live_settings)
    live_embedder = GeminiEmbedder(settings=live_settings)

    async with _isolated_session_factory(isolated_postgres_dsn) as session_factory:
        redis_client = redis_async.Redis.from_url(
            live_settings.redis_url, decode_responses=True, socket_timeout=1.5
        )
        store = QdrantZeroCodeStore(settings=live_settings)
        receipt_keys_to_clean: list[str] = []
        try:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(hub.handler),
            ) as http_client:
                await run_cli_index(
                    PY_REPO_SLUG,
                    settings=live_settings,
                    http_client=http_client,
                    redis_client=redis_client,
                    session_factory=session_factory,
                    store=store,
                    embedder=live_embedder,
                )
                await run_cli_index(
                    TS_REPO_SLUG,
                    settings=live_settings,
                    http_client=http_client,
                    redis_client=redis_client,
                    session_factory=session_factory,
                    store=store,
                    embedder=live_embedder,
                )

                celery_recorder = RecordingCelery()
                app = create_app(
                    settings=live_settings,
                    session_factory=session_factory,
                    webhook_dispatcher=CeleryWebhookDispatcher(
                        celery_recorder,
                        redis_client=redis_client,
                    ),
                )
                runner = Sprint3PRReviewRunner(
                    settings=live_settings,
                    session_factory=session_factory,
                    redis_client=redis_client,
                    http_client=http_client,
                    qdrant_store=store,
                    embedder=live_embedder,
                    llm_factory=live_llm,
                    span_exporter=None,
                )

                latencies_s: list[float] = []
                trace_ids: list[str] = []
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                ) as api_client:
                    for idx, sc in enumerate(scenarios, start=1):
                        # Pace strictly BETWEEN PRs so RPM sleep does not distort E2E latency.
                        await pacer.wait_for_slot(estimated_calls=4)
                        repo_gh_id = PY_GH_ID if sc.language == "python" else TS_GH_ID
                        webhook_body = json.dumps(
                            {
                                "action": "opened",
                                "number": sc.pr_number,
                                "installation": {"id": 9100},
                                "repository": {
                                    "id": repo_gh_id,
                                    "full_name": sc.repo_slug,
                                    "default_branch": "main",
                                },
                                "pull_request": {
                                    "number": sc.pr_number,
                                    "head": {"sha": sc.head_sha},
                                    "base": {"sha": "base0000", "ref": "main"},
                                },
                            }
                        ).encode("utf-8")
                        delivery_id = uuid.uuid4().hex
                        t0 = time.perf_counter()
                        resp = await api_client.post(
                            "/api/v1/webhooks/github",
                            content=webhook_body,
                            headers={
                                "X-GitHub-Event": "pull_request",
                                "X-GitHub-Delivery": delivery_id,
                                "X-Hub-Signature-256": sign_github_body(
                                    webhook_body, E2E_WEBHOOK_SECRET
                                ),
                                "Content-Type": "application/json",
                            },
                        )
                        assert resp.status_code == 202
                        ack_elapsed = time.perf_counter() - t0
                        assert ack_elapsed < 0.30, f"Webhook ACK too slow: {ack_elapsed:.3f}s"

                        dispatched = celery_recorder.dispatched[-1]
                        task_payload = dispatched["payload"]
                        receipt_keys_to_clean.append(
                            f"pr_publish_receipt:{task_payload['repo_id']}:{sc.pr_number}:{sc.head_sha}:{delivery_id}"
                        )
                        result = await runner.execute(task_payload)
                        total_e2e_s = time.perf_counter() - t0
                        assert result["status"] == "completed"
                        assert total_e2e_s < 25.0, f"{sc.pr_id} exceeded 25s: {total_e2e_s:.2f}s"
                        latencies_s.append(total_e2e_s)
                        trace_ids.append(_normalize_langfuse_trace_id(result["trace_id"]))
                        logging.getLogger("ca26.live").info(
                            "PR %d/10 %s: ack=%.3fs e2e=%.2fs",
                            idx,
                            sc.pr_id,
                            ack_elapsed,
                            total_e2e_s,
                        )
                        pacer.record_calls(4)

                mean_s = statistics.mean(latencies_s)
                logging.getLogger("ca26.live").info(
                    "CA-26 Live 10-PR mean=%.2fs max=%.2fs samples=%s",
                    mean_s,
                    max(latencies_s),
                    [round(x, 2) for x in latencies_s],
                )
                assert mean_s < 22.0, (
                    f"10-PR live mean E2E latency {mean_s:.2f}s >= 22.0s "
                    f"(samples={[round(x, 2) for x in latencies_s]})"
                )
                assert len(hub.published_reviews) == 10
                for record in hub.published_reviews:
                    sc = scenarios_by_id[record["pr_id"]]
                    payload = record["payload"]
                    diff_map = guard_validator.map_right_hunk_lines(sc.diff_text)
                    v_errors = guard_validator.validate_review_comments(
                        diff_map, payload.get("comments", [])
                    )
                    assert v_errors == []

                assert live_settings.langfuse_public_key and live_settings.langfuse_secret_key
                trace_resp = await _fetch_langfuse_trace_with_retry(
                    host=live_settings.langfuse_host,
                    public_key=live_settings.langfuse_public_key,
                    secret_key=live_settings.langfuse_secret_key.get_secret_value(),
                    trace_id=trace_ids[-1],
                )
                assert trace_resp.status_code == 200, (
                    f"Langfuse Cloud trace {trace_ids[-1]} lookup failed: {trace_resp.status_code}"
                )
                assert len(trace_resp.json().get("data", [])) > 0
                for canary in ALL_M3_CANARIES:
                    assert canary not in trace_resp.text, (
                        f"NFR-3 canary leaked into Langfuse Cloud trace: {canary}"
                    )

                async with session_factory() as verify_sess:
                    completed_rows = (
                        await verify_sess.scalars(
                            sa.select(PRReview).where(PRReview.status == "completed")
                        )
                    ).all()
                    assert len(completed_rows) == 10
        finally:
            try:
                if receipt_keys_to_clean:
                    await redis_client.delete(*receipt_keys_to_clean)
            except Exception:
                pass
            await _cleanup_m3_resources(
                session_factory=session_factory,
                redis_client=redis_client,
                store=store,
                embedder=live_embedder,
            )
