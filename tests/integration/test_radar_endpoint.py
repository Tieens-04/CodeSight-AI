"""PostgreSQL integration tests for PR merge acceptance tracking and /radar endpoints."""

from __future__ import annotations

import json
import statistics
import time
import uuid
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import SADeprecationWarning
from sqlalchemy.ext.asyncio import create_async_engine

from codesight.api.main import create_app
from codesight.core.config import Settings
from codesight.core.errors import RetryableTaskError
from codesight.db.models import Base, PRReview, Repository, ReviewFinding, WebhookEvent
from codesight.db.session import create_session_factory
from codesight.worker.celery_app import run_pr_merged_webhook_task
from tests._helpers import pause_coverage_tracer


@pytest.mark.integration
@pytest.mark.asyncio
async def test_merge_acceptance_and_radar_endpoints_postgres(
    isolated_postgres_dsn: str,
    tmp_path: Path,
) -> None:
    bench_file = tmp_path / "latest_benchmark.json"
    bench_file.write_text(
        json.dumps(
            {
                "run_id": "2026-12-01T08:42:37Z",
                "mode": "live",
                "golden_pr_count": 24,
                "metrics": {
                    "precision": 0.8947,
                    "recall": 0.85,
                    "f1": 0.8718,
                    "suggestion_syntax_pass_rate": 1.0,
                    "token_reduction": 0.5647,
                    "avg_e2e_latency_seconds": 19.69,
                },
            }
        ),
        encoding="utf-8",
    )

    settings = Settings(
        _env_file=None,
        langfuse_host="https://cloud.langfuse.com",
        langfuse_project_id="proj-radar",
        benchmark_report_path=str(bench_file),
    )

    engine = create_async_engine(isolated_postgres_dsn)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    app = create_app(settings=settings, session_factory=session_factory)

    def _fail_outbound_http(request: httpx.Request) -> httpx.Response:
        raise AssertionError(
            f"Unexpected outbound HTTP call in offline test: {request.method} {request.url}"
        )

    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client,
            httpx.AsyncClient(
                transport=httpx.MockTransport(_fail_outbound_http),
            ) as no_network_http_client,
        ):
            # 1. Empty state check
            r_empty_json = await client.get("/api/v1/metrics/radar")
            assert r_empty_json.status_code == 200
            empty_body = r_empty_json.json()
            assert empty_body["kpis"]["total_reviews"] == 0
            assert empty_body["kpis"]["acceptance_rate_pct"] is None
            assert empty_body["benchmark"]["golden_pr_count"] == 24

            r_empty_html = await client.get("/radar")
            assert r_empty_html.status_code == 200
            assert "text/html" in r_empty_html.headers["content-type"]
            assert "No completed PR reviews match the current filter" in r_empty_html.text

            # 2. Seed repositories, completed/superseded/failed reviews & findings
            now = datetime.now(UTC)
            repo_a_id = uuid.uuid4()
            repo_b_id = uuid.uuid4()
            rev_superseded_id = uuid.uuid4()
            rev_completed_a_id = uuid.uuid4()
            rev_completed_a_old_id = uuid.uuid4()
            rev_completed_b_old_id = uuid.uuid4()
            rev_failed_id = uuid.uuid4()
            delivery_id = "deliv-merge-ca25"
            delivery_pr26_id = "deliv-merge-26"

            async with session_factory() as seed:
                seed.add_all(
                    [
                        Repository(
                            id=repo_a_id,
                            github_repo_id=101,
                            full_name="Tieens-04/CodeSight-AI",
                            default_branch="main",
                        ),
                        Repository(
                            id=repo_b_id,
                            github_repo_id=102,
                            full_name="org/other-service",
                            default_branch="main",
                        ),
                        WebhookEvent(
                            delivery_id=delivery_id,
                            event_type="pull_request",
                            action="closed",
                            status="queued",
                        ),
                        WebhookEvent(
                            delivery_id=delivery_pr26_id,
                            event_type="pull_request",
                            action="closed",
                            status="queued",
                        ),
                        # Superseded review on PR #25 (suggestion committed prior to synchronize)
                        PRReview(
                            id=rev_superseded_id,
                            repo_id=repo_a_id,
                            pr_number=25,
                            head_sha="sha-old-1",
                            debt_score=40,
                            critical_count=1,
                            warning_count=0,
                            info_count=0,
                            tokens_saved_pct=30.0,
                            latency_ms=20000,
                            status="superseded",
                            trace_id="trace-sup-25",
                            created_at=now - timedelta(hours=3),
                        ),
                        # Completed review on PR #25
                        PRReview(
                            id=rev_completed_a_id,
                            repo_id=repo_a_id,
                            pr_number=25,
                            head_sha="sha-head-25",
                            debt_score=84,
                            critical_count=1,
                            warning_count=2,
                            info_count=1,
                            tokens_saved_pct=58.5,
                            latency_ms=14200,
                            status="completed",
                            trace_id="0123456789abcdef0123456789abcdef",
                            created_at=now - timedelta(hours=1),
                        ),
                        # Older completed review (> 30 days) on repo A (tests ?days=30 filter)
                        PRReview(
                            id=rev_completed_a_old_id,
                            repo_id=repo_a_id,
                            pr_number=12,
                            head_sha="sha-old-a12",
                            debt_score=70,
                            critical_count=0,
                            warning_count=1,
                            info_count=0,
                            tokens_saved_pct=50.0,
                            latency_ms=15000,
                            status="completed",
                            trace_id="trace-a12",
                            created_at=now - timedelta(days=45),
                        ),
                        # Older completed review (> 30 days) on repo B
                        PRReview(
                            id=rev_completed_b_old_id,
                            repo_id=repo_b_id,
                            pr_number=9,
                            head_sha="sha-old-b9",
                            debt_score=62,
                            critical_count=0,
                            warning_count=1,
                            info_count=0,
                            tokens_saved_pct=42.0,
                            latency_ms=18000,
                            status="completed",
                            trace_id="trace-b9",
                            created_at=now - timedelta(days=45),
                        ),
                        # Failed review must be excluded from KPIs & merge tracker
                        PRReview(
                            id=rev_failed_id,
                            repo_id=repo_a_id,
                            pr_number=25,
                            head_sha="sha-fail",
                            debt_score=10,
                            critical_count=5,
                            warning_count=0,
                            info_count=0,
                            tokens_saved_pct=5.0,
                            latency_ms=90000,
                            status="failed",
                            trace_id=None,
                            created_at=now - timedelta(minutes=10),
                        ),
                    ]
                )
                await seed.flush()

                seed.add_all(
                    [
                        # Superseded finding -> accepted
                        ReviewFinding(
                            pr_review_id=rev_superseded_id,
                            file_path="src/auth.py",
                            start_line=2,
                            end_line=2,
                            severity="CRITICAL",
                            category="security",
                            confidence=0.95,
                            message="Use constant-time compare",
                            suggestion_code="return hmac.compare_digest(a, b)",
                            accepted_on_merge=None,
                        ),
                        # Duplicate suggestion on completed review for PR #25 -> must dedupe to 1
                        ReviewFinding(
                            pr_review_id=rev_completed_a_id,
                            file_path="src/auth.py",
                            start_line=2,
                            end_line=2,
                            severity="CRITICAL",
                            category="security",
                            confidence=0.95,
                            message="Use constant-time compare",
                            suggestion_code="return hmac.compare_digest(a, b)",
                            accepted_on_merge=None,
                        ),
                        # Completed finding -> accepted
                        ReviewFinding(
                            pr_review_id=rev_completed_a_id,
                            file_path="src/db.py",
                            start_line=20,
                            end_line=20,
                            severity="CRITICAL",
                            category="security",
                            confidence=0.98,
                            message="Parameterized SQL",
                            suggestion_code="cursor.execute(sql, (user_id,))",
                            accepted_on_merge=None,
                        ),
                        # Completed finding -> rejected (not applied in merged file)
                        ReviewFinding(
                            pr_review_id=rev_completed_a_id,
                            file_path="src/db.py",
                            start_line=35,
                            end_line=35,
                            severity="WARNING",
                            category="performance",
                            confidence=0.91,
                            message="Add query limit",
                            suggestion_code="cursor.fetchmany(100)",
                            accepted_on_merge=None,
                        ),
                        # Completed finding in deleted file -> False
                        ReviewFinding(
                            pr_review_id=rev_completed_a_id,
                            file_path="src/deleted_helper.py",
                            start_line=1,
                            end_line=1,
                            severity="WARNING",
                            category="bug",
                            confidence=0.90,
                            message="Clean temp helper",
                            suggestion_code="return cleanup_temp_dir()",
                            accepted_on_merge=None,
                        ),
                        # Trivial suggestion -> stays NULL
                        ReviewFinding(
                            pr_review_id=rev_completed_a_id,
                            file_path="src/auth.py",
                            start_line=1,
                            end_line=1,
                            severity="INFO",
                            category="maintainability",
                            confidence=0.90,
                            message="Explicit no-op",
                            suggestion_code="pass",
                            accepted_on_merge=None,
                        ),
                        # Completed finding without suggestion -> never flips accepted_on_merge
                        ReviewFinding(
                            pr_review_id=rev_completed_a_id,
                            file_path="src/utils.py",
                            start_line=5,
                            end_line=5,
                            severity="INFO",
                            category="maintainability",
                            confidence=0.90,
                            message="Consider docstring",
                            suggestion_code=None,
                            accepted_on_merge=None,
                        ),
                        # Already-evaluated finding on PR #25 -> must NOT be re-evaluated
                        ReviewFinding(
                            pr_review_id=rev_completed_a_id,
                            file_path="src/pre_evaluated.py",
                            start_line=3,
                            end_line=3,
                            severity="WARNING",
                            category="bug",
                            confidence=0.90,
                            message="Already tracked",
                            suggestion_code="return safe_fallback()",
                            accepted_on_merge=False,
                        ),
                        # Finding on failed review -> must remain NULL
                        ReviewFinding(
                            pr_review_id=rev_failed_id,
                            file_path="src/auth.py",
                            start_line=2,
                            end_line=2,
                            severity="CRITICAL",
                            category="security",
                            confidence=0.95,
                            message="Failed review finding",
                            suggestion_code="return hmac.compare_digest(a, b)",
                            accepted_on_merge=None,
                        ),
                        # Repo B hotspot findings sharing "src/db.py" path with Repo A (tests R1-08)
                        ReviewFinding(
                            pr_review_id=rev_completed_b_old_id,
                            file_path="src/db.py",
                            start_line=4,
                            end_line=4,
                            severity="WARNING",
                            category="bug",
                            confidence=0.92,
                            message="Handle None",
                            suggestion_code="if item is None: return default_val",
                            accepted_on_merge=True,
                        ),
                        ReviewFinding(
                            pr_review_id=rev_completed_b_old_id,
                            file_path="src/db.py",
                            start_line=10,
                            end_line=10,
                            severity="CRITICAL",
                            category="security",
                            confidence=0.95,
                            message="Missing tenant filter",
                            suggestion_code=None,
                            accepted_on_merge=None,
                        ),
                    ]
                )
                await seed.commit()

            # 3. Missing PRReview for pr_head_sha on non-final attempt must defer (R1-05)
            with pytest.raises(RetryableTaskError) as missing_head_exc:
                await run_pr_merged_webhook_task(
                    {
                        "delivery_id": delivery_id,
                        "repo_id": str(repo_a_id),
                        "repo_full_name": "Tieens-04/CodeSight-AI",
                        "pr_number": 25,
                        "merge_commit_sha": "deadbeef" * 5,
                        "base_ref": "main",
                        "pr_head_sha": "sha-unreviewed-25",
                    },
                    settings=settings,
                    http_client=no_network_http_client,
                    session_factory=session_factory,
                    is_final_attempt=False,
                )
            assert missing_head_exc.value.retry_after_seconds == 10.0

            async with session_factory() as check_queued:
                queued_evt = await check_queued.get(WebhookEvent, delivery_id)
                assert queued_evt is not None and queued_evt.status == "queued"

            # Execute merged-PR acceptance tracking once pr_head_sha review exists in DB
            task_result = await run_pr_merged_webhook_task(
                {
                    "delivery_id": delivery_id,
                    "repo_id": str(repo_a_id),
                    "repo_full_name": "Tieens-04/CodeSight-AI",
                    "pr_number": 25,
                    "merge_commit_sha": "deadbeef" * 5,
                    "base_ref": "main",
                    "pr_head_sha": "sha-head-25",
                },
                settings=settings,
                http_client=no_network_http_client,
                session_factory=session_factory,
                is_final_attempt=False,
                in_memory_sources={
                    "src/auth.py": "def verify(a, b):\n    return hmac.compare_digest(a, b)\n",
                    "src/db.py": (
                        "def get_user(cursor, user_id):\n"
                        + ("\n" * 18)
                        + "    cursor.execute(sql, (user_id,))\n"
                    ),
                },
                head_in_memory_sources={
                    "src/auth.py": "def verify(a, b):\n    return a == b\n",
                    "src/db.py": (
                        "def get_user(cursor, user_id):\n"
                        + ("\n" * 18)
                        + "    cursor.execute(f'SELECT * FROM u WHERE id={user_id}')\n"
                    ),
                    "src/deleted_helper.py": "def cleanup():\n    return old_cleanup()\n",
                },
            )
            assert task_result["status"] == "tracked"
            # 5 non-trivial pending findings (2 duplicate auth + 2 db + 1 deleted);
            # pre_evaluated, failed, and trivial findings stay untouched.
            assert task_result["evaluated"] == "5"
            assert task_result["accepted"] == "3"

            # Re-running merge tracker must find 0 pending findings
            second_run = await run_pr_merged_webhook_task(
                {
                    "delivery_id": delivery_id,
                    "repo_id": str(repo_a_id),
                    "repo_full_name": "Tieens-04/CodeSight-AI",
                    "pr_number": 25,
                    "merge_commit_sha": "deadbeef" * 5,
                    "base_ref": "main",
                    "pr_head_sha": "sha-head-25",
                },
                settings=settings,
                http_client=no_network_http_client,
                session_factory=session_factory,
                is_final_attempt=False,
            )
            assert second_run["status"] == "no_pending_findings"
            assert second_run["evaluated"] == "0"

            # PR #26 has no PRReview for "sha-missing-26": non-final retries; final proceeds (R1-05)
            with pytest.raises(RetryableTaskError) as pr26_exc:
                await run_pr_merged_webhook_task(
                    {
                        "delivery_id": delivery_pr26_id,
                        "repo_id": str(repo_a_id),
                        "repo_full_name": "Tieens-04/CodeSight-AI",
                        "pr_number": 26,
                        "merge_commit_sha": "deadbeef" * 5,
                        "base_ref": "main",
                        "pr_head_sha": "sha-missing-26",
                    },
                    settings=settings,
                    http_client=no_network_http_client,
                    session_factory=session_factory,
                    is_final_attempt=False,
                )
            assert pr26_exc.value.retry_after_seconds == 10.0

            async with session_factory() as check_pr26_queued:
                evt_26_queued = await check_pr26_queued.get(WebhookEvent, delivery_pr26_id)
                assert evt_26_queued is not None and evt_26_queued.status == "queued"

            pr26_final = await run_pr_merged_webhook_task(
                {
                    "delivery_id": delivery_pr26_id,
                    "repo_id": str(repo_a_id),
                    "repo_full_name": "Tieens-04/CodeSight-AI",
                    "pr_number": 26,
                    "merge_commit_sha": "deadbeef" * 5,
                    "base_ref": "main",
                    "pr_head_sha": "sha-missing-26",
                },
                settings=settings,
                http_client=no_network_http_client,
                session_factory=session_factory,
                is_final_attempt=True,
            )
            assert pr26_final["status"] == "no_pending_findings"
            async with session_factory() as check_pr26_done:
                evt_26_done = await check_pr26_done.get(WebhookEvent, delivery_pr26_id)
                assert evt_26_done is not None and evt_26_done.status == "processed"

            async with session_factory() as verify_db:
                evt = await verify_db.get(WebhookEvent, delivery_id)
                assert evt is not None and evt.status == "processed"

                failed_finding = (
                    await verify_db.execute(
                        sa.select(ReviewFinding).where(ReviewFinding.pr_review_id == rev_failed_id)
                    )
                ).scalar_one()
                assert failed_finding.accepted_on_merge is None

                trivial_finding = (
                    await verify_db.execute(
                        sa.select(ReviewFinding).where(
                            ReviewFinding.pr_review_id == rev_completed_a_id,
                            ReviewFinding.suggestion_code == "pass",
                        )
                    )
                ).scalar_one()
                assert trivial_finding.accepted_on_merge is None

                no_sugg_finding = (
                    await verify_db.execute(
                        sa.select(ReviewFinding).where(
                            ReviewFinding.pr_review_id == rev_completed_a_id,
                            ReviewFinding.suggestion_code.is_(None),
                        )
                    )
                ).scalar_one()
                assert no_sugg_finding.accepted_on_merge is None

            # 4. Query /api/v1/metrics/radar (all repos, all time) without SADeprecationWarning
            with warnings.catch_warnings(record=True) as recorded_warnings:
                warnings.simplefilter("always", SADeprecationWarning)
                r_all = await client.get("/api/v1/metrics/radar")
            assert r_all.status_code == 200
            assert [
                w for w in recorded_warnings if issubclass(w.category, SADeprecationWarning)
            ] == []
            all_data = r_all.json()
            assert all_data["available_repos"] == [
                "Tieens-04/CodeSight-AI",
                "org/other-service",
            ]
            # Completed reviews: (84 + 70 + 62) / 3 = 72.0 (superseded & failed excluded)
            assert all_data["kpis"]["total_reviews"] == 3
            assert all_data["kpis"]["avg_debt_score"] == 72.0
            # Deduped acceptance:
            # PR #25: auth.py (deduped True), db.py execute (True), db.py fetchmany (False),
            #         deleted_helper.py (False), pre_evaluated.py (False) -> 5 (2 True)
            # Repo B PR #9: db.py (True) -> 1 (1 True)
            # Total: 6 evaluated, 3 accepted = 50.0%
            assert all_data["kpis"]["evaluated_suggestions"] == 6
            assert all_data["kpis"]["accepted_suggestions"] == 3
            assert all_data["kpis"]["acceptance_rate_pct"] == 50.0

            # Hotspots must keep Tieens-04/CodeSight-AI:src/db.py separate from
            # org/other-service:src/db.py (R1-08)
            db_hotspots = [h for h in all_data["hotspots"] if h["file_path"] == "src/db.py"]
            assert len(db_hotspots) == 2
            hotspots_by_repo = {h["repo_full_name"]: h for h in db_hotspots}
            assert hotspots_by_repo["Tieens-04/CodeSight-AI"]["finding_count"] == 2
            assert (
                hotspots_by_repo["Tieens-04/CodeSight-AI"]["latest_pr_url"]
                == "https://github.com/Tieens-04/CodeSight-AI/pull/25"
            )
            assert hotspots_by_repo["org/other-service"]["finding_count"] == 2
            assert (
                hotspots_by_repo["org/other-service"]["latest_pr_url"]
                == "https://github.com/org/other-service/pull/9"
            )

            # auth.py hotspot on PR #25 has 2 findings in completed review (1 CRITICAL, 1 INFO),
            # but deduped evaluated_count == 1 (auth suggestion deduplicated across PR reviews)
            auth_hotspot = next(
                h
                for h in all_data["hotspots"]
                if h["repo_full_name"] == "Tieens-04/CodeSight-AI"
                and h["file_path"] == "src/auth.py"
            )
            assert auth_hotspot["accepted_count"] == 1
            assert auth_hotspot["evaluated_count"] == 1

            # 5. Filter by ?days=30 WITHOUT ?repo= (verifies R1-09 days-only filtering across repos)
            r_days_only = await client.get("/api/v1/metrics/radar", params={"days": 30})
            assert r_days_only.status_code == 200
            days_data = r_days_only.json()
            assert days_data["kpis"]["total_reviews"] == 1
            assert days_data["kpis"]["avg_debt_score"] == 84.0
            assert days_data["kpis"]["evaluated_suggestions"] == 5
            assert days_data["kpis"]["accepted_suggestions"] == 2
            assert days_data["kpis"]["acceptance_rate_pct"] == 40.0

            # 6. Filter by ?repo= and ?days=
            r_filtered = await client.get(
                "/api/v1/metrics/radar",
                params={"repo": "Tieens-04/CodeSight-AI", "days": 7},
            )
            assert r_filtered.status_code == 200
            f_data = r_filtered.json()
            assert f_data["kpis"]["total_reviews"] == 1
            assert f_data["kpis"]["avg_debt_score"] == 84.0
            assert f_data["kpis"]["acceptance_rate_pct"] == 40.0

            # 7. Render SSR GET /radar and verify warm median latency < 150ms
            r_html = await client.get("/radar")
            assert r_html.status_code == 200
            radar_samples_ms: list[float] = []
            with pause_coverage_tracer():
                for _ in range(3):
                    t0 = time.perf_counter()
                    r_sample = await client.get("/radar")
                    radar_samples_ms.append((time.perf_counter() - t0) * 1000.0)
                    assert r_sample.status_code == 200
            median_ms = statistics.median(radar_samples_ms)
            assert median_ms < 150.0, (
                f"GET /radar median latency {median_ms:.2f}ms (>= 150ms); "
                f"samples={[round(v, 2) for v in radar_samples_ms]}"
            )
            assert "Technical Debt Radar" in r_html.text
            assert "debt-trend-chart" in r_html.text
            assert "Tieens-04/CodeSight-AI#25" in r_html.text
            assert "DeepEval Golden PR" in r_html.text
            assert "src/db.py" in r_html.text
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_radar_returns_503_when_session_factory_missing() -> None:
    app = create_app(settings=Settings(_env_file=None), session_factory=None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp = await client.get("/api/v1/metrics/radar")
        assert resp.status_code == 503


@pytest.mark.integration
@pytest.mark.asyncio
async def test_audit03_01_and_10_radar_control_chars_422_and_info_excluded_from_acceptance(
    isolated_postgres_dsn: str,
) -> None:
    """[A03-01, A03-10] Reject control chars in ?repo= (422) and exclude INFO from acceptance."""
    engine = create_async_engine(isolated_postgres_dsn)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)
    settings = Settings(_env_file=None)
    app = create_app(settings=settings, session_factory=session_factory)

    try:
        repo_id = uuid.uuid4()
        review_id = uuid.uuid4()
        async with session_factory() as seed:
            seed.add(
                Repository(
                    id=repo_id,
                    github_repo_id=4242,
                    full_name="Tieens-04/RadarTest",
                    default_branch="main",
                )
            )
            await seed.flush()
            seed.add(
                PRReview(
                    id=review_id,
                    repo_id=repo_id,
                    pr_number=101,
                    head_sha="deadbeef" * 5,
                    debt_score=80,
                    critical_count=0,
                    warning_count=1,
                    info_count=1,
                    tokens_saved_pct=50.0,
                    latency_ms=1000,
                    status="completed",
                    trace_id="trace-radar-audit03",
                )
            )
            await seed.flush()
            seed.add_all(
                [
                    ReviewFinding(
                        pr_review_id=review_id,
                        file_path="src/warn.py",
                        start_line=10,
                        end_line=10,
                        severity="WARNING",
                        category="bug",
                        confidence=0.92,
                        message="Avoid unsafe call",
                        suggestion_code="use_safe()",
                        accepted_on_merge=False,
                    ),
                    ReviewFinding(
                        pr_review_id=review_id,
                        file_path="src/info.py",
                        start_line=5,
                        end_line=5,
                        severity="INFO",
                        category="maintainability",
                        confidence=0.90,
                        message="Historical INFO suggestion",
                        suggestion_code="add_doc()",
                        accepted_on_merge=True,
                    ),
                ]
            )
            await seed.commit()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            r_metrics = await client.get("/api/v1/metrics/radar")
            assert r_metrics.status_code == 200
            kpis = r_metrics.json()["kpis"]
            assert kpis["evaluated_suggestions"] == 1
            assert kpis["accepted_suggestions"] == 0
            assert kpis["acceptance_rate_pct"] == 0.0

            for bad_repo in ("foo\x00bar", "foo\nbar", "foo\x7fbar", "foo\tbar"):
                for endpoint in ("/api/v1/metrics/radar", "/radar"):
                    bad_resp = await client.get(endpoint, params={"repo": bad_repo})
                    assert bad_resp.status_code == 422, (
                        f"{endpoint}?repo={bad_repo!r} returned {bad_resp.status_code}"
                    )

            for empty_repo in ("", "  "):
                for endpoint in ("/api/v1/metrics/radar", "/radar"):
                    ok_resp = await client.get(endpoint, params={"repo": empty_repo})
                    assert ok_resp.status_code == 200
    finally:
        await engine.dispose()
