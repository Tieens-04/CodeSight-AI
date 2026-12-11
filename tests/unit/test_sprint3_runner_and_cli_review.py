"""Unit tests for Sprint3PRReviewRunner, self-review 422 fallback, DB persistence & CLI (CA-21)."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import redis.exceptions
from pydantic import SecretStr
from typer.testing import CliRunner

from codesight.agents.llm_factory import LLMFactory, StructuredInvocationResult
from codesight.agents.schemas import (
    BatchReviewResult,
    CodeSuggestion,
    DiffBatch,
    LLMAuditorDraftOutput,
    LLMCodeSuggestionDraft,
    LLMCriticDraftOutput,
    LLMCriticVerdictDraft,
    LLMFindingDraft,
    PRReviewState,
    UnreviewableDiffSegment,
    VerifiedFinding,
)
from codesight.cli.main import app as cli_app
from codesight.config_reader.repo_config import RepoConfig
from codesight.core.config import Settings
from codesight.db.models import PRReview, ReviewFinding
from codesight.diff.models import PatchFileEntry
from codesight.diff.smart_diff_parser import SmartDiffParser
from codesight.vcs.blob_fetcher import GitHubBlobFetcher, GitHubBlobFetchError
from codesight.vcs.github_auth import GitHubAuthProvider
from codesight.vcs.github_publisher import GitHubPublishError, GitHubReviewPublisher
from codesight.worker import ai_review_pipeline as pipeline_mod
from codesight.worker.celery_app import run_pr_webhook_task
from codesight.worker.pr_review_runner import Sprint3PRReviewRunner, Week1PRReviewRunner
from codesight.worker.sha_cache import (
    CachedFileReview,
    RedisBlobSHACache,
    compute_patch_fingerprint,
)


class _FakeAsyncRedis:
    def __init__(self) -> None:
        self.store: dict[str, tuple[str, int]] = {}

    async def get(self, key: str) -> str | None:
        item = self.store.get(key)
        return item[0] if item else None

    async def set(self, key: str, value: str, ex: int = 0, nx: bool = False) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = (value, ex)
        return True

    async def mget(self, keys: list[str]) -> list[str | None]:
        return [self.store[k][0] if k in self.store else None for k in keys]

    def pipeline(self, *, transaction: bool = False) -> _FakePipeline:
        _ = transaction
        return _FakePipeline(self.store)

    async def eval(self, *_args: Any, **_kwargs: Any) -> int:
        return 1

    async def aclose(self) -> None:
        return None


class _StubQdrantStore:
    def __init__(
        self,
        *_args: Any,
        exists: bool = False,
        fail: bool = False,
        on_close: Callable[[], None] | None = None,
        **_kwargs: Any,
    ) -> None:
        self._exists = exists
        self._fail = fail
        self._on_close = on_close
        self.client = SimpleNamespace(collection_exists=self._collection_exists)

    async def _collection_exists(self, _name: str) -> bool:
        if self._fail:
            raise ConnectionError("Qdrant offline")
        return self._exists

    async def aclose(self) -> None:
        if self._on_close is not None:
            self._on_close()


class _FakePipeline:
    def __init__(self, store: dict[str, tuple[str, int]]) -> None:
        self._store = store
        self._ops: list[tuple[str, str, int]] = []

    async def __aenter__(self) -> _FakePipeline:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    def setex(self, key: str, ttl: int, value: str) -> None:
        self._ops.append((key, value, ttl))

    def set(self, key: str, value: str, *, ex: int | None = None) -> None:
        self._ops.append((key, value, ex or 0))

    async def execute(self) -> list[bool]:
        for key, value, ttl in self._ops:
            self._store[key] = (value, ttl)
        return [True] * len(self._ops)


class _FakeSavepoint:
    async def __aenter__(self) -> _FakeSavepoint:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


class _ScalarResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _ScalarResult:
        return self

    def all(self) -> list[Any]:
        return self._rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _RecordingAsyncSession:
    def __init__(self, repo_uuid: uuid.UUID, *, repo_exists: bool = True) -> None:
        self.repo_uuid = repo_uuid
        self.repo_exists = repo_exists
        self.added: list[Any] = []
        self.committed = False
        self.rolled_back = False
        self.executed: list[Any] = []

    async def __aenter__(self) -> _RecordingAsyncSession:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    def begin_nested(self) -> _FakeSavepoint:
        return _FakeSavepoint()

    async def execute(self, stmt: Any) -> _ScalarResult:
        self.executed.append(stmt)
        return _ScalarResult([])

    async def scalar(self, _stmt: Any) -> Any:
        return self.repo_uuid if self.repo_exists else None

    def add(self, obj: Any) -> None:
        from codesight.db.models import Repository

        if isinstance(obj, (PRReview, Repository)) and obj.id is None:
            obj.id = self.repo_uuid if isinstance(obj, Repository) else uuid.uuid4()
        self.added.append(obj)

    async def flush(self) -> None:
        from codesight.db.models import Repository

        for obj in self.added:
            if isinstance(obj, (PRReview, Repository)) and obj.id is None:
                obj.id = self.repo_uuid if isinstance(obj, Repository) else uuid.uuid4()

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


class _FakeSessionFactory:
    def __init__(self, repo_uuid: uuid.UUID, *, repo_exists: bool = True) -> None:
        self.session = _RecordingAsyncSession(repo_uuid, repo_exists=repo_exists)

    def __call__(self) -> _RecordingAsyncSession:
        return self.session


class _StubLLMFactory(LLMFactory):
    def __init__(self, settings: Settings, *, emit_critical: bool = True) -> None:
        super().__init__(settings=settings, structured_invoker=self._invoke)
        self._emit_critical = emit_critical

    async def _invoke(
        self,
        role: Any,
        model_name: str,
        schema: type[Any],
        messages: list[Any],
        config: Any,
    ) -> StructuredInvocationResult[Any]:
        _ = messages, config, schema
        if role == "security_auditor" and self._emit_critical:
            parsed: Any = LLMAuditorDraftOutput(
                findings=[
                    LLMFindingDraft(
                        file_path="src/auth.py",
                        start_line=2,
                        end_line=2,
                        severity="CRITICAL",
                        category="hardcoded_secret",
                        title="Command injection risk",
                        evidence="os.system called with user_input on L2",
                        confidence=0.95,
                    )
                ]
            )
        elif role in {"security_auditor", "logic_performance_auditor"}:
            parsed = LLMAuditorDraftOutput(findings=[])
        else:
            user_text = str(messages[-1].content) if messages else ""
            cand_ids = re.findall(r"b\d{3}-sec-\d{3}", user_text)
            target_id = cand_ids[0] if cand_ids else "b000-sec-000"
            parsed = LLMCriticDraftOutput(
                verdicts=[
                    LLMCriticVerdictDraft(
                        candidate_id=target_id,
                        decision="APPROVE",
                        rationale="Verified shell command injection in src/auth.py.",
                        confidence=0.95,
                    )
                ]
                if self._emit_critical
                else []
            )
        return StructuredInvocationResult(
            parsed=parsed,
            model_name=model_name,
            input_tokens=120,
            output_tokens=40,
            total_tokens=160,
            estimated_cost_usd=0.0005,
            latency_ms=10.0,
            attempts=1,
        )


async def test_publisher_self_review_request_changes_422_falls_back_to_comment() -> None:
    settings = Settings(_env_file=None, github_token=SecretStr("ghp_test"))
    parsed = SmartDiffParser().parse_patch_entries(
        [
            PatchFileEntry(
                filename="src/auth.py",
                status="modified",
                patch="@@ -1 +1,2 @@\n def f():\n+    pass\n",
            )
        ]
    )

    # 1. Real GitHub wire shapes: errors: [str] and errors: [{"message": str}]
    for error_payload in (
        {
            "message": "Unprocessable Entity",
            "errors": ["Review Can not request changes on your own pull request"],
        },
        {
            "message": "Validation Failed",
            "errors": [
                {
                    "resource": "PullRequestReview",
                    "code": "custom",
                    "message": "Can not request changes on your own pull request",
                }
            ],
        },
    ):
        posted_events: list[str] = []

        def handler(
            request: httpx.Request,
            err: dict[str, Any] = error_payload,
            events: list[str] = posted_events,
        ) -> httpx.Response:
            if request.url.path == "/repos/acme/app/pulls/10/reviews":
                body = json.loads(request.content.decode("utf-8"))
                events.append(body["event"])
                if body["event"] == "REQUEST_CHANGES":
                    return httpx.Response(422, json=err)
                return httpx.Response(
                    200,
                    json={
                        "id": 777,
                        "state": "COMMENTED",
                        "html_url": "https://github.com/acme/app/pull/10#pullrequestreview-777",
                    },
                )
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            pub = GitHubReviewPublisher(
                GitHubAuthProvider(settings, http_client=client), http_client=client
            )
            rec = await pub.publish_review(
                "acme/app",
                10,
                head_sha="abc123",
                parsed_diff=parsed,
                summary_body="Gate failed",
                event="REQUEST_CHANGES",
            )
        assert posted_events == ["REQUEST_CHANGES", "COMMENT"]
        assert rec.review_id == 777
        assert rec.state == "COMMENTED"

    # 2. Non-self-review 422 on REQUEST_CHANGES must still raise GitHubPublishError(422)
    def generic_422_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/app/pulls/10/reviews":
            return httpx.Response(
                422,
                json={"message": "Unprocessable Entity", "errors": ["Commit sha does not exist"]},
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(generic_422_handler)) as client:
        pub = GitHubReviewPublisher(
            GitHubAuthProvider(settings, http_client=client), http_client=client
        )
        with pytest.raises(GitHubPublishError) as exc_info:
            await pub.publish_review(
                "acme/app",
                10,
                head_sha="abc123",
                parsed_diff=parsed,
                summary_body="Gate failed",
                event="REQUEST_CHANGES",
            )
        assert exc_info.value.status_code == 422


async def test_sprint3_runner_and_webhook_dispatch_persist_debt_score_and_findings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_uuid = uuid.uuid4()
    session_factory = _FakeSessionFactory(repo_uuid)
    fake_redis = _FakeAsyncRedis()
    check_runs_patched: list[dict[str, Any]] = []
    review_posts: list[dict[str, Any]] = []

    cfg_b64 = base64.b64encode(b"min_debt_score: 70\nreview_action: REQUEST_CHANGES\n").decode(
        "ascii"
    )
    blob_b64 = base64.b64encode(
        b"def run(user_input):\n    os.system(user_input)\n    return True\n"
    ).decode("ascii")
    raw_diff = (
        "diff --git a/src/auth.py b/src/auth.py\n"
        f"index {'1' * 40}..{'a' * 40} 100644\n"
        "--- a/src/auth.py\n"
        "+++ b/src/auth.py\n"
        "@@ -1,2 +1,3 @@\n"
        " def run(user_input):\n"
        "+    os.system(user_input)\n"
        "     return True\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/app/contents/.codesight.yaml":
            return httpx.Response(
                200, json={"type": "file", "size": 64, "encoding": "base64", "content": cfg_b64}
            )
        if path == "/repos/acme/app/check-runs" and request.method == "POST":
            return httpx.Response(
                201, json={"id": 99, "name": "CodeSight-AI Review", "status": "in_progress"}
            )
        if path == "/repos/acme/app/check-runs/99" and request.method == "PATCH":
            payload = json.loads(request.content.decode("utf-8"))
            check_runs_patched.append(payload)
            return httpx.Response(
                200, json={"id": 99, "status": "completed", "conclusion": payload["conclusion"]}
            )
        if path == "/repos/acme/app/pulls/15":
            return httpx.Response(200, text=raw_diff)
        if path.startswith("/repos/acme/app/git/blobs/") or path.startswith(
            "/repos/acme/app/contents/src/auth.py"
        ):
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "sha": "a" * 40,
                    "size": 64,
                    "encoding": "base64",
                    "content": blob_b64,
                },
            )
        if path == "/repos/acme/app/pulls/15/reviews":
            body = json.loads(request.content.decode("utf-8"))
            review_posts.append(body)
            # Simulate self-review 422 on REQUEST_CHANGES to confirm Check Run stays "failure"
            if body["event"] == "REQUEST_CHANGES":
                return httpx.Response(
                    422,
                    json={
                        "message": "Unprocessable Entity",
                        "errors": ["Review Can not request changes on your own pull request"],
                    },
                )
            return httpx.Response(200, json={"id": 501, "state": "COMMENTED"})
        return httpx.Response(404)

    # Include an INFO finding to verify INFO is excluded from inline comments[] but saved in DB
    class _CritAndInfoLLMFactory(LLMFactory):
        def __init__(self, cfg: Settings) -> None:
            super().__init__(settings=cfg, structured_invoker=self._invoke)

        async def _invoke(
            self,
            role: Any,
            model_name: str,
            schema: type[Any],
            messages: list[Any],
            config: Any,
        ) -> StructuredInvocationResult[Any]:
            _ = config, schema
            if role == "security_auditor":
                parsed: Any = LLMAuditorDraftOutput(
                    findings=[
                        LLMFindingDraft(
                            file_path="src/auth.py",
                            start_line=2,
                            end_line=2,
                            severity="CRITICAL",
                            category="command_injection",
                            title="Command injection risk",
                            evidence="os.system called with user_input on L2",
                            confidence=0.95,
                        )
                    ]
                )
            elif role == "logic_performance_auditor":
                parsed = LLMAuditorDraftOutput(
                    findings=[
                        LLMFindingDraft(
                            file_path="src/auth.py",
                            start_line=3,
                            end_line=3,
                            severity="INFO",
                            category="readability",
                            title="Minor style hint",
                            evidence="Explicit return True inside run(user_input) on L3",
                            confidence=0.80,
                            suggestion=LLMCodeSuggestionDraft(
                                start_line=3,
                                end_line=3,
                                replacement_code="    return False",
                                explanation="Minor note",
                            ),
                        )
                    ]
                )
            else:
                user_text = str(messages[-1].content) if messages else ""
                cand_ids = re.findall(r"b\d{3}-[a-z]+-\d{3}", user_text)
                verdicts = [
                    LLMCriticVerdictDraft(
                        candidate_id=cid,
                        decision="APPROVE",
                        rationale="Verified against AST and diff in src/auth.py.",
                        confidence=0.95 if "sec" in cid else 0.80,
                    )
                    for cid in cand_ids
                ]
                parsed = LLMCriticDraftOutput(verdicts=verdicts)
            return StructuredInvocationResult(
                parsed=parsed,
                model_name=model_name,
                input_tokens=120,
                output_tokens=40,
                total_tokens=160,
                estimated_cost_usd=0.0005,
                latency_ms=10.0,
                attempts=1,
            )

    settings = Settings(
        _env_file=None,
        github_token=SecretStr("ghp_test"),
        gemini_api_key=SecretStr("fake-gemini-key"),
        critic_min_confidence=0.75,
    )
    payload = {
        "delivery_id": "deliv-ca21-1",
        "repo_id": str(repo_uuid),
        "repo_full_name": "acme/app",
        "pr_number": 15,
        "head_sha": "deadbeef" * 5,
        "base_sha": "main",
        "default_branch": "main",
    }

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        res = await run_pr_webhook_task(
            payload,
            settings=settings,
            http_client=http_client,
            session_factory=session_factory,  # type: ignore[arg-type]
            redis_client=fake_redis,  # type: ignore[arg-type]
            llm_factory=_CritAndInfoLLMFactory(settings),
        )

    assert res["status"] == "completed"
    assert [p["event"] for p in review_posts] == ["REQUEST_CHANGES", "COMMENT"]
    # Zero-Noise: only CRITICAL inline comment posted; INFO routed to <details> summary
    assert len(review_posts[1]["comments"]) == 1
    assert "Command injection risk" in review_posts[1]["comments"][0]["body"]
    assert "<details>" in review_posts[1]["body"]
    assert "Minor style hint" in review_posts[1]["body"]
    assert "Technical_Debt_Score-" in review_posts[1]["body"]
    assert len(check_runs_patched) == 1
    assert check_runs_patched[0]["conclusion"] == "failure"

    assert session_factory.session.committed is True
    pr_reviews = [x for x in session_factory.session.added if isinstance(x, PRReview)]
    findings = [x for x in session_factory.session.added if isinstance(x, ReviewFinding)]
    assert len(pr_reviews) == 1
    assert pr_reviews[0].debt_score is not None and 0 <= pr_reviews[0].debt_score <= 100
    assert pr_reviews[0].critical_count == 1
    assert pr_reviews[0].info_count == 1
    assert pr_reviews[0].latency_ms is not None and pr_reviews[0].latency_ms >= 0
    assert {f.severity for f in findings} == {"CRITICAL", "INFO"}

    # Verify E2E latency_ms passed to persist_pr_review_result overrides inner AI latency
    e2e_session = _FakeSessionFactory(repo_uuid)
    await pipeline_mod.persist_pr_review_result(
        e2e_session,  # type: ignore[arg-type]
        repo_full_name="acme/app",
        pr_number=15,
        head_sha="deadbeef" * 5,
        result=await pipeline_mod.execute_ai_pr_review(
            repo_full_name="acme/app",
            repo_id=str(repo_uuid),
            pr_number=15,
            head_sha="deadbeef" * 5,
            parsed_diff=SmartDiffParser().parse_diff(raw_diff),
            repo_config=RepoConfig(),
            settings=settings,
            trace_id="trace-latency",
            llm_factory=_StubLLMFactory(settings, emit_critical=False),
            in_memory_after_sources={"src/auth.py": "def run(user_input):\n    pass\n"},
        ),
        latency_ms=4321,
    )
    e2e_reviews = [x for x in e2e_session.session.added if isinstance(x, PRReview)]
    assert e2e_reviews[0].latency_ms == 4321

    # Without GEMINI_API_KEY and without llm_factory -> dispatches Week1PRReviewRunner
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    week1_settings = Settings(
        _env_file=None, github_token=SecretStr("ghp_test"), gemini_api_key=None
    )
    dispatched: list[str] = []

    async def _fake_week1_exec(self: Week1PRReviewRunner, _p: Any, **_kw: Any) -> dict[str, str]:
        _ = self
        dispatched.append("week1")
        return {"status": "completed", "trace_id": "w1"}

    async def _fail_sprint3_exec(
        self: Sprint3PRReviewRunner, _p: Any, **_kw: Any
    ) -> dict[str, str]:
        _ = self
        dispatched.append("sprint3")
        raise AssertionError("Sprint3PRReviewRunner must not run without GEMINI_API_KEY")

    monkeypatch.setattr(Week1PRReviewRunner, "execute", _fake_week1_exec)
    monkeypatch.setattr(Sprint3PRReviewRunner, "execute", _fail_sprint3_exec)
    w1_res = await run_pr_webhook_task(payload, settings=week1_settings)
    assert w1_res == {"status": "completed", "trace_id": "w1"}
    assert dispatched == ["week1"]


async def test_commit2_cached_suggestion_preserved_on_publish_and_truncated_batch_excluded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_redis = _FakeAsyncRedis()
    sha_cache = RedisBlobSHACache(fake_redis)  # type: ignore[arg-type]
    repo_cfg = RepoConfig(min_debt_score=70)
    raw_diff = (
        "diff --git a/src/auth.py b/src/auth.py\n"
        f"index {'1' * 40}..{'a' * 40} 100644\n"
        "--- a/src/auth.py\n"
        "+++ b/src/auth.py\n"
        "@@ -1,2 +1,3 @@\n"
        " def run(user_input):\n"
        "+    os.system(user_input)\n"
        "     return True\n"
    )
    parsed_diff = SmartDiffParser().parse_diff(raw_diff)
    cached_finding = VerifiedFinding(
        candidate_id="b000-sec-001",
        role="security_auditor",
        batch_index=0,
        file_path="src/auth.py",
        start_line=2,
        end_line=2,
        severity="CRITICAL",
        category="command_injection",
        title="Command injection risk",
        evidence="os.system called on L2",
        confidence=0.95,
        rationale="Verified against AST and diff.",
        suggestion=CodeSuggestion(
            start_line=2,
            end_line=2,
            replacement_code="    subprocess.run([user_input], check=True)",
            explanation="Use subprocess.run safely.",
        ),
    )
    from codesight.worker.sha_cache import compute_review_profile_hash

    settings = Settings(
        _env_file=None,
        github_token=SecretStr("ghp_test"),
        gemini_api_key=SecretStr("fake-gemini"),
    )
    await sha_cache.set_many(
        repo_id="repo-1",
        config_hash=repo_cfg.config_hash,
        review_profile_hash=compute_review_profile_hash(settings),
        entries=[
            CachedFileReview(
                file_path="src/auth.py",
                blob_sha="a" * 40,
                config_hash=repo_cfg.config_hash,
                patch_fingerprint=compute_patch_fingerprint(parsed_diff.files[0]),
                findings=(cached_finding,),
            )
        ],
    )

    blob_b64 = base64.b64encode(
        b"def run(user_input):\n    os.system(user_input)\n    return True\n"
    ).decode("ascii")
    posted_reviews: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/repos/acme/app/git/blobs/"):
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "sha": "a" * 40,
                    "size": 64,
                    "encoding": "base64",
                    "content": blob_b64,
                },
            )
        if request.url.path == "/repos/acme/app/pulls/15/reviews":
            body = json.loads(request.content.decode("utf-8"))
            posted_reviews.append(body)
            return httpx.Response(200, json={"id": 601, "state": "COMMENTED"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        auth = GitHubAuthProvider(settings, http_client=http_client)
        fetcher = GitHubBlobFetcher(auth, http_client=http_client)
        res = await pipeline_mod.execute_ai_pr_review(
            repo_full_name="acme/app",
            repo_id="repo-1",
            pr_number=15,
            head_sha="deadbeef" * 5,
            parsed_diff=parsed_diff,
            repo_config=repo_cfg,
            settings=settings,
            trace_id="trace-cached-sugg",
            blob_fetcher=fetcher,
            llm_factory=_StubLLMFactory(settings, emit_critical=False),
            sha_cache=sha_cache,
        )
        assert res.cache_hits == 1
        assert "src/auth.py" in res.after_sources_by_file

        pub = GitHubReviewPublisher(auth, http_client=http_client)
        pub_rec = await pub.publish_review(
            "acme/app",
            15,
            head_sha="deadbeef" * 5,
            parsed_diff=res.parsed_diff,
            drafts=res.inline_drafts,
            summary_body=res.summary_markdown,
            event="COMMENT",
            after_sources_by_file=res.after_sources_by_file,
        )
    assert pub_rec.inline_count == 1
    assert "```suggestion" in posted_reviews[0]["comments"][0]["body"]

    # Truncated batch & unreviewable segment must be excluded from SHA cache writes
    trunc_redis = _FakeAsyncRedis()
    trunc_cache = RedisBlobSHACache(trunc_redis)  # type: ignore[arg-type]

    async def _fake_truncated_graph(**_kwargs: Any) -> PRReviewState:
        return PRReviewState(
            pr_id="acme/app#15",
            head_sha="a" * 40,
            trace_id="trace-trunc",
            batches=[
                DiffBatch(
                    batch_index=0,
                    batch_id="b000",
                    file_paths=("src/auth.py",),
                    annotated_diff="@@ -1 +1 @@",
                    estimated_tokens=10,
                )
            ],
            batch_results=[
                BatchReviewResult(
                    batch_index=0,
                    batch_id="b000",
                    truncated_candidates_count=1,
                )
            ],
            unreviewable_segments=[
                UnreviewableDiffSegment(
                    file_path="src/auth.py",
                    hunk_id=1,
                    right_line=2,
                    estimated_tokens=5000,
                    reason="exceeds_batch_budget",
                )
            ],
            status="completed",
        )

    monkeypatch.setattr(pipeline_mod, "run_pr_review_graph", _fake_truncated_graph)
    await pipeline_mod.execute_ai_pr_review(
        repo_full_name="acme/app",
        repo_id="repo-1",
        pr_number=15,
        head_sha="deadbeef" * 5,
        parsed_diff=parsed_diff,
        repo_config=repo_cfg,
        settings=settings,
        trace_id="trace-trunc",
        llm_factory=_StubLLMFactory(settings),
        sha_cache=trunc_cache,
        in_memory_after_sources={"src/auth.py": "def run(user_input):\n    pass\n"},
    )
    assert len(trunc_redis.store) == 0


def test_cli_review_command_no_publish_offline_degradation_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codesight.cli.commands import review as review_mod

    runner = CliRunner()

    # 1. Missing GEMINI_API_KEY without --dry-run exits with code 2
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(
        review_mod,
        "get_settings",
        lambda: Settings(_env_file=None, gemini_api_key=None),
    )
    missing_key_res = runner.invoke(cli_app, ["review", "https://github.com/acme/app/pull/42"])
    assert missing_key_res.exit_code == 2

    # 2. Offline Redis/Qdrant/Postgres degrade softly, close Qdrant, & pass rag_repo_id=None
    settings = Settings(
        _env_file=None,
        gemini_api_key=SecretStr("fake-gemini-key"),
        github_token=None,
    )
    monkeypatch.setattr(review_mod, "get_settings", lambda: settings)

    raw_diff = (
        "diff --git a/src/auth.py b/src/auth.py\n"
        f"index {'1' * 40}..{'a' * 40} 100644\n"
        "--- a/src/auth.py\n"
        "+++ b/src/auth.py\n"
        "@@ -1 +1,2 @@\n"
        " def f():\n"
        "+    return 1\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/app/pulls/42":
            if "vnd.github.diff" in request.headers.get("accept", ""):
                return httpx.Response(200, text=raw_diff)
            return httpx.Response(
                200,
                json={
                    "title": "Clean refactor",
                    "state": "open",
                    "base": {
                        "ref": "main",
                        "sha": "base123",
                        "repo": {"id": 999, "default_branch": "main"},
                    },
                    "head": {"ref": "feat/clean", "sha": "head123"},
                },
            )
        if request.url.path.startswith("/repos/acme/app/contents/src/auth.py"):
            blob_b64 = base64.b64encode(b"def f():\n    return 1\n").decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "sha": "a" * 40,
                    "size": 22,
                    "encoding": "base64",
                    "content": blob_b64,
                },
            )
        return httpx.Response(404)

    class _OfflineRedis:
        async def ping(self) -> None:
            raise redis.exceptions.ConnectionError("Redis offline")

        async def aclose(self) -> None:
            return None

    qdrant_closed = False

    def _mark_qdrant_closed() -> None:
        nonlocal qdrant_closed
        qdrant_closed = True

    class _OfflineEngine:
        async def dispose(self) -> None:
            return None

    def _offline_session_factory(_engine: Any) -> Any:
        raise RuntimeError("Postgres offline")

    captured_rag_ids: list[str | None] = []
    orig_exec = review_mod.execute_ai_pr_review

    async def _spy_exec(*args: Any, **kwargs: Any) -> Any:
        captured_rag_ids.append(kwargs.get("rag_repo_id"))
        return await orig_exec(*args, **kwargs)

    monkeypatch.setattr(review_mod.redis_async, "from_url", lambda *_a, **_kw: _OfflineRedis())
    monkeypatch.setattr(
        review_mod,
        "QdrantZeroCodeStore",
        lambda *_a, **_kw: _StubQdrantStore(fail=True, on_close=_mark_qdrant_closed),
    )
    monkeypatch.setattr(review_mod, "create_db_engine", lambda _s: _OfflineEngine())
    monkeypatch.setattr(review_mod, "create_session_factory", _offline_session_factory)
    monkeypatch.setattr(review_mod, "execute_ai_pr_review", _spy_exec)

    async def _run_offline_cli() -> review_mod.CLIAIReviewBundle:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            return await review_mod.run_cli_ai_review(
                review_mod.parse_github_pr_url("https://github.com/acme/app/pull/42"),
                settings=settings,
                publish=False,
                http_client=http_client,
                llm_factory=_StubLLMFactory(settings, emit_critical=False),
            )

    bundle = asyncio.run(_run_offline_cli())
    assert qdrant_closed is True
    assert captured_rag_ids == [None]
    assert len(bundle.warnings) == 3
    assert any("Redis" in w for w in bundle.warnings)
    assert any("Qdrant" in w for w in bundle.warnings)
    assert any("PostgreSQL" in w for w in bundle.warnings)
    assert bundle.publish_skipped_reason == "skipped (--no-publish)"

    # 3. Verify CLI --no-publish flag forwarding and GitHubBlobFetchError exit code 1
    seen_publish_flags: list[bool | None] = []

    async def _fake_cli_entry(
        _pr_ref: Any,
        *,
        settings: Settings | None = None,
        publish: bool | None = None,
        **_kwargs: Any,
    ) -> review_mod.CLIAIReviewBundle:
        _ = settings
        seen_publish_flags.append(publish)
        return bundle

    monkeypatch.setattr(review_mod, "run_cli_ai_review", _fake_cli_entry)
    cli_res = runner.invoke(
        cli_app,
        ["review", "https://github.com/acme/app/pull/42", "--no-publish"],
    )
    assert cli_res.exit_code == 0
    assert seen_publish_flags == [False]
    assert "Debt Score: 100/100" in cli_res.stdout
    assert "Clean PR" in cli_res.stdout

    async def _raise_blob_err(*_args: Any, **_kwargs: Any) -> Any:
        raise GitHubBlobFetchError("Blob missing", status_code=422)

    monkeypatch.setattr(review_mod, "run_cli_ai_review", _raise_blob_err)
    err_res = runner.invoke(
        cli_app,
        ["review", "https://github.com/acme/app/pull/42", "--no-publish"],
    )
    assert err_res.exit_code == 1
    assert "PR review failed" in err_res.stderr


async def test_telemetry_span_exporter_plumbing_and_cli_precache_uuid_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codesight.cli.commands import review as review_mod
    from codesight.db.models import Repository
    from tests._helpers import RecordingSpanExporter

    for env_key in (
        "GITHUB_APP_ID",
        "GITHUB_PRIVATE_KEY",
        "LLM_PROVIDER",
        "GEMINI_API_KEY",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "LANGFUSE_HOST",
        "LANGFUSE_TRACING_ENABLED",
    ):
        monkeypatch.delenv(env_key, raising=False)

    repo_uuid = uuid.uuid4()
    raw_diff = (
        "diff --git a/src/auth.py b/src/auth.py\n"
        f"index {'1' * 40}..{'b' * 40} 100644\n"
        "--- a/src/auth.py\n"
        "+++ b/src/auth.py\n"
        "@@ -1 +1,2 @@\n"
        " def run(user_input):\n"
        "+    return user_input.strip()\n"
    )
    parsed_diff = SmartDiffParser().parse_diff(raw_diff)
    settings = Settings(
        _env_file=None,
        github_token=SecretStr("ghp_test"),
        gemini_api_key=SecretStr("fake-gemini-key"),
        langfuse_tracing_enabled=True,
        langfuse_public_key="pk-lf-test-ca22",
        langfuse_secret_key=SecretStr("sk-lf-test-ca22"),
        langfuse_host="https://cloud.langfuse.com",
    )

    # 1. execute_ai_pr_review forwards span_exporter and attaches telemetry on uncached run
    recorder = RecordingSpanExporter(fail_after_shutdown=True)
    fake_redis = _FakeAsyncRedis()
    sha_cache = RedisBlobSHACache(fake_redis)  # type: ignore[arg-type]
    exec_res = await pipeline_mod.execute_ai_pr_review(
        repo_full_name="acme/app",
        repo_id=str(repo_uuid),
        pr_number=22,
        head_sha="deadbeef" * 5,
        parsed_diff=parsed_diff,
        repo_config=RepoConfig(),
        settings=settings,
        trace_id="trace-ca22-telemetry",
        llm_factory=_StubLLMFactory(settings, emit_critical=False),
        sha_cache=sha_cache,
        in_memory_after_sources={
            "src/auth.py": "def run(user_input):\n    return user_input.strip()\n"
        },
        span_exporter=recorder,
    )
    assert exec_res.telemetry is not None
    assert exec_res.telemetry.active is True
    assert exec_res.telemetry.flushed is True
    assert exec_res.telemetry.trace_id is not None
    assert len(recorder.spans) > 0
    assert recorder.shutdown_called is False

    # Full SHA cache hit skips LangGraph -> telemetry is None
    cached_res = await pipeline_mod.execute_ai_pr_review(
        repo_full_name="acme/app",
        repo_id=str(repo_uuid),
        pr_number=22,
        head_sha="deadbeef" * 5,
        parsed_diff=parsed_diff,
        repo_config=RepoConfig(),
        settings=settings,
        trace_id="trace-ca22-cached",
        llm_factory=_StubLLMFactory(settings, emit_critical=False),
        sha_cache=sha_cache,
        in_memory_after_sources={
            "src/auth.py": "def run(user_input):\n    return user_input.strip()\n"
        },
        span_exporter=recorder,
    )
    assert cached_res.cache_hits == 1
    assert cached_res.llm_calls == 0
    assert cached_res.telemetry is None

    # 2. Sprint3PRReviewRunner reuses span_exporter across PRs without premature shutdown()
    runner_recorder = RecordingSpanExporter(fail_after_shutdown=True)
    runner_session = _FakeSessionFactory(repo_uuid)
    runner_redis = _FakeAsyncRedis()

    def gh_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/app/check-runs":
            return httpx.Response(201, json={"id": 888})
        if path == "/repos/acme/app/check-runs/888":
            return httpx.Response(200, json={"id": 888})
        if path == "/repos/acme/app/pulls/22":
            if "vnd.github.diff" in request.headers.get("accept", ""):
                return httpx.Response(200, text=raw_diff)
            return httpx.Response(
                200,
                json={
                    "base": {
                        "ref": "main",
                        "sha": "base00",
                        "repo": {"id": 55, "default_branch": "main"},
                    },
                    "head": {"ref": "feat/clean", "sha": "deadbeef" * 5},
                },
            )
        if path == "/repos/acme/app/pulls/23":
            if "vnd.github.diff" in request.headers.get("accept", ""):
                return httpx.Response(200, text=raw_diff)
            return httpx.Response(
                200,
                json={
                    "base": {
                        "ref": "main",
                        "sha": "base00",
                        "repo": {"id": 0, "default_branch": "main"},
                    },
                    "head": {"ref": "feat/zero-id", "sha": "cafebabe" * 5},
                },
            )
        if path.startswith("/repos/acme/app/contents/src/auth.py"):
            b64 = base64.b64encode(b"def run(user_input):\n    return user_input.strip()\n").decode(
                "ascii"
            )
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "sha": "b" * 40,
                    "size": 50,
                    "encoding": "base64",
                    "content": b64,
                },
            )
        if path in {"/repos/acme/app/pulls/22/reviews", "/repos/acme/app/pulls/23/reviews"}:
            return httpx.Response(200, json={"id": 901, "state": "COMMENTED"})
        return httpx.Response(404)

    seen_exporters: list[Any] = []
    orig_pipeline_exec = pipeline_mod.execute_ai_pr_review

    async def _spy_runner_exec(*args: Any, **kwargs: Any) -> Any:
        seen_exporters.append(kwargs.get("span_exporter"))
        return await orig_pipeline_exec(*args, **kwargs)

    monkeypatch.setattr("codesight.worker.pr_review_runner.execute_ai_pr_review", _spy_runner_exec)
    async with httpx.AsyncClient(transport=httpx.MockTransport(gh_handler)) as http_client:
        runner = Sprint3PRReviewRunner(
            settings=settings,
            http_client=http_client,
            session_factory=runner_session,  # type: ignore[arg-type]
            redis_client=runner_redis,  # type: ignore[arg-type]
            llm_factory=_StubLLMFactory(settings, emit_critical=False),
            span_exporter=runner_recorder,
        )
        run_out = await runner.execute(
            {
                "delivery_id": "deliv-ca22-runner-1",
                "repo_id": str(repo_uuid),
                "repo_full_name": "acme/app",
                "pr_number": 22,
                "head_sha": "deadbeef" * 5,
                "base_sha": "main",
                "default_branch": "main",
            }
        )
        assert run_out["status"] == "completed"
        first_span_count = len(runner_recorder.spans)
        assert first_span_count > 0
        assert runner_recorder.shutdown_called is False

        runner_redis.store.clear()
        run_out_2 = await runner.execute(
            {
                "delivery_id": "deliv-ca22-runner-2",
                "repo_id": str(repo_uuid),
                "repo_full_name": "acme/app",
                "pr_number": 22,
                "head_sha": "deadbeef" * 5,
                "base_sha": "main",
                "default_branch": "main",
            }
        )
        assert run_out_2["status"] == "completed"
        assert len(runner_recorder.spans) > first_span_count
        assert runner_recorder.shutdown_called is False
    assert seen_exporters == [runner_recorder, runner_recorder]

    # 3. run_cli_ai_review upserts Repository UUID before commit & before RedisBlobSHACache lookup.
    cli_repo_uuid = uuid.uuid4()

    class _ExpireAfterCommitRow:
        def __init__(self, inner: Repository, session_ref: Any) -> None:
            self._inner = inner
            self._session_ref = session_ref

        @property
        def id(self) -> uuid.UUID:
            if self._session_ref.committed:
                raise RuntimeError("MissingGreenlet: accessed Repository.id after commit")
            return self._inner.id

    class _ExpireSession(_RecordingAsyncSession):
        pass

    class _ExpireSessionFactory:
        def __init__(self, target_uuid: uuid.UUID) -> None:
            self.session = _ExpireSession(target_uuid, repo_exists=False)

        def __call__(self) -> _ExpireSession:
            return self.session

    new_repo_session = _ExpireSessionFactory(cli_repo_uuid)
    upsert_calls: list[dict[str, Any]] = []

    async def _fake_upsert_repo(session: Any, **kwargs: Any) -> Any:
        upsert_calls.append(kwargs)
        row = Repository(
            id=cli_repo_uuid,
            github_repo_id=kwargs.get("github_repo_id"),
            full_name=kwargs["full_name"],
            default_branch=kwargs["default_branch"],
            installation_id=kwargs.get("installation_id"),
        )
        session.added.append(row)
        return _ExpireAfterCommitRow(row, session)

    monkeypatch.setattr(review_mod, "upsert_repository", _fake_upsert_repo)
    monkeypatch.setattr(review_mod, "QdrantZeroCodeStore", _StubQdrantStore)
    cli_redis = _FakeAsyncRedis()
    cli_exporter = RecordingSpanExporter(fail_after_shutdown=True)

    async with httpx.AsyncClient(transport=httpx.MockTransport(gh_handler)) as http_client:
        first_bundle = await review_mod.run_cli_ai_review(
            review_mod.parse_github_pr_url("https://github.com/acme/app/pull/22"),
            settings=settings,
            publish=True,
            http_client=http_client,
            redis_client=cli_redis,  # type: ignore[arg-type]
            session_factory=new_repo_session,  # type: ignore[arg-type]
            llm_factory=_StubLLMFactory(settings, emit_critical=False),
            span_exporter=cli_exporter,
        )
        assert len(upsert_calls) == 1
        assert upsert_calls[0]["github_repo_id"] == 55
        assert new_repo_session.session.committed is True
        assert first_bundle.ai_result.cache_misses == 1
        assert first_bundle.ai_result.telemetry is not None
        assert first_bundle.ai_result.telemetry.flushed is True
        assert len(cli_exporter.spans) > 0
        assert cli_exporter.shutdown_called is False
        # Cache key must use canonical PostgreSQL UUID, NOT github_repo_id (55)
        expected_prefix = f"file_review:{cli_repo_uuid}:{'b' * 40}:{RepoConfig().config_hash}:"
        assert any(k.startswith(expected_prefix) for k in cli_redis.store)

        existing_repo_session = _ExpireSessionFactory(cli_repo_uuid)
        second_bundle = await review_mod.run_cli_ai_review(
            review_mod.parse_github_pr_url("https://github.com/acme/app/pull/22"),
            settings=settings,
            publish=False,
            http_client=http_client,
            redis_client=cli_redis,  # type: ignore[arg-type]
            session_factory=existing_repo_session,  # type: ignore[arg-type]
            llm_factory=_StubLLMFactory(settings, emit_critical=False),
            span_exporter=cli_exporter,
        )
        assert len(upsert_calls) == 2
        assert second_bundle.ai_result.cache_hits == 1
        assert second_bundle.ai_result.llm_calls == 0

        # Non-positive github_repo_id (0) must normalize to None before upsert_repository
        zero_id_session = _ExpireSessionFactory(cli_repo_uuid)
        await review_mod.run_cli_ai_review(
            review_mod.parse_github_pr_url("https://github.com/acme/app/pull/23"),
            settings=settings,
            publish=False,
            http_client=http_client,
            redis_client=cli_redis,  # type: ignore[arg-type]
            session_factory=zero_id_session,  # type: ignore[arg-type]
            llm_factory=_StubLLMFactory(settings, emit_critical=False),
            span_exporter=cli_exporter,
        )
        assert upsert_calls[2]["github_repo_id"] is None

        # Pre-cache upsert failure rolls back cleanly and falls back to github_repo_id
        async def _failing_upsert_repo(session: Any, **kwargs: Any) -> Any:
            _ = session, kwargs
            raise RuntimeError("db down")

        monkeypatch.setattr(review_mod, "upsert_repository", _failing_upsert_repo)
        failing_session = _ExpireSessionFactory(cli_repo_uuid)
        fallback_redis = _FakeAsyncRedis()
        fallback_bundle = await review_mod.run_cli_ai_review(
            review_mod.parse_github_pr_url("https://github.com/acme/app/pull/22"),
            settings=settings,
            publish=False,
            http_client=http_client,
            redis_client=fallback_redis,  # type: ignore[arg-type]
            session_factory=failing_session,  # type: ignore[arg-type]
            llm_factory=_StubLLMFactory(settings, emit_critical=False),
            span_exporter=cli_exporter,
        )
        assert failing_session.session.rolled_back is True
        assert any("PostgreSQL unavailable" in w for w in fallback_bundle.warnings)
        assert (
            f"file_review:55:{'b' * 40}:{RepoConfig().config_hash}" in fallback_redis.store
            or any(
                k.startswith(f"file_review:55:{'b' * 40}:{RepoConfig().config_hash}:")
                for k in fallback_redis.store
            )
        )
        assert fallback_bundle.db_review_id is None
        # P2-03: persist_pr_review_result executes superseded UPDATE for completed reviews
        assert len(new_repo_session.session.executed) >= 1


def test_cli_review_summary_with_rich_closing_tag_no_markup_error() -> None:
    """P1-04a: summary_markdown with literal `[/api]` or `[/div]` prints cleanly."""
    import io

    from rich.console import Console

    from codesight.cli.commands import review as review_mod
    from codesight.scoring.debt_scorer import DebtScoreBreakdown
    from codesight.scoring.report_composer import SmartGateDecision
    from codesight.worker.ai_review_pipeline import PRReviewExecutionResult

    pr_ref = review_mod.parse_github_pr_url("https://github.com/acme/app/pull/77")
    dry = review_mod.PRDryRunBundle(
        pr_ref=pr_ref,
        title="Test literal markup",
        state="open",
        base_ref="main",
        head_ref="feat/test",
        head_sha="a" * 40,
        default_branch="main",
        repo_config=RepoConfig(),
        parsed_diff=SmartDiffParser().parse_patch_entries([]),
        diff_source="diff",
        elapsed_ms=10.0,
    )
    ai_res = PRReviewExecutionResult(
        parsed_diff=dry.parsed_diff,
        verified_findings=(),
        inline_drafts=(),
        info_findings=(),
        breakdown=DebtScoreBreakdown(
            score=95,
            weighted_findings_penalty=5.0,
            complexity_penalty=0.0,
            untested_penalty=0.0,
            critical_count=0,
            warning_count=0,
            info_count=1,
        ),
        gate=SmartGateDecision(
            passed=True,
            review_event="COMMENT",
            check_conclusion="success",
            min_debt_score=60,
            debt_score=95,
            critical_count=0,
            reasons=(),
        ),
        summary_markdown="Review notes: check route `[/api]/users` and `[/div]` tag.",
        cache_hits=0,
        cache_misses=1,
        tokens_saved_pct=50.0,
        latency_ms=25,
        after_sources_by_file={},
        llm_calls=1,
        trace_id="trace-markup",
    )
    bundle = review_mod.CLIAIReviewBundle(pr_bundle=dry, ai_result=ai_res)
    buf = io.StringIO()
    review_mod.render_ai_review_report(Console(file=buf, force_terminal=False), bundle)
    out = buf.getvalue()
    assert "[/api]/users" in out
    assert "[/div]" in out


@pytest.mark.asyncio
async def test_cli_review_public_fallback_with_app_creds_and_40hex_enrichment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-04b: `--no-publish` on third-party public repo falls back cleanly when App returns 404."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from codesight.cli.commands import review as review_mod

    monkeypatch.setattr(review_mod, "QdrantZeroCodeStore", _StubQdrantStore)

    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    settings = Settings(
        _env_file=None,
        github_app_id="123456",
        github_private_key=SecretStr(pem),
        gemini_api_key=SecretStr("fake-gemini"),
    )

    short_diff = (
        "diff --git a/src/public.py b/src/public.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/public.py\n"
        "+++ b/src/public.py\n"
        "@@ -1 +1,2 @@\n"
        " def ok():\n"
        "+    return 1\n"
    )
    full_sha = "2" * 40
    blob_b64 = base64.b64encode(b"def ok():\n    return 1\n").decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/thirdparty/open-repo/installation":
            return httpx.Response(404, json={"message": "Not Found"})
        if path == "/repos/thirdparty/open-repo/pulls/12":
            if "vnd.github.diff" in request.headers.get("accept", ""):
                return httpx.Response(200, text=short_diff)
            return httpx.Response(
                200,
                json={
                    "title": "Public PR",
                    "state": "open",
                    "base": {
                        "ref": "main",
                        "sha": "base000",
                        "repo": {"id": 777, "default_branch": "main"},
                    },
                    "head": {"ref": "feat/pub", "sha": "head999"},
                },
            )
        if path == "/repos/thirdparty/open-repo/pulls/12/files":
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "src/public.py",
                        "status": "modified",
                        "sha": full_sha,
                        "patch": "@@ -1 +1,2 @@\n def ok():\n+    return 1\n",
                    }
                ],
            )
        if path == f"/repos/thirdparty/open-repo/git/blobs/{full_sha}":
            return httpx.Response(
                200,
                json={"sha": full_sha, "size": 22, "encoding": "base64", "content": blob_b64},
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        bundle = await review_mod.run_cli_ai_review(
            review_mod.parse_github_pr_url("https://github.com/thirdparty/open-repo/pull/12"),
            settings=settings,
            publish=False,
            http_client=client,
            redis_client=_FakeAsyncRedis(),  # type: ignore[arg-type]
            session_factory=_FakeSessionFactory(uuid.uuid4()),  # type: ignore[arg-type]
            llm_factory=_StubLLMFactory(settings, emit_critical=False),
        )
    pf = bundle.ai_result.parsed_diff.get_file("src/public.py")
    assert pf is not None
    assert pf.blob_sha == full_sha
    assert not any("Qdrant RAG unavailable" in warning for warning in bundle.warnings)
    assert bundle.ai_result.cache_misses == 1


@pytest.mark.asyncio
async def test_sprint3_runner_publish_receipt_prevents_duplicate_github_post() -> None:
    """P1-06b & P2-06b: Redis publish receipt stops duplicate POST and suppresses stub log."""
    import io

    from codesight.core.logging import configure_logging
    from codesight.worker.lifecycle import execute_pr_review_lifecycle

    settings = Settings(
        _env_file=None,
        github_token=SecretStr("ghp_test"),
        gemini_api_key=SecretStr("fake-gemini"),
    )
    raw_diff = (
        "diff --git a/src/svc.py b/src/svc.py\n"
        f"index {'1' * 40}..{'a' * 40} 100644\n"
        "--- a/src/svc.py\n"
        "+++ b/src/svc.py\n"
        "@@ -1 +1,2 @@\n"
        " def f():\n"
        "+    return 1\n"
    )
    post_review_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_review_calls
        path = request.url.path
        if path == "/repos/acme/app/pulls/33" and "vnd.github.diff" in request.headers.get(
            "accept", ""
        ):
            return httpx.Response(200, text=raw_diff)
        if path == "/repos/acme/app/pulls/33/files":
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "src/svc.py",
                        "status": "modified",
                        "sha": "a" * 40,
                        "patch": "@@ -1 +1,2 @@\n def f():\n+    return 1\n",
                    }
                ],
            )
        if path == "/repos/acme/app/contents/src/svc.py":
            b64 = base64.b64encode(b"def f():\n    return 1\n").decode("ascii")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "sha": "a" * 40,
                    "size": 20,
                    "encoding": "base64",
                    "content": b64,
                },
            )
        if path == f"/repos/acme/app/git/blobs/{'a' * 40}":
            b64 = base64.b64encode(b"def f():\n    return 1\n").decode("ascii")
            return httpx.Response(
                200,
                json={"sha": "a" * 40, "size": 20, "encoding": "base64", "content": b64},
            )
        if path == "/repos/acme/app/check-runs" and request.method == "POST":
            return httpx.Response(
                201,
                json={"id": 101, "name": "CodeSight-AI Review", "status": "in_progress"},
            )
        if path == "/repos/acme/app/check-runs/101" and request.method == "PATCH":
            return httpx.Response(
                200,
                json={"id": 101, "name": "CodeSight-AI Review", "status": "completed"},
            )
        if path == "/repos/acme/app/pulls/33/reviews" and request.method == "POST":
            post_review_calls += 1
            return httpx.Response(
                200, json={"id": 901, "html_url": "https://gh/r/901", "state": "COMMENTED"}
            )
        return httpx.Response(404)

    shared_redis = _FakeAsyncRedis()
    payload = {
        "delivery_id": "deliv-retry-33",
        "repo_id": str(uuid.uuid4()),
        "repo_full_name": "acme/app",
        "pr_number": 33,
        "head_sha": "b" * 40,
        "base_sha": "main",
        "default_branch": "main",
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        runner = Sprint3PRReviewRunner(
            settings=settings,
            http_client=client,
            redis_client=shared_redis,  # type: ignore[arg-type]
            session_factory=_FakeSessionFactory(uuid.UUID(payload["repo_id"])),  # type: ignore[arg-type]
            llm_factory=_StubLLMFactory(settings, emit_critical=False),
        )
        res1 = await runner.execute(payload)
        res2 = await runner.execute(payload)

    assert res1["status"] == "completed"
    assert res2["status"] == "completed"
    assert post_review_calls == 1

    # P2-06b: live review_fn execution does not emit webhook_pr_stub_received
    buf = io.StringIO()
    configure_logging(level="INFO", service_name="test-lifecycle", stream=buf)

    async def _noop_review(_ctx: Any) -> None:
        return None

    lc_out = await execute_pr_review_lifecycle(
        {"repo_full_name": "acme/app", "pr_number": 33, "action": "opened"},
        settings=settings,
        review_fn=_noop_review,
        check_entry_supersede=False,
    )
    assert lc_out["status"] == "accepted"
    assert "webhook_pr_stub_received" not in buf.getvalue()


@pytest.mark.asyncio
async def test_cli_review_default_publish_auto_downgrades_and_explicit_publish_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S3-04: `publish=None` auto-downgrades on third-party public repo; `publish=True` fails."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from codesight.cli.commands import review as review_mod

    monkeypatch.setattr(review_mod, "QdrantZeroCodeStore", _StubQdrantStore)

    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    settings = Settings(
        _env_file=None,
        github_app_id="123456",
        github_private_key=SecretStr(pem),
        gemini_api_key=SecretStr("fake-gemini"),
    )
    short_diff = (
        "diff --git a/src/public.py b/src/public.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/public.py\n"
        "+++ b/src/public.py\n"
        "@@ -1 +1,2 @@\n"
        " def ok():\n"
        "+    return 1\n"
    )
    full_sha = "2" * 40
    blob_b64 = base64.b64encode(b"def ok():\n    return 1\n").decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/thirdparty/open-repo/installation":
            return httpx.Response(404, json={"message": "Not Found"})
        if path == "/repos/thirdparty/open-repo/pulls/12":
            if "vnd.github.diff" in request.headers.get("accept", ""):
                return httpx.Response(200, text=short_diff)
            return httpx.Response(
                200,
                json={
                    "title": "Public PR",
                    "state": "open",
                    "base": {
                        "ref": "main",
                        "sha": "base000",
                        "repo": {"id": 777, "default_branch": "main"},
                    },
                    "head": {"ref": "feat/pub", "sha": "head999"},
                },
            )
        if path == "/repos/thirdparty/open-repo/pulls/12/files":
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "src/public.py",
                        "status": "modified",
                        "sha": full_sha,
                        "patch": "@@ -1 +1,2 @@\n def ok():\n+    return 1\n",
                    }
                ],
            )
        if path == f"/repos/thirdparty/open-repo/git/blobs/{full_sha}":
            return httpx.Response(
                200,
                json={"sha": full_sha, "size": 22, "encoding": "base64", "content": blob_b64},
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        bundle = await review_mod.run_cli_ai_review(
            review_mod.parse_github_pr_url("https://github.com/thirdparty/open-repo/pull/12"),
            settings=settings,
            publish=None,
            http_client=client,
            redis_client=_FakeAsyncRedis(),  # type: ignore[arg-type]
            session_factory=_FakeSessionFactory(uuid.uuid4()),  # type: ignore[arg-type]
            llm_factory=_StubLLMFactory(settings, emit_critical=False),
        )
        assert bundle.published_review is None
        assert bundle.publish_skipped_reason == "skipped (no repo write auth)"
        assert any("lack access" in warning for warning in bundle.warnings)
        assert not any("Qdrant RAG unavailable" in warning for warning in bundle.warnings)
        pf = bundle.ai_result.parsed_diff.get_file("src/public.py")
        assert pf is not None and pf.blob_sha == full_sha

        with pytest.raises(review_mod.CLIReviewError, match="do not have access"):
            await review_mod.run_cli_ai_review(
                review_mod.parse_github_pr_url("https://github.com/thirdparty/open-repo/pull/12"),
                settings=settings,
                publish=True,
                http_client=client,
                redis_client=_FakeAsyncRedis(),  # type: ignore[arg-type]
                session_factory=_FakeSessionFactory(uuid.uuid4()),  # type: ignore[arg-type]
                llm_factory=_StubLLMFactory(settings, emit_critical=False),
            )


@pytest.mark.asyncio
async def test_pat_403_public_fallback_in_dry_run_and_blob_fetcher() -> None:
    """S3-04: scoped PAT returning 403 on public repo falls back to unauthenticated read."""
    from codesight.cli.commands import review as review_mod
    from codesight.vcs.blob_fetcher import BlobSliceRequest

    settings = Settings(
        _env_file=None,
        github_token=SecretStr("github_pat_scoped_only"),
    )
    short_diff = (
        "diff --git a/src/public.py b/src/public.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/public.py\n"
        "+++ b/src/public.py\n"
        "@@ -1 +1,2 @@\n"
        " def ok():\n"
        "+    return 1\n"
    )
    full_sha = "3" * 40
    blob_b64 = base64.b64encode(b"def ok():\n    return 1\n").decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        if "authorization" in request.headers:
            return httpx.Response(403, json={"message": "Resource not accessible by token"})
        path = request.url.path
        if path == "/repos/thirdparty/open-repo/pulls/15":
            if "vnd.github.diff" in request.headers.get("accept", ""):
                return httpx.Response(200, text=short_diff)
            return httpx.Response(
                200,
                json={
                    "title": "Public PAT Fallback",
                    "state": "open",
                    "base": {
                        "ref": "main",
                        "sha": "base000",
                        "repo": {"id": 888, "default_branch": "main"},
                    },
                    "head": {"ref": "feat/pub", "sha": "head999"},
                },
            )
        if path == f"/repos/thirdparty/open-repo/git/blobs/{full_sha}":
            return httpx.Response(
                200,
                json={"sha": full_sha, "size": 22, "encoding": "base64", "content": blob_b64},
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        dry_run = await review_mod.fetch_pull_request_dry_run(
            review_mod.parse_github_pr_url("https://github.com/thirdparty/open-repo/pull/15"),
            settings=settings,
            http_client=client,
        )
        assert dry_run.title == "Public PAT Fallback"

        auth_provider = GitHubAuthProvider(settings, http_client=client)
        fetcher = GitHubBlobFetcher(
            auth_provider,
            http_client=client,
            allow_public_fallback=True,
        )
        report = await fetcher.fetch_slices(
            [
                BlobSliceRequest(
                    repo_full_name="thirdparty/open-repo",
                    file_path="src/public.py",
                    start_line=1,
                    end_line=2,
                    blob_sha=full_sha,
                )
            ]
        )
        assert len(report.slices) == 1
        assert report.slices[0].status == "ok"


@pytest.mark.asyncio
async def test_worker_runtime_pr_rag_pools_provider_independent_and_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S3-01: OpenAI worker attaches Qdrant without GEMINI_API_KEY and flags degraded Qdrant."""
    from codesight.worker import celery_app as celery_mod

    openai_settings = Settings(
        _env_file=None,
        llm_provider="openai",
        auditor_model="gpt-4o-mini",
        critic_model="gpt-4o-mini",
        openai_api_key=SecretStr("sk-test-openai"),
        github_token=SecretStr("ghp_test"),
    )

    runtime = celery_mod._WorkerAsyncRuntime()
    monkeypatch.setattr(
        celery_mod,
        "QdrantZeroCodeStore",
        lambda *, settings: _StubQdrantStore(settings=settings, exists=True),
    )
    store, embedder = await runtime._ensure_pr_rag_pools(openai_settings)
    assert store is not None
    assert embedder is None

    # Unindexed collection returns (None, None) without raising
    runtime_unindexed = celery_mod._WorkerAsyncRuntime()
    monkeypatch.setattr(
        celery_mod,
        "QdrantZeroCodeStore",
        lambda *, settings: _StubQdrantStore(settings=settings, exists=False),
    )
    store2, embedder2 = await runtime_unindexed._ensure_pr_rag_pools(openai_settings)
    assert store2 is None
    assert embedder2 is None

    # Degraded Qdrant inside run_pr_webhook_task_sync propagates rag_degraded=True
    captured_kwargs: list[dict[str, Any]] = []
    runtime_degraded = celery_mod._WorkerAsyncRuntime()

    async def _fake_ensure_pools(_cfg: Settings) -> tuple[Any, Any, Any]:
        return None, None, None

    async def _fake_ensure_auth(_cfg: Settings, **_kw: Any) -> Any:
        return None

    async def _fake_ensure_pr_rag(_cfg: Settings) -> tuple[Any, Any]:
        raise RuntimeError("Qdrant down")

    async def _fake_run_pr_task(_payload: Any, **kwargs: Any) -> dict[str, str]:
        captured_kwargs.append(kwargs)
        return {"status": "completed"}

    monkeypatch.setattr(runtime_degraded, "_ensure_pools", _fake_ensure_pools)
    monkeypatch.setattr(runtime_degraded, "_ensure_auth_provider", _fake_ensure_auth)
    monkeypatch.setattr(runtime_degraded, "_ensure_pr_rag_pools", _fake_ensure_pr_rag)
    monkeypatch.setattr(celery_mod, "run_pr_webhook_task", _fake_run_pr_task)

    try:
        out = await asyncio.to_thread(
            runtime_degraded.run_pr_webhook_task_sync,
            {
                "repo_id": "repo-99",
                "repo_full_name": "acme/app",
                "pr_number": 99,
                "head_sha": "a" * 40,
            },
            settings=openai_settings,
        )
        assert out["status"] == "completed"
        assert len(captured_kwargs) == 1
        assert captured_kwargs[0]["rag_degraded"] is True
    finally:
        runtime_degraded.shutdown()


