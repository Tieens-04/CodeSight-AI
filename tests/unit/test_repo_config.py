"""Unit tests for .codesight.yaml RepoConfig schema, config_hash, and GitHub Contents loader."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path

import httpx
import pytest
import structlog
import yaml
from pydantic import SecretStr

from codesight.config_reader.repo_config import (
    MAX_REPO_CONFIG_BYTES,
    RepoConfig,
    RepoConfigLoader,
    parse_repo_config_yaml,
)
from codesight.core.config import Settings
from codesight.core.errors import RateLimitTaskError, RetryableTaskError
from codesight.core.logging import configure_logging
from codesight.core.yaml_loader import NoAliasSafeLoader
from codesight.vcs.github_auth import GitHubAuthError, GitHubAuthProvider


def test_parse_valid_empty_unknown_keys_and_deterministic_config_hash() -> None:
    stream = io.StringIO()
    configure_logging(level="INFO", service_name="test-repo-config", stream=stream)

    default_cfg = parse_repo_config_yaml("# comment-only empty config\n")
    assert default_cfg == RepoConfig()
    assert len(default_cfg.config_hash) == 16
    assert default_cfg.config_hash == RepoConfig().config_hash

    cfg = parse_repo_config_yaml(
        """
        min_debt_score: 75
        review_action: request_changes
        ignore_paths:
          - 'generated\\**'
          - 'docs/*.md'
        custom_rules: '  Enforce repository pattern.  '
        unknown_future_key: 123
        """
    )
    assert cfg.min_debt_score == 75
    assert cfg.review_action == "REQUEST_CHANGES"
    assert cfg.ignore_paths == ("generated/**", "docs/*.md")
    assert cfg.custom_rules == "Enforce repository pattern."
    assert cfg.config_hash != default_cfg.config_hash

    logs = [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]
    assert any(
        entry["event"] == "repo_config_unknown_keys_ignored"
        and entry["unknown_keys"] == ["unknown_future_key"]
        for entry in logs
    )


@pytest.mark.parametrize(
    "bad_yaml",
    [
        "min_debt_score: [unclosed",
        "- list_root_not_dict",
        "min_debt_score: true",
        "min_debt_score: -1",
        "min_debt_score: 105",
        "review_action: APPROVE",
        "ignore_paths: 'not-a-list'",
        "ignore_paths: ['']",
        'ignore_paths: ["bad\\x00glob"]',
        "ignore_paths:\n" + "".join(f"  - 'p{i}.py'\n" for i in range(101)),
        f"custom_rules: '{'x' * 4001}'",
        b"x" * (MAX_REPO_CONFIG_BYTES + 1),
    ],
)
def test_invalid_yaml_or_schema_falls_back_atomically_without_logging_raw_content(
    bad_yaml: str | bytes,
) -> None:
    stream = io.StringIO()
    configure_logging(level="WARNING", service_name="test-repo-config", stream=stream)
    sentinel = "SUPER_SECRET_INLINE_SNIPPET_DO_NOT_LOG"
    payload = (
        f"min_debt_score: [broken # {sentinel}"
        if isinstance(bad_yaml, str) and "[unclosed" in bad_yaml
        else bad_yaml
    )
    cfg = parse_repo_config_yaml(payload)
    assert cfg == RepoConfig()
    raw_logs = stream.getvalue()
    assert "repo_config_invalid_fallback" in raw_logs
    assert sentinel not in raw_logs


@pytest.mark.asyncio
async def test_loader_trusts_default_branch_falls_back_yml_and_handles_malformed_blobs() -> None:
    requested_urls: list[str] = []
    yml_raw = b"min_debt_score: 82\nreview_action: REQUEST_CHANGES\n"
    yml_b64 = base64.b64encode(yml_raw).decode("ascii")

    def _handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        path = request.url.path
        if path.endswith("/org/yml-repo/contents/.codesight.yaml"):
            return httpx.Response(404, json={"message": "Not Found"})
        if path.endswith("/org/yml-repo/contents/.codesight.yml"):
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "size": len(yml_raw),
                    "encoding": "base64",
                    "content": yml_b64,
                },
            )
        if path.endswith("/org/missing/contents/.codesight.yaml") or path.endswith(
            "/org/missing/contents/.codesight.yml"
        ):
            return httpx.Response(404, json={"message": "Not Found"})
        if path.endswith("/org/dir-entry/contents/.codesight.yaml"):
            return httpx.Response(200, json={"type": "dir", "size": 0})
        if path.endswith("/org/oversize/contents/.codesight.yaml"):
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "size": MAX_REPO_CONFIG_BYTES + 10,
                    "encoding": "base64",
                    "content": "",
                },
            )
        if path.endswith("/org/bad-b64/contents/.codesight.yaml"):
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "size": 10,
                    "encoding": "base64",
                    "content": "%%%not-base64%%%",
                },
            )
        return httpx.Response(404, json={"message": "Not Found"})

    settings = Settings(_env_file=None, github_token=SecretStr("ghp_test_token"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http:
        auth = GitHubAuthProvider(settings, http_client=http)
        loader = RepoConfigLoader(auth, http_client=http)

        # Default branch ("develop") used when ref is omitted; .codesight.yml fallback works
        loaded = await loader.load("org/yml-repo", default_branch="develop")
        assert loaded.min_debt_score == 82
        assert loaded.review_action == "REQUEST_CHANGES"
        assert all("ref=develop" in u for u in requested_urls[:2])

        # Explicit ref override for CLI debugging
        await loader.load("org/missing", default_branch="main", ref="feat/custom-ref")
        assert any("ref=feat%2Fcustom-ref" in u for u in requested_urls)

        # Missing / dir / oversize / corrupt Base64 all return RepoConfig() safely
        assert await loader.load("org/missing", default_branch="main") == RepoConfig()
        assert await loader.load("org/dir-entry") == RepoConfig()
        assert await loader.load("org/oversize") == RepoConfig()
        assert await loader.load("org/bad-b64") == RepoConfig()


@pytest.mark.asyncio
async def test_loader_propagates_429_secondary_403_5xx_timeout_and_auth_errors() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/org/rl-429/contents/.codesight.yaml"):
            return httpx.Response(429, headers={"Retry-After": "9"}, json={"message": "too many"})
        if path.endswith("/org/rl-403/contents/.codesight.yaml"):
            return httpx.Response(403, headers={"Retry-After": "14"}, json={"message": "secondary"})
        if path.endswith("/org/rl-rem0/contents/.codesight.yaml"):
            return httpx.Response(
                403,
                headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "9999999999"},
                json={"message": "primary exhausted"},
            )
        if path.endswith("/org/forbidden/contents/.codesight.yaml"):
            return httpx.Response(403, json={"message": "Resource not accessible by integration"})
        if path.endswith("/org/unauth/contents/.codesight.yaml"):
            return httpx.Response(401, json={"message": "Bad credentials"})
        if path.endswith("/org/timeout/contents/.codesight.yaml"):
            raise httpx.ReadTimeout("github timed out", request=request)
        return httpx.Response(502, json={"message": "Bad Gateway"})

    settings = Settings(_env_file=None, github_token=SecretStr("ghp_test_token"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http:
        auth = GitHubAuthProvider(settings, http_client=http)
        loader = RepoConfigLoader(auth, http_client=http)

        with pytest.raises(RateLimitTaskError) as e429:
            await loader.load("org/rl-429")
        assert e429.value.retry_after_seconds == 9.0

        with pytest.raises(RateLimitTaskError) as e403:
            await loader.load("org/rl-403")
        assert e403.value.retry_after_seconds == 14.0

        with pytest.raises(RateLimitTaskError) as erem:
            await loader.load("org/rl-rem0")
        assert erem.value.retry_after_seconds == 60.0

        with pytest.raises(GitHubAuthError) as auth_403:
            await loader.load("org/forbidden")
        assert auth_403.value.status_code == 403

        with pytest.raises(GitHubAuthError) as auth_401:
            await loader.load("org/unauth")
        assert auth_401.value.status_code == 401

        with pytest.raises(RetryableTaskError):
            await loader.load("org/timeout")

        with pytest.raises(RetryableTaskError):
            await loader.load("org/server-down")


def test_partial_invalid_fields_preserve_valid_sibling_settings() -> None:
    stream = io.StringIO()
    configure_logging(level="WARNING", service_name="test-repo-config", stream=stream)
    secret_comment = "DO_NOT_LEAK_SIBLING_TEST_RAW_YAML"
    cfg = parse_repo_config_yaml(
        f"""
        # {secret_comment}
        min_debt_score: 999
        review_action: request_changes
        ignore_paths:
          - "vendor/**"
        custom_rules: "Use AsyncSession."
        """,
        source=".codesight.yaml",
    )
    assert cfg.min_debt_score == 60
    assert cfg.review_action == "REQUEST_CHANGES"
    assert cfg.ignore_paths == ("vendor/**",)
    assert cfg.custom_rules == "Use AsyncSession."

    logs = [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]
    assert any(
        entry["event"] == "repo_config_invalid_fallback"
        and entry["reason"] == "validation_error"
        and entry["invalid_fields"] == ["min_debt_score"]
        for entry in logs
    )
    assert secret_comment not in stream.getvalue()


def test_example_codesight_yaml_parses_cleanly() -> None:
    example_bytes = Path(".codesight.example.yaml").read_bytes()
    parsed = parse_repo_config_yaml(example_bytes, source=".codesight.example.yaml")
    assert 0 <= parsed.min_debt_score <= 100


@pytest.mark.parametrize("bad_glob", ["[z-a].py", "/", "./"])
def test_invalid_glob_syntax_in_ignore_paths_rejected_and_salvages_siblings(
    bad_glob: str,
) -> None:
    with pytest.raises(ValueError):
        RepoConfig(ignore_paths=(bad_glob,))

    stream = io.StringIO()
    configure_logging(level="WARNING", service_name="test-repo-config-glob", stream=stream)
    cfg = parse_repo_config_yaml(
        f"min_debt_score: 75\nignore_paths:\n  - '{bad_glob}'\n",
        source=".codesight.yaml",
    )
    assert cfg.min_debt_score == 75
    assert cfg.ignore_paths == ()
    raw_logs = stream.getvalue()
    assert bad_glob not in raw_logs
    logs = [json.loads(line) for line in raw_logs.splitlines() if line.strip()]
    assert any(
        entry["event"] == "repo_config_invalid_fallback"
        and entry["invalid_fields"] == ["ignore_paths"]
        for entry in logs
    )


@pytest.mark.asyncio
async def test_yaml_alias_bomb_rejected_and_same_origin_redirect_handled() -> None:
    billion_laughs = "a: &a ['x', 'x', 'x', 'x']\nb: &b [*a, *a, *a, *a]\nignore_paths: *b\n"
    cfg = parse_repo_config_yaml(billion_laughs, source=".codesight.yaml")
    assert cfg == RepoConfig()

    ok_b64 = base64.b64encode(b"min_debt_score: 91\n").decode("ascii")

    def _redirect_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/org/moved/contents/.codesight.yaml":
            return httpx.Response(
                301,
                headers={"Location": "/repositories/55/contents/.codesight.yaml?ref=main"},
            )
        if request.url.path == "/repositories/55/contents/.codesight.yaml":
            return httpx.Response(
                200,
                json={"type": "file", "size": 32, "encoding": "base64", "content": ok_b64},
            )
        if request.url.path == "/repos/org/evil/contents/.codesight.yaml":
            return httpx.Response(302, headers={"Location": "https://evil.example/cfg"})
        return httpx.Response(404)

    settings = Settings(_env_file=None, github_token=SecretStr("ghp_test_token"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(_redirect_handler)) as http:
        loader = RepoConfigLoader(GitHubAuthProvider(settings, http_client=http), http_client=http)
        moved_cfg = await loader.load("org/moved")
        assert moved_cfg.min_debt_score == 91
        evil_cfg = await loader.load("org/evil")
        assert evil_cfg == RepoConfig()


def test_repo_config_source_globs_optional_and_hash_compatible() -> None:
    base_hash = RepoConfig().config_hash
    explicit_none = RepoConfig(source_globs=None)
    assert explicit_none.config_hash == base_hash

    custom = parse_repo_config_yaml("source_globs:\n  - 'services/**'\n")
    assert custom.source_globs == ("services/**",)
    assert custom.config_hash != base_hash


def test_shared_http_and_validation_helpers_and_decode_repo_config_response() -> None:
    from codesight.config_reader.repo_config import decode_github_repo_config_response
    from codesight.core.errors import validate_positive_int as core_validate_positive_int
    from codesight.rag.models import validate_positive_int as rag_validate_positive_int
    from codesight.vcs._http import (
        GITHUB_ACCEPT_HEADER,
        GITHUB_API_VERSION,
        public_github_headers,
        raise_for_github_status,
    )
    from codesight.vcs._http import (
        validate_positive_int as http_validate_positive_int,
    )

    assert core_validate_positive_int is http_validate_positive_int is rag_validate_positive_int
    assert core_validate_positive_int(5, name="limit", maximum=10) == 5
    with pytest.raises(ValueError, match="<= 10"):
        core_validate_positive_int(11, name="limit", maximum=10)
    with pytest.raises(ValueError, match="positive integer"):
        core_validate_positive_int(True, name="limit")

    pub_headers = public_github_headers()
    assert pub_headers["Accept"] == GITHUB_ACCEPT_HEADER
    assert pub_headers["X-GitHub-Api-Version"] == GITHUB_API_VERSION
    assert pub_headers["User-Agent"].startswith("codesight-ai/")

    test_logger = structlog.get_logger("test.shared_http")
    with structlog.testing.capture_logs() as http_logs:
        raise_for_github_status(
            200,
            httpx.Headers({}),
            slug="org/repo",
            context="PR #1",
            auth_error_factory=lambda msg, code: GitHubAuthError(msg, status_code=code),
            http_error_factory=lambda msg, code: RuntimeError(f"{code}:{msg}"),
            log_prefix="test_client",
            logger_obj=test_logger,
        )
        with pytest.raises(RateLimitTaskError) as rl_info:
            raise_for_github_status(
                429,
                httpx.Headers({"Retry-After": "12"}),
                slug="org/repo",
                context="PR #1",
                auth_error_factory=lambda msg, code: GitHubAuthError(msg, status_code=code),
                http_error_factory=lambda msg, code: RuntimeError(f"{code}:{msg}"),
                log_prefix="test_client",
                logger_obj=test_logger,
            )
        assert rl_info.value.retry_after_seconds == 12.0

        with pytest.raises(GitHubAuthError):
            raise_for_github_status(
                401,
                httpx.Headers({}),
                slug="org/repo",
                context="PR #1",
                auth_error_factory=lambda msg, code: GitHubAuthError(msg, status_code=code),
                http_error_factory=lambda msg, code: RuntimeError(f"{code}:{msg}"),
                log_prefix="test_client",
                logger_obj=test_logger,
            )
        with pytest.raises(RetryableTaskError):
            raise_for_github_status(
                502,
                httpx.Headers({}),
                slug="org/repo",
                context="PR #1",
                auth_error_factory=lambda msg, code: GitHubAuthError(msg, status_code=code),
                http_error_factory=lambda msg, code: RuntimeError(f"{code}:{msg}"),
                log_prefix="test_client",
                logger_obj=test_logger,
            )
        with pytest.raises(RuntimeError, match="HTTP 422"):
            raise_for_github_status(
                422,
                httpx.Headers({}),
                slug="org/repo",
                context="PR #1",
                auth_error_factory=lambda msg, code: GitHubAuthError(msg, status_code=code),
                http_error_factory=lambda msg, code: RuntimeError(f"{code}:{msg}"),
                log_prefix="test_client",
                logger_obj=test_logger,
            )

    assert [entry["event"] for entry in http_logs] == [
        "test_client_rate_limited",
        "test_client_auth_error",
        "test_client_server_error",
        "test_client_http_error",
    ]

    with structlog.testing.capture_logs() as cfg_logs:
        assert (
            decode_github_repo_config_response(
                httpx.Response(404),
                filename=".codesight.yaml",
            )
            is None
        )
        assert (
            decode_github_repo_config_response(
                httpx.Response(200, content=b"not-json"),
                filename=".codesight.yaml",
            )
            == RepoConfig()
        )
        assert (
            decode_github_repo_config_response(
                httpx.Response(200, json={"type": "dir"}),
                filename=".codesight.yaml",
            )
            == RepoConfig()
        )
        assert (
            decode_github_repo_config_response(
                httpx.Response(
                    200,
                    json={"type": "file", "size": MAX_REPO_CONFIG_BYTES + 1, "encoding": "base64"},
                ),
                filename=".codesight.yaml",
            )
            == RepoConfig()
        )
        assert (
            decode_github_repo_config_response(
                httpx.Response(200, json={"type": "file", "size": 10, "encoding": "utf-8"}),
                filename=".codesight.yaml",
            )
            == RepoConfig()
        )
        assert (
            decode_github_repo_config_response(
                httpx.Response(
                    200,
                    json={"type": "file", "size": 10, "encoding": "base64", "content": "!!!"},
                ),
                filename=".codesight.yaml",
            )
            == RepoConfig()
        )
        ok_b64 = base64.b64encode(b"min_debt_score: 82\n").decode("ascii")
        parsed = decode_github_repo_config_response(
            httpx.Response(
                200,
                json={"type": "file", "size": 20, "encoding": "base64", "content": ok_b64},
            ),
            filename=".codesight.yaml",
            repo="org/repo",
        )
        assert parsed is not None
        assert parsed.min_debt_score == 82

    reasons = [e.get("reason") for e in cfg_logs if e["event"] == "repo_config_invalid_fallback"]
    assert reasons == [
        "invalid_json_envelope",
        "non_file_entry",
        "oversize",
        "unsupported_encoding",
        "invalid_base64",
    ]
    assert any(e["event"] == "repo_config_loaded" and e.get("repo") == "org/repo" for e in cfg_logs)


def test_yaml_depth_bomb_and_recursion_error_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    # Depth 33 exceeds MAX_YAML_DEPTH=32 and raises yaml.YAMLError (not RecursionError).
    with pytest.raises(yaml.YAMLError):
        yaml.load("[" * 33 + "]" * 33, Loader=NoAliasSafeLoader)

    for payload in ("[" * 2000 + "]" * 2000, "{" * 2000 + "}" * 2000):
        with pytest.raises(yaml.YAMLError):
            yaml.load(payload, Loader=NoAliasSafeLoader)
        assert parse_repo_config_yaml(payload, source=".codesight.yaml") == RepoConfig()

    # Valid nesting at depth <= 32 still parses cleanly.
    nested_ok = yaml.load("[" * 31 + "1" + "]" * 31, Loader=NoAliasSafeLoader)
    assert isinstance(nested_ok, list)
    assert parse_repo_config_yaml("min_debt_score: 77\n").min_debt_score == 77

    # Defense-in-depth: an unexpected RecursionError still falls back cleanly to RepoConfig().
    def _raise_recursion(*_args: object, **_kwargs: object) -> object:
        raise RecursionError("simulated stack exhaustion")

    monkeypatch.setattr("codesight.config_reader.repo_config.yaml.load", _raise_recursion)
    assert parse_repo_config_yaml("min_debt_score: 77\n") == RepoConfig()


@pytest.mark.asyncio
async def test_loader_refreshes_stale_401_token_once_and_stops_on_unchanged_pat() -> None:
    cfg_b64 = base64.b64encode(b"min_debt_score: 88\n").decode("ascii")

    class _RotatingAuth:
        def __init__(self, tokens: list[str]) -> None:
            self._tokens = list(tokens)
            self.invalidated_ids: list[int] = []
            self.invalidated_repos: list[str] = []

        async def get_auth_headers(
            self,
            *,
            installation_id: int | None = None,
            repo_full_name: str | None = None,
        ) -> dict[str, str]:
            del installation_id, repo_full_name
            tok = self._tokens.pop(0) if len(self._tokens) > 1 else self._tokens[0]
            return {"Authorization": f"Bearer {tok}"}

        async def invalidate_installation_token(self, installation_id: int) -> None:
            self.invalidated_ids.append(installation_id)

        async def invalidate_repo_installation_token(self, repo_full_name: str) -> None:
            self.invalidated_repos.append(repo_full_name)

    # 1. installation_id provided: 401 -> invalidate + refresh -> 200
    calls_1: list[str] = []

    def _handler_1(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.codesight.yaml"):
            calls_1.append(request.headers["Authorization"])
        if request.headers["Authorization"] == "Bearer stale_1":
            return httpx.Response(401, json={"message": "Bad credentials"})
        return httpx.Response(
            200,
            json={"type": "file", "size": 24, "encoding": "base64", "content": cfg_b64},
        )

    auth_1 = _RotatingAuth(["stale_1", "fresh_1"])
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler_1)) as http:
        loader_1 = RepoConfigLoader(auth_1, http_client=http)  # type: ignore[arg-type]
        cfg_1 = await loader_1.load("org/repo-one", installation_id=42)
    assert cfg_1.min_debt_score == 88
    assert auth_1.invalidated_ids == [42]
    assert calls_1 == ["Bearer stale_1", "Bearer fresh_1"]

    # 2. installation_id is None: 401 -> invalidate_repo_installation_token + refresh -> 200
    calls_2: list[str] = []

    def _handler_2(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.codesight.yaml"):
            calls_2.append(request.headers["Authorization"])
        if request.headers["Authorization"] == "Bearer stale_2":
            return httpx.Response(401, json={"message": "Bad credentials"})
        return httpx.Response(
            200,
            json={"type": "file", "size": 24, "encoding": "base64", "content": cfg_b64},
        )

    auth_2 = _RotatingAuth(["stale_2", "fresh_2"])
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler_2)) as http:
        loader_2 = RepoConfigLoader(auth_2, http_client=http)  # type: ignore[arg-type]
        cfg_2 = await loader_2.load("org/repo-two", installation_id=None)
    assert cfg_2.min_debt_score == 88
    assert auth_2.invalidated_repos == ["org/repo-two"]
    assert calls_2 == ["Bearer stale_2", "Bearer fresh_2"]

    # 3. 401 -> refresh -> 401 raises GitHubAuthError after 2 attempts
    calls_3: list[str] = []

    def _handler_3(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.codesight.yaml"):
            calls_3.append(request.headers["Authorization"])
        return httpx.Response(401, json={"message": "Still unauthorized"})

    auth_3 = _RotatingAuth(["stale_3", "fresh_3"])
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler_3)) as http:
        loader_3 = RepoConfigLoader(auth_3, http_client=http)  # type: ignore[arg-type]
        with pytest.raises(GitHubAuthError) as exc_3:
            await loader_3.load("org/repo-three", installation_id=77)
    assert exc_3.value.status_code == 401
    assert calls_3 == ["Bearer stale_3", "Bearer fresh_3"]

    # 4. Static PAT (unchanged token on refresh) does NOT retry HTTP unnecessarily
    pat_calls: list[str] = []

    def _pat_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.codesight.yaml"):
            pat_calls.append(request.headers["Authorization"])
        return httpx.Response(401, json={"message": "Bad credentials"})

    pat_auth = _RotatingAuth(["ghp_static_pat_only"])
    async with httpx.AsyncClient(transport=httpx.MockTransport(_pat_handler)) as http:
        loader_pat = RepoConfigLoader(pat_auth, http_client=http)  # type: ignore[arg-type]
        with pytest.raises(GitHubAuthError) as exc_pat:
            await loader_pat.load("org/repo-pat", installation_id=None)
    assert exc_pat.value.status_code == 401
    assert pat_calls == ["Bearer ghp_static_pat_only"]
