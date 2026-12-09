"""Deterministic record/replay cassette invokers wrapping LLMFactory.structured_invoker."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TypeVar

from langchain_core.messages import BaseMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel

from codesight.agents.llm_factory import LLMFactory, StructuredInvocationResult
from codesight.agents.nodes._auditor_common import mask_sensitive_values
from codesight.agents.schemas import LLMRole
from evals.judge import AsyncRPMThrottle

T = TypeVar("T", bound=BaseModel)


class CassetteMissError(KeyError):
    """Raised when `--mode cassette` encounters an unrecorded prompt/schema/role key."""


def _extract_batch_index(config: RunnableConfig | None) -> int:
    if not config:
        return 0
    meta = config.get("metadata")
    if isinstance(meta, dict):
        raw = meta.get("batch_index", 0)
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
    return 0


def compute_cassette_key(
    role: str,
    batch_index: int,
    schema_name: str,
    messages: Sequence[BaseMessage],
) -> str:
    """Compute a deterministic SHA-256 cache key for a single structured LLM call."""
    payload = {
        "role": role,
        "batch_index": batch_index,
        "schema_name": schema_name,
        "messages": [[m.type, m.content] for m in messages],
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f"{path.suffix}.tmp")
    tmp_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def _mask_json_strings(obj: Any) -> Any:
    if isinstance(obj, str):
        return mask_sensitive_values(obj)
    if isinstance(obj, list):
        return [_mask_json_strings(item) for item in obj]
    if isinstance(obj, dict):
        return {k: _mask_json_strings(v) for k, v in obj.items()}
    return obj


class CassetteRecorderInvoker:
    """StructuredLLMInvoker delegating to a live LLMFactory and persisting JSON cassettes."""

    def __init__(
        self,
        *,
        pr_id: str,
        cassette_path: Path,
        live_factory: LLMFactory,
        throttle: AsyncRPMThrottle | None = None,
    ) -> None:
        self._pr_id = pr_id
        self._cassette_path = cassette_path
        self._live_factory = live_factory
        self._throttle = throttle
        self._entries: dict[str, dict[str, Any]] = {}

    async def __call__(
        self,
        role: LLMRole,
        model_name: str,
        schema: type[T],
        messages: list[BaseMessage],
        config: RunnableConfig | None,
    ) -> StructuredInvocationResult[T]:
        if self._throttle is not None:
            await self._throttle.acquire()
        result = await self._live_factory.invoke_structured(
            role=role,
            schema=schema,
            messages=messages,
            config=config,
        )
        batch_index = _extract_batch_index(config)
        key = compute_cassette_key(role, batch_index, schema.__name__, messages)
        masked_payload = _mask_json_strings(result.parsed.model_dump(mode="json"))
        masked_parsed = schema.model_validate(masked_payload)
        self._entries[key] = {
            "role": role,
            "batch_index": batch_index,
            "schema_name": schema.__name__,
            "model_name": result.model_name,
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "total_tokens": result.total_tokens,
            "estimated_cost_usd": result.estimated_cost_usd,
            "latency_ms": result.latency_ms,
            "attempts": result.attempts,
            "parsed": masked_payload,
        }
        _atomic_write_json(
            self._cassette_path,
            {"pr_id": self._pr_id, "entries": self._entries},
        )
        return StructuredInvocationResult(
            parsed=masked_parsed,
            model_name=result.model_name,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            total_tokens=result.total_tokens,
            estimated_cost_usd=result.estimated_cost_usd,
            latency_ms=result.latency_ms,
            attempts=result.attempts,
        )


class CassetteReplayInvoker:
    """StructuredLLMInvoker replaying recorded JSON cassettes with strict miss failure."""

    def __init__(self, *, pr_id: str, cassette_path: Path) -> None:
        if not cassette_path.is_file():
            raise CassetteMissError(
                f"Missing cassette for {pr_id} at {cassette_path}. "
                "Re-run with `--mode live` to record cassettes."
            )
        raw = json.loads(cassette_path.read_text(encoding="utf-8"))
        entries = raw.get("entries")
        if not isinstance(entries, dict):
            raise CassetteMissError(
                f"Malformed cassette for {pr_id} at {cassette_path}. "
                "Re-run with `--mode live` to regenerate."
            )
        self._pr_id = pr_id
        self._cassette_path = cassette_path
        self._entries: dict[str, dict[str, Any]] = entries

    async def __call__(
        self,
        role: LLMRole,
        model_name: str,
        schema: type[T],
        messages: list[BaseMessage],
        config: RunnableConfig | None,
    ) -> StructuredInvocationResult[T]:
        batch_index = _extract_batch_index(config)
        key = compute_cassette_key(role, batch_index, schema.__name__, messages)
        entry = self._entries.get(key)
        if entry is None:
            raise CassetteMissError(
                f"Cassette miss for {self._pr_id} (role={role}, batch_index={batch_index}, "
                f"schema={schema.__name__}, key={key[:12]}). "
                "Prompts or inputs changed — re-run with `--mode live`."
            )
        parsed = schema.model_validate(entry["parsed"])
        return StructuredInvocationResult(
            parsed=parsed,
            model_name=str(entry.get("model_name", model_name)),
            input_tokens=int(entry.get("input_tokens", 0)),
            output_tokens=int(entry.get("output_tokens", 0)),
            total_tokens=int(entry.get("total_tokens", 0)),
            estimated_cost_usd=entry.get("estimated_cost_usd"),
            latency_ms=float(entry.get("latency_ms", 0.0)),
            attempts=int(entry.get("attempts", 1)),
        )
