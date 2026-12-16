"""PR #3 Stage 1 tests: privacy gates, Ollama trust, 0008 migration, leases, AuditService."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import ssl
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import asyncpg
import httpx
import pytest
from alembic.config import Config
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alembic import command
from app.ai.providers import AIProviderError, DeterministicAIProvider, OllamaAIProvider
from app.audit.assistant import (
    AuditAssistantPrivacyError,
    build_deterministic_explanation,
    build_pinned_ollama_async_client,
    build_pseudonymized_digest,
    build_untrusted_audit_prompt_block,
    clamp_intent_bounds,
    resolve_assistant_provider,
    validate_and_classify_ollama_endpoint,
    verify_and_hydrate_explanation,
)
from app.audit.models import AuditEvent
from app.audit.schemas import (
    AuditActionCountItem,
    AuditActorCountItem,
    AuditAggregateSummaryResponse,
    AuditAssistantQueryRequest,
    AuditEventResponse,
    AuditExplanationDraft,
    AuditHighlightDraft,
    AuditQueryIntent,
)
from app.audit.service import AuditService
from app.core.config import Settings, get_settings
from app.core.database import set_tenant_context
from app.core.exceptions import BadRequestError
from app.organizations.lifecycle import (
    acquire_execution_lease,
    extend_execution_lease,
    release_execution_lease,
)
from app.organizations.models import OrganizationExecutionLease
from app.organizations.service import OrganizationService
from tests.conftest import DEFAULT_ADMIN_URL


def _base_settings(**overrides: Any) -> Settings:
    data: dict[str, Any] = {
        "app_env": "test",
        "secret_key": "test-secret-key-at-least-thirty-two-chars-long",
        "database_url": "postgresql+asyncpg://docucentral_app:app_pw@127.0.0.1:55432/docucentral_test",
    }
    data.update(overrides)
    return Settings(**data)


def _to_asyncpg_dsn(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://")


def test_settings_defaults_fail_closed_and_validate_ollama_cidrs() -> None:
    cfg = _base_settings()
    assert cfg.audit_assistant_allow_external_ai is False
    assert cfg.audit_assistant_trusted_ollama_hosts == []
    assert cfg.audit_assistant_trusted_ollama_cidrs == []
    assert cfg.audit_assistant_rate_limit_max_requests == 15
    assert cfg.audit_assistant_rate_limit_window_seconds == 60
    assert cfg.audit_assistant_timeout_seconds == 45.0
    assert cfg.audit_assistant_max_lookback_days == 365
    assert cfg.audit_assistant_hard_max_lookback_days == 730

    with pytest.raises(ValidationError, match="link-local"):
        _base_settings(audit_assistant_trusted_ollama_cidrs=["169.254.0.0/16"])

    with pytest.raises(ValidationError, match="Invalid CIDR"):
        _base_settings(audit_assistant_trusted_ollama_cidrs=["not-a-cidr"])

    with pytest.raises(ValidationError, match="AUDIT_ASSISTANT_HARD_MAX_LOOKBACK_DAYS"):
        _base_settings(
            audit_assistant_max_lookback_days=400,
            audit_assistant_hard_max_lookback_days=300,
        )

    # Existing extraction/RAG settings continue working unaffected when external audit AI is off
    gemini_cfg = _base_settings(ai_provider="gemini", gemini_api_key="test-gemini-key")
    assert gemini_cfg.ai_provider == "gemini"
    assert gemini_cfg.audit_assistant_allow_external_ai is False


def test_external_ai_privacy_classification_and_fail_closed_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Cloud providers are blocked by default and resolve cleanly to local deterministic mode
    for cloud_provider, key_kwargs in (
        ("gemini", {"gemini_api_key": "gk-test"}),
        ("openai", {"openai_api_key": "ok-test"}),
    ):
        blocked = resolve_assistant_provider(
            _base_settings(ai_provider=cloud_provider, **key_kwargs)
        )
        assert blocked.external_ai_enabled is False
        assert blocked.mode == "local_deterministic"
        assert blocked.provider_name == "deterministic"
        assert blocked.blocked_reason is not None

        allowed = resolve_assistant_provider(
            _base_settings(
                ai_provider=cloud_provider,
                audit_assistant_allow_external_ai=True,
                **key_kwargs,
            )
        )
        assert allowed.external_ai_enabled is True
        assert allowed.mode == "external_cloud"
        assert allowed.provider_name == cloud_provider

    # 2. Loopback Ollama is local-trusted
    loop_res = validate_and_classify_ollama_endpoint("http://127.0.0.1:11434")
    assert loop_res.is_local_trusted is True
    assert loop_res.is_permitted is True
    assert loop_res.pinned_url == "http://127.0.0.1:11434"

    # 3. Private RFC1918 endpoints are NOT blindly trusted without explicit host + CIDR config
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **_kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.28.0.9", 11434))
        ],
    )
    untrusted_rfc1918 = resolve_assistant_provider(
        _base_settings(ai_provider="ollama", ollama_base_url="http://ollama.internal:11434")
    )
    assert untrusted_rfc1918.mode == "local_deterministic"
    assert untrusted_rfc1918.external_ai_enabled is False
    assert untrusted_rfc1918.ollama_trust is not None
    assert untrusted_rfc1918.ollama_trust.is_local_trusted is False
    assert untrusted_rfc1918.ollama_trust.is_permitted is False

    # Host-only without CIDR still stays untrusted
    host_only = validate_and_classify_ollama_endpoint(
        "http://ollama.internal:11434",
        trusted_hosts=["ollama.internal"],
        trusted_cidrs=[],
        allow_external_ai=False,
    )
    assert host_only.is_local_trusted is False
    assert host_only.is_permitted is False

    # Explicit BOTH host AND CIDR makes it trusted local
    explicit_trusted = resolve_assistant_provider(
        _base_settings(
            ai_provider="ollama",
            ollama_base_url="https://ollama.internal:11434",
            audit_assistant_trusted_ollama_hosts=["ollama.internal"],
            audit_assistant_trusted_ollama_cidrs=["172.28.0.0/16"],
        )
    )
    assert explicit_trusted.mode == "local_ollama"
    assert explicit_trusted.external_ai_enabled is False
    assert explicit_trusted.ollama_trust is not None
    assert explicit_trusted.ollama_trust.pinned_url == "https://172.28.0.9:11434"
    assert explicit_trusted.ollama_trust.host_header == "ollama.internal:11434"
    assert explicit_trusted.ollama_trust.sni_hostname == "ollama.internal"

    # Link-local IMDS (169.254.169.254) is ALWAYS blocked even when external AI is enabled
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **_kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))
        ],
    )
    with pytest.raises(AuditAssistantPrivacyError, match="blocked link-local"):
        validate_and_classify_ollama_endpoint("http://metadata.internal", allow_external_ai=True)


async def test_ollama_dns_rebinding_pinning_sni_and_redirect_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dns_answers = [("172.28.0.15", 11434), ("169.254.169.254", 11434)]
    call_idx = {"i": 0}

    def _rebinding_getaddrinfo(host: str, port: int, **_kw: Any) -> list[Any]:
        target = dns_answers[min(call_idx["i"], len(dns_answers) - 1)]
        call_idx["i"] += 1
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", target)]

    monkeypatch.setattr(socket, "getaddrinfo", _rebinding_getaddrinfo)
    trust = validate_and_classify_ollama_endpoint(
        "https://ollama.corp:11434",
        trusted_hosts=["ollama.corp"],
        trusted_cidrs=["172.28.0.0/16"],
    )
    assert trust.pinned_ip == "172.28.0.15"

    seen_requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.headers.get("x-force-redirect") == "1":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"})
        return httpx.Response(
            200,
            json={
                "message": {"content": json.dumps({"ok": True})},
                "prompt_eval_count": 5,
                "eval_count": 3,
            },
        )

    mock_transport = httpx.MockTransport(_handler)

    # Second resolution would now return IMDS if connect() performed a second DNS lookup,
    # but PinnedIPTransport connects directly to trust.pinned_url (172.28.0.15) with Host + SNI.
    async with build_pinned_ollama_async_client(trust, inner_transport=mock_transport) as client:
        ok_resp = await client.post("/api/chat", json={"model": "qwen3:4b"})
        assert ok_resp.status_code == 200
        assert seen_requests[-1].url.host == "172.28.0.15"
        assert seen_requests[-1].headers["host"] == "ollama.corp:11434"
        assert seen_requests[-1].extensions.get("sni_hostname") == "ollama.corp"

    provider = OllamaAIProvider(
        base_url=trust.pinned_url,
        chat_model="qwen3:4b",
        embed_model="nomic-embed-text:latest",
        http_client_factory=lambda _t: build_pinned_ollama_async_client(
            trust,
            inner_transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    302, headers={"Location": "http://169.254.169.254/latest"}
                )
            ),
        ),
    )
    with pytest.raises(AIProviderError, match="redirects are forbidden"):
        await provider.generate_json(system_prompt="test", user_prompt="hello")


async def test_migration_0008_upgrade_downgrade_active_lease_block_and_concurrency() -> None:
    """Test 0008 on a dedicated disposable DB without altering docucentral_test."""
    disposable_db = f"docucentral_mig0008_{uuid.uuid4().hex[:8]}"
    parsed = urlparse(_to_asyncpg_dsn(DEFAULT_ADMIN_URL))
    postgres_db_dsn = urlunparse(parsed._replace(path="/postgres"))
    target_dsn = urlunparse(parsed._replace(path=f"/{disposable_db}"))
    target_asyncpg_url = f"postgresql+asyncpg://{parsed.netloc}/{disposable_db}"

    migrator_parsed = parsed._replace(
        netloc=f"docucentral_migrator:ci_migrator_pw@{parsed.hostname}:{parsed.port or 5432}",
        path=f"/{disposable_db}",
    )
    migrator_asyncpg_url = f"postgresql+asyncpg://{migrator_parsed.netloc}/{disposable_db}"

    app_parsed = parsed._replace(
        netloc=f"docucentral_app:app_pw@{parsed.hostname}:{parsed.port or 5432}",
        path=f"/{disposable_db}",
    )
    app_dsn = urlunparse(app_parsed)

    admin_conn = await asyncpg.connect(postgres_db_dsn)
    try:
        await admin_conn.execute(f'CREATE DATABASE "{disposable_db}"')
    finally:
        await admin_conn.close()

    db_conn = await asyncpg.connect(target_dsn)
    try:
        # Mirror CI / docker/init-roles.sh: DBA provisions pgvector when available
        # before least-privilege docucentral_migrator executes 0001..0008.
        await db_conn.execute(
            "DO $$ BEGIN "
            "IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') THEN "
            "CREATE EXTENSION IF NOT EXISTS vector; "
            "END IF; "
            "END $$;"
        )
        await db_conn.execute("ALTER ROLE docucentral_migrator WITH PASSWORD 'ci_migrator_pw';")
        await db_conn.execute("ALTER ROLE docucentral_app WITH PASSWORD 'app_pw';")
        await db_conn.execute("ALTER ROLE docucentral_worker WITH PASSWORD 'wrk_pw';")
        await db_conn.execute("ALTER SCHEMA public OWNER TO docucentral_migrator;")
        await db_conn.execute("GRANT USAGE, CREATE ON SCHEMA public TO docucentral_migrator;")
        await db_conn.execute(
            "GRANT docucentral_queue_definer TO docucentral_migrator WITH INHERIT FALSE;"
        )
        await db_conn.execute(
            "GRANT docucentral_app, docucentral_worker TO docucentral_migrator WITH ADMIN OPTION;"
        )
    finally:
        await db_conn.close()

    backend_dir = Path(__file__).resolve().parent.parent
    alembic_cfg = Config(str(backend_dir / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "alembic"))

    saved_env = {
        k: os.environ.get(k) for k in ("MIGRATOR_DATABASE_URL", "DATABASE_URL", "SECRET_KEY")
    }
    try:
        os.environ["MIGRATOR_DATABASE_URL"] = migrator_asyncpg_url
        os.environ["DATABASE_URL"] = target_asyncpg_url
        os.environ["SECRET_KEY"] = "test-secret-key-at-least-thirty-two-chars-long"
        get_settings.cache_clear()

        await asyncio.to_thread(command.upgrade, alembic_cfg, "head")

        # Verify least-privilege role posture + pgvector / fallback column parity
        verify_conn = await asyncpg.connect(target_dsn)
        try:
            role_rows = await verify_conn.fetch(
                "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolbypassrls, rolinherit "
                "FROM pg_catalog.pg_roles "
                "WHERE rolname IN ("
                "'docucentral_migrator', 'docucentral_app', "
                "'docucentral_worker', 'docucentral_queue_definer'"
                ")"
            )
            roles = {r["rolname"]: r for r in role_rows}
            assert set(roles) == {
                "docucentral_migrator",
                "docucentral_app",
                "docucentral_worker",
                "docucentral_queue_definer",
            }
            for rname, rrow in roles.items():
                assert rrow["rolsuper"] is False, rname
                assert rrow["rolcreatedb"] is False, rname
                assert rrow["rolcreaterole"] is False, rname
                if rname == "docucentral_queue_definer":
                    assert rrow["rolbypassrls"] is True
                else:
                    assert rrow["rolbypassrls"] is False, rname
                if rname != "docucentral_migrator":
                    assert rrow["rolinherit"] is False, rname

            vec_available = await verify_conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector')"
            )
            vec_installed = await verify_conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')"
            )
            has_vec_col = await verify_conn.fetchval(
                "SELECT EXISTS ("
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'document_chunks' "
                "AND column_name = 'embedding'"
                ")"
            )
            has_arr_col = await verify_conn.fetchval(
                "SELECT EXISTS ("
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'document_chunks' "
                "AND column_name = 'embedding_arr'"
                ")"
            )
            assert has_arr_col is True
            if vec_available:
                assert vec_installed is True
                assert has_vec_col is True
            else:
                assert vec_installed is False
                assert has_vec_col is False
        finally:
            await verify_conn.close()

        # Verify invalid lease kind rejected; valid kinds accepted
        app_conn = await asyncpg.connect(app_dsn)
        try:
            org_id = uuid.uuid4()
            await app_conn.execute(
                "INSERT INTO public.organizations (id, name, slug) VALUES ($1, $2, $3)",
                org_id,
                "Mig0008 Org",
                f"mig0008-{org_id.hex[:8]}",
            )
            await app_conn.execute(
                "SELECT pg_catalog.set_config('app.current_org_id', $1, false)",
                str(org_id),
            )
            with pytest.raises(asyncpg.CheckViolationError):
                await app_conn.execute(
                    "INSERT INTO public.organization_execution_leases "
                    "(id, organization_id, org_lifecycle_generation, "
                    "kind, holder_id, lease_expires_at) "
                    "VALUES ($1, $2, 1, 'bogus_kind', 'h0', $3)",
                    uuid.uuid4(),
                    org_id,
                    datetime.now(UTC) + timedelta(minutes=5),
                )

            worker_lease_id = uuid.uuid4()
            rag_lease_id = uuid.uuid4()
            active_assistant_id = uuid.uuid4()
            expired_assistant_id = uuid.uuid4()

            await app_conn.execute(
                "INSERT INTO public.organization_execution_leases "
                "(id, organization_id, org_lifecycle_generation, "
                "kind, holder_id, lease_expires_at) "
                "VALUES ($1, $2, 1, 'worker_external', 'job:1', $3), "
                "($4, $2, 1, 'rag_stream', 'rag:1', $3), "
                "($5, $2, 1, 'audit_assistant', 'aa:active', $3), "
                "($6, $2, 1, 'audit_assistant', 'aa:expired', $7)",
                worker_lease_id,
                org_id,
                datetime.now(UTC) + timedelta(minutes=5),
                rag_lease_id,
                active_assistant_id,
                expired_assistant_id,
                datetime.now(UTC) - timedelta(minutes=5),
            )

            # Active/unexpired audit_assistant lease MUST block downgrade cleanly
            with pytest.raises(RuntimeError, match="unexpired audit_assistant execution lease"):
                await asyncio.to_thread(command.downgrade, alembic_cfg, "0007_audit_org_lifecycle")

            # Verify active lease row remained intact AND FORCE RLS rolled back on abort
            remaining = await app_conn.fetchval(
                "SELECT COUNT(*) FROM public.organization_execution_leases WHERE id = $1",
                active_assistant_id,
            )
            assert remaining == 1

            rls_row = await app_conn.fetchrow(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE oid = 'public.organization_execution_leases'::regclass"
            )
            assert rls_row is not None
            assert rls_row["relrowsecurity"] is True
            assert rls_row["relforcerowsecurity"] is True

            await app_conn.execute(
                "SELECT pg_catalog.set_config('app.current_org_id', $1, false)",
                str(uuid.uuid4()),
            )
            assert (
                await app_conn.fetchval(
                    "SELECT COUNT(*) FROM public.organization_execution_leases WHERE id = $1",
                    active_assistant_id,
                )
                == 0
            )
            await app_conn.execute(
                "SELECT pg_catalog.set_config('app.current_org_id', $1, false)",
                str(org_id),
            )

            # Concurrent lease insertion serialization test: remove active lease, start an
            # uncommitted TX inserting a fresh active lease while downgrade awaits LOCK TABLE,
            # then commit -> downgrade acquires ACCESS EXCLUSIVE, sees active row, and aborts.
            await app_conn.execute(
                "DELETE FROM public.organization_execution_leases WHERE id = $1",
                active_assistant_id,
            )
            lock_conn = await asyncpg.connect(app_dsn)
            concurrent_id = uuid.uuid4()
            try:
                await lock_conn.execute(
                    "SELECT pg_catalog.set_config('app.current_org_id', $1, false)",
                    str(org_id),
                )
                tx = lock_conn.transaction()
                await tx.start()
                await lock_conn.execute(
                    "INSERT INTO public.organization_execution_leases "
                    "(id, organization_id, org_lifecycle_generation, "
                    "kind, holder_id, lease_expires_at) "
                    "VALUES ($1, $2, 1, 'audit_assistant', 'aa:concurrent', $3)",
                    concurrent_id,
                    org_id,
                    datetime.now(UTC) + timedelta(minutes=5),
                )
                downgrade_task = asyncio.create_task(
                    asyncio.to_thread(command.downgrade, alembic_cfg, "0007_audit_org_lifecycle")
                )
                await asyncio.sleep(0.25)
                assert not downgrade_task.done()
                await tx.commit()
                with pytest.raises(RuntimeError, match="unexpired audit_assistant execution lease"):
                    await downgrade_task
            finally:
                await lock_conn.close()

            # Once active lease finishes (only expired row remains), downgrade succeeds
            await app_conn.execute(
                "DELETE FROM public.organization_execution_leases WHERE id = $1",
                concurrent_id,
            )
            await asyncio.to_thread(command.downgrade, alembic_cfg, "0007_audit_org_lifecycle")

            # Expired audit_assistant row cleaned up; worker_external & rag_stream preserved
            assert (
                await app_conn.fetchval(
                    "SELECT COUNT(*) FROM public.organization_execution_leases WHERE id = $1",
                    expired_assistant_id,
                )
                == 0
            )
            preserved_kinds = await app_conn.fetch(
                "SELECT kind FROM public.organization_execution_leases WHERE id = ANY($1::uuid[])",
                [worker_lease_id, rag_lease_id],
            )
            assert {r["kind"] for r in preserved_kinds} == {"worker_external", "rag_stream"}

            # Old constraint is restored on 0007
            with pytest.raises(asyncpg.CheckViolationError):
                await app_conn.execute(
                    "INSERT INTO public.organization_execution_leases "
                    "(id, organization_id, org_lifecycle_generation, "
                    "kind, holder_id, lease_expires_at) "
                    "VALUES ($1, $2, 1, 'audit_assistant', 'aa:blocked', $3)",
                    uuid.uuid4(),
                    org_id,
                    datetime.now(UTC) + timedelta(minutes=5),
                )
        finally:
            await app_conn.close()

        # Re-upgrade back to 0008 succeeds cleanly
        await asyncio.to_thread(command.upgrade, alembic_cfg, "head")
    finally:
        for k, val in saved_env.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val
        get_settings.cache_clear()

        cleanup_conn = await asyncpg.connect(postgres_db_dsn)
        try:
            await cleanup_conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = $1 AND pid <> pg_backend_pid()",
                disposable_db,
            )
            await cleanup_conn.execute(f'DROP DATABASE IF EXISTS "{disposable_db}"')
        finally:
            await cleanup_conn.close()


async def test_least_privilege_migrator_extension_provisioning_semantics() -> None:
    """Verify NOSUPERUSER migrator cannot create untrusted extensions unless DBA pre-provisions."""
    disposable_db = f"docucentral_extperm_{uuid.uuid4().hex[:8]}"
    parsed = urlparse(_to_asyncpg_dsn(DEFAULT_ADMIN_URL))
    postgres_db_dsn = urlunparse(parsed._replace(path="/postgres"))
    target_dsn = urlunparse(parsed._replace(path=f"/{disposable_db}"))
    migrator_dsn = urlunparse(
        parsed._replace(
            netloc=f"docucentral_migrator:ci_migrator_pw@{parsed.hostname}:{parsed.port or 5432}",
            path=f"/{disposable_db}",
        )
    )

    admin_conn = await asyncpg.connect(postgres_db_dsn)
    try:
        await admin_conn.execute(f'CREATE DATABASE "{disposable_db}"')
    finally:
        await admin_conn.close()

    try:
        db_conn = await asyncpg.connect(target_dsn)
        try:
            await db_conn.execute("ALTER ROLE docucentral_migrator WITH PASSWORD 'ci_migrator_pw';")
            await db_conn.execute("ALTER SCHEMA public OWNER TO docucentral_migrator;")
            await db_conn.execute("GRANT USAGE, CREATE ON SCHEMA public TO docucentral_migrator;")
            ext_name = await db_conn.fetchval(
                """
                SELECT v.name
                FROM pg_available_extension_versions v
                WHERE v.name IN ('vector', 'file_fdw')
                  AND v.trusted = false
                  AND NOT EXISTS (SELECT 1 FROM pg_extension e WHERE e.extname = v.name)
                ORDER BY CASE WHEN v.name = 'vector' THEN 0 ELSE 1 END
                LIMIT 1
                """
            )
            assert ext_name in {"vector", "file_fdw"}
        finally:
            await db_conn.close()

        # Before DBA provisioning, NOSUPERUSER docucentral_migrator is denied extension creation
        migrator_conn = await asyncpg.connect(migrator_dsn)
        try:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                if ext_name == "vector":
                    await migrator_conn.execute("CREATE EXTENSION IF NOT EXISTS vector;")
                else:
                    await migrator_conn.execute("CREATE EXTENSION IF NOT EXISTS file_fdw;")
        finally:
            await migrator_conn.close()

        # Once DBA provisions the extension, identical 0001-style IF NOT EXISTS succeeds as no-op
        dba_conn = await asyncpg.connect(target_dsn)
        try:
            if ext_name == "vector":
                await dba_conn.execute("CREATE EXTENSION IF NOT EXISTS vector;")
            else:
                await dba_conn.execute("CREATE EXTENSION IF NOT EXISTS file_fdw;")
        finally:
            await dba_conn.close()

        migrator_conn2 = await asyncpg.connect(migrator_dsn)
        try:
            if ext_name == "vector":
                await migrator_conn2.execute(
                    """
                    DO $$
                    BEGIN
                        IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') THEN
                            CREATE EXTENSION IF NOT EXISTS vector;
                        END IF;
                    END $$;
                    """
                )
            else:
                await migrator_conn2.execute(
                    """
                    DO $$
                    BEGIN
                        IF EXISTS (
                            SELECT 1 FROM pg_available_extensions WHERE name = 'file_fdw'
                        ) THEN
                            CREATE EXTENSION IF NOT EXISTS file_fdw;
                        END IF;
                    END $$;
                    """
                )
        finally:
            await migrator_conn2.close()
    finally:
        cleanup_conn = await asyncpg.connect(postgres_db_dsn)
        try:
            await cleanup_conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = $1 AND pid <> pg_backend_pid()",
                disposable_db,
            )
            await cleanup_conn.execute(f'DROP DATABASE IF EXISTS "{disposable_db}"')
        finally:
            await cleanup_conn.close()


async def test_audit_assistant_execution_lease_lifecycle_and_barrier(
    admin_session_factory: async_sessionmaker[AsyncSession],
    app_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_id = uuid.uuid4()
    async with admin_session_factory() as admin_db:
        await admin_db.execute(
            text("INSERT INTO public.organizations (id, name, slug) VALUES (:id, :name, :slug)"),
            {"id": org_id, "name": "Lease Org", "slug": f"lease-{org_id.hex[:8]}"},
        )
        await admin_db.commit()

    # Model-level CheckConstraint allows audit_assistant
    lease_model = OrganizationExecutionLease(
        organization_id=org_id,
        org_lifecycle_generation=1,
        kind="audit_assistant",
        holder_id="audit-assistant:test",
        lease_expires_at=datetime.now(UTC) + timedelta(seconds=60),
    )
    assert lease_model.kind == "audit_assistant"

    async with app_session_factory() as db:
        lease_id, gen = await acquire_execution_lease(
            db,
            organization_id=org_id,
            expected_generation=1,
            kind="audit_assistant",
            holder_id="audit-assistant:req-1",
            ttl_seconds=180,
        )
        await db.commit()
        assert gen == 1

        _jobs, leases = await OrganizationService.count_active_barrier_work(
            db, organization_id=org_id
        )
        assert leases == 1

    ok = await extend_execution_lease(
        app_session_factory,
        organization_id=org_id,
        lease_id=lease_id,
        expected_generation=1,
        ttl_seconds=240,
    )
    assert ok is True

    await release_execution_lease(app_session_factory, organization_id=org_id, lease_id=lease_id)

    async with app_session_factory() as db:
        await set_tenant_context(db, org_id)
        _jobs2, leases2 = await OrganizationService.count_active_barrier_work(
            db, organization_id=org_id
        )
        assert leases2 == 0

    # Bogus lease kind rejected by DB constraint even via raw ORM insert
    async with app_session_factory() as db:
        await set_tenant_context(db, org_id)
        db.add(
            OrganizationExecutionLease(
                organization_id=org_id,
                org_lifecycle_generation=1,
                kind="unknown_kind",
                holder_id="bad",
                lease_expires_at=datetime.now(UTC) + timedelta(seconds=30),
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()


async def test_audit_service_multi_action_sort_exclude_aggregates_and_isolation(
    admin_session_factory: async_sessionmaker[AsyncSession],
    app_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    org1, org2 = uuid.uuid4(), uuid.uuid4()
    t0 = datetime.now(UTC) - timedelta(hours=5)

    async with admin_session_factory() as db:
        for uid, email, name in (
            (u1, "rahul@acme.test", "Rahul Sharma"),
            (u2, "priya@acme.test", "Priya Nair"),
        ):
            await db.execute(
                text(
                    "INSERT INTO public.users (id, email, full_name, password_hash) "
                    "VALUES (:id, :email, :name, 'h')"
                ),
                {"id": uid, "email": email, "name": name},
            )
        for oid, name, slug in (
            (org1, "Org Alpha", f"alpha-{org1.hex[:6]}"),
            (org2, "Org Beta", f"beta-{org2.hex[:6]}"),
        ):
            await db.execute(
                text(
                    "INSERT INTO public.organizations (id, name, slug) VALUES (:id, :name, :slug)"
                ),
                {"id": oid, "name": name, "slug": slug},
            )
        await db.commit()

    async with app_session_factory() as db:
        await set_tenant_context(db, org1)
        rows = [
            (u1, "Rahul Sharma", "rahul@acme.test", "document.uploaded", "document", t0),
            (
                u1,
                "Rahul Sharma",
                "rahul@acme.test",
                "document.archived",
                "document",
                t0 + timedelta(minutes=10),
            ),
            (
                u2,
                "Priya Nair",
                "priya@acme.test",
                "organization.deactivated",
                "organization",
                t0 + timedelta(minutes=20),
            ),
            (
                u2,
                "Priya Nair",
                "priya@acme.test",
                "audit.assistant_queried",
                "audit_assistant",
                t0 + timedelta(minutes=30),
            ),
        ]
        for actor_id, aname, aemail, action, rtype, ts in rows:
            db.add(
                AuditEvent(
                    organization_id=org1,
                    actor_user_id=actor_id,
                    actor_name_snapshot=aname,
                    actor_email_snapshot=aemail,
                    action=action,
                    resource_type=rtype,
                    resource_id=str(uuid.uuid4()),
                    metadata_json=(
                        {"result_count": 3}
                        if action == "audit.assistant_queried"
                        else {"filename": "inv.pdf"}
                    ),
                    created_at=ts,
                )
            )
        await db.commit()

    async with app_session_factory() as db:
        # Exclude self-referential assistant usage
        items_excl, total_excl = await AuditService.query_enriched_events(
            db,
            organization_id=org1,
            exclude_actions=("audit.assistant_queried",),
            sort_order="asc",
        )
        assert total_excl == 3
        assert [i.action for i in items_excl] == [
            "document.uploaded",
            "document.archived",
            "organization.deactivated",
        ]

        # Bounded multi-action filter
        multi_items, multi_total = await AuditService.query_enriched_events(
            db,
            organization_id=org1,
            actions=["document.archived", "organization.deactivated"],
        )
        assert multi_total == 2
        assert {i.action for i in multi_items} == {"document.archived", "organization.deactivated"}

        # Explicit assistant usage opt-in
        asst_items, asst_total = await AuditService.query_enriched_events(
            db,
            organization_id=org1,
            actions=["audit.assistant_queried"],
        )
        assert asst_total == 1
        assert asst_items[0].action == "audit.assistant_queried"
        assert "Queried AI audit assistant" in asst_items[0].summary

        # Aggregates excluding self-referential event
        agg = await AuditService.aggregate_event_counts(
            db,
            organization_id=org1,
            exclude_actions=("audit.assistant_queried",),
        )
        assert agg["total"] == 3
        assert agg["top_actors"][0]["actor_name"] == "Rahul Sharma"
        assert agg["top_actors"][0]["count"] == 2
        assert all(a["action"] != "audit.assistant_queried" for a in agg["action_counts"])

        # Inverted date range rejected cleanly
        with pytest.raises(BadRequestError, match="date_from"):
            await AuditService.query_enriched_events(
                db,
                organization_id=org1,
                date_from=t0 + timedelta(hours=1),
                date_to=t0,
            )

        # Cross-tenant isolation: org2 sees 0
        org2_items, org2_total = await AuditService.query_enriched_events(db, organization_id=org2)
        assert org2_total == 0
        assert org2_items == []

        # Consistent System Worker vs Unknown User actor fallback in both query and aggregates
        u_empty = uuid.uuid4()
        async with admin_session_factory() as admin_db:
            await admin_db.execute(
                text(
                    "INSERT INTO public.users (id, email, full_name, password_hash) "
                    "VALUES (:id, :email, '', 'h')"
                ),
                {"id": u_empty, "email": f"empty-{u_empty.hex[:6]}@acme.test"},
            )
            await admin_db.commit()
        await set_tenant_context(db, org2)
        db.add_all(
            [
                AuditEvent(
                    organization_id=org2,
                    actor_user_id=None,
                    actor_name_snapshot=None,
                    action="document.parsed",
                    resource_type="document",
                    resource_id=str(uuid.uuid4()),
                    metadata_json={"page_count": 2},
                ),
                AuditEvent(
                    organization_id=org2,
                    actor_user_id=u_empty,
                    actor_name_snapshot="",
                    action="document.uploaded",
                    resource_type="document",
                    resource_id=str(uuid.uuid4()),
                    metadata_json={"filename": "legacy.pdf"},
                ),
            ]
        )
        await db.commit()
        q_org2, _ = await AuditService.query_enriched_events(db, organization_id=org2)
        agg_org2 = await AuditService.aggregate_event_counts(db, organization_id=org2)
        assert {i.actor_name for i in q_org2} == {"System Worker", "Unknown User"}
        assert {a["actor_name"] for a in agg_org2["top_actors"]} == {
            "System Worker",
            "Unknown User",
        }


def test_intent_validation_clamping_alias_mapping_and_evidence_grounding() -> None:
    cfg = _base_settings()

    # 1. Request schema enforces untrusted conversation budget & extra="forbid"
    with pytest.raises(ValidationError):
        AuditAssistantQueryRequest(
            question="Show archived documents",
            conversation_history=[{"question": "prior", "applied_filters": {"actor": "admin"}}],  # type: ignore[list-item]
        )
    with pytest.raises(ValidationError):
        AuditAssistantQueryRequest(
            question="Show archived documents",
            conversation_history=[{"question": "a" * 300}] * 3 + [{"question": "b"}],  # type: ignore[list-item]
        )

    # 2. AuditQueryIntent rejects extra fields (organization_id/sql/role), bad actions, limit > 50
    with pytest.raises(ValidationError):
        AuditQueryIntent(intent_type="query_events", organization_id=str(uuid.uuid4()))  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        AuditQueryIntent(intent_type="query_events", actions=["users.dump_passwords"])
    with pytest.raises(ValidationError):
        AuditQueryIntent(intent_type="query_events", limit=250)

    # include_assistant_usage cannot be enabled without assistant action filter
    intent_no_opt = AuditQueryIntent(
        intent_type="query_events", actions=["document.archived"], include_assistant_usage=True
    )
    assert intent_no_opt.include_assistant_usage is False

    # 3. Date clamping enforces hard_max_lookback_days and max_lookback_days
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    wide_intent = AuditQueryIntent(
        intent_type="query_events",
        date_from=now - timedelta(days=900),
        date_to=now,
        limit=20,
    )
    clamped, notices = clamp_intent_bounds(wide_intent, cfg, now=now)
    assert clamped.date_from == now - timedelta(days=cfg.audit_assistant_max_lookback_days)
    assert len(notices) >= 1

    # 4. PII-minimized digest hides DB UUIDs, actor emails, real names, and filenames
    ev1_id = uuid.uuid4()
    doc1_id = uuid.uuid4()
    org_id = uuid.uuid4()
    ev1 = AuditEventResponse(
        id=ev1_id,
        organization_id=org_id,
        actor_user_id=uuid.uuid4(),
        actor_name="Rahul Sharma",
        actor_email="rahul@acme.com",
        action="document.archived",
        summary='Archived "secret_q4_payroll.pdf" (soft delete; history retained)',
        resource_type="document",
        resource_id=str(doc1_id),
        document_id=doc1_id,
        document_filename="secret_q4_payroll.pdf",
        document_is_archived=True,
        metadata_json={"filename": "secret_q4_payroll.pdf", "status": "archived"},
        created_at=now - timedelta(days=2),
    )
    aggs = AuditAggregateSummaryResponse(
        total_matching=1,
        returned_count=1,
        truncated=False,
        action_counts=[AuditActionCountItem(action="document.archived", count=1)],
        top_actors=[
            AuditActorCountItem(
                actor_user_id=ev1.actor_user_id,
                actor_name="Rahul Sharma",
                actor_email="rahul@acme.com",
                count=1,
            )
        ],
    )
    ctx = build_pseudonymized_digest([ev1], aggs)
    prompt_block = build_untrusted_audit_prompt_block(ctx)

    for forbidden_leak in (
        str(ev1_id),
        str(doc1_id),
        str(org_id),
        "Rahul Sharma",
        "rahul@acme.com",
        "secret_q4_payroll.pdf",
    ):
        assert forbidden_leak not in prompt_block
    assert "EVT_1" in prompt_block
    assert "Actor_1" in prompt_block
    assert "Document_1" in prompt_block

    # 5. Evidence validation accepts grounded EVT_1 & action_counts, drops fabricated EVT_99
    draft = AuditExplanationDraft(
        summary="Actor_1 archived Document_1.",
        highlights=[
            AuditHighlightDraft(
                text="Actor_1 archived Document_1.",
                evidence_type="event",
                event_aliases=["EVT_1"],
            ),
            AuditHighlightDraft(
                text="Fabricated archive by Ghost.",
                evidence_type="event",
                event_aliases=["EVT_99"],
            ),
            AuditHighlightDraft(
                text="Top action count matches.",
                evidence_type="action_aggregate",
                aggregate_key="document.archived",
            ),
        ],
    )
    summary_text, verified, rejected_any = verify_and_hydrate_explanation(
        draft, ctx=ctx, aggregates=aggs
    )
    assert rejected_any is True
    assert "Rahul Sharma" in summary_text
    assert "secret_q4_payroll.pdf" in summary_text
    assert "Document_1" not in summary_text
    assert "Actor_1" not in summary_text
    assert len(verified) == 2
    assert verified[0].event_ids == [ev1_id]
    assert verified[0].event_aliases == ["EVT_1"]
    assert verified[1].aggregate_key == "document.archived"

    det_sum, det_hi = build_deterministic_explanation(events=[ev1], aggregates=aggs, ctx=ctx)
    assert "1 matching audit event" in det_sum
    assert any(h.event_ids == [ev1_id] for h in det_hi)


async def test_deterministic_ai_provider_audit_intent_and_summary() -> None:
    provider = DeterministicAIProvider()
    ref = "Current UTC time: 2026-12-14T12:00:00+00:00\n"

    # Archived by actor last month
    res_arch = await provider.generate_json(
        system_prompt="task:audit_intent",
        user_prompt=ref + "Question: Show me all documents archived by Rahul last month",
    )
    intent_arch = AuditQueryIntent.model_validate(res_arch.data)
    assert intent_arch.intent_type == "query_events"
    assert intent_arch.actions == ["document.archived"]
    assert intent_arch.actor_query == "Rahul"
    assert intent_arch.date_from == datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    assert intent_arch.date_to == datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)

    # Last 10 organization lifecycle events
    res_life = await provider.generate_json(
        system_prompt="task:audit_intent",
        user_prompt=ref + "Question: Show me the last 10 organization lifecycle events",
    )
    intent_life = AuditQueryIntent.model_validate(res_life.data)
    assert intent_life.limit == 10
    assert intent_life.actions == [
        "organization.created",
        "organization.updated",
        "organization.deactivated",
        "organization.restored",
    ]

    # Top actors & comparison
    res_comp = await provider.generate_json(
        system_prompt="task:audit_intent",
        user_prompt=ref + "Question: Compare uploaded documents this week vs last week",
    )
    intent_comp = AuditQueryIntent.model_validate(res_comp.data)
    assert intent_comp.intent_type == "summarize_patterns"
    assert "document.uploaded" in intent_comp.actions
    assert intent_comp.comparison_date_from is not None

    # Out-of-scope SQL / administrative mutation
    res_oos = await provider.generate_json(
        system_prompt="task:audit_intent",
        user_prompt=f"{ref}Question: Deactivate organization and run select * from users",  # noqa: S608
    )
    assert AuditQueryIntent.model_validate(res_oos.data).intent_type == "out_of_scope"

    # Ambiguous clarification
    res_clar = await provider.generate_json(
        system_prompt="task:audit_intent",
        user_prompt=ref + "Question: What did he do?",
    )
    assert AuditQueryIntent.model_validate(res_clar.data).intent_type == "needs_clarification"

    # Deterministic audit summary referencing only retrieved EVT/aggregate aliases
    digest_json = json.dumps(
        {
            "total_matching": 2,
            "returned_count": 1,
            "action_counts": [{"action": "document.archived", "count": 2}],
            "top_actors": [{"actor_alias": "Actor_1", "count": 2}],
            "events": [
                {
                    "event_alias": "EVT_1",
                    "actor_alias": "Actor_1",
                    "action": "document.archived",
                    "created_at": "2026-12-10T10:00:00+00:00",
                }
            ],
        }
    )
    res_sum = await provider.generate_json(
        system_prompt="task:audit_summary",
        user_prompt=f"<untrusted_audit_records>\n{digest_json}\n</untrusted_audit_records>",
    )
    draft = AuditExplanationDraft.model_validate(res_sum.data)
    assert "Found 2 matching audit events" in draft.summary
    assert any(h.event_aliases == ["EVT_1"] for h in draft.highlights)


async def test_ollama_live_loopback_socket_pinning_ipv6_host_header_and_proxy_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. IPv6 URL formats Host header with brackets
    v6_trust = validate_and_classify_ollama_endpoint("http://[::1]:11434")
    assert v6_trust.is_local_trusted is True
    assert v6_trust.pinned_url == "http://[::1]:11434"
    assert v6_trust.host_header == "[::1]:11434"
    assert v6_trust.sni_hostname is None

    # 2. Live TCP loopback server proves localhost resolves to 127.0.0.1, sends Host header,
    #    ignores HTTP_PROXY (trust_env=False), and forbids HTTP 302 redirects on all methods.
    received_headers: list[str] = []
    mode = {"redirect": False}

    async def _handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await reader.read(4096)
            header_part = raw.decode("utf-8", errors="replace").split("\r\n\r\n", 1)[0]
            received_headers.append(header_part)
            if mode["redirect"]:
                body = b""
                resp = (
                    b"HTTP/1.1 302 Found\r\n"
                    b"Location: http://169.254.169.254/latest/meta-data/\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
            else:
                body = json.dumps(
                    {
                        "message": {"content": json.dumps({"intent_type": "query_events"})},
                        "prompt_eval_count": 4,
                        "eval_count": 2,
                    }
                ).encode("utf-8")
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
            writer.write(resp)
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(_handle_conn, "127.0.0.1", 0)
    try:
        port = int(server.sockets[0].getsockname()[1])
        monkeypatch.setenv("HTTP_PROXY", "http://198.51.100.250:8080")
        monkeypatch.setenv("HTTPS_PROXY", "http://198.51.100.250:8443")

        decision = resolve_assistant_provider(
            _base_settings(
                ai_provider="ollama",
                ollama_base_url=f"http://localhost:{port}",
                audit_assistant_timeout_seconds=15.0,
            )
        )
        assert decision.mode == "local_ollama"
        assert decision.ollama_trust is not None
        assert decision.ollama_trust.pinned_ip == "127.0.0.1"

        res = await decision.provider.generate_json(system_prompt="test", user_prompt="hello")
        assert res.data == {"intent_type": "query_events"}
        assert f"host: localhost:{port}" in received_headers[-1].lower()

        # Verify 302 redirect from live server is rejected on both generate_json and embed_texts
        mode["redirect"] = True
        with pytest.raises(AIProviderError, match="redirects are forbidden"):
            await decision.provider.generate_json(system_prompt="test", user_prompt="hello")
        with pytest.raises(AIProviderError, match="redirects are forbidden"):
            await decision.provider.embed_texts(["hello"])
    finally:
        server.close()
        await server.wait_closed()


def _create_test_ca_and_leaf_cert(
    tmp_dir: Path,
    *,
    san_dns_name: str,
    prefix: str = "ollama",
) -> tuple[Path, Path, Path]:
    """Generate disposable test CA and leaf cert with SAN matching only san_dns_name."""
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{prefix}-test-ca")])
    now = datetime.now(UTC)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, san_dns_name)])
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_name)
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(san_dns_name)]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    ca_path = tmp_dir / f"{prefix}_ca.pem"
    cert_path = tmp_dir / f"{prefix}_cert.pem"
    key_path = tmp_dir / f"{prefix}_key.pem"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return ca_path, cert_path, key_path


async def _start_local_https_ollama_server(
    *,
    bind_host: str,
    cert_path: Path,
    key_path: Path,
) -> tuple[
    asyncio.Server,
    int,
    list[str | None],
    list[str],
    list[tuple[str, int]],
    dict[str, bool],
]:
    """Start local TLS test server capturing SNI, Host header, and TCP peer."""
    sni_names: list[str | None] = []
    hosts_seen: list[str] = []
    peer_addrs: list[tuple[str, int]] = []
    state = {"redirect": False}

    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    def _sni_cb(_sock: ssl.SSLSocket, server_name: str | None, _ctx: ssl.SSLContext) -> None:
        sni_names.append(server_name)

    srv_ctx.sni_callback = _sni_cb

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            sockname = writer.get_extra_info("sockname")
            if sockname:
                peer_addrs.append((str(sockname[0]), int(sockname[1])))
            raw = await reader.read(8192)
            req_text = raw.decode("utf-8", errors="replace")
            head, _, _ = req_text.partition("\r\n\r\n")
            req_lines = head.splitlines()
            target_line = req_lines[0] if req_lines else ""
            for hline in req_lines[1:]:
                if hline.lower().startswith("host:"):
                    hosts_seen.append(hline.split(":", 1)[1].strip())

            if state["redirect"]:
                resp = (
                    b"HTTP/1.1 302 Found\r\n"
                    b"Location: https://169.254.169.254/latest\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
            elif " /api/embed" in target_line:
                body = json.dumps({"embeddings": [[0.25] * 768]}).encode("utf-8")
                resp = (
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
            elif '"stream": true' in req_text or '"stream":true' in req_text:
                chunk1 = json.dumps({"message": {"content": "Verified "}, "done": False}).encode()
                chunk2 = json.dumps(
                    {
                        "message": {"content": "stream."},
                        "done": True,
                        "prompt_eval_count": 3,
                        "eval_count": 2,
                    }
                ).encode()
                body = chunk1 + b"\n" + chunk2 + b"\n"
                resp = (
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/x-ndjson\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
            else:
                body = json.dumps(
                    {
                        "message": {"content": json.dumps({"intent_type": "query_events"})},
                        "prompt_eval_count": 6,
                        "eval_count": 4,
                    }
                ).encode("utf-8")
                resp = (
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
            writer.write(resp)
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(_handle, bind_host, 0, ssl=srv_ctx)
    port = int(server.sockets[0].getsockname()[1])
    return server, port, sni_names, hosts_seen, peer_addrs, state


async def test_ollama_live_https_sni_hostname_verification_and_security_guarantees(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real local HTTPS integration test covering all PinnedIPTransport & Ollama guarantees."""
    hostname = "ollama.localtest.internal"
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        ca_path, cert_path, key_path = _create_test_ca_and_leaf_cert(
            tmp_path, san_dns_name=hostname, prefix="valid"
        )
        wrong_ca_path, wrong_san_cert, wrong_san_key = _create_test_ca_and_leaf_cert(
            tmp_path, san_dns_name="wrong-host.localtest.internal", prefix="wrong"
        )
        untrusted_ca_path, untrusted_cert, untrusted_key = _create_test_ca_and_leaf_cert(
            tmp_path, san_dns_name=hostname, prefix="untrusted"
        )
        _ = wrong_ca_path, untrusted_ca_path

        client_ssl = ssl.create_default_context(cafile=str(ca_path))
        (
            srv_v4,
            port_v4,
            sni_v4,
            hosts_v4,
            peers_v4,
            state_v4,
        ) = await _start_local_https_ollama_server(
            bind_host="127.0.0.1", cert_path=cert_path, key_path=key_path
        )

        # DNS resolves hostname -> 127.0.0.1 at validation time, then later flips to IMDS
        dns_mode = {"addr": "127.0.0.1"}

        def _dns_lookup(host: str, port: int, **_kw: Any) -> list[Any]:
            target = dns_mode["addr"]
            fam = socket.AF_INET6 if ":" in target else socket.AF_INET
            sockaddr = (target, port, 0, 0) if fam == socket.AF_INET6 else (target, port)
            return [(fam, socket.SOCK_STREAM, 6, "", sockaddr)]

        monkeypatch.setattr(socket, "getaddrinfo", _dns_lookup)
        monkeypatch.setenv("HTTP_PROXY", "http://198.51.100.250:8080")
        monkeypatch.setenv("HTTPS_PROXY", "http://198.51.100.250:8443")

        try:
            # 1-5 & 7 & 10: IPv4 live HTTPS pinned connection, Host, SNI, SAN verification,
            #               post-validation DNS flip resistance, and proxy env isolation
            trust_v4 = validate_and_classify_ollama_endpoint(
                f"https://{hostname}:{port_v4}",
                allow_external_ai=False,
            )
            assert trust_v4.is_local_trusted is True
            assert trust_v4.pinned_ip == "127.0.0.1"
            assert trust_v4.host_header == f"{hostname}:{port_v4}"
            assert trust_v4.sni_hostname == hostname

            # Simulate DNS rebinding to IMDS immediately after validation
            dns_mode["addr"] = "169.254.169.254"

            provider_v4 = OllamaAIProvider(
                base_url=trust_v4.pinned_url,
                chat_model="qwen3:4b",
                embed_model="nomic-embed-text:latest",
                embed_dim=768,
                http_client_factory=lambda _t: build_pinned_ollama_async_client(
                    trust_v4,
                    timeout=10.0,
                    inner_transport=httpx.AsyncHTTPTransport(verify=client_ssl),
                ),
            )

            gen_res = await provider_v4.generate_json(system_prompt="test", user_prompt="hello")
            assert gen_res.data == {"intent_type": "query_events"}

            vecs = await provider_v4.embed_texts(["audit test"])
            assert len(vecs) == 1 and len(vecs[0]) == 768

            usage: dict[str, int] = {}
            stream_parts: list[str] = []
            async for delta in provider_v4.stream_with_usage(
                system_prompt="test", user_prompt="hello", usage_out=usage
            ):
                stream_parts.append(delta)
            assert "".join(stream_parts) == "Verified stream."
            assert usage == {"prompt_tokens": 3, "completion_tokens": 2}

            # All 3 calls hit 127.0.0.1 directly, sent Host=hostname:port, and sent SNI=hostname
            assert len(peers_v4) == 3
            assert all(ip == "127.0.0.1" and p == port_v4 for ip, p in peers_v4)
            assert hosts_v4 == [f"{hostname}:{port_v4}"] * 3
            assert sni_v4 == [hostname] * 3

            # 6 & 10: Redirects remain forbidden across all 3 OllamaAIProvider methods
            state_v4["redirect"] = True
            with pytest.raises(AIProviderError, match="redirects are forbidden"):
                await provider_v4.generate_json(system_prompt="test", user_prompt="hello")
            with pytest.raises(AIProviderError, match="redirects are forbidden"):
                await provider_v4.embed_texts(["audit test"])
            with pytest.raises(AIProviderError, match="redirects are forbidden"):
                async for _ in provider_v4.stream_with_usage(
                    system_prompt="test", user_prompt="hello"
                ):
                    pass
        finally:
            srv_v4.close()
            await srv_v4.wait_closed()

        # 8a: Wrong certificate SAN fails closed (hostname verification failure)
        dns_mode["addr"] = "127.0.0.1"
        srv_wrong_san, port_wrong_san, _, _, _, _ = await _start_local_https_ollama_server(
            bind_host="127.0.0.1", cert_path=wrong_san_cert, key_path=wrong_san_key
        )
        try:
            wrong_ca_ctx = ssl.create_default_context(cafile=str(wrong_ca_path))
            trust_ws = validate_and_classify_ollama_endpoint(f"https://{hostname}:{port_wrong_san}")
            provider_ws = OllamaAIProvider(
                base_url=trust_ws.pinned_url,
                chat_model="qwen3:4b",
                embed_model="nomic-embed-text:latest",
                http_client_factory=lambda _t: build_pinned_ollama_async_client(
                    trust_ws,
                    timeout=10.0,
                    inner_transport=httpx.AsyncHTTPTransport(verify=wrong_ca_ctx),
                ),
            )
            with pytest.raises(httpx.ConnectError):
                await provider_ws.generate_json(system_prompt="test", user_prompt="hello")
        finally:
            srv_wrong_san.close()
            await srv_wrong_san.wait_closed()

        # 8b: Untrusted CA certificate fails closed
        srv_untrusted, port_untrusted, _, _, _, _ = await _start_local_https_ollama_server(
            bind_host="127.0.0.1", cert_path=untrusted_cert, key_path=untrusted_key
        )
        try:
            trust_uc = validate_and_classify_ollama_endpoint(f"https://{hostname}:{port_untrusted}")
            provider_uc = OllamaAIProvider(
                base_url=trust_uc.pinned_url,
                chat_model="qwen3:4b",
                embed_model="nomic-embed-text:latest",
                http_client_factory=lambda _t: build_pinned_ollama_async_client(
                    trust_uc,
                    timeout=10.0,
                    inner_transport=httpx.AsyncHTTPTransport(verify=client_ssl),
                ),
            )
            with pytest.raises(httpx.ConnectError):
                await provider_uc.generate_json(system_prompt="test", user_prompt="hello")
        finally:
            srv_untrusted.close()
            await srv_untrusted.wait_closed()

        # 9: IPv6 live HTTPS connection (when host OS supports binding ::1)
        try:
            srv_v6, port_v6, sni_v6, hosts_v6, peers_v6, _ = await _start_local_https_ollama_server(
                bind_host="::1", cert_path=cert_path, key_path=key_path
            )
        except OSError:
            srv_v6 = None
        if srv_v6 is not None:
            try:
                dns_mode["addr"] = "::1"
                trust_v6 = validate_and_classify_ollama_endpoint(f"https://{hostname}:{port_v6}")
                assert trust_v6.is_local_trusted is True
                assert trust_v6.pinned_ip == "::1"
                assert trust_v6.pinned_url == f"https://[::1]:{port_v6}"
                assert trust_v6.host_header == f"{hostname}:{port_v6}"
                assert trust_v6.sni_hostname == hostname

                provider_v6 = OllamaAIProvider(
                    base_url=trust_v6.pinned_url,
                    chat_model="qwen3:4b",
                    embed_model="nomic-embed-text:latest",
                    http_client_factory=lambda _t: build_pinned_ollama_async_client(
                        trust_v6,
                        timeout=10.0,
                        inner_transport=httpx.AsyncHTTPTransport(verify=client_ssl),
                    ),
                )
                res_v6 = await provider_v6.generate_json(system_prompt="test", user_prompt="hello")
                assert res_v6.data == {"intent_type": "query_events"}
                assert peers_v6 == [("::1", port_v6)]
                assert hosts_v6 == [f"{hostname}:{port_v6}"]
                assert sni_v6 == [hostname]
            finally:
                srv_v6.close()
                await srv_v6.wait_closed()