@pytest.mark.asyncio
async def test_execute_ai_pr_review_closes_owned_llm_factory_only_and_degrades_on_qdrant_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[A01-08/A01-09] Local LLMFactory closes in finally; hanging Qdrant degrades cleanly."""
    import time

    from codesight.worker import celery_app as celery_mod

    settings = Settings(
        _env_file=None,
        github_token=SecretStr("ghp_test"),
        gemini_api_key=SecretStr("fake-gemini"),
    )
    raw_diff = (
        "diff --git a/src/app.py b/src/app.py\n"
        f"index {'1' * 40}..{'a' * 40} 100644\n"
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def f():\n"
        "-    return 1\n"
        "+    return 2\n"
    )
    parsed_diff = SmartDiffParser().parse_diff(raw_diff)
    sources = {"src/app.py": "def f():\n    return 2\n"}

    owned_closed = 0
    should_fail_graph = False

    class _OwnedSpyFactory(LLMFactory):
        def __init__(self, *, settings: Settings) -> None:
            super().__init__(settings=settings, structured_invoker=self._invoke)

        async def _invoke(self, *_args: Any, **_kwargs: Any) -> StructuredInvocationResult[Any]:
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

        async def aclose(self) -> None:
            nonlocal owned_closed
            owned_closed += 1

    async def _fake_graph(**kwargs: Any) -> PRReviewState:
        _ = kwargs
        if should_fail_graph:
            raise RuntimeError("graph boom")
        return PRReviewState(
            pr_id="acme/app#1",
            head_sha="a" * 40,
            trace_id="t-close",
            status="completed",
        )

    monkeypatch.setattr(pipeline_mod, "LLMFactory", _OwnedSpyFactory)
    monkeypatch.setattr(pipeline_mod, "run_pr_review_graph", _fake_graph)

    # 1a. Local LLMFactory (llm_factory=None) closes in finally on success
    await pipeline_mod.execute_ai_pr_review(
        repo_full_name="acme/app",
        repo_id="repo-1",
        pr_number=1,
        head_sha="a" * 40,
        parsed_diff=parsed_diff,
        repo_config=RepoConfig(),
        settings=settings,
        trace_id="t-owned-ok",
        in_memory_after_sources=sources,
    )
    assert owned_closed == 1

    # 1b. Local LLMFactory closes in finally even when graph raises
    should_fail_graph = True
    with pytest.raises(RuntimeError, match="graph boom"):
        await pipeline_mod.execute_ai_pr_review(
            repo_full_name="acme/app",
            repo_id="repo-1",
            pr_number=1,
            head_sha="a" * 40,
            parsed_diff=parsed_diff,
            repo_config=RepoConfig(),
            settings=settings,
            trace_id="t-owned-err",
            in_memory_after_sources=sources,
        )
    assert owned_closed == 2

    # 1c. Caller-supplied llm_factory is NOT closed by execute_ai_pr_review
    should_fail_graph = False
    injected_factory = _OwnedSpyFactory(settings=settings)
    await pipeline_mod.execute_ai_pr_review(
        repo_full_name="acme/app",
        repo_id="repo-1",
        pr_number=1,
        head_sha="a" * 40,
        parsed_diff=parsed_diff,
        repo_config=RepoConfig(),
        settings=settings,
        trace_id="t-injected",
        llm_factory=injected_factory,
        in_memory_after_sources=sources,
    )
    assert owned_closed == 2

    # 2. _ensure_pr_rag_pools times out hanging collection_exists in < 2.0s and degrades
    class _HangingCollectionStore:
        def __init__(self, *, settings: Settings) -> None:
            _ = settings
            self.client = SimpleNamespace(collection_exists=self._hang)

        async def _hang(self, _name: str) -> bool:
            await asyncio.sleep(5.0)
            return True

        async def aclose(self) -> None:
            return None

    runtime_hang = celery_mod._WorkerAsyncRuntime()
    monkeypatch.setattr(celery_mod, "QdrantZeroCodeStore", _HangingCollectionStore)

    async def _fake_pools(_s: Settings) -> tuple[Any, Any, Any]:
        return None, None, None

    async def _fake_auth(_s: Settings, **_kw: Any) -> Any:
        return None

    rag_flags: list[bool] = []

    async def _cap_task(_payload: Any, **kwargs: Any) -> dict[str, str]:
        rag_flags.append(bool(kwargs.get("rag_degraded")))
        return {"status": "completed"}

    monkeypatch.setattr(runtime_hang, "_ensure_pools", _fake_pools)
    monkeypatch.setattr(runtime_hang, "_ensure_auth_provider", _fake_auth)
    monkeypatch.setattr(celery_mod, "run_pr_webhook_task", _cap_task)
    try:
        started = time.perf_counter()
        out = await asyncio.to_thread(
            runtime_hang.run_pr_webhook_task_sync,
            {
                "repo_id": "repo-hang",
                "repo_full_name": "acme/app",
                "pr_number": 5,
                "head_sha": "a" * 40,
            },
            settings=settings,
        )
        elapsed = time.perf_counter() - started
        assert out["status"] == "completed"
        assert rag_flags == [True]
        assert elapsed < 2.0
    finally:
        runtime_hang.shutdown()

    # 3. execute_ai_pr_review degrades cleanly & skips SHA cache when Qdrant hangs past SLA
    class _HangingQueryStore:
        async def find_by_called_symbols(self, *_args: Any, **_kwargs: Any) -> tuple[Any, ...]:
            await asyncio.sleep(5.0)
            return ()

        async def find_by_symbol_names(self, *_args: Any, **_kwargs: Any) -> tuple[Any, ...]:
            await asyncio.sleep(5.0)
            return ()

        async def search_similar(self, *_args: Any, **_kwargs: Any) -> tuple[Any, ...]:
            await asyncio.sleep(5.0)
            return ()

    from codesight.agents.llm_factory import bind_pr_sla_deadline

    hang_redis = _FakeAsyncRedis()
    hang_cache = RedisBlobSHACache(hang_redis)  # type: ignore[arg-type]
    hang_diff = SmartDiffParser().parse_diff(
        "diff --git a/src/app.py b/src/app.py\n"
        f"index {'1' * 40}..{'a' * 40} 100644\n"
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def f():\n"
        "-    return 1\n"
        "+    return helper_fn()\n"
    )
    hang_sources = {"src/app.py": "def f():\n    return helper_fn()\n"}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(404))
    ) as http_client:
        fetcher = GitHubBlobFetcher(
            GitHubAuthProvider(settings, http_client=http_client),
            http_client=http_client,
        )
        t_start = time.perf_counter()
        with bind_pr_sla_deadline(0.15):
            res_deg = await pipeline_mod.execute_ai_pr_review(
                repo_full_name="acme/app",
                repo_id="repo-1",
                pr_number=2,
                head_sha="a" * 40,
                parsed_diff=hang_diff,
                repo_config=RepoConfig(),
                settings=settings,
                trace_id="t-qdrant-timeout",
                blob_fetcher=fetcher,
                llm_factory=injected_factory,
                sha_cache=hang_cache,
                qdrant_store=_HangingQueryStore(),  # type: ignore[arg-type]
                in_memory_after_sources=hang_sources,
            )
        t_elapsed = time.perf_counter() - t_start
    assert t_elapsed < 1.5
    assert res_deg.cache_misses == 1
    assert len(hang_redis.store) == 0


@pytest.mark.asyncio
async def test_persist_pr_review_and_week1_audit_acquire_pg_advisory_lock_and_guard_status() -> (
    None
):
    """[A01-20/A01-21] Postgres sessions take advisory xact lock and guard 'processed'."""
    from typing import cast

    from sqlalchemy.dialects import postgresql

    repo_uuid = uuid.uuid4()

    class _PgDialectsSession(_RecordingAsyncSession):
        def get_bind(self) -> Any:
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    pg_dialect = cast(Any, postgresql.dialect)()

    def _compile_pg(stmt: Any) -> tuple[str, dict[str, Any]]:
        compiled = stmt.compile(dialect=pg_dialect)
        return str(compiled), dict(compiled.params)

    # 1. persist_pr_review_result acquires pg_advisory_xact_lock before UPDATE/INSERT
    pg_factory = _FakeSessionFactory(repo_uuid)
    pg_factory.session = _PgDialectsSession(repo_uuid)
    await pipeline_mod.persist_pr_review_result(
        pg_factory,  # type: ignore[arg-type]
        repo_full_name="acme/pg",
        pr_number=88,
        head_sha="a" * 40,
        repo_id=str(repo_uuid),
        delivery_id="deliv-pg-1",
        review_status="completed",
        webhook_status="failed",
    )
    compiled_stmts = [_compile_pg(stmt) for stmt in pg_factory.session.executed]
    sql_texts = [sql for sql, _ in compiled_stmts]
    assert len(compiled_stmts) == 3
    # Statement 0: monotonic WebhookEvent update
    wh_sql, wh_params = compiled_stmts[0]
    assert "UPDATE webhook_events" in wh_sql
    assert "webhook_events.status !=" in wh_sql
    assert "processed" in wh_params.values()
    assert "failed" in wh_params.values()
    # Statement 1: pg_advisory_xact_lock before Statement 2: UPDATE pr_reviews
    assert "pg_advisory_xact_lock" in sql_texts[1]
    assert compiled_stmts[1][1].get("lock_key") == f"pr_review:{repo_uuid}:88"
    assert "UPDATE pr_reviews" in sql_texts[2]

    # 2. Week1PRReviewRunner._record_audit uses identical lock order & monotonic WebhookEvent guard
    w1_factory = _FakeSessionFactory(repo_uuid)
    w1_factory.session = _PgDialectsSession(repo_uuid)
    runner = Week1PRReviewRunner(
        settings=Settings(_env_file=None, github_token=SecretStr("ghp_test")),
        session_factory=w1_factory,  # type: ignore[arg-type]
    )
    await runner._record_audit(
        delivery_id="deliv-pg-2",
        repo_id=str(repo_uuid),
        pr_number=89,
        head_sha="b" * 40,
        review_status="completed",
        webhook_status="failed",
        info_count=0,
        tokens_saved_pct=0.0,
        latency_ms=10,
        trace_id="t-w1-pg",
    )
    w1_stmts = [_compile_pg(stmt) for stmt in w1_factory.session.executed]
    assert len(w1_stmts) == 3
    assert "webhook_events.status !=" in w1_stmts[0][0]
    assert "processed" in w1_stmts[0][1].values()
    assert "pg_advisory_xact_lock" in w1_stmts[1][0]
    assert w1_stmts[1][1].get("lock_key") == f"pr_review:{repo_uuid}:89"
    assert "UPDATE pr_reviews" in w1_stmts[2][0]

    # 3. webhook_status="processed" updates unconditionally without status != 'processed'
    ok_factory = _FakeSessionFactory(repo_uuid)
    ok_factory.session = _PgDialectsSession(repo_uuid)
    await pipeline_mod.persist_pr_review_result(
        ok_factory,  # type: ignore[arg-type]
        repo_full_name="acme/pg",
        pr_number=90,
        head_sha="c" * 40,
        repo_id=str(repo_uuid),
        delivery_id="deliv-pg-ok",
        review_status="failed",
        webhook_status="processed",
    )
    ok_sql, ok_params = _compile_pg(ok_factory.session.executed[0])
    assert "UPDATE webhook_events" in ok_sql
    assert "webhook_events.status !=" not in ok_sql
    assert "processed" in ok_params.values()


@pytest.mark.asyncio
async def test_audit02_10_persist_pr_review_omits_info_suggestion_and_syncs_lines() -> None:
    from codesight.scoring.debt_scorer import DebtScoreBreakdown
    from codesight.scoring.report_composer import SmartGateDecision

    repo_uuid = uuid.uuid4()
    session_factory = _FakeSessionFactory(repo_uuid)
    info_finding = VerifiedFinding(
        candidate_id="b000-log-000",
        role="logic_performance_auditor",
        batch_index=0,
        file_path="src/info.py",
        start_line=10,
        end_line=12,
        severity="INFO",
        category="maintainability",
        title="Minor style hint",
        evidence="Consider helper return.",
        confidence=0.88,
        rationale="Non-blocking info.",
        suggestion=CodeSuggestion(
            start_line=11,
            end_line=11,
            replacement_code="    return ok()",
            explanation="Hidden info suggestion",
        ),
    )
    warn_finding = VerifiedFinding(
        candidate_id="b000-log-001",
        role="logic_performance_auditor",
        batch_index=0,
        file_path="src/warn.py",
        start_line=20,
        end_line=25,
        severity="WARNING",
        category="bug",
        title="Unsafe branch",
        evidence="Missing guard.",
        confidence=0.92,
        rationale="Verified warning.",
        suggestion=CodeSuggestion(
            start_line=22,
            end_line=23,
            replacement_code="    return safe()",
            explanation="Inline warning fix",
        ),
    )
    crit_finding = VerifiedFinding(
        candidate_id="b000-sec-000",
        role="security_auditor",
        batch_index=0,
        file_path="src/crit.py",
        start_line=30,
        end_line=32,
        severity="CRITICAL",
        category="security",
        title="Hardcoded secret",
        evidence="Literal token.",
        confidence=0.98,
        rationale="Verified critical.",
        suggestion=None,
    )
    exec_result = pipeline_mod.PRReviewExecutionResult(
        parsed_diff=SmartDiffParser().parse_patch_entries([]),
        verified_findings=(info_finding, warn_finding, crit_finding),
        inline_drafts=(),
        info_findings=(info_finding,),
        breakdown=DebtScoreBreakdown(
            score=63,
            weighted_findings_penalty=37.0,
            complexity_penalty=0.0,
            untested_penalty=0.0,
            critical_count=1,
            warning_count=1,
            info_count=1,
        ),
        gate=SmartGateDecision(
            passed=False,
            review_event="REQUEST_CHANGES",
            check_conclusion="failure",
            reasons=("1 CRITICAL finding(s) detected",),
            min_debt_score=60,
            debt_score=63,
            critical_count=1,
        ),
        summary_markdown="summary",
        cache_hits=0,
        cache_misses=3,
        tokens_saved_pct=50.0,
        latency_ms=100,
        after_sources_by_file={},
        llm_calls=3,
        trace_id="trace-a02-10",
    )
    await pipeline_mod.persist_pr_review_result(
        session_factory,  # type: ignore[arg-type]
        repo_full_name="acme/app",
        pr_number=42,
        head_sha="d" * 40,
        repo_id=str(repo_uuid),
        result=exec_result,
    )
    persisted = [x for x in session_factory.session.added if isinstance(x, ReviewFinding)]
    by_path = {row.file_path: row for row in persisted}
    assert by_path["src/info.py"].suggestion_code is None
    assert by_path["src/info.py"].start_line == 10
    assert by_path["src/info.py"].end_line == 12
    assert by_path["src/warn.py"].suggestion_code == "    return safe()"
    assert by_path["src/warn.py"].start_line == 22
    assert by_path["src/warn.py"].end_line == 23
    assert by_path["src/crit.py"].suggestion_code is None
    assert by_path["src/crit.py"].start_line == 30
    assert by_path["src/crit.py"].end_line == 32


@pytest.mark.asyncio
async def test_audit02_02_persist_and_sprint3_runner_do_not_downgrade_newer_completed_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[A02-02] Out-of-order audit records superseded SHA_1 without downgrading SHA_2."""
    from codesight.agents.schemas import VerifiedFinding
    from codesight.diff.smart_diff_parser import SmartDiffParser
    from codesight.scoring.debt_scorer import TechnicalDebtScorer
    from codesight.scoring.report_composer import SmartGateDecision
    from codesight.worker.ai_review_pipeline import PRReviewExecutionResult
    from codesight.worker.supersede_lock import pr_active_sha_key

    repo_uuid = uuid.uuid4()
    sha1 = "1" * 40
    sha2 = "2" * 40
    raw_diff = (
        "diff --git a/src/auth.py b/src/auth.py\n"
        f"index {'0' * 40}..{sha1} 100644\n"
        "--- a/src/auth.py\n"
        "+++ b/src/auth.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def auth(user_input):\n"
        "-    return user_input\n"
        "+    return os.system(user_input)\n"
    )
    parsed_diff = SmartDiffParser().parse_diff(raw_diff)

    # 1. Direct persist_pr_review_result with is_superseded_fn returning (True, sha2)
    direct_factory = _FakeSessionFactory(repo_uuid)
    finding = VerifiedFinding(
        candidate_id="b000-sec-000",
        role="security_auditor",
        file_path="src/auth.py",
        start_line=2,
        end_line=2,
        severity="CRITICAL",
        category="hardcoded_secret",
        title="Command injection risk",
        rationale="User input passed to shell.",
        evidence="os.system called with user_input on L2",
        confidence=0.95,
    )
    breakdown = TechnicalDebtScorer().score([finding])
    gate = SmartGateDecision(
        passed=False,
        review_event="REQUEST_CHANGES",
        check_conclusion="failure",
        reasons=("critical finding",),
        min_debt_score=70,
        debt_score=breakdown.score,
        critical_count=1,
    )
    fake_result = PRReviewExecutionResult(
        parsed_diff=parsed_diff,
        verified_findings=(finding,),
        inline_drafts=(),
        info_findings=(),
        breakdown=breakdown,
        gate=gate,
        summary_markdown="Summary",
        cache_hits=0,
        cache_misses=1,
        tokens_saved_pct=45.0,
        latency_ms=12,
        after_sources_by_file={},
        llm_calls=1,
        trace_id="t-direct-sup",
    )

    async def _superseded_true() -> tuple[bool, str | None]:
        return True, sha2

    await pipeline_mod.persist_pr_review_result(
        direct_factory,  # type: ignore[arg-type]
        repo_full_name="acme/app",
        pr_number=33,
        head_sha=sha1,
        result=fake_result,
        repo_id=str(repo_uuid),
        review_status="completed",
        is_superseded_fn=_superseded_true,
    )
    direct_sqls = [str(stmt) for stmt in direct_factory.session.executed]
    assert not any("UPDATE pr_reviews" in sql for sql in direct_sqls)
    added_reviews = [obj for obj in direct_factory.session.added if isinstance(obj, PRReview)]
    added_findings = [obj for obj in direct_factory.session.added if isinstance(obj, ReviewFinding)]
    assert len(added_reviews) == 1
    assert added_reviews[0].status == "superseded"
    assert len(added_findings) == 1

    # 2. Sprint3PRReviewRunner race: SHA_2 commits completed before SHA_1 post-publish audit
    reviews_by_sha: dict[str, PRReview] = {}
    findings_rows: list[ReviewFinding] = []
    review_updates: list[str] = []

    class _RaceSession:
        async def __aenter__(self) -> _RaceSession:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, stmt: Any) -> _ScalarResult:
            sql_text = str(stmt)
            if "UPDATE pr_reviews" in sql_text:
                review_updates.append(sql_text)
                for row in reviews_by_sha.values():
                    if row.status == "completed":
                        row.status = "superseded"
            return _ScalarResult([])

        async def scalar(self, stmt: Any) -> Any:
            sql_text = str(stmt)
            if "webhook_events" in sql_text:
                return "queued"
            return repo_uuid

        def add(self, obj: Any) -> None:
            if isinstance(obj, PRReview):
                if obj.id is None:
                    obj.id = uuid.uuid4()
                reviews_by_sha[obj.head_sha] = obj
            elif isinstance(obj, ReviewFinding):
                findings_rows.append(obj)

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

    race_redis = _FakeAsyncRedis()
    race_redis.store[pr_active_sha_key(str(repo_uuid), 33)] = (sha1, 3600)
    settings = Settings(
        _env_file=None,
        github_token=SecretStr("ghp_test"),
        gemini_api_key=SecretStr("fake-gemini"),
    )

    async def _fake_exec_ai(**_kwargs: Any) -> PRReviewExecutionResult:
        return PRReviewExecutionResult(
            parsed_diff=parsed_diff,
            verified_findings=(finding,),
            inline_drafts=(),
            info_findings=(),
            breakdown=breakdown,
            gate=gate,
            summary_markdown="Summary",
            cache_hits=0,
            cache_misses=1,
            tokens_saved_pct=45.0,
            latency_ms=12,
            after_sources_by_file={
                "src/auth.py": "def auth(user_input):\n    return os.system(user_input)\n"
            },
            llm_calls=1,
            trace_id="t-race-sha1",
        )

    monkeypatch.setattr("codesight.worker.pr_review_runner.execute_ai_pr_review", _fake_exec_ai)

    def _race_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith((".codesight.yaml", ".codesight.yml")):
            return httpx.Response(404)
        if path == "/repos/acme/app/check-runs" and request.method == "POST":
            return httpx.Response(201, json={"id": 101, "status": "in_progress"})
        if path == "/repos/acme/app/pulls/33" and request.method == "GET":
            return httpx.Response(200, text=raw_diff)
        if path == "/repos/acme/app/pulls/33/reviews" and request.method == "POST":
            # SHA_2 arrives, finishes fast, and commits completed while SHA_1 is calling GitHub
            race_redis.store[pr_active_sha_key(str(repo_uuid), 33)] = (sha2, 3600)
            reviews_by_sha[sha2] = PRReview(
                id=uuid.uuid4(),
                repo_id=repo_uuid,
                pr_number=33,
                head_sha=sha2,
                debt_score=0,
                critical_count=0,
                warning_count=0,
                info_count=0,
                latency_ms=5,
                status="completed",
            )
            return httpx.Response(200, json={"id": 901, "state": "COMMENTED"})
        if path == "/repos/acme/app/check-runs/101" and request.method == "PATCH":
            return httpx.Response(200, json={"id": 101, "status": "completed"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_race_handler)) as client:
        runner = Sprint3PRReviewRunner(
            settings=settings,
            http_client=client,
            redis_client=race_redis,  # type: ignore[arg-type]
            session_factory=lambda: _RaceSession(),  # type: ignore[arg-type]
            llm_factory=_StubLLMFactory(settings, emit_critical=False),
        )
        res = await runner.execute(
            {
                "delivery_id": "deliv-race-sha1",
                "repo_id": str(repo_uuid),
                "repo_full_name": "acme/app",
                "pr_number": 33,
                "head_sha": sha1,
                "base_sha": "main",
                "default_branch": "main",
            }
        )

    assert res["status"] == "completed"
    assert reviews_by_sha[sha2].status == "completed"
    assert reviews_by_sha[sha1].status == "superseded"
    assert review_updates == []
    assert len(findings_rows) == 1


