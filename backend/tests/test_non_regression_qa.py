"""PR #1 stabilization & manual-QA non-regression test suite."""

import asyncio
import uuid
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.providers import DeterministicAIProvider, _clean_snippet_excerpt
from app.core.database import set_tenant_context
from app.extraction.worker_handler import handle_classify_extract
from app.organizations.models import OrganizationInvite
from app.parsing.worker_handler import handle_parse_document
from app.processing.models import ProcessingJob
from app.processing.repository import JobRepository
from app.processing.worker import ClaimedJob, JobWorker
from app.rag.worker_handler import handle_index_document
from app.storage.backend import LocalStorageBackend
from app.workflows.models import WorkflowExecution
from app.workflows.service import WorkflowService
from tests.conftest import get_test_settings


def _minimal_pdf_bytes(text_body: str = "Vendor: Acme\nTotal: $10.00") -> bytes:
    """Create a valid minimal PDF payload for upload & inline preview tests."""
    escaped = (
        text_body.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").replace("\n", " ")
    )
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode()
    parts = [
        b"%PDF-1.4\n",
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        (
            b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n"
        ),
        b"4 0 obj << /Length "
        + str(len(stream)).encode()
        + b" >> stream\n"
        + stream
        + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    body = bytearray()
    offsets = [0]
    for p in parts:
        if p.startswith(b"%PDF"):
            body.extend(p)
            continue
        offsets.append(len(body))
        body.extend(p)
    xref_start = len(body)
    body.extend(f"xref\n0 {len(offsets)}\n".encode())
    body.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        body.extend(f"{off:010d} 00000 n \n".encode())
    body.extend(
        f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_start}\n%%EOF\n".encode()
    )
    return bytes(body)


async def _register_on_app(
    app: FastAPI,
    email: str,
    full_name: str,
    password: str = "Password123!",  # noqa: S107
) -> AsyncClient:
    ac = AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    reg = await ac.post(
        "/api/v1/auth/register",
        json={"email": email, "full_name": full_name, "password": password},
    )
    assert reg.status_code == 201, reg.text
    return ac


