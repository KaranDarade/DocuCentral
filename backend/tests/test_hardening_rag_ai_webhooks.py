"""Production hardening regression tests: config, SSE, RAG pool/HNSW/privacy, webhooks, eval."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.workflows.ssrf as webhook_ssrf
from app.ai.providers import (
    AIGenerationResult,
    AIProviderError,
    DeterministicAIProvider,
    GeminiAIProvider,
    OpenAIProvider,
)
from app.core.config import Settings
from app.core.database import set_tenant_context
from app.eval.metrics import apply_temperature
from app.eval.models import EvalDataset, EvalRun
from app.extraction.worker_handler import handle_classify_extract
from app.main import create_app
from app.processing.worker import ClaimedJob, JobWorker, NonRetryableJobError
from app.rag.service import RAGService
from app.rag.worker_handler import handle_index_document
from app.workflows.ssrf import sign_webhook_payload
from tests.conftest import DEFAULT_APP_URL, get_test_settings


def test_config_provider_and_embedding_dim_validation() -> None:
    base_kwargs: dict[str, Any] = {
        "secret_key": "test-secret-key-at-least-thirty-two-chars-long",
        "database_url": DEFAULT_APP_URL,
    }
    # Invalid RAG embedding dimension (schema is fixed at vector(768))
    with pytest.raises(ValidationError, match="RAG_EMBEDDING_DIM must be 768"):
        Settings(**base_kwargs, rag_embedding_dim=1536)

    # Cloud/storage/email backends fail fast at startup if required keys are missing
    with pytest.raises(ValidationError, match="GEMINI_API_KEY"):
        Settings(**base_kwargs, ai_provider="gemini", gemini_api_key="")
    with pytest.raises(ValidationError, match="OPENAI_API_KEY"):
        Settings(**base_kwargs, ai_provider="openai", openai_api_key=None)
    with pytest.raises(ValidationError, match="S3_BUCKET"):
        Settings(**base_kwargs, storage_backend="s3", s3_bucket="")
    with pytest.raises(ValidationError, match="SMTP_HOST"):
        Settings(**base_kwargs, email_provider="smtp", smtp_host="")


async def test_index_document_rejects_embedding_dimension_mismatch(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={"email": "dim@example.com", "full_name": "Dim Check", "password": "Password123!"},
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Dim Org"})).json()["id"]
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("note.txt", b"Quarterly vector dimension check text.", "text/plain")},
    )
    doc_id = uuid.UUID(up.json()["id"])

    async with admin_session_factory() as db:
        await db.execute(
            text(
                "INSERT INTO public.document_pages (id, organization_id, document_id, "
                "version_number, page_number, extracted_text, char_count) "
                "VALUES (:pid, :o, :d, 1, 1, 'Quarterly vector dimension check text.', 38)"
            ),
            {"pid": str(uuid.uuid4()), "o": org_id, "d": str(doc_id)},
        )
        await db.commit()

    class _WrongDimProvider(DeterministicAIProvider):
        async def embed_texts(self, texts: list[str]) -> list[list[float]]:
            return [[0.1] * 512 for _ in texts]

    job = ClaimedJob(
        id=9991,
        organization_id=uuid.UUID(org_id),
        document_id=doc_id,
        document_ver=1,
        job_type="index_document",
        idempotency_key="dim-mismatch-key",
        payload={},
        attempts=1,
        max_attempts=3,
        fencing_token=1,
    )
    with pytest.raises(NonRetryableJobError, match="768"):
        await handle_index_document(
            job, session_factory=worker_session_factory, ai_provider=_WrongDimProvider()
        )


async def test_cloud_sse_streaming_gemini_and_openai_mocks() -> None:
    # Gemini SSE mock
    gemini_sse = (
        b'data: {"candidates":[{"content":{"parts":[{"text":"Hello "}]}}]}\n\n'
        b'data: {"candidates":[{"content":{"parts":[{"text":"Gemini"}]}}],'
        b'"usageMetadata":{"promptTokenCount":14,"candidatesTokenCount":7}}\n\n'
        b"data: [DONE]\n\n"
    )

    async def _gemini_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("alt") == "sse"
        assert "key" not in request.url.params
        assert request.headers.get("x-goog-api-key") == "dummy-gem-key"
        return httpx.Response(
            200, content=gemini_sse, headers={"Content-Type": "text/event-stream"}
        )

    gem = GeminiAIProvider(api_key="dummy-gem-key", chat_model="gemini-2.5-flash")
    gem_usage: dict[str, int] = {}
    async with httpx.AsyncClient(transport=httpx.MockTransport(_gemini_handler)) as mock_client:
        chunks = [
            c
            async for c in gem.stream_with_usage(
                system_prompt="sys", user_prompt="usr", usage_out=gem_usage, client=mock_client
            )
        ]
    assert chunks == ["Hello ", "Gemini"]
    assert gem_usage == {"prompt_tokens": 14, "completion_tokens": 7}

    # OpenAI SSE mock
    openai_sse = (
        b'data: {"choices":[{"delta":{"content":"Token1 "}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"Token2"}}]}\n\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":21,"completion_tokens":9}}\n\n'
        b"data: [DONE]\n\n"
    )

    async def _openai_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["stream"] is True
        assert payload["stream_options"] == {"include_usage": True}
        return httpx.Response(
            200, content=openai_sse, headers={"Content-Type": "text/event-stream"}
        )

    oai = OpenAIProvider(api_key="dummy-oai-key", chat_model="gpt-4o-mini")
    oai_usage: dict[str, int] = {}
    async with httpx.AsyncClient(transport=httpx.MockTransport(_openai_handler)) as mock_client:
        oai_chunks = [
            c
            async for c in oai.stream_with_usage(
                system_prompt="sys", user_prompt="usr", usage_out=oai_usage, client=mock_client
            )
        ]
    assert oai_chunks == ["Token1 ", "Token2"]
    assert oai_usage == {"prompt_tokens": 21, "completion_tokens": 9}

    # Upstream HTTP 500 error propagates cleanly
    async def _err_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"upstream overload")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_err_handler)) as err_client:
        with pytest.raises(AIProviderError, match="500"):
            async for _ in oai.stream_with_usage(
                system_prompt="s", user_prompt="u", client=err_client
            ):
                pass


class _SlowGateStreamingProvider(DeterministicAIProvider):
    def __init__(self, *, entered_count_target: int) -> None:
        super().__init__()
        self.entered = 0
        self.entered_target = entered_count_target
        self.all_entered = asyncio.Event()
        self.release_gate = asyncio.Event()
        self.fail_next = False

    async def stream_with_usage(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        usage_out: dict[str, int] | None = None,
    ) -> AsyncIterator[str]:
        _ = (system_prompt, user_prompt)
        yield "Opening chunk "
        self.entered += 1
        if self.entered >= self.entered_target:
            self.all_entered.set()
        await self.release_gate.wait()
        if self.fail_next:
            raise AIProviderError("Simulated upstream timeout")
        if usage_out is not None:
            usage_out["prompt_tokens"] = 12
            usage_out["completion_tokens"] = 4
        yield "closing chunk."

    async def generate_stream(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
    ) -> AsyncIterator[str]:
        async for delta in self.stream_with_usage(
            system_prompt=system_prompt, user_prompt=user_prompt
        ):
            yield delta


async def test_rag_streaming_releases_db_pool_under_concurrent_slow_streams(
    _clean_db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow_provider = _SlowGateStreamingProvider(entered_count_target=4)
    monkeypatch.setattr("app.rag.router.get_ai_provider", lambda _settings: slow_provider)

    settings = Settings(
        **{
            **get_test_settings().model_dump(),
            "db_pool_size": 2,
            "db_max_overflow": 0,
            "db_pool_timeout": 2,
        }
    )
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
            headers={"X-Requested-With": "XMLHttpRequest"},
        ) as ac,
    ):
        await ac.post(
            "/api/v1/auth/register",
            json={
                "email": "pool@example.com",
                "full_name": "Pool User",
                "password": "Password123!",
            },
        )
        org_id = (await ac.post("/api/v1/organizations", json={"name": "Pool Org"})).json()["id"]
        up = await ac.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_id},
            files={
                "file": ("pool.txt", b"Question 0 1 2 3 pool concurrency clause.", "text/plain")
            },
        )
        assert up.status_code == 201
        doc_id = up.json()["id"]
        async with app.state.db.session_factory() as db:
            await set_tenant_context(db, uuid.UUID(org_id))
            await db.execute(
                text(
                    "INSERT INTO public.document_chunks "
                    "(id, organization_id, document_id, version_number, page_number, "
                    "chunk_index, content, token_count) "
                    "VALUES (:cid, :org_id, :doc_id, 1, 1, 0, "
                    "'Question 0 1 2 3 Failing pool concurrency reference clause.', 10)"
                ),
                {"cid": uuid.uuid4(), "org_id": uuid.UUID(org_id), "doc_id": uuid.UUID(doc_id)},
            )
            await db.commit()
        conv = (
            await ac.post(
                "/api/v1/conversations",
                headers={"X-Organization-Id": org_id},
                json={"title": "Pool Concurrency"},
            )
        ).json()

        async def _run_stream(idx: int) -> str:
            collected: list[str] = []
            async with ac.stream(
                "POST",
                f"/api/v1/conversations/{conv['id']}/messages/stream",
                headers={"X-Organization-Id": org_id},
                json={"content": f"Question {idx}"},
            ) as resp:
                assert resp.status_code == 200
                async for line in resp.aiter_lines():
                    collected.append(line)
            return "\n".join(collected)

        tasks = [asyncio.create_task(_run_stream(i)) for i in range(4)]
        await asyncio.wait_for(slow_provider.all_entered.wait(), timeout=5.0)
        await asyncio.sleep(0.05)

        # All 4 slow LLM streams are paused mid-flight while pool_size=2; checkedout must be 0
        assert app.state.db.engine.pool.checkedout() == 0

        # Unrelated DB queries succeed immediately while 4 streams (> pool_size=2) are open
        ready_res, docs_res = await asyncio.gather(
            ac.get("/health/ready"),
            ac.get("/api/v1/documents", headers={"X-Organization-Id": org_id}),
        )
        assert ready_res.status_code == 200
        assert docs_res.status_code == 200

        slow_provider.release_gate.set()
        outputs = await asyncio.gather(*tasks)
        for out in outputs:
            assert "Opening chunk " in out
            assert "closing chunk." in out
            assert "event: done" in out

        # Verify upstream provider failure records failed AIRun cleanly without corrupting pool
        slow_provider.fail_next = True
        err_stream = await ac.post(
            f"/api/v1/conversations/{conv['id']}/messages/stream",
            headers={"X-Organization-Id": org_id},
            json={"content": "Failing question"},
        )
        assert err_stream.status_code == 200
        assert "event: error" in err_stream.text
        assert app.state.db.engine.pool.checkedout() == 0


async def test_rag_hnsw_filtered_recall_skewed_tenants_and_isolation(
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    org_small = uuid.uuid4()
    org_large = uuid.uuid4()
    user_small = uuid.uuid4()
    user_large = uuid.uuid4()
    doc_small = uuid.uuid4()
    doc_large = uuid.uuid4()

    # Construct unit vectors in 768 dims: query is orthogonal to keyword noise so dense vector wins.
    query_vec = [0.0] * 768
    query_vec[0] = 1.0
    close_distractor = [0.0] * 768
    close_distractor[0] = 0.99
    close_distractor[1] = 0.141067
    target_vec = [0.0] * 768
    target_vec[0] = 0.707107
    target_vec[2] = 0.707107

    class _FixedQueryProvider(DeterministicAIProvider):
        async def embed_texts(self, texts: list[str]) -> list[list[float]]:
            return [query_vec for _ in texts]

    async with admin_session_factory() as db:
        await db.execute(
            text(
                "INSERT INTO public.users (id, email, full_name, password_hash) VALUES "
                "(:us, 'small@example.com', 'Small User', 'h'), "
                "(:ul, 'large@example.com', 'Large User', 'h')"
            ),
            {"us": str(user_small), "ul": str(user_large)},
        )
        await db.execute(
            text(
                "INSERT INTO public.organizations (id, name, slug) VALUES "
                "(:os, 'Small Tenant', 'small-tenant'), "
                "(:ol, 'Large Tenant', 'large-tenant')"
            ),
            {"os": str(org_small), "ol": str(org_large)},
        )
        await db.execute(
            text(
                "INSERT INTO public.documents (id, organization_id, title, original_filename, "
                "mime_type, size_bytes, content_sha256, status, uploaded_by_user_id) VALUES "
                "(:ds, :os, 'Small Spec', 'small.txt', 'text/plain', 100, 's1', 'parsed', :us), "
                "(:dl, :ol, 'Large Archive', 'large.txt', 'text/plain', 100, 'l1', 'parsed', :ul)"
            ),
            {
                "ds": str(doc_small),
                "os": str(org_small),
                "us": str(user_small),
                "dl": str(doc_large),
                "ol": str(org_large),
                "ul": str(user_large),
            },
        )
        from app.rag.service import has_pgvector_extension

        pgvec = await has_pgvector_extension(db)
        distractor_literal = "[" + ",".join(f"{x:.6f}" for x in close_distractor) + "]"
        target_literal = "[" + ",".join(f"{x:.6f}" for x in target_vec) + "]"

        if pgvec:
            insert_chunk_sql = text(
                "INSERT INTO public.document_chunks (id, organization_id, document_id, "
                "version_number, chunk_index, page_number, token_count, content, "
                "embedding, embedding_arr) "
                "VALUES (:cid, :org, :doc, 1, :idx, 1, 5, :txt, "
                "CAST(:vec AS vector), CAST(:arr AS DOUBLE PRECISION[]))"
            )
        else:
            insert_chunk_sql = text(
                "INSERT INTO public.document_chunks (id, organization_id, document_id, "
                "version_number, chunk_index, page_number, token_count, content, embedding_arr) "
                "VALUES (:cid, :org, :doc, 1, :idx, 1, 5, :txt, "
                "CAST(:arr AS DOUBLE PRECISION[]))"
            )

        for idx in range(220):
            await db.execute(
                insert_chunk_sql,
                {
                    "cid": str(uuid.uuid4()),
                    "org": str(org_large),
                    "doc": str(doc_large),
                    "idx": idx,
                    "txt": f"unrelated large archive record {idx}",
                    "vec": distractor_literal,
                    "arr": close_distractor,
                },
            )
        expected_ids: set[uuid.UUID] = set()
        for idx in range(4):
            cid = uuid.uuid4()
            expected_ids.add(cid)
            await db.execute(
                insert_chunk_sql,
                {
                    "cid": str(cid),
                    "org": str(org_small),
                    "doc": str(doc_small),
                    "idx": idx,
                    "txt": f"confidential small record {idx}",
                    "vec": target_literal,
                    "arr": target_vec,
                },
            )
        await db.commit()

        await set_tenant_context(db, org_small)
        hits = await RAGService.hybrid_search(
            db,
            organization_id=org_small,
            query="completely orthogonal semantic prompt",
            ai_provider=_FixedQueryProvider(),
            top_k=4,
        )
        returned_ids = {h.chunk_id for h in hits}
        recall_at_4 = len(returned_ids & expected_ids) / len(expected_ids)
        assert recall_at_4 == 1.0
        assert all(h.document_id == doc_small for h in hits)


async def test_rag_conversation_privacy_doc_scope_and_audit_events(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # User A registers Org A and uploads Doc A1 + Doc A2
    await client.post(
        "/api/v1/auth/register",
        json={"email": "owner_rag@example.com", "full_name": "Owner", "password": "Password123!"},
    )
    org_a = (await client.post("/api/v1/organizations", json={"name": "Privacy Org"})).json()["id"]
    doc_a = (
        await client.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_a},
            files={"file": ("secret_a.txt", b"Alpha sensitive term", "text/plain")},
        )
    ).json()["id"]

    # Upload a soft-deleted doc in Org A to verify deleted-document scope rejection
    doc_a_del = (
        await client.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_a},
            files={"file": ("deleted_a.txt", b"Deleted content", "text/plain")},
        )
    ).json()["id"]
    assert (
        await client.delete(f"/api/v1/documents/{doc_a_del}", headers={"X-Organization-Id": org_a})
    ).status_code == 200

    # Create another admin, reviewer, and viewer in the SAME org via org invites
    from app.auth.email import get_dev_outbox

    invite_tokens: dict[str, str] = {}
    for role in ("admin", "reviewer", "viewer"):
        email = f"{role}_rag@example.com"
        inv = await client.post(
            "/api/v1/organizations/current/invites",
            headers={"X-Organization-Id": org_a},
            json={"email": email, "role": role},
        )
        assert inv.status_code == 201
        mail = next(m for m in reversed(get_dev_outbox()) if m.to == email)
        invite_tokens[role] = mail.action_url.split("token=", 1)[1]

    # Owner creates private conversation with raw prompt text
    conv_res = await client.post(
        "/api/v1/conversations",
        headers={"X-Organization-Id": org_a},
        json={"title": "Private Owner Chat", "document_ids": [doc_a]},
    )
    assert conv_res.status_code == 201
    conv_id = conv_res.json()["id"]

    await client.post(
        "/api/v1/rag/search",
        headers={"X-Organization-Id": org_a},
        json={"query": "SENSITIVE_PROMPT_SECRET", "top_k": 3},
    )
    await client.post(
        f"/api/v1/conversations/{conv_id}/messages/stream",
        headers={"X-Organization-Id": org_a},
        json={"content": "TOP_SECRET_USER_QUESTION"},
    )

    # Foreign org document scope is rejected cleanly with 404
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/register",
        json={"email": "other_org@example.com", "full_name": "Other", "password": "Password123!"},
    )
    org_b = (await client.post("/api/v1/organizations", json={"name": "Foreign Org"})).json()["id"]
    doc_b = (
        await client.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_b},
            files={"file": ("foreign.txt", b"Beta", "text/plain")},
        )
    ).json()["id"]

    # Join second admin, reviewer & viewer to Org A and check strict creator privacy
    for role in ("admin", "reviewer", "viewer"):
        await client.post("/api/v1/auth/logout")
        await client.post(
            "/api/v1/auth/register",
            json={
                "email": f"{role}_rag@example.com",
                "full_name": role,
                "password": "Password123!",
            },
        )
        acc = await client.post(
            "/api/v1/organizations/invites/accept",
            json={"token": invite_tokens[role]},
        )
        assert acc.status_code == 200
        assert (
            await client.get(
                f"/api/v1/conversations/{conv_id}", headers={"X-Organization-Id": org_a}
            )
        ).status_code == 404
        assert (
            await client.post(
                f"/api/v1/conversations/{conv_id}/messages/stream",
                headers={"X-Organization-Id": org_a},
                json={"content": "snooping"},
            )
        ).status_code == 404
        assert (
            await client.delete(
                f"/api/v1/conversations/{conv_id}", headers={"X-Organization-Id": org_a}
            )
        ).status_code == 404
        assert (
            await client.get("/api/v1/conversations", headers={"X-Organization-Id": org_a})
        ).json() == []

    # Back to Owner in Org A: foreign & deleted doc_ids fail 404; valid delete succeeds
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/login",
        json={"email": "owner_rag@example.com", "password": "Password123!"},
    )
    bad_scope = await client.post(
        "/api/v1/conversations",
        headers={"X-Organization-Id": org_a},
        json={"title": "Cross Doc Attempt", "document_ids": [doc_b]},
    )
    assert bad_scope.status_code == 404
    deleted_scope = await client.post(
        "/api/v1/conversations",
        headers={"X-Organization-Id": org_a},
        json={"title": "Deleted Doc Attempt", "document_ids": [doc_a_del]},
    )
    assert deleted_scope.status_code == 404
    assert (
        await client.delete(
            f"/api/v1/conversations/{conv_id}", headers={"X-Organization-Id": org_a}
        )
    ).status_code == 200

    async with admin_session_factory() as db:
        rows = (
            await db.execute(
                text(
                    "SELECT action, metadata::text FROM public.audit_events "
                    "WHERE organization_id = :o AND action LIKE 'rag.%'"
                ),
                {"o": org_a},
            )
        ).all()
        actions = {r[0] for r in rows}
        assert {
            "rag.conversation_created",
            "rag.search",
            "rag.message_submitted",
            "rag.access_denied",
            "rag.conversation_deleted",
        }.issubset(actions)
        for _action, meta_text in rows:
            assert "SENSITIVE_PROMPT_SECRET" not in meta_text
            assert "TOP_SECRET_USER_QUESTION" not in meta_text


async def test_webhook_outbox_async_delivery_retry_idempotency_and_ssrf(
    _clean_db: None,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    cfg = Settings(
        **{
            **get_test_settings().model_dump(),
            "webhook_allow_private_ips": True,
        }
    )
    app = create_app(cfg)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
            headers={"X-Requested-With": "XMLHttpRequest"},
        ) as client,
    ):
        await client.post(
            "/api/v1/auth/register",
            json={
                "email": "wh@example.com",
                "full_name": "Webhook User",
                "password": "Password123!",
            },
        )
        org_id = (await client.post("/api/v1/organizations", json={"name": "Webhook Org"})).json()[
            "id"
        ]

        rule_res = await client.post(
            "/api/v1/workflows",
            headers={"X-Organization-Id": org_id},
            json={
                "name": "External Signed Hook",
                "trigger_event": "validation.failed",
                "condition_json": {},
                "actions_json": [{"type": "webhook", "url": "http://127.0.0.1:9999/events"}],
            },
        )
        assert rule_res.status_code == 201

        from app.workflows.service import WorkflowService

        async with admin_session_factory() as db:
            await set_tenant_context(db, uuid.UUID(org_id))
            exes = await WorkflowService.dispatch_event(
                db,
                organization_id=uuid.UUID(org_id),
                trigger_event="validation.failed",
                document=None,
                event_data={"document_type_slug": "invoice", "reason": "math"},
                settings=cfg,
                http_client=None,
            )
            await db.commit()
            assert len(exes) == 1
            assert exes[0].status == "queued"

        calls = {"count": 0}
        seen_sigs: list[str] = []

        async def _flaky_receiver(request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            seen_sigs.append(request.headers["X-DocuCentral-Signature"])
            assert seen_sigs[-1] == sign_webhook_payload(cfg.secret_key, request.content)
            if calls["count"] == 1:
                return httpx.Response(500, content=b"transient outage")
            return httpx.Response(200, content=b"ok")

        async with httpx.AsyncClient(transport=httpx.MockTransport(_flaky_receiver)) as mock_http:
            worker = JobWorker(
                worker_session_factory,
                worker_id="wh-worker",
                handlers={
                    "deliver_webhook": lambda j: WorkflowService.execute_webhook_delivery_job(
                        j,
                        session_factory=worker_session_factory,
                        settings=cfg,
                        http_client=mock_http,
                    )
                },
            )
            # Attempt 1 receives 500 -> worker reschedules job with backoff
            await worker.run_once(include_maintenance=False)
            assert calls["count"] == 1

            # Fast-forward run_at for immediate attempt 2
            async with admin_session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE public.processing_jobs SET run_at = now() - interval '1 second' "
                        "WHERE job_type = 'deliver_webhook'"
                    )
                )
                await db.commit()

            await worker.run_once(include_maintenance=False)
            assert calls["count"] == 2

            # Duplicate execution guard: re-running same claimed payload does not resend HTTP POST
            async with admin_session_factory() as db:
                row = (
                    await db.execute(
                        text(
                            "SELECT id, organization_id, document_id, document_ver, job_type, "
                            "idempotency_key, payload, attempts, max_attempts, fencing_token "
                            "FROM public.processing_jobs WHERE job_type = 'deliver_webhook' LIMIT 1"
                        )
                    )
                ).one()
            dup_job = ClaimedJob(
                id=row[0],
                organization_id=row[1],
                document_id=row[2],
                document_ver=row[3],
                job_type=row[4],
                idempotency_key=row[5],
                payload=row[6],
                attempts=row[7],
                max_attempts=row[8],
                fencing_token=row[9],
            )
            await WorkflowService.execute_webhook_delivery_job(
                dup_job,
                session_factory=worker_session_factory,
                settings=cfg,
                http_client=mock_http,
            )
            assert calls["count"] == 2

        deliveries = (
            await client.get("/api/v1/workflows/webhooks", headers={"X-Organization-Id": org_id})
        ).json()
        assert [d["response_status"] for d in deliveries] == [200, 500]
        executions = (
            await client.get("/api/v1/workflows/executions", headers={"X-Organization-Id": org_id})
        ).json()
        assert executions[0]["status"] == "completed"

        # SSRF private target fails non-retryably without contacting network
        strict_cfg = Settings(
            **{**get_test_settings().model_dump(), "webhook_allow_private_ips": False}
        )
        ssrf_job = ClaimedJob(
            id=9998,
            organization_id=uuid.UUID(org_id),
            document_id=uuid.uuid4(),
            document_ver=1,
            job_type="deliver_webhook",
            idempotency_key="ssrf-test-key",
            payload={
                "execution_id": str(uuid.uuid4()),
                "trigger_event": "validation.failed",
                "target_url": "http://127.0.0.1:9000/private",
                "payload": {"event": "validation.failed"},
            },
            attempts=1,
            max_attempts=3,
            fencing_token=1,
        )
        with pytest.raises(NonRetryableJobError, match="https://"):
            await WorkflowService.execute_webhook_delivery_job(
                ssrf_job, session_factory=worker_session_factory, settings=strict_cfg
            )


async def test_calibrated_confidence_applied_only_with_fitted_eval_model(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={"email": "cal@example.com", "full_name": "Cal User", "password": "Password123!"},
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Cal Org"})).json()["id"]
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("cal_inv.txt", b"Vendor: Cal Co\nTotal: $100.00", "text/plain")},
    )
    doc_id = uuid.UUID(up.json()["id"])

    async with admin_session_factory() as db:
        await db.execute(
            text(
                "INSERT INTO public.document_pages (id, organization_id, document_id, "
                "version_number, page_number, extracted_text, char_count) "
                "VALUES (:pid, :o, :d, 1, 1, 'Vendor: Cal Co\nTotal: $100.00', 30)"
            ),
            {"pid": str(uuid.uuid4()), "o": org_id, "d": str(doc_id)},
        )
        await db.commit()

    class _FixedExtractProvider(DeterministicAIProvider):
        async def generate_json(
            self,
            *,
            system_prompt: str,
            user_prompt: str,
            json_schema: dict[str, Any] | None = None,
        ) -> AIGenerationResult:
            _ = (user_prompt, json_schema)
            if "Classify" in system_prompt:
                data = {"document_type_slug": "invoice", "confidence": 0.92}
            else:
                data = {
                    "fields": [
                        {
                            "field_key": "total_amount",
                            "value": "100.00",
                            "confidence": 0.9,
                            "source_quote": "Total: $100.00",
                        }
                    ]
                }
            return AIGenerationResult(
                data=data,
                raw_text=json.dumps(data),
                provider="deterministic",
                model="fixed-test",
                prompt_tokens=10,
                completion_tokens=10,
                latency_ms=5,
            )

    job = ClaimedJob(
        id=9995,
        organization_id=uuid.UUID(org_id),
        document_id=doc_id,
        document_ver=1,
        job_type="classify_extract",
        idempotency_key="cal-test-1",
        payload={},
        attempts=1,
        max_attempts=3,
        fencing_token=1,
    )
    cfg = get_test_settings()
    provider = _FixedExtractProvider()

    # Before any EvalRun exists: calibrated_confidence must stay None (uncalibrated)
    await handle_classify_extract(
        job, session_factory=worker_session_factory, ai_provider=provider, settings=cfg
    )
    ext_before = (
        await client.get(
            f"/api/v1/documents/{doc_id}/extraction", headers={"X-Organization-Id": org_id}
        )
    ).json()
    total_before = next(f for f in ext_before["fields"] if f["field_key"] == "total_amount")
    assert total_before["raw_confidence"] == pytest.approx(0.9)
    assert total_before["calibrated_confidence"] is None

    # Record a fitted EvalRun with T=1.8 -> subsequent extraction computes calibrated_confidence
    async with admin_session_factory() as db:
        ds = EvalDataset(organization_id=uuid.UUID(org_id), name="Cal Dataset")
        db.add(ds)
        await db.flush()
        db.add(
            EvalRun(
                organization_id=uuid.UUID(org_id),
                dataset_id=ds.id,
                provider="deterministic",
                model_name="fixed-test",
                calibration_count=10,
                holdout_count=4,
                calibration_params={"temperature": 1.8},
            )
        )
        await db.commit()

    await handle_classify_extract(
        job, session_factory=worker_session_factory, ai_provider=provider, settings=cfg
    )
    ext_after = (
        await client.get(
            f"/api/v1/documents/{doc_id}/extraction", headers={"X-Organization-Id": org_id}
        )
    ).json()
    total_after = next(f for f in ext_after["fields"] if f["field_key"] == "total_amount")
    assert total_after["calibrated_confidence"] == pytest.approx(
        round(apply_temperature(0.9, 1.8), 4)
    )


def test_parse_confidence_coerces_qualitative_and_percentage_labels() -> None:
    from app.extraction.worker_handler import _parse_confidence

    assert _parse_confidence("high") == pytest.approx(0.9)
    assert _parse_confidence("Medium ") == pytest.approx(0.65)
    assert _parse_confidence("low") == pytest.approx(0.35)
    assert _parse_confidence("92%") == pytest.approx(0.92)
    assert _parse_confidence(85) == pytest.approx(0.85)
    assert _parse_confidence(1.5) == pytest.approx(0.015)
    assert _parse_confidence("unparseable", default=0.55) == pytest.approx(0.55)
    assert _parse_confidence(True, default=0.5) == pytest.approx(0.5)


async def test_embedding_provider_separation_and_space_isolation(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from app.ai.providers import CompositeAIProvider, get_ai_provider

    # 1. Settings decouples chat AI_PROVIDER from EMBEDDING_PROVIDER cleanly
    sep_settings = Settings(
        secret_key="test-secret-key-at-least-thirty-two-chars-long",
        database_url=DEFAULT_APP_URL,
        ai_provider="gemini",
        gemini_api_key="dummy-gem",
        embedding_provider="ollama",
        ollama_base_url="http://localhost:11434",
        ollama_embed_model="nomic-embed-text:latest",
    )
    composite = get_ai_provider(sep_settings)
    assert isinstance(composite, CompositeAIProvider)
    assert composite.provider_name == "gemini"
    assert composite.embed_provider_name == "ollama"
    assert composite.embed_model_name == "nomic-embed-text:latest"

    with pytest.raises(ValidationError, match="EMBEDDING_PROVIDER=openai"):
        Settings(
            secret_key="test-secret-key-at-least-thirty-two-chars-long",
            database_url=DEFAULT_APP_URL,
            ai_provider="deterministic",
            embedding_provider="openai",
            openai_api_key="",
        )

    # 2. GeminiAIProvider.embed_texts targets configurable model & x-goog-api-key header
    async def _gem_embed_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/models/gemini-embedding-001:embedContent")
        assert "key" not in request.url.params
        assert request.headers.get("x-goog-api-key") == "dummy-gem"
        body = json.loads(request.content.decode("utf-8"))
        assert body["outputDimensionality"] == 768
        return httpx.Response(200, json={"embedding": {"values": [0.1] * 768}})

    gem = GeminiAIProvider(
        api_key="dummy-gem", chat_model="gemini-2.5-flash", embed_model="gemini-embedding-001"
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_gem_embed_handler)) as mock_http:
        vecs = await gem.embed_texts(["sample chunk"], client=mock_http)
    assert len(vecs) == 1 and len(vecs[0]) == 768

    # 3. Chunks indexed under Nomic are never dense-scored by Gemini query vectors
    await client.post(
        "/api/v1/auth/register",
        json={"email": "embsep@example.com", "full_name": "Emb Sep", "password": "Password123!"},
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Emb Org"})).json()["id"]
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("nomic.txt", b"UniqueTermAlpha net thirty payment.", "text/plain")},
    )
    doc_id = uuid.UUID(up.json()["id"])

    async with admin_session_factory() as db:
        await db.execute(
            text(
                "INSERT INTO public.document_pages (id, organization_id, document_id, "
                "version_number, page_number, extracted_text, char_count) "
                "VALUES (:pid, :o, :d, 1, 1, 'UniqueTermAlpha net thirty payment.', 35)"
            ),
            {"pid": str(uuid.uuid4()), "o": org_id, "d": str(doc_id)},
        )
        await db.commit()

    fixed_vec = [0.0] * 768
    fixed_vec[0] = 1.0

    class _NomicIndexedStub(DeterministicAIProvider):
        embed_provider_name = "ollama"

        def __init__(self) -> None:
            super().__init__(embed_model="nomic-embed-text:latest")

        async def embed_texts(self, texts: list[str]) -> list[list[float]]:
            return [fixed_vec for _ in texts]

    job = ClaimedJob(
        id=9992,
        organization_id=uuid.UUID(org_id),
        document_id=doc_id,
        document_ver=1,
        job_type="index_document",
        idempotency_key="emb-sep-key",
        payload={},
        attempts=1,
        max_attempts=3,
        fencing_token=1,
    )
    await handle_index_document(
        job, session_factory=worker_session_factory, ai_provider=_NomicIndexedStub()
    )

    class _GeminiQueryStub(DeterministicAIProvider):
        embed_provider_name = "gemini"

        def __init__(self) -> None:
            super().__init__(embed_model="gemini-embedding-001")

        async def embed_texts(self, texts: list[str]) -> list[list[float]]:
            return [fixed_vec for _ in texts]

    async with admin_session_factory() as db:
        await set_tenant_context(db, uuid.UUID(org_id))
        inv = await RAGService.inspect_embedding_inventory(db, organization_id=uuid.UUID(org_id))
        assert inv == [
            {
                "embedding_provider": "ollama",
                "embedding_model": "nomic-embed-text:latest",
                "chunk_count": 1,
            }
        ]
        # Query without matching FTS keywords + mismatched dense embedding space -> 0 hits!
        mismatched_hits = await RAGService.hybrid_search(
            db,
            organization_id=uuid.UUID(org_id),
            query="totally unrelated lexical phrase",
            ai_provider=_GeminiQueryStub(),
            top_k=5,
        )
        assert mismatched_hits == []

        # Query under matching ollama/nomic-embed-text:latest space retrieves the dense chunk
        matched_hits = await RAGService.hybrid_search(
            db,
            organization_id=uuid.UUID(org_id),
            query="totally unrelated lexical phrase",
            ai_provider=_NomicIndexedStub(),
            top_k=5,
        )
        assert len(matched_hits) == 1
        assert matched_hits[0].document_id == doc_id


async def test_messy_llm_extraction_glitches_route_to_review_without_mutation(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "glitch@example.com",
            "full_name": "Glitch User",
            "password": "Password123!",
        },
    )
    org_id = (await client.post("/api/v1/organizations", json={"name": "Glitch Org"})).json()["id"]
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": ("messy_inv.txt", b"Vendor: Ambiguous Co\nTotal: $250.00", "text/plain")},
    )
    doc_id = uuid.UUID(up.json()["id"])

    async with admin_session_factory() as db:
        await db.execute(
            text(
                "INSERT INTO public.document_pages (id, organization_id, document_id, "
                "version_number, page_number, extracted_text, char_count) "
                "VALUES (:pid, :o, :d, 1, 1, "
                "'Vendor: Ambiguous Co\nSubtotal: 200\nTotal: $250.00', 48)"
            ),
            {"pid": str(uuid.uuid4()), "o": org_id, "d": str(doc_id)},
        )
        await db.commit()

    class _MessyQwenLikeProvider(DeterministicAIProvider):
        async def generate_json(
            self,
            *,
            system_prompt: str,
            user_prompt: str,
            json_schema: dict[str, Any] | None = None,
        ) -> AIGenerationResult:
            _ = (user_prompt, json_schema)
            if "Classify" in system_prompt:
                data: dict[str, Any] = {"document_type_slug": "invoice", "confidence": "high"}
            else:
                data = {
                    "fields": [
                        {
                            "field_key": "vendor_name",
                            "value": "Ambiguous Co",
                            "confidence": "high",
                            "source_quote": "Vendor: Ambiguous Co",
                        },
                        {
                            "field_key": "invoice_number",
                            "value": "INV-2:2026-8841",
                            "confidence": "92%",
                            "source_quote": "INV-2:2026-8841",
                        },
                        {
                            "field_key": "invoice_date",
                            "value": "2026-1:18",
                            "confidence": "low",
                            "source_quote": "2026-1:18",
                        },
                        {"field_key": "subtotal", "value": "200.00", "confidence": 0.9},
                        {"field_key": "tax_amount", "value": "20.00", "confidence": 0.9},
                        {"field_key": "total_amount", "value": "250.00", "confidence": "high"},
                    ]
                }
            return AIGenerationResult(
                data=data,
                raw_text=json.dumps(data),
                provider="ollama",
                model="qwen3:4b",
                prompt_tokens=20,
                completion_tokens=20,
                latency_ms=10,
            )

    job = ClaimedJob(
        id=9996,
        organization_id=uuid.UUID(org_id),
        document_id=doc_id,
        document_ver=1,
        job_type="classify_extract",
        idempotency_key="glitch-test-1",
        payload={},
        attempts=1,
        max_attempts=3,
        fencing_token=1,
    )
    await handle_classify_extract(
        job,
        session_factory=worker_session_factory,
        ai_provider=_MessyQwenLikeProvider(),
        settings=get_test_settings(),
    )

    ext = (
        await client.get(
            f"/api/v1/documents/{doc_id}/extraction", headers={"X-Organization-Id": org_id}
        )
    ).json()
    assert ext["status"] == "needs_review"
    by_key = {f["field_key"]: f for f in ext["fields"]}
    # Raw uncertain formatting is preserved untouched rather than silently rewritten
    assert by_key["invoice_date"]["raw_value"] == "2026-1:18"
    assert by_key["invoice_date"]["raw_confidence"] == pytest.approx(0.35)
    assert by_key["invoice_number"]["raw_value"] == "INV-2:2026-8841"
    assert by_key["invoice_number"]["raw_confidence"] == pytest.approx(0.92)
    assert by_key["vendor_name"]["raw_confidence"] == pytest.approx(0.9)

    val_by_key = {v["rule_key"]: v for v in ext["validations"]}
    assert val_by_key["iso_invoice_date"]["passed"] is False
    assert val_by_key["invoice_math_balance"]["passed"] is False

    reviews = (await client.get("/api/v1/reviews", headers={"X-Organization-Id": org_id})).json()
    assert len(reviews) == 1
    assert "Arithmetic mismatch" in reviews[0]["reason"]


async def test_webhook_ssrf_strict_url_ip_ranges_and_ipv6_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject CGNAT, NAT64, IPv4-mapped IPv6, credentials, fragments, and trailing-dot hosts."""
    from app.core.exceptions import BadRequestError

    for bad_url in (
        "https://user:pass@93.184.216.34/hook",
        "https://user@93.184.216.34/hook",
        "https://93.184.216.34/hook#frag",
        "https://93.184.216.34/#",
        "https://localhost./hook",
        "https://metadata.google.internal./latest/meta-data/",
        "https://db.internal./hook",
        "https://printer.local./hook",
        "https://100.64.0.1/hook",
        "https://100.127.255.254/hook",
        "https://[::ffff:127.0.0.1]/hook",
        "https://[::ffff:169.254.169.254]/latest",
        "https://[::ffff:100.64.0.1]/hook",
        "https://[64:ff9b::127.0.0.1]/hook",
        "https://[64:ff9b::93.184.216.34]/hook",
        "https://[64:ff9b:1::10.0.0.1]/hook",
        "https://[2002:7f00:1::1]/hook",
        "https://[fc00::1]/hook",
        "https://[fe80::1]/hook",
        "https://[ff02::1]/hook",
        "https://[::]/hook",
        "http://93.184.216.34/hook",
        "https://93.184.216.34:99999/hook",
    ):
        with pytest.raises(BadRequestError):
            await webhook_ssrf.validate_webhook_url_async(bad_url, allow_private_ips=False)

    # Valid public IPv4 & IPv6 literals and trailing-dot public DNS pass with proper Host/SNI
    with monkeypatch.context() as m:
        for blocked_resolved in (
            ("100.64.0.5",),
            ("64:ff9b::127.0.0.1",),
            ("::ffff:10.0.0.1",),
            ("93.184.216.34", "100.64.0.1"),
        ):

            async def _fake_resolve(
                _host: str,
                _port: int,
                *,
                ips: tuple[str, ...] = blocked_resolved,
                **_kw: Any,
            ) -> tuple[str, ...]:
                return ips

            m.setattr(webhook_ssrf, "_resolve_tcp_ips_async", _fake_resolve)
            with pytest.raises(BadRequestError):
                await webhook_ssrf.validate_webhook_url_async(
                    "https://hooks.example.com/ingest", allow_private_ips=False
                )

    v4 = await webhook_ssrf.validate_webhook_url_async(
        "https://93.184.216.34:8443/events?v=1", allow_private_ips=False
    )
    assert v4.pinned_ip == "93.184.216.34"
    assert v4.pinned_url == "https://93.184.216.34:8443/events?v=1"
    assert v4.host_header == "93.184.216.34:8443"
    assert v4.sni_hostname is None

    v6 = await webhook_ssrf.validate_webhook_url_async(
        "https://[2606:2800:220:1:248:1893:25c8:1946]/events", allow_private_ips=False
    )
    assert v6.pinned_ip == "2606:2800:220:1:248:1893:25c8:1946"
    assert v6.pinned_url == "https://[2606:2800:220:1:248:1893:25c8:1946]/events"
    assert v6.host_header == "[2606:2800:220:1:248:1893:25c8:1946]"
    assert v6.sni_hostname is None

    async def _fake_public_dns(_host: str, _port: int, **_kw: Any) -> tuple[str, ...]:
        return ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946")

    monkeypatch.setattr(webhook_ssrf, "_resolve_tcp_ips_async", _fake_public_dns)
    dns_target = await webhook_ssrf.validate_webhook_url_async(
        "https://hooks.example.com./v1/hook?a=1", allow_private_ips=False
    )
    assert dns_target.pinned_ip == "93.184.216.34"
    assert dns_target.pinned_url == "https://93.184.216.34/v1/hook?a=1"
    assert dns_target.host_header == "hooks.example.com"
    assert dns_target.sni_hostname == "hooks.example.com"


