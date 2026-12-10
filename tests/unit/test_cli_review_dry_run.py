"""Unit tests for `codesight review <pr_url> --dry-run` CLI command (CA-9)."""

from __future__ import annotations

import asyncio
import io
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import structlog
from pydantic import SecretStr
from rich.console import Console
from typer.testing import CliRunner

from codesight.agents.schemas import VerifiedFinding
from codesight.cli._console import build_cli_console
from codesight.cli.commands.review import (
    CLIAIReviewBundle,
    CLIReviewError,
    PRDryRunBundle,
    fetch_pull_request_dry_run,
    format_line_ranges,
    parse_github_pr_url,
    render_ai_review_report,
    render_dry_run_report,
    run_cli_ai_review,
)
from codesight.cli.main import app as cli_app
from codesight.config_reader.repo_config import RepoConfig
from codesight.core.config import Settings
from codesight.diff.smart_diff_parser import SmartDiffParser
from codesight.scoring.debt_scorer import DebtScoreBreakdown
from codesight.scoring.report_composer import SmartGateDecision
from codesight.worker.ai_review_pipeline import PRReviewExecutionResult


def test_parse_github_pr_url_validation_and_ssrf_guard() -> None:
    parsed = parse_github_pr_url("https://github.com/Tieens-04/CodeSight-AI/pull/5")
    assert parsed.owner == "Tieens-04"
    assert parsed.repo == "CodeSight-AI"
    assert parsed.pull_number == 5
    assert parsed.repo_full_name == "Tieens-04/CodeSight-AI"

    with_subpath = parse_github_pr_url(
        "https://www.github.com/acme/web-api/pull/128/files?w=1#diff-123"
    )
    assert with_subpath.repo_full_name == "acme/web-api"
    assert with_subpath.pull_number == 128

    for bad_url in [
        "http://github.com/acme/api/pull/1",
        "https://evil.example.com/acme/api/pull/1",
        "https://169.254.169.254/acme/api/pull/1",
        "https://user:pass@github.com/acme/api/pull/1",
        "https://github.com:8443/acme/api/pull/1",
        "https://github.com/acme/api/issues/1",
        "https://github.com/acme/api/pull/0",
        "https://github.com/acme/api/pull/abc",
        "https://github.com/../etc/pull/1",
        "not-a-url",
    ]:
        with pytest.raises(ValueError):
            parse_github_pr_url(bad_url)


def test_format_line_ranges_compacts_contiguous_spans() -> None:
    assert format_line_ranges(set()) == "—"
    assert format_line_ranges({10}) == "L10"
    assert format_line_ranges({22, 10, 20, 21, 25, 26}) == "L10, L20-L22, L25-L26"


