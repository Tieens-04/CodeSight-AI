"""Unit tests for NFR-3 JSON log redaction, PR safety caps, fast-fail embedder, and SLA budgets."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import random
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import structlog
from google.genai import errors as genai_errors
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, SecretStr

from codesight.agents.graph import (
    DeferredTelemetryHandle,
    ReviewGraphConfig,
    run_pr_review_graph,
    split_parsed_diff_into_batches,
)
from codesight.agents.llm_factory import (
    LLMFactory,
    StructuredInvocationResult,
    bind_pr_sla_deadline,
)
from codesight.agents.schemas import (
    LLMAuditorDraftOutput,
    LLMCriticDraftOutput,
    TelemetryStatus,
    UnreviewableDiffSegment,
)
from codesight.config_reader.repo_config import RepoConfig, RepoConfigLoader
from codesight.core.config import Settings
from codesight.core.errors import RateLimitTaskError, RetryableTaskError
from codesight.core.logging import configure_logging
from codesight.diff.file_filter import cap_reviewable_files_by_risk
from codesight.diff.models import (
    DiffHunk,
    DiffLine,
    FilterMetrics,
    FilterReason,
    ParsedFileDiff,
    ParsedPullRequestDiff,
)
from codesight.rag.embedder import GeminiEmbedder
from codesight.rag.models import EMBEDDING_DIMENSIONS, ZeroCodeViolationError
from codesight.rag.retriever import build_diff_architecture_query
from codesight.scoring.debt_scorer import DebtScoreBreakdown
from codesight.scoring.report_composer import ReportComposer, evaluate_smart_quality_gate
from codesight.vcs._http import DEFAULT_HTTP_LIMITS, build_http2_client
from codesight.vcs.blob_fetcher import GitHubBlobFetcher
from codesight.vcs.github_auth import GitHubAuthError, GitHubAuthProvider
from codesight.vcs.github_pr_client import GitHubPullRequestClient
from codesight.worker.ai_review_pipeline import execute_ai_pr_review
from codesight.worker.pr_review_runner import Sprint3PRReviewRunner
from tests._helpers import b64_encode


def _make_parsed_file(
    file_path: str,
    *,
    added_lines: int = 3,
    hunk_id: int = 1,
    change_type: str = "modified",
    code_lines: Sequence[str] | None = None,
) -> ParsedFileDiff:
    contents = (
        list(code_lines) if code_lines is not None else [f"x_{i} = {i}" for i in range(added_lines)]
    )
    lines = tuple(
        DiffLine(
            kind="add",
            content=line_txt,
            hunk_id=hunk_id,
            left_line=None,
            right_line=i + 1,
            llm_text=f"L{i + 1}: +{line_txt}",
        )
        for i, line_txt in enumerate(contents)
    )
    body = "\n".join(dl.llm_text for dl in lines)
    hunk = DiffHunk(
        hunk_id=hunk_id,
        old_start=1,
        old_count=0,
        new_start=1,
        new_count=len(contents),
        section_header="def handler():",
        lines=lines,
        annotated_text=f"@@ -1,0 +1,{len(contents)} @@ def handler():\n{body}",
    )
    return ParsedFileDiff(
        file_path=file_path,
        old_path=file_path,
        new_path=file_path,
        change_type=cast(Any, change_type),
        hunks=(hunk,),
        annotated_diff=f"--- a/{file_path}\n+++ b/{file_path}\n{hunk.annotated_text}",
        valid_commentable_lines=set(range(1, len(contents) + 1)),
        right_line_to_hunk={i: hunk_id for i in range(1, len(contents) + 1)},
        blob_sha="a" * 40,
    )


def test_structlog_redacts_keys_regexes_env_secrets_and_tracebacks_while_keeping_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify NFR-3 redaction across structlog, non-str objects, circular refs, and tracebacks."""
    runtime_secret = "super_runtime_env_secret_987654"
    monkeypatch.setenv("GEMINI_API_KEY", runtime_secret)
    monkeypatch.delenv("REDIS_URL", raising=False)

    buf = io.StringIO()
    configure_logging(level="INFO", service_name="codesight-test", stream=buf)
    log = structlog.get_logger("codesight.test.redaction")

    circular_dict: dict[str, Any] = {"token": "ghr_1234567890abcdef"}
    circular_dict["self"] = circular_dict
    circular_list: list[Any] = ["Basic dXNlcjpzZWNyZXQ="]
    circular_list.append(circular_list)

    jwt_tok = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyMTIzIn0.sig1234567890"
    log.info(
        "redaction_probe",
        api_key="raw-secret-key",
        **{
            "X-Api-Key": "header-secret-1",
            "X-Auth-Token": "header-secret-2",
            "ghp_secretKeyInKey123": "key-leak-check",
        },
        secret_obj=SecretStr("secret-str-value-999"),
        err_obj=RuntimeError("Upstream rejected Bearer tok_abcdef123456"),
        url_obj=httpx.URL("https://user:topsecretpass@example.com/hook?token=abc12345&ok=1"),
        raw_bytes=b"Authorization: Basic dXNlcjpzZWNyZXQ=",
        token_set={"ghr_1234567890abcdef", jwt_tok},
        redis_pw_only="redis://:redisSecretPass99@localhost:6381/0",
        pg_dsn="postgresql+asyncpg://cs:pgSecret99@localhost:5433/codesight",
        truncated_pem="-----BEGIN RSA PRIVATE KEY-----\nMIIEOWIBAAKCAQEA_TRUNCATED",
        nested={"github_token": "ghp_1234567890abcdef", "items": [f"val={runtime_secret}"]},
        circular_dict=circular_dict,
        circular_list=circular_list,
        tokens_saved_pct=62.5,
        input_tokens=1400,
    )

    std_logger = logging.getLogger("codesight.stdlib.probe")
    try:
        raise RuntimeError(f"Upstream rejected Bearer tok_abcdef123456 and {runtime_secret}")
    except RuntimeError:
        std_logger.exception("stdlib failure with sk-lf-secret123456789")

    records = [json.loads(line) for line in buf.getvalue().strip().splitlines()]
    assert len(records) == 2

    rec0 = records[0]
    raw_line0 = json.dumps(rec0)
    for forbidden in (
        "raw-secret-key",
        "header-secret-1",
        "header-secret-2",
        "ghp_secretKeyInKey123",
        "secret-str-value-999",
        "tok_abcdef123456",
        "topsecretpass",
        "abc12345",
        "dXNlcjpzZWNyZXQ=",
        "ghr_1234567890abcdef",
        jwt_tok,
        "redisSecretPass99",
        "pgSecret99",
        "MIIEOWIBAAKCAQEA_TRUNCATED",
        runtime_secret,
    ):
        assert forbidden not in raw_line0

    assert rec0["api_key"] == "[REDACTED]"
    assert rec0["X-Api-Key"] == "[REDACTED]"
    assert rec0["X-Auth-Token"] == "[REDACTED]"
    assert rec0["secret_obj"] == "[REDACTED]"
    assert "ok=1" in rec0["url_obj"]
    assert rec0["circular_dict"]["self"] == "[CIRCULAR]"
    assert rec0["circular_list"][1] == "[CIRCULAR]"
    assert rec0["tokens_saved_pct"] == 62.5
    assert rec0["input_tokens"] == 1400

    rec1 = records[1]
    assert "sk-lf-secret" not in rec1["event"]
    assert "tok_abcdef123456" not in rec1["exception"]
    assert runtime_secret not in rec1["exception"]
    assert "RuntimeError" in rec1["exception"]


