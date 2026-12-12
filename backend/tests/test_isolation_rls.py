"""Cross-tenant isolation, RLS, and connection-pool-reuse tests."""

import uuid
from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database import set_tenant_context


async def test_cross_org_api_isolation_returns_404(client: AsyncClient) -> None:
    # User Alpha creates Org Alpha
    await client.post(
        "/api/v1/auth/register",
        json={"email": "alpha@example.com", "full_name": "Alpha", "password": "Password123!"},
    )
    org_a = (await client.post("/api/v1/organizations", json={"name": "Org Alpha"})).json()["id"]
    await client.post("/api/v1/auth/logout")

    # User Beta creates Org Beta
    await client.post(
        "/api/v1/auth/register",
        json={"email": "beta@example.com", "full_name": "Beta", "password": "Password123!"},
    )
    org_b = (await client.post("/api/v1/organizations", json={"name": "Org Beta"})).json()["id"]

    # Beta attempting to access Org Alpha via X-Organization-Id or switch-org gets 404
    res_org = await client.get(
        "/api/v1/organizations/current", headers={"X-Organization-Id": org_a}
    )
    assert res_org.status_code == 404

    res_audit = await client.get("/api/v1/audit", headers={"X-Organization-Id": org_a})
    assert res_audit.status_code == 404

    res_switch = await client.post("/api/v1/auth/switch-org", json={"organization_id": org_a})
    assert res_switch.status_code == 404

    # Beta can access Org Beta normally
    res_b = await client.get("/api/v1/audit", headers={"X-Organization-Id": org_b})
    assert res_b.status_code == 200


async def test_rls_and_pool_reuse_zero_leakage(
    admin_session_factory: async_sessionmaker[AsyncSession],
    app_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify pool_size=1 connection reuse never leaks app.current_org_id across transactions."""
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    doc_a = uuid.uuid4()
    doc_b = uuid.uuid4()

    async with admin_session_factory() as db:
        await db.execute(
            text(
                "INSERT INTO public.organizations (id, name, slug) VALUES "
                "(:oa, 'Alpha', 'alpha'), (:ob, 'Beta', 'beta')"
            ),
            {"oa": str(org_a), "ob": str(org_b)},
        )
        await db.execute(
            text(
                "INSERT INTO public.audit_events (id, organization_id, action, resource_type) "
                "VALUES (:id1, :oa, 'a.act', 'doc'), (:id2, :ob, 'b.act', 'doc')"
            ),
            {
                "id1": str(uuid.uuid4()),
                "oa": str(org_a),
                "id2": str(uuid.uuid4()),
                "ob": str(org_b),
            },
        )
        await db.execute(
            text(
                "INSERT INTO public.job_idempotency_keys "
                "(organization_id, idempotency_key, document_id, job_type, status_snapshot) "
                "VALUES (:oa, 'ka', :da, 'parse', 'pending'), (:ob, 'kb', :db, 'parse', 'pending')"
            ),
            {"oa": str(org_a), "da": str(doc_a), "ob": str(org_b), "db": str(doc_b)},
        )
        await db.execute(
            text(
                "INSERT INTO public.processing_jobs "
                "(organization_id, document_id, job_type, idempotency_key) "
                "VALUES (:oa, :da, 'parse', 'ka'), (:ob, :db, 'parse', 'kb')"
            ),
            {"oa": str(org_a), "da": str(doc_a), "ob": str(org_b), "db": str(doc_b)},
        )
        await db.execute(
            text(
                "INSERT INTO public.upload_intents "
                "(intent_id, organization_id, document_id, storage_key, status, expires_at) "
                "VALUES (:ia, :oa, :da, 'k/a', 'staging', :exp), "
                "(:ib, :ob, :db, 'k/b', 'staging', :exp)"
            ),
            {
                "ia": str(uuid.uuid4()),
                "oa": str(org_a),
                "da": str(doc_a),
                "ib": str(uuid.uuid4()),
                "ob": str(org_b),
                "db": str(doc_b),
                "exp": datetime.now(UTC) + timedelta(minutes=10),
            },
        )
        await db.commit()

    # app_session_factory has pool_size=1, max_overflow=0 -> guarantees same physical connection
    async with app_session_factory() as s1:
        await set_tenant_context(s1, org_a)
        for tbl in ("audit_events", "job_idempotency_keys", "processing_jobs", "upload_intents"):
            cnt = (
                await s1.execute(text(f"SELECT count(*) FROM public.{tbl}"))  # noqa: S608
            ).scalar_one()
            assert cnt == 1
        await s1.commit()

    # Next checkout on the EXACT same pooled connection with NO org_id set must see 0 rows
    async with app_session_factory() as s2:
        current_setting = (
            await s2.execute(text("SELECT pg_catalog.current_setting('app.current_org_id', true)"))
        ).scalar_one()
        assert current_setting in (None, "")
        for tbl in ("audit_events", "job_idempotency_keys", "processing_jobs", "upload_intents"):
            cnt = (
                await s2.execute(text(f"SELECT count(*) FROM public.{tbl}"))  # noqa: S608
            ).scalar_one()
            assert cnt == 0