async def test_fetch_pull_request_dry_run_supports_public_and_authenticated_prs() -> None:
    import base64

    captured_auth_headers: list[str | None] = []
    sample_yaml = base64.b64encode(
        b"ignore_paths:\n  - docs/generated/**\nmin_debt_score: 75\n"
    ).decode("ascii")
    lock_patch = "\n".join(f'+  "pkg-{i}": "1.0.{i}",' for i in range(40))
    raw_diff = "\n".join(
        [
            "diff --git a/package-lock.json b/package-lock.json",
            "--- a/package-lock.json",
            "+++ b/package-lock.json",
            "@@ -1,1 +1,41 @@",
            " {",
            lock_patch,
            "diff --git a/docs/generated/types.ts b/docs/generated/types.ts",
            "--- a/docs/generated/types.ts",
            "+++ b/docs/generated/types.ts",
            "@@ -1 +1 @@",
            "-export const A = 1;",
            "+export const A = 2;",
            "diff --git a/src/service.py b/src/service.py",
            "--- a/src/service.py",
            "+++ b/src/service.py",
            "@@ -10,2 +10,3 @@ def run():",
            "     init()",
            "+    validate()",
            "     return True",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        captured_auth_headers.append(request.headers.get("authorization"))
        if request.url.path == "/repos/acme/app/pulls/12":
            accept = request.headers.get("accept", "")
            if "vnd.github.diff" in accept:
                return httpx.Response(200, text=raw_diff)
            return httpx.Response(
                200,
                json={
                    "title": "Fix [critical] auth bug",
                    "state": "open",
                    "base": {"ref": "main"},
                    "head": {"ref": "feat/auth", "sha": "abc123def4567890"},
                },
            )
        if request.url.path == "/repos/acme/app/contents/.codesight.yaml":
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "size": 64,
                    "encoding": "base64",
                    "content": sample_yaml,
                },
            )
        return httpx.Response(404, json={"message": "Not Found"})

    pr_ref = parse_github_pr_url("https://github.com/acme/app/pull/12")

    # 1. Public unauthenticated run (no GITHUB_TOKEN / App credentials)
    no_auth_settings = Settings(github_app_id=None, github_private_key=None, github_token=None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        bundle = await fetch_pull_request_dry_run(
            pr_ref,
            settings=no_auth_settings,
            http_client=client,
        )
    assert all(h is None for h in captured_auth_headers)
    assert bundle.diff_source == "diff"
    assert bundle.repo_config.min_debt_score == 75
    assert bundle.parsed_diff.metrics.kept_files == 1
    assert bundle.parsed_diff.metrics.skipped_files == 2
    assert bundle.parsed_diff.metrics.tokens_saved_pct > 50.0
    kept_file = bundle.parsed_diff.get_file("src/service.py")
    assert kept_file is not None
    assert kept_file.valid_commentable_lines == {10, 11, 12}

    # 2. Authenticated run sends Bearer header
    captured_auth_headers.clear()
    pat_settings = Settings(github_token=SecretStr("ghp_cli_pat_token"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await fetch_pull_request_dry_run(
            pr_ref,
            settings=pat_settings,
            http_client=client,
        )
    assert captured_auth_headers and all(
        h == "Bearer ghp_cli_pat_token" for h in captured_auth_headers
    )


async def test_fetch_pull_request_dry_run_falls_back_to_files_api_on_406() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/big/pulls/99":
            if "vnd.github.diff" in request.headers.get("accept", ""):
                return httpx.Response(406, json={"message": "Diff exceeded maximum lines"})
            return httpx.Response(
                200,
                json={
                    "title": "Large PR",
                    "state": "open",
                    "base": {"ref": "main"},
                    "head": {"ref": "feat/big", "sha": "111222333444"},
                },
            )
        if request.url.path == "/repos/acme/big/pulls/99/files":
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "src/core.py",
                        "status": "modified",
                        "patch": "@@ -1,2 +1,3 @@\n def f():\n+    step()\n     return 1\n",
                    },
                    {
                        "filename": "yarn.lock",
                        "status": "modified",
                        "patch": "@@ -1 +1 @@\n-old\n+new\n",
                    },
                ],
            )
        return httpx.Response(404, json={"message": "Not Found"})

    pr_ref = parse_github_pr_url("https://github.com/acme/big/pull/99")
    settings = Settings(github_app_id=None, github_private_key=None, github_token=None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        bundle = await fetch_pull_request_dry_run(pr_ref, settings=settings, http_client=client)

    assert bundle.diff_source == "files_api"
    assert bundle.parsed_diff.metrics.kept_files == 1
    assert bundle.parsed_diff.metrics.skipped_files == 1
    assert bundle.parsed_diff.get_file("src/core.py") is not None


async def test_fetch_pull_request_dry_run_maps_http_404_and_429_to_cli_error() -> None:
    status_to_return = 404

    def handler(_request: httpx.Request) -> httpx.Response:
        headers = {"Retry-After": "30"} if status_to_return == 429 else {}
        return httpx.Response(status_to_return, headers=headers, json={"message": "err"})

    pr_ref = parse_github_pr_url("https://github.com/acme/missing/pull/5")
    settings = Settings(github_app_id=None, github_private_key=None, github_token=None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(CLIReviewError, match="404"):
            await fetch_pull_request_dry_run(pr_ref, settings=settings, http_client=client)

        status_to_return = 429
        with pytest.raises(CLIReviewError, match="rate limit"):
            await fetch_pull_request_dry_run(pr_ref, settings=settings, http_client=client)


async def test_fetch_pull_request_dry_run_redirect_ssrf_and_invalid_auth_config() -> None:
    def redirect_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/evil/pulls/1":
            return httpx.Response(
                302, headers={"Location": "http://169.254.169.254/latest/meta-data"}
            )
        if request.url.path == "/repos/acme/renamed/pulls/12":
            return httpx.Response(
                301, headers={"Location": "https://api.github.com/repositories/123/pulls/12"}
            )
        if request.url.path == "/repositories/123/pulls/12":
            if "vnd.github.diff" in request.headers.get("accept", ""):
                return httpx.Response(
                    200,
                    text=(
                        "diff --git a/a.py b/a.py\n"
                        "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a=1\n+a=2\n"
                    ),
                )
            return httpx.Response(
                200,
                json={
                    "title": "Moved repo PR",
                    "state": "open",
                    "base": {"ref": "main"},
                    "head": {"ref": "feat/move", "sha": "999888777"},
                },
            )
        return httpx.Response(404, json={"message": "Not Found"})

    no_auth = Settings(github_app_id=None, github_private_key=None, github_token=None)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_handler),
        follow_redirects=False,
    ) as client:
        with pytest.raises(CLIReviewError, match="cross-origin redirect"):
            await fetch_pull_request_dry_run(
                parse_github_pr_url("https://github.com/acme/evil/pull/1"),
                settings=no_auth,
                http_client=client,
            )

        bundle = await fetch_pull_request_dry_run(
            parse_github_pr_url("https://github.com/acme/renamed/pull/12"),
            settings=no_auth,
            http_client=client,
        )
        assert bundle.title == "Moved repo PR"
        assert bundle.parsed_diff.metrics.kept_files == 1

    bad_pem_settings = Settings(
        github_app_id="12345",
        github_private_key=SecretStr("not-a-valid-pem-key"),
        github_token=None,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(redirect_handler)) as client:
        with pytest.raises(CLIReviewError, match="Invalid GitHub authentication configuration"):
            await fetch_pull_request_dry_run(
                parse_github_pr_url("https://github.com/acme/renamed/pull/12"),
                settings=bad_pem_settings,
                http_client=client,
            )


