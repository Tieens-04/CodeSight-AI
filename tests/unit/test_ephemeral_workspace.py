"""Unit tests for NFR-3 ephemeral_workspace() and retryable error primitives."""

from __future__ import annotations

import io
import json
import os
import stat
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from codesight.core.ephemeral import (
    async_ephemeral_workspace,
    ephemeral_workspace,
    resolve_safe_subpath,
)
from codesight.core.errors import (
    RateLimitTaskError,
    RetryableTaskError,
    parse_retry_after_header,
)
from codesight.core.logging import configure_logging


def test_ephemeral_workspace_wipes_readonly_files_even_on_runtime_error(tmp_path: Path) -> None:
    normal_dir: Path | None = None
    with ephemeral_workspace(base_dir=tmp_path) as ws_ok:
        normal_dir = ws_ok
        (ws_ok / "temp.txt").write_text("ephemeral", encoding="utf-8")
        assert (ws_ok / "temp.txt").exists()
    assert normal_dir is not None and not normal_dir.exists()

    captured_dir: Path | None = None
    with pytest.raises(RuntimeError, match="simulated pipeline crash"):
        with ephemeral_workspace(base_dir=tmp_path) as ws:
            captured_dir = ws
            nested = resolve_safe_subpath(ws, "pkg/module.py")
            nested.parent.mkdir(parents=True, exist_ok=True)
            nested.write_text("secret = 1\n", encoding="utf-8")
            os.chmod(nested, stat.S_IREAD)
            raise RuntimeError("simulated pipeline crash")

    assert captured_dir is not None
    assert not captured_dir.exists()


def test_ephemeral_workspace_logs_unrecoverable_cleanup_error_without_masking_caller_exc(
    tmp_path: Path,
) -> None:
    stream = io.StringIO()
    configure_logging(level="ERROR", service_name="test-ephemeral", stream=stream)

    with patch("codesight.core.ephemeral.shutil.rmtree", side_effect=OSError("disk locked")):
        with pytest.raises(ValueError, match="original caller error"):
            with ephemeral_workspace(base_dir=tmp_path):
                raise ValueError("original caller error")

    logs = [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]
    assert any(entry["event"] == "ephemeral_workspace_cleanup_failed" for entry in logs)