async def test_job_queue_claims_higher_priority_workflow_dispatch_before_parse(
    client: AsyncClient,
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify SQL claim_next_jobs orders priority DESC so priority 10 beats priority 5."""
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "prio@example.com",
            "full_name": "Priority Admin",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Priority Org"})).json()[
        "id"
    ]
    org_uuid = uuid.UUID(org_id)
    doc_uuid = uuid.uuid4()

    async with worker_session_factory() as db:
        await set_tenant_context(db, org_uuid)
        # Enqueue lower priority (5) FIRST, then higher priority (10) SECOND
        low = await JobRepository.enqueue_idempotent(
            db,
            organization_id=org_uuid,
            document_id=doc_uuid,
            document_ver=1,
            job_type="parse_document",
            content_sha256="a" * 64,
            payload={"kind": "parse"},
            priority=5,
        )
        high = await JobRepository.enqueue_idempotent(
            db,
            organization_id=org_uuid,
            document_id=doc_uuid,
            document_ver=1,
            job_type="dispatch_workflow_event",
            content_sha256="a" * 64,
            payload={"trigger_event": "document.uploaded"},
            priority=10,
        )
        assert low is not None and high is not None
        await db.commit()

    claimed_types: list[str] = []

    async def _record_claim(job: ClaimedJob) -> None:
        claimed_types.append(job.job_type)

    worker = JobWorker(
        session_factory=worker_session_factory,
        worker_id="test-worker-prio",
        handlers={
            "dispatch_workflow_event": _record_claim,
            "parse_document": _record_claim,
        },
        max_concurrent_jobs=1,
    )
    await worker.run_once(include_maintenance=False)
    await worker.run_once(include_maintenance=False)

    assert claimed_types == ["dispatch_workflow_event", "parse_document"]


async def test_durable_document_uploaded_workflow_dispatch_and_all_triggers(
    client: AsyncClient,
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify durable uploaded workflow dispatch, filters, pause/resume, and idempotency."""
    await client.post(
        "/api/v1/auth/register",
        json={"email": "wf@example.com", "full_name": "Workflow Admin", "password": "Password123!"},
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Workflow Org"})).json()[
        "id"
    ]

    # 1. Active rule on document.uploaded (no doc type filter) -> SHOULD trigger at upload
    r_up = await client.post(
        "/api/v1/workflows",
        headers={"X-Organization-Id": org_id},
        json={
            "name": "Intake Uploaded Alert",
            "trigger_event": "document.uploaded",
            "condition_json": {},
            "actions_json": [
                {"type": "notify", "title": "Document Uploaded Alert"},
                {"type": "add_tag", "tag": "uploaded-intake"},
            ],
        },
    )
    assert r_up.status_code == 201
    up_rule_id = r_up.json()["id"]

    # 2. Paused rule on document.uploaded -> MUST NOT trigger
    r_paused = await client.post(
        "/api/v1/workflows",
        headers={"X-Organization-Id": org_id},
        json={
            "name": "Paused Upload Alert",
            "trigger_event": "document.uploaded",
            "condition_json": {},
            "actions_json": [{"type": "notify", "title": "Should Not Fire"}],
        },
    )
    assert r_paused.status_code == 201
    paused_rule_id = r_paused.json()["id"]
    pause_res = await client.patch(
        f"/api/v1/workflows/{paused_rule_id}",
        headers={"X-Organization-Id": org_id},
        json={"is_active": False},
    )
    assert pause_res.status_code == 200 and pause_res.json()["is_active"] is False

    # 3. Type-filtered document.uploaded rule -> skipped at upload (type not classified yet)
    r_filtered = await client.post(
        "/api/v1/workflows",
        headers={"X-Organization-Id": org_id},
        json={
            "name": "Type Filtered Upload Rule",
            "trigger_event": "document.uploaded",
            "condition_json": {"document_type_slug": "invoice"},
            "actions_json": [{"type": "notify", "title": "Filtered Upload Should Skip"}],
        },
    )
    assert r_filtered.status_code == 201

    # 4. Also add rules for extracted, validation.failed, and review.completed
    for name, trigger, title in [
        ("Extracted Hook", "document.extracted", "Document Extracted Alert"),
        ("Validation Hook", "validation.failed", "Validation Failed Alert"),
        ("Review Hook", "review.completed", "Review Completed Alert"),
    ]:
        res = await client.post(
            "/api/v1/workflows",
            headers={"X-Organization-Id": org_id},
            json={
                "name": name,
                "trigger_event": trigger,
                "condition_json": {},
                "actions_json": [{"type": "notify", "title": title}],
            },
        )
        assert res.status_code == 201

    # Upload an invoice with math discrepancy so validation.failed + review task fire cleanly
    invoice_payload = (
        b"Vendor: Northwind Logistics\n"
        b"Invoice Number: INV-DUR-101\n"
        b"Date: 2026-12-01\n"
        b"Subtotal: $100.00\n"
        b"Tax: $10.00\n"
        b"Total: $999.00\n"
    )
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("dur_invoice.txt", invoice_payload, "text/plain")},
    )
    assert up.status_code == 201
    doc_id = up.json()["id"]

    settings = get_test_settings()
    storage = LocalStorageBackend(settings.local_storage_dir)
    ai = DeterministicAIProvider()

    async def _run_dispatch(job: ClaimedJob) -> None:
        await WorkflowService.execute_workflow_dispatch_job(
            job, session_factory=worker_session_factory, settings=settings
        )

    async def _run_parse(job: ClaimedJob) -> None:
        await handle_parse_document(
            job, session_factory=worker_session_factory, storage=storage, enable_ocr=False
        )

    async def _run_extract(job: ClaimedJob) -> None:
        await handle_classify_extract(
            job,
            session_factory=worker_session_factory,
            ai_provider=ai,
            settings=settings,
        )

    async def _run_index(job: ClaimedJob) -> None:
        await handle_index_document(job, session_factory=worker_session_factory, ai_provider=ai)

    worker = JobWorker(
        session_factory=worker_session_factory,
        worker_id="test-worker-wf",
        handlers={
            "dispatch_workflow_event": _run_dispatch,
            "parse_document": _run_parse,
            "classify_extract": _run_extract,
            "index_document": _run_index,
        },
        max_concurrent_jobs=1,
    )

    # First tick executes dispatch_workflow_event (priority=10) before parse_document
    while await worker.run_once(include_maintenance=False):
        pass

    notifs = (
        await client.get("/api/v1/notifications", headers={"X-Organization-Id": org_id})
    ).json()["items"]
    titles = {n["title"] for n in notifs}
    assert "Document Uploaded Alert" in titles
    assert "Document Extracted Alert" in titles
    assert "Validation Failed Alert" in titles
    assert "Should Not Fire" not in titles
    assert "Filtered Upload Should Skip" not in titles

    # Verify idempotent replay of dispatch_workflow_event does not duplicate executions or alerts
    async with worker_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        row = (
            await db.execute(
                select(ProcessingJob).where(
                    ProcessingJob.organization_id == uuid.UUID(org_id),
                    ProcessingJob.job_type == "dispatch_workflow_event",
                )
            )
        ).scalar_one()
        fake_retry = ClaimedJob(
            id=row.id,
            organization_id=row.organization_id,
            document_id=row.document_id,
            document_ver=row.document_ver,
            job_type=row.job_type,
            idempotency_key=row.idempotency_key,
            payload=dict(row.payload),
            attempts=2,
            max_attempts=row.max_attempts,
            fencing_token=row.fencing_token + 1,
        )
    await WorkflowService.execute_workflow_dispatch_job(
        fake_retry, session_factory=worker_session_factory, settings=settings
    )

    async with worker_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        exec_count = await db.scalar(
            select(func.count(WorkflowExecution.id)).where(
                WorkflowExecution.workflow_rule_id == uuid.UUID(up_rule_id),
                WorkflowExecution.document_id == uuid.UUID(doc_id),
            )
        )
        assert exec_count == 1

    # Verify document received add_tag action from document.uploaded rule
    detail = (
        await client.get(f"/api/v1/documents/{doc_id}", headers={"X-Organization-Id": org_id})
    ).json()
    assert "uploaded-intake" in detail["tags"]

    # Complete review and verify review.completed workflow runs cleanly
    queue = (await client.get("/api/v1/reviews", headers={"X-Organization-Id": org_id})).json()
    task_id = queue[0]["id"]
    assert (
        await client.post(f"/api/v1/reviews/{task_id}/claim", headers={"X-Organization-Id": org_id})
    ).status_code == 200
    dec = await client.post(
        f"/api/v1/reviews/{task_id}/decision",
        headers={"X-Organization-Id": org_id},
        json={"decision": "reject", "comment": "Confirmed mismatch"},
    )
    assert dec.status_code == 200

    notifs_after_rev = (
        await client.get("/api/v1/notifications", headers={"X-Organization-Id": org_id})
    ).json()["items"]
    assert any(n["title"] == "Review Completed Alert" for n in notifs_after_rev)

    # Resume previously paused rule and upload a second doc -> paused->resumed rule now fires
    resume_res = await client.patch(
        f"/api/v1/workflows/{paused_rule_id}",
        headers={"X-Organization-Id": org_id},
        json={"is_active": True},
    )
    assert resume_res.status_code == 200 and resume_res.json()["is_active"] is True
    up2 = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("resumed_doc.txt", b"Plain memo text.", "text/plain")},
    )
    assert up2.status_code == 201
    while await worker.run_once(include_maintenance=False):
        pass
    notifs_resumed = (
        await client.get("/api/v1/notifications", headers={"X-Organization-Id": org_id})
    ).json()["items"]
    assert any(n["title"] == "Should Not Fire" for n in notifs_resumed)