def test_cli_review_dry_run_outputs_clean_rich_report_and_isolates_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codesight.cli.commands.review import PRDryRunBundle
    from codesight.config_reader.repo_config import RepoConfig
    from codesight.diff.smart_diff_parser import SmartDiffParser

    raw_diff = "\n".join(
        [
            "diff --git a/package-lock.json b/package-lock.json",
            "--- a/package-lock.json",
            "+++ b/package-lock.json",
            "@@ -1 +1,10 @@",
            '-"a": 1',
            '+"a": 2',
            '+"b": 3',
            '+"c": 4',
            '+"d": 5',
            '+"e": 6',
            '+"f": 7',
            '+"g": 8',
            '+"h": 9',
            '+"i": 10',
            '+"j": 11',
            "diff --git a/src/[bracket]/app.py b/src/[bracket]/app.py",
            "--- a/src/[bracket]/app.py",
            "+++ b/src/[bracket]/app.py",
            "@@ -5,2 +5,3 @@ def run():",
            "     a = 1",
            "+    b = 2",
            "     return a",
        ]
    )
    parsed_diff = SmartDiffParser().parse_diff(raw_diff)
    fake_bundle = PRDryRunBundle(
        pr_ref=parse_github_pr_url("https://github.com/acme/app/pull/42"),
        title="[bold red]Unsafe[/bold red] PR Title",
        state="open",
        base_ref="main",
        head_ref="feat/ca9",
        head_sha="deadbeef12345678",
        repo_config=RepoConfig(),
        parsed_diff=parsed_diff,
        diff_source="diff",
        elapsed_ms=142.5,
    )

    async def _fake_fetch(*_args: Any, **_kwargs: Any) -> PRDryRunBundle:
        return fake_bundle

    monkeypatch.setattr("codesight.cli.commands.review.fetch_pull_request_dry_run", _fake_fetch)

    runner = CliRunner()

    # 1. Default run keeps stdout pure Rich report with zero JSON logs
    res = runner.invoke(
        cli_app,
        ["review", "https://github.com/acme/app/pull/42", "--dry-run"],
    )
    assert res.exit_code == 0
    assert "src/[bracket]/app.py" in res.stdout
    assert "[bold red]Unsafe[/bold red]" in res.stdout
    assert "package-lock.json" in res.stdout
    assert "L5-L7" in res.stdout
    assert "cli_review_dry_run_completed" not in res.stdout
    assert res.stderr == ""

    # 2. --verbose writes structured JSON log ONLY to stderr, never stdout
    verbose_res = runner.invoke(
        cli_app,
        ["--verbose", "review", "https://github.com/acme/app/pull/42", "--dry-run"],
    )
    assert verbose_res.exit_code == 0
    assert "cli_review_dry_run_completed" not in verbose_res.stdout
    assert verbose_res.stderr.strip() != ""
    log_records = [
        json.loads(line) for line in verbose_res.stderr.strip().splitlines() if line.strip()
    ]
    assert any(
        rec.get("event") == "cli_review_dry_run_completed"
        and rec.get("repo") == "acme/app"
        and rec.get("pr_number") == 42
        for rec in log_records
    )

    # 3. Missing --dry-run exits cleanly with code 2 when GEMINI_API_KEY is absent
    monkeypatch.setattr(
        "codesight.cli.commands.review.get_settings",
        lambda: Settings(_env_file=None, gemini_api_key=None),
    )
    no_dry = runner.invoke(cli_app, ["review", "https://github.com/acme/app/pull/42"])
    assert no_dry.exit_code == 2

    # 4. Invalid SSRF URL exits cleanly with code 2
    bad_host = runner.invoke(
        cli_app,
        ["review", "https://evil.example.com/acme/app/pull/42", "--dry-run"],
    )
    assert bad_host.exit_code == 2