async def test_webhook_pinned_transport_prevents_rebinding_redirects_proxies_and_large_bodies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real TCP server tests for IP pinning, no redirects, trust_env=False, and streaming."""
    import socket

    from app.audit.assistant import PinnedIPTransport
    from app.workflows.service import WorkflowService

    received_requests: list[tuple[str, dict[str, str], bytes]] = []
    trap_hits = 0

    async def _handle_webhook(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            lines = raw_head.decode("latin-1").split("\r\n")
            req_line = lines[0]
            hdrs: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()
            clen = int(hdrs.get("content-length", "0"))
            body = await reader.readexactly(clen) if clen > 0 else b""
            received_requests.append((req_line, hdrs, body))

            if req_line.startswith("POST /redirect"):
                writer.write(
                    b"HTTP/1.1 302 Found\r\n"
                    b"Location: http://127.0.0.1:1/internal\r\n"
                    b"Content-Length: 0\r\n"
                    b"Connection: close\r\n\r\n"
                )
            elif req_line.startswith("POST /huge"):
                # Send headers claiming a massive 10 MiB body; client must inspect status & close
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 10485760\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                chunk = b"X" * 65536
                for _ in range(160):
                    writer.write(chunk)
                    await writer.drain()
            else:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def _handle_trap(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal trap_hits
        trap_hits += 1
        writer.close()

    srv = await asyncio.start_server(_handle_webhook, "127.0.0.1", 0)
    trap_srv = await asyncio.start_server(_handle_trap, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    trap_port = trap_srv.sockets[0].getsockname()[1]

    try:
        # 1. Proxy env vars must be ignored (trust_env=False)
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{trap_port}")
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{trap_port}")
        monkeypatch.setenv("ALL_PROXY", f"http://127.0.0.1:{trap_port}")

        # 2. DNS returns pinned IP once; later getaddrinfo attempts (rebinding) fail loudly
        async def _fake_resolve_local(_host: str, _port: int, **_kw: Any) -> tuple[str, ...]:
            return ("127.0.0.1",)

        monkeypatch.setattr(webhook_ssrf, "_resolve_tcp_ips_async", _fake_resolve_local)
        monkeypatch.setattr(webhook_ssrf, "_is_blocked_webhook_ip", lambda _ip: False)
        strict_https_target = await webhook_ssrf.validate_webhook_url_async(
            f"https://rebind.example.com:{port}/events?src=test",
            allow_private_ips=False,
        )
        assert strict_https_target.pinned_url == f"https://127.0.0.1:{port}/events?src=test"
        assert strict_https_target.host_header == f"rebind.example.com:{port}"
        assert strict_https_target.sni_hostname == "rebind.example.com"

        target = await webhook_ssrf.validate_webhook_url_async(
            f"http://rebind.example.com:{port}/events?src=test",
            allow_private_ips=True,
        )
        # Re-bind target to resolved 127.0.0.1 while keeping original Host header
        target = webhook_ssrf.ValidatedWebhookTarget(
            original_url=target.original_url,
            pinned_url=f"http://127.0.0.1:{port}/events?src=test",
            host_header=target.host_header,
            sni_hostname=target.sni_hostname,
            resolved_ips=("127.0.0.1",),
            pinned_ip="127.0.0.1",
        )

        def _forbid_dns(*_a: Any, **_kw: Any) -> Any:
            raise AssertionError("httpx must not perform a second DNS lookup for pinned target")

        monkeypatch.setattr(socket, "getaddrinfo", _forbid_dns)

        # Verify PinnedIPTransport is actually reused and injects SNI on HTTPS requests
        transport_probe_seen: dict[str, Any] = {}

        async def _probe_inner(req: httpx.Request) -> httpx.Response:
            transport_probe_seen["host"] = req.headers.get("host")
            transport_probe_seen["sni"] = req.extensions.get("sni_hostname")
            transport_probe_seen["url"] = str(req.url)
            return httpx.Response(200)

        https_target = webhook_ssrf.ValidatedWebhookTarget(
            original_url="https://rebind.example.com/hook",
            pinned_url="https://93.184.216.34/hook",
            host_header="rebind.example.com",
            sni_hostname="rebind.example.com",
            resolved_ips=("93.184.216.34",),
            pinned_ip="93.184.216.34",
        )
        async with webhook_ssrf.build_pinned_webhook_async_client(
            https_target,
            inner_transport=httpx.MockTransport(_probe_inner),
        ) as probe_client:
            assert isinstance(probe_client._transport, PinnedIPTransport)
            assert probe_client.trust_env is False
            assert probe_client.follow_redirects is False
            await probe_client.post(https_target.pinned_url, content=b"{}")
        assert transport_probe_seen == {
            "host": "rebind.example.com",
            "sni": "rebind.example.com",
            "url": "https://93.184.216.34/hook",
        }

        status_code, ok, err, outcome = await WorkflowService._post_signed_webhook(
            validated_target=target,
            payload={"hello": "world"},
            secret_key="test-secret-key-at-least-thirty-two-chars-long",
            delivery_key="deliv-pin-1",
        )
        assert (status_code, ok, err, outcome) == (200, True, None, "succeeded")
        assert trap_hits == 0
        assert received_requests[-1][0] == "POST /events?src=test HTTP/1.1"
        assert received_requests[-1][1]["host"] == f"rebind.example.com:{port}"

        # 3. Redirects (302 -> internal target) are NOT followed
        redir_target = webhook_ssrf.ValidatedWebhookTarget(
            original_url=f"http://rebind.example.com:{port}/redirect",
            pinned_url=f"http://127.0.0.1:{port}/redirect",
            host_header=f"rebind.example.com:{port}",
            sni_hostname="rebind.example.com",
            resolved_ips=("127.0.0.1",),
            pinned_ip="127.0.0.1",
        )
        r_status, r_ok, r_err, r_outcome = await WorkflowService._post_signed_webhook(
            validated_target=redir_target,
            payload={"hello": "redirect"},
            secret_key="test-secret-key-at-least-thirty-two-chars-long",
            delivery_key="deliv-redir-1",
        )
        assert (r_status, r_ok, r_err, r_outcome) == (302, False, "HTTP 302", "http_error")

        # 4. Huge 10 MiB response body is not buffered; connection closes cleanly after status check
        huge_target = webhook_ssrf.ValidatedWebhookTarget(
            original_url=f"http://rebind.example.com:{port}/huge",
            pinned_url=f"http://127.0.0.1:{port}/huge",
            host_header=f"rebind.example.com:{port}",
            sni_hostname="rebind.example.com",
            resolved_ips=("127.0.0.1",),
            pinned_ip="127.0.0.1",
        )
        h_status, h_ok, _h_err, h_outcome = await WorkflowService._post_signed_webhook(
            validated_target=huge_target,
            payload={"hello": "huge"},
            secret_key="test-secret-key-at-least-thirty-two-chars-long",
            delivery_key="deliv-huge-1",
        )
        assert (h_status, h_ok, h_outcome) == (200, True, "succeeded")
    finally:
        srv.close()
        trap_srv.close()
        await srv.wait_closed()
        await trap_srv.wait_closed()


async def test_webhook_async_dns_timeout_concurrency_and_nonblocking_event_loop(
    _clean_db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slow DNS does not block FastAPI's event loop and enforces timeout + concurrency limits."""
    import threading
    import time

    import app.audit.assistant as assistant_mod
    from app.core.exceptions import BadRequestError

    release_dns = threading.Event()
    dns_entered = threading.Event()
    dns_exited = threading.Event()
    try:

        def _slow_dns(_host: str, _port: int) -> tuple[str, ...]:
            dns_entered.set()
            release_dns.wait(timeout=2.0)
            dns_exited.set()
            return ("93.184.216.34",)

        monkeypatch.setattr(assistant_mod, "_resolve_tcp_ips", _slow_dns)

        cfg = Settings(
            **{
                **get_test_settings().model_dump(),
                "webhook_dns_timeout_seconds": 0.2,
                "webhook_dns_max_concurrency": 1,
            }
        )
        app = create_app(cfg)
        async with (
            app.router.lifespan_context(app),
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://testserver",
                headers={"X-Requested-With": "XMLHttpRequest"},
            ) as client,
        ):
            await client.post(
                "/api/v1/auth/register",
                json={
                    "email": "wh-dns@example.com",
                    "full_name": "WH DNS",
                    "password": "Password123!",
                },
            )
            org_id = (
                await client.post("/api/v1/organizations", json={"name": "WH DNS Org"})
            ).json()["id"]

            create_task = asyncio.create_task(
                client.post(
                    "/api/v1/workflows",
                    headers={"X-Organization-Id": org_id},
                    json={
                        "name": "Slow DNS Hook",
                        "trigger_event": "validation.failed",
                        "condition_json": {},
                        "actions_json": [
                            {"type": "webhook", "url": "https://slow-dns.example.com/hook"}
                        ],
                    },
                )
            )
            # Wait until slow DNS thread starts, then confirm /health stays non-blocked (<0.15s)
            for _ in range(40):
                if dns_entered.is_set():
                    break
                await asyncio.sleep(0.01)
            assert dns_entered.is_set()

            t0 = time.monotonic()
            health_res = await client.get("/health")
            health_elapsed = time.monotonic() - t0
            assert health_res.status_code == 200
            assert health_elapsed < 0.15

            slow_res = await create_task
            assert slow_res.status_code == 400
            assert "timed out" in slow_res.json()["error"]["message"].lower()

        # Wait for the timed-out DNS thread to release its slot before saturation check
        release_dns.set()
        for _ in range(40):
            if dns_exited.is_set():
                break
            await asyncio.sleep(0.01)
        assert dns_exited.is_set()
        await asyncio.sleep(0.02)

        # Verify bounded concurrency fails closed on slot saturation
        release_dns.clear()
        dns_entered.clear()
        dns_exited.clear()
        first = asyncio.create_task(
            webhook_ssrf.validate_webhook_url_async(
                "https://slow-a.example.com/hook",
                allow_private_ips=False,
                dns_timeout_seconds=1.0,
                dns_max_concurrency=1,
            )
        )
        for _ in range(40):
            if dns_entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert dns_entered.is_set()
        with pytest.raises(BadRequestError, match="capacity exceeded"):
            await webhook_ssrf.validate_webhook_url_async(
                "https://slow-b.example.com/hook",
                allow_private_ips=False,
                dns_timeout_seconds=1.0,
                dns_max_concurrency=1,
            )
        release_dns.set()
        await first
    finally:
        release_dns.set()


