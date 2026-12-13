"""Unit tests for Settings.critic_min_confidence plumbing, cassettes, throttle, & runner (CA-24)."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import types
from pathlib import Path
from typing import Any, cast

import pytest
from evals.cassette import CassetteMissError, CassetteRecorderInvoker, CassetteReplayInvoker
from evals.judge import AsyncRPMThrottle, DeepEvalJudge, _clamp_score
from evals.loader import GroundTruthDefect, LoadedGoldenPR, synthesize_unified_diff
from evals.run_benchmark import _default_factory_builder, render_benchmark_markdown, run_benchmark
from langchain_core.messages import BaseMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, ValidationError

from codesight.agents.graph import ReviewGraphConfig, run_pr_review_graph
from codesight.agents.llm_factory import LLMFactory, StructuredInvocationResult
from codesight.agents.nodes.context_builder import PRReviewContext
from codesight.agents.nodes.critic_agent import MIN_CRITIC_CONFIDENCE, reconcile_critic_findings
from codesight.agents.schemas import (
    LLMAuditorDraftOutput,
    LLMCodeSuggestionDraft,
    LLMCriticDraftOutput,
    LLMCriticVerdictDraft,
    LLMFindingDraft,
    LLMRole,
    VerifiedFinding,
)
from codesight.api.routes.radar import _BENCHMARK_CACHE, load_benchmark_overlay
from codesight.ast_engine.models import PRFileContext
from codesight.ast_engine.registry import ASTParserRegistry
from codesight.config_reader.repo_config import RepoConfig
from codesight.core.config import Settings
from codesight.core.errors import RetryableTaskError
from codesight.diff.file_filter import normalize_diff_path
from codesight.diff.smart_diff_parser import SmartDiffParser


def _fake_invoker(
    *,
    confidence: float = 0.80,
    file_path: str = "src/service.py",
    target_line: int = 2,
    replacement_code: str = "    return 2",
) -> Any:
    async def _invoke(
        role: LLMRole,
        model_name: str,
        schema: type[BaseModel],
        messages: list[BaseMessage],
        config: RunnableConfig | None,
    ) -> StructuredInvocationResult[BaseModel]:
        del config
        if role == "security_auditor":
            parsed: BaseModel = LLMAuditorDraftOutput(
                findings=[
                    LLMFindingDraft(
                        file_path=file_path,
                        start_line=target_line,
                        end_line=target_line,
                        severity="CRITICAL",
                        category="sql_injection",
                        title="Unsafe SQL interpolation",
                        evidence="SELECT * FROM orders",
                        confidence=confidence,
                        suggestion=LLMCodeSuggestionDraft(
                            start_line=target_line,
                            end_line=target_line,
                            replacement_code=replacement_code,
                            explanation="Use safe expression.",
                        ),
                    )
                ]
            )
            in_tok = 120
        elif role == "logic_performance_auditor":
            parsed = LLMAuditorDraftOutput(findings=[])
            in_tok = 100
        else:
            prompt_text = str(messages[-1].content) if messages else ""
            cand_ids = re.findall(r'"candidate_id"\s*:\s*"([^"]+)"', prompt_text) or ["sec-0-001"]
            parsed = LLMCriticDraftOutput(
                verdicts=[
                    LLMCriticVerdictDraft(
                        candidate_id=cid,
                        decision="APPROVE",
                        rationale="Matches diff evidence.",
                        confidence=confidence,
                    )
                    for cid in cand_ids
                ]
            )
            in_tok = 80
        return StructuredInvocationResult(
            parsed=parsed,
            model_name=model_name,
            input_tokens=in_tok,
            output_tokens=40,
            total_tokens=in_tok + 40,
            estimated_cost_usd=0.0001,
            latency_ms=25.0,
            attempts=1,
        )

    return _invoke


def _resolve_contexts_for_test(
    ast_registry: ASTParserRegistry,
    parsed_diff: Any,
    head_files: dict[str, str],
    base_files: dict[str, str],
) -> tuple[PRFileContext, ...]:
    contexts: list[PRFileContext] = []
    for pf in parsed_diff.files:
        norm_fp = normalize_diff_path(pf.file_path).rstrip("/") or pf.file_path
        contexts.append(
            ast_registry.resolve_pr_file(
                pf,
                after_source=head_files.get(norm_fp),
                before_source=base_files.get(norm_fp),
            )
        )
    return tuple(contexts)


def test_settings_critic_min_confidence_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CRITIC_MIN_CONFIDENCE", raising=False)
    default_cfg = Settings(_env_file=None)
    assert default_cfg.critic_min_confidence == pytest.approx(0.90)

    floor_cfg = Settings(_env_file=None, critic_min_confidence=0.75)
    assert floor_cfg.critic_min_confidence == pytest.approx(0.75)

    for bad in (0.74, 1.01, float("nan")):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, critic_min_confidence=bad)


async def test_graph_plumbs_critic_min_confidence_and_factory_fallback() -> None:
    base_src = "def run() -> int:\n    return 1\n"
    head_valid_src = "def run(q: str) -> str:\n    return 'SELECT * FROM orders'\n"
    raw_diff = synthesize_unified_diff(
        {"src/service.py": base_src}, {"src/service.py": head_valid_src}
    )
    parsed_diff = SmartDiffParser().parse_diff(raw_diff)
    ast_contexts = _resolve_contexts_for_test(
        ASTParserRegistry(),
        parsed_diff,
        {"src/service.py": head_valid_src},
        {"src/service.py": base_src},
    )
    review_ctx = PRReviewContext(
        file_contexts=ast_contexts,
        repo_config=RepoConfig(),
        after_sources_by_file={"src/service.py": head_valid_src},
    )

    low_settings = Settings(_env_file=None, gemini_api_key="test-key", critic_min_confidence=0.75)
    low_factory = LLMFactory(
        settings=low_settings,
        structured_invoker=_fake_invoker(confidence=0.80, replacement_code="    return 'ok'"),
    )
    # settings=None falls back directly to llm_factory.settings.critic_min_confidence (0.75).
    state_kept = await run_pr_review_graph(
        parsed_diff=parsed_diff,
        llm_factory=low_factory,
        review_context=review_ctx,
        settings=None,
    )
    assert len(state_kept.verified_findings) == 1

    high_settings = Settings(_env_file=None, gemini_api_key="test-key", critic_min_confidence=0.90)
    state_dropped = await run_pr_review_graph(
        parsed_diff=parsed_diff,
        llm_factory=low_factory,
        review_context=review_ctx,
        settings=high_settings,
    )
    assert state_dropped.verified_findings == []


async def test_cassette_record_replay_roundtrip_masks_secrets_and_errors(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, gemini_api_key="test-key")

    async def _secret_invoker(
        role: LLMRole,
        model_name: str,
        schema: type[Any],
        messages: list[BaseMessage],
        config: RunnableConfig | None,
    ) -> StructuredInvocationResult[Any]:
        del role, schema, messages, config
        parsed = LLMAuditorDraftOutput(
            findings=[
                LLMFindingDraft(
                    file_path="src/service.py",
                    start_line=2,
                    end_line=2,
                    severity="CRITICAL",
                    category="hardcoded_secret",
                    title="Hardcoded secret",
                    evidence='api_secret = "super_secret_token_987654"',
                    confidence=0.95,
                )
            ]
        )
        return StructuredInvocationResult(
            parsed=parsed,
            model_name=model_name,
            input_tokens=120,
            output_tokens=40,
            total_tokens=160,
            estimated_cost_usd=0.0001,
            latency_ms=25.0,
            attempts=1,
        )

    live_factory = LLMFactory(settings=settings, structured_invoker=_secret_invoker)
    cassette_path = tmp_path / "py_01.json"
    throttle_calls = 0

    async def _noop_sleep(_: float) -> None:
        return None

    class _CountingThrottle(AsyncRPMThrottle):
        async def acquire(self, slots: int = 1) -> float:
            nonlocal throttle_calls
            throttle_calls += slots
            return await super().acquire(slots=slots)

    recorder = CassetteRecorderInvoker(
        pr_id="py_01",
        cassette_path=cassette_path,
        live_factory=live_factory,
        throttle=_CountingThrottle(rpm=60.0, sleep=_noop_sleep),
    )
    msgs: list[BaseMessage] = [HumanMessage(content="audit this diff")]
    cfg: RunnableConfig = {"metadata": {"batch_index": 0}}

    recorded = await recorder(
        "security_auditor", "gemini-2.5-flash", LLMAuditorDraftOutput, msgs, cfg
    )
    assert cassette_path.is_file()
    assert throttle_calls == 1
    assert len(recorded.parsed.findings) == 1
    disk_text = cassette_path.read_text(encoding="utf-8")
    assert "super_secret_token_987654" not in disk_text
    assert "***REDACTED***" in disk_text

    replay = CassetteReplayInvoker(pr_id="py_01", cassette_path=cassette_path)
    replayed = await replay(
        "security_auditor", "gemini-2.5-flash", LLMAuditorDraftOutput, msgs, cfg
    )
    assert recorded.parsed.findings[0].evidence == 'api_secret = "***REDACTED***"'
    assert replayed.parsed.findings[0].evidence == 'api_secret = "***REDACTED***"'
    assert recorded.parsed == replayed.parsed
    assert replayed.input_tokens == recorded.input_tokens

    with pytest.raises(CassetteMissError, match="--mode live"):
        await replay(
            "security_auditor",
            "gemini-2.5-flash",
            LLMAuditorDraftOutput,
            [HumanMessage(content="modified prompt")],
            cfg,
        )

    with pytest.raises(CassetteMissError, match="Missing cassette"):
        CassetteReplayInvoker(pr_id="py_99", cassette_path=tmp_path / "missing.json")

    bad_path = tmp_path / "bad.json"
    bad_path.write_text(json.dumps({"entries": []}), encoding="utf-8")
    with pytest.raises(CassetteMissError, match="Malformed cassette"):
        CassetteReplayInvoker(pr_id="bad", cassette_path=bad_path)

    # Corrupted parsed payload inside an otherwise valid key raises ValidationError.
    raw_cassette = json.loads(cassette_path.read_text(encoding="utf-8"))
    only_key = next(iter(raw_cassette["entries"]))
    raw_cassette["entries"][only_key]["parsed"] = {"findings": "not_a_list"}
    corrupt_path = tmp_path / "corrupt.json"
    corrupt_path.write_text(json.dumps(raw_cassette), encoding="utf-8")
    corrupt_replay = CassetteReplayInvoker(pr_id="corrupt", cassette_path=corrupt_path)
    with pytest.raises(ValidationError):
        await corrupt_replay(
            "security_auditor", "gemini-2.5-flash", LLMAuditorDraftOutput, msgs, cfg
        )


async def test_multi_batch_live_factory_no_deadlock_and_no_stacked_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression R1-03: outer factory must not deadlock inner Semaphore(3) or stack retries."""
    base_files = {
        "src/a.py": "def fn_a(x: int) -> int:\n    return x\n",
        "src/b.py": "def fn_b(y: int) -> int:\n    return y\n",
    }
    head_files = {
        "src/a.py": "def fn_a(x: int) -> int:\n    return x + 1\n",
        "src/b.py": "def fn_b(y: int) -> int:\n    return y + 1\n",
    }
    raw_diff = synthesize_unified_diff(base_files, head_files)
    parsed_diff = SmartDiffParser().parse_diff(raw_diff)
    ast_contexts = _resolve_contexts_for_test(
        ASTParserRegistry(), parsed_diff, head_files, base_files
    )
    review_ctx = PRReviewContext(
        file_contexts=ast_contexts,
        repo_config=RepoConfig(),
        after_sources_by_file=head_files,
    )

    inner_calls = 0

    async def _slow_inner_invoker(
        role: LLMRole,
        model_name: str,
        schema: type[BaseModel],
        messages: list[BaseMessage],
        config: RunnableConfig | None,
    ) -> StructuredInvocationResult[BaseModel]:
        nonlocal inner_calls
        del messages, config
        inner_calls += 1
        await asyncio.sleep(0.02)
        parsed: BaseModel = (
            LLMCriticDraftOutput(verdicts=[])
            if schema is LLMCriticDraftOutput
            else LLMAuditorDraftOutput(findings=[])
        )
        return StructuredInvocationResult(
            parsed=parsed,
            model_name=model_name,
            input_tokens=50,
            output_tokens=10,
            total_tokens=60,
            estimated_cost_usd=0.0,
            latency_ms=20.0,
            attempts=1,
        )

    settings = Settings(_env_file=None, gemini_api_key="test-key", llm_max_concurrency=3)
    # Build via _default_factory_builder and inject our slow inner invoker onto live_inner.
    outer = _default_factory_builder(
        LoadedGoldenPR(
            pr_id="py_multi",
            language="python",
            title="Multi",
            description="Multi batch",
            is_clean=True,
            raw_diff=raw_diff,
            base_files=base_files,
            head_files=head_files,
            modified_paths=("src/a.py", "src/b.py"),
            naive_imported_paths=(),
            baseline_tokens=100,
            ground_truth=(),
        ),
        "live",
        settings,
        tmp_path,
    )
    recorder = outer._structured_invoker
    assert isinstance(recorder, CassetteRecorderInvoker)
    monkeypatch.setattr(recorder._live_factory, "_structured_invoker", _slow_inner_invoker)

    # Small batch token limit forces >= 2 parallel Send() branches (4 concurrent auditor tasks > 3).
    state = await asyncio.wait_for(
        run_pr_review_graph(
            parsed_diff=parsed_diff,
            llm_factory=outer,
            review_context=review_ctx,
            graph_config=ReviewGraphConfig(batch_diff_token_limit=20),
            settings=settings,
        ),
        timeout=5.0,
    )
    assert len(state.batches) >= 2
    assert state.batching_mode == "map_reduce"
    assert inner_calls >= 4

    # Verify outer factory does NOT multiply inner RetryableTaskError (max_retries=0 on outer).
    failing_calls = 0

    async def _always_retryable_inner(*args: Any, **kwargs: Any) -> Any:
        nonlocal failing_calls
        del args, kwargs
        failing_calls += 1
        raise RetryableTaskError("429 RESOURCE_EXHAUSTED")

    monkeypatch.setattr(recorder._live_factory, "_structured_invoker", _always_retryable_inner)
    monkeypatch.setattr(recorder._live_factory, "_max_retries", 0)
    with pytest.raises(RetryableTaskError):
        await outer.invoke_structured(
            role="security_auditor",
            schema=LLMAuditorDraftOutput,
            messages=[HumanMessage(content="x")],
        )
    assert failing_calls == 1