async def test_fetch_pull_request_dry_run_handles_cancelled_and_sibling_timeout_cleanly() -> None:
    pr_ref = parse_github_pr_url("https://github.com/acme/flaky/pull/3")
    settings = Settings(github_app_id=None, github_private_key=None, github_token=None)

    # 1. Sibling ReadTimeout cancels pending diff task cleanly and raises CLIReviewError
    diff_entered = asyncio.Event()
    diff_cancelled = False

    async def timeout_handler(request: httpx.Request) -> httpx.Response:
        if "vnd.github.diff" in request.headers.get("accept", ""):
            diff_entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                nonlocal diff_cancelled
                diff_cancelled = True
                raise
        await diff_entered.wait()
        raise httpx.ReadTimeout("meta timed out", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
        with pytest.raises(CLIReviewError, match="ReadTimeout"):
            await fetch_pull_request_dry_run(pr_ref, settings=settings, http_client=client)
    assert diff_cancelled is True

    # 2. Child CancelledError while outer task is NOT cancelled maps to CLIReviewError
    async def child_cancel_handler(request: httpx.Request) -> httpx.Response:
        if "vnd.github.diff" in request.headers.get("accept", ""):
            await asyncio.Event().wait()
        raise asyncio.CancelledError("simulated child stream abort")

    async with httpx.AsyncClient(transport=httpx.MockTransport(child_cancel_handler)) as client:
        with pytest.raises(CLIReviewError, match="CancelledError"):
            await fetch_pull_request_dry_run(pr_ref, settings=settings, http_client=client)

    # 3. Legitimate outer task cancellation propagates asyncio.CancelledError
    both_waiting = asyncio.Event()
    waiting_count = 0

    async def hang_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal waiting_count
        waiting_count += 1
        if waiting_count >= 2:
            both_waiting.set()
        await asyncio.Event().wait()
        return httpx.Response(200)  # pragma: no cover

    async with httpx.AsyncClient(transport=httpx.MockTransport(hang_handler)) as client:
        task = asyncio.create_task(
            fetch_pull_request_dry_run(pr_ref, settings=settings, http_client=client)
        )
        await both_waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_fetch_pull_request_dry_run_falls_back_to_files_api_when_diff_exceeds_max_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("codesight.cli.commands.review.MAX_DIFF_BYTES", 256)
    mode = "content_length"

    class _ChunkedOversizedStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"+" * 200
            yield b"+" * 200

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/huge/pulls/8":
            if "vnd.github.diff" in request.headers.get("accept", ""):
                if mode == "content_length":
                    return httpx.Response(
                        200,
                        headers={"Content-Length": "1024"},
                        content=b"diff --git a/x.py b/x.py\n",
                    )
                return httpx.Response(200, stream=_ChunkedOversizedStream())
            return httpx.Response(
                200,
                json={
                    "title": "Oversized PR",
                    "state": "open",
                    "base": {"ref": "main"},
                    "head": {"ref": "feat/huge", "sha": "abcdef123456"},
                },
            )
        if request.url.path == "/repos/acme/huge/pulls/8/files":
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "src/core.py",
                        "status": "modified",
                        "patch": "@@ -1 +1,2 @@\n def ok():\n+    return 1\n",
                    }
                ],
            )
        return httpx.Response(404, json={"message": "Not Found"})

    pr_ref = parse_github_pr_url("https://github.com/acme/huge/pull/8")
    settings = Settings(github_app_id=None, github_private_key=None, github_token=None)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        bundle_hdr = await fetch_pull_request_dry_run(pr_ref, settings=settings, http_client=client)
        assert bundle_hdr.diff_source == "files_api"
        assert bundle_hdr.parsed_diff.get_file("src/core.py") is not None

        mode = "streaming_no_content_length"
        bundle_stream = await fetch_pull_request_dry_run(
            pr_ref, settings=settings, http_client=client
        )
        assert bundle_stream.diff_source == "files_api"
        assert bundle_stream.parsed_diff.get_file("src/core.py") is not None


