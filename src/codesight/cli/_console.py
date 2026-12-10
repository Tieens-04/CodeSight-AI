"""Shared Rich console helpers protecting Windows non-UTF-8 stdout/stderr streams."""

from __future__ import annotations

import codecs
import sys
from typing import IO, Any

from rich.console import Console


def _is_utf8_encoding(encoding: object) -> bool:
    if not isinstance(encoding, str) or not encoding.strip():
        return False
    try:
        return codecs.lookup(encoding).name == "utf-8"
    except LookupError:
        return encoding.lower().replace("_", "-") == "utf-8"


def ensure_stream_safe_errors(stream: Any) -> None:
    """Configure non-UTF-8 text streams with `errors='replace'` to avoid UnicodeEncodeError."""
    if stream is None:
        return
    encoding = getattr(stream, "encoding", None)
    if encoding is None or _is_utf8_encoding(encoding):
        return
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def build_cli_console(
    stream: IO[str] | None = None,
    *,
    stderr: bool = False,
    soft_wrap: bool = False,
) -> Console:
    """Construct a Rich Console whose target stream safely replaces unencodable characters."""
    target = stream if stream is not None else (sys.stderr if stderr else sys.stdout)
    ensure_stream_safe_errors(target)
    return Console(file=target, soft_wrap=soft_wrap)
