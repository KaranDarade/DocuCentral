"""Stabilization regression tests for QA-01 through QA-09 and Gemini 3.1 Flash-Lite."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.providers import AIProviderError, DeterministicAIProvider, GeminiAIProvider
from app.core.config import Settings
from app.extraction.worker_handler import handle_classify_extract
from app.parsing.worker_handler import handle_parse_document
from app.processing.worker import JobWorker
from app.rag.worker_handler import handle_index_document
from app.reviews.models import ReviewTask
from app.storage.backend import LocalStorageBackend
from tests.conftest import DEFAULT_APP_URL, get_test_settings


def _build_worker(
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> JobWorker:
    cfg = get_test_settings()
    storage = LocalStorageBackend(cfg.local_storage_dir)
    ai_provider = DeterministicAIProvider()
    return JobWorker(
        worker_session_factory,
        worker_id="qa-stab-w",
        max_concurrent_jobs=1,
        handlers={
            "parse_document": lambda j: handle_parse_document(
                j, session_factory=worker_session_factory, storage=storage, enable_ocr=False
            ),
            "classify_extract": lambda j: handle_classify_extract(
                j, session_factory=worker_session_factory, ai_provider=ai_provider, settings=cfg
            ),
            "index_document": lambda j: handle_index_document(
                j, session_factory=worker_session_factory, ai_provider=ai_provider
            ),
        },
    )


async def test_qa01_review_decision_rejects_invalid_types_and_math_atomically(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "qa01@example.com",
            "full_name": "QA01 Reviewer",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "QA01 Invoice Org"})).json()[
        "id"
    ]

    invoice_text = (
        b"Vendor: Northwind Cloud Ltd\n"
        b"Invoice Number: INV-2026-401\n"
        b"Date: 2026-11-20\n"
        b"Due Date: 2026-12-20\n"
        b"Subtotal: $100.00\n"
        b"Tax: $8.00\n"
        b"Total: $150.00\n"
    )
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("inv_401.txt", invoice_text, "text/plain")},
    )
    assert up.status_code == 201
    doc_id = up.json()["id"]

    worker = _build_worker(worker_session_factory)
    await worker.run_once(include_maintenance=False)
    await worker.run_once(include_maintenance=False)

    tasks = (await client.get("/api/v1/reviews", headers={"X-Organization-Id": org_id})).json()
    assert len(tasks) == 1
    task_id = tasks[0]["id"]

    claim = await client.post(
        f"/api/v1/reviews/{task_id}/claim", headers={"X-Organization-Id": org_id}
    )
    assert claim.status_code == 200

    # Invalid inputs (non-numeric, NaN, bad ISO date, empty required, math mismatch) must return 422
    bad_payloads = [
        {
            "decision": "approve",
            "comment": "Bad numeric",
            "field_updates": {"total_amount": "not-a-number"},
        },
        {
            "decision": "approve",
            "comment": "NaN numeric",
            "field_updates": {"tax_amount": "NaN"},
        },
        {
            "decision": "approve",
            "comment": "Empty numeric",
            "field_updates": {"subtotal": ""},
        },
        {
            "decision": "approve",
            "comment": "Impossible calendar date",
            "field_updates": {"due_date": "2026-99-99"},
        },
        {
            "decision": "correct",
            "comment": "Still unbalanced",
            "field_updates": {"subtotal": "100.00", "tax_amount": "8.00", "total_amount": "999.00"},
        },
    ]
    for payload in bad_payloads:
        bad_res = await client.post(
            f"/api/v1/reviews/{task_id}/decision",
            headers={"X-Organization-Id": org_id},
            json=payload,
        )
        assert bad_res.status_code == 422, bad_res.text

        # Atomic rollback: task stays in_progress and total_amount remains $150.00
        async with admin_session_factory() as db:
            row = (
                await db.execute(select(ReviewTask).where(ReviewTask.id == uuid.UUID(task_id)))
            ).scalar_one()
            assert row.status == "in_progress"
        ext_mid = (
            await client.get(
                f"/api/v1/documents/{doc_id}/extraction",
                headers={"X-Organization-Id": org_id},
            )
        ).json()
        fields_mid = {f["field_key"]: f for f in ext_mid["fields"]}
        assert fields_mid["total_amount"]["raw_value"] == "150.00"
        assert fields_mid["total_amount"]["normalized_value"] == {"number": 150.0}

    # Valid balanced correction succeeds atomically
    good_res = await client.post(
        f"/api/v1/reviews/{task_id}/decision",
        headers={"X-Organization-Id": org_id},
        json={
            "decision": "correct",
            "comment": "Verified line-item math",
            "field_updates": {
                "subtotal": "100.00",
                "tax_amount": "15.00",
                "total_amount": "115.00",
                "due_date": "2026-12-31",
            },
        },
    )
    assert good_res.status_code == 200, good_res.text
    assert good_res.json()["decision"] == "correct"

    ext_after = (
        await client.get(
            f"/api/v1/documents/{doc_id}/extraction",
            headers={"X-Organization-Id": org_id},
        )
    ).json()
    assert ext_after["status"] == "approved"
    assert all(v["passed"] for v in ext_after["validations"])


async def test_qa04_archive_document_cancels_open_reviews_and_blocks_claim(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "qa04@example.com",
            "full_name": "QA04 Owner",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "QA04 Archive Org"})).json()[
        "id"
    ]

    # Doc 1: open review -> cancelled when archived
    up_open = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={
            "file": (
                "open_inv.txt",
                (
                    b"Vendor: Open Vendor\nInvoice Number: INV-OPEN-1\n"
                    b"Date: 2026-11-20\nSubtotal: $50.00\nTax: $5.00\nTotal: $99.00\n"
                ),
                "text/plain",
            )
        },
    )
    open_doc_id = up_open.json()["id"]

    worker = _build_worker(worker_session_factory)
    await worker.run_once(include_maintenance=False)
    await worker.run_once(include_maintenance=False)

    tasks = (await client.get("/api/v1/reviews", headers={"X-Organization-Id": org_id})).json()
    assert len(tasks) == 1
    open_task_id = tasks[0]["id"]

    # Doc 2: finalized review -> preserved in audit history when archived
    up_done = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={
            "file": (
                "done_inv.txt",
                (
                    b"Vendor: Done Vendor\nInvoice Number: INV-DONE-2\n"
                    b"Date: 2026-11-20\nSubtotal: $40.00\nTax: $5.00\nTotal: $90.00\n"
                ),
                "text/plain",
            )
        },
    )
    done_doc_id = up_done.json()["id"]
    await worker.run_once(include_maintenance=False)
    await worker.run_once(include_maintenance=False)
    await worker.run_once(include_maintenance=False)

    tasks_two = (await client.get("/api/v1/reviews", headers={"X-Organization-Id": org_id})).json()
    done_task_id = next(t["id"] for t in tasks_two if t["document_id"] == done_doc_id)
    await client.post(
        f"/api/v1/reviews/{done_task_id}/claim", headers={"X-Organization-Id": org_id}
    )
    final_res = await client.post(
        f"/api/v1/reviews/{done_task_id}/decision",
        headers={"X-Organization-Id": org_id},
        json={"decision": "reject", "comment": "Reject prior to archive", "field_updates": {}},
    )
    assert final_res.status_code == 200

    # Archive both documents
    del_open = await client.delete(
        f"/api/v1/documents/{open_doc_id}", headers={"X-Organization-Id": org_id}
    )
    assert del_open.status_code == 200
    del_done = await client.delete(
        f"/api/v1/documents/{done_doc_id}", headers={"X-Organization-Id": org_id}
    )
    assert del_done.status_code == 200

    # Active queue hides archived documents; open stays cancelled, finalized stays rejected
    remaining = (await client.get("/api/v1/reviews", headers={"X-Organization-Id": org_id})).json()
    assert remaining == []

    async with admin_session_factory() as db:
        open_row = (
            await db.execute(select(ReviewTask).where(ReviewTask.id == uuid.UUID(open_task_id)))
        ).scalar_one()
        done_row = (
            await db.execute(select(ReviewTask).where(ReviewTask.id == uuid.UUID(done_task_id)))
        ).scalar_one()
        assert open_row.status == "cancelled"
        assert done_row.status == "rejected"

    # Direct claim or workspace fetch rejects archived doc review tasks
    claim_archived = await client.post(
        f"/api/v1/reviews/{open_task_id}/claim", headers={"X-Organization-Id": org_id}
    )
    assert claim_archived.status_code == 409


async def test_qa08_workflow_and_custom_document_type_patch_endpoints(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "qa08-admin@example.com",
            "full_name": "QA08 Admin",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "QA08 Config Org"})).json()[
        "id"
    ]

    # Create & register a viewer to verify RBAC enforcement on PATCH endpoints
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "qa08-viewer@example.com",
            "full_name": "QA08 Viewer",
            "password": "Password123!",
        },
    )
    # Switch back to admin by re-logging in
    await client.post(
        "/api/v1/auth/login",
        json={"email": "qa08-admin@example.com", "password": "Password123!"},
    )
    add_v = await client.post(
        "/api/v1/organizations/current/members",
        headers={"X-Organization-Id": org_id},
        json={"email": "qa08-viewer@example.com", "role": "viewer"},
    )
    assert add_v.status_code in (200, 201)

    # Create custom workflow rule and update it completely
    wf = await client.post(
        "/api/v1/workflows",
        headers={"X-Organization-Id": org_id},
        json={
            "name": "Initial Invoice Rule",
            "trigger_event": "validation.failed",
            "condition_json": {"document_type_slug": "invoice"},
            "actions_json": [{"type": "notify", "title": "Old Alert"}],
        },
    )
    assert wf.status_code == 201
    wf_id = wf.json()["id"]

    # SSRF block must apply to webhook URL updates too
    ssrf_patch = await client.patch(
        f"/api/v1/workflows/{wf_id}",
        headers={"X-Organization-Id": org_id},
        json={
            "actions_json": [{"type": "webhook", "url": "http://127.0.0.1:9000/steal"}],
        },
    )
    assert ssrf_patch.status_code == 400

    wf_patch = await client.patch(
        f"/api/v1/workflows/{wf_id}",
        headers={"X-Organization-Id": org_id},
        json={
            "name": "Updated Contract Extracted Rule",
            "trigger_event": "document.extracted",
            "condition_json": {"document_type_slug": "contract"},
            "actions_json": [{"type": "notify", "title": "Contract Extracted"}],
            "is_active": False,
        },
    )
    assert wf_patch.status_code == 200, wf_patch.text
    wf_data = wf_patch.json()
    assert wf_data["name"] == "Updated Contract Extracted Rule"
    assert wf_data["trigger_event"] == "document.extracted"
    assert wf_data["condition_json"] == {"document_type_slug": "contract"}
    assert wf_data["is_active"] is False

    # Create custom document type and update it; built-in types must stay locked with 403
    types_list = (
        await client.get("/api/v1/document-types", headers={"X-Organization-Id": org_id})
    ).json()
    builtin_invoice = next(dt for dt in types_list if dt["slug"] == "invoice")

    locked_res = await client.patch(
        f"/api/v1/document-types/{builtin_invoice['id']}",
        headers={"X-Organization-Id": org_id},
        json={"name": "Hijacked Builtin"},
    )
    assert locked_res.status_code == 403

    created_dt = await client.post(
        "/api/v1/document-types",
        headers={"X-Organization-Id": org_id},
        json={
            "slug": "purchase_order",
            "name": "Purchase Order",
            "description": "PO v1",
            "field_schema": [{"key": "po_number", "label": "PO Number", "type": "string"}],
            "validation_rules": [],
        },
    )
    assert created_dt.status_code == 201
    dt_id = created_dt.json()["id"]

    updated_dt = await client.patch(
        f"/api/v1/document-types/{dt_id}",
        headers={"X-Organization-Id": org_id},
        json={
            "name": "Purchase Order v2",
            "description": "PO with total",
            "field_schema": [
                {"key": "po_number", "label": "PO Number", "type": "string"},
                {"key": "total_amount", "label": "Total", "type": "number"},
            ],
            "is_active": False,
        },
    )
    assert updated_dt.status_code == 200, updated_dt.text
    assert updated_dt.json()["name"] == "Purchase Order v2"
    assert len(updated_dt.json()["field_schema"]) == 2
    assert updated_dt.json()["is_active"] is False

    # Audit events must exist for both updates
    async with admin_session_factory() as db:
        actions = (
            (
                await db.execute(
                    text(
                        "SELECT action FROM public.audit_events "
                        "WHERE organization_id = :org ORDER BY created_at"
                    ),
                    {"org": org_id},
                )
            )
            .scalars()
            .all()
        )
        assert "workflow.rule_updated" in actions
        assert "document_type.updated" in actions

    # Viewer cannot PATCH workflows or custom document types
    await client.post(
        "/api/v1/auth/login",
        json={"email": "qa08-viewer@example.com", "password": "Password123!"},
    )
    assert (
        await client.patch(
            f"/api/v1/workflows/{wf_id}",
            headers={"X-Organization-Id": org_id},
            json={"name": "Unauthorized"},
        )
    ).status_code == 403
    assert (
        await client.patch(
            f"/api/v1/document-types/{dt_id}",
            headers={"X-Organization-Id": org_id},
            json={"name": "Unauthorized"},
        )
    ).status_code == 403


async def test_qa05_qa09_scoped_rag_isolation_and_clean_snippet_formatting(
    client: AsyncClient,
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    provider = DeterministicAIProvider()
    usage_out: dict[str, int] = {}
    prompt = (
        "Question: What is the invoice total and due date?\n\n"
        "Retrieved Excerpts:\n"
        "[C1] Alpha Invoice (p.1): Vendor Alpha Logistics Invoice INV-100 "
        "Subtotal $2000.00 Tax $200.00 Total $2200.00 Due Date 2026-12-15.\n"
    )
    chunks: list[str] = []
    async for delta in provider.stream_with_usage(
        system_prompt="Answer concisely", user_prompt=prompt, usage_out=usage_out
    ):
        chunks.append(delta)
    rendered = "".join(chunks)
    assert "[1]" in rendered
    assert "$2200.00" in rendered
    assert "Due Date 2026-12-15." in rendered

    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "qa05@example.com",
            "full_name": "QA05 Analyst",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "QA05 Scoped Org"})).json()[
        "id"
    ]

    up_a = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={
            "file": (
                "alpha_inv.txt",
                b"Vendor: Alpha Cloud\nInvoice Number: INV-ALPHA-1\nTotal: $2200.00\n",
                "text/plain",
            )
        },
    )
    up_b = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={
            "file": (
                "beta_contract.txt",
                (
                    b"Master Services Agreement with Beta Corp. "
                    b"Payment Terms Net 45 days. Governing law Delaware.\n"
                ),
                "text/plain",
            )
        },
    )
    doc_a_id = up_a.json()["id"]
    doc_b_id = up_b.json()["id"]

    worker = _build_worker(worker_session_factory)
    for _ in range(6):
        await worker.run_once(include_maintenance=False)

    # Scoped conversation bound strictly to doc_a_id
    conv = await client.post(
        "/api/v1/conversations",
        headers={"X-Organization-Id": org_id},
        json={"title": "Alpha Only", "document_ids": [doc_a_id]},
    )
    assert conv.status_code == 201
    conv_id = conv.json()["id"]
    assert conv.json()["document_ids"] == [doc_a_id]

    stream_res = await client.post(
        f"/api/v1/conversations/{conv_id}/messages/stream",
        headers={"X-Organization-Id": org_id},
        json={"content": "What is the Beta Corp payment term or Delaware clause?", "top_k": 5},
    )
    assert stream_res.status_code == 200
    assert doc_b_id not in stream_res.text

    # Unscoped quick search vs scoped quick search both respect document_ids filter
    scoped_search = await client.post(
        "/api/v1/rag/search",
        headers={"X-Organization-Id": org_id},
        json={"query": "Alpha Beta Total", "top_k": 5, "document_ids": [doc_a_id]},
    )
    assert scoped_search.status_code == 200
    hit_doc_ids = {h["document_id"] for h in scoped_search.json()}
    assert doc_a_id in hit_doc_ids
    assert doc_b_id not in hit_doc_ids


@pytest.mark.parametrize(
    ("question_id", "question_text", "expected_answer"),
    [
        ("Q01_invoice_num", "What is the invoice number?", "INV-2026-089 [1]"),
        ("Q02_vendor", "Who issued this invoice?", "Apex Freight Logistics Inc. [1]"),
        ("Q03_date", "When was this invoice issued?", "2026-11-12 [1]"),
        ("Q04_due_date", "When is payment due?", "2026-12-12 [1]"),
        ("Q05_subtotal", "What is the subtotal before tax?", "$1,850.00 [1]"),
        ("Q06_tax", "What is the tax amount?", "$350.00 [1]"),
        ("Q07_total", "What is the final total amount?", "$2,200.00 [1]"),
        (
            "Q08_math_check",
            "Does subtotal plus tax equal total?",
            "Yes: $1,850.00 + $350.00 = $2,200.00 [1]",
        ),
        ("Q09_payment_terms", "What are the payment terms?", "Net 30 days via ACH transfer [1]"),
        (
            "Q10_missing_po",
            "What is the customer PO number?",
            "Not stated in the provided document excerpt [1]",
        ),
        (
            "Q11_missing_addr",
            "What is the billing street address?",
            "Not stated in the provided excerpts [1]",
        ),
        (
            "Q12_summary_2s",
            "Summarize this document in 2 sentences.",
            (
                "Apex Freight issued INV-2026-089 for $2,200.00 due 2026-12-12. "
                "Payment terms are Net 30 via ACH [1]."
            ),
        ),
        (
            "Q13_compare_inv",
            "Compare the totals of INV-2026-089 and INV-2026-090.",
            "INV-2026-089 totals $2,200.00 [1], whereas INV-2026-090 totals $945.00 [2].",
        ),
        (
            "Q14_followup_tax",
            "Based on that subtotal, what tax rate was applied?",
            "The $350.00 tax on $1,850.00 represents approximately 18.92% [1].",
        ),
        (
            "Q15_citation_only",
            "Cite the governing jurisdiction clause.",
            "The Master Agreement specifies New York governing law [2].",
        ),
    ],
)
async def test_workstream_f_gemini_31_flash_lite_qa_matrix_with_mock_transport(
    monkeypatch: pytest.MonkeyPatch,
    question_id: str,
    question_text: str,
    expected_answer: str,
) -> None:
    """Verify Gemini 3.1 Flash-Lite + gemini-embedding-001 protocol across Q1-Q15."""
    cfg = Settings(
        secret_key="test-secret-key-at-least-thirty-two-chars-long",
        database_url=DEFAULT_APP_URL,
        ai_provider="gemini",
        gemini_api_key="test-synthetic-gemini-key",
    )
    assert cfg.gemini_chat_model == "gemini-3.1-flash-lite"
    assert cfg.gemini_embed_model == "gemini-embedding-001"
    assert cfg.rag_embedding_dim == 768

    recorded_requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-goog-api-key") == "test-synthetic-gemini-key"
        assert "key=" not in str(request.url)
        body = json.loads(request.content.decode("utf-8"))
        recorded_requests.append({"url": str(request.url), "body": body})

        if str(request.url).endswith(":embedContent"):
            assert body["outputDimensionality"] == 768
            return httpx.Response(200, json={"embedding": {"values": [0.025] * 768}})

        if ":streamGenerateContent" in str(request.url):
            assert "gemini-3.1-flash-lite" in str(request.url)
            sse_frames = [
                {
                    "candidates": [{"content": {"parts": [{"text": expected_answer[:12]}]}}],
                },
                {
                    "candidates": [{"content": {"parts": [{"text": expected_answer[12:]}]}}],
                    "usageMetadata": {"promptTokenCount": 420, "candidatesTokenCount": 32},
                },
            ]
            payload = (
                "\n\n".join(f"data: {json.dumps(frame)}" for frame in sse_frames)
                + "\n\ndata: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=payload.encode("utf-8"),
            )

        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "document_type_slug": "invoice",
                                            "confidence": 0.94,
                                            "fields": {"invoice_number": "INV-2026-089"},
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ],
                "usageMetadata": {"promptTokenCount": 190, "candidatesTokenCount": 24},
            },
        )

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *args, **kwargs: real_async_client(*args, **{**kwargs, "transport": transport}),
    )

    provider = GeminiAIProvider(
        api_key=cfg.gemini_api_key or "",
        chat_model=cfg.gemini_chat_model,
        embed_model=cfg.gemini_embed_model,
        embed_dim=cfg.rag_embedding_dim,
    )

    # 1. Verify embeddings dimensionality
    vecs = await provider.embed_texts([question_text])
    assert len(vecs) == 1 and len(vecs[0]) == 768

    # 2. Verify streaming grounded Q&A for Q1-Q15
    usage_out: dict[str, int] = {}
    out_parts: list[str] = []
    async for delta in provider.stream_with_usage(
        system_prompt="Answer strictly from document sources and cite [n].",
        user_prompt=f"ID={question_id}\nQuestion: {question_text}",
        usage_out=usage_out,
    ):
        out_parts.append(delta)
    assert "".join(out_parts) == expected_answer
    assert usage_out["prompt_tokens"] == 420
    assert usage_out["completion_tokens"] == 32

    # 3. Verify structured JSON classification output
    if question_id == "Q01_invoice_num":
        extraction = await provider.generate_json(
            system_prompt="Return JSON extraction.",
            user_prompt="Invoice text",
        )
        assert extraction.data["document_type_slug"] == "invoice"
        assert extraction.prompt_tokens == 190


async def test_workstream_f_gemini_error_propagation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(429, json={"error": {"message": "Quota exceeded"}})
    )
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *args, **kwargs: real_async_client(*args, **{**kwargs, "transport": transport}),
    )

    provider = GeminiAIProvider(
        api_key="test-key",
        chat_model="gemini-3.1-flash-lite",
        embed_model="gemini-embedding-001",
        embed_dim=768,
    )
    with pytest.raises(AIProviderError, match="Gemini error 429"):
        await provider.generate_json(system_prompt="sys", user_prompt="usr")