def test_cap_reviewable_files_by_risk_preserves_order_and_batch_priority() -> None:
    """Verify risk-order preservation, deleted-file demotion, and Tier-0 batch priority."""
    files = [
        _make_parsed_file("docs/guide.md", added_lines=20),
        _make_parsed_file("tests/test_billing.py", added_lines=18),
        _make_parsed_file("src/auth/deleted_guard.py", added_lines=10, change_type="deleted"),
        *[_make_parsed_file(f"src/utils/helper_{i:02d}.py", added_lines=2) for i in range(41)],
        _make_parsed_file("src/auth/jwt_guard.py", added_lines=1),
        _make_parsed_file("src/db/payment_repo.py", added_lines=1),
    ]
    raw_diff = ParsedPullRequestDiff(
        files=tuple(files),
        skipped_files=(),
        metrics=FilterMetrics(total_files=len(files), kept_files=len(files)),
        annotated_diff="\n\n".join(f.annotated_diff for f in files),
    )

    unchanged, zero_count = cap_reviewable_files_by_risk(raw_diff, max_files=100)
    assert zero_count == 0
    assert unchanged is raw_diff

    with pytest.raises(ValueError, match="positive integer"):
        cap_reviewable_files_by_risk(raw_diff, max_files=0)

    capped, capped_count = cap_reviewable_files_by_risk(raw_diff, max_files=40)
    assert capped_count == 6
    assert len(capped.files) == 40
    # Tier-0 live files must precede Tier-1 files rather than reverting to alphabetical order.
    assert [pf.file_path for pf in capped.files[:2]] == [
        "src/auth/jwt_guard.py",
        "src/db/payment_repo.py",
    ]
    kept_paths = {pf.file_path for pf in capped.files}
    assert "src/auth/deleted_guard.py" not in kept_paths
    assert "docs/guide.md" not in kept_paths
    assert "tests/test_billing.py" not in kept_paths
    assert all(rec.reason == FilterReason.MAX_FILES_EXCEEDED for rec in capped.skipped_files)

    # Alphabetically last Tier-0 file must still survive max_batches truncation.
    batch_files = [
        _make_parsed_file("src/a_low_01.py", added_lines=12),
        _make_parsed_file("src/b_low_02.py", added_lines=12),
        _make_parsed_file("src/c_low_03.py", added_lines=12),
        _make_parsed_file("src/security/zeta_guard.py", added_lines=12),
    ]
    batch_diff = ParsedPullRequestDiff(
        files=tuple(batch_files),
        skipped_files=(),
        metrics=FilterMetrics(total_files=4, kept_files=4),
        annotated_diff="\n\n".join(f.annotated_diff for f in batch_files),
    )
    batches, unreviewable = split_parsed_diff_into_batches(
        batch_diff,
        max_batch_tokens=80,
        max_batches=2,
    )
    assert len(batches) == 2
    retained_in_batches = {fp for b in batches for fp in b.file_paths}
    assert "src/security/zeta_guard.py" in retained_in_batches
    assert any(seg.reason == "max_batches_exceeded" for seg in unreviewable)


