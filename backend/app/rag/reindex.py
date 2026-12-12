"""Controlled full RAG re-indexing CLI for embedding-model upgrades and consistency audits.

Usage:
    # Audit active index embedding-model distribution across tenants (dry-run default)
    uv run python -m app.rag.reindex

    # Enqueue idempotent index_document jobs using an incremented reprocess sequence
    uv run python -m app.rag.reindex --apply --sequence 2
"""

import argparse
import asyncio
import json
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text

from app.ai.providers import get_ai_provider
from app.core.config import get_settings
from app.core.database import (
    build_engine,
    build_session_factory,
    import_all_models,
    set_tenant_context,
)
from app.processing.repository import JobRepository

logger = structlog.get_logger("docucentral.rag.reindex")


async def run_reindex(
    *,
    apply: bool = False,
    organization_id: UUID | None = None,
    reprocess_seq: int = 1,
) -> dict[str, Any]:
    """Inspect document_chunks embedding metadata and enqueue full re-indexing when apply=True."""
    import_all_models()
    settings = get_settings()
    ai_provider = get_ai_provider(settings)
    target_provider = getattr(ai_provider, "embed_provider_name", ai_provider.provider_name)
    target_model = getattr(ai_provider, "embed_model_name", ai_provider.model_name)

    admin_url = settings.migrator_database_url or settings.database_url
    engine = build_engine(admin_url, pool_size=2, max_overflow=0)
    factory = build_session_factory(engine)
    enqueued = 0
    skipped = 0

    try:
        async with factory() as db:
            org_ids: list[UUID] = (
                [organization_id]
                if organization_id is not None
                else list(
                    (await db.execute(text("SELECT id FROM public.organizations ORDER BY id")))
                    .scalars()
                    .all()
                )
            )
            inv_counts: dict[tuple[str, str, str], int] = {}
            docs_to_reindex: list[Any] = []
            for org_id in org_ids:
                await set_tenant_context(db, org_id)
                params: dict[str, Any] = {"org_id": org_id}
                inv_rows = (
                    (
                        await db.execute(
                            text(
                                """
                                SELECT
                                    organization_id::text,
                                    COALESCE(
                                        metadata_json->>'embedding_provider', 'legacy_unstamped'
                                    ) AS embedding_provider,
                                    COALESCE(
                                        metadata_json->>'embedding_model', 'unknown'
                                    ) AS embedding_model,
                                    COUNT(*) AS chunk_count
                                FROM public.document_chunks
                                WHERE organization_id = :org_id
                                GROUP BY 1, 2, 3
                                """
                            ),
                            params,
                        )
                    )
                    .mappings()
                    .all()
                )
                for r in inv_rows:
                    key = (
                        str(r["organization_id"]),
                        str(r["embedding_provider"]),
                        str(r["embedding_model"]),
                    )
                    inv_counts[key] = inv_counts.get(key, 0) + int(r["chunk_count"])

                org_docs = (
                    (
                        await db.execute(
                            text(
                                """
                                SELECT DISTINCT d.organization_id, d.id AS document_id,
                                       d.current_version, d.content_sha256
                                FROM public.documents AS d
                                JOIN public.document_pages AS p
                                  ON p.document_id = d.id
                                 AND p.version_number = d.current_version
                                WHERE d.deleted_at IS NULL
                                  AND d.organization_id = :org_id
                                """
                            ),
                            params,
                        )
                    )
                    .mappings()
                    .all()
                )
                docs_to_reindex.extend(org_docs)

            inventory = [
                {
                    "organization_id": org_str,
                    "embedding_provider": prov,
                    "embedding_model": model,
                    "chunk_count": cnt,
                }
                for (org_str, prov, model), cnt in sorted(
                    inv_counts.items(), key=lambda item: item[1], reverse=True
                )
            ]

            if apply:
                for row in docs_to_reindex:
                    org_uuid = row["organization_id"]
                    await set_tenant_context(db, org_uuid)
                    created, _key, _status, _job = await JobRepository.enqueue_idempotent(
                        db,
                        organization_id=org_uuid,
                        document_id=row["document_id"],
                        document_ver=int(row["current_version"]),
                        job_type="index_document",
                        content_sha256=str(row["content_sha256"]),
                        payload={
                            "trigger": "rag_embedding_cutover",
                            "target_embedding_provider": target_provider,
                            "target_embedding_model": target_model,
                        },
                        priority=5,
                        reprocess_seq=reprocess_seq,
                    )
                    if created:
                        enqueued += 1
                    else:
                        skipped += 1
                await db.commit()

        return {
            "mode": "apply" if apply else "dry_run",
            "target_embedding_provider": target_provider,
            "target_embedding_model": target_model,
            "target_embedding_dim": settings.rag_embedding_dim,
            "candidate_documents": len(docs_to_reindex),
            "enqueued_jobs": enqueued,
            "already_queued_or_done": skipped,
            "inventory": inventory,
        }
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit or enqueue DocuCentral RAG re-indexing.")
    parser.add_argument(
        "--apply", action="store_true", help="Enqueue index_document backfill jobs."
    )
    parser.add_argument("--org-id", type=UUID, default=None, help="Limit to one organization UUID.")
    parser.add_argument(
        "--sequence", type=int, default=1, help="Monotonic reprocess_seq for cutover runs."
    )
    args = parser.parse_args()
    res = asyncio.run(
        run_reindex(apply=args.apply, organization_id=args.org_id, reprocess_seq=args.sequence)
    )
    print(json.dumps(res, indent=2, default=str))


if __name__ == "__main__":
    main()
