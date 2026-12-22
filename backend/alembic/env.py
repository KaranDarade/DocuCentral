"""Async Alembic environment configuration."""

import asyncio
import os
from logging.config import fileConfig
from urllib.parse import urlparse

from pydantic import ValidationError
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context
from app.core.config import _DEPLOYED_ENVS, get_settings
from app.core.database import Base, import_all_models

import_all_models()

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _validate_db_url(raw_url: str, *, source: str) -> str:
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError(f"{source} cannot be empty.")
    parsed = urlparse(cleaned)
    if not parsed.scheme or not parsed.hostname:
        raise ValueError(f"{source} is not a valid database connection URL.")
    return cleaned


def get_url() -> str:
    """Resolve database URL explicitly, preferring MIGRATOR_DATABASE_URL without unsafe fallback."""
    env_migrator = os.environ.get("MIGRATOR_DATABASE_URL")
    env_database = os.environ.get("DATABASE_URL")
    raw_app_env = os.environ.get("APP_ENV", "").lower().strip()
    is_deployed_env = raw_app_env in _DEPLOYED_ENVS
    has_explicit_env_db = env_migrator is not None or env_database is not None

    if env_migrator is not None:
        return _validate_db_url(env_migrator, source="MIGRATOR_DATABASE_URL")
    if env_database is not None and is_deployed_env:
        return _validate_db_url(env_database, source="DATABASE_URL")

    try:
        settings = get_settings()
    except ValidationError as exc:
        if is_deployed_env or has_explicit_env_db:
            raise ValueError(
                "Invalid or incomplete database/application configuration for Alembic."
            ) from exc
        ini_url = (config.get_main_option("sqlalchemy.url") or "").strip()
        if not ini_url:
            raise ValueError(
                "No database URL configured via Settings or alembic.ini sqlalchemy.url."
            ) from exc
        return _validate_db_url(ini_url, source="alembic.ini sqlalchemy.url")

    if settings.app_env.lower().strip() in _DEPLOYED_ENVS:
        explicit = settings.migrator_database_url or settings.database_url
        return _validate_db_url(explicit, source="Settings database URL")

    if settings.migrator_database_url:
        return _validate_db_url(settings.migrator_database_url, source="MIGRATOR_DATABASE_URL")
    if env_database is not None:
        return _validate_db_url(env_database, source="DATABASE_URL")
    return _validate_db_url(settings.database_url, source="DATABASE_URL")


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
