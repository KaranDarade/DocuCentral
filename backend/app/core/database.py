"""Async SQLAlchemy engine, session factory, and transaction-scoped RLS helper."""

from collections.abc import AsyncIterator
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import Settings, get_settings


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy ORM models."""


def import_all_models() -> None:
    """Import every ORM model module so Base.metadata resolves all FKs in workers and migrations."""
    import app.audit.models  # noqa: F401
    import app.auth.models  # noqa: F401
    import app.documents.models  # noqa: F401
    import app.eval.models  # noqa: F401
    import app.extraction.models  # noqa: F401
    import app.notifications.models  # noqa: F401
    import app.organizations.models  # noqa: F401
    import app.processing.models  # noqa: F401
    import app.rag.models  # noqa: F401
    import app.reviews.models  # noqa: F401
    import app.workflows.models  # noqa: F401


def build_engine(
    database_url: str,
    *,
    pool_size: int = 5,
    max_overflow: int = 10,
    pool_timeout: int = 30,
) -> AsyncEngine:
    """Create an async SQLAlchemy engine with pool guardrails."""
    return create_async_engine(
        database_url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        pool_pre_ping=True,
    )


def build_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async_sessionmaker with expire_on_commit=False."""
    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


async def set_tenant_context(session: AsyncSession, org_id: UUID) -> None:
    """Set transaction-scoped RLS tenant context (SET LOCAL equivalent).

    Using is_local=true ensures the setting never leaks across pooled connections.
    """
    await session.execute(
        text("SELECT pg_catalog.set_config('app.current_org_id', :org_id, true)"),
        {"org_id": str(org_id)},
    )


async def acquire_org_lifecycle_shared_lock(session: AsyncSession, org_id: UUID) -> None:
    """Acquire shared transaction-scoped advisory lock for org lifecycle reads/leases."""
    await session.execute(
        text(
            "SELECT pg_catalog.pg_advisory_xact_lock_shared("
            "pg_catalog.hashtextextended('org_lifecycle:' || CAST(:org_id AS TEXT), 0))"
        ),
        {"org_id": str(org_id)},
    )


async def try_acquire_org_lifecycle_shared_lock(session: AsyncSession, org_id: UUID) -> bool:
    """Try acquiring shared transaction-scoped advisory lock without blocking."""
    res = await session.execute(
        text(
            "SELECT pg_catalog.pg_try_advisory_xact_lock_shared("
            "pg_catalog.hashtextextended('org_lifecycle:' || CAST(:org_id AS TEXT), 0))"
        ),
        {"org_id": str(org_id)},
    )
    return bool(res.scalar_one())


async def acquire_org_lifecycle_exclusive_lock(session: AsyncSession, org_id: UUID) -> None:
    """Acquire exclusive transaction-scoped advisory lock for org deactivation/restoration."""
    await session.execute(
        text(
            "SELECT pg_catalog.pg_advisory_xact_lock("
            "pg_catalog.hashtextextended('org_lifecycle:' || CAST(:org_id AS TEXT), 0))"
        ),
        {"org_id": str(org_id)},
    )


def is_unique_violation(exc: IntegrityError) -> bool:
    """Return True when a SQLAlchemy IntegrityError wraps PostgreSQL SQLSTATE 23505."""
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if sqlstate == "23505":
        return True
    return "UniqueViolation" in type(orig).__name__


class DatabaseManager:
    """Holds the primary app engine and session factory."""

    def __init__(self, settings: Settings | None = None) -> None:
        cfg = settings or get_settings()
        self.engine = build_engine(
            cfg.database_url,
            pool_size=cfg.db_pool_size,
            max_overflow=cfg.db_max_overflow,
            pool_timeout=cfg.db_pool_timeout,
        )
        self.session_factory = build_session_factory(self.engine)

    async def session_scope(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as session:
            yield session

    async def dispose(self) -> None:
        await self.engine.dispose()