@pytest.mark.asyncio
async def test_huge_pr_cap_preserves_test_companion_for_debt_scorer() -> None:
    """Verify >40 file risk cap does not trigger a false -15 is_untested Debt Scorer penalty."""
    src_code = [
        "def compute_item(val: int) -> int:",
        "    if val > 0:",
        "        return val + 1",
        "    return 0",
    ]
    test_code = [
        "def test_compute_item() -> None:",
        "    assert 1 + 1 == 2",
        "    assert 2 + 2 == 4",
    ]
    files = [
        *[_make_parsed_file(f"src/mod_{i:02d}.py", code_lines=src_code) for i in range(42)],
        _make_parsed_file("tests/test_suite.py", code_lines=test_code),
    ]
    raw_diff = ParsedPullRequestDiff(
        files=tuple(files),
        skipped_files=(),
        metrics=FilterMetrics(total_files=len(files), kept_files=len(files)),
        annotated_diff="\n\n".join(f.annotated_diff for f in files),
    )
    after_sources = {
        pf.file_path: "\n".join(dl.content for dl in pf.hunks[0].lines) for pf in files
    }

    async def _fake_invoker(
        role: str,
        model_name: str,
        schema: type[Any],
        messages: Sequence[Any],
        config: Any,
    ) -> StructuredInvocationResult[Any]:
        _ = (model_name, schema, messages, config)
        if role == "critic_agent":
            return StructuredInvocationResult(
                parsed=LLMCriticDraftOutput(verdicts=[]),
                model_name="gemini-2.5-flash",
                input_tokens=10,
                output_tokens=5,
                total_tokens=15,
                estimated_cost_usd=0.0,
                latency_ms=1.0,
                attempts=1,
            )
        return StructuredInvocationResult(
            parsed=LLMAuditorDraftOutput(findings=[]),
            model_name="gemini-2.5-flash",
            input_tokens=10,
            output_tokens=5,
            total_tokens=15,
            estimated_cost_usd=0.0,
            latency_ms=1.0,
            attempts=1,
        )

    settings = Settings(
        _env_file=None,
        gemini_api_key=SecretStr("gemini-test-cap-key-123456"),
        max_reviewable_files=40,
        langfuse_tracing_enabled=False,
    )
    res = await execute_ai_pr_review(
        repo_full_name="acme/repo",
        repo_id="11111111-1111-1111-1111-111111111111",
        pr_number=1,
        head_sha="a" * 40,
        parsed_diff=raw_diff,
        repo_config=RepoConfig(),
        settings=settings,
        trace_id="trace-untested-preserve",
        llm_factory=LLMFactory(
            settings=settings,
            structured_invoker=_fake_invoker,
            rng=random.Random(42),
        ),
        in_memory_after_sources=after_sources,
    )
    assert res.files_capped_count == 3
    assert res.breakdown.is_untested is False
    assert res.breakdown.untested_penalty == 0.0
    assert res.breakdown.added_test_logic_lines > 0


