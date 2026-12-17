"""Phase 4A-2B regression tests for RAG chunking, version isolation, and citation safety."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.providers import AIProviderError, DeterministicAIProvider
from app.core.database import set_tenant_context
from app.organizations.lifecycle import (
    OrganizationDeactivatedError,
    StaleOrgGenerationError,
)
from app.processing.worker import ClaimedJob
from app.rag.chunking import chunk_document_pages
from app.rag.service import RAGService
from app.rag.worker_handler import handle_index_document


def _parse_sse_events(body: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in body.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        ev_name = "message"
        ev_data: dict[str, Any] = {}
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                ev_data = json.loads(line[5:].strip())
        events.append((ev_name, ev_data))
    return events


async def _register_org_and_doc(
    client: AsyncClient,
    *,
    email: str,
    org_name: str,
    title: str = "Test Doc",
    filename: str = "doc.txt",
    content: bytes = b"Initial placeholder content.",
) -> tuple[str, str]:
    reg = await client.post(
        "/api/v1/auth/register",
        json={"email": email, "full_name": "RAG Tester", "password": "Password123!"},
    )
    assert reg.status_code == 201
    org_id = (await client.post("/api/v1/organizations", json={"name": org_name})).json()["id"]
    up = await client.post(
        "/api/v1/documents",
        headers={"X-Organization-Id": org_id},
        files={"file": (filename, content, "text/plain")},
        data={"title": title},
    )
    assert up.status_code == 201
    return org_id, up.json()["id"]


def test_chunk_document_pages_preserves_all_tokens_across_snap_and_long_tokens() -> None:
    """Chunking must never skip substrings when end snaps back before pos + max_chars - overlap."""
    # Construct text where a space around index 460 sits right before a 460-char unbroken token.
    # Previously, max_chars=900 / overlap=150 snapped end to ~460 then jumped pos to 750, dropping
    # almost 290 characters of the unbroken URL/token!
    prefix = " ".join(f"w{i:03d}" for i in range(92))  # ~459 chars ending in normal words
    long_token = "https://example.invalid/" + ("A" * 440) + "_END_LONG_TOKEN"
    middle = " ".join(f"mid{i:03d}" for i in range(50))
    giant_token = "Z" * 1250
    tail = "FINAL_TAIL_TOKEN_MUST_BE_INDEXED"
    full_normalized = f"{prefix} {long_token} {middle} {giant_token} {tail}"

    page_two_text = f"  {full_normalized.replace(' ', '  \n ')}  "
    pages = [
        SimpleNamespace(page_number=1, extracted_text="   \n\t  "),
        SimpleNamespace(page_number=2, extracted_text=page_two_text),
    ]
    chunks = chunk_document_pages(pages, max_chars=900, overlap_chars=150)  # type: ignore[arg-type]

    assert len(chunks) >= 4
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))
    assert all(c.page_number == 2 for c in chunks)
    assert all(0 < len(c.content) <= 900 for c in chunks)

    # Every normal token (<= max_chars) must appear completely intact in at least one chunk
    joined_chunks = "\n".join(c.content for c in chunks)
    for tok in full_normalized.split():
        if len(tok) <= 900:
            assert tok in joined_chunks, f"Token silently omitted by chunker: {tok[:60]}"
        else:
            # Giant token (> max_chars) must still have all contiguous parts covered with zero gaps
            for start in range(0, len(tok), 300):
                piece = tok[start : start + 300]
                assert piece in joined_chunks


def test_chunk_document_pages_overlap_zero_and_parameter_validation() -> None:
    """overlap_chars=0 covers text cleanly end-to-end; invalid parameters raise ValueError."""
    text_body = " ".join(f"term{i:03d}" for i in range(120))
    pages = [SimpleNamespace(page_number=1, extracted_text=text_body)]

    chunks = chunk_document_pages(pages, max_chars=120, overlap_chars=0)  # type: ignore[arg-type]
    assert " ".join(c.content for c in chunks) == text_body
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))

    with pytest.raises(ValueError, match="max_chars"):
        chunk_document_pages(pages, max_chars=0, overlap_chars=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="overlap_chars"):
        chunk_document_pages(pages, max_chars=100, overlap_chars=-1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="overlap_chars"):
        chunk_document_pages(pages, max_chars=100, overlap_chars=100)  # type: ignore[arg-type]


async def test_hybrid_search_isolates_active_document_version_across_fts_hnsw_and_array(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Superseded document version chunks must not leak via FTS, pgvector HNSW, or array scan."""
    org_id_str, doc_id_str = await _register_org_and_doc(
        client,
        email="ver-iso@example.com",
        org_name="Version Isolation Org",
        title="Master Agreement",
    )
    org_id = uuid.UUID(org_id_str)
    doc_id = uuid.UUID(doc_id_str)

    vec_v1 = [0.0] * 768
    vec_v1[0] = 1.0
    vec_v2 = [0.0] * 768
    vec_v2[1] = 1.0

    class _VersionedEmbedProvider(DeterministicAIProvider):
        def __init__(self, fixed_vec: list[float]) -> None:
            super().__init__()
            self._fixed_vec = fixed_vec

        async def embed_texts(self, texts: list[str]) -> list[list[float]]:
            return [self._fixed_vec for _ in texts]

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        await db.execute(
            text(
                "INSERT INTO public.document_pages "
                "(id, organization_id, document_id, version_number, page_number, "
                "extracted_text, char_count) "
                "VALUES (:pid, :o, :d, 1, 1, "
                "'legacy_alpha_clause repealed thirty percent penalty.', 52)"
            ),
            {"pid": uuid.uuid4(), "o": org_id, "d": doc_id},
        )
        await db.commit()

    await handle_index_document(
        ClaimedJob(
            id=8801,
            organization_id=org_id,
            document_id=doc_id,
            document_ver=1,
            job_type="index_document",
            idempotency_key="ver-iso-v1",
            payload={},
            attempts=1,
            max_attempts=3,
            fencing_token=1,
        ),
        session_factory=worker_session_factory,
        ai_provider=_VersionedEmbedProvider(vec_v1),
    )

    # Advance document to v2 (retaining historical v1 rows in document_chunks)
    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        await db.execute(
            text(
                "INSERT INTO public.document_versions "
                "(id, organization_id, document_id, version_number, storage_key, mime_type, "
                "size_bytes, content_sha256) "
                "VALUES (:vid, :o, :d, 2, 'dummy/v2.txt', 'text/plain', 50, 'sha2')"
            ),
            {"vid": uuid.uuid4(), "o": org_id, "d": doc_id},
        )
        await db.execute(
            text(
                "UPDATE public.documents SET current_version = 2 "
                "WHERE id = :d AND organization_id = :o"
            ),
            {"d": doc_id, "o": org_id},
        )
        await db.execute(
            text(
                "INSERT INTO public.document_pages "
                "(id, organization_id, document_id, version_number, page_number, "
                "extracted_text, char_count) "
                "VALUES (:pid, :o, :d, 2, 1, "
                "'modern_beta_clause active standard terms.', 41)"
            ),
            {"pid": uuid.uuid4(), "o": org_id, "d": doc_id},
        )
        await db.commit()

    await handle_index_document(
        ClaimedJob(
            id=8802,
            organization_id=org_id,
            document_id=doc_id,
            document_ver=2,
            job_type="index_document",
            idempotency_key="ver-iso-v2",
            payload={},
            attempts=1,
            max_attempts=3,
            fencing_token=1,
        ),
        session_factory=worker_session_factory,
        ai_provider=_VersionedEmbedProvider(vec_v2),
    )

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        stored_versions = (
            (
                await db.execute(
                    text(
                        "SELECT version_number FROM public.document_chunks "
                        "WHERE document_id = :d ORDER BY version_number"
                    ),
                    {"d": doc_id},
                )
            )
            .scalars()
            .all()
        )
        assert list(stored_versions) == [1, 2]

        # 1. FTS + dense query targeting legacy v1 keywords & vec_v1 must return 0 hits
        # (Use min_dense_similarity=0.1 so orthogonal v2 vector similarity=0.0 is filtered,
        # while v1 with sim=1.0 is strictly excluded by c.version_number = d.current_version.)
        legacy_hits = await RAGService.hybrid_search(
            db,
            organization_id=org_id,
            query="legacy_alpha_clause",
            ai_provider=_VersionedEmbedProvider(vec_v1),
            top_k=5,
            min_dense_similarity=0.1,
        )
        assert legacy_hits == []

        # 2. Array fallback path when pgvector extension helper returns False
        async def _no_pgvec(_db: AsyncSession) -> bool:
            return False

        monkeypatch.setattr("app.rag.service.has_pgvector_extension", _no_pgvec)
        legacy_array_hits = await RAGService.hybrid_search(
            db,
            organization_id=org_id,
            query="legacy_alpha_clause",
            ai_provider=_VersionedEmbedProvider(vec_v1),
            top_k=5,
            min_dense_similarity=0.1,
        )
        assert legacy_array_hits == []

        # 3. Query targeting v2 matches strictly v2 content
        monkeypatch.undo()
        modern_hits = await RAGService.hybrid_search(
            db,
            organization_id=org_id,
            query="modern_beta_clause",
            ai_provider=_VersionedEmbedProvider(vec_v2),
            top_k=5,
        )
        assert len(modern_hits) == 1
        assert "modern_beta_clause" in modern_hits[0].content
        assert "legacy_alpha_clause" not in modern_hits[0].content

    # Scoped chat asking about legacy v1 clause receives abstention and zero citations
    conv = (
        await client.post(
            "/api/v1/conversations",
            headers={"X-Organization-Id": org_id_str},
            json={"title": "Version Check Chat", "document_ids": [doc_id_str]},
        )
    ).json()
    monkeypatch.setattr(
        "app.rag.router.get_ai_provider", lambda _s: _VersionedEmbedProvider(vec_v1)
    )
    stream_res = await client.post(
        f"/api/v1/conversations/{conv['id']}/messages/stream",
        headers={"X-Organization-Id": org_id_str},
        json={"content": "legacy_alpha_clause"},
    )
    assert stream_res.status_code == 200
    assert "legacy_alpha_clause" not in stream_res.text
    events = _parse_sse_events(stream_res.text)
    cit_ev = next(d for name, d in events if name == "citations")
    assert cit_ev["citations"] == []