async def test_invitations_option_a_duplicate_expiry_and_concurrency(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify Option A: historical expired invites don't 500 and conflicts return 409."""
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "invadmin@example.com",
            "full_name": "Invite Admin",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Invite Org"})).json()["id"]
    org_uuid = uuid.UUID(org_id)

    # Seed two historical expired invites to reproduce MultipleResultsFound hazard
    async with admin_session_factory() as db:
        admin_id = await db.scalar(
            text("SELECT id FROM public.users WHERE email = 'invadmin@example.com'")
        )
        assert admin_id is not None
        now = datetime.now(UTC)
        db.add(
            OrganizationInvite(
                organization_id=org_uuid,
                email="daradekaran123@gmail.com",
                role="reviewer",
                token_hash="expired-hist-1-" + uuid.uuid4().hex,
                invited_by_user_id=admin_id,
                expires_at=now - timedelta(days=5),
            )
        )
        db.add(
            OrganizationInvite(
                organization_id=org_uuid,
                email="daradekaran123@gmail.com",
                role="reviewer",
                token_hash="expired-hist-2-" + uuid.uuid4().hex,
                invited_by_user_id=admin_id,
                expires_at=now - timedelta(days=2),
            )
        )
        await db.commit()

    # Listing shows explicit "expired" status for both historical invites
    listed = await client.get(
        "/api/v1/organizations/current/invites", headers={"X-Organization-Id": org_id}
    )
    assert listed.status_code == 200
    assert len(listed.json()) == 2
    assert all(row["status"] == "expired" for row in listed.json())

    # Fresh invite succeeds despite historical expired invites (no MultipleResultsFound 500)
    create_1 = await client.post(
        "/api/v1/organizations/current/invites",
        headers={"X-Organization-Id": org_id},
        json={"email": "daradekaran123@gmail.com", "role": "reviewer"},
    )
    assert create_1.status_code == 201, create_1.text
    assert create_1.json()["status"] == "pending"
    first_invite_id = create_1.json()["id"]

    # Option A duplicate check -> 409 Conflict with invite_already_pending
    dup = await client.post(
        "/api/v1/organizations/current/invites",
        headers={"X-Organization-Id": org_id},
        json={"email": "daradekaran123@gmail.com", "role": "reviewer"},
    )
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "invite_already_pending"

    # Explicit Revoke & Resend (replace_existing=True) revokes first and issues a new pending invite
    replaced = await client.post(
        "/api/v1/organizations/current/invites",
        headers={"X-Organization-Id": org_id},
        json={"email": "daradekaran123@gmail.com", "role": "admin", "replace_existing": True},
    )
    assert replaced.status_code == 201
    assert replaced.json()["id"] != first_invite_id
    assert replaced.json()["status"] == "pending"
    assert replaced.json()["role"] == "admin"

    audit_rows = (await client.get("/api/v1/audit", headers={"X-Organization-Id": org_id})).json()
    assert any(
        ev["action"] == "organization.invite_revoked"
        and ev["resource_id"] == first_invite_id
        and ev["metadata_json"].get("reason") == "replaced"
        for ev in audit_rows
    )

    # Concurrent invite requests for a fresh email serialize cleanly via advisory lock
    r_a, r_b = await asyncio.gather(
        client.post(
            "/api/v1/organizations/current/invites",
            headers={"X-Organization-Id": org_id},
            json={"email": "concurrent.qa@example.com", "role": "viewer"},
        ),
        client.post(
            "/api/v1/organizations/current/invites",
            headers={"X-Organization-Id": org_id},
            json={"email": "concurrent.qa@example.com", "role": "viewer"},
        ),
    )
    statuses = sorted([r_a.status_code, r_b.status_code])
    assert statuses == [201, 409], (r_a.text, r_b.text)

    # Revoked invite status == "revoked", stays in history, and does NOT block a new invite
    rev_target = await client.post(
        "/api/v1/organizations/current/invites",
        headers={"X-Organization-Id": org_id},
        json={"email": "revoked.qa@example.com", "role": "viewer"},
    )
    assert rev_target.status_code == 201
    rev_id = rev_target.json()["id"]
    del_rev = await client.delete(
        f"/api/v1/organizations/current/invites/{rev_id}",
        headers={"X-Organization-Id": org_id},
    )
    assert del_rev.status_code == 200
    re_invite = await client.post(
        "/api/v1/organizations/current/invites",
        headers={"X-Organization-Id": org_id},
        json={"email": "revoked.qa@example.com", "role": "reviewer"},
    )
    assert re_invite.status_code == 201
    assert re_invite.json()["status"] == "pending"

    # Seed an accepted invitation and verify all 4 states appear accurately and accepted != pending
    async with admin_session_factory() as db:
        admin_id = await db.scalar(
            text("SELECT id FROM public.users WHERE email = 'invadmin@example.com'")
        )
        assert admin_id is not None
        db.add(
            OrganizationInvite(
                organization_id=org_uuid,
                email="accepted.qa@example.com",
                role="reviewer",
                token_hash="accepted-hist-" + uuid.uuid4().hex,
                invited_by_user_id=admin_id,
                expires_at=datetime.now(UTC) + timedelta(days=5),
                accepted_at=datetime.now(UTC),
            )
        )
        await db.commit()

    # Accepted invite does NOT block a subsequent invitation and is not treated as pending
    after_accepted = await client.post(
        "/api/v1/organizations/current/invites",
        headers={"X-Organization-Id": org_id},
        json={"email": "accepted.qa@example.com", "role": "viewer"},
    )
    assert after_accepted.status_code == 201

    all_invites = (
        await client.get(
            "/api/v1/organizations/current/invites", headers={"X-Organization-Id": org_id}
        )
    ).json()
    observed_statuses = {row["status"] for row in all_invites}
    assert {"pending", "accepted", "revoked", "expired"}.issubset(observed_statuses)
    # Cross-org isolation: second org cannot revoke Org 1's invite
    org2_id = (
        await client.post("/api/v1/organizations", json={"name": "Second Invite Org"})
    ).json()["id"]
    assert (
        await client.delete(
            f"/api/v1/organizations/current/invites/{re_invite.json()['id']}",
            headers={"X-Organization-Id": org2_id},
        )
    ).status_code == 404


async def test_cross_tenant_isolation_rbac_notifications_archive_and_logout(
    _clean_db: None,
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Regression coverage across tenants, RBAC roles, archives, RAG, AI ops, and logout."""
    from app.main import create_app

    stack = AsyncExitStack()
    app = create_app(get_test_settings())
    await stack.enter_async_context(app.router.lifespan_context(app))
    admin_a = await _register_on_app(app, "admin.a@example.com", "Admin A")
    admin_b = await _register_on_app(app, "admin.b@example.com", "Admin B")
    reviewer_a = await _register_on_app(app, "reviewer.a@example.com", "Reviewer A")
    viewer_a = await _register_on_app(app, "viewer.a@example.com", "Viewer A")

    try:
        org_a = (
            await admin_a.post("/api/v1/organizations", json={"name": "Shared Name Org"})
        ).json()["id"]
        org_b = (
            await admin_b.post("/api/v1/organizations", json={"name": "Shared Name Org"})
        ).json()["id"]

        # Invite Reviewer + Viewer into Org A
        assert (
            await admin_a.post(
                "/api/v1/organizations/current/members",
                headers={"X-Organization-Id": org_a},
                json={"email": "reviewer.a@example.com", "role": "reviewer"},
            )
        ).status_code == 201
        assert (
            await admin_a.post(
                "/api/v1/organizations/current/members",
                headers={"X-Organization-Id": org_a},
                json={"email": "viewer.a@example.com", "role": "viewer"},
            )
        ).status_code == 201

        # Create custom document type, workflow rule, eval dataset in Org A
        dt_a = await admin_a.post(
            "/api/v1/document-types",
            headers={"X-Organization-Id": org_a},
            json={
                "name": "Lease Agreement",
                "slug": "lease_agreement_a",
                "description": "Commercial lease",
                "field_schema": [
                    {"key": "landlord", "label": "Landlord", "type": "string", "required": True}
                ],
                "validation_rules": [],
            },
        )
        assert dt_a.status_code == 201
        dt_a_id = dt_a.json()["id"]

        wf_a = await admin_a.post(
            "/api/v1/workflows",
            headers={"X-Organization-Id": org_a},
            json={
                "name": "Org A Review Rule",
                "trigger_event": "validation.failed",
                "condition_json": {},
                "actions_json": [{"type": "notify", "title": "Org A Alert"}],
            },
        )
        assert wf_a.status_code == 201
        wf_a_id = wf_a.json()["id"]

        ds_a = await admin_a.post(
            "/api/v1/eval/datasets",
            headers={"X-Organization-Id": org_a},
            json={"name": "Org A Benchmark", "description": "Private eval set"},
        )
        assert ds_a.status_code == 201
        ds_a_id = ds_a.json()["id"]

        # Upload invoice PDF in Org A -> processes, fails math, creates notification & AI run
        pdf_bytes = _minimal_pdf_bytes(
            "Vendor: Tenant A Corp Invoice Number: INV-TA-1 "
            "Date: 2026-12-01 Subtotal: $100.00 Tax: $5.00 Total: $999.00"
        )
        up_a = await admin_a.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_a},
            files={"file": ("tenant_a_invoice.pdf", pdf_bytes, "application/pdf")},
        )
        assert up_a.status_code == 201
        doc_a_id = up_a.json()["id"]

        settings = get_test_settings()
        storage = LocalStorageBackend(settings.local_storage_dir)
        ai = DeterministicAIProvider()
        worker = JobWorker(
            session_factory=worker_session_factory,
            worker_id="test-worker-iso",
            handlers={
                "dispatch_workflow_event": lambda j: WorkflowService.execute_workflow_dispatch_job(
                    j, session_factory=worker_session_factory, settings=settings
                ),
                "parse_document": lambda j: handle_parse_document(
                    j, session_factory=worker_session_factory, storage=storage, enable_ocr=False
                ),
                "classify_extract": lambda j: handle_classify_extract(
                    j, session_factory=worker_session_factory, ai_provider=ai, settings=settings
                ),
                "index_document": lambda j: handle_index_document(
                    j, session_factory=worker_session_factory, ai_provider=ai
                ),
            },
            max_concurrent_jobs=1,
        )
        while await worker.run_once(include_maintenance=False):
            pass

        # Reviewer creates private conversation in Org A
        conv_rev = await reviewer_a.post(
            "/api/v1/conversations",
            headers={"X-Organization-Id": org_a},
            json={"title": "Reviewer Private Chat", "document_ids": [doc_a_id]},
        )
        assert conv_rev.status_code == 201
        conv_id = conv_rev.json()["id"]

        # Cross-Org Isolation checks from Admin B in Org B -> zero leakage
        assert (
            await admin_b.get("/api/v1/documents", headers={"X-Organization-Id": org_b})
        ).json()["items"] == []
        assert (
            await admin_b.get(f"/api/v1/documents/{doc_a_id}", headers={"X-Organization-Id": org_b})
        ).status_code == 404
        assert (
            await admin_b.get(
                f"/api/v1/documents/{doc_a_id}/download?inline=true",
                headers={"X-Organization-Id": org_b},
            )
        ).status_code == 404
        assert (
            await admin_b.get("/api/v1/workflows", headers={"X-Organization-Id": org_b})
        ).json() == []
        assert (
            await admin_b.patch(
                f"/api/v1/workflows/{wf_a_id}",
                headers={"X-Organization-Id": org_b},
                json={"name": "Tamper"},
            )
        ).status_code == 404
        assert (
            await admin_b.get("/api/v1/workflows/executions", headers={"X-Organization-Id": org_b})
        ).json() == []
        audit_b = (await admin_b.get("/api/v1/audit", headers={"X-Organization-Id": org_b})).json()
        assert all(ev["organization_id"] == org_b for ev in audit_b)
        assert not any(ev.get("resource_id") == doc_a_id for ev in audit_b)
        assert [ev["action"] for ev in audit_b] == ["organization.created"]
        assert (
            await admin_b.get(
                "/api/v1/organizations/current/invites", headers={"X-Organization-Id": org_b}
            )
        ).json() == []
        assert (
            len(
                (
                    await admin_b.get(
                        "/api/v1/organizations/current/members",
                        headers={"X-Organization-Id": org_b},
                    )
                ).json()
            )
            == 1
        )
        assert (
            await admin_b.get("/api/v1/conversations", headers={"X-Organization-Id": org_b})
        ).json() == []
        assert (
            await admin_b.get(
                f"/api/v1/conversations/{conv_id}", headers={"X-Organization-Id": org_b}
            )
        ).status_code == 404
        # Conversation privacy inside Org A (Admin A cannot view Reviewer A's conversation)
        assert (
            await admin_a.get(
                f"/api/v1/conversations/{conv_id}", headers={"X-Organization-Id": org_a}
            )
        ).status_code == 404
        # Cross-org custom doc type PATCH & eval / AI ops isolation
        assert (
            await admin_b.patch(
                f"/api/v1/document-types/{dt_a_id}",
                headers={"X-Organization-Id": org_b},
                json={"description": "Tamper"},
            )
        ).status_code == 404
        assert all(
            d["id"] != ds_a_id
            for d in (
                await admin_b.get("/api/v1/eval/datasets", headers={"X-Organization-Id": org_b})
            ).json()
        )
        assert (
            await admin_b.get("/api/v1/ai-ops/summary", headers={"X-Organization-Id": org_b})
        ).json()["total_ai_runs"] == 0
        assert (
            await admin_b.get("/api/v1/ai/runs", headers={"X-Organization-Id": org_b})
        ).json() == []

        # Role permissions: Viewer read-only; Reviewer cannot view audit/manage members
        assert (
            await viewer_a.delete(
                f"/api/v1/documents/{doc_a_id}", headers={"X-Organization-Id": org_a}
            )
        ).status_code == 403
        assert (
            await viewer_a.get("/api/v1/audit", headers={"X-Organization-Id": org_a})
        ).status_code == 403
        assert (
            await reviewer_a.get("/api/v1/audit", headers={"X-Organization-Id": org_a})
        ).status_code == 403
        assert (
            await reviewer_a.get(
                "/api/v1/organizations/current/invites", headers={"X-Organization-Id": org_a}
            )
        ).status_code == 403

        # Notification cross-org isolation, read, mark-all-read, and link_path check
        notif_b_empty = (
            await admin_b.get("/api/v1/notifications", headers={"X-Organization-Id": org_b})
        ).json()
        assert notif_b_empty["items"] == []
        assert notif_b_empty["unread_count"] == 0

        notif_list = (
            await admin_a.get("/api/v1/notifications", headers={"X-Organization-Id": org_a})
        ).json()
        assert notif_list["unread_count"] >= 1
        first_notif = notif_list["items"][0]
        assert first_notif["link_path"] == f"/documents/{doc_a_id}"

        # Foreign-org member cannot see or mark Org A notification read
        assert (
            await admin_b.post(
                f"/api/v1/notifications/{first_notif['id']}/read",
                headers={"X-Organization-Id": org_b},
            )
        ).status_code == 404
        # User belonging to both Org A and Org B sees zero Org A notifications in Org B
        assert (
            await admin_b.post(
                "/api/v1/organizations/current/members",
                headers={"X-Organization-Id": org_b},
                json={"email": "admin.a@example.com", "role": "viewer"},
            )
        ).status_code == 201
        multi_org_notif_b = (
            await admin_a.get("/api/v1/notifications", headers={"X-Organization-Id": org_b})
        ).json()
        assert multi_org_notif_b["items"] == []
        assert multi_org_notif_b["unread_count"] == 0
        assert (
            await admin_a.get("/api/v1/notifications", headers={"X-Organization-Id": org_a})
        ).json()["unread_count"] == notif_list["unread_count"]

        assert (
            await admin_a.post(
                f"/api/v1/notifications/{first_notif['id']}/read",
                headers={"X-Organization-Id": org_a},
            )
        ).status_code == 200
        assert (
            await admin_a.post(
                "/api/v1/notifications/read-all", headers={"X-Organization-Id": org_a}
            )
        ).status_code == 200
        assert (
            await admin_a.get("/api/v1/notifications", headers={"X-Organization-Id": org_a})
        ).json()["unread_count"] == 0

        # Renaming organization updates display name while preserving stable slug
        org_a_before = (
            await admin_a.get("/api/v1/organizations/current", headers={"X-Organization-Id": org_a})
        ).json()
        renamed = (
            await admin_a.patch(
                "/api/v1/organizations/current",
                headers={"X-Organization-Id": org_a},
                json={"name": "Renamed Org A"},
            )
        ).json()
        assert renamed["name"] == "Renamed Org A"
        assert renamed["slug"] == org_a_before["slug"]

        # Active PDF preview works before archive
        dl_live = await viewer_a.get(
            f"/api/v1/documents/{doc_a_id}/download?inline=true",
            headers={"X-Organization-Id": org_a},
        )
        assert dl_live.status_code == 200
        assert dl_live.headers["x-frame-options"] == "SAMEORIGIN"

        # Archive via Reviewer -> emits `document.archived`, blocks download/RAG/reviews
        arch = await reviewer_a.delete(
            f"/api/v1/documents/{doc_a_id}", headers={"X-Organization-Id": org_a}
        )
        assert arch.status_code == 200

        audit_a = (await admin_a.get("/api/v1/audit", headers={"X-Organization-Id": org_a})).json()
        assert any(
            e["action"] == "document.archived" and e["resource_id"] == doc_a_id for e in audit_a
        )
        assert not any(
            e["action"] == "document.deleted" and e["resource_id"] == doc_a_id for e in audit_a
        )

        assert (
            await admin_a.get(f"/api/v1/documents/{doc_a_id}", headers={"X-Organization-Id": org_a})
        ).status_code == 404
        assert (
            await admin_a.get(
                f"/api/v1/documents/{doc_a_id}/download", headers={"X-Organization-Id": org_a}
            )
        ).status_code == 404
        assert (
            await admin_a.post(
                "/api/v1/rag/search",
                headers={"X-Organization-Id": org_a},
                json={"query": "Tenant A Corp"},
            )
        ).json() == []
        assert (
            await admin_a.post(
                "/api/v1/conversations",
                headers={"X-Organization-Id": org_a},
                json={"title": "Archived Scope Attempt", "document_ids": [doc_a_id]},
            )
        ).status_code in (400, 404)
        assert (
            await admin_a.get("/api/v1/reviews", headers={"X-Organization-Id": org_a})
        ).json() == []

        # Cross-tab logout invalidation: logout-all invalidates both active sessions
        second_tab = AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        try:
            login2 = await second_tab.post(
                "/api/v1/auth/login",
                json={"email": "admin.a@example.com", "password": "Password123!"},
            )
            assert login2.status_code == 200
            assert (await admin_a.post("/api/v1/auth/logout-all")).status_code == 200
            assert (await admin_a.get("/api/v1/auth/me")).status_code == 401
            assert (await second_tab.get("/api/v1/auth/me")).status_code == 401
        finally:
            await second_tab.aclose()
    finally:
        for client_inst in (admin_a, admin_b, reviewer_a, viewer_a):
            await client_inst.aclose()
        await stack.aclose()


async def test_audit_events_retained_indefinitely_across_retention_cleanup(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify worker retention cleanup never deletes historical audit_events records."""
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "ret@example.com",
            "full_name": "Retention Admin",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Retention Org"})).json()[
        "id"
    ]

    # Insert a historical audit event aged beyond 8 years to prove no purge deletes it
    # (audit_events are append-only in DB, so UPDATE of existing created_at is forbidden)
    old_ts = datetime.now(UTC) - timedelta(days=3000)
    async with admin_session_factory() as db:
        await db.execute(
            text(
                "INSERT INTO public.audit_events "
                "(id, organization_id, actor_user_id, action, resource_type, resource_id, "
                "metadata, created_at) "
                "VALUES (:id, :org, NULL, 'legacy.historical_event', 'organization', "
                ":res_id, '{}'::jsonb, :old_ts)"
            ),
            {
                "id": uuid.uuid4(),
                "org": uuid.UUID(org_id),
                "res_id": org_id,
                "old_ts": old_ts,
            },
        )
        await db.commit()

    worker = JobWorker(
        session_factory=worker_session_factory,
        worker_id="test-worker-retention",
    )
    await worker.run_maintenance()

    rows = (await client.get("/api/v1/audit", headers={"X-Organization-Id": org_id})).json()
    assert len(rows) >= 2
    assert any(ev["action"] == "organization.created" for ev in rows)
    assert any(ev["action"] == "legacy.historical_event" for ev in rows)


async def test_clean_snippet_excerpt_boundary_edge_cases() -> None:
    """Ensure deterministic snippet truncation never cuts mid-word or splits decimals."""
    # Decimal value straddling max_len boundary ("." at cut index must not be treated as sentence)
    decimal_text = "Invoice summary Total balance due equals $1,250.50 payable immediately."
    cut_at_decimal = decimal_text.index("50 ")
    excerpt_dec = _clean_snippet_excerpt(decimal_text, max_len=cut_at_decimal)
    assert excerpt_dec == "Invoice summary Total balance due equals..."
    assert "$1,250." not in excerpt_dec

    # Mid-word cut rolls back cleanly to preceding space
    phrase = "Payment terms require wire transfer verification before disbursement"
    excerpt_word = _clean_snippet_excerpt(phrase, max_len=len("Payment terms require wire trans"))
    assert excerpt_word == "Payment terms require wire..."
    assert not excerpt_word.endswith("trans...")

    # Exact word boundary keeps the complete trailing word
    exact_len = len("Payment terms require wire")
    excerpt_exact = _clean_snippet_excerpt(phrase, max_len=exact_len)
    assert excerpt_exact == "Payment terms require wire..."

    # Sentence boundary >= 50% of budget stops cleanly without trailing ellipsis
    sentences = "First sentence settles cleanly here. Second sentence continues far beyond limit."
    excerpt_sent = _clean_snippet_excerpt(sentences, max_len=48)
    assert excerpt_sent == "First sentence settles cleanly here."

    # Whitespace normalization, pure whitespace, and >max_len unbroken token
    assert _clean_snippet_excerpt("   \n\t  ", max_len=50) == ""
    unbroken = _clean_snippet_excerpt("https://example.com/" + ("x" * 100), max_len=30)
    assert len(unbroken) == 30 and unbroken.endswith("...")

    # End-to-end provider stream formatting on boundary text
    provider = DeterministicAIProvider()
    chunks: list[str] = []
    async for token in provider.stream_with_usage(
        system_prompt="Be concise",
        user_prompt=f"Retrieved Excerpts:\n[C1] Invoice (p.1): {'word ' * 60}",
    ):
        chunks.append(token)
    streamed = "".join(chunks).strip()
    assert streamed.startswith("Based on the indexed document sources [1],")
    assert streamed.endswith("...")


async def test_uploaded_workflow_tolerates_failure_and_skips_archived_doc(
    client: AsyncClient,
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Ensure failed workflows preserve uploads and archived docs skip dispatch."""
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "wferr@example.com",
            "full_name": "WF Edge Admin",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "WF Edge Org"})).json()["id"]

    wf = await client.post(
        "/api/v1/workflows",
        headers={"X-Organization-Id": org_id},
        json={
            "name": "Upload Alert + Webhook",
            "trigger_event": "document.uploaded",
            "condition_json": {},
            "actions_json": [
                {"type": "notify", "title": "Edge Upload Executed"},
                {"type": "webhook", "url": "https://93.184.216.34/hook"},
            ],
        },
    )
    assert wf.status_code == 201

    # 1. Upload Doc 1 -> webhook delivery fails (HTTP 500), upload & doc persistence remain intact
    up1 = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("survives_wf_err.txt", b"Uploaded content intact", "text/plain")},
    )
    assert up1.status_code == 201
    doc1_id = up1.json()["id"]

    # 2. Upload Doc 2 and archive it BEFORE worker executes dispatch_workflow_event -> must skip!
    up2 = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("archived_fast.txt", b"Soon archived", "text/plain")},
    )
    assert up2.status_code == 201
    doc2_id = up2.json()["id"]
    assert (
        await client.delete(f"/api/v1/documents/{doc2_id}", headers={"X-Organization-Id": org_id})
    ).status_code == 200

    settings = get_test_settings()
    failing_http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(500, json={"err": "down"}))
    )
    try:
        worker = JobWorker(
            session_factory=worker_session_factory,
            worker_id="test-worker-wf-edge",
            handlers={
                "dispatch_workflow_event": lambda j: WorkflowService.execute_workflow_dispatch_job(
                    j,
                    session_factory=worker_session_factory,
                    settings=settings,
                    http_client=failing_http,
                ),
                "deliver_webhook": lambda j: WorkflowService.execute_webhook_delivery_job(
                    j,
                    session_factory=worker_session_factory,
                    settings=settings,
                    http_client=failing_http,
                ),
                "parse_document": lambda j: handle_parse_document(
                    j,
                    session_factory=worker_session_factory,
                    storage=LocalStorageBackend(settings.local_storage_dir),
                    enable_ocr=False,
                ),
            },
            max_concurrent_jobs=1,
        )
        for _ in range(6):
            claimed = await worker.run_once(include_maintenance=False)
            if claimed == 0:
                break
    finally:
        await failing_http.aclose()

    # Doc 1 stayed intact and accessible despite webhook failure
    assert (
        await client.get(f"/api/v1/documents/{doc1_id}", headers={"X-Organization-Id": org_id})
    ).status_code == 200

    # Archived Doc 2 generated zero workflow executions & zero notifications
    execs = (
        await client.get("/api/v1/workflows/executions", headers={"X-Organization-Id": org_id})
    ).json()
    assert not any(ex["document_id"] == doc2_id for ex in execs)
    assert any(ex["document_id"] == doc1_id for ex in execs)

    notifs = (
        await client.get("/api/v1/notifications", headers={"X-Organization-Id": org_id})
    ).json()["items"]
    assert [n["link_path"] for n in notifs] == [f"/documents/{doc1_id}"]
