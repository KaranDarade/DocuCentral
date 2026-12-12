"""Stage 4 & 5 tests: extraction, deterministic validation, HITL review workflow & correction."""

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.providers import DeterministicAIProvider
from app.extraction.validation_engine import evaluate_validation_rules
from app.extraction.worker_handler import handle_classify_extract
from app.parsing.worker_handler import handle_parse_document
from app.processing.worker import JobWorker
from app.storage.backend import LocalStorageBackend
from tests.conftest import get_test_settings


def test_deterministic_validation_invoice_math() -> None:
    rules = [
        {"rule_key": "req_vendor", "type": "required", "field": "vendor_name", "severity": "error"},
        {
            "rule_key": "math",
            "type": "math_sum_equals",
            "addends": ["subtotal", "tax_amount"],
            "target": "total_amount",
            "tolerance": 0.05,
            "severity": "error",
        },
    ]
    bad = evaluate_validation_rules(
        field_values={
            "vendor_name": "Acme",
            "subtotal": "100.00",
            "tax_amount": "10.00",
            "total_amount": "120.00",
        },
        rules=rules,
    )
    assert [o.passed for o in bad] == [True, False]

    good = evaluate_validation_rules(
        field_values={
            "vendor_name": "Acme",
            "subtotal": "100.00",
            "tax_amount": "10.00",
            "total_amount": "110.00",
        },
        rules=rules,
    )
    assert [o.passed for o in good] == [True, True]


async def test_end_to_end_parse_extract_validation_failure_and_hitl_correction(
    client: AsyncClient,
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={"email": "rev@example.com", "full_name": "Rev Admin", "password": "Password123!"},
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Review Org"})).json()["id"]

    # Intentional arithmetic discrepancy: 100 + 8 != 150 -> triggers needs_review + ReviewTask
    invoice_text = (
        b"Vendor: Acme Cloud Systems\n"
        b"Invoice Number: INV-2026-007\n"
        b"Date: 2026-11-15\n"
        b"Subtotal: $100.00\n"
        b"Tax: $8.00\n"
        b"Total: $150.00\n"
    )
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("inv_007.txt", invoice_text, "text/plain")},
    )
    assert up.status_code == 201
    doc_id = up.json()["id"]

    cfg = get_test_settings()
    storage = LocalStorageBackend(cfg.local_storage_dir)
    ai_provider = DeterministicAIProvider()
    worker = JobWorker(
        worker_session_factory,
        worker_id="extract-w",
        max_concurrent_jobs=1,
        handlers={
            "parse_document": lambda j: handle_parse_document(
                j, session_factory=worker_session_factory, storage=storage, enable_ocr=False
            ),
            "classify_extract": lambda j: handle_classify_extract(
                j, session_factory=worker_session_factory, ai_provider=ai_provider, settings=cfg
            ),
        },
    )

    # First run processes parse_document, second processes classify_extract (skip noop index_doc)
    await worker.run_once(include_maintenance=False)
    await worker.run_once(include_maintenance=False)

    ext = await client.get(
        f"/api/v1/documents/{doc_id}/extraction",
        headers={"X-Organization-Id": org_id},
    )
    assert ext.status_code == 200
    data = ext.json()
    assert data["document_type_slug"] == "invoice"
    assert data["status"] == "needs_review"
    assert any(
        v["rule_key"] == "invoice_math_balance" and v["passed"] is False
        for v in data["validations"]
    )

    # Review task created automatically
    q_res = await client.get("/api/v1/reviews", headers={"X-Organization-Id": org_id})
    assert q_res.status_code == 200
    tasks = q_res.json()
    assert len(tasks) == 1
    task_id = tasks[0]["id"]

    # Claim & inspect workspace
    claim = await client.post(
        f"/api/v1/reviews/{task_id}/claim", headers={"X-Organization-Id": org_id}
    )
    assert claim.status_code == 200
    assert claim.json()["status"] == "in_progress"

    ws = await client.get(f"/api/v1/reviews/{task_id}", headers={"X-Organization-Id": org_id})
    assert ws.status_code == 200
    assert len(ws.json()["fields"]) >= 5

    # Human reviewer corrects total_amount -> deterministic validation re-runs & passes!
    dec = await client.post(
        f"/api/v1/reviews/{task_id}/decision",
        headers={"X-Organization-Id": org_id},
        json={
            "decision": "correct",
            "comment": "Fixed OCR total mismatch.",
            "field_updates": {"total_amount": "108.00"},
        },
    )
    assert dec.status_code == 200
    assert dec.json()["field_diffs"]["total_amount"] == {"before": "150.00", "after": "108.00"}

    ext_after = await client.get(
        f"/api/v1/documents/{doc_id}/extraction",
        headers={"X-Organization-Id": org_id},
    )
    assert ext_after.json()["status"] == "approved"
    assert all(
        v["passed"] is True
        for v in ext_after.json()["validations"]
        if v["rule_key"] == "invoice_math_balance"
    )

    # Re-running classify_extract on another invalid doc must not duplicate open review tasks
    up2 = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("inv_dup.txt", invoice_text, "text/plain")},
    )
    assert up2.status_code == 201
    doc2_id = up2.json()["id"]
    await worker.run_once(include_maintenance=False)
    await worker.run_once(include_maintenance=False)
    # Force a second classify_extract invocation directly for the same doc version
    dup_job = (
        await client.post(
            "/api/v1/jobs",
            headers={"X-Organization-Id": org_id},
            json={
                "document_id": doc2_id,
                "document_ver": 1,
                "job_type": "classify_extract",
                "content_sha256": "force-rerun-sha",
                "payload": {},
            },
        )
    ).json()["job"]
    await worker.run_once(include_maintenance=False)
    assert dup_job is not None
    pending = [
        t
        for t in (await client.get("/api/v1/reviews", headers={"X-Organization-Id": org_id})).json()
        if t["document_id"] == doc2_id
    ]
    assert len(pending) == 1
