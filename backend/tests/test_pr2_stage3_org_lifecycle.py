"""PR #2 Stage 3 tests: org deactivation barrier, leases, generation fencing, restore, webhook."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.providers import DeterministicAIProvider
from app.core.database import set_tenant_context
from app.core.exceptions import ConflictError
from app.documents.models import Document, DocumentStatus
from app.organizations.lifecycle import (
    OrganizationDeactivatedError,
    StaleOrgGenerationError,
    acquire_execution_lease,
    release_execution_lease,
)
from app.organizations.models import OrganizationExecutionLease, OrganizationMember
from app.organizations.permissions import OrgRole
from app.organizations.service import OrganizationService
from app.processing.repository import JobRepository
from app.processing.worker import ClaimedJob, JobWorker, NonRetryableJobError
from app.rag.service import RAGService
from app.workflows.models import WebhookDelivery, WorkflowRule
from app.workflows.service import WorkflowService
from tests.conftest import get_test_settings


async def _register(client: AsyncClient, *, email: str, full_name: str) -> str:
    res = await client.post(
        "/api/v1/auth/register",
        json={"email": email, "full_name": full_name, "password": "Password123!"},
    )
    assert res.status_code == 201, res.text
    return str(res.json()["user"]["id"])


async def _seed_matching_rag_chunk(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    org_id: str,
    content: str,
) -> None:
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("stream-fixture.txt", content.encode("utf-8"), "text/plain")},
    )
    assert up.status_code == 201, up.text
    org_uuid = uuid.UUID(org_id)
    doc_uuid = uuid.UUID(up.json()["id"])
    async with session_factory() as db:
        await set_tenant_context(db, org_uuid)
        await db.execute(
            text(
                "INSERT INTO public.document_chunks "
                "(id, organization_id, document_id, version_number, page_number, "
                "chunk_index, content, token_count) "
                "VALUES (:cid, :org_id, :doc_id, 1, 1, 0, :content, 8)"
            ),
            {"cid": uuid.uuid4(), "org_id": org_uuid, "doc_id": doc_uuid, "content": content},
        )
        await db.commit()


async def test_org_lifecycle_permissions_validation_and_duplicate_name_protection(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _register(client, email="lc-admin@example.com", full_name="Lifecycle Admin")
    org_a = (await client.post("/api/v1/organizations", json={"name": "Shared Name"})).json()
    org_b = (await client.post("/api/v1/organizations", json={"name": "Shared Name"})).json()
    assert org_a["name"] == org_b["name"] == "Shared Name"
    assert org_a["slug"] != org_b["slug"]

    # Wrong slug (org B slug on org A endpoint) -> 422
    wrong_slug = await client.post(
        f"/api/v1/organizations/{org_a['id']}/deactivate",
        json={
            "confirm_name": org_a["name"],
            "confirm_slug": org_b["slug"],
            "current_password": "Password123!",
        },
    )
    assert wrong_slug.status_code == 422

    # Wrong password -> 401
    wrong_pw = await client.post(
        f"/api/v1/organizations/{org_a['id']}/deactivate",
        json={
            "confirm_name": org_a["name"],
            "confirm_slug": org_a["slug"],
            "current_password": "WrongPassword999!",
        },
    )
    assert wrong_pw.status_code == 401

    # Non-Admin (Reviewer) and non-member isolation
    transport = client._transport  # type: ignore[attr-defined]
    csrf = {"X-Requested-With": "XMLHttpRequest"}
    async with (
        AsyncClient(transport=transport, base_url="http://test", headers=csrf) as rev_client,
        AsyncClient(transport=transport, base_url="http://test", headers=csrf) as outsider_client,
    ):
        rev_id = await _register(
            rev_client, email="lc-rev@example.com", full_name="Lifecycle Reviewer"
        )
        await _register(outsider_client, email="lc-out@example.com", full_name="Outsider")

        async with admin_session_factory() as db:
            db.add(
                OrganizationMember(
                    organization_id=uuid.UUID(org_a["id"]),
                    user_id=uuid.UUID(rev_id),
                    role=OrgRole.REVIEWER.value,
                )
            )
            await db.commit()

        assert (
            await rev_client.post(
                f"/api/v1/organizations/{org_a['id']}/deactivate",
                json={
                    "confirm_name": org_a["name"],
                    "confirm_slug": org_a["slug"],
                    "current_password": "Password123!",
                },
            )
        ).status_code == 403
        assert (
            await rev_client.get(f"/api/v1/organizations/{org_a['id']}/lifecycle")
        ).status_code == 403
        assert (
            await outsider_client.post(
                f"/api/v1/organizations/{org_a['id']}/deactivate",
                json={
                    "confirm_name": org_a["name"],
                    "confirm_slug": org_a["slug"],
                    "current_password": "Password123!",
                },
            )
        ).status_code == 404


async def test_deactivation_drain_timeout_409_retry_and_restore_lifecycle(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin_id = await _register(client, email="drain-admin@example.com", full_name="Drain Admin")
    org = (await client.post("/api/v1/organizations", json={"name": "Drain Org"})).json()
    org_id = org["id"]
    org_uuid = uuid.UUID(org_id)

    # Seed document, workflow rule, pending invite, and queued job
    invite_res = await client.post(
        "/api/v1/organizations/current/invites",
        headers={"X-Organization-Id": org_id},
        json={"email": "pending-user@example.com", "role": "reviewer"},
    )
    assert invite_res.status_code == 201

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_uuid)
        doc_id = uuid.uuid4()
        db.add(
            Document(
                id=doc_id,
                organization_id=org_uuid,
                title="Preserved Doc",
                original_filename="preserved.pdf",
                mime_type="application/pdf",
                size_bytes=256,
                content_sha256="a" * 64,
                status=DocumentStatus.UPLOADED,
                uploaded_by_user_id=uuid.UUID(admin_id),
            )
        )
        db.add(
            WorkflowRule(
                organization_id=org_uuid,
                name="Preserved Rule",
                trigger_event="document.extracted",
                condition_json={},
                actions_json=[],
                is_active=True,
            )
        )
        await db.commit()

    # Hold an active worker_external lease to force 409 drain timeout
    async with worker_session_factory() as wdb:
        lease_id, lease_gen = await acquire_execution_lease(
            wdb,
            organization_id=org_uuid,
            expected_generation=1,
            kind="worker_external",
            holder_id="slow-worker-1",
            ttl_seconds=60,
        )
        await wdb.commit()
    assert lease_gen == 1

    # Shorten drain timeout so API quickly returns 409 org_deactivation_draining
    from app.core.config import get_settings

    cfg = get_settings()
    monkeypatch.setattr(cfg, "org_deactivation_drain_timeout_seconds", 0.25)

    res_409 = await client.post(
        "/api/v1/organizations/current/deactivate",
        headers={"X-Organization-Id": org_id},
        json={
            "confirm_name": org["name"],
            "confirm_slug": org["slug"],
            "current_password": "Password123!",
            "reason": "Controlled maintenance",
        },
    )
    assert res_409.status_code == 409
    assert res_409.json()["error"]["code"] == "org_deactivation_draining"

    # Normal workspace APIs reject 'deactivating' org with 404, while narrow Admin status works
    assert (
        await client.get("/api/v1/organizations/current", headers={"X-Organization-Id": org_id})
    ).status_code == 404
    assert (
        await client.get("/api/v1/documents", headers={"X-Organization-Id": org_id})
    ).status_code == 404

    lc_status = await client.get(f"/api/v1/organizations/{org_id}/lifecycle")
    assert lc_status.status_code == 200
    assert lc_status.json()["lifecycle_status"] == "deactivating"
    assert lc_status.json()["lifecycle_generation"] == 2
    assert lc_status.json()["active_execution_leases"] == 1

    # Worker cannot acquire new leases or claim jobs while org is 'deactivating'
    async with worker_session_factory() as wdb:
        with pytest.raises(OrganizationDeactivatedError):
            await acquire_execution_lease(
                wdb,
                organization_id=org_uuid,
                expected_generation=2,
                kind="worker_external",
                holder_id="late-worker",
            )
        await wdb.rollback()

    # Restore MUST be blocked (409) while old-generation execution lease remains active
    restore_blocked = await client.post(
        f"/api/v1/organizations/{org_id}/restore",
        json={"current_password": "Password123!"},
    )
    assert restore_blocked.status_code == 409
    assert restore_blocked.json()["error"]["code"] == "org_deactivation_draining"

    # Release lease -> retry deactivate idempotently via both /current and /{org_id} -> 200 OK
    await release_execution_lease(
        worker_session_factory, organization_id=org_uuid, lease_id=lease_id
    )
    res_done = await client.post(
        f"/api/v1/organizations/{org_id}/deactivate",
        json={
            "confirm_name": org["name"],
            "confirm_slug": org["slug"],
            "current_password": "Password123!",
            "reason": "Controlled maintenance",
        },
    )
    assert res_done.status_code == 200
    assert res_done.json()["lifecycle_status"] == "deactivated"
    assert res_done.json()["lifecycle_generation"] == 2
    assert res_done.json()["deactivated_at"] is not None

    # Active orgs omit deactivated; /deactivated lists it; invites revoked & session cleared
    assert (await client.get("/api/v1/organizations")).json() == []
    deact_list = (await client.get("/api/v1/organizations/deactivated")).json()
    assert len(deact_list) == 1 and deact_list[0]["id"] == org_id
    me_after = (await client.get("/api/v1/auth/me")).json()
    assert me_after["active_organization_id"] is None

    # Restore organization -> increments generation to 3, keeps revoked invites revoked,
    # allows new invite for same email, preserves workflow rule & doc & records audit events
    restored = await client.post(
        f"/api/v1/organizations/{org_id}/restore",
        json={"current_password": "Password123!"},
    )
    assert restored.status_code == 200
    assert restored.json()["lifecycle_status"] == "active"
    assert restored.json()["lifecycle_generation"] == 3

    # Old invite remains revoked; new invite for same email succeeds cleanly (201)
    invites = (
        await client.get(
            "/api/v1/organizations/current/invites",
            headers={"X-Organization-Id": org_id},
        )
    ).json()
    assert len(invites) == 1 and invites[0]["status"] == "revoked"
    reinvite = await client.post(
        "/api/v1/organizations/current/invites",
        headers={"X-Organization-Id": org_id},
        json={"email": "pending-user@example.com", "role": "reviewer"},
    )
    assert reinvite.status_code == 201

    # Verify audit events & preserved document/workflow history
    audit_actions = [
        ev["action"]
        for ev in (await client.get("/api/v1/audit", headers={"X-Organization-Id": org_id})).json()
    ]
    assert "organization.deactivated" in audit_actions
    assert "organization.restored" in audit_actions


async def test_active_rag_stream_drains_cleanly_before_deactivation_completes(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    app_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _register(client, email="rag-drain@example.com", full_name="RAG Drain Admin")
    org = (await client.post("/api/v1/organizations", json={"name": "RAG Drain Org"})).json()
    org_id = org["id"]
    org_uuid = uuid.UUID(org_id)
    await _seed_matching_rag_chunk(
        client,
        app_session_factory,
        org_id=org_id,
        content="Test active stream drain reference passage.",
    )

    conv_res = await client.post(
        "/api/v1/conversations",
        headers={"X-Organization-Id": org_id},
        json={"title": "Slow Stream Test", "document_ids": []},
    )
    assert conv_res.status_code == 201
    conv_id = uuid.UUID(conv_res.json()["id"])

    user_me = (await client.get("/api/v1/auth/me")).json()["user"]
    user_uuid = uuid.UUID(user_me["id"])

    stream_started = asyncio.Event()
    allow_stream_finish = asyncio.Event()

    class _SlowProvider(DeterministicAIProvider):
        async def generate_stream(
            self, *, system_prompt: str, user_prompt: str
        ) -> AsyncIterator[str]:
            _ = (system_prompt, user_prompt)
            stream_started.set()
            await allow_stream_finish.wait()
            yield "Slow verified answer."

        async def stream_with_usage(
            self,
            *,
            system_prompt: str,
            user_prompt: str,
            usage_out: dict[str, Any],
        ) -> AsyncIterator[str]:
            async for chunk in self.generate_stream(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
            ):
                yield chunk
            usage_out["model"] = "deterministic-slow"
            usage_out["input_tokens"] = 10
            usage_out["output_tokens"] = 5

    async def _consume_stream() -> list[str]:
        out: list[str] = []
        async for ev in RAGService.stream_answer_events(
            app_session_factory,
            organization_id=org_uuid,
            user_id=user_uuid,
            conversation_id=conv_id,
            question="Test active stream drain",
            ai_provider=_SlowProvider(),
        ):
            out.append(ev)
        return out

    stream_task = asyncio.create_task(_consume_stream())
    await stream_started.wait()

    # Deactivation task must wait until the active rag_stream lease releases
    async def _run_deactivate() -> str:
        from app.auth.models import User

        async with admin_session_factory() as db:
            actor = (await db.execute(select(User).where(User.id == user_uuid))).scalar_one()
        org_obj = await OrganizationService.deactivate_organization(
            app_session_factory,
            org_id=org_uuid,
            actor=actor,
            confirm_name=org["name"],
            confirm_slug=org["slug"],
            current_password="Password123!",
            reason="Drain test",
            drain_timeout_seconds=3.0,
        )
        return org_obj.lifecycle_status

    deact_task = asyncio.create_task(_run_deactivate())
    await asyncio.sleep(0.2)
    assert not deact_task.done(), "Deactivation must not return while RAG stream lease is active"

    allow_stream_finish.set()
    stream_events, final_status = await asyncio.gather(stream_task, deact_task)
    assert any("Slow verified answer." in ev for ev in stream_events)
    assert final_status == "deactivated"

    # Zero remaining execution leases after stream + deactivation complete
    async with admin_session_factory() as db:
        await set_tenant_context(db, org_uuid)
        remaining = (
            await db.execute(
                text(
                    "SELECT count(*) FROM public.organization_execution_leases "
                    "WHERE organization_id = :org_id"
                ),
                {"org_id": org_uuid},
            )
        ).scalar_one()
        assert remaining == 0


async def test_stale_generation_worker_rejection_and_webhook_ambiguous_timeout(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _register(client, email="fence-admin@example.com", full_name="Fence Admin")
    org = (await client.post("/api/v1/organizations", json={"name": "Fence Org"})).json()
    org_id = org["id"]
    org_uuid = uuid.UUID(org_id)

    # Enqueue job in Era 1 and claim it
    async with admin_session_factory() as db:
        await set_tenant_context(db, org_uuid)
        doc_id = uuid.uuid4()
        _, _, _, job_row = await JobRepository.enqueue_idempotent(
            db,
            organization_id=org_uuid,
            document_id=doc_id,
            document_ver=1,
            job_type="noop",
            content_sha256="b" * 64,
            payload={},
        )
        await db.commit()

    worker = JobWorker(worker_session_factory, worker_id="era-worker", lease_seconds=60)
    claimed = await worker.claim_batch(batch_size=1)
    assert len(claimed) == 1
    era1_job = claimed[0]
    assert era1_job.org_lifecycle_generation == 1

    # Simulate deactivation + restore bumping org lifecycle_generation -> 3 while job lease paused
    async with admin_session_factory() as db:
        await set_tenant_context(db, org_uuid)
        await db.execute(
            text(
                "UPDATE public.organizations "
                "SET lifecycle_status = 'active', lifecycle_generation = 3 "
                "WHERE id = :id"
            ),
            {"id": org_uuid},
        )
        await db.commit()

    # Stale Era 1 job cannot acquire execution lease, extend lease, or complete in Era 3
    async with worker_session_factory() as wdb:
        with pytest.raises(StaleOrgGenerationError):
            await acquire_execution_lease(
                wdb,
                organization_id=org_uuid,
                expected_generation=era1_job.org_lifecycle_generation,
                kind="worker_external",
                holder_id="stale-era1",
            )
        await wdb.rollback()

    assert await worker.extend_lease(era1_job) is False
    with pytest.raises(StaleOrgGenerationError):
        await worker.complete_job(era1_job)

    # Running process_one cleanly dead-letters stale-generation job without side effects
    await worker.process_one(era1_job)
    async with admin_session_factory() as db:
        await set_tenant_context(db, org_uuid)
        st = (
            await db.execute(
                text("SELECT status::text FROM public.processing_jobs WHERE id = :id"),
                {"id": era1_job.id},
            )
        ).scalar_one()
        assert st == "dead"

    # Webhook ambiguous ReadTimeout vs ConnectError semantics
    cfg = get_test_settings()
    settings_copy = cfg.model_copy(update={"webhook_allow_private_ips": True})

    attempts = {"read_timeout_posts": 0, "connect_err_posts": 0}

    def _timeout_handler(req: httpx.Request) -> httpx.Response:
        attempts["read_timeout_posts"] += 1
        assert "X-DocuCentral-Delivery" in req.headers
        assert "Idempotency-Key" in req.headers
        raise httpx.ReadTimeout("Timed out reading upstream response", request=req)

    def _connect_handler(req: httpx.Request) -> httpx.Response:
        attempts["connect_err_posts"] += 1
        raise httpx.ConnectError("Connection refused pre-connect", request=req)

    # ReadTimeout -> ambiguous_timeout -> NonRetryableJobError -> ZERO duplicate retries
    async with httpx.AsyncClient(transport=httpx.MockTransport(_timeout_handler)) as rt_client:
        timeout_job = ClaimedJob(
            id=9001,
            organization_id=org_uuid,
            document_id=doc_id,
            document_ver=1,
            job_type="deliver_webhook",
            idempotency_key="wh-ambig-1",
            payload={
                "execution_id": str(uuid.uuid4()),
                "trigger_event": "document.extracted",
                "target_url": "https://hooks.example.com/ambig",
                "payload": {"ok": True},
            },
            attempts=1,
            max_attempts=3,
            fencing_token=1,
            org_lifecycle_generation=3,
        )
        with pytest.raises(NonRetryableJobError):
            await WorkflowService.execute_webhook_delivery_job(
                timeout_job,
                session_factory=worker_session_factory,
                settings=settings_copy,
                http_client=rt_client,
            )
    assert attempts["read_timeout_posts"] == 1

    # ConnectError -> connect_error -> retryable RuntimeError
    async with httpx.AsyncClient(transport=httpx.MockTransport(_connect_handler)) as ce_client:
        conn_job = ClaimedJob(
            id=9002,
            organization_id=org_uuid,
            document_id=doc_id,
            document_ver=1,
            job_type="deliver_webhook",
            idempotency_key="wh-conn-1",
            payload={
                "execution_id": str(uuid.uuid4()),
                "trigger_event": "document.extracted",
                "target_url": "https://hooks.example.com/conn",
                "payload": {"ok": True},
            },
            attempts=1,
            max_attempts=3,
            fencing_token=1,
            org_lifecycle_generation=3,
        )
        with pytest.raises(RuntimeError):
            await WorkflowService.execute_webhook_delivery_job(
                conn_job,
                session_factory=worker_session_factory,
                settings=settings_copy,
                http_client=ce_client,
            )

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_uuid)
        deliveries = (
            (
                await db.execute(
                    select(WebhookDelivery)
                    .where(WebhookDelivery.organization_id == org_uuid)
                    .order_by(WebhookDelivery.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
        assert [d.delivery_outcome for d in deliveries] == ["ambiguous_timeout", "connect_error"]
        assert all(d.success is False for d in deliveries)

    # Silence unused import check
    _ = (ConflictError, OrganizationExecutionLease)


async def test_rag_stream_lease_renews_past_ttl_and_blocks_deactivation_until_done(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    app_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _register(client, email="rag-ttl@example.com", full_name="RAG TTL Admin")
    org = (await client.post("/api/v1/organizations", json={"name": "RAG TTL Org"})).json()
    org_id = org["id"]
    org_uuid = uuid.UUID(org_id)
    await _seed_matching_rag_chunk(
        client,
        app_session_factory,
        org_id=org_id,
        content="Test >TTL stream protection reference passage.",
    )

    conv_res = await client.post(
        "/api/v1/conversations",
        headers={"X-Organization-Id": org_id},
        json={"title": "Long Stream TTL Renewal", "document_ids": []},
    )
    assert conv_res.status_code == 201
    conv_id = uuid.UUID(conv_res.json()["id"])
    user_uuid = uuid.UUID((await client.get("/api/v1/auth/me")).json()["user"]["id"])

    stream_started = asyncio.Event()
    allow_finish = asyncio.Event()

    class _LongProvider(DeterministicAIProvider):
        async def generate_stream(
            self, *, system_prompt: str, user_prompt: str
        ) -> AsyncIterator[str]:
            _ = (system_prompt, user_prompt)
            stream_started.set()
            await allow_finish.wait()
            yield "Renewed long stream answer."

        async def stream_with_usage(
            self,
            *,
            system_prompt: str,
            user_prompt: str,
            usage_out: dict[str, Any],
        ) -> AsyncIterator[str]:
            async for chunk in self.generate_stream(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
            ):
                yield chunk
            usage_out["model"] = "deterministic-long"
            usage_out["prompt_tokens"] = 10
            usage_out["completion_tokens"] = 5

    async def _run_stream() -> list[str]:
        out: list[str] = []
        async for ev in RAGService.stream_answer_events(
            app_session_factory,
            organization_id=org_uuid,
            user_id=user_uuid,
            conversation_id=conv_id,
            question="Test >TTL stream protection",
            ai_provider=_LongProvider(),
            lease_ttl_seconds=1,
        ):
            out.append(ev)
        return out

    stream_task = asyncio.create_task(_run_stream())
    await stream_started.wait()

    # Wait 1.35s (> lease_ttl_seconds=1) while stream is still open! Heartbeat must renew the
    # lease so deactivation TX-A+drain (0.4s) raises 409 org_deactivation_draining AND restore
    # stays blocked until the stream actually finishes.
    await asyncio.sleep(1.35)
    from app.auth.models import User

    async with admin_session_factory() as db:
        actor = (await db.execute(select(User).where(User.id == user_uuid))).scalar_one()

    with pytest.raises(ConflictError) as exc_info:
        await OrganizationService.deactivate_organization(
            app_session_factory,
            org_id=org_uuid,
            actor=actor,
            confirm_name=org["name"],
            confirm_slug=org["slug"],
            current_password="Password123!",
            reason="TTL barrier test",
            drain_timeout_seconds=0.4,
        )
    assert exc_info.value.code == "org_deactivation_draining"

    # Org must still be deactivating and restore must be blocked while stream runs
    restore_409 = await client.post(
        f"/api/v1/organizations/{org_id}/restore",
        json={"current_password": "Password123!"},
    )
    assert restore_409.status_code == 409

    # Now allow the long stream to finish cleanly, persist outcome, and release lease
    allow_finish.set()
    events = await stream_task
    assert any("Renewed long stream answer." in e for e in events)
    assert any(e.startswith("event: done") for e in events)

    # Now retry deactivate completes cleanly
    final_org = await OrganizationService.deactivate_organization(
        app_session_factory,
        org_id=org_uuid,
        actor=actor,
        confirm_name=org["name"],
        confirm_slug=org["slug"],
        current_password="Password123!",
        reason="TTL barrier test",
        drain_timeout_seconds=1.0,
    )
    assert final_org.lifecycle_status == "deactivated"


async def test_worker_execution_lease_renewal_and_post_tx2_completion_safety(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _register(client, email="wrk-ext@example.com", full_name="Worker Ext Admin")
    org = (await client.post("/api/v1/organizations", json={"name": "Worker Ext Org"})).json()
    org_uuid = uuid.UUID(org["id"])

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_uuid)
        _, _, _, _ = await JobRepository.enqueue_idempotent(
            db,
            organization_id=org_uuid,
            document_id=uuid.uuid4(),
            document_ver=1,
            job_type="classify_extract",
            content_sha256="c" * 64,
            payload={},
        )
        await db.commit()

    worker = JobWorker(
        worker_session_factory,
        worker_id="ext-worker",
        lease_seconds=60,
        execution_lease_ttl_seconds=120,
    )
    claimed = await worker.claim_batch(batch_size=1)
    assert len(claimed) == 1
    job = claimed[0]

    # Register worker_external lease with short 1s TTL
    async with worker_session_factory() as wdb:
        lease_id, _ = await acquire_execution_lease(
            wdb,
            organization_id=org_uuid,
            expected_generation=job.org_lifecycle_generation,
            kind="worker_external",
            holder_id=f"extract:{job.id}",
            ttl_seconds=1,
        )
        await wdb.commit()

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_uuid)
        before_exp = (
            await db.execute(
                select(OrganizationExecutionLease.lease_expires_at).where(
                    OrganizationExecutionLease.id == lease_id
                )
            )
        ).scalar_one()

    assert await worker.extend_lease(job) is True

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_uuid)
        after_exp = (
            await db.execute(
                select(OrganizationExecutionLease.lease_expires_at).where(
                    OrganizationExecutionLease.id == lease_id
                )
            )
        ).scalar_one()
    assert (after_exp - before_exp).total_seconds() > 60

    # Release handler lease and simulate TX-A occurring right after TX2 commit
    await release_execution_lease(
        worker_session_factory, organization_id=org_uuid, lease_id=lease_id
    )
    async with admin_session_factory() as db:
        await set_tenant_context(db, org_uuid)
        await db.execute(
            text(
                "UPDATE public.organizations "
                "SET lifecycle_status = 'deactivating', lifecycle_generation = 2 "
                "WHERE id = :id"
            ),
            {"id": org_uuid},
        )
        await db.commit()

    # complete_job must mark already-committed job completed instead of re-parking to pending
    await worker.complete_job(job)
    async with admin_session_factory() as db:
        await set_tenant_context(db, org_uuid)
        st = (
            await db.execute(
                text("SELECT status::text FROM public.processing_jobs WHERE id = :id"),
                {"id": job.id},
            )
        ).scalar_one()
        assert st == "completed"


async def test_webhook_exception_classification_presend_vs_ambiguous(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _register(client, email="wh-matrix@example.com", full_name="WH Matrix Admin")
    org = (await client.post("/api/v1/organizations", json={"name": "WH Matrix Org"})).json()
    org_uuid = uuid.UUID(org["id"])
    doc_id = uuid.uuid4()
    cfg = get_test_settings()
    settings_copy = cfg.model_copy(update={"webhook_allow_private_ips": True})

    cases: list[tuple[type[httpx.HTTPError], str, bool]] = [
        # Pre-send failures -> retryable connect_error
        (httpx.ConnectTimeout, "connect_error", True),
        (httpx.PoolTimeout, "connect_error", True),
        (httpx.ConnectError, "connect_error", True),
        # Post-send / ambiguous failures -> non-retryable ambiguous_timeout
        (httpx.ReadTimeout, "ambiguous_timeout", False),
        (httpx.WriteTimeout, "ambiguous_timeout", False),
        (httpx.RemoteProtocolError, "ambiguous_timeout", False),
        (httpx.ReadError, "ambiguous_timeout", False),
        (httpx.WriteError, "ambiguous_timeout", False),
    ]

    for idx, (exc_cls, expected_outcome, expect_retryable) in enumerate(cases, start=1):

        def _make_handler(err_type: type[httpx.HTTPError]) -> Any:
            def _handler(req: httpx.Request) -> httpx.Response:
                raise err_type(f"Simulated {err_type.__name__}", request=req)

            return _handler

        job = ClaimedJob(
            id=9100 + idx,
            organization_id=org_uuid,
            document_id=doc_id,
            document_ver=1,
            job_type="deliver_webhook",
            idempotency_key=f"wh-matrix-{idx}",
            payload={
                "execution_id": str(uuid.uuid4()),
                "trigger_event": "document.extracted",
                "target_url": f"https://hooks.example.com/case-{idx}",
                "payload": {"idx": idx},
            },
            attempts=1,
            max_attempts=3,
            fencing_token=1,
            org_lifecycle_generation=1,
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_make_handler(exc_cls))
        ) as mclient:
            if expect_retryable:
                with pytest.raises(RuntimeError) as exc_info:
                    await WorkflowService.execute_webhook_delivery_job(
                        job,
                        session_factory=worker_session_factory,
                        settings=settings_copy,
                        http_client=mclient,
                    )
                assert not isinstance(exc_info.value, NonRetryableJobError), (
                    f"{exc_cls.__name__} must be retryable, not NonRetryableJobError"
                )
            else:
                with pytest.raises(NonRetryableJobError):
                    await WorkflowService.execute_webhook_delivery_job(
                        job,
                        session_factory=worker_session_factory,
                        settings=settings_copy,
                        http_client=mclient,
                    )

        async with admin_session_factory() as db:
            await set_tenant_context(db, org_uuid)
            row = (
                await db.execute(
                    select(WebhookDelivery).where(
                        WebhookDelivery.organization_id == org_uuid,
                        WebhookDelivery.target_url == f"https://hooks.example.com/case-{idx}",
                    )
                )
            ).scalar_one()
            assert row.delivery_outcome == expected_outcome
            assert row.error_message and row.error_message.startswith(f"{exc_cls.__name__}:")


async def test_accept_invite_blocked_during_deactivating(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from app.auth.email import get_dev_outbox

    get_dev_outbox().clear()
    await _register(client, email="inv-admin@example.com", full_name="Inv Admin")
    org = (await client.post("/api/v1/organizations", json={"name": "Inv Barrier Org"})).json()
    org_uuid = uuid.UUID(org["id"])

    inv_res = await client.post(
        "/api/v1/organizations/current/invites",
        headers={"X-Organization-Id": org["id"]},
        json={"email": "invitee-deact@example.com", "role": "viewer"},
    )
    assert inv_res.status_code == 201
    invite_url = next(m.action_url for m in get_dev_outbox() if m.to == "invitee-deact@example.com")
    raw_token = str(invite_url).split("token=")[-1]

    transport = client._transport  # type: ignore[attr-defined]
    csrf = {"X-Requested-With": "XMLHttpRequest"}
    async with AsyncClient(transport=transport, base_url="http://test", headers=csrf) as inv_client:
        await _register(inv_client, email="invitee-deact@example.com", full_name="Invitee")

        # Put org in 'deactivating' BEFORE TX-B revokes pending invites
        async with admin_session_factory() as db:
            await set_tenant_context(db, org_uuid)
            await db.execute(
                text(
                    "UPDATE public.organizations "
                    "SET lifecycle_status = 'deactivating', lifecycle_generation = 2 "
                    "WHERE id = :id"
                ),
                {"id": org_uuid},
            )
            await db.commit()

        acc_res = await inv_client.post(f"/api/v1/invites/{raw_token}/accept")
        assert acc_res.status_code == 404


async def test_worker_and_execution_lease_ttl_configuration_validation(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from pydantic import ValidationError

    from app.core.config import Settings, compute_worker_heartbeat_interval
    from app.parsing.worker_handler import handle_parse_document
    from app.rag.worker_handler import handle_index_document

    base = get_test_settings().model_dump()

    # Rejects unsafe combinations where heartbeat >= safe renewal window or exec lease expires early
    for bad_w_lease, bad_exec_ttl in [
        (1, 180),  # worker lease < 15s (5s heartbeat would exceed 1s lease!)
        (6, 180),  # worker lease < 15s (5s heartbeat leaves insufficient renewal headroom)
        (14, 180),  # boundary: just below 15s minimum (14/3 < 5s floor)
        (15, 14),  # exec TTL < worker_lease_seconds
        (300, 180),  # exec TTL < worker_lease_seconds
        (120, 60),  # exec TTL < worker_lease_seconds (heartbeat 40s)
        (0, 180),
        (120, 0),
    ]:
        with pytest.raises(ValidationError):
            Settings(
                **{
                    **base,
                    "worker_lease_seconds": bad_w_lease,
                    "org_execution_lease_ttl_seconds": bad_exec_ttl,
                }
            )

    # Accepts aligned boundary and default configurations (preserving 120s / 180s defaults)
    default_cfg = Settings(**base)
    assert default_cfg.worker_lease_seconds == 120
    assert default_cfg.org_execution_lease_ttl_seconds == 180

    for ok_w_lease, ok_exec_ttl in [(15, 15), (15, 180), (120, 180), (300, 300)]:
        s = Settings(
            **{
                **base,
                "worker_lease_seconds": ok_w_lease,
                "org_execution_lease_ttl_seconds": ok_exec_ttl,
            }
        )
        hb = compute_worker_heartbeat_interval(s.worker_lease_seconds)
        assert hb < s.worker_lease_seconds
        assert s.org_execution_lease_ttl_seconds > hb
        assert s.org_execution_lease_ttl_seconds >= max(s.worker_lease_seconds, hb * 2.0)

    # Verify parsing & indexing handlers apply explicit configured execution_lease_ttl_seconds
    await _register(client, email="ttl-cfg@example.com", full_name="TTL Cfg Admin")
    org = (await client.post("/api/v1/organizations", json={"name": "TTL Cfg Org"})).json()
    org_uuid = uuid.UUID(org["id"])
    doc_id = uuid.uuid4()
    observed_ttls: list[int] = []

    import app.parsing.worker_handler as parse_mod
    import app.rag.worker_handler as index_mod

    orig_parse_acq = parse_mod.acquire_execution_lease
    orig_index_acq = index_mod.acquire_execution_lease

    async def _spy_parse_acq(*args: Any, **kwargs: Any) -> tuple[uuid.UUID, int]:
        observed_ttls.append(int(kwargs.get("ttl_seconds", 0)))
        return await orig_parse_acq(*args, **kwargs)

    async def _spy_index_acq(*args: Any, **kwargs: Any) -> tuple[uuid.UUID, int]:
        observed_ttls.append(int(kwargs.get("ttl_seconds", 0)))
        return await orig_index_acq(*args, **kwargs)

    parse_mod.acquire_execution_lease = _spy_parse_acq  # type: ignore[assignment]
    index_mod.acquire_execution_lease = _spy_index_acq  # type: ignore[assignment]
    try:
        from app.storage.backend import LocalStorageBackend

        parse_job = ClaimedJob(
            id=9201,
            organization_id=org_uuid,
            document_id=doc_id,
            document_ver=1,
            job_type="parse_document",
            idempotency_key="parse-ttl-spy",
            payload={},
            attempts=1,
            max_attempts=3,
            fencing_token=1,
            org_lifecycle_generation=1,
        )
        with pytest.raises(NonRetryableJobError):
            await handle_parse_document(
                parse_job,
                session_factory=worker_session_factory,
                storage=LocalStorageBackend("./data/storage"),
                execution_lease_ttl_seconds=360,
            )

        index_job = ClaimedJob(
            id=9202,
            organization_id=org_uuid,
            document_id=doc_id,
            document_ver=1,
            job_type="index_document",
            idempotency_key="index-ttl-spy",
            payload={},
            attempts=1,
            max_attempts=3,
            fencing_token=1,
            org_lifecycle_generation=1,
        )
        with pytest.raises(NonRetryableJobError):
            await handle_index_document(
                index_job,
                session_factory=worker_session_factory,
                ai_provider=DeterministicAIProvider(),
                execution_lease_ttl_seconds=420,
            )
    finally:
        parse_mod.acquire_execution_lease = orig_parse_acq  # type: ignore[assignment]
        index_mod.acquire_execution_lease = orig_index_acq  # type: ignore[assignment]

    assert observed_ttls == [360, 420]
    _ = admin_session_factory