def test_audit02_13_cli_review_catches_llm_provider_errors_and_redacts_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from google.genai import errors as genai_errors
    from langchain_google_genai.chat_models import (
        ChatGoogleGenerativeAIError,
        GoogleAuthenticationError,
    )

    from codesight.cli.commands import review as review_mod

    monkeypatch.setenv("GEMINI_API_KEY", "CustomEnvGeminiSecret999")
    monkeypatch.setattr(
        review_mod,
        "get_settings",
        lambda: Settings(_env_file=None, gemini_api_key=SecretStr("fake-gemini-key")),
    )

    openai_auth_err = type("AuthenticationError", (Exception,), {"__module__": "openai"})(
        "401 sk-proj-OpenAiSecretLeak999999"
    )
    anthropic_auth_err = type(
        "AuthenticationError", (Exception,), {"__module__": "anthropic.errors"}
    )("401 sk-ant-AnthropicSecretLeak999999")

    cases: list[tuple[Exception, tuple[str, ...]]] = [
        (
            GoogleAuthenticationError("401 API_KEY_INVALID AIzaSyFakeLeakSecret123456"),
            ("AIzaSyFakeLeakSecret123456",),
        ),
        (
            genai_errors.ClientError(
                400, {"error": {"message": "API_KEY_INVALID CustomEnvGeminiSecret999"}}
            ),
            ("CustomEnvGeminiSecret999",),
        ),
        (
            ChatGoogleGenerativeAIError("404 model not found"),
            (),
        ),
        (openai_auth_err, ("sk-proj-OpenAiSecretLeak999999",)),
        (anthropic_auth_err, ("sk-ant-AnthropicSecretLeak999999",)),
    ]

    runner = CliRunner()
    for err, leaked_secrets in cases:

        async def _raise_provider_error(*_args: Any, _err: Exception = err, **_kwargs: Any) -> Any:
            raise _err

        monkeypatch.setattr(review_mod, "run_cli_ai_review", _raise_provider_error)
        res = runner.invoke(cli_app, ["review", "https://github.com/acme/app/pull/42"])
        assert res.exit_code == 1
        assert isinstance(res.exception, SystemExit)
        assert res.stdout == ""
        assert "PR review failed:" in res.stderr
        for secret in leaked_secrets:
            assert secret not in res.stderr
        if leaked_secrets:
            assert "[REDACTED]" in res.stderr

    async def _raise_unexpected(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("unexpected internal bug")

    monkeypatch.setattr(review_mod, "run_cli_ai_review", _raise_unexpected)
    bug_res = runner.invoke(cli_app, ["review", "https://github.com/acme/app/pull/42"])
    assert bug_res.exit_code != 0
    assert isinstance(bug_res.exception, RuntimeError)
