"""Structured JSON logging and cross-boundary trace_id context management."""

from __future__ import annotations

import logging
import os
import re
import sys
import uuid
from collections.abc import Mapping, MutableMapping
from typing import Any, Final, TextIO

import structlog
from pydantic import SecretStr

_TRACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_REDACTED_MARKER: Final[str] = "[REDACTED]"
_CIRCULAR_MARKER: Final[str] = "[CIRCULAR]"
_SENSITIVE_KEY_SUBSTRINGS: Final[tuple[str, ...]] = (
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "private_key",
    "authorization",
    "cookie",
    "dsn",
    "credential",
    "access_key",
)
_ENV_SECRET_NAMES: Final[tuple[str, ...]] = (
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GITHUB_TOKEN",
    "GITHUB_PRIVATE_KEY",
    "GITHUB_WEBHOOK_SECRET",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_PUBLIC_KEY",
    "POSTGRES_PASSWORD",
    "REDIS_PASSWORD",
    "DATABASE_URL",
    "REDIS_URL",
)
SECRET_STRING_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (
        re.compile(
            r"-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|$)",
            re.IGNORECASE,
        ),
        _REDACTED_MARKER,
    ),
    (re.compile(r"BEGIN\s+[^\n]*PRIVATE\s+KEY", re.IGNORECASE), _REDACTED_MARKER),
    (re.compile(r"gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{12,}"), _REDACTED_MARKER),
    (re.compile(r"AIza[0-9A-Za-z_-]{8,}"), _REDACTED_MARKER),
    (re.compile(r"[ps]k-lf-[^\s\"'&]+", re.IGNORECASE), _REDACTED_MARKER),
    (
        re.compile(r"(?:sk|rk)-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{12,}"),
        _REDACTED_MARKER,
    ),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
        _REDACTED_MARKER,
    ),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/-]+=*", re.IGNORECASE), rf"\1{_REDACTED_MARKER}"),
    (re.compile(r"(Basic\s+)[A-Za-z0-9+/]{8,}={0,2}", re.IGNORECASE), rf"\1{_REDACTED_MARKER}"),
    (
        re.compile(
            r"(postgres(?:ql)?(?:\+\w+)?|rediss?|https?)://([^:\s/@]*):"
            r"(?!(?:\[REDACTED\]|\*\*\*REDACTED\*\*\*)@)([^@\s/]+)@",
            re.IGNORECASE,
        ),
        rf"\1://\2:{_REDACTED_MARKER}@",
    ),
    (
        re.compile(
            r"([?&](?:api_key|token|access_token|secret|password|key)=)"
            r"(?!(?:\[REDACTED\]|\*\*\*REDACTED\*\*\*)(?:[&\s\"']|$))([^&\s\"']+)",
            re.IGNORECASE,
        ),
        rf"\1{_REDACTED_MARKER}",
    ),
)


def contains_secret_leak(value: str) -> bool:
    """Return True if `value` matches any known secret, credential, or DSN pattern."""
    return any(pattern.search(value) is not None for pattern, _ in SECRET_STRING_PATTERNS)


def _is_sensitive_log_key(key: str) -> bool:
    lowered = key.strip().lower().replace("-", "_")
    if any(part in lowered for part in _SENSITIVE_KEY_SUBSTRINGS):
        return True
    return lowered == "token" or lowered.endswith("_token")


def _active_env_secret_literals() -> list[str]:
    literals: list[str] = []
    for name in _ENV_SECRET_NAMES:
        raw = os.environ.get(name)
        if not raw:
            continue
        cleaned = raw.strip()
        if len(cleaned) >= 8:
            literals.append(cleaned)
    literals.sort(key=len, reverse=True)
    return literals


def _redact_string(value: str, env_literals: list[str]) -> str:
    redacted = value
    for pattern, replacement in SECRET_STRING_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    for literal in env_literals:
        if literal in redacted:
            redacted = redacted.replace(literal, _REDACTED_MARKER)
    return redacted


def redact_sensitive_text(value: str) -> str:
    """Scrub credential patterns, DSN passwords, and active env secret literals from text."""
    return _redact_string(value, _active_env_secret_literals())


