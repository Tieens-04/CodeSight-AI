"""RPM-throttled DeepEval judge (GEval + Faithfulness) with lazy deepeval imports (CA-24)."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Final

from codesight.agents.schemas import VerifiedFinding
from evals.loader import GroundTruthDefect

DEFAULT_JUDGE_MODEL: Final[str] = "gemini-3.1-flash-lite"
_GEVAL_THRESHOLD: Final[float] = 0.70
_FAITHFULNESS_THRESHOLD: Final[float] = 0.70

type ClockFn = Callable[[], float]
type SleepFn = Callable[[float], Awaitable[None]]


class AsyncRPMThrottle:
    """Coroutine-safe token spacing enforcing `rpm` requests per minute."""

    def __init__(
        self,
        rpm: float = 10.0,
        *,
        clock: ClockFn = time.monotonic,
        sleep: SleepFn = asyncio.sleep,
    ) -> None:
        if isinstance(rpm, bool) or rpm <= 0.0:
            raise ValueError("rpm must be a positive number.")
        self._rpm = float(rpm)
        self._min_interval = 60.0 / self._rpm
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._next_allowed: float | None = None

    @property
    def min_interval_seconds(self) -> float:
        """Return minimum spacing in seconds between consecutive acquisitions."""
        return self._min_interval

    async def acquire(self, slots: int = 1) -> float:
        """Wait until `slots` request slots are available; return slept seconds."""
        if slots < 1:
            return 0.0
        slept = 0.0
        async with self._lock:
            now = self._clock()
            if self._next_allowed is not None and self._next_allowed > now:
                wait = self._next_allowed - now
                await self._sleep(wait)
                slept = wait
                now = self._clock()
            self._next_allowed = now + (self._min_interval * slots)
        return slept


def _clamp_score(raw: Any) -> float:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if val != val:  # NaN guard
            return 0.0
        return max(0.0, min(1.0, val))
    return 0.0


def _format_finding_output(finding: VerifiedFinding) -> str:
    return (
        f"[{finding.severity}] {finding.file_path}:L{finding.start_line}-L{finding.end_line} "
        f"({finding.category}) {finding.title}\n"
        f"Evidence: {finding.evidence}\n"
        f"Rationale: {finding.rationale}"
    )


def _format_gt_defect(gt: GroundTruthDefect) -> str:
    s_line, e_line = gt.expected_line_range
    return (
        f"[{gt.severity}] {gt.file_path}:L{s_line}-L{e_line} "
        f"({gt.category}/{gt.subcategory}) {gt.description}"
    )


def _is_transient_judge_error(exc: BaseException) -> bool:
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(
        token in msg
        for token in ("503", "429", "unavailable", "resource_exhausted", "rate limit", "timeout")
    )


class DeepEvalJudge:
    """Lazy-imported DeepEval GEval + Faithfulness evaluator backed by GeminiModel."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model_name: str = DEFAULT_JUDGE_MODEL,
        throttle: AsyncRPMThrottle | None = None,
        sleep: SleepFn = asyncio.sleep,
    ) -> None:
        os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")
        from deepeval.metrics import FaithfulnessMetric, GEval
        from deepeval.models import GeminiModel
        from deepeval.test_case import LLMTestCase, SingleTurnParams

        self._LLMTestCase = LLMTestCase
        self._SingleTurnParams = SingleTurnParams
        self._GEval = GEval
        self._FaithfulnessMetric = FaithfulnessMetric
        self._model = GeminiModel(
            model=model_name,
            api_key=api_key,
            temperature=0.0,
        )
        self._throttle = throttle if throttle is not None else AsyncRPMThrottle(rpm=10.0)
        self._sleep = sleep

    async def _measure_with_retry(self, metric: Any, test_case: Any) -> float:
        delays = (2.0, 5.0)
        attempt = 0
        while True:
            try:
                await asyncio.to_thread(metric.measure, test_case)
                return _clamp_score(metric.score)
            except Exception as exc:
                if attempt >= len(delays) or not _is_transient_judge_error(exc):
                    raise
                await self._sleep(delays[attempt])
                attempt += 1

    async def score_defect_alignment(
        self,
        finding: VerifiedFinding,
        gt_defect: GroundTruthDefect,
    ) -> float:
        """Score semantic alignment (0.0..1.0) between a finding and ground-truth defect."""
        # GEval issues an evaluation-steps call plus a scoring call.
        await self._throttle.acquire(slots=2)
        test_case = self._LLMTestCase(
            input=(
                f"Evaluate whether the predicted code review finding identifies the same "
                f"underlying software defect in {gt_defect.file_path}."
            ),
            actual_output=_format_finding_output(finding),
            expected_output=_format_gt_defect(gt_defect),
        )
        metric = self._GEval(
            name="DefectAlignment",
            criteria=(
                "Score how accurately actual_output identifies the same root-cause defect "
                "described in expected_output. Reward exact root-cause and impact match; "
                "penalize unrelated issues even if in the same file."
            ),
            evaluation_params=[
                self._SingleTurnParams.ACTUAL_OUTPUT,
                self._SingleTurnParams.EXPECTED_OUTPUT,
            ],
            model=self._model,
            threshold=_GEVAL_THRESHOLD,
            async_mode=False,
            verbose_mode=False,
        )
        return await self._measure_with_retry(metric, test_case)

    async def score_faithfulness(
        self,
        finding: VerifiedFinding,
        retrieval_context: Sequence[str],
    ) -> float:
        """Score Faithfulness (0.0..1.0) of finding rationale/evidence against AST/diff context."""
        ctx = [c for c in retrieval_context if c.strip()]
        if not ctx:
            return 0.0
        # FaithfulnessMetric runs multiple internal extraction/verdict calls.
        await self._throttle.acquire(slots=2)
        test_case = self._LLMTestCase(
            input=f"Review {finding.file_path}:L{finding.start_line}-L{finding.end_line}",
            actual_output=_format_finding_output(finding),
            retrieval_context=ctx,
        )
        metric = self._FaithfulnessMetric(
            threshold=_FAITHFULNESS_THRESHOLD,
            model=self._model,
            include_reason=False,
            async_mode=False,
            verbose_mode=False,
        )
        return await self._measure_with_retry(metric, test_case)
