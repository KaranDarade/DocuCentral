"""Shared pytest fixtures for PostgreSQL integration, RLS, and API tests."""

import os
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

DEFAULT_ADMIN_URL = os.environ.get(
    "TEST_ADMIN_DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@127.0.0.1:55432/docucentral_test",
)
DEFAULT_APP_URL = os.environ.get(
    "TEST_APP_DATABASE_URL",
    "postgresql+asyncpg://docucentral_app:app_pw@127.0.0.1:55432/docucentral_test",
)
DEFAULT_WORKER_URL = os.environ.get(
    "TEST_WORKER_DATABASE_URL",
    "postgresql+asyncpg://docucentral_worker:wrk_pw@127.0.0.1:55432/docucentral_test",
)

# Ensure module-level `app = create_app()` in app.main can initialize during test collection
os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-thirty-two-chars-long")
os.environ.setdefault("DATABASE_URL", DEFAULT_APP_URL)
os.environ.setdefault("MIGRATOR_DATABASE_URL", DEFAULT_ADMIN_URL)

from alembic import command  # noqa: E402
from app.audit.router import audit_assistant_rate_limiter  # noqa: E402
from app.auth.email import get_dev_outbox  # noqa: E402
from app.auth.router import auth_rate_limiter  # noqa: E402
from app.core.config import Settings, get_settings  # noqa: E402
from app.core.database import build_engine, build_session_factory  # noqa: E402
from app.main import create_app  # noqa: E402

_TEST_STORAGE_DIR = Path(tempfile.gettempdir()) / "docucentral_test_storage"


def get_test_settings() -> Settings:
    return Settings(
        app_env="test",
        debug=False,
        secret_key="test-secret-key-at-least-thirty-two-chars-long",
        database_url=DEFAULT_APP_URL,
        worker_database_url=DEFAULT_WORKER_URL,
        migrator_database_url=DEFAULT_ADMIN_URL,
        session_cookie_secure=False,
        cors_origins=["http://localhost:3000"],
        local_storage_dir=str(_TEST_STORAGE_DIR),
        outbound_webhooks_enabled=True,
    )


@pytest.fixture(scope="session")
def _run_migrations() -> None:
    """Run Alembic upgrade head once per test session against the test PostgreSQL DB."""
    backend_dir = Path(__file__).resolve().parent.parent
    alembic_cfg = Config(str(backend_dir / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    os.environ["MIGRATOR_DATABASE_URL"] = DEFAULT_ADMIN_URL
    os.environ["DATABASE_URL"] = DEFAULT_APP_URL
    os.environ["SECRET_KEY"] = "test-secret-key-at-least-thirty-two-chars-long"
    get_settings.cache_clear()
    command.upgrade(alembic_cfg, "head")


@pytest.fixture(autouse=True)
async def _clean_db(_run_migrations: None) -> AsyncIterator[None]:
    """Reset runtime tables and role passwords before each test."""
    auth_rate_limiter.reset()
    audit_assistant_rate_limiter.reset()
    get_dev_outbox().clear()

    engine = build_engine(DEFAULT_ADMIN_URL, pool_size=2, max_overflow=0)
    async with engine.begin() as conn:
        await conn.execute(text("ALTER ROLE docucentral_app WITH PASSWORD 'app_pw';"))
        await conn.execute(text("ALTER ROLE docucentral_worker WITH PASSWORD 'wrk_pw';"))
        await conn.execute(
            text(
                "TRUNCATE TABLE public.eval_runs, public.eval_examples, public.eval_datasets, "
                "public.webhook_deliveries, public.workflow_executions, public.workflow_rules, "
                "public.notification_preferences, public.notifications, "
                "public.conversation_messages, public.conversations, public.document_chunks, "
                "public.review_decisions, public.review_tasks, "
                "public.validation_results, public.extracted_fields, public.ai_runs, "
                "public.document_types, public.document_pages, public.document_versions, "
                "public.documents, public.organization_invites, public.upload_intents, "
                "public.processing_jobs, public.job_idempotency_keys, public.audit_events, "
                "public.password_reset_tokens, public.sessions, "
                "public.organization_members, public.organizations, public.users "
                "RESTART IDENTITY CASCADE;"
            )
        )
    await engine.dispose()
    yield


@pytest.fixture
async def client(_clean_db: None) -> AsyncIterator[AsyncClient]:
    settings = get_test_settings()
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"X-Requested-With": "XMLHttpRequest"},
        ) as ac:
            yield ac


@pytest.fixture
async def admin_session_factory(_clean_db: None) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = build_engine(DEFAULT_ADMIN_URL, pool_size=2, max_overflow=0)
    yield build_session_factory(engine)
    await engine.dispose()


@pytest.fixture
async def app_session_factory(_clean_db: None) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = build_engine(DEFAULT_APP_URL, pool_size=1, max_overflow=0)
    yield build_session_factory(engine)
    await engine.dispose()


@pytest.fixture
async def worker_session_factory(
    _clean_db: None,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = build_engine(DEFAULT_WORKER_URL, pool_size=2, max_overflow=0)
    yield build_session_factory(engine)
    await engine.dispose()
