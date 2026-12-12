"""Stage 6, 7 & 8 tests: hybrid RAG, SSE citations, workflows, SSRF, notifications, eval."""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.providers import DeterministicAIProvider
from app.core.exceptions import BadRequestError
from app.eval.metrics import (
    compute_ece_and_brier,
    compute_field_f1,
    deterministic_split,
    fit_temperature_scaler,
)
from app.extraction.worker_handler import handle_classify_extract
from app.parsing.worker_handler import handle_parse_document
from app.processing.worker import JobWorker
from app.rag.worker_handler import handle_index_document
from app.storage.backend import LocalStorageBackend
from app.workflows.ssrf import sign_webhook_payload, validate_webhook_url
from tests.conftest import get_test_settings


def test_ssrf_and_eval_calibration_metrics() -> None:
    for bad in (
        "http://127.0.0.1:8080/hook",
        "https://localhost/hook",
        "http://169.254.169.254/latest/meta-data/",
        "ftp://example.com/file",
    ):
        with pytest.raises(BadRequestError):
            validate_webhook_url(bad, allow_private_ips=False)

    sig = sign_webhook_payload("secret", b'{"ok":true}')
    assert sig.startswith("sha256=") and len(sig) == 71

    # 70/30 deterministic split is reproducible and balanced
    splits = [deterministic_split(f"doc-{i}") for i in range(200)]
    cal_ratio = splits.count("calibration") / 200
    assert 0.55 <= cal_ratio <= 0.85

    f1 = compute_field_f1(
        {"vendor_name": "Acme Corp", "total": "100"}, {"vendor_name": "acme corp"}
    )
    assert 0.0 < f1 < 1.0

    temp = fit_temperature_scaler([0.9, 0.8, 0.3], [1, 1, 0])
    assert 0.25 <= temp <= 4.0
    ece, brier = compute_ece_and_brier([0.9, 0.8, 0.2], [1, 1, 0])
    assert 0.0 <= ece <= 1.0 and 0.0 <= brier <= 1.0


async def test_rag_streaming_workflow_notifications_and_eval_pipeline(
    client: AsyncClient,
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={"email": "ops@example.com", "full_name": "Ops Lead", "password": "Password123!"},
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Ops Org"})).json()["id"]

    # Create workflow rule triggered by validation.failed -> in-app notification + tag
    wf = await client.post(
        "/api/v1/workflows",
        headers={"X-Organization-Id": org_id},
        json={
            "name": "Alert on Invoice Math Failure",
            "trigger_event": "validation.failed",
            "condition_json": {"document_type_slug": "invoice"},
            "actions_json": [
                {"type": "notify", "title": "Invoice Math Mismatch Detected"},
                {"type": "add_tag", "tag": "needs-finance-audit"},
            ],
        },
    )
    assert wf.status_code == 201

    # Upload invoice triggering validation error + RAG indexing
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={
            "file": (
                "cloud_invoice.txt",
                (
                    b"Vendor: Nebula Hosting LLC\n"
                    b"Invoice Number: INV-9001\n"
                    b"Date: 2026-11-20\n"
                    b"Subtotal: $200.00\n"
                    b"Tax: $20.00\n"
                    b"Total: $999.00\n"
                    b"Payment is net 30 days via ACH wire transfer.\n"
                ),
                "text/plain",
            )
        },
    )
    assert up.status_code == 201
    doc_id = up.json()["id"]

    cfg = get_test_settings()
    storage = LocalStorageBackend(cfg.local_storage_dir)
    ai = DeterministicAIProvider()
    worker = JobWorker(
        worker_session_factory,
        worker_id="full-w",
        handlers={
            "parse_document": lambda j: handle_parse_document(
                j, session_factory=worker_session_factory, storage=storage, enable_ocr=False
            ),
            "classify_extract": lambda j: handle_classify_extract(
                j, session_factory=worker_session_factory, ai_provider=ai, settings=cfg
            ),
            "index_document": lambda j: handle_index_document(
                j, session_factory=worker_session_factory, ai_provider=ai
            ),
        },
    )
    # Run parse_document, classify_extract, index_document
    await worker.run_once(include_maintenance=False)
    await worker.run_once(include_maintenance=False)
    await worker.run_once(include_maintenance=False)

    # 1. Verify workflow created notification & applied tag
    notif_res = await client.get("/api/v1/notifications", headers={"X-Organization-Id": org_id})
    assert notif_res.status_code == 200
    assert notif_res.json()["unread_count"] == 1
    assert notif_res.json()["items"][0]["title"] == "Invoice Math Mismatch Detected"

    doc_after = (
        await client.get(f"/api/v1/documents/{doc_id}", headers={"X-Organization-Id": org_id})
    ).json()
    assert "needs-finance-audit" in doc_after["tags"]

    # 2. Hybrid RAG search & SSE streaming chat with citation persistence
    search_res = await client.post(
        "/api/v1/rag/search",
        headers={"X-Organization-Id": org_id},
        json={"query": "ACH wire transfer net 30", "top_k": 3},
    )
    assert search_res.status_code == 200
    assert len(search_res.json()) >= 1
    assert search_res.json()[0]["document_id"] == doc_id

    conv = (
        await client.post(
            "/api/v1/conversations",
            headers={"X-Organization-Id": org_id},
            json={"title": "Invoice Q&A", "document_ids": [doc_id]},
        )
    ).json()
    stream_res = await client.post(
        f"/api/v1/conversations/{conv['id']}/messages/stream",
        headers={"X-Organization-Id": org_id},
        json={"content": "What are the payment terms for Nebula Hosting?"},
    )
    assert stream_res.status_code == 200
    assert "event: citations" in stream_res.text
    assert "event: done" in stream_res.text

    conv_detail = (
        await client.get(
            f"/api/v1/conversations/{conv['id']}", headers={"X-Organization-Id": org_id}
        )
    ).json()
    assert len(conv_detail["messages"]) == 2
    assert len(conv_detail["messages"][1]["citations"]) >= 1

    # 3. Approve review, sync eval dataset from HITL truth, run 70/30 eval + check AI Ops summary
    rev_id = (await client.get("/api/v1/reviews", headers={"X-Organization-Id": org_id})).json()[0][
        "id"
    ]
    await client.post(
        f"/api/v1/reviews/{rev_id}/decision",
        headers={"X-Organization-Id": org_id},
        json={"decision": "correct", "field_updates": {"total_amount": "220.00"}},
    )

    ds = (
        await client.post(
            "/api/v1/eval/datasets",
            headers={"X-Organization-Id": org_id},
            json={"name": "Q4 Invoice Benchmark", "document_type_slug": "invoice"},
        )
    ).json()
    synced = await client.post(
        f"/api/v1/eval/datasets/{ds['id']}/sync-from-reviews",
        headers={"X-Organization-Id": org_id},
    )
    assert synced.status_code == 200 and synced.json()["added"] == 1

    eval_run = await client.post(
        f"/api/v1/eval/datasets/{ds['id']}/run",
        headers={"X-Organization-Id": org_id},
    )
    assert eval_run.status_code == 200
    assert 0.0 <= eval_run.json()["raw_ece"] <= 1.0

    summary = await client.get("/api/v1/ai-ops/summary", headers={"X-Organization-Id": org_id})
    assert summary.status_code == 200
    assert summary.json()["total_ai_runs"] >= 3
    assert summary.json()["latest_eval_run"] is not None