def test_max_diff_batches_cap_and_report_composer_warning() -> None:
    """Verify split_parsed_diff_into_batches enforces max_batches and Summary renders notice."""
    files = [_make_parsed_file(f"src/mod_{i:02d}.py", added_lines=12) for i in range(8)]
    parsed_diff = ParsedPullRequestDiff(
        files=tuple(files),
        skipped_files=(),
        metrics=FilterMetrics(total_files=10, kept_files=8, skipped_files=2),
        annotated_diff="\n\n".join(f.annotated_diff for f in files),
    )

    batches, unreviewable = split_parsed_diff_into_batches(
        parsed_diff,
        max_batch_tokens=80,
        max_batches=3,
    )
    assert len(batches) == 3
    assert any(seg.reason == "max_batches_exceeded" for seg in unreviewable)

    cfg = ReviewGraphConfig(max_batches=3)
    assert cfg.max_batches == 3
    with pytest.raises(ValueError, match="max_batches"):
        ReviewGraphConfig(max_batches=0)

    breakdown = DebtScoreBreakdown(
        score=85,
        weighted_findings_penalty=0.0,
        complexity_penalty=0.0,
        untested_penalty=0.0,
        critical_count=0,
        warning_count=0,
        info_count=0,
        added_source_logic_lines=0,
        added_test_logic_lines=0,
        is_untested=False,
    )
    gate = evaluate_smart_quality_gate(breakdown, RepoConfig())
    capped_diff, _ = cap_reviewable_files_by_risk(parsed_diff, max_files=6)
    summary = ReportComposer().compose_pr_summary(
        breakdown=breakdown,
        gate=gate,
        findings=(),
        parsed_diff=capped_diff,
        head_sha="a" * 40,
        config_hash="0" * 16,
        trace_id="trace-cap-1",
        unreviewable_segments=(
            UnreviewableDiffSegment(
                file_path="src/mod_07.py",
                estimated_tokens=50,
                reason="max_batches_exceeded",
            ),
        ),
    )
    assert "Large PR Safety Cap Applied" in summary
    assert "overflow file(s) skipped" in summary
    assert "max_diff_batches" in summary


@pytest.mark.asyncio
async def test_embed_query_fast_fail_skips_tpm_enforces_total_deadline_and_nonblocking_sem() -> (
    None
):
    """Verify fast_fail bypasses TPM sleep without blocking _semaphore and bounds total wait."""
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    class _ConcurrentTPMClient:
        def __init__(self) -> None:
            self.aio = SimpleNamespace(models=self)

        async def embed_content(self, **kwargs: Any) -> Any:
            contents = kwargs.get("contents", [])
            if contents == ["index doc chunk"]:
                return SimpleNamespace(
                    embeddings=[SimpleNamespace(values=[1.0] * EMBEDDING_DIMENSIONS)]
                )
            await asyncio.sleep(0.01)
            return SimpleNamespace(
                embeddings=[SimpleNamespace(values=[1.0] * EMBEDDING_DIMENSIONS)]
            )

    embedder_shared = GeminiEmbedder(
        client=_ConcurrentTPMClient(),  # type: ignore[arg-type]
        max_concurrency=1,
        tpm_budget=100,
    )
    assert embedder_shared._tpm_limiter is not None
    await embedder_shared._tpm_limiter.acquire(["x" * 380])  # exhaust 95/100 TPM tokens

    # Start a background indexing batch that must wait on TPM; it must NOT hold _semaphore!
    index_task = asyncio.create_task(
        embedder_shared._embed_batch_with_retry(
            ["index doc chunk"],
            task_type="RETRIEVAL_DOCUMENT",
        )
    )
    await asyncio.sleep(0.02)
    fast_vec = await asyncio.wait_for(
        embedder_shared.embed_query("auth query", fast_fail=True, timeout_seconds=0.5),
        timeout=0.3,
    )
    assert len(fast_vec) == EMBEDDING_DIMENSIONS
    index_task.cancel()
    await asyncio.gather(index_task, return_exceptions=True)

    # Total deadline across retries must bound hanging calls strictly to <= timeout_seconds.
    class _HangingGenAIClient:
        def __init__(self) -> None:
            self.aio = SimpleNamespace(models=self)

        async def embed_content(self, **_kwargs: Any) -> Any:
            await asyncio.sleep(1.0)
            return SimpleNamespace(
                embeddings=[SimpleNamespace(values=[1.0] * EMBEDDING_DIMENSIONS)]
            )

    embedder_timeout = GeminiEmbedder(
        client=_HangingGenAIClient(),  # type: ignore[arg-type]
        max_retries=1,
        sleep_fn=fake_sleep,
    )
    with pytest.raises(RetryableTaskError, match=r"TimeoutError|deadline"):
        await embedder_timeout.embed_query("auth query", fast_fail=True, timeout_seconds=0.05)
    assert all(d <= 3.0 for d in sleep_calls)

    with pytest.raises(ValueError, match="timeout_seconds"):
        await embedder_timeout.embed_query(
            "auth query", fast_fail=True, timeout_seconds=float("nan")
        )

    class _RateLimitGenAIClient:
        def __init__(self) -> None:
            self.calls = 0
            self.aio = SimpleNamespace(models=self)

        async def embed_content(self, **_kwargs: Any) -> Any:
            self.calls += 1
            raise genai_errors.ClientError(
                429,
                {"error": {"message": "Quota exceeded", "details": []}},
                SimpleNamespace(headers={"Retry-After": "45"}),
            )

    rl_client = _RateLimitGenAIClient()
    embedder_rl = GeminiEmbedder(
        client=rl_client,  # type: ignore[arg-type]
        max_retries=5,
        sleep_fn=fake_sleep,
    )
    sleep_calls.clear()
    with pytest.raises(RateLimitTaskError) as exc_info:
        await embedder_rl.embed_query("auth query", fast_fail=True, timeout_seconds=4.0)
    assert exc_info.value.retry_after_seconds == 45.0
    assert rl_client.calls == 1
    assert sleep_calls == []


