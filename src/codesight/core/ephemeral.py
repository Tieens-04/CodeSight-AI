"""Self-destructing ephemeral workspace guard enforcing Zero-Code Persistence (NFR-3)."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Final

import structlog

DEFAULT_EPHEMERAL_PREFIX: Final[str] = "codesight-ws-"
_MAX_CLEANUP_ATTEMPTS: Final[int] = 3
_WINDOWS_RESERVED_DEVICE_NAMES: Final[frozenset[str]] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

logger = structlog.get_logger("codesight.core.ephemeral")


def _create_workspace_dir(base_dir: Path | str | None, prefix: str) -> Path:
    dir_arg = str(base_dir) if base_dir is not None else None
    ws_path = Path(tempfile.mkdtemp(prefix=prefix, dir=dir_arg))
    if os.name != "nt":
        os.chmod(ws_path, 0o700)
    return ws_path


def _chmod_parent_if_inside_root(target_path: str, ws_root: Path | None) -> None:
    if ws_root is None:
        return
    parent = Path(target_path).parent
    try:
        resolved_root = ws_root.resolve()
        resolved_parent = parent.resolve()
        if (
            resolved_parent != resolved_root
            and resolved_parent.is_relative_to(resolved_root)
            and not os.path.islink(parent)
            and os.path.isdir(parent)
        ):
            mode_bits = stat.S_IMODE(os.lstat(parent).st_mode)
            if (mode_bits & stat.S_IRWXU) != stat.S_IRWXU:
                os.chmod(parent, stat.S_IRWXU)
    except OSError:
        pass


def _chmod_non_symlink(path: str | Path, mode: int) -> None:
    if os.path.islink(path):
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _on_rmtree_error(
    func: Callable[..., Any],
    target_path: str,
    _exc: BaseException,
    *,
    ws_root: Path | None = None,
) -> None:
    _chmod_parent_if_inside_root(target_path, ws_root)
    mode = stat.S_IRWXU if os.path.isdir(target_path) else (stat.S_IWRITE | stat.S_IREAD)
    _chmod_non_symlink(target_path, mode)
    if func in (os.unlink, os.remove, os.rmdir):
        func(target_path)


def _make_rmtree_error_handler(
    ws_root: Path,
) -> Callable[[Callable[..., Any], str, BaseException], None]:
    def _handler(func: Callable[..., Any], target_path: str, exc: BaseException) -> None:
        _on_rmtree_error(func, target_path, exc, ws_root=ws_root)

    return _handler


def _chmod_tree_writable(ws_path: Path) -> None:
    _chmod_non_symlink(ws_path, stat.S_IRWXU)
    for root, dirnames, filenames in os.walk(ws_path, topdown=True, followlinks=False):
        for dirname in dirnames:
            _chmod_non_symlink(os.path.join(root, dirname), stat.S_IRWXU)
        for filename in filenames:
            _chmod_non_symlink(os.path.join(root, filename), stat.S_IWRITE | stat.S_IREAD)


def _cleanup_workspace_dir(
    ws_path: Path,
    *,
    max_attempts: int = _MAX_CLEANUP_ATTEMPTS,
) -> None:
    if not ws_path.exists():
        return
    last_exc: OSError | None = None
    handler = _make_rmtree_error_handler(ws_path)
    for attempt in range(max_attempts):
        try:
            shutil.rmtree(ws_path, onexc=handler)
            return
        except OSError as exc:
            last_exc = exc
            if not ws_path.exists():
                return
            if attempt + 1 < max_attempts:
                _chmod_tree_writable(ws_path)
    if last_exc is not None and ws_path.exists():
        logger.error(
            "ephemeral_workspace_cleanup_failed",
            error_type=type(last_exc).__name__,
        )


def resolve_safe_subpath(workspace_root: Path, relative_path: str | Path) -> Path:
    """Resolve a workspace-relative child path, rejecting traversal and symlink escapes."""
    raw = str(relative_path)
    if "\x00" in raw:
        raise ValueError("Workspace subpath must not contain null bytes.")
    if not raw.strip() or raw.startswith(("/", "\\")):
        raise ValueError("Workspace subpath must be a non-empty relative path.")

    normalized = raw.replace("\\", "/")
    win_probe = PureWindowsPath(raw)
    posix_probe = PurePosixPath(normalized)
    if win_probe.is_absolute() or win_probe.drive or posix_probe.is_absolute():
        raise ValueError("Workspace subpath must not be absolute.")
    if ".." in posix_probe.parts or posix_probe.parts in {(), (".",)}:
        raise ValueError("Workspace subpath traversal ('..') is forbidden.")
    for part in posix_probe.parts:
        if ":" in part:
            raise ValueError("Workspace subpath must not contain ':' (NTFS ADS).")
        if any(ord(ch) < 0x20 for ch in part):
            raise ValueError("Workspace subpath must not contain control characters.")
        if part.endswith((".", " ")):
            raise ValueError("Workspace subpath segments must not end with '.' or space.")
        stem = part.split(".", 1)[0].rstrip(" ").upper()
        if stem in _WINDOWS_RESERVED_DEVICE_NAMES or PureWindowsPath(part).is_reserved():
            raise ValueError(f"Workspace subpath uses reserved Windows device name '{part}'.")

    root_resolved = workspace_root.resolve()
    candidate = (root_resolved / normalized).resolve()
    if candidate == root_resolved or not candidate.is_relative_to(root_resolved):
        raise ValueError("Resolved workspace subpath escapes workspace root.")
    return candidate


@contextmanager
def ephemeral_workspace(
    *,
    base_dir: Path | str | None = None,
    prefix: str = DEFAULT_EPHEMERAL_PREFIX,
) -> Iterator[Path]:
    """Create an isolated temporary directory and guarantee recursive deletion in finally."""
    ws_path = _create_workspace_dir(base_dir, prefix)
    try:
        yield ws_path
    finally:
        _cleanup_workspace_dir(ws_path)


@asynccontextmanager
async def async_ephemeral_workspace(
    *,
    base_dir: Path | str | None = None,
    prefix: str = DEFAULT_EPHEMERAL_PREFIX,
) -> AsyncIterator[Path]:
    """Async counterpart to ephemeral_workspace() with cancellation-safe cleanup."""
    create_task = asyncio.create_task(asyncio.to_thread(_create_workspace_dir, base_dir, prefix))
    try:
        ws_path = await asyncio.shield(create_task)
    except BaseException:

        def _cleanup_late_create(done: asyncio.Task[Path]) -> None:
            if not done.cancelled() and done.exception() is None:
                _cleanup_workspace_dir(done.result())

        create_task.add_done_callback(_cleanup_late_create)
        raise

    try:
        yield ws_path
    finally:
        cleanup_task = asyncio.create_task(asyncio.to_thread(_cleanup_workspace_dir, ws_path))
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            await cleanup_task
            raise
