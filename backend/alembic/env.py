"""Async Alembic environment configuration."""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.audit.models import AuditEvent  # noqa: F401
from app.auth.models import PasswordResetToken, Session, User  # noqa: F401
from app.core.config import get_settings
from app.core.database import Base
from app.documents.models import Document, DocumentPage, DocumentVersion  # noqa: F401
from app.eval.models import EvalDataset, EvalExample, EvalRun  # noqa: F401
from app.extraction.models import (  # noqa: F401
    AIRun,
    DocumentType,
    ExtractedField,
    ValidationResult,
)
from app.notifications.models import Notification, NotificationPreference  # noqa: F401
from app.organizations.models import (  # noqa: F401
    Organization,
    OrganizationInvite,
    OrganizationMember,
)
from app.processing.models import (  # noqa: F401
    JobIdempotencyKey,
    ProcessingJob,
    UploadIntent,
)
from app.rag.models import Conversation, ConversationMessage, DocumentChunk  # noqa: F401
from app.reviews.models import ReviewDecision, ReviewTask  # noqa: F401
from app.workflows.models import WebhookDelivery, WorkflowExecution, WorkflowRule  # noqa: F401

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def get_url() -> str:
    """Prefer MIGRATOR_DATABASE_URL, falling back to DATABASE_URL or alembic.ini."""
    try:
        settings = get_settings()
        return settings.migrator_database_url or settings.database_url
    except Exception:
        return config.get_main_option("sqlalchemy.url") or ""


def run_migrations_offline() -> None:
    url = get_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = get_url()
    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
