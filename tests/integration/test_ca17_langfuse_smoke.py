"""Credential-gated live Gemini + Langfuse Cloud smoke test for CA-17."""

from __future__ import annotations

import os
from typing import Any

import pytest

from codesight.agents.graph import run_pr_review_graph
from codesight.agents.llm_factory import LLMFactory
from codesight.core.config import Settings
from codesight.diff.models import PatchFileEntry
from codesight.diff.smart_diff_parser import SmartDiffParser


def _has_live_ca17_credentials() -> bool:
    if os.getenv("CODESIGHT_RUN_LIVE_LLM_TESTS") != "1":
        return False
    try:
        cfg = Settings()
    except Exception:
        return False
    return cfg.has_gemini_api_key and cfg.has_langfuse_credentials and cfg.langfuse_tracing_enabled


@pytest.mark.live
@pytest.mark.integration
@pytest.mark.skipif(
    not _has_live_ca17_credentials(),
    reason=(
        "Opt-in live Gemini + Langfuse test disabled "
        "(set CODESIGHT_RUN_LIVE_LLM_TESTS=1 with GEMINI_API_KEY and LANGFUSE_* keys)."
    ),
)
@pytest.mark.asyncio
async def test_ca17_live_gemini_and_langfuse_cloud_smoke(
    live_gemini_rpm_pacer: Any,
) -> None:
    """Verify real 3-call LangGraph execution and NFR-3 masked hierarchical Langfuse export."""
    patch_text = "\n".join(
        [
            "@@ -1,2 +1,6 @@",
            " import sqlite3",
            " ",
            "+def fetch_user(conn: sqlite3.Connection, user_id: str) -> object:",
            "+    query = f\"SELECT * FROM users WHERE id = '{user_id}'\"",
            "+    return conn.execute(query).fetchone()",
            "+",
        ]
    )
    parsed_diff = SmartDiffParser().parse_patch_entries(
        [PatchFileEntry(filename="src/users_repo.py", patch=patch_text, status="modified")]
    )
    cfg = Settings()
    factory = LLMFactory(settings=cfg)

    await live_gemini_rpm_pacer.wait_for_slot(estimated_calls=3)
    recorded_calls = 3
    try:
        final_state = await run_pr_review_graph(
            parsed_diff=parsed_diff,
            llm_factory=factory,
            pr_id="Tieens-04/CodeSight-AI#smoke-ca17",
            head_sha="smoke001",
        )
        recorded_calls = len(final_state.llm_metrics) or 3
    finally:
        live_gemini_rpm_pacer.record_calls(recorded_calls)

    assert final_state.status == "completed"
    assert final_state.batching_mode == "single_batch"
    assert len(final_state.llm_metrics) == 3
    assert final_state.telemetry.status == "active"
    assert final_state.telemetry.flushed is True
    assert final_state.telemetry.trace_id is not None