@pytest.mark.asyncio
async def test_bind_pr_sla_deadline_fail_fast_and_inflight_timeout() -> None:
    """Verify PR SLA validates finite inputs, fails fast when excess, and bounds hangs."""
    with pytest.raises(ValueError, match="finite"):
        with bind_pr_sla_deadline(float("nan")):
            pass

    class _Draft(BaseModel):
        ok: bool = True

    class _FakeClock:
        def __init__(self) -> None:
            self.now = 100.0

        def __call__(self) -> float:
            return self.now

    clock = _FakeClock()
    sleep_calls: list[float] = []
    attempts = 0
    seen_sem_locked_during_sleep: list[bool] = []

    class _FakeStructuredModel:
        def with_structured_output(self, _schema: Any, **_kw: Any) -> Any:
            return self

        async def ainvoke(self, _messages: Sequence[Any], **_kw: Any) -> dict[str, Any]:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.ReadTimeout("slow gemini")
            return {"parsed": _Draft(ok=True), "raw": None, "parsing_error": None}

    settings = Settings(
        _env_file=None,
        gemini_api_key="test-key-123456",
    )
    factory = LLMFactory(
        settings=settings,
        max_retries=3,
        retry_base_seconds=1.0,
        retry_cap_seconds=10.0,
        max_total_wait_seconds=20.0,
        sleep_fn=lambda d: asyncio.sleep(0),
        clock_fn=clock,
        rng=random.Random(42),
        chat_model_builder=cast(Any, lambda _r, _m: _FakeStructuredModel()),
    )
    sem = factory._get_semaphore()

    async def _probe_sleep(delay: float) -> None:
        seen_sem_locked_during_sleep.append(sem.locked())
        sleep_calls.append(delay)
        clock.now += delay

    factory._sleep_fn = _probe_sleep

    with bind_pr_sla_deadline(5.0, clock_fn=clock) as outer_dl:
        with bind_pr_sla_deadline(10.0, clock_fn=clock) as inner_dl:
            assert inner_dl == outer_dl
            res = await factory.invoke_structured(
                role="security_auditor",
                schema=_Draft,
                messages=[HumanMessage(content="check")],
            )
            assert res.parsed.ok is True
    assert seen_sem_locked_during_sleep == [False]
    assert sleep_calls and sleep_calls[0] < 5.0

    # Backoff >= remaining budget must fail fast without sleeping.
    attempts = 0
    sleep_calls.clear()
    factory_big = LLMFactory(
        settings=settings,
        max_retries=3,
        retry_base_seconds=5.0,
        retry_cap_seconds=10.0,
        max_total_wait_seconds=20.0,
        sleep_fn=_probe_sleep,
        clock_fn=clock,
        rng=random.Random(1),
        chat_model_builder=cast(Any, lambda _r, _m: _FakeStructuredModel()),
    )
    # Seed 1 draws > 0.5s, so remaining=0.2s must fail fast with 0 sleeps.
    with bind_pr_sla_deadline(0.2, clock_fn=clock):
        with pytest.raises(RetryableTaskError):
            await factory_big.invoke_structured(
                role="security_auditor",
                schema=_Draft,
                messages=[HumanMessage(content="check")],
            )
    assert attempts == 1
    assert sleep_calls == []

    # Already expired budget must fail fast BEFORE making any LLM call (0 attempts).
    attempts = 0
    sleep_calls.clear()
    clock.now = 200.0
    with bind_pr_sla_deadline(0.5, clock_fn=clock):
        clock.now += 1.0
        with pytest.raises(RetryableTaskError):
            await factory.invoke_structured(
                role="security_auditor",
                schema=_Draft,
                messages=[HumanMessage(content="check")],
            )
    assert attempts == 0
    assert sleep_calls == []

    # Real monotonic clock must abort hanging in-flight calls within remaining SLA budget.
    class _HangingModel:
        def with_structured_output(self, _schema: Any, **_kw: Any) -> Any:
            return self

        async def ainvoke(self, _messages: Sequence[Any], **_kw: Any) -> dict[str, Any]:
            await asyncio.sleep(2.0)
            return {"parsed": _Draft(ok=True), "raw": None, "parsing_error": None}

    mono_factory = LLMFactory(
        settings=settings,
        max_retries=0,
        request_timeout_seconds=15.0,
        rng=random.Random(42),
        chat_model_builder=cast(Any, lambda _r, _m: _HangingModel()),
    )
    with bind_pr_sla_deadline(0.05):
        with pytest.raises(RetryableTaskError, match="TimeoutError"):
            await asyncio.wait_for(
                mono_factory.invoke_structured(
                    role="security_auditor",
                    schema=_Draft,
                    messages=[HumanMessage(content="check")],
                ),
                timeout=0.5,
            )


