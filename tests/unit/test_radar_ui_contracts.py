"""Unit contract tests for Radar UI security headers, CSP/SRI, filters, and accessibility."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from codesight.api.main import create_app
from codesight.api.routes.radar import (
    RadarBenchmarkOverlay,
    RadarHotspotItem,
    RadarMetricsResponse,
    RadarRecentPRItem,
    RadarSummaryKPIs,
    RadarTrendPoint,
)
from codesight.core.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]
RADAR_TEMPLATE_PATH = REPO_ROOT / "src" / "codesight" / "api" / "templates" / "radar.html"
RADAR_JS_PATH = REPO_ROOT / "src" / "codesight" / "api" / "static" / "radar.js"
EXPECTED_CHARTJS_SRI = "sha384-vsrfeLOOY6KuIYKDlmVH5UiBmgIdB1oEf7p01YgWHuqmOHfZr374+odEv96n9tNC"


def _sample_metrics(
    *,
    repo: str | None = None,
    days: int | None = None,
    available_repos: list[str] | None = None,
) -> RadarMetricsResponse:
    return RadarMetricsResponse(
        filters_repo=repo.strip() if isinstance(repo, str) and repo.strip() else None,
        filters_days=days,
        available_repos=(
            available_repos if available_repos is not None else ["Tieens-04/CodeSight-AI"]
        ),
        kpis=RadarSummaryKPIs(
            total_reviews=2,
            avg_debt_score=86.5,
            acceptance_rate_pct=75.0,
            accepted_suggestions=3,
            evaluated_suggestions=4,
            avg_latency_ms=14200.0,
            avg_tokens_saved_pct=54.3,
        ),
        trend=[
            RadarTrendPoint(
                pr_review_id="rev-1",
                repo_full_name="Tieens-04/CodeSight-AI",
                pr_number=21,
                debt_score=85,
                critical_count=0,
                warning_count=1,
                info_count=1,
                created_at="2026-12-01T10:00:00Z",
            )
        ],
        hotspots=[
            RadarHotspotItem(
                repo_full_name="Tieens-04/CodeSight-AI",
                file_path="src/db.py",
                finding_count=3,
                critical_count=1,
                warning_count=1,
                info_count=1,
                accepted_count=2,
                evaluated_count=3,
                latest_pr_url="https://github.com/Tieens-04/CodeSight-AI/pull/21",
                latest_trace_url="https://cloud.langfuse.com/project/p1/traces/t1",
            )
        ],
        recent_prs=[
            RadarRecentPRItem(
                pr_review_id="rev-1",
                repo_full_name="Tieens-04/CodeSight-AI",
                pr_number=21,
                head_sha="deadbeef1234567",
                debt_score=85,
                critical_count=0,
                warning_count=1,
                info_count=1,
                tokens_saved_pct=54.3,
                latency_ms=14200,
                trace_id="t1",
                pr_url="https://github.com/Tieens-04/CodeSight-AI/pull/21",
                langfuse_url=None,
                created_at="2026-12-01T10:00:00Z",
            )
        ],
        benchmark=RadarBenchmarkOverlay(
            run_id="2026-12-01T08:42:37Z",
            mode="live",
            golden_pr_count=24,
            precision=0.8947,
            recall=0.85,
            f1=0.8718,
            suggestion_syntax_pass_rate=1.0,
            token_reduction=0.5647,
            avg_e2e_latency_seconds=19.69,
        ),
    )


@pytest.mark.asyncio
async def test_radar_csp_sri_security_headers_and_static_assets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_query(
        session_factory: Any,
        settings: Settings,
        *,
        repo: str | None,
        days: int | None,
    ) -> RadarMetricsResponse:
        del session_factory, settings
        return _sample_metrics(repo=repo, days=days)

    monkeypatch.setattr("codesight.api.routes.radar._query_radar_metrics", _fake_query)
    app = create_app(settings=Settings(_env_file=None), session_factory=object())  # type: ignore[arg-type]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp = await client.get("/radar")
        css_resp = await client.get("/static/radar.css")
        js_resp = await client.get("/static/radar.js")

    assert resp.status_code == 200
    html = resp.text

    assert "cdn.tailwindcss.com" not in html
    assert 'href="/static/radar.css"' in html
    assert 'src="/static/radar.js"' in html
    assert f'integrity="{EXPECTED_CHARTJS_SRI}"' in html
    assert 'crossorigin="anonymous"' in html

    scripts = re.findall(
        r"<script\b([^>]*)>(.*?)</script>",
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert len(scripts) == 3
    for attrs, body in scripts:
        if 'id="radar-initial-data"' in attrs:
            assert 'type="application/json"' in attrs
        else:
            assert "src=" in attrs
            assert body.strip() == ""

    csp = resp.headers["content-security-policy"]
    assert "default-src 'self'" in csp
    assert "script-src 'self' https://cdn.jsdelivr.net" in csp
    assert "style-src 'self'" in csp
    assert "object-src 'none'" in csp
    assert "base-uri 'none'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "'unsafe-inline'" not in csp
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["x-frame-options"] == "DENY"

    assert css_resp.status_code == 200
    assert "text/css" in css_resp.headers["content-type"]
    assert js_resp.status_code == 200
    assert "javascript" in js_resp.headers["content-type"]


@pytest.mark.asyncio
async def test_radar_ssr_custom_filters_error_banner_and_a11y_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_query(
        session_factory: Any,
        settings: Settings,
        *,
        repo: str | None,
        days: int | None,
    ) -> RadarMetricsResponse:
        del session_factory, settings
        return _sample_metrics(
            repo=repo,
            days=days,
            available_repos=["Tieens-04/CodeSight-AI"],
        )

    monkeypatch.setattr("codesight.api.routes.radar._query_radar_metrics", _fake_query)
    app = create_app(settings=Settings(_env_file=None), session_factory=object())  # type: ignore[arg-type]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp = await client.get(
            "/radar",
            params={"days": "14", "repo": "acme/new-repo"},
        )

    assert resp.status_code == 200
    html = resp.text

    # A01-24: Custom SSR filters + accessible error banner
    assert '<option value="14" selected>Last 14 days</option>' in html
    assert '<option value="acme/new-repo" selected>acme/new-repo</option>' in html
    assert re.search(
        r'<div[^>]*id="radar-error"[^>]*role="alert"[^>]*aria-live="polite"',
        html,
    )

    # A01-25: Semantic landmarks, table headers, chart role, decorative icon & WCAG AA contrast
    assert "<main" in html and "</main>" in html
    th_tags = re.findall(r"<th\b[^>]*>", html, flags=re.IGNORECASE)
    assert len(th_tags) == 10
    assert all('scope="col"' in tag for tag in th_tags)
    assert re.search(r'<canvas[^>]*id="debt-trend-chart"[^>]*role="img"', html)
    assert re.search(r'<span[^>]*bg-emerald-400[^>]*aria-hidden="true"', html)

    template_src = RADAR_TEMPLATE_PATH.read_text(encoding="utf-8")
    js_src = RADAR_JS_PATH.read_text(encoding="utf-8")
    for text_blob in (template_src, js_src):
        assert "text-slate-500" not in text_blob
        assert "text-slate-600" not in text_blob

    assert "AbortController" in js_src
    assert "requestSeq" in js_src
    assert "AbortError" in js_src
    assert "radar-error" in js_src