async def test_fetch_pull_request_dry_run_handles_gzip_responses_and_default_branch_config() -> (
    None
):
    import base64
    import gzip

    raw_diff = (
        "diff --git a/src/service.py b/src/service.py\n"
        "--- a/src/service.py\n"
        "+++ b/src/service.py\n"
        "@@ -1 +1,2 @@\n"
        " def ok():\n"
        "+    return 42\n"
    )
    gzipped_diff = gzip.compress(raw_diff.encode("utf-8"))
    gzipped_406 = gzip.compress(b'{"message": "Diff exceeded maximum lines"}')
    cfg_b64 = base64.b64encode(b"min_debt_score: 88\n").decode("ascii")
    seen_config_refs: list[str] = []
    mode = "gzip_200"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/gz/pulls/14":
            if "vnd.github.diff" in request.headers.get("accept", ""):
                if mode == "gzip_200":
                    return httpx.Response(
                        200,
                        headers={"Content-Encoding": "gzip", "Content-Type": "text/plain"},
                        content=gzipped_diff,
                    )
                return httpx.Response(
                    406,
                    headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
                    content=gzipped_406,
                )
            return httpx.Response(
                200,
                json={
                    "title": "PR targeting non-default feature branch",
                    "state": "open",
                    "base": {
                        "ref": "feat/untrusted-base",
                        "repo": {"default_branch": "production"},
                    },
                    "head": {"ref": "feat/child", "sha": "fedcba987654"},
                },
            )
        if request.url.path == "/repos/acme/gz/contents/.codesight.yaml":
            seen_config_refs.append(request.url.params.get("ref", ""))
            return httpx.Response(
                200,
                json={"type": "file", "size": 32, "encoding": "base64", "content": cfg_b64},
            )
        if request.url.path == "/repos/acme/gz/pulls/14/files":
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "src/service.py",
                        "status": "modified",
                        "sha": "1111222233334444555566667777888899990000",
                        "changes": 1,
                        "patch": "@@ -1 +1,2 @@\n def ok():\n+    return 42\n",
                    }
                ],
            )
        return httpx.Response(404)

    pr_ref = parse_github_pr_url("https://github.com/acme/gz/pull/14")
    settings = Settings(github_app_id=None, github_private_key=None, github_token=None)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        bundle_gz = await fetch_pull_request_dry_run(pr_ref, settings=settings, http_client=client)
        assert bundle_gz.diff_source == "diff"
        assert bundle_gz.repo_config.min_debt_score == 88
        assert seen_config_refs == ["production"]
        kept = bundle_gz.parsed_diff.get_file("src/service.py")
        assert kept is not None and kept.valid_commentable_lines == {1, 2}

        mode = "gzip_406"
        bundle_406 = await fetch_pull_request_dry_run(pr_ref, settings=settings, http_client=client)
        assert bundle_406.diff_source == "files_api"
        kept_fb = bundle_406.parsed_diff.get_file("src/service.py")
        assert kept_fb is not None
        assert kept_fb.blob_sha == "1111222233334444555566667777888899990000"