async def test_async_rpm_throttle_pacing() -> None:
    now = [100.0]
    sleeps: list[float] = []

    def _clock() -> float:
        return now[0]

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    throttle = AsyncRPMThrottle(rpm=12.0, clock=_clock, sleep=_sleep)
    assert throttle.min_interval_seconds == pytest.approx(5.0)
    assert await throttle.acquire() == 0.0
    slept = await throttle.acquire()
    assert slept == pytest.approx(5.0)
    assert sleeps == [pytest.approx(5.0)]

    with pytest.raises(ValueError):
        AsyncRPMThrottle(rpm=0.0)


def test_deepeval_judge_retries_clamps_and_slot_accounting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _clamp_score(1.5) == 1.0
    assert _clamp_score(-0.2) == 0.0
    assert _clamp_score(float("nan")) == 0.0
    assert _clamp_score(True) == 0.0

    class _FakeGeminiModel:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class _FakeLLMTestCase:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class _FakeMetric:
        attempts = 0
        mode = "succeed_on_retry"

        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.score: Any = 0.0

        def measure(self, _test_case: Any) -> None:
            _FakeMetric.attempts += 1
            if _FakeMetric.mode == "succeed_on_retry" and _FakeMetric.attempts == 1:
                raise RuntimeError("503 Service Unavailable")
            if _FakeMetric.mode == "non_transient":
                raise ValueError("invalid rubric payload")
            self.score = 0.88

    fake_deepeval = types.ModuleType("deepeval")
    fake_metrics = types.ModuleType("deepeval.metrics")
    fake_models = types.ModuleType("deepeval.models")
    fake_tc = types.ModuleType("deepeval.test_case")
    fake_metrics.GEval = _FakeMetric  # type: ignore[attr-defined]
    fake_metrics.FaithfulnessMetric = _FakeMetric  # type: ignore[attr-defined]
    fake_models.GeminiModel = _FakeGeminiModel  # type: ignore[attr-defined]
    fake_tc.LLMTestCase = _FakeLLMTestCase  # type: ignore[attr-defined]
    fake_tc.SingleTurnParams = types.SimpleNamespace(  # type: ignore[attr-defined]
        ACTUAL_OUTPUT="actual_output", EXPECTED_OUTPUT="expected_output"
    )
    monkeypatch.setitem(sys.modules, "deepeval", fake_deepeval)
    monkeypatch.setitem(sys.modules, "deepeval.metrics", fake_metrics)
    monkeypatch.setitem(sys.modules, "deepeval.models", fake_models)
    monkeypatch.setitem(sys.modules, "deepeval.test_case", fake_tc)

    acquired_slots: list[int] = []

    async def _noop_sleep(_: float) -> None:
        return None

    class _SlotSpyThrottle(AsyncRPMThrottle):
        async def acquire(self, slots: int = 1) -> float:
            acquired_slots.append(slots)
            return 0.0

    judge = DeepEvalJudge(
        api_key="test-key",
        throttle=_SlotSpyThrottle(rpm=60.0, sleep=_noop_sleep),
        sleep=_noop_sleep,
    )
    finding = VerifiedFinding(
        candidate_id="c1",
        role="security_auditor",
        batch_index=0,
        file_path="src/app.py",
        start_line=2,
        end_line=2,
        severity="CRITICAL",
        category="sql_injection",
        title="SQLi",
        evidence="SELECT *",
        confidence=0.95,
        rationale="Unsafe SQL.",
    )
    gt = GroundTruthDefect(
        defect_id="d1",
        file_path="src/app.py",
        expected_line_range=(2, 2),
        severity="CRITICAL",
        category="security",
        subcategory="sql_injection",
        description="SQLi",
    )

    score = asyncio.run(judge.score_defect_alignment(finding, gt))
    assert score == pytest.approx(0.88)
    assert _FakeMetric.attempts == 2
    assert acquired_slots == [2]

    # Empty retrieval_context short-circuits without API or throttle slots.
    assert asyncio.run(judge.score_faithfulness(finding, ["   ", ""])) == 0.0
    assert acquired_slots == [2]

    _FakeMetric.mode = "non_transient"
    with pytest.raises(ValueError, match="invalid rubric"):
        asyncio.run(judge.score_faithfulness(finding, ["context snippet"]))