async def test_empty_reindex_clears_stale_chunks_and_preserves_valid_chunks_on_error(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Empty re-index deletes stale chunks transactionally, while embed failures keep old ones."""
    org_id_str, doc_id_str = await _register_org_and_doc(
        client,
        email="empty-reidx@example.com",
        org_name="Empty Reindex Org",
        title="Reindex Doc",
    )
    org_id = uuid.UUID(org_id_str)
    doc_id = uuid.UUID(doc_id_str)
    provider = DeterministicAIProvider()

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        await db.execute(
            text(
                "INSERT INTO public.document_pages "
                "(id, organization_id, document_id, version_number, page_number, "
                "extracted_text, char_count) "
                "VALUES (:pid, :o, :d, 1, 1, 'UniqueReindexTargetClause value 999.', 36)"
            ),
            {"pid": uuid.uuid4(), "o": org_id, "d": doc_id},
        )
        await db.commit()

    await handle_index_document(
        ClaimedJob(
            id=8810,
            organization_id=org_id,
            document_id=doc_id,
            document_ver=1,
            job_type="index_document",
            idempotency_key="reidx-1",
            payload={},
            attempts=1,
            max_attempts=3,
            fencing_token=1,
        ),
        session_factory=worker_session_factory,
        ai_provider=provider,
    )

    # 1. If embed_texts fails during a non-empty re-index, existing chunks must NOT be deleted
    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        await db.execute(
            text(
                "UPDATE public.document_pages "
                "SET extracted_text = 'Replacement text awaiting embed', char_count = 31 "
                "WHERE document_id = :d AND version_number = 1"
            ),
            {"d": doc_id},
        )
        await db.commit()

    class _FailingEmbedProvider(DeterministicAIProvider):
        async def embed_texts(self, texts: list[str]) -> list[list[float]]:
            raise AIProviderError("Transient embedding outage")

    with pytest.raises(AIProviderError, match="Transient embedding outage"):
        await handle_index_document(
            ClaimedJob(
                id=8811,
                organization_id=org_id,
                document_id=doc_id,
                document_ver=1,
                job_type="index_document",
                idempotency_key="reidx-2",
                payload={},
                attempts=1,
                max_attempts=3,
                fencing_token=1,
            ),
            session_factory=worker_session_factory,
            ai_provider=_FailingEmbedProvider(),
        )

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        hits = await RAGService.hybrid_search(
            db,
            organization_id=org_id,
            query="UniqueReindexTargetClause",
            ai_provider=provider,
            top_k=5,
        )
        assert len(hits) == 1
        assert (
            await db.execute(text("SELECT count(*) FROM public.organization_execution_leases"))
        ).scalar_one() == 0

        # 2. Now update page text to whitespace-only -> empty re-index must delete stale chunks
        await db.execute(
            text(
                "UPDATE public.document_pages SET extracted_text = '   \n\t   ', char_count = 0 "
                "WHERE document_id = :d AND version_number = 1"
            ),
            {"d": doc_id},
        )
        await db.commit()

    await handle_index_document(
        ClaimedJob(
            id=8812,
            organization_id=org_id,
            document_id=doc_id,
            document_ver=1,
            job_type="index_document",
            idempotency_key="reidx-3",
            payload={},
            attempts=1,
            max_attempts=3,
            fencing_token=1,
        ),
        session_factory=worker_session_factory,
        ai_provider=provider,
    )

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        chunk_cnt = (
            await db.execute(
                text(
                    "SELECT count(*) FROM public.document_chunks "
                    "WHERE document_id = :d AND version_number = 1"
                ),
                {"d": doc_id},
            )
        ).scalar_one()
        assert chunk_cnt == 0
        assert (
            await RAGService.hybrid_search(
                db,
                organization_id=org_id,
                query="UniqueReindexTargetClause",
                ai_provider=provider,
                top_k=5,
            )
            == []
        )
        assert (
            await db.execute(text("SELECT count(*) FROM public.organization_execution_leases"))
        ).scalar_one() == 0


async def test_empty_reindex_aborts_cleanly_when_org_deactivating(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Empty re-index rejects stale generation/deactivating orgs and keeps chunks untouched."""
    org_id_str, doc_id_str = await _register_org_and_doc(
        client,
        email="deact-reidx@example.com",
        org_name="Deactivating Reindex Org",
    )
    org_id = uuid.UUID(org_id_str)
    doc_id = uuid.UUID(doc_id_str)
    provider = DeterministicAIProvider()

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        await db.execute(
            text(
                "INSERT INTO public.document_pages "
                "(id, organization_id, document_id, version_number, page_number, "
                "extracted_text, char_count) "
                "VALUES (:pid, :o, :d, 1, 1, 'ProtectedDeactivationClause data.', 33)"
            ),
            {"pid": uuid.uuid4(), "o": org_id, "d": doc_id},
        )
        await db.commit()

    await handle_index_document(
        ClaimedJob(
            id=8820,
            organization_id=org_id,
            document_id=doc_id,
            document_ver=1,
            job_type="index_document",
            idempotency_key="deact-reidx-1",
            payload={},
            attempts=1,
            max_attempts=3,
            fencing_token=1,
        ),
        session_factory=worker_session_factory,
        ai_provider=provider,
    )

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        await db.execute(
            text(
                "UPDATE public.document_pages SET extracted_text = ' ', char_count = 0 "
                "WHERE document_id = :d AND version_number = 1"
            ),
            {"d": doc_id},
        )
        await db.execute(
            text(
                "UPDATE public.organizations "
                "SET lifecycle_status = 'deactivating', lifecycle_generation = 2 "
                "WHERE id = :o"
            ),
            {"o": org_id},
        )
        await db.commit()

    with pytest.raises((OrganizationDeactivatedError, StaleOrgGenerationError)):
        await handle_index_document(
            ClaimedJob(
                id=8821,
                organization_id=org_id,
                document_id=doc_id,
                document_ver=1,
                job_type="index_document",
                idempotency_key="deact-reidx-2",
                payload={},
                attempts=1,
                max_attempts=3,
                fencing_token=1,
                org_lifecycle_generation=1,
            ),
            session_factory=worker_session_factory,
            ai_provider=provider,
        )

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        cnt = (
            await db.execute(
                text("SELECT count(*) FROM public.document_chunks WHERE document_id = :d"),
                {"d": doc_id},
            )
        ).scalar_one()
        assert cnt == 1
        assert (
            await db.execute(text("SELECT count(*) FROM public.organization_execution_leases"))
        ).scalar_one() == 0


async def test_low_similarity_and_zero_hits_short_circuit_without_calling_llm(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    worker_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Option A: unrelated weak chunks are dropped and zero-hit chat abstains without LLM."""
    org_id_str, doc_id_str = await _register_org_and_doc(
        client,
        email="low-sim@example.com",
        org_name="Low Sim Org",
        title="Kitchen Notes",
    )
    org_id = uuid.UUID(org_id_str)
    doc_id = uuid.UUID(doc_id_str)

    class _SpyNoCallProvider(DeterministicAIProvider):
        def __init__(self) -> None:
            super().__init__()
            self.stream_calls = 0

        async def stream_with_usage(
            self,
            *,
            system_prompt: str,
            user_prompt: str,
            usage_out: dict[str, int] | None = None,
        ) -> AsyncIterator[str]:
            self.stream_calls += 1
            yield "SHOULD NOT BE CALLED"

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        await db.execute(
            text(
                "INSERT INTO public.document_pages "
                "(id, organization_id, document_id, version_number, page_number, "
                "extracted_text, char_count) "
                "VALUES (:pid, :o, :d, 1, 1, "
                "'Banana muffin recipe with flour sugar butter bake 350F.', 55)"
            ),
            {"pid": uuid.uuid4(), "o": org_id, "d": doc_id},
        )
        await db.commit()

    await handle_index_document(
        ClaimedJob(
            id=8830,
            organization_id=org_id,
            document_id=doc_id,
            document_ver=1,
            job_type="index_document",
            idempotency_key="low-sim-1",
            payload={},
            attempts=1,
            max_attempts=3,
            fencing_token=1,
        ),
        session_factory=worker_session_factory,
        ai_provider=DeterministicAIProvider(),
    )

    # Confirm hybrid_search drops unrelated dense noise below MIN_DENSE_SIMILARITY
    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        weak_hits = await RAGService.hybrid_search(
            db,
            organization_id=org_id,
            query="GDPR data breach SLA notification hours",
            ai_provider=DeterministicAIProvider(),
            top_k=5,
        )
        assert weak_hits == []

    spy = _SpyNoCallProvider()
    monkeypatch.setattr("app.rag.router.get_ai_provider", lambda _s: spy)

    conv = (
        await client.post(
            "/api/v1/conversations",
            headers={"X-Organization-Id": org_id_str},
            json={"title": "Unrelated Question", "document_ids": [doc_id_str]},
        )
    ).json()
    res = await client.post(
        f"/api/v1/conversations/{conv['id']}/messages/stream",
        headers={"X-Organization-Id": org_id_str},
        json={"content": "GDPR data breach SLA notification hours"},
    )
    assert res.status_code == 200
    assert spy.stream_calls == 0

    events = _parse_sse_events(res.text)
    cit_ev = next(d for name, d in events if name == "citations")
    done_ev = next(d for name, d in events if name == "done")
    assert cit_ev["citations"] == []
    assert done_ev["insufficient_evidence"] is True
    assert "Insufficient evidence" in done_ev["content"]

    detail = (
        await client.get(
            f"/api/v1/conversations/{conv['id']}",
            headers={"X-Organization-Id": org_id_str},
        )
    ).json()
    assert detail["messages"][-1]["citations"] == []

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        ai_raw = (
            await db.execute(
                text(
                    "SELECT raw_response_json FROM public.ai_runs "
                    "WHERE organization_id = :o AND task_type = 'rag' "
                    "ORDER BY created_at DESC LIMIT 1"
                ),
                {"o": org_id},
            )
        ).scalar_one()
        assert ai_raw["insufficient_evidence"] is True
        assert ai_raw["generation_skipped"] is True
        assert ai_raw["citation_count"] == 0


@pytest.mark.parametrize(
    ("model_answer", "expected_indices", "expected_insufficient", "expected_invalid"),
    [
        # Cites only [2] plus out-of-range [99]: keep only [2], drop [1]/[3]/[99]
        ("Payment terms are Net 30 [2] and clause [99].", [2], False, [99]),
        # Normalizes [C1]: keep [1]
        ("Total amount is $500 [C1].", [1], False, []),
        # Normalizes case-insensitive [c1] and deduplicates with [C1]: keep [1] once
        ("Total amount is $500 [c1] and terms [C1].", [1], False, []),
        # Only fabricated out-of-range citation [99]: fail closed to []
        ("Payment terms are Net 60 [99].", [], True, [99]),
        # Zero citations in answer: fail closed to []
        ("Payment terms are Net 30.", [], True, []),
        # Explicit insufficient evidence despite citing [1]: clear citations to []
        ("Insufficient evidence in the provided document excerpts [1].", [], True, []),
    ],
)
async def test_post_generation_citation_validation(
    client: AsyncClient,
    admin_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    model_answer: str,
    expected_indices: list[int],
    expected_insufficient: bool,
    expected_invalid: list[int],
) -> None:
    """Only actually cited valid chunk indices survive post-generation validation."""
    org_id_str, doc_id_str = await _register_org_and_doc(
        client,
        email=f"cit-val-{uuid.uuid4().hex[:8]}@example.com",
        org_name="Citation Validation Org",
        title="Master Invoice",
    )
    org_id = uuid.UUID(org_id_str)
    doc_id = uuid.UUID(doc_id_str)

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        for idx, body in enumerate(
            [
                "Invoice section alpha total amount $500 payment terms clause.",
                "Invoice section beta payment terms Net 30 ACH transfer clause.",
                "Invoice section gamma governing law Delaware payment terms clause.",
            ]
        ):
            await db.execute(
                text(
                    "INSERT INTO public.document_chunks "
                    "(id, organization_id, document_id, version_number, page_number, "
                    "chunk_index, content, token_count) "
                    "VALUES (:cid, :o, :d, 1, :pg, :idx, :body, 10)"
                ),
                {
                    "cid": uuid.uuid4(),
                    "o": org_id,
                    "d": doc_id,
                    "pg": idx + 1,
                    "idx": idx,
                    "body": body,
                },
            )
        await db.commit()

    class _StubAnswerProvider(DeterministicAIProvider):
        async def stream_with_usage(
            self,
            *,
            system_prompt: str,
            user_prompt: str,
            usage_out: dict[str, int] | None = None,
        ) -> AsyncIterator[str]:
            yield model_answer

    monkeypatch.setattr("app.rag.router.get_ai_provider", lambda _s: _StubAnswerProvider())
    conv = (
        await client.post(
            "/api/v1/conversations",
            headers={"X-Organization-Id": org_id_str},
            json={"title": "Citation Filter", "document_ids": [doc_id_str]},
        )
    ).json()
    res = await client.post(
        f"/api/v1/conversations/{conv['id']}/messages/stream",
        headers={"X-Organization-Id": org_id_str},
        json={"content": "payment terms clause", "top_k": 5},
    )
    assert res.status_code == 200
    events = _parse_sse_events(res.text)
    cit_ev = next(d for name, d in events if name == "citations")
    done_ev = next(d for name, d in events if name == "done")

    assert [c["index"] for c in cit_ev["citations"]] == expected_indices
    assert done_ev["insufficient_evidence"] is expected_insufficient

    detail = (
        await client.get(
            f"/api/v1/conversations/{conv['id']}",
            headers={"X-Organization-Id": org_id_str},
        )
    ).json()
    persisted_cits = detail["messages"][-1]["citations"]
    assert [c["index"] for c in persisted_cits] == expected_indices

    async with admin_session_factory() as db:
        await set_tenant_context(db, org_id)
        ai_raw = (
            await db.execute(
                text(
                    "SELECT raw_response_json FROM public.ai_runs "
                    "WHERE organization_id = :o AND task_type = 'rag' "
                    "ORDER BY created_at DESC LIMIT 1"
                ),
                {"o": org_id},
            )
        ).scalar_one()
        assert ai_raw["insufficient_evidence"] is expected_insufficient
        assert ai_raw["generation_skipped"] is False
        assert ai_raw["invalid_citation_indices"] == expected_invalid
        assert ai_raw["citation_count"] == len(expected_indices)