@pytest.mark.asyncio
async def test_cli_fetch_optional_repo_config_logs_warning_on_fallback() -> None:
    from codesight.cli.commands.review import _fetch_optional_repo_config
    from codesight.config_reader.repo_config import RepoConfig

    def _invalid_b64_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/badcfg/contents/.codesight.yaml":
            return httpx.Response(
                200,
                json={"type": "file", "size": 8, "encoding": "base64", "content": "!!!bad!!!"},
            )
        return httpx.Response(404)

    def _redirect_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/evil/contents/.codesight.yaml":
            return httpx.Response(302, headers={"Location": "https://evil.example/cfg"})
        return httpx.Response(404)

    with structlog.testing.capture_logs() as logs_bad:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_invalid_b64_handler)) as client:
            cfg_bad = await _fetch_optional_repo_config(
                client,
                api_base="https://api.github.com",
                slug="acme/badcfg",
                base_ref="main",
                headers={},
            )
    assert cfg_bad == RepoConfig()
    assert any(
        entry.get("event") == "repo_config_invalid_fallback"
        and entry.get("reason") == "invalid_base64"
        for entry in logs_bad
    )

    with structlog.testing.capture_logs() as logs_redir:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_redirect_handler)) as client:
            cfg_redir = await _fetch_optional_repo_config(
                client,
                api_base="https://api.github.com",
                slug="acme/evil",
                base_ref="main",
                headers={},
            )
    assert cfg_redir == RepoConfig()
    assert any(
        entry.get("event") == "cli_repo_config_fetch_fallback"
        and entry.get("repo") == "acme/evil"
        and "cross-origin redirect" in str(entry.get("reason", "")).lower()
        for entry in logs_redir
    )


def test_build_cli_console_and_render_reports_survive_cp1252_stdout() -> None:
    cp1252_stream = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
    utf8_stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="strict")

    build_cli_console(cp1252_stream)
    build_cli_console(utf8_stream)
    assert cp1252_stream.errors == "replace"
    assert utf8_stream.errors == "strict"

    parsed_diff = SmartDiffParser().parse_diff(
        "diff --git a/src/app.py b/src/app.py\n"
        "--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1,2 @@\n def ok():\n+    return 1\n"
    )
    pr_ref = parse_github_pr_url("https://github.com/acme/app/pull/7")
    dry_bundle = PRDryRunBundle(
        pr_ref=pr_ref,
        title="PR — ⚡ ✅",
        state="open",
        base_ref="main",
        head_ref="feat/unicode",
        head_sha="abc123def456",
        repo_config=RepoConfig(),
        parsed_diff=parsed_diff,
        diff_source="diff",
        elapsed_ms=12.0,
    )
    finding = VerifiedFinding(
        candidate_id="c1",
        role="security_auditor",
        batch_index=0,
        file_path="src/app.py",
        start_line=2,
        end_line=2,
        severity="WARNING",
        category="input_validation",
        title="Unsafe input — ΔCC ⚡",
        evidence="return 1",
        confidence=0.95,
        rationale="Verified issue",
    )
    ai_result = PRReviewExecutionResult(
        parsed_diff=parsed_diff,
        verified_findings=(finding,),
        inline_drafts=(),
        info_findings=(),
        breakdown=DebtScoreBreakdown(
            score=90,
            weighted_findings_penalty=9.5,
            complexity_penalty=0.0,
            untested_penalty=0.0,
            critical_count=0,
            warning_count=1,
            info_count=0,
        ),
        gate=SmartGateDecision(
            passed=True,
            review_event="COMMENT",
            check_conclusion="success",
            reasons=(),
            min_debt_score=70,
            debt_score=90,
            critical_count=0,
        ),
        summary_markdown="## Summary\nMetrics: ΔCC ⚡ 🤖 ✅ ⚠️ — done",
        cache_hits=0,
        cache_misses=1,
        tokens_saved_pct=50.0,
        latency_ms=120,
        after_sources_by_file={},
        llm_calls=2,
        trace_id="cli-test",
    )
    ai_bundle = CLIAIReviewBundle(
        pr_bundle=dry_bundle,
        ai_result=ai_result,
        warnings=("Warning — ⚠️ fallback",),
        publish_skipped_reason="skipped (--no-publish)",
    )

    dry_buf = io.BytesIO()
    dry_raw_stream = io.TextIOWrapper(dry_buf, encoding="cp1252", errors="strict")
    render_dry_run_report(Console(file=dry_raw_stream, width=100), dry_bundle)
    dry_raw_stream.flush()
    assert "acme/app#7" in dry_buf.getvalue().decode("cp1252")

    ai_buf = io.BytesIO()
    ai_raw_stream = io.TextIOWrapper(ai_buf, encoding="cp1252", errors="strict")
    render_ai_review_report(Console(file=ai_raw_stream, width=100), ai_bundle)
    ai_raw_stream.flush()
    rendered_ai = ai_buf.getvalue().decode("cp1252")
    assert "acme/app#7" in rendered_ai
    assert "Metrics:" in rendered_ai