async def test_webhook_disabled_by_default_and_db_txn_isolation(
    _clean_db: None,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OUTBOUND_WEBHOOKS_ENABLED defaults false and blocks webhooks while keeping notify/tag."""
    import app.audit.assistant as assistant_mod
    from app.workflows.models import WorkflowRule
    from app.workflows.service import WorkflowService

    default_cfg = Settings(
        secret_key="test-secret-key-at-least-thirty-two-chars-long",
        database_url=DEFAULT_APP_URL,
    )
    assert default_cfg.outbound_webhooks_enabled is False

    disabled_cfg = Settings(
        **{**get_test_settings().model_dump(), "outbound_webhooks_enabled": False}
    )

    dns_calls = 0

    def _forbid_dns(*_a: Any, **_kw: Any) -> Any:
        nonlocal dns_calls
        dns_calls += 1
        raise AssertionError("DNS must not be invoked")

    monkeypatch.setattr(assistant_mod, "_resolve_tcp_ips", _forbid_dns)

    app = create_app(disabled_cfg)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
            headers={"X-Requested-With": "XMLHttpRequest"},
        ) as client,
    ):
        await client.post(
            "/api/v1/auth/register",
            json={
                "email": "wh-disabled@example.com",
                "full_name": "WH Disabled",
                "password": "Password123!",
            },
        )
        org_id = (
            await client.post("/api/v1/organizations", json={"name": "WH Disabled Org"})
        ).json()["id"]

        # 1. Creating a webhook rule fails cleanly without invoking DNS
        bad_create = await client.post(
            "/api/v1/workflows",
            headers={"X-Organization-Id": org_id},
            json={
                "name": "Blocked Hook",
                "trigger_event": "validation.failed",
                "condition_json": {},
                "actions_json": [{"type": "webhook", "url": "https://hooks.example.com/hook"}],
            },
        )
        assert bad_create.status_code == 400
        assert "disabled" in bad_create.json()["error"]["message"].lower()
        assert dns_calls == 0

        # 2. Updating a notify rule to add a webhook or re-enabling a webhook rule fails cleanly
        ok_rule = await client.post(
            "/api/v1/workflows",
            headers={"X-Organization-Id": org_id},
            json={
                "name": "Notify & Tag Rule",
                "trigger_event": "document.uploaded",
                "condition_json": {},
                "actions_json": [
                    {"type": "notify", "title": "Notify Still Works"},
                    {"type": "add_tag", "tag": "triage"},
                ],
            },
        )
        assert ok_rule.status_code == 201
        ok_rule_id = ok_rule.json()["id"]

        bad_patch = await client.patch(
            f"/api/v1/workflows/{ok_rule_id}",
            headers={"X-Organization-Id": org_id},
            json={
                "actions_json": [{"type": "webhook", "url": "https://hooks.example.com/hook"}],
            },
        )
        assert bad_patch.status_code == 400
        assert dns_calls == 0

        # Insert pre-existing inactive webhook rule + document to test enable & dispatch
        up = await client.post(
            "/api/v1/documents",
            headers={"X-Organization-Id": org_id},
            files={"file": ("tag_me.txt", b"hello workflow", "text/plain")},
        )
        assert up.status_code == 201
        doc_id = uuid.UUID(up.json()["id"])

        async with admin_session_factory() as db:
            await set_tenant_context(db, uuid.UUID(org_id))
            inactive_wh_rule = WorkflowRule(
                organization_id=uuid.UUID(org_id),
                name="Legacy Inactive Hook",
                trigger_event="document.uploaded",
                condition_json={},
                actions_json=[
                    {"type": "notify", "title": "Legacy Notify"},
                    {"type": "add_tag", "tag": "legacy-tag"},
                    {"type": "webhook", "url": "https://hooks.example.com/legacy"},
                ],
                is_active=False,
            )
            db.add(inactive_wh_rule)
            await db.commit()
            inactive_rule_id = inactive_wh_rule.id

        enable_res = await client.patch(
            f"/api/v1/workflows/{inactive_rule_id}",
            headers={"X-Organization-Id": org_id},
            json={"is_active": True},
        )
        assert enable_res.status_code == 400
        assert dns_calls == 0

        # 3. dispatch_event with an active legacy webhook rule skips webhook & keeps notify/add_tag
        async with admin_session_factory() as db:
            await set_tenant_context(db, uuid.UUID(org_id))
            await db.execute(
                text("UPDATE public.workflow_rules SET is_active = true WHERE id = :rid"),
                {"rid": inactive_rule_id},
            )
            from app.documents.models import Document

            doc = (await db.execute(select(Document).where(Document.id == doc_id))).scalar_one()
            exes = await WorkflowService.dispatch_event(
                db,
                organization_id=uuid.UUID(org_id),
                trigger_event="document.uploaded",
                document=doc,
                event_data={"document_type_slug": "invoice"},
                settings=disabled_cfg,
            )
            await db.commit()
            assert any("notify" in ex.actions_taken for ex in exes)
            assert any("add_tag:triage" in ex.actions_taken for ex in exes)
            assert any("webhook:disabled" in ex.actions_taken for ex in exes)
            assert "triage" in doc.tags
            assert "legacy-tag" in doc.tags
            queued_wh = (
                await db.execute(
                    text(
                        "SELECT count(*) FROM public.processing_jobs "
                        "WHERE job_type = 'deliver_webhook'"
                    )
                )
            ).scalar_one()
            assert queued_wh == 0
            assert dns_calls == 0

        # 4. Queued deliver_webhook job fails immediately without retries, DNS, or HTTP
        from app.processing.repository import JobRepository

        async with admin_session_factory() as db:
            await set_tenant_context(db, uuid.UUID(org_id))
            await db.execute(
                text("DELETE FROM public.processing_jobs WHERE document_id = :d"),
                {"d": doc_id},
            )
            _, _, _, wh_job = await JobRepository.enqueue_idempotent(
                db,
                organization_id=uuid.UUID(org_id),
                document_id=doc_id,
                document_ver=1,
                job_type="deliver_webhook",
                content_sha256="disabled-wh-job-sha",
                payload={
                    "execution_id": str(uuid.uuid4()),
                    "workflow_rule_id": str(inactive_rule_id),
                    "document_id": str(doc_id),
                    "trigger_event": "document.uploaded",
                    "target_url": "https://hooks.example.com/queued",
                    "payload": {"event": "document.uploaded"},
                },
            )
            await db.commit()
            assert wh_job is not None
            wh_job_id = wh_job.id

        worker = JobWorker(
            worker_session_factory,
            worker_id="wh-disabled-worker",
            handlers={
                "deliver_webhook": lambda j: WorkflowService.execute_webhook_delivery_job(
                    j, session_factory=worker_session_factory, settings=disabled_cfg
                )
            },
        )
        await worker.run_once(include_maintenance=False)
        assert dns_calls == 0

        async with admin_session_factory() as db:
            await set_tenant_context(db, uuid.UUID(org_id))
            job_row = (
                await db.execute(
                    text(
                        "SELECT status::text, attempts FROM public.processing_jobs WHERE id = :jid"
                    ),
                    {"jid": wh_job_id},
                )
            ).one()
            assert job_row[0] == "dead"
            assert job_row[1] == 1
            lease_cnt = (
                await db.execute(
                    text(
                        "SELECT count(*) FROM public.organization_execution_leases "
                        "WHERE organization_id = :oid"
                    ),
                    {"oid": uuid.UUID(org_id)},
                )
            ).scalar_one()
            assert lease_cnt == 0

        # 5. dispatch_event with webhooks ENABLED still performs ZERO DNS lookups inside DB txn
        enabled_cfg = Settings(
            **{**get_test_settings().model_dump(), "outbound_webhooks_enabled": True}
        )
        async with admin_session_factory() as db:
            await set_tenant_context(db, uuid.UUID(org_id))
            doc = (await db.execute(select(Document).where(Document.id == doc_id))).scalar_one()
            exes_en = await WorkflowService.dispatch_event(
                db,
                organization_id=uuid.UUID(org_id),
                trigger_event="document.uploaded",
                document=doc,
                event_data={"document_type_slug": "invoice"},
                settings=enabled_cfg,
                dedupe_prefix="enabled-no-dns-in-txn",
            )
            await db.commit()
            assert any("webhook:queued" in ex.actions_taken for ex in exes_en)
            assert dns_calls == 0


def test_dns_timeout_and_concurrency_settings_validation() -> None:
    """Reject NaN, infinity, non-positive, >30s timeouts, and out-of-range concurrency limits."""
    base: dict[str, Any] = {
        "secret_key": "test-secret-key-at-least-thirty-two-chars-long",
        "database_url": DEFAULT_APP_URL,
    }
    defaults = Settings(**base)
    assert defaults.webhook_dns_timeout_seconds == 3.0
    assert defaults.webhook_dns_max_concurrency == 8
    assert defaults.audit_assistant_dns_timeout_seconds == 3.0
    assert defaults.audit_assistant_dns_max_concurrency == 8

    for timeout_field, env_name in (
        ("webhook_dns_timeout_seconds", "WEBHOOK_DNS_TIMEOUT_SECONDS"),
        ("audit_assistant_dns_timeout_seconds", "AUDIT_ASSISTANT_DNS_TIMEOUT_SECONDS"),
    ):
        for bad_timeout in (float("nan"), float("inf"), float("-inf"), 0.0, -1.0, 30.1):
            with pytest.raises(ValidationError, match=env_name):
                Settings(**base, **{timeout_field: bad_timeout})
        for ok_timeout in (0.1, 30.0):
            cfg = Settings(**base, **{timeout_field: ok_timeout})
            assert getattr(cfg, timeout_field) == ok_timeout

    for conc_field, env_name in (
        ("webhook_dns_max_concurrency", "WEBHOOK_DNS_MAX_CONCURRENCY"),
        ("audit_assistant_dns_max_concurrency", "AUDIT_ASSISTANT_DNS_MAX_CONCURRENCY"),
    ):
        for bad_conc in (0, -1, 17):
            with pytest.raises(ValidationError, match=env_name):
                Settings(**base, **{conc_field: bad_conc})
        for ok_conc in (1, 16):
            cfg = Settings(**base, **{conc_field: ok_conc})
            assert getattr(cfg, conc_field) == ok_conc


async def test_dns_concurrency_pools_isolated_between_webhooks_and_audit_assistant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Saturating Webhook DNS does not starve Ollama DNS, and vice versa."""
    import threading

    import app.audit.assistant as assistant_mod
    from app.core.exceptions import BadRequestError

    wh_entered = threading.Event()
    wh_release = threading.Event()
    ollama_entered = threading.Event()
    ollama_release = threading.Event()
    seen_threads: dict[str, str] = {}

    def _mock_resolve(host: str, _port: int) -> tuple[str, ...]:
        seen_threads[host] = threading.current_thread().name
        if host.startswith("wh-block"):
            wh_entered.set()
            wh_release.wait(timeout=2.0)
            return ("93.184.216.34",)
        if host.startswith("ollama-block"):
            ollama_entered.set()
            ollama_release.wait(timeout=2.0)
            return ("127.0.0.1",)
        return ("93.184.216.34",) if host.startswith("wh-") else ("127.0.0.1",)

    monkeypatch.setattr(assistant_mod, "_resolve_tcp_ips", _mock_resolve)

    try:
        # 1. Saturate webhook DNS pool (and trigger timeout) -> slot stays held; Ollama still works
        wh_task = asyncio.create_task(
            webhook_ssrf.validate_webhook_url_async(
                "https://wh-block.example.com/hook",
                allow_private_ips=False,
                dns_timeout_seconds=0.15,
                dns_max_concurrency=1,
            )
        )
        assert await asyncio.to_thread(wh_entered.wait, 1.0)
        with pytest.raises(BadRequestError, match="timed out"):
            await wh_task

        # Timed-out webhook thread is still running, so webhook pool remains full
        with pytest.raises(BadRequestError, match="capacity exceeded"):
            await webhook_ssrf.validate_webhook_url_async(
                "https://wh-second.example.com/hook",
                allow_private_ips=False,
                dns_timeout_seconds=0.5,
                dns_max_concurrency=1,
            )

        # Meanwhile, Audit Assistant / Ollama DNS succeeds independently
        ollama_ok = await assistant_mod.validate_and_classify_ollama_endpoint_async(
            "http://ollama-ok.local:11434",
            dns_timeout_seconds=0.5,
            dns_max_concurrency=1,
        )
        assert ollama_ok.pinned_ip == "127.0.0.1"
        assert seen_threads["wh-block.example.com"] == "webhook-dns"
        assert seen_threads["ollama-ok.local"] == "ollama-dns"

        wh_release.set()
        for _ in range(40):
            if assistant_mod._dns_inflight_threads == 0:
                break
            await asyncio.sleep(0.01)
        assert assistant_mod._dns_inflight_threads == 0
        assert assistant_mod._dns_inflight_by_pool == {}

        # 2. Saturate Ollama DNS pool -> Webhook DNS still works independently
        ol_task = asyncio.create_task(
            assistant_mod.validate_and_classify_ollama_endpoint_async(
                "http://ollama-block.local:11434",
                dns_timeout_seconds=1.0,
                dns_max_concurrency=1,
            )
        )
        assert await asyncio.to_thread(ollama_entered.wait, 1.0)
        with pytest.raises(assistant_mod.AuditAssistantPrivacyError, match="capacity exceeded"):
            await assistant_mod.validate_and_classify_ollama_endpoint_async(
                "http://ollama-second.local:11434",
                dns_timeout_seconds=0.5,
                dns_max_concurrency=1,
            )

        wh_ok = await webhook_ssrf.validate_webhook_url_async(
            "https://wh-ok.example.com/hook",
            allow_private_ips=False,
            dns_timeout_seconds=0.5,
            dns_max_concurrency=1,
        )
        assert wh_ok.pinned_ip == "93.184.216.34"
        assert seen_threads["ollama-block.local"] == "ollama-dns"
        assert seen_threads["wh-ok.example.com"] == "webhook-dns"

        ollama_release.set()
        await ol_task
        assert assistant_mod._dns_inflight_threads == 0
        assert assistant_mod._dns_inflight_by_pool == {}
    finally:
        wh_release.set()
        ollama_release.set()


async def test_webhook_slow_drip_response_hits_overall_deadline_and_closes_cleanly() -> None:
    """Slow-dripping response headers hit the overall deadline and close the TCP socket."""
    import time

    from app.workflows.service import WorkflowService

    server_saw_disconnect = asyncio.Event()

    async def _slow_drip(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            hdrs: dict[str, str] = {}
            for line in raw_head.decode("latin-1").split("\r\n")[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()
            clen = int(hdrs.get("content-length", "0"))
            if clen > 0:
                await reader.readexactly(clen)
            writer.write(b"HTTP/1.1 200 OK\r\n")
            await writer.drain()
            for i in range(40):
                writer.write(f"X-Drip-{i}: a\r\n".encode("ascii"))
                await writer.drain()
                await asyncio.sleep(0.1)
        except (ConnectionError, asyncio.IncompleteReadError):
            server_saw_disconnect.set()
        finally:
            writer.close()

    srv = await asyncio.start_server(_slow_drip, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    try:
        drip_target = webhook_ssrf.ValidatedWebhookTarget(
            original_url=f"http://drip.example.com:{port}/drip",
            pinned_url=f"http://127.0.0.1:{port}/drip",
            host_header=f"drip.example.com:{port}",
            sni_hostname="drip.example.com",
            resolved_ips=("127.0.0.1",),
            pinned_ip="127.0.0.1",
        )
        t0 = time.monotonic()
        status_code, ok, err, outcome = await WorkflowService._post_signed_webhook(
            validated_target=drip_target,
            payload={"drip": True},
            secret_key="test-secret-key-at-least-thirty-two-chars-long",
            delivery_key="deliv-drip-1",
            total_timeout_seconds=0.5,
        )
        elapsed = time.monotonic() - t0
        assert status_code is None
        assert ok is False
        assert outcome == "ambiguous_timeout"
        assert err is not None and "deadline" in err.lower()
        assert elapsed < 1.5
        await asyncio.wait_for(server_saw_disconnect.wait(), timeout=2.0)
    finally:
        srv.close()
        await srv.wait_closed()
