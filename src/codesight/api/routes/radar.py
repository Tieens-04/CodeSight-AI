"""Technical Debt Radar JSON metrics API and Dark Observability SSR dashboard."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import sqlalchemy as sa
import structlog
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, ValidationError
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from codesight.core.config import Settings, get_settings
from codesight.core.errors import DatabaseUnavailableError
from codesight.core.observability import build_langfuse_trace_url
from codesight.db.models import PRReview, Repository, ReviewFinding

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
_BENCHMARK_CACHE: dict[str, tuple[int, RadarBenchmarkOverlay | None]] = {}
_RADAR_SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' https://cdn.jsdelivr.net; "
        "style-src 'self'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}

logger = structlog.get_logger("codesight.api.radar")
router = APIRouter(tags=["radar"])
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


class RadarSummaryKPIs(BaseModel):
    """Top-level Radar KPI summary cards."""

    total_reviews: int
    avg_debt_score: float | None = None
    acceptance_rate_pct: float | None = None
    accepted_suggestions: int = 0
    evaluated_suggestions: int = 0
    avg_latency_ms: float | None = None
    avg_tokens_saved_pct: float | None = None


class RadarTrendPoint(BaseModel):
    """Chronological PR quality point for Chart.js trend rendering."""

    pr_review_id: str
    repo_full_name: str
    pr_number: int
    debt_score: int
    critical_count: int
    warning_count: int
    info_count: int
    created_at: str


class RadarHotspotItem(BaseModel):
    """Aggregated file hotspot entry with direct PR and Langfuse links."""

    repo_full_name: str
    file_path: str
    finding_count: int
    critical_count: int
    warning_count: int
    info_count: int
    accepted_count: int
    evaluated_count: int
    latest_pr_url: str
    latest_trace_url: str | None = None


class RadarRecentPRItem(BaseModel):
    """Recent completed PR review row for the Radar activity table."""

    pr_review_id: str
    repo_full_name: str
    pr_number: int
    head_sha: str
    debt_score: int | None = None
    critical_count: int
    warning_count: int
    info_count: int
    tokens_saved_pct: float | None = None
    latency_ms: int | None = None
    trace_id: str | None = None
    pr_url: str
    langfuse_url: str | None = None
    created_at: str


class RadarBenchmarkOverlay(BaseModel):
    """Optional DeepEval Golden PR benchmark summary from latest_benchmark.json."""

    run_id: str
    mode: str
    golden_pr_count: int
    precision: float
    recall: float
    f1: float
    suggestion_syntax_pass_rate: float
    token_reduction: float
    avg_e2e_latency_seconds: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)


class RadarMetricsResponse(BaseModel):
    """Full JSON payload served by GET /api/v1/metrics/radar and SSR /radar."""

    filters_repo: str | None = None
    filters_days: int | None = None
    available_repos: list[str]
    kpis: RadarSummaryKPIs
    trend: list[RadarTrendPoint]
    hotspots: list[RadarHotspotItem]
    recent_prs: list[RadarRecentPRItem]
    benchmark: RadarBenchmarkOverlay | None = None


def load_benchmark_overlay(report_path: str | Path) -> RadarBenchmarkOverlay | None:
    """Read DeepEval benchmark JSON with mtime caching; return None if missing or invalid."""
    path = Path(report_path)
    try:
        stat = path.stat()
    except OSError:
        return None

    cache_key = str(path.resolve())
    cached = _BENCHMARK_CACHE.get(cache_key)
    if cached is not None and cached[0] == stat.st_mtime_ns:
        return cached[1]

    parsed: RadarBenchmarkOverlay | None = None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("invalid benchmark structure")
        metrics = payload.get("metrics")
        if not isinstance(metrics, dict):
            raise ValueError("invalid benchmark structure")
        raw_latency = metrics.get("avg_e2e_latency_seconds")
        if raw_latency is None:
            avg_latency: float | None = None
        elif isinstance(raw_latency, bool):
            raise TypeError("avg_e2e_latency_seconds cannot be bool")
        else:
            avg_latency = round(float(raw_latency), 2)
        parsed = RadarBenchmarkOverlay(
            run_id=str(payload["run_id"]),
            mode=str(payload["mode"]),
            golden_pr_count=int(payload["golden_pr_count"]),
            precision=round(float(metrics["precision"]), 4),
            recall=round(float(metrics["recall"]), 4),
            f1=round(float(metrics["f1"]), 4),
            suggestion_syntax_pass_rate=round(float(metrics["suggestion_syntax_pass_rate"]), 4),
            token_reduction=round(float(metrics["token_reduction"]), 4),
            avg_e2e_latency_seconds=avg_latency,
        )
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError, ValidationError) as exc:
        logger.warning(
            "radar_benchmark_overlay_invalid",
            path=str(path),
            error_type=type(exc).__name__,
        )
        parsed = None

    _BENCHMARK_CACHE[cache_key] = (stat.st_mtime_ns, parsed)
    return parsed


def _get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory = getattr(request.app.state, "session_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database session factory is not configured.",
        )
    return factory  # type: ignore[no-any-return]


def _get_settings(request: Request) -> Settings:
    cfg = getattr(request.app.state, "settings", None)
    return cfg if isinstance(cfg, Settings) else get_settings()


def _build_pr_url(repo_full_name: str, pr_number: int) -> str:
    return f"https://github.com/{repo_full_name}/pull/{pr_number}"


def _empty_str_to_none(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _reject_control_chars(value: str | None) -> str | None:
    if value is not None and any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("Repository filter must not contain ASCII control characters.")
    return value


async def _query_radar_metrics(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    repo: str | None,
    days: int | None,
) -> RadarMetricsResponse:
    started = time.perf_counter()
    cleaned_repo = repo.strip() if isinstance(repo, str) and repo.strip() else None
    cutoff = datetime.now(UTC) - timedelta(days=days) if days is not None else None

    completed_filters: list[Any] = [PRReview.status == "completed"]
    acceptance_filters: list[Any] = [
        PRReview.status.in_(("completed", "superseded")),
        ReviewFinding.severity.in_(("CRITICAL", "WARNING")),
        ReviewFinding.suggestion_code.is_not(None),
        ReviewFinding.accepted_on_merge.is_not(None),
    ]
    if cleaned_repo is not None:
        completed_filters.append(Repository.full_name == cleaned_repo)
        acceptance_filters.append(Repository.full_name == cleaned_repo)
    if cutoff is not None:
        completed_filters.append(PRReview.created_at >= cutoff)
        acceptance_filters.append(PRReview.created_at >= cutoff)

    try:
        async with session_factory() as session:
            repo_rows = (
                (
                    await session.execute(
                        sa.select(Repository.full_name).order_by(Repository.full_name)
                    )
                )
                .scalars()
                .all()
            )
            available_repos = list(repo_rows)

            kpi_row = (
                await session.execute(
                    sa.select(
                        sa.func.count(PRReview.id),
                        sa.func.avg(PRReview.debt_score),
                        sa.func.avg(PRReview.latency_ms),
                        sa.func.avg(PRReview.tokens_saved_pct),
                    )
                    .select_from(PRReview)
                    .join(Repository, PRReview.repo_id == Repository.id)
                    .where(*completed_filters)
                )
            ).one()

            deduped_acceptance = (
                sa.select(
                    Repository.full_name.label("repo_full_name"),
                    ReviewFinding.file_path.label("file_path"),
                    sa.func.bool_or(ReviewFinding.accepted_on_merge).label("accepted"),
                )
                .select_from(ReviewFinding)
                .join(PRReview, ReviewFinding.pr_review_id == PRReview.id)
                .join(Repository, PRReview.repo_id == Repository.id)
                .where(*acceptance_filters)
                .group_by(
                    PRReview.repo_id,
                    Repository.full_name,
                    PRReview.pr_number,
                    ReviewFinding.file_path,
                    sa.func.md5(ReviewFinding.suggestion_code),
                )
            ).subquery()

            acc_row = (
                await session.execute(
                    sa.select(
                        sa.func.count(),
                        sa.func.coalesce(
                            sa.func.sum(
                                sa.case((deduped_acceptance.c.accepted.is_(True), 1), else_=0)
                            ),
                            0,
                        ),
                    ).select_from(deduped_acceptance)
                )
            ).one()

            review_rows = (
                await session.execute(
                    sa.select(
                        PRReview.id,
                        Repository.full_name,
                        PRReview.pr_number,
                        PRReview.head_sha,
                        PRReview.debt_score,
                        PRReview.critical_count,
                        PRReview.warning_count,
                        PRReview.info_count,
                        PRReview.tokens_saved_pct,
                        PRReview.latency_ms,
                        PRReview.trace_id,
                        PRReview.created_at,
                    )
                    .select_from(PRReview)
                    .join(Repository, PRReview.repo_id == Repository.id)
                    .where(*completed_filters)
                    .order_by(PRReview.created_at.desc())
                    .limit(50)
                )
            ).all()

            hotspot_agg_rows = (
                await session.execute(
                    sa.select(
                        Repository.full_name.label("repo_full_name"),
                        ReviewFinding.file_path,
                        sa.func.count(ReviewFinding.id).label("finding_count"),
                        sa.func.coalesce(
                            sa.func.sum(
                                sa.case((ReviewFinding.severity == "CRITICAL", 1), else_=0)
                            ),
                            0,
                        ).label("critical_count"),
                        sa.func.coalesce(
                            sa.func.sum(sa.case((ReviewFinding.severity == "WARNING", 1), else_=0)),
                            0,
                        ).label("warning_count"),
                        sa.func.coalesce(
                            sa.func.sum(sa.case((ReviewFinding.severity == "INFO", 1), else_=0)),
                            0,
                        ).label("info_count"),
                    )
                    .select_from(ReviewFinding)
                    .join(PRReview, ReviewFinding.pr_review_id == PRReview.id)
                    .join(Repository, PRReview.repo_id == Repository.id)
                    .where(*completed_filters)
                    .group_by(Repository.full_name, ReviewFinding.file_path)
                    .order_by(
                        sa.desc("finding_count"),
                        sa.desc("critical_count"),
                        Repository.full_name.asc(),
                        ReviewFinding.file_path.asc(),
                    )
                    .limit(5)
                )
            ).all()

            latest_links_by_key: dict[tuple[str, str], tuple[str, str | None]] = {}
            hotspot_acc_by_key: dict[tuple[str, str], tuple[int, int]] = {}
            top_keys = [(str(row.repo_full_name), str(row.file_path)) for row in hotspot_agg_rows]
            if top_keys:
                latest_rows = (
                    await session.execute(
                        sa.select(
                            Repository.full_name,
                            ReviewFinding.file_path,
                            PRReview.pr_number,
                            PRReview.trace_id,
                        )
                        .ext(distinct_on(Repository.full_name, ReviewFinding.file_path))
                        .select_from(ReviewFinding)
                        .join(PRReview, ReviewFinding.pr_review_id == PRReview.id)
                        .join(Repository, PRReview.repo_id == Repository.id)
                        .where(
                            *completed_filters,
                            sa.tuple_(Repository.full_name, ReviewFinding.file_path).in_(top_keys),
                        )
                        .order_by(
                            Repository.full_name.asc(),
                            ReviewFinding.file_path.asc(),
                            PRReview.created_at.desc(),
                        )
                    )
                ).all()
                for r_name, f_path, pr_num, tr_id in latest_rows:
                    latest_links_by_key[(str(r_name), str(f_path))] = (
                        _build_pr_url(str(r_name), int(pr_num)),
                        build_langfuse_trace_url(tr_id, settings),
                    )

                hotspot_acc_rows = (
                    await session.execute(
                        sa.select(
                            deduped_acceptance.c.repo_full_name,
                            deduped_acceptance.c.file_path,
                            sa.func.count(),
                            sa.func.coalesce(
                                sa.func.sum(
                                    sa.case((deduped_acceptance.c.accepted.is_(True), 1), else_=0)
                                ),
                                0,
                            ),
                        )
                        .select_from(deduped_acceptance)
                        .where(
                            sa.tuple_(
                                deduped_acceptance.c.repo_full_name,
                                deduped_acceptance.c.file_path,
                            ).in_(top_keys)
                        )
                        .group_by(
                            deduped_acceptance.c.repo_full_name,
                            deduped_acceptance.c.file_path,
                        )
                    )
                ).all()
                for r_name, f_path, eval_cnt, acc_cnt in hotspot_acc_rows:
                    hotspot_acc_by_key[(str(r_name), str(f_path))] = (
                        int(acc_cnt or 0),
                        int(eval_cnt or 0),
                    )
    except (ConnectionError, TimeoutError, OSError) as exc:
        raise DatabaseUnavailableError("PostgreSQL connection failed.") from exc

    total_reviews = int(kpi_row[0] or 0)
    evaluated_suggestions = int(acc_row[0] or 0)
    accepted_suggestions = int(acc_row[1] or 0)
    acceptance_rate = (
        round((accepted_suggestions / evaluated_suggestions) * 100.0, 1)
        if evaluated_suggestions > 0
        else None
    )

    kpis = RadarSummaryKPIs(
        total_reviews=total_reviews,
        avg_debt_score=round(float(kpi_row[1]), 1) if kpi_row[1] is not None else None,
        acceptance_rate_pct=acceptance_rate,
        accepted_suggestions=accepted_suggestions,
        evaluated_suggestions=evaluated_suggestions,
        avg_latency_ms=round(float(kpi_row[2]), 1) if kpi_row[2] is not None else None,
        avg_tokens_saved_pct=round(float(kpi_row[3]), 1) if kpi_row[3] is not None else None,
    )

    trend: list[RadarTrendPoint] = []
    for row in reversed(review_rows[:30]):
        if row.debt_score is None:
            continue
        trend.append(
            RadarTrendPoint(
                pr_review_id=str(row.id),
                repo_full_name=str(row.full_name),
                pr_number=int(row.pr_number),
                debt_score=int(row.debt_score),
                critical_count=int(row.critical_count),
                warning_count=int(row.warning_count),
                info_count=int(row.info_count),
                created_at=row.created_at.isoformat(),
            )
        )

    recent_prs: list[RadarRecentPRItem] = [
        RadarRecentPRItem(
            pr_review_id=str(row.id),
            repo_full_name=str(row.full_name),
            pr_number=int(row.pr_number),
            head_sha=str(row.head_sha),
            debt_score=int(row.debt_score) if row.debt_score is not None else None,
            critical_count=int(row.critical_count),
            warning_count=int(row.warning_count),
            info_count=int(row.info_count),
            tokens_saved_pct=(
                round(float(row.tokens_saved_pct), 1) if row.tokens_saved_pct is not None else None
            ),
            latency_ms=int(row.latency_ms) if row.latency_ms is not None else None,
            trace_id=row.trace_id,
            pr_url=_build_pr_url(str(row.full_name), int(row.pr_number)),
            langfuse_url=build_langfuse_trace_url(row.trace_id, settings),
            created_at=row.created_at.isoformat(),
        )
        for row in review_rows[:15]
    ]

    hotspots: list[RadarHotspotItem] = []
    for row in hotspot_agg_rows:
        r_name = str(row.repo_full_name)
        f_path = str(row.file_path)
        key = (r_name, f_path)
        pr_url, trace_url = latest_links_by_key.get(key, ("#", None))
        acc_count, eval_count = hotspot_acc_by_key.get(key, (0, 0))
        hotspots.append(
            RadarHotspotItem(
                repo_full_name=r_name,
                file_path=f_path,
                finding_count=int(row.finding_count),
                critical_count=int(row.critical_count),
                warning_count=int(row.warning_count),
                info_count=int(row.info_count),
                accepted_count=acc_count,
                evaluated_count=eval_count,
                latest_pr_url=pr_url,
                latest_trace_url=trace_url,
            )
        )

    benchmark = await asyncio.to_thread(load_benchmark_overlay, settings.benchmark_report_path)
    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    logger.info(
        "radar_metrics_served",
        repo=cleaned_repo,
        days=days,
        total_reviews=total_reviews,
        hotspot_count=len(hotspots),
        elapsed_ms=elapsed_ms,
    )

    return RadarMetricsResponse(
        filters_repo=cleaned_repo,
        filters_days=days,
        available_repos=available_repos,
        kpis=kpis,
        trend=trend,
        hotspots=hotspots,
        recent_prs=recent_prs,
        benchmark=benchmark,
    )


@router.get("/api/v1/metrics/radar", response_model=RadarMetricsResponse)
async def get_radar_metrics(
    request: Request,
    repo: Annotated[
        str | None,
        AfterValidator(_reject_control_chars),
        Query(max_length=255),
    ] = None,
    days: Annotated[
        Annotated[int, Field(ge=1, le=3650)] | None,
        BeforeValidator(_empty_str_to_none),
        Query(),
    ] = None,
) -> RadarMetricsResponse:
    """Return aggregated Technical Debt Radar metrics for the dashboard and API clients."""
    return await _query_radar_metrics(
        _get_session_factory(request),
        _get_settings(request),
        repo=repo,
        days=days,
    )


@router.get("/radar", response_class=HTMLResponse)
async def get_radar_dashboard(
    request: Request,
    repo: Annotated[
        str | None,
        AfterValidator(_reject_control_chars),
        Query(max_length=255),
    ] = None,
    days: Annotated[
        Annotated[int, Field(ge=1, le=3650)] | None,
        BeforeValidator(_empty_str_to_none),
        Query(),
    ] = None,
) -> HTMLResponse:
    """Render the lightweight SSR Dark Observability Technical Debt Radar dashboard."""
    metrics = await _query_radar_metrics(
        _get_session_factory(request),
        _get_settings(request),
        repo=repo,
        days=days,
    )
    return templates.TemplateResponse(
        request=request,
        name="radar.html",
        context={
            "metrics": metrics,
            "initial_data": metrics.model_dump(mode="json"),
        },
        headers=_RADAR_SECURITY_HEADERS,
    )