@pytest.mark.asyncio
async def test_run_cli_ai_review_clears_qdrant_when_embedder_init_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pr_ref = parse_github_pr_url("https://github.com/acme/rag-fail/pull/15")
    parsed_diff = SmartDiffParser().parse_diff(
        "diff --git a/src/app.py b/src/app.py\n"
        "--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1,2 @@\n def ok():\n+    return 1\n"
    )
    fake_pr_bundle = PRDryRunBundle(
        pr_ref=pr_ref,
        title="Test RAG init failure",
        state="open",
        base_ref="main",
        head_ref="feat/rag",
        head_sha="a" * 40,
        repo_config=RepoConfig(),
        parsed_diff=parsed_diff,
        diff_source="diff",
        elapsed_ms=5.0,
        base_sha="b" * 40,
        github_repo_id=42,
        default_branch="main",
    )

    async def _fake_fetch(*_args: Any, **_kwargs: Any) -> PRDryRunBundle:
        return fake_pr_bundle

    class _FakePRClient:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def enrich_missing_blob_shas(
            self,
            _slug: str,
            _pr_number: int,
            diff: Any,
        ) -> Any:
            return diff

    class _FakeQdrantClient:
        async def collection_exists(self, _name: str) -> bool:
            return True

    store_closed = False

    class _FakeQdrantStore:
        def __init__(self, **_kwargs: Any) -> None:
            self.client = _FakeQdrantClient()

        async def aclose(self) -> None:
            nonlocal store_closed
            store_closed = True

    def _failing_embedder(**_kwargs: Any) -> Any:
        raise RuntimeError("embedder fail")

    captured_execute_kwargs: dict[str, Any] = {}

    async def _fake_execute_ai_pr_review(**kwargs: Any) -> PRReviewExecutionResult:
        captured_execute_kwargs.update(kwargs)
        return PRReviewExecutionResult(
            parsed_diff=parsed_diff,
            verified_findings=(),
            inline_drafts=(),
            info_findings=(),
            breakdown=DebtScoreBreakdown(
                score=100,
                weighted_findings_penalty=0.0,
                complexity_penalty=0.0,
                untested_penalty=0.0,
                critical_count=0,
                warning_count=0,
                info_count=0,
            ),
            gate=SmartGateDecision(
                passed=True,
                review_event="COMMENT",
                check_conclusion="success",
                reasons=(),
                min_debt_score=70,
                debt_score=100,
                critical_count=0,
            ),
            summary_markdown="Clean",
            cache_hits=0,
            cache_misses=1,
            tokens_saved_pct=50.0,
            latency_ms=10,
            after_sources_by_file={},
            llm_calls=1,
            trace_id="cli-test",
        )

    class _NoopRedis:
        async def ping(self) -> bool:
            return True

        async def aclose(self) -> None:
            return None

    class _FakeSession:
        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def rollback(self) -> None:
            return None

    async def _fake_upsert_repository(*_args: Any, **_kwargs: Any) -> Any:
        return type("_RepoRow", (), {"id": uuid.uuid4()})()

    async def _fake_persist_pr_review_result(*_args: Any, **_kwargs: Any) -> uuid.UUID:
        return uuid.uuid4()

    monkeypatch.setattr("codesight.cli.commands.review.fetch_pull_request_dry_run", _fake_fetch)
    monkeypatch.setattr("codesight.cli.commands.review.GitHubPullRequestClient", _FakePRClient)
    monkeypatch.setattr("codesight.cli.commands.review.QdrantZeroCodeStore", _FakeQdrantStore)
    monkeypatch.setattr("codesight.cli.commands.review.GeminiEmbedder", _failing_embedder)
    monkeypatch.setattr(
        "codesight.cli.commands.review.execute_ai_pr_review",
        _fake_execute_ai_pr_review,
    )
    monkeypatch.setattr("codesight.cli.commands.review.upsert_repository", _fake_upsert_repository)
    monkeypatch.setattr(
        "codesight.cli.commands.review.persist_pr_review_result",
        _fake_persist_pr_review_result,
    )

    settings = Settings(
        _env_file=None,
        gemini_api_key=SecretStr("AIzaFakeKey1234567890"),
        github_token=None,
        github_app_id=None,
        github_private_key=None,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200))
    ) as c:
        bundle = await run_cli_ai_review(
            pr_ref,
            settings=settings,
            publish=False,
            http_client=c,
            redis_client=_NoopRedis(),  # type: ignore[arg-type]
            session_factory=lambda: _FakeSession(),  # type: ignore[arg-type]
        )

    assert captured_execute_kwargs["qdrant_store"] is None
    assert captured_execute_kwargs["embedder"] is None
    assert captured_execute_kwargs["rag_degraded"] is True
    assert store_closed is True
    assert any("Qdrant RAG unavailable" in w for w in bundle.warnings)


