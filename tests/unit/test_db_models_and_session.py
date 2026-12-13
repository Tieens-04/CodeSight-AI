"""Unit tests for SQLAlchemy 2.0 async ORM models and session factory."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codesight.core.config import Settings
from codesight.db.models import Base, PRReview, Repository, ReviewFinding, WebhookEvent
from codesight.db.repositories import upsert_repository_guarded
from codesight.db.session import create_db_engine, create_session_factory, get_db_session


def test_orm_metadata_defines_all_four_tables_and_forward_columns() -> None:
    assert set(Base.metadata.tables.keys()) == {
        "repositories",
        "webhook_events",
        "pr_reviews",
        "review_findings",
    }

    repo_cols = set(Repository.__table__.columns.keys())
    assert {
        "id",
        "github_repo_id",
        "installation_id",
        "full_name",
        "default_branch",
        "last_indexed_sha",
        "installed_at",
    } <= repo_cols
    assert Repository.__table__.columns["github_repo_id"].nullable is True

    pr_cols = set(PRReview.__table__.columns.keys())
    assert {
        "id",
        "repo_id",
        "pr_number",
        "head_sha",
        "debt_score",
        "critical_count",
        "warning_count",
        "info_count",
        "tokens_saved_pct",
        "latency_ms",
        "status",
        "trace_id",
        "created_at",
    } <= pr_cols

    finding_cols = set(ReviewFinding.__table__.columns.keys())
    assert {
        "id",
        "pr_review_id",
        "file_path",
        "start_line",
        "end_line",
        "severity",
        "category",
        "confidence",
        "message",
        "suggestion_code",
        "accepted_on_merge",
    } <= finding_cols

    wh_cols = set(WebhookEvent.__table__.columns.keys())
    assert wh_cols == {"delivery_id", "event_type", "action", "status", "received_at"}


@pytest.mark.asyncio
async def test_engine_pool_kwargs_and_get_db_session_lifecycle() -> None:
    settings = Settings(_env_file=None)
    with patch("codesight.db.session.create_async_engine") as mock_create:
        sentinel_engine = MagicMock()
        mock_create.return_value = sentinel_engine
        eng = create_db_engine(settings)
        assert eng is sentinel_engine
        mock_create.assert_called_once_with(
            settings.sqlalchemy_async_dsn,
            pool_size=5,
            max_overflow=10,
            pool_timeout=5.0,
            pool_pre_ping=True,
            pool_recycle=1800,
            connect_args={"timeout": 5.0, "command_timeout": 15.0},
            echo=False,
        )

    fake_session = AsyncMock()
    cm = AsyncMock()
    cm.__aenter__.return_value = fake_session
    cm.__aexit__.return_value = False
    factory = MagicMock(return_value=cm)
    fake_request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(session_factory=factory))
    )

    yielded = [s async for s in get_db_session(fake_request)]  # type: ignore[arg-type]
    assert yielded == [fake_session]
    assert create_session_factory(sentinel_engine) is not None

    from fastapi import HTTPException

    uninitialized_request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(session_factory=None))
    )
    with pytest.raises(HTTPException) as exc_info:
        _ = [s async for s in get_db_session(uninitialized_request)]  # type: ignore[arg-type]
    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_upsert_repository_guarded_warm_read_fast_path_skips_savepoint() -> None:
    class _FakeScalars:
        def __init__(self, rows: list[Repository]) -> None:
            self._rows = rows

        def all(self) -> list[Repository]:
            return list(self._rows)

    class _FakeResult:
        def __init__(self, rows: list[Repository]) -> None:
            self._rows = rows

        def scalar_one_or_none(self) -> Repository | None:
            return self._rows[0] if self._rows else None

        def scalars(self) -> _FakeScalars:
            return _FakeScalars(self._rows)

    class _NoopNested:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_: object) -> bool:
            return False

    class _FakeRepoSession:
        def __init__(self, rows: list[Repository]) -> None:
            self.rows = rows
            self.nested_calls = 0
            self.flush_calls = 0
            self.added: list[object] = []

        async def execute(self, _stmt: object) -> _FakeResult:
            return _FakeResult(self.rows)

        def begin_nested(self) -> _NoopNested:
            self.nested_calls += 1
            return _NoopNested()

        def add(self, obj: object) -> None:
            self.added.append(obj)

        async def flush(self) -> None:
            self.flush_calls += 1

    existing_with_id = Repository(
        id=uuid.uuid4(),
        github_repo_id=123,
        full_name="acme/app",
        default_branch="main",
        installation_id=45,
        last_indexed_sha="abc123",
    )
    sess_id = _FakeRepoSession([existing_with_id])
    row, updated = await upsert_repository_guarded(
        sess_id,  # type: ignore[arg-type]
        github_repo_id=123,
        full_name="acme/app",
        default_branch="main",
        installation_id=45,
    )
    assert row is existing_with_id
    assert updated is False
    assert sess_id.nested_calls == 0
    assert sess_id.flush_calls == 0

    existing_null_id = Repository(
        id=uuid.uuid4(),
        github_repo_id=None,
        full_name="acme/cli-only",
        default_branch="develop",
        installation_id=9,
    )
    sess_null = _FakeRepoSession([existing_null_id])
    row_null, updated_null = await upsert_repository_guarded(
        sess_null,  # type: ignore[arg-type]
        github_repo_id=None,
        full_name="acme/cli-only",
        default_branch="develop",
        installation_id=9,
    )
    assert row_null is existing_null_id
    assert updated_null is False
    assert sess_null.nested_calls == 0
    assert sess_null.flush_calls == 0

    # Branch/SHA/collision/missing/explicit-CAS cases must still enter SAVEPOINT
    sess_branch_change = _FakeRepoSession([existing_with_id])
    await upsert_repository_guarded(
        sess_branch_change,  # type: ignore[arg-type]
        github_repo_id=123,
        full_name="acme/app",
        default_branch="release",
        installation_id=45,
    )
    assert sess_branch_change.nested_calls == 1
    assert sess_branch_change.flush_calls == 1

    stale_row = Repository(
        id=uuid.uuid4(),
        github_repo_id=999,
        full_name="acme/app",
        default_branch="main",
        installation_id=45,
    )
    sess_collision = _FakeRepoSession([existing_with_id, stale_row])
    await upsert_repository_guarded(
        sess_collision,  # type: ignore[arg-type]
        github_repo_id=123,
        full_name="acme/app",
        default_branch="main",
        installation_id=45,
    )
    assert sess_collision.nested_calls == 1

    sess_missing = _FakeRepoSession([])
    inserted, inserted_sha = await upsert_repository_guarded(
        sess_missing,  # type: ignore[arg-type]
        github_repo_id=321,
        full_name="acme/new",
        default_branch="main",
        installation_id=1,
    )
    assert inserted.full_name == "acme/new"
    assert inserted_sha is False
    assert sess_missing.nested_calls == 1
    assert len(sess_missing.added) == 1

    sess_cas = _FakeRepoSession([existing_with_id])
    await upsert_repository_guarded(
        sess_cas,  # type: ignore[arg-type]
        github_repo_id=123,
        full_name="acme/app",
        default_branch="main",
        installation_id=45,
        last_indexed_sha="def456",
        expected_previous_sha="abc123",
    )
    assert sess_cas.nested_calls == 1