def _write_mini_dataset(root: Path) -> None:
    py_pad = "# padding comment line for realistic baseline tokens\n" * 120
    ts_pad = "// padding comment line for realistic baseline tokens\n" * 120
    py_base = "def query(uid: str) -> str:\n    return uid\n" + py_pad
    py_head = (
        "def query(uid: str) -> str:\n    return f'SELECT * FROM orders WHERE id={uid}'\n" + py_pad
    )
    ts_base = "export const ok = (x: number): number => x + 1;\n" + ts_pad
    ts_head = "export const ok = (x: number): number => x + 2;\n" + ts_pad

    (root / "python").mkdir(parents=True, exist_ok=True)
    (root / "typescript").mkdir(parents=True, exist_ok=True)
    (root / "python" / "py_01.json").write_text(
        json.dumps(
            {
                "pr_id": "py_01",
                "language": "python",
                "title": "SQL helper",
                "description": "Adds query helper.",
                "base_files": {".codesight.yaml": "min_debt_score: 60\n", "src/app.py": py_base},
                "head_files": {".codesight.yaml": "min_debt_score: 60\n", "src/app.py": py_head},
            }
        ),
        encoding="utf-8",
    )
    (root / "typescript" / "ts_11.json").write_text(
        json.dumps(
            {
                "pr_id": "ts_11",
                "language": "typescript",
                "title": "Clean bump",
                "description": "Clean change.",
                "base_files": {".codesight.yaml": "min_debt_score: 60\n", "src/clean.ts": ts_base},
                "head_files": {".codesight.yaml": "min_debt_score: 60\n", "src/clean.ts": ts_head},
            }
        ),
        encoding="utf-8",
    )
    (root / "ground_truth.json").write_text(
        json.dumps(
            {
                "version": "1.0",
                "prs": [
                    {
                        "pr_id": "py_01",
                        "language": "python",
                        "fixture_path": "python/py_01.json",
                        "is_clean": False,
                        "defects": [
                            {
                                "defect_id": "py_01_d1",
                                "file_path": "src/app.py",
                                "expected_line_range": [2, 2],
                                "severity": "CRITICAL",
                                "category": "security",
                                "subcategory": "sql_injection",
                                "description": "SQL interpolation.",
                            }
                        ],
                    },
                    {
                        "pr_id": "ts_11",
                        "language": "typescript",
                        "fixture_path": "typescript/ts_11.json",
                        "is_clean": True,
                        "defects": [],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )


async def test_run_benchmark_end_to_end_thresholds_judge_resilience_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset_dir = tmp_path / "dataset"
    _write_mini_dataset(dataset_dir)
    cassettes_dir = tmp_path / "cassettes"
    output_json = tmp_path / "results" / "latest_benchmark.json"
    output_md = tmp_path / "docs" / "benchmark_results.md"

    class _FakeJudge:
        async def score_defect_alignment(self, finding: Any, gt_defect: Any) -> float:
            del finding, gt_defect
            return 0.92

        async def score_faithfulness(self, finding: Any, retrieval_context: Any) -> float:
            del finding, retrieval_context
            return 0.95

    def _builder(
        pr: LoadedGoldenPR,
        mode: str,
        settings: Settings,
        cass_dir: Path,
    ) -> LLMFactory:
        cass_path = cass_dir / f"{pr.pr_id}.json"
        if mode == "cassette":
            return LLMFactory(
                settings=settings,
                structured_invoker=CassetteReplayInvoker(pr_id=pr.pr_id, cassette_path=cass_path),
            )
        if pr.pr_id == "py_01":
            inner_invoker = _fake_invoker(
                confidence=0.88,
                file_path="src/app.py",
                target_line=2,
                replacement_code="    return 'safe'",
            )
        else:

            async def _empty_invoker(
                role: LLMRole,
                model_name: str,
                schema: type[BaseModel],
                messages: list[BaseMessage],
                config: RunnableConfig | None,
            ) -> StructuredInvocationResult[BaseModel]:
                del role, messages, config
                parsed: BaseModel = (
                    LLMCriticDraftOutput(verdicts=[])
                    if schema is LLMCriticDraftOutput
                    else LLMAuditorDraftOutput(findings=[])
                )
                return StructuredInvocationResult(
                    parsed=parsed,
                    model_name=model_name,
                    input_tokens=60,
                    output_tokens=20,
                    total_tokens=80,
                    estimated_cost_usd=0.0,
                    latency_ms=10.0,
                    attempts=1,
                )

            inner_invoker = _empty_invoker

        live_inner = LLMFactory(settings=settings, structured_invoker=inner_invoker)
        recorder = CassetteRecorderInvoker(
            pr_id=pr.pr_id, cassette_path=cass_path, live_factory=live_inner
        )
        return LLMFactory(settings=settings, structured_invoker=recorder)

    async def _noop_sleep(_: float) -> None:
        return None

    throttle = AsyncRPMThrottle(rpm=60.0, sleep=_noop_sleep)
    settings = Settings(_env_file=None, gemini_api_key="test-key", critic_min_confidence=0.75)

    live_report = await run_benchmark(
        mode="live",
        use_judge=True,
        dataset_dir=dataset_dir,
        cassettes_dir=cassettes_dir,
        output_path=output_json,
        markdown_output_path=output_md,
        settings=settings,
        factory_builder=_builder,
        judge=_FakeJudge(),
        throttle=throttle,
    )
    assert live_report["metrics"]["precision"] == pytest.approx(1.0)
    assert live_report["metrics"]["suggestion_syntax_pass_rate"] == pytest.approx(1.0)
    assert live_report["metrics"]["token_reduction"] > 0.40
    assert live_report["metrics"]["mean_faithfulness"] == pytest.approx(0.95)
    assert live_report["metrics"]["avg_e2e_latency_seconds"] is not None
    md_text = output_md.read_text(encoding="utf-8")
    assert "min_conf=0.75" in md_text
    assert "Avg Graph Latency (live, in-memory)" in md_text

    # Replay same cassette at two thresholds (0.75 keeps; 0.90 drops) and use_judge=False.
    sys.modules.pop("deepeval", None)
    cassette_low = await run_benchmark(
        mode="cassette",
        use_judge=False,
        min_confidence=0.75,
        dataset_dir=dataset_dir,
        cassettes_dir=cassettes_dir,
        output_path=output_json,
        markdown_output_path=output_md,
        settings=settings,
        factory_builder=_builder,
        judge=_FakeJudge(),
        throttle=throttle,
    )
    assert cassette_low["config"]["judge_enabled"] is False
    assert cassette_low["metrics"]["tp"] == 1
    assert cassette_low["metrics"]["avg_e2e_latency_seconds"] is None
    assert "deepeval" not in sys.modules

    cassette_high = await run_benchmark(
        mode="cassette",
        use_judge=False,
        min_confidence=0.90,
        dataset_dir=dataset_dir,
        cassettes_dir=cassettes_dir,
        output_path=output_json,
        markdown_output_path=output_md,
        settings=settings,
        factory_builder=_builder,
        throttle=throttle,
    )
    assert cassette_high["metrics"]["tp"] == 0
    assert cassette_high["metrics"]["fn"] == 1
    assert cassette_high["per_pr"][0]["fn_reasons"]["py_01_d1"] == "no_findings_emitted"

    # Judge exception per-finding does NOT lose the benchmark run.
    class _CrashingJudge:
        async def score_defect_alignment(self, finding: Any, gt_defect: Any) -> float:
            del finding, gt_defect
            raise RuntimeError("400 bad judge payload")

        async def score_faithfulness(self, finding: Any, retrieval_context: Any) -> float:
            del finding, retrieval_context
            raise RuntimeError("judge exploded")

    crash_report = await run_benchmark(
        mode="cassette",
        use_judge=True,
        min_confidence=0.75,
        dataset_dir=dataset_dir,
        cassettes_dir=cassettes_dir,
        output_path=output_json,
        markdown_output_path=output_md,
        settings=settings,
        factory_builder=_builder,
        judge=_CrashingJudge(),
        throttle=throttle,
    )
    assert crash_report["metrics"]["judge_errors"] == 2
    assert crash_report["per_pr"][0]["matches"][0]["mismatch_reason"] == "judge_error"

    # Live mode retries RetryableTaskError once at PR level; cassette re-raises immediately.
    monkeypatch.setattr("evals.run_benchmark.asyncio.sleep", _noop_sleep)
    attempts = {"n": 0}

    def _flaky_builder(
        pr: LoadedGoldenPR,
        mode: str,
        s: Settings,
        cass_dir: Path,
    ) -> LLMFactory:
        attempts["n"] += 1
        if mode == "live" and attempts["n"] == 1:

            async def _boom(*args: Any, **kwargs: Any) -> Any:
                del args, kwargs
                raise RetryableTaskError("transient PR error")

            return LLMFactory(settings=s, structured_invoker=_boom, max_retries=0)
        return _builder(pr, mode, s, cass_dir)

    retried = await run_benchmark(
        mode="live",
        use_judge=False,
        min_confidence=0.75,
        pr_ids=["py_01"],
        dataset_dir=dataset_dir,
        cassettes_dir=cassettes_dir,
        output_path=output_json,
        markdown_output_path=output_md,
        settings=settings,
        factory_builder=_flaky_builder,
        throttle=throttle,
    )
    assert retried["metrics"]["tp"] == 1
    assert attempts["n"] == 2

    def _cassette_boom(pr: LoadedGoldenPR, mode: str, s: Settings, cass_dir: Path) -> LLMFactory:
        del pr, mode, cass_dir

        async def _boom(*args: Any, **kwargs: Any) -> Any:
            del args, kwargs
            raise RetryableTaskError("cassette error")

        return LLMFactory(settings=s, structured_invoker=_boom, max_retries=0)

    with pytest.raises(RetryableTaskError):
        await run_benchmark(
            mode="cassette",
            use_judge=False,
            pr_ids=["py_01"],
            dataset_dir=dataset_dir,
            cassettes_dir=cassettes_dir,
            output_path=output_json,
            markdown_output_path=output_md,
            settings=settings,
            factory_builder=_cassette_boom,
            throttle=throttle,
        )


async def test_run_benchmark_preserves_manual_section4_on_markdown_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset_dir = tmp_path / "dataset"
    _write_mini_dataset(dataset_dir)
    cassettes_dir = tmp_path / "cassettes"
    output_json = tmp_path / "results" / "latest_benchmark.json"
    output_md = tmp_path / "docs" / "benchmark_results.md"
    output_md.parent.mkdir(parents=True, exist_ok=True)

    section4_block = "\n".join(
        [
            "## 4. Milestone 4 Full-Stack Live Demo E2E Verification (`CA-28`)",
            "",
            "| Stage | Measured Result | Evidence |",
            "| :--- | :--- | :--- |",
            "| **Full-Stack PR Review E2E** | `15.75s` | `84d59fde-baf3-4009-b52e-f7b9d0c9981d` |",
            "| **Post-Merge Acceptance** | `0.69s` | `9e0ca4dcbe20eb3b4faa94293f31fb08` |",
            "",
        ]
    )
    output_md.write_text(
        "# Old Heading\n\n## 1. Old\n\nstale\n\n" + section4_block,
        encoding="utf-8",
    )

    def _empty_builder(
        pr: LoadedGoldenPR,
        mode: str,
        s: Settings,
        cass_dir: Path,
    ) -> LLMFactory:
        del pr, mode, cass_dir

        async def _invoke[TModel: BaseModel](
            role: LLMRole,
            model_name: str,
            schema: type[TModel],
            messages: list[BaseMessage],
            config: RunnableConfig | None,
        ) -> StructuredInvocationResult[TModel]:
            del role, messages, config
            parsed: BaseModel = (
                LLMCriticDraftOutput(verdicts=[])
                if schema is LLMCriticDraftOutput
                else LLMAuditorDraftOutput(findings=[])
            )
            return StructuredInvocationResult(
                parsed=cast(TModel, parsed),
                model_name=model_name,
                input_tokens=10,
                output_tokens=5,
                total_tokens=15,
                estimated_cost_usd=0.0,
                latency_ms=5.0,
                attempts=1,
            )

        return LLMFactory(settings=s, structured_invoker=_invoke, max_retries=0)

    async def _noop_sleep(_: float) -> None:
        return None

    monkeypatch.setattr("evals.run_benchmark.asyncio.sleep", _noop_sleep)
    throttle = AsyncRPMThrottle(rpm=10_000)
    settings = Settings()

    for _ in range(2):
        await run_benchmark(
            mode="cassette",
            use_judge=False,
            pr_ids=["py_01", "ts_11"],
            dataset_dir=dataset_dir,
            cassettes_dir=cassettes_dir,
            output_path=output_json,
            markdown_output_path=output_md,
            settings=settings,
            factory_builder=_empty_builder,
            throttle=throttle,
        )

    final_md = output_md.read_text(encoding="utf-8")
    assert "## 1. KPI Release Gate Summary" in final_md
    assert "## 2. Per-PR Breakdown" in final_md
    assert "## 3. False Positive & False Negative Analysis" in final_md
    assert "stale" not in final_md
    assert final_md.count("## 4. Milestone 4 Full-Stack Live Demo E2E Verification (`CA-28`)") == 1
    assert final_md.endswith(section4_block)


def test_audit03_07_render_benchmark_markdown_requires_positive_total_suggestions() -> None:
    def _build_report(
        *, valid_suggestions: int, total_suggestions: int, pass_rate: float
    ) -> dict[str, Any]:
        return {
            "run_id": "2026-12-13T00:00:00Z",
            "mode": "cassette",
            "golden_pr_count": 24,
            "clean_pr_count": 4,
            "config": {
                "commit_sha": "abc1234",
                "auditor_model": "gemini-3.5-flash-lite",
                "critic_model": "gemini-4-hydrogen",
                "judge_model": None,
                "critic_min_confidence": 0.9,
            },
            "metrics": {
                "precision": 0.9,
                "recall": 0.85,
                "tp": 18,
                "fn": 3,
                "f1": 0.87,
                "fp": 2,
                "clean_pr_fp_rate": 0.0,
                "suggestion_syntax_pass_rate": pass_rate,
                "valid_suggestions": valid_suggestions,
                "total_suggestions": total_suggestions,
                "token_reduction": 0.5,
                "codesight_tokens_total": 1000,
                "baseline_tokens_total": 2000,
                "llm_input_tokens_total": 1500,
                "mean_faithfulness": None,
                "judge_errors": 0,
                "avg_e2e_latency_seconds": None,
                "p95_e2e_latency_seconds": None,
            },
            "per_pr": [],
        }

    def _syntax_line(md: str) -> str:
        for line in md.splitlines():
            if "**Suggestion Syntax Pass Rate**" in line:
                return line
        raise AssertionError("Missing Suggestion Syntax Pass Rate row")

    zero_line = _syntax_line(
        render_benchmark_markdown(
            _build_report(valid_suggestions=0, total_suggestions=0, pass_rate=1.0)
        )
    )
    assert "(0/0)" in zero_line
    assert zero_line.endswith("| FAIL |")

    pass_line = _syntax_line(
        render_benchmark_markdown(
            _build_report(valid_suggestions=3, total_suggestions=3, pass_rate=1.0)
        )
    )
    assert "(3/3)" in pass_line
    assert pass_line.endswith("| PASS |")

    partial_line = _syntax_line(
        render_benchmark_markdown(
            _build_report(valid_suggestions=2, total_suggestions=3, pass_rate=2 / 3)
        )
    )
    assert "(2/3)" in partial_line
    assert partial_line.endswith("| FAIL |")


def test_audit04_05_critic_confidence_schema_parity_with_settings() -> None:
    verdict_schema = LLMCriticVerdictDraft.model_json_schema()
    verdict_desc = verdict_schema["properties"]["confidence"]["description"]
    assert "< 0.75" not in verdict_desc
    assert ">=0.75" not in verdict_desc
    assert "critic_min_confidence" in verdict_desc

    draft_schema = LLMCriticDraftOutput.model_json_schema()
    nested_verdict_desc = draft_schema["$defs"]["LLMCriticVerdictDraft"]["properties"][
        "confidence"
    ]["description"]
    assert nested_verdict_desc == verdict_desc

    verified_field = VerifiedFinding.model_fields["confidence"]
    assert verified_field.description is not None
    assert "critic_min_confidence" in verified_field.description
    verified_ge = next(m.ge for m in verified_field.metadata if hasattr(m, "ge"))
    verified_le = next(m.le for m in verified_field.metadata if hasattr(m, "le"))
    assert verified_ge == pytest.approx(MIN_CRITIC_CONFIDENCE)
    assert verified_ge == pytest.approx(0.75)
    assert verified_le == pytest.approx(1.0)

    settings_field = Settings.model_fields["critic_min_confidence"]
    settings_ge = next(m.ge for m in settings_field.metadata if hasattr(m, "ge"))
    settings_le = next(m.le for m in settings_field.metadata if hasattr(m, "le"))
    assert settings_ge == pytest.approx(MIN_CRITIC_CONFIDENCE)
    assert settings_le == pytest.approx(1.0)
    assert Settings(_env_file=None).critic_min_confidence == pytest.approx(0.90)

    assert reconcile_critic_findings.__doc__ is not None
    assert ">= 0.75" not in reconcile_critic_findings.__doc__
    assert "min_confidence" in reconcile_critic_findings.__doc__


@pytest.mark.asyncio
async def test_audit04_04_05_full_24_cassette_replay_and_radar_overlay(tmp_path: Path) -> None:
    _BENCHMARK_CACHE.clear()
    out_json = tmp_path / "cassette_bench.json"
    out_md = tmp_path / "cassette_bench.md"
    report = await run_benchmark(
        mode="cassette",
        use_judge=False,
        output_path=out_json,
        markdown_output_path=out_md,
        settings=Settings(_env_file=None),
    )
    assert report["mode"] == "cassette"
    assert report["golden_pr_count"] >= 24
    assert report["metrics"]["avg_e2e_latency_seconds"] is None

    overlay = load_benchmark_overlay(out_json)
    assert overlay is not None
    assert overlay.mode == "cassette"
    assert overlay.golden_pr_count >= 24
    assert overlay.avg_e2e_latency_seconds is None