@pytest.mark.asyncio
async def test_fetch_pull_request_dry_run_preserves_401_403_auth_error_on_private_repo() -> None:
    pr_ref = parse_github_pr_url("https://github.com/acme/private-repo/pull/19")
    pat_settings = Settings(
        _env_file=None,
        github_app_id=None,
        github_private_key=None,
        github_token=SecretStr("ghp_expired_token"),
    )

    def make_handler(auth_failure_status: int) -> Any:
        def handler(request: httpx.Request) -> httpx.Response:
            has_auth = "authorization" in request.headers
            if request.url.path == "/repos/acme/private-repo/pulls/19":
                if has_auth:
                    return httpx.Response(auth_failure_status, json={"message": "Bad credentials"})
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(404)

        return handler

    # 1. Private repo: 401 with token -> 404 without token must report HTTP 401 + GITHUB_TOKEN
    async with httpx.AsyncClient(transport=httpx.MockTransport(make_handler(401))) as client:
        with pytest.raises(CLIReviewError) as exc_401:
            await fetch_pull_request_dry_run(pr_ref, settings=pat_settings, http_client=client)
    msg_401 = str(exc_401.value)
    assert "401" in msg_401
    assert "GITHUB_TOKEN" in msg_401
    assert "not found on GitHub (HTTP 404)" not in msg_401

    # 2. Private repo: non-rate-limit 403 -> 404 without token must report HTTP 403
    async with httpx.AsyncClient(transport=httpx.MockTransport(make_handler(403))) as client:
        with pytest.raises(CLIReviewError) as exc_403:
            await fetch_pull_request_dry_run(pr_ref, settings=pat_settings, http_client=client)
    assert "403" in str(exc_403.value)
    assert "GITHUB_TOKEN" in str(exc_403.value)

    # 3. Public repo: 401 with stale token -> 200 without token still succeeds
    def public_fallback_handler(request: httpx.Request) -> httpx.Response:
        if "authorization" in request.headers:
            return httpx.Response(401, json={"message": "Bad credentials"})
        if request.url.path == "/repos/acme/private-repo/pulls/19":
            if "vnd.github.diff" in request.headers.get("accept", ""):
                return httpx.Response(
                    200,
                    text=(
                        "diff --git a/src/a.py b/src/a.py\n"
                        "--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1,2 @@\n def ok():\n+    return 1\n"
                    ),
                )
            return httpx.Response(
                200,
                json={
                    "title": "Public PR",
                    "state": "open",
                    "base": {"ref": "main"},
                    "head": {"ref": "feat/pub", "sha": "1234567890ab"},
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(public_fallback_handler)) as client:
        pub_bundle = await fetch_pull_request_dry_run(
            pr_ref, settings=pat_settings, http_client=client
        )
    assert pub_bundle.title == "Public PR"
    assert pub_bundle.parsed_diff.metrics.kept_files == 1
