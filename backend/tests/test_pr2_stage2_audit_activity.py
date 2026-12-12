"""PR #2 Stage 2 tests: enriched /audit, metadata redaction, and /audit/activity RBAC."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.audit.models import AuditEvent
from app.audit.service import AuditService, sanitize_audit_metadata
from app.core.database import set_tenant_context
from app.documents.models import Document, DocumentStatus
from app.organizations.models import OrganizationMember
from app.organizations.permissions import OrgRole
from app.reviews.models import ReviewTask


async def _register_and_login(
    client: AsyncClient,
    *,
    email: str,
    full_name: str,
) -> dict[str, str]:
    reg = await client.post(
        "/api/v1/auth/register",
        json={"email": email, "full_name": full_name, "password": "Password123!"},
    )
    assert reg.status_code == 201, reg.text
    user_data = reg.json()["user"]
    return {"id": user_data["id"], "email": user_data["email"], "full_name": user_data["full_name"]}


async def test_audit_snapshots_fallback_redaction_and_filename_resolution(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    admin_user = await _register_and_login(
        client, email="stage2-admin@example.com", full_name="Alice Original"
    )
    org_res = await client.post("/api/v1/organizations", json={"name": "Audit Stage 2 Org"})
    assert org_res.status_code == 201
    org_id = org_res.json()["id"]
    org_uuid = uuid.UUID(org_id)
    admin_uuid = uuid.UUID(admin_user["id"])

    # Rename user AFTER organization.created so snapshot preserves historical name
    patch_res = await client.patch(
        "/api/v1/auth/me",
        json={"full_name": "Alice Renamed"},
    )
    assert patch_res.status_code == 200

    # Create active doc, archived doc, legacy review task + audit rows directly in DB
    active_doc_id = uuid.uuid4()
    archived_doc_id = uuid.uuid4()
    deleted_doc_id = uuid.uuid4()
    legacy_task_id = uuid.uuid4()
    old_ts = datetime.now(UTC) - timedelta(days=5)

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_uuid)
        db.add(
            Document(
                id=active_doc_id,
                organization_id=org_uuid,
                title="Invoice Active",
                original_filename="invoice-active-042.pdf",
                mime_type="application/pdf",
                size_bytes=1234,
                content_sha256="a" * 64,
                status=DocumentStatus.NEEDS_REVIEW,
                uploaded_by_user_id=admin_uuid,
            )
        )
        db.add(
            Document(
                id=archived_doc_id,
                organization_id=org_uuid,
                title="Archived Contract",
                original_filename="legacy-contract-009.pdf",
                mime_type="application/pdf",
                size_bytes=2048,
                content_sha256="b" * 64,
                status=DocumentStatus.ARCHIVED,
                uploaded_by_user_id=admin_uuid,
                deleted_at=datetime.now(UTC) - timedelta(days=1),
            )
        )
        await db.flush()

        db.add(
            ReviewTask(
                id=legacy_task_id,
                organization_id=org_uuid,
                document_id=active_doc_id,
                version_number=1,
                status="in_progress",
                reason="Check total",
                assigned_to_user_id=admin_uuid,
            )
        )
        await db.flush()

        # Legacy event with NULL snapshots (must fall back to User.full_name / User.email)
        db.add(
            AuditEvent(
                organization_id=org_uuid,
                actor_user_id=admin_uuid,
                actor_name_snapshot=None,
                actor_email_snapshot=None,
                action="review.claimed",
                resource_type="review_task",
                resource_id=str(legacy_task_id),
                metadata_json={},
                created_at=old_ts,
            )
        )
        # System worker event (actor_user_id=None) with secret leaks in metadata_json
        db.add(
            AuditEvent(
                organization_id=org_uuid,
                actor_user_id=None,
                actor_name_snapshot=None,
                actor_email_snapshot=None,
                action="document.uploaded",
                resource_type="document",
                resource_id=str(active_doc_id),
                metadata_json={
                    "filename": "invoice-active-042.pdf",
                    "mime_type": "application/pdf",
                    "password": "super-secret-password",
                    "raw_token": "tok_secret_value",
                    "reset_url": "https://evil.local/reset?token=leak",
                    "extracted_text": "Confidential SSN 123-45-6789",
                    "unlisted_custom": "should-be-stripped",
                },
            )
        )
        # Archived vs Permanently Deleted events
        db.add(
            AuditEvent(
                organization_id=org_uuid,
                actor_user_id=admin_uuid,
                actor_name_snapshot="Alice Renamed",
                actor_email_snapshot="stage2-admin@example.com",
                action="document.archived",
                resource_type="document",
                resource_id=str(archived_doc_id),
                metadata_json={"filename": "legacy-contract-009.pdf", "title": "Archived Contract"},
            )
        )
        db.add(
            AuditEvent(
                organization_id=org_uuid,
                actor_user_id=admin_uuid,
                actor_name_snapshot="Alice Renamed",
                actor_email_snapshot="stage2-admin@example.com",
                action="document.permanently_deleted",
                resource_type="document",
                resource_id=str(deleted_doc_id),
                metadata_json={"filename": "purged-scan-777.pdf"},
            )
        )
        # Invite event with secret fields (invite_url / token_hash must be stripped)
        db.add(
            AuditEvent(
                organization_id=org_uuid,
                actor_user_id=admin_uuid,
                actor_name_snapshot="Alice Renamed",
                actor_email_snapshot="stage2-admin@example.com",
                action="organization.invite_created",
                resource_type="organization_invite",
                resource_id=str(uuid.uuid4()),
                metadata_json={
                    "email": "invitee@example.com",
                    "role": "reviewer",
                    "invite_url": "http://localhost:3000/invite/secret123",
                    "token_hash": "deadbeef1234",
                },
            )
        )
        await db.commit()

    # 1. Backward-compatible GET /api/v1/audit array + X-Total-Count header
    compat_res = await client.get("/api/v1/audit", headers={"X-Organization-Id": org_id})
    assert compat_res.status_code == 200
    assert "X-Total-Count" in compat_res.headers
    compat_items = compat_res.json()
    assert isinstance(compat_items, list)
    assert int(compat_res.headers["X-Total-Count"]) == len(compat_items)

    # 2. New paginated GET /api/v1/audit/events
    ev_res = await client.get(
        "/api/v1/audit/events?limit=20", headers={"X-Organization-Id": org_id}
    )
    assert ev_res.status_code == 200
    ev_payload = ev_res.json()
    assert ev_payload["total"] == len(compat_items)
    assert len(ev_payload["items"]) == ev_payload["total"]

    # Ensure secrets NEVER leak anywhere in the serialized response body
    serialized = json.dumps(ev_payload)
    for forbidden in (
        "super-secret-password",
        "tok_secret_value",
        "https://evil.local/reset?token=leak",
        "Confidential SSN 123-45-6789",
        "should-be-stripped",
        "http://localhost:3000/invite/secret123",
        "deadbeef1234",
    ):
        assert forbidden not in serialized

    by_action = {row["action"]: row for row in ev_payload["items"]}
    # Snapshot preserved "Alice Original" on organization.created even after rename
    assert by_action["organization.created"]["actor_name"] == "Alice Original"
    assert by_action["organization.created"]["actor_email"] == "stage2-admin@example.com"

    # Historical review.claimed falls back to current User and resolves filename via ReviewTask
    claimed_row = by_action["review.claimed"]
    assert claimed_row["actor_name"] == "Alice Renamed"
    assert claimed_row["document_id"] == str(active_doc_id)
    assert claimed_row["document_filename"] == "invoice-active-042.pdf"
    assert claimed_row["document_is_archived"] is False

    # Worker event resolves System Worker and allows filename/mime_type while stripping secrets
    uploaded_row = by_action["document.uploaded"]
    assert uploaded_row["actor_name"] == "System Worker"
    assert uploaded_row["actor_email"] is None
    assert uploaded_row["metadata_json"] == {
        "filename": "invoice-active-042.pdf",
        "mime_type": "application/pdf",
    }

    # Archived vs Permanently Deleted are distinct
    archived_row = by_action["document.archived"]
    assert archived_row["document_filename"] == "legacy-contract-009.pdf"
    assert archived_row["document_is_archived"] is True
    assert "Archived" in archived_row["summary"]

    deleted_row = by_action["document.permanently_deleted"]
    assert deleted_row["document_filename"] == "purged-scan-777.pdf"
    assert deleted_row["document_is_archived"] is False
    assert "Permanently deleted" in deleted_row["summary"]

    # Review edited_fields dict exposes key names only; job.* allows fencing_token
    sanitized_review = sanitize_audit_metadata(
        "review.approve",
        {"document_id": str(active_doc_id), "edited_fields": {"total_amount": "$999.00"}},
    )
    assert sanitized_review == {
        "document_id": str(active_doc_id),
        "edited_fields": ["total_amount"],
    }
    assert sanitize_audit_metadata("job.replayed", {"fencing_token": 7, "raw_token": "nope"}) == {
        "fencing_token": 7
    }

    # 3. Search, filters, date_from/date_to, and pagination
    search_doc = await client.get(
        "/api/v1/audit/events?q=invoice-active-042.pdf",
        headers={"X-Organization-Id": org_id},
    )
    assert search_doc.status_code == 200
    assert {r["action"] for r in search_doc.json()["items"]} == {
        "document.uploaded",
        "review.claimed",
    }

    filter_sys = await client.get(
        "/api/v1/audit/events?actor=system&action=document",
        headers={"X-Organization-Id": org_id},
    )
    assert filter_sys.status_code == 200
    assert [r["action"] for r in filter_sys.json()["items"]] == ["document.uploaded"]

    filter_old = await client.get(
        "/api/v1/audit/events",
        params={"date_to": (datetime.now(UTC) - timedelta(days=2)).isoformat()},
        headers={"X-Organization-Id": org_id},
    )
    assert filter_old.status_code == 200
    assert [r["action"] for r in filter_old.json()["items"]] == ["review.claimed"]

    page1 = await client.get(
        "/api/v1/audit/events?limit=2&offset=0", headers={"X-Organization-Id": org_id}
    )
    page2 = await client.get(
        "/api/v1/audit/events?limit=2&offset=2", headers={"X-Organization-Id": org_id}
    )
    assert len(page1.json()["items"]) == 2
    assert len(page2.json()["items"]) == 2
    assert {r["id"] for r in page1.json()["items"]}.isdisjoint(
        {r["id"] for r in page2.json()["items"]}
    )


async def test_personal_activity_rbac_visibility_and_cross_tenant_isolation(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Seed Org A with Admin, Reviewer, Viewer and Org B with Admin B
    admin_a = await _register_and_login(
        client, email="act-admin-a@example.com", full_name="Admin Alpha"
    )
    org_a_id = (await client.post("/api/v1/organizations", json={"name": "Activity Org A"})).json()[
        "id"
    ]
    org_a_uuid = uuid.UUID(org_a_id)

    # Register Reviewer A, Viewer A, and Admin B cleanly in separate cookie sessions
    reviewer_a_id = uuid.uuid4()
    viewer_a_id = uuid.uuid4()
    admin_b_id = uuid.uuid4()

    # Keep separate AsyncClients via shared app transport
    transport = client._transport  # type: ignore[attr-defined]
    csrf_headers = {"X-Requested-With": "XMLHttpRequest"}
    async with (
        AsyncClient(
            transport=transport, base_url="http://test", headers=csrf_headers
        ) as reviewer_client,
        AsyncClient(
            transport=transport, base_url="http://test", headers=csrf_headers
        ) as viewer_client,
        AsyncClient(
            transport=transport, base_url="http://test", headers=csrf_headers
        ) as admin_b_client,
    ):
        rev_user = await _register_and_login(
            reviewer_client, email="act-rev-a@example.com", full_name="Reviewer Alpha"
        )
        view_user = await _register_and_login(
            viewer_client, email="act-view-a@example.com", full_name="Viewer Alpha"
        )
        adm_b = await _register_and_login(
            admin_b_client, email="act-admin-b@example.com", full_name="Admin Beta"
        )
        reviewer_a_id = uuid.UUID(rev_user["id"])
        viewer_a_id = uuid.UUID(view_user["id"])
        admin_b_id = uuid.UUID(adm_b["id"])

        org_b_id = (
            await admin_b_client.post("/api/v1/organizations", json={"name": "Activity Org B"})
        ).json()["id"]
        org_b_uuid = uuid.UUID(org_b_id)

        # Add Reviewer & Viewer directly as members of Org A and switch sessions cleanly
        async with admin_session_factory() as db:
            db.add(
                OrganizationMember(
                    organization_id=org_a_uuid, user_id=reviewer_a_id, role=OrgRole.REVIEWER.value
                )
            )
            db.add(
                OrganizationMember(
                    organization_id=org_a_uuid, user_id=viewer_a_id, role=OrgRole.VIEWER.value
                )
            )
            doc_a_id = uuid.uuid4()
            doc_a_archived_id = uuid.uuid4()
            task_a_id = uuid.uuid4()
            doc_b_id = uuid.uuid4()

            await set_tenant_context(db, org_a_uuid)
            db.add(
                Document(
                    id=doc_a_id,
                    organization_id=org_a_uuid,
                    title="Alpha Doc",
                    original_filename="alpha-invoice.pdf",
                    mime_type="application/pdf",
                    size_bytes=512,
                    content_sha256="c" * 64,
                    status=DocumentStatus.EXTRACTED,
                    uploaded_by_user_id=uuid.UUID(admin_a["id"]),
                )
            )
            db.add(
                Document(
                    id=doc_a_archived_id,
                    organization_id=org_a_uuid,
                    title="Alpha Archived",
                    original_filename="alpha-archived.pdf",
                    mime_type="application/pdf",
                    size_bytes=600,
                    content_sha256="d" * 64,
                    status=DocumentStatus.ARCHIVED,
                    uploaded_by_user_id=uuid.UUID(admin_a["id"]),
                    deleted_at=datetime.now(UTC),
                )
            )
            await db.flush()
            db.add(
                ReviewTask(
                    id=task_a_id,
                    organization_id=org_a_uuid,
                    document_id=doc_a_id,
                    version_number=1,
                    status="completed",
                    reason="Reviewed",
                )
            )
            await db.flush()

            # Org A events across Admin, System Worker, Reviewer, Viewer
            await AuditService.record(
                db,
                organization_id=org_a_uuid,
                actor_user_id=uuid.UUID(admin_a["id"]),
                action="document.uploaded",
                resource_type="document",
                resource_id=str(doc_a_id),
                metadata={"filename": "alpha-invoice.pdf"},
            )
            await AuditService.record(
                db,
                organization_id=org_a_uuid,
                actor_user_id=uuid.UUID(admin_a["id"]),
                action="document.archived",
                resource_type="document",
                resource_id=str(doc_a_archived_id),
                metadata={"filename": "alpha-archived.pdf"},
            )
            await AuditService.record(
                db,
                organization_id=org_a_uuid,
                actor_user_id=None,
                action="document.parsed",
                resource_type="document",
                resource_id=str(doc_a_id),
                metadata={"page_count": 2},
            )
            await AuditService.record(
                db,
                organization_id=org_a_uuid,
                actor_user_id=uuid.UUID(admin_a["id"]),
                action="review.approve",
                resource_type="review_task",
                resource_id=str(task_a_id),
                metadata={"document_id": str(doc_a_id), "edited_fields": ["total_amount"]},
            )
            # Admin private RAG search & Workflow rule change (hidden from Reviewer & Viewer)
            await AuditService.record(
                db,
                organization_id=org_a_uuid,
                actor_user_id=uuid.UUID(admin_a["id"]),
                action="rag.search",
                resource_type="rag_search",
                metadata={"top_k": 5, "result_count": 2},
            )
            await AuditService.record(
                db,
                organization_id=org_a_uuid,
                actor_user_id=uuid.UUID(admin_a["id"]),
                action="workflow.rule_created",
                resource_type="workflow_rule",
                resource_id=str(uuid.uuid4()),
                metadata={"trigger_event": "document.extracted"},
            )
            # Reviewer's own RAG query (MUST appear to Reviewer, MUST NOT appear to Viewer)
            await AuditService.record(
                db,
                organization_id=org_a_uuid,
                actor_user_id=reviewer_a_id,
                action="rag.message_submitted",
                resource_type="conversation",
                resource_id=str(uuid.uuid4()),
                metadata={"top_k": 5, "has_document_scope": True},
            )
            # Viewer's own RAG search (visible to Viewer)
            await AuditService.record(
                db,
                organization_id=org_a_uuid,
                actor_user_id=viewer_a_id,
                action="rag.search",
                resource_type="rag_search",
                metadata={"top_k": 3, "result_count": 1},
            )

            # Seed Org B secret document + event
            await set_tenant_context(db, org_b_uuid)
            db.add(
                Document(
                    id=doc_b_id,
                    organization_id=org_b_uuid,
                    title="Beta Secret Doc",
                    original_filename="beta-confidential.pdf",
                    mime_type="application/pdf",
                    size_bytes=777,
                    content_sha256="e" * 64,
                    status=DocumentStatus.UPLOADED,
                    uploaded_by_user_id=admin_b_id,
                )
            )
            await db.flush()
            await AuditService.record(
                db,
                organization_id=org_b_uuid,
                actor_user_id=admin_b_id,
                action="document.uploaded",
                resource_type="document",
                resource_id=str(doc_b_id),
                metadata={"filename": "beta-confidential.pdf"},
            )
            await db.commit()

        # Reviewer & Viewer remain forbidden from /audit and /audit/events (403)
        for denied_client in (reviewer_client, viewer_client):
            assert (
                await denied_client.get("/api/v1/audit", headers={"X-Organization-Id": org_a_id})
            ).status_code == 403
            assert (
                await denied_client.get(
                    "/api/v1/audit/events", headers={"X-Organization-Id": org_a_id}
                )
            ).status_code == 403

        # Admin /activity -> sees all org A events, zero org B events
        adm_act = await client.get(
            "/api/v1/audit/activity", headers={"X-Organization-Id": org_a_id}
        )
        assert adm_act.status_code == 200
        adm_payload = adm_act.json()
        assert adm_payload["visibility_scope"] == "all_organization"
        adm_actions = {e["action"] for e in adm_payload["items"]}
        assert {
            "organization.created",
            "document.uploaded",
            "document.archived",
            "document.parsed",
            "review.approve",
            "workflow.rule_created",
            "rag.message_submitted",
        }.issubset(adm_actions)
        assert "beta-confidential.pdf" not in json.dumps(adm_payload)

        # Reviewer /activity -> own + authorized org document/review events (incl. archived)
        rev_act = await reviewer_client.get(
            "/api/v1/audit/activity", headers={"X-Organization-Id": org_a_id}
        )
        assert rev_act.status_code == 200
        rev_payload = rev_act.json()
        assert rev_payload["visibility_scope"] == "own_and_documents"
        rev_pairs = {(e["action"], e["actor_user_id"]) for e in rev_payload["items"]}
        assert ("document.uploaded", admin_a["id"]) in rev_pairs
        assert ("document.archived", admin_a["id"]) in rev_pairs
        assert ("document.parsed", None) in rev_pairs
        assert ("review.approve", admin_a["id"]) in rev_pairs
        assert ("rag.message_submitted", rev_user["id"]) in rev_pairs
        # Excluded: Admin rag.search, workflow.rule_created, org.created, Viewer rag.search
        assert ("rag.search", admin_a["id"]) not in rev_pairs
        assert ("workflow.rule_created", admin_a["id"]) not in rev_pairs
        assert ("organization.created", admin_a["id"]) not in rev_pairs
        assert ("rag.search", view_user["id"]) not in rev_pairs
        # Archived doc filename resolved cleanly without file content exposure
        archived_items = [e for e in rev_payload["items"] if e["action"] == "document.archived"]
        assert archived_items[0]["document_filename"] == "alpha-archived.pdf"
        assert archived_items[0]["document_is_archived"] is True

        # Viewer /activity -> own activity only
        view_act = await viewer_client.get(
            "/api/v1/audit/activity", headers={"X-Organization-Id": org_a_id}
        )
        assert view_act.status_code == 200
        view_payload = view_act.json()
        assert view_payload["visibility_scope"] == "own_only"
        assert len(view_payload["items"]) == 1
        assert view_payload["items"][0]["action"] == "rag.search"
        assert view_payload["items"][0]["actor_user_id"] == view_user["id"]

        # Cross-tenant isolation: Admin B cannot access Org A activity or see Org A filenames
        assert (
            await admin_b_client.get(
                "/api/v1/audit/activity", headers={"X-Organization-Id": org_a_id}
            )
        ).status_code == 404
        org_b_act = await admin_b_client.get(
            "/api/v1/audit/activity", headers={"X-Organization-Id": org_b_id}
        )
        assert org_b_act.status_code == 200
        assert "alpha-invoice.pdf" not in json.dumps(org_b_act.json())