@pytest.mark.asyncio
async def test_async_ephemeral_workspace_and_path_traversal_guards(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("host-file", encoding="utf-8")

    async with async_ephemeral_workspace(base_dir=tmp_path) as ws:
        assert ws.exists() and ws.parent == tmp_path
        valid = resolve_safe_subpath(ws, "a\\b/c.ts")
        assert valid.is_relative_to(ws.resolve())
        invalid_paths = (
            "",
            "   ",
            "../escape.py",
            "/etc/passwd",
            "a/../../escape.py",
            "bad\x00name.py",
        )
        for bad in invalid_paths:
            with pytest.raises(ValueError):
                resolve_safe_subpath(ws, bad)
        link_path = ws / "escape_link"
        try:
            link_path.symlink_to(outside)
        except OSError:
            pass
        else:
            with pytest.raises(ValueError):
                resolve_safe_subpath(ws, "escape_link")

    assert not ws.exists()


def test_rmtree_onexc_grants_dir_exec_bit_and_skips_chmod_on_symlinks(tmp_path: Path) -> None:
    from codesight.core.ephemeral import _make_rmtree_error_handler, _on_rmtree_error

    ro_dir = tmp_path / "ro_subdir"
    ro_dir.mkdir()
    chmod_calls: list[tuple[str, int]] = []
    rmdir_calls: list[str] = []
    unlink_calls: list[str] = []

    with (
        patch(
            "codesight.core.ephemeral.os.chmod",
            side_effect=lambda p, m: chmod_calls.append((str(p), m)),
        ),
        patch(
            "codesight.core.ephemeral.os.rmdir",
            side_effect=lambda p: rmdir_calls.append(str(p)),
        ),
        patch(
            "codesight.core.ephemeral.os.unlink",
            side_effect=lambda p: unlink_calls.append(str(p)),
        ),
    ):
        _on_rmtree_error(os.rmdir, str(ro_dir), PermissionError("denied"))
        assert chmod_calls == [(str(ro_dir), stat.S_IRWXU)]
        assert rmdir_calls == [str(ro_dir)]

        chmod_calls.clear()
        unlink_calls.clear()
        with patch("codesight.core.ephemeral.os.path.islink", return_value=True):
            _on_rmtree_error(os.unlink, str(tmp_path / "sym"), PermissionError("denied"))
        assert chmod_calls == []
        assert unlink_calls == [str(tmp_path / "sym")]

        # Handler bound to ws_root also restores read-only parent directory inside ws_root
        ws_root = tmp_path / "ws_bound"
        inner_dir = ws_root / "locked_parent"
        inner_file = inner_dir / "child.txt"
        inner_dir.mkdir(parents=True)
        inner_file.write_text("x", encoding="utf-8")

        chmod_calls.clear()
        unlink_calls.clear()
        bound_handler = _make_rmtree_error_handler(ws_root)
        fake_stat = os.stat_result((stat.S_IFDIR | 0o500, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        with patch("codesight.core.ephemeral.os.lstat", return_value=fake_stat):
            bound_handler(os.unlink, str(inner_file), PermissionError("denied"))
        assert chmod_calls[0] == (str(inner_dir), stat.S_IRWXU)
        assert chmod_calls[1][0] == str(inner_file)
        assert unlink_calls == [str(inner_file)]


def test_on_rmtree_error_skips_non_delete_funcs_and_cleans_untraversable_tree(
    tmp_path: Path,
) -> None:
    import shutil

    from codesight.core.ephemeral import _on_rmtree_error

    ro_dir = tmp_path / "locked_dir"
    ro_dir.mkdir()
    open_calls: list[tuple[Any, ...]] = []
    scandir_calls: list[tuple[Any, ...]] = []

    def _spy_open(*args: Any, **kwargs: Any) -> int:
        open_calls.append(args)
        raise AssertionError("os.open must not be invoked with 1 arg")

    def _spy_scandir(*args: Any, **kwargs: Any) -> Any:
        scandir_calls.append(args)
        raise AssertionError("os.scandir must not be invoked inside _on_rmtree_error")

    with (
        patch("codesight.core.ephemeral.os.open", _spy_open),
        patch("codesight.core.ephemeral.os.scandir", _spy_scandir),
    ):
        _on_rmtree_error(_spy_open, str(ro_dir), PermissionError("denied"))
        _on_rmtree_error(_spy_scandir, str(ro_dir), PermissionError("denied"))
    assert open_calls == []
    assert scandir_calls == []

    # Simulate Linux _rmtree_safe_fd failing with (os.open, locked_dir) on first pass,
    # followed by retry after _chmod_tree_writable.
    real_rmtree = shutil.rmtree
    rmtree_attempts = 0
    captured_ws: Path | None = None

    def _simulated_safe_fd_rmtree(path: Path, onexc: Any = None) -> None:
        nonlocal rmtree_attempts
        rmtree_attempts += 1
        if rmtree_attempts == 1 and onexc is not None:
            locked = Path(path) / "locked"
            onexc(_spy_open, str(locked), PermissionError("denied"))
            raise OSError("directory not empty")
        real_rmtree(path, onexc=onexc)

    with patch("codesight.core.ephemeral.shutil.rmtree", side_effect=_simulated_safe_fd_rmtree):
        with ephemeral_workspace(base_dir=tmp_path) as ws:
            captured_ws = ws
            locked = resolve_safe_subpath(ws, "locked/nested/file.py")
            locked.parent.mkdir(parents=True, exist_ok=True)
            locked.write_text("secret = 'x'\n", encoding="utf-8")
            os.chmod(locked, stat.S_IREAD)
            os.chmod(locked.parent, 0o555 if os.name != "nt" else stat.S_IREAD)

    assert rmtree_attempts == 2
    assert captured_ws is not None and not captured_ws.exists()


def test_parse_retry_after_clamps_delta_http_date_and_ratelimit_reset() -> None:
    assert parse_retry_after_header({"Retry-After": "12"}) == 12.0
    assert parse_retry_after_header({"retry-after": "999"}) == 60.0
    assert parse_retry_after_header({"Retry-After": "0"}) == 1.0
    assert parse_retry_after_header({"Retry-After": "-5"}) == 1.0
    assert parse_retry_after_header({"X-RateLimit-Reset": "1700000025"}, now=1700000000.0) == 25.0
    assert parse_retry_after_header({"X-RateLimit-Reset": "not-an-epoch"}, now=1700000000.0) is None
    assert (
        parse_retry_after_header(
            {"Retry-After": "Tue, 14 Nov 2023 22:13:35 GMT"},
            now=1700000000.0,
        )
        == 15.0
    )
    assert (
        parse_retry_after_header(
            {"Retry-After": "Tue, 14 Nov 2023 22:13:00 GMT"},
            now=1700000000.0,
        )
        == 1.0
    )
    assert parse_retry_after_header({"Retry-After": "invalid-date-format"}) is None
    assert parse_retry_after_header({}) is None

    err = RateLimitTaskError("429 hit", retry_after_seconds=8.5)
    assert isinstance(err, RetryableTaskError)
    assert err.retry_after_seconds == 8.5


def test_audit02_09_resolve_safe_subpath_blocks_ntfs_ads_control_trailing_and_reserved_names(
    tmp_path: Path,
) -> None:
    """[A02-09] Reject NTFS ADS, control chars, trailing dot/space, and Windows device names."""
    with ephemeral_workspace(base_dir=tmp_path) as ws:
        rejected_paths = (
            ":stream",
            "foo.txt:stream",
            "sub/..:x",
            "NUL",
            "CON.txt",
            "sub/com1.py",
            "sub/Lpt9.tar.gz",
            "foo.",
            "bar ",
            "sub/bar /x.py",
            "a\x07b",
            "a\x1fb",
            "C:relative.py",
        )
        for bad in rejected_paths:
            with pytest.raises(ValueError):
                resolve_safe_subpath(ws, bad)

        for ok in (
            "src/app.py",
            ".github/workflows/ci.yml",
            ".env.example",
            "a\\b/c.ts",
        ):
            resolved = resolve_safe_subpath(ws, ok)
            assert resolved.is_relative_to(ws.resolve())


def test_audit03_11_resolve_safe_subpath_blocks_spaced_windows_device_names(
    tmp_path: Path,
) -> None:
    """[A03-11] Reject Windows reserved device names with spaces before extension or $ suffixes."""
    with ephemeral_workspace(base_dir=tmp_path) as ws:
        for bad in (
            "CON .txt",
            "PRN   .log",
            "sub/AUX .py",
            "NUL   .py",
            "CONIN$.txt",
        ):
            with pytest.raises(ValueError):
                resolve_safe_subpath(ws, bad)