@pytest.mark.asyncio
async def test_concurrent_repo_config_pagination_and_http2_client() -> None:
    """Verify async concurrency for RepoConfigLoader, batch-of-4 pagination, and HTTP/2 client."""
    async with build_http2_client(timeout=12.0) as shared_http:
        assert shared_http.follow_redirects is False
        assert getattr(shared_http._transport._pool, "_http2", False) is True  # type: ignore[attr-defined]
        assert shared_http._transport._pool._max_connections == DEFAULT_HTTP_LIMITS.max_connections  # type: ignore[attr-defined]
        assert (
            shared_http._transport._pool._max_keepalive_connections  # type: ignore[attr-defined]
            == DEFAULT_HTTP_LIMITS.max_keepalive_connections
        )

    in_flight = 0
    max_config_in_flight = 0
    max_page_in_flight = 0
    seen_config_paths: list[str] = []
    seen_pages: list[int] = []
    mode = "yaml_404"

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_config_in_flight, max_page_in_flight
        path = request.url.path
        in_flight += 1
        try:
            if path.endswith("/contents/.codesight.yaml"):
                max_config_in_flight = max(max_config_in_flight, in_flight)
                seen_config_paths.append(".codesight.yaml")
                await asyncio.sleep(0.03)
                if mode == "both_200":
                    return httpx.Response(
                        200,
                        json={
                            "type": "file",
                            "size": 20,
                            "encoding": "base64",
                            "content": b64_encode(b"min_debt_score: 77\n"),
                        },
                    )
                return httpx.Response(404, json={"message": "Not Found"})
            if path.endswith("/contents/.codesight.yml"):
                max_config_in_flight = max(max_config_in_flight, in_flight)
                seen_config_paths.append(".codesight.yml")
                if mode == "both_200":
                    await asyncio.sleep(0.25)
                    return httpx.Response(
                        200,
                        json={
                            "type": "file",
                            "size": 20,
                            "encoding": "base64",
                            "content": b64_encode(b"min_debt_score: 55\n"),
                        },
                    )
                await asyncio.sleep(0.03)
                return httpx.Response(
                    200,
                    json={
                        "type": "file",
                        "size": 32,
                        "encoding": "base64",
                        "content": b64_encode(b"min_debt_score: [broken\n"),
                    },
                )
            if path.endswith("/pulls/12/files"):
                max_page_in_flight = max(max_page_in_flight, in_flight)
                page = int(parse_qs(urlsplit(str(request.url)).query).get("page", ["1"])[0])
                seen_pages.append(page)
                await asyncio.sleep(0.02)
                count = 100 if page < 6 else 5
                items = [
                    {
                        "filename": f"src/f_{page}_{i}.py",
                        "status": "modified",
                        "sha": f"{page:02d}" + ("a" * 38),
                    }
                    for i in range(count)
                ]
                headers = (
                    {
                        "Link": (
                            "<https://api.github.com/repos/acme/repo/pulls/12/files?page=2>"
                            '; rel="next", '
                            "<https://api.github.com/repos/acme/repo/pulls/12/files?page=6>"
                            '; rel="last"'
                        )
                    }
                    if page == 1
                    else {}
                )
                return httpx.Response(200, json=items, headers=headers)
            if path.endswith("/pulls/13/files"):
                # Exact 100 items with Link rel="last" page=1 must NOT call page=2.
                page = int(parse_qs(urlsplit(str(request.url)).query).get("page", ["1"])[0])
                seen_pages.append(page)
                items = [
                    {
                        "filename": f"src/exact_{i}.py",
                        "status": "modified",
                        "sha": "1" * 40,
                    }
                    for i in range(100)
                ]
                headers = {
                    "Link": (
                        '<https://api.github.com/repos/acme/repo/pulls/13/files?page=1>; rel="last"'
                    )
                }
                return httpx.Response(200, json=items, headers=headers)
            return httpx.Response(404)
        finally:
            in_flight -= 1

    settings = Settings(
        _env_file=None,
        github_token="ghp_test_token_12345678",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        auth = GitHubAuthProvider(settings, http_client=client)
        loader = RepoConfigLoader(auth, http_client=client)
        cfg = await loader.load("acme/repo")
        assert cfg == RepoConfig()
        assert set(seen_config_paths) == {".codesight.yaml", ".codesight.yml"}
        assert max_config_in_flight >= 2

        mode = "both_200"
        cfg_yaml_wins = await loader.load("acme/repo")
        assert cfg_yaml_wins.min_debt_score == 77

        pr_client = GitHubPullRequestClient(auth, http_client=client)
        shas = await pr_client.fetch_pr_file_blob_shas("acme/repo", 12)
        assert len(shas) == 505
        assert seen_pages == [1, 2, 3, 4, 5, 6]
        assert max_page_in_flight == 4

        seen_pages.clear()
        shas_exact_100 = await pr_client.fetch_pr_file_blob_shas("acme/repo", 13)
        assert len(shas_exact_100) == 100
        assert seen_pages == [1]


@pytest.mark.asyncio
async def test_stage1_check_run_cleanup_deferred_telemetry_and_early_docs_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify R1-02 (Stage-1 Check Run), R1-03 (abort/flush), and R1-10 (early docs drain)."""
    completed_checks: list[dict[str, Any]] = []

    async def stage1_fail_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/check-runs") and request.method == "POST":
            return httpx.Response(201, json={"id": 901, "status": "in_progress"})
        if "/check-runs/901" in path and request.method == "PATCH":
            completed_checks.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"id": 901, "status": "completed"})
        if path.endswith("/pulls/1") and request.method == "GET":
            await asyncio.sleep(0.05)
            return httpx.Response(502, json={"message": "Bad Gateway"})
        if path.endswith("/contents/.codesight.yaml") or path.endswith("/contents/.codesight.yml"):
            await asyncio.sleep(0.05)
            return httpx.Response(404)
        if path.endswith("/pulls/1/files"):
            await asyncio.sleep(0.05)
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    class _FakeRedis:
        async def get(self, _k: str) -> None:
            return None

        async def set(self, *_a: Any, **_kw: Any) -> bool:
            return True

    settings = Settings(
        _env_file=None,
        github_token=SecretStr("ghp_stage1_test_123456"),
        gemini_api_key=SecretStr("gemini-stage1-test-123456"),
        langfuse_tracing_enabled=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(stage1_fail_handler)) as client:
        runner = Sprint3PRReviewRunner(
            settings=settings,
            http_client=client,
            redis_client=cast(Any, _FakeRedis()),
        )
        with pytest.raises(RetryableTaskError):
            await runner.execute(
                {
                    "repo_id": "11111111-1111-1111-1111-111111111111",
                    "repo_full_name": "acme/repo",
                    "pr_number": 1,
                    "head_sha": "a" * 40,
                    "base_sha": "b" * 40,
                    "default_branch": "main",
                },
                is_final_attempt=True,
            )
    assert len(completed_checks) == 1
    assert completed_checks[0]["conclusion"] == "failure"

    # R1-03: DeferredTelemetryHandle flushes on post-graph error and aborts immediately on cancel.
    import codesight.agents.graph as graph_mod

    events: list[str] = []

    class _MockSession:
        callbacks: tuple[Any, ...] = ()
        telemetry_status = TelemetryStatus(enabled=True, status="active", trace_id="t1")

        def abort_and_close(self) -> None:
            events.append("abort")

        async def aflush_and_close(self, *, timeout_seconds: float = 2.0) -> TelemetryStatus:
            _ = timeout_seconds
            events.append("flush")
            return self.telemetry_status

    monkeypatch.setattr(graph_mod, "create_langfuse_trace_session", lambda **_kw: _MockSession())

    async def _ok_invoker(
        role: str,
        model_name: str,
        schema: type[Any],
        messages: Sequence[Any],
        config: Any,
    ) -> StructuredInvocationResult[Any]:
        _ = (model_name, schema, messages, config)
        parsed: Any = (
            LLMCriticDraftOutput(verdicts=[])
            if role == "critic_agent"
            else LLMAuditorDraftOutput(findings=[])
        )
        return StructuredInvocationResult(
            parsed=parsed,
            model_name="gemini-2.5-flash",
            input_tokens=1,
            output_tokens=1,
            total_tokens=2,
            estimated_cost_usd=0.0,
            latency_ms=1.0,
            attempts=1,
        )

    pf = _make_parsed_file("src/a.py", added_lines=2)
    diff = ParsedPullRequestDiff(
        files=(pf,),
        skipped_files=(),
        metrics=FilterMetrics(total_files=1, kept_files=1),
        annotated_diff=pf.annotated_diff,
    )
    sink: list[DeferredTelemetryHandle] = []
    await run_pr_review_graph(
        parsed_diff=diff,
        llm_factory=LLMFactory(
            settings=settings,
            structured_invoker=_ok_invoker,
            rng=random.Random(42),
        ),
        defer_telemetry_flush=True,
        deferred_flush_sink=sink,
    )
    assert len(sink) == 1
    await sink[0].flush()
    sink[0].abort()
    assert events == ["flush", "abort"]

    # R1-03 in execute_ai_pr_review: post-graph RuntimeError flushes; CancelledError aborts.
    class _PostGraphFailCache:
        async def get_many(self, **_kw: Any) -> Any:
            return SimpleNamespace(hits={}, misses=[pf])

        async def set_many(self, **_kw: Any) -> None:
            raise RuntimeError("redis write boom")

    class _PostGraphCancelCache:
        async def get_many(self, **_kw: Any) -> Any:
            return SimpleNamespace(hits={}, misses=[pf])

        async def set_many(self, **_kw: Any) -> None:
            raise asyncio.CancelledError("superseded")

    events.clear()
    with pytest.raises(RuntimeError, match="redis write boom"):
        await execute_ai_pr_review(
            repo_full_name="acme/repo",
            repo_id="11111111-1111-1111-1111-111111111111",
            pr_number=1,
            head_sha="a" * 40,
            parsed_diff=diff,
            repo_config=RepoConfig(),
            settings=settings,
            trace_id="trace-r103-flush",
            llm_factory=LLMFactory(
                settings=settings,
                structured_invoker=_ok_invoker,
                rng=random.Random(42),
            ),
            sha_cache=cast(Any, _PostGraphFailCache()),
            in_memory_after_sources={"src/a.py": "x = 1\n"},
            defer_telemetry_flush=True,
        )
    assert events == ["flush"]

    events.clear()
    with pytest.raises(asyncio.CancelledError):
        await execute_ai_pr_review(
            repo_full_name="acme/repo",
            repo_id="11111111-1111-1111-1111-111111111111",
            pr_number=1,
            head_sha="a" * 40,
            parsed_diff=diff,
            repo_config=RepoConfig(),
            settings=settings,
            trace_id="trace-r103-cancel",
            llm_factory=LLMFactory(
                settings=settings,
                structured_invoker=_ok_invoker,
                rng=random.Random(42),
            ),
            sha_cache=cast(Any, _PostGraphCancelCache()),
            in_memory_after_sources={"src/a.py": "x = 1\n"},
            defer_telemetry_flush=True,
        )
    assert events == ["abort"]

    # R1-09: mid-batch pagination failure cancels sibling page tasks cleanly.
    cancelled_pages: list[int] = []

    async def _mid_batch_fail_handler(request: httpx.Request) -> httpx.Response:
        page = int(parse_qs(urlsplit(str(request.url)).query).get("page", ["1"])[0])
        if page == 1:
            items = [
                {"filename": f"src/p1_{i}.py", "status": "modified", "sha": "1" * 40}
                for i in range(100)
            ]
            return httpx.Response(
                200,
                json=items,
                headers={
                    "Link": (
                        '<https://api.github.com/repos/acme/repo/pulls/14/files?page=5>; rel="last"'
                    )
                },
            )
        if page == 2:
            return httpx.Response(401, json={"message": "Unauthorized"})
        try:
            await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            cancelled_pages.append(page)
            raise
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_mid_batch_fail_handler)
    ) as p_client:
        pr_client = GitHubPullRequestClient(
            GitHubAuthProvider(settings, http_client=p_client), http_client=p_client
        )
        with pytest.raises(GitHubAuthError):
            await pr_client.fetch_pr_file_blob_shas("acme/repo", 14)
    assert len(cancelled_pages) >= 1

    # R1-10 & R1-13: TS export syntax in diff query + failed early_docs_task drained cleanly.
    ts_pf = _make_parsed_file(
        "src/service.ts",
        code_lines=["export default async function processOrder(id: string) { return id; }"],
    )
    ts_query = build_diff_architecture_query([ts_pf])
    assert ts_query is not None and "processOrder" in ts_query

    class _StubStore:
        async def search_similar(self, *_a: Any, **_kw: Any) -> tuple[Any, ...]:
            raise ZeroCodeViolationError("simulated zero-code error")

    class _StubEmbedder:
        async def embed_query(self, *_a: Any, **_kw: Any) -> tuple[float, ...]:
            return (0.1,) * EMBEDDING_DIMENSIONS

    class _FailingBlobFetcher(GitHubBlobFetcher):
        async def fetch_slices(self, *_a: Any, **_kw: Any) -> Any:
            await asyncio.sleep(0.02)
            raise RetryableTaskError("blob fetch failed")

    with pytest.raises(RetryableTaskError):
        await execute_ai_pr_review(
            repo_full_name="acme/repo",
            repo_id="11111111-1111-1111-1111-111111111111",
            pr_number=1,
            head_sha="a" * 40,
            parsed_diff=diff,
            repo_config=RepoConfig(),
            settings=settings,
            trace_id="trace-early-docs-drain",
            blob_fetcher=_FailingBlobFetcher(GitHubAuthProvider(settings)),
            qdrant_store=cast(Any, _StubStore()),
            embedder=cast(Any, _StubEmbedder()),
        )