def _redact_value(value: Any, env_literals: list[str], seen: set[int]) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, SecretStr):
        return _REDACTED_MARKER
    if isinstance(value, str):
        return _redact_string(value, env_literals)
    if isinstance(value, (bytes, bytearray)):
        return _redact_string(bytes(value).decode("utf-8", errors="replace"), env_literals)
    if isinstance(value, Mapping):
        obj_id = id(value)
        if obj_id in seen:
            return _CIRCULAR_MARKER
        seen.add(obj_id)
        try:
            sanitized: dict[Any, Any] = {}
            for k, v in value.items():
                raw_key = str(k)
                safe_key = _redact_string(raw_key, env_literals) if isinstance(k, str) else k
                if isinstance(k, str) and safe_key == raw_key:
                    safe_key = k
                elif not isinstance(k, str):
                    redacted_key = _redact_string(raw_key, env_literals)
                    safe_key = redacted_key if redacted_key != raw_key else k
                if _is_sensitive_log_key(raw_key):
                    sanitized[safe_key] = _REDACTED_MARKER
                else:
                    sanitized[safe_key] = _redact_value(v, env_literals, seen)
            return sanitized
        finally:
            seen.discard(obj_id)
    if isinstance(value, (list, tuple, set, frozenset)):
        obj_id = id(value)
        if obj_id in seen:
            return _CIRCULAR_MARKER
        seen.add(obj_id)
        try:
            items = [_redact_value(item, env_literals, seen) for item in value]
            return tuple(items) if isinstance(value, tuple) else items
        finally:
            seen.discard(obj_id)
    return _redact_string(str(value), env_literals)


def redact_sensitive_log_processor(
    _logger: Any,
    _method_name: str,
    event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    """Scrub secret keys, credential regexes, and runtime env values from log records."""
    env_literals = _active_env_secret_literals()
    seen: set[int] = set()
    for key in list(event_dict.keys()):
        raw_key = str(key)
        safe_key = _redact_string(raw_key, env_literals)
        target_key: Any = safe_key if safe_key != raw_key else key
        raw_val = event_dict[key]
        if target_key != key:
            del event_dict[key]
        if _is_sensitive_log_key(raw_key):
            event_dict[target_key] = _REDACTED_MARKER
        else:
            event_dict[target_key] = _redact_value(raw_val, env_literals, seen)
    return event_dict


def sanitize_trace_id(raw: str | None) -> str:
    """Validate an incoming trace ID or generate a fresh 32-char hex UUID."""
    if raw is not None:
        cleaned = raw.strip()
        if _TRACE_ID_PATTERN.fullmatch(cleaned):
            return cleaned
    return uuid.uuid4().hex


def bind_trace_id(trace_id: str | None = None) -> str:
    """Sanitize and bind a trace_id into structlog contextvars."""
    sanitized = sanitize_trace_id(trace_id)
    structlog.contextvars.bind_contextvars(trace_id=sanitized)
    return sanitized


def get_trace_id() -> str | None:
    """Return the currently bound trace_id, if any."""
    value = structlog.contextvars.get_contextvars().get("trace_id")
    return str(value) if value is not None else None


def clear_trace_context() -> None:
    """Clear all structlog contextvars bound to the current execution context."""
    structlog.contextvars.clear_contextvars()


def _make_defaults_processor(service_name: str) -> structlog.types.Processor:
    def _inject_defaults(
        _logger: Any,
        _method_name: str,
        event_dict: MutableMapping[str, Any],
    ) -> MutableMapping[str, Any]:
        event_dict.setdefault("service", service_name)
        event_dict.setdefault("trace_id", "-")
        return event_dict

    return _inject_defaults


def configure_logging(
    level: str = "INFO",
    service_name: str = "codesight-api",
    stream: TextIO | None = None,
) -> None:
    """Configure structlog and stdlib logging to emit single-line JSON records."""
    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        _make_defaults_processor(service_name),
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        redact_sensitive_log_processor,
    ]

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(),
        ],
    )

    target_stream = stream if stream is not None else sys.stderr
    handler = logging.StreamHandler(target_stream)
    handler.setFormatter(formatter)

    normalized_level = level.upper()
    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(normalized_level)

    uvicorn_access = logging.getLogger("uvicorn.access")
    uvicorn_access.handlers.clear()
    uvicorn_access.propagate = False

    for logger_name in ("uvicorn", "uvicorn.error", "celery", "httpx", "httpcore"):
        lib_logger = logging.getLogger(logger_name)
        lib_logger.handlers.clear()
        lib_logger.propagate = True

    noisy_http_level = logging.DEBUG if normalized_level == "DEBUG" else logging.WARNING
    for noisy_name in ("httpx", "httpcore"):
        logging.getLogger(noisy_name).setLevel(noisy_http_level)
