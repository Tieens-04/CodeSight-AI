"""Multi-agent LangGraph review orchestration, schemas, and LLMFactory."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from codesight.agents.graph import (
        DEFAULT_BATCH_DIFF_TOKEN_LIMIT,
        DEFAULT_MAX_REQUEST_TOKENS,
        DEFAULT_OUTPUT_RESERVE_TOKENS,
        ReviewGraphConfig,
        build_pr_review_graph,
        run_pr_review_graph,
        split_parsed_diff_into_batches,
    )
    from codesight.agents.llm_factory import (
        DEFAULT_LLM_MAX_CONCURRENCY,
        LLMConfigurationError,
        LLMFactory,
        LLMStructuredOutputError,
        StructuredInvocationResult,
    )
    from codesight.agents.nodes.context_builder import PRReviewContext, build_batch_context
    from codesight.agents.nodes.critic_agent import (
        MIN_CRITIC_CONFIDENCE,
        CriticNodeResult,
        run_critic_agent,
    )
    from codesight.agents.nodes.perf_arch_auditor import run_perf_arch_auditor
    from codesight.agents.nodes.security_auditor import run_security_auditor
    from codesight.agents.prompts.critic_prompt import CRITIC_SYSTEM_PROMPT
    from codesight.agents.prompts.perf_arch_prompt import PERF_ARCH_AUDITOR_SYSTEM_PROMPT
    from codesight.agents.prompts.security_prompt import SECURITY_AUDITOR_SYSTEM_PROMPT
    from codesight.agents.schemas import (
        AuditorOutput,
        AuditorRole,
        BatchingMode,
        BatchReviewResult,
        BuiltBatchContext,
        CodeSuggestion,
        CriticDecision,
        CriticOutput,
        CriticVerdict,
        DiffBatch,
        FindingCandidate,
        FindingSeverity,
        LLMAuditorDraftOutput,
        LLMCallMetrics,
        LLMCodeSuggestionDraft,
        LLMCriticDraftOutput,
        LLMCriticVerdictDraft,
        LLMFindingDraft,
        LLMRole,
        PRReviewState,
        ReviewRunStatus,
        TelemetryStatus,
        UnreviewableDiffSegment,
        VerifiedFinding,
    )

_EXPORT_MAP: Final[dict[str, tuple[str, str]]] = {
    "CRITIC_SYSTEM_PROMPT": ("codesight.agents.prompts.critic_prompt", "CRITIC_SYSTEM_PROMPT"),
    "DEFAULT_BATCH_DIFF_TOKEN_LIMIT": (
        "codesight.agents.graph",
        "DEFAULT_BATCH_DIFF_TOKEN_LIMIT",
    ),
    "DEFAULT_LLM_MAX_CONCURRENCY": (
        "codesight.agents.llm_factory",
        "DEFAULT_LLM_MAX_CONCURRENCY",
    ),
    "DEFAULT_MAX_REQUEST_TOKENS": ("codesight.agents.graph", "DEFAULT_MAX_REQUEST_TOKENS"),
    "DEFAULT_OUTPUT_RESERVE_TOKENS": ("codesight.agents.graph", "DEFAULT_OUTPUT_RESERVE_TOKENS"),
    "MIN_CRITIC_CONFIDENCE": ("codesight.agents.nodes.critic_agent", "MIN_CRITIC_CONFIDENCE"),
    "PERF_ARCH_AUDITOR_SYSTEM_PROMPT": (
        "codesight.agents.prompts.perf_arch_prompt",
        "PERF_ARCH_AUDITOR_SYSTEM_PROMPT",
    ),
    "SECURITY_AUDITOR_SYSTEM_PROMPT": (
        "codesight.agents.prompts.security_prompt",
        "SECURITY_AUDITOR_SYSTEM_PROMPT",
    ),
    "AuditorOutput": ("codesight.agents.schemas", "AuditorOutput"),
    "AuditorRole": ("codesight.agents.schemas", "AuditorRole"),
    "BatchReviewResult": ("codesight.agents.schemas", "BatchReviewResult"),
    "BatchingMode": ("codesight.agents.schemas", "BatchingMode"),
    "BuiltBatchContext": ("codesight.agents.schemas", "BuiltBatchContext"),
    "CodeSuggestion": ("codesight.agents.schemas", "CodeSuggestion"),
    "CriticDecision": ("codesight.agents.schemas", "CriticDecision"),
    "CriticNodeResult": ("codesight.agents.nodes.critic_agent", "CriticNodeResult"),
    "CriticOutput": ("codesight.agents.schemas", "CriticOutput"),
    "CriticVerdict": ("codesight.agents.schemas", "CriticVerdict"),
    "DiffBatch": ("codesight.agents.schemas", "DiffBatch"),
    "FindingCandidate": ("codesight.agents.schemas", "FindingCandidate"),
    "FindingSeverity": ("codesight.agents.schemas", "FindingSeverity"),
    "LLMAuditorDraftOutput": ("codesight.agents.schemas", "LLMAuditorDraftOutput"),
    "LLMCallMetrics": ("codesight.agents.schemas", "LLMCallMetrics"),
    "LLMCodeSuggestionDraft": ("codesight.agents.schemas", "LLMCodeSuggestionDraft"),
    "LLMConfigurationError": ("codesight.agents.llm_factory", "LLMConfigurationError"),
    "LLMCriticDraftOutput": ("codesight.agents.schemas", "LLMCriticDraftOutput"),
    "LLMCriticVerdictDraft": ("codesight.agents.schemas", "LLMCriticVerdictDraft"),
    "LLMFactory": ("codesight.agents.llm_factory", "LLMFactory"),
    "LLMFindingDraft": ("codesight.agents.schemas", "LLMFindingDraft"),
    "LLMRole": ("codesight.agents.schemas", "LLMRole"),
    "LLMStructuredOutputError": ("codesight.agents.llm_factory", "LLMStructuredOutputError"),
    "PRReviewContext": ("codesight.agents.nodes.context_builder", "PRReviewContext"),
    "PRReviewState": ("codesight.agents.schemas", "PRReviewState"),
    "ReviewGraphConfig": ("codesight.agents.graph", "ReviewGraphConfig"),
    "ReviewRunStatus": ("codesight.agents.schemas", "ReviewRunStatus"),
    "StructuredInvocationResult": ("codesight.agents.llm_factory", "StructuredInvocationResult"),
    "TelemetryStatus": ("codesight.agents.schemas", "TelemetryStatus"),
    "UnreviewableDiffSegment": ("codesight.agents.schemas", "UnreviewableDiffSegment"),
    "VerifiedFinding": ("codesight.agents.schemas", "VerifiedFinding"),
    "build_batch_context": ("codesight.agents.nodes.context_builder", "build_batch_context"),
    "build_pr_review_graph": ("codesight.agents.graph", "build_pr_review_graph"),
    "run_critic_agent": ("codesight.agents.nodes.critic_agent", "run_critic_agent"),
    "run_perf_arch_auditor": (
        "codesight.agents.nodes.perf_arch_auditor",
        "run_perf_arch_auditor",
    ),
    "run_pr_review_graph": ("codesight.agents.graph", "run_pr_review_graph"),
    "run_security_auditor": ("codesight.agents.nodes.security_auditor", "run_security_auditor"),
    "split_parsed_diff_into_batches": (
        "codesight.agents.graph",
        "split_parsed_diff_into_batches",
    ),
}

__all__ = [
    "CRITIC_SYSTEM_PROMPT",
    "DEFAULT_BATCH_DIFF_TOKEN_LIMIT",
    "DEFAULT_LLM_MAX_CONCURRENCY",
    "DEFAULT_MAX_REQUEST_TOKENS",
    "DEFAULT_OUTPUT_RESERVE_TOKENS",
    "MIN_CRITIC_CONFIDENCE",
    "PERF_ARCH_AUDITOR_SYSTEM_PROMPT",
    "SECURITY_AUDITOR_SYSTEM_PROMPT",
    "AuditorOutput",
    "AuditorRole",
    "BatchReviewResult",
    "BatchingMode",
    "BuiltBatchContext",
    "CodeSuggestion",
    "CriticDecision",
    "CriticNodeResult",
    "CriticOutput",
    "CriticVerdict",
    "DiffBatch",
    "FindingCandidate",
    "FindingSeverity",
    "LLMAuditorDraftOutput",
    "LLMCallMetrics",
    "LLMCodeSuggestionDraft",
    "LLMConfigurationError",
    "LLMCriticDraftOutput",
    "LLMCriticVerdictDraft",
    "LLMFactory",
    "LLMFindingDraft",
    "LLMRole",
    "LLMStructuredOutputError",
    "PRReviewContext",
    "PRReviewState",
    "ReviewGraphConfig",
    "ReviewRunStatus",
    "StructuredInvocationResult",
    "TelemetryStatus",
    "UnreviewableDiffSegment",
    "VerifiedFinding",
    "build_batch_context",
    "build_pr_review_graph",
    "run_critic_agent",
    "run_perf_arch_auditor",
    "run_pr_review_graph",
    "run_security_auditor",
    "split_parsed_diff_into_batches",
]


def __getattr__(name: str) -> Any:
    target = _EXPORT_MAP.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
