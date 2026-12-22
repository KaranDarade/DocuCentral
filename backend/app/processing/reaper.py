"""Stuck-job reaper, upload-intent storage reconciler, and retention cleanup."""

from collections.abc import Awaitable, Callable
from uuid import UUID

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import set_tenant_context
from app.organizations.lifecycle import (
    OrganizationDeactivatedError,
    StaleOrgGenerationError,
    acquire_execution_lease,
    verify_org_active_or_draining_for_commit,
)

logger = structlog.get_logger("docucentral.reaper")

DeleteObjectFn = Callable[[str], Awaitable[None]]

_PIPELINE_JOB_TYPES = ("parse_document", "classify_extract", "index_document")


async def _sync_reaped_dead_pipeline_documents(
    session: AsyncSession,
) -> int:
    """Mark eligible documents as failed when reaper dead-letters a final-attempt pipeline job.

    Runs in a dedicated post-reap transaction using parent-first lock order
    (documents -> processing_jobs) so concurrent delete_document cannot deadlock or be overwritten,
    and recovers idempotently on subsequent reaper cycles even when jobs_reaped == 0.
    """
    org_ids: list[UUID] = list(
        (await session.execute(text("SELECT id FROM public.organizations ORDER BY id")))
        .scalars()
        .all()
    )
    synced = 0
    for org_id in org_ids:
        await set_tenant_context(session, org_id)
        dead_rows = (
            (
                await session.execute(
                    text(
                        """
                        SELECT pj.id, pj.document_id, pj.job_type, pj.last_error
                        FROM public.processing_jobs AS pj
                        JOIN public.documents AS d
                          ON d.id = pj.document_id
                         AND d.organization_id = pj.organization_id
                        WHERE pj.organization_id = :org_id
                          AND pj.status = 'dead'::public.job_status
                          AND pj.job_type IN :pipeline_types
                          AND pj.document_id IS NOT NULL
                          AND pj.last_error LIKE '%[reaper] lease expired at %'
                          AND d.deleted_at IS NULL
                          AND d.status NOT IN (
                              'approved'::public.document_status,
                              'validated'::public.document_status,
                              'archived'::public.document_status,
                              'failed'::public.document_status
                          )
                          AND NOT EXISTS (
                              SELECT 1
                              FROM public.processing_jobs AS newer
                              WHERE newer.organization_id = pj.organization_id
                                AND newer.document_id = pj.document_id
                                AND newer.job_type IN :pipeline_types
                                AND (
                                    newer.status IN (
                                        'pending'::public.job_status,
                                        'running'::public.job_status
                                    )
                                    OR (
                                        newer.id > pj.id
                                        AND newer.status = 'completed'::public.job_status
                                    )
                                )
                          )
                        ORDER BY pj.document_id ASC, pj.id DESC
                        """
                    ).bindparams(bindparam("pipeline_types", expanding=True)),
                    {
                        "org_id": str(org_id),
                        "pipeline_types": list(_PIPELINE_JOB_TYPES),
                    },
                )
            )
            .mappings()
            .all()
        )
        if not dead_rows:
            await session.commit()
            continue

        by_doc: dict[UUID, tuple[int, str, str]] = {}
        for r in dead_rows:
            doc_id = r["document_id"]
            if doc_id not in by_doc:
                by_doc[doc_id] = (
                    int(r["id"]),
                    str(r["job_type"]),
                    str(r["last_error"] or ""),
                )

        for doc_id in sorted(by_doc):
            job_id, job_type, last_error = by_doc[doc_id]
            doc_row = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT id, deleted_at, status::text AS status
                            FROM public.documents
                            WHERE id = :doc_id
                              AND organization_id = :org_id
                            FOR UPDATE
                            """
                        ),
                        {"doc_id": str(doc_id), "org_id": str(org_id)},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                doc_row is None
                or doc_row["deleted_at"] is not None
                or doc_row["status"] in ("approved", "validated", "archived", "failed")
            ):
                continue

            # Confirm job is still dead and no active/completed reprocess supersedes it
            still_dead = (
                await session.execute(
                    text(
                        """
                        SELECT 1
                        FROM public.processing_jobs
                        WHERE id = :job_id
                          AND organization_id = :org_id
                          AND status = 'dead'::public.job_status
                        """
                    ),
                    {"job_id": job_id, "org_id": str(org_id)},
                )
            ).scalar_one_or_none()
            if still_dead is None:
                continue

            superseding_pipeline = (
                await session.execute(
                    text(
                        """
                        SELECT 1
                        FROM public.processing_jobs
                        WHERE organization_id = :org_id
                          AND document_id = :doc_id
                          AND job_type IN :pipeline_types
                          AND (
                              status IN (
                                  'pending'::public.job_status,
                                  'running'::public.job_status
                              )
                              OR (
                                  id > :job_id
                                  AND status = 'completed'::public.job_status
                              )
                          )
                        LIMIT 1
                        """
                    ).bindparams(bindparam("pipeline_types", expanding=True)),
                    {
                        "org_id": str(org_id),
                        "doc_id": str(doc_id),
                        "job_id": job_id,
                        "pipeline_types": list(_PIPELINE_JOB_TYPES),
                    },
                )
            ).scalar_one_or_none()
            if superseding_pipeline is not None:
                continue

            clean_err = last_error.strip()[:4000] or (
                "[reaper] processing job lease expired on final attempt"
            )
            upd = await session.execute(
                text(
                    """
                    UPDATE public.documents
                    SET status = 'failed'::public.document_status,
                        last_error = :err,
                        updated_at = pg_catalog.now()
                    WHERE id = :doc_id
                      AND organization_id = :org_id
                      AND deleted_at IS NULL
                      AND status NOT IN ('approved', 'validated', 'archived', 'failed')
                    """
                ),
                {"err": clean_err, "doc_id": str(doc_id), "org_id": str(org_id)},
            )
            if (upd.rowcount or 0) == 1:
                synced += 1
                logger.error(
                    "reaper_pipeline_job_dead_marked_doc_failed",
                    job_id=job_id,
                    job_type=job_type,
                    document_id=str(doc_id),
                    organization_id=str(org_id),
                )

        await session.commit()
    return synced


async def run_reaper_cycle(session: AsyncSession) -> tuple[int, int]:
    """Reclaim expired job leases and stuck upload-intent reconciliations.

    Must be executed by docucentral_worker (the only role granted EXECUTE on
    public.reap_expired_jobs() and public.reap_stuck_upload_intents()).
    """
    jobs_reaped = int(
        (await session.execute(text("SELECT public.reap_expired_jobs()"))).scalar_one()
    )
    intents_reaped = int(
        (await session.execute(text("SELECT public.reap_stuck_upload_intents()"))).scalar_one()
    )
    await session.commit()

    synced_docs = await _sync_reaped_dead_pipeline_documents(session)

    if jobs_reaped or intents_reaped or synced_docs:
        logger.info(
            "reaper_cycle_completed",
            jobs_reaped=jobs_reaped,
            intents_reaped=intents_reaped,
            synced_dead_documents=synced_docs,
        )
    return jobs_reaped, intents_reaped


async def _delete_lease_row(session: AsyncSession, *, org_id: UUID, lease_id: UUID | None) -> None:
    if lease_id is None:
        return
    await set_tenant_context(session, org_id)
    await session.execute(
        text(
            "DELETE FROM public.organization_execution_leases "
            "WHERE id = :lease_id AND organization_id = :org_id"
        ),
        {"lease_id": lease_id, "org_id": str(org_id)},
    )


async def reconcile_expired_upload_intents(
    session: AsyncSession,
    *,
    worker_id: str,
    batch_size: int = 10,
    lease_secs: int = 120,
    delete_object: DeleteObjectFn | None = None,
) -> int:
    """Claim expired upload intents and delete any orphaned staged objects safely."""
    rows = (
        (
            await session.execute(
                text(
                    "SELECT intent_id, organization_id, document_id, storage_key, "
                    "reconcile_fencing_token, reconcile_attempts, reconcile_max_attempts "
                    "FROM public.claim_expired_upload_intents(:worker_id, :batch_size, :lease_secs)"
                ),
                {"worker_id": worker_id, "batch_size": batch_size, "lease_secs": lease_secs},
            )
        )
        .mappings()
        .all()
    )
    await session.commit()

    if not rows:
        return 0

    aborted = 0
    for r in rows:
        intent_id: UUID = r["intent_id"]
        org_id: UUID = r["organization_id"]
        doc_id: UUID = r["document_id"]
        storage_key: str = str(r["storage_key"])
        fencing_token: int = int(r["reconcile_fencing_token"])
        lease_id: UUID | None = None
        lease_gen = 1

        try:
            # Phase 1: Acquire shared org lifecycle lock + execution lease before touching storage
            try:
                lease_id, lease_gen = await acquire_execution_lease(
                    session,
                    organization_id=org_id,
                    expected_generation=None,
                    kind="worker_external",
                    holder_id=f"reconcile:{intent_id}",
                    ttl_seconds=max(30, lease_secs),
                )
            except (OrganizationDeactivatedError, StaleOrgGenerationError):
                await session.rollback()
                await set_tenant_context(session, org_id)
                await session.execute(
                    text(
                        """
                        UPDATE public.upload_intents
                        SET status = 'staging'::public.upload_intent_status,
                            reconcile_locked_by = NULL,
                            reconcile_lease_expires_at = NULL,
                            reconcile_attempts = GREATEST(0, reconcile_attempts - 1),
                            updated_at = pg_catalog.now()
                        WHERE intent_id = :intent_id
                          AND reconcile_locked_by = :worker_id
                          AND reconcile_fencing_token = :token
                          AND status = 'reconciling'::public.upload_intent_status
                        """
                    ),
                    {"intent_id": intent_id, "worker_id": worker_id, "token": fencing_token},
                )
                await session.commit()
                logger.info(
                    "upload_intent_reconcile_skipped_org_inactive",
                    intent_id=str(intent_id),
                    organization_id=str(org_id),
                )
                continue

            await set_tenant_context(session, org_id)
            intent_row = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT status::text AS status, reconcile_locked_by,
                                   reconcile_fencing_token
                            FROM public.upload_intents
                            WHERE intent_id = :intent_id
                              AND organization_id = :org_id
                            FOR UPDATE
                            """
                        ),
                        {"intent_id": intent_id, "org_id": str(org_id)},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                intent_row is None
                or intent_row["status"] != "reconciling"
                or intent_row["reconcile_locked_by"] != worker_id
                or int(intent_row["reconcile_fencing_token"]) != fencing_token
            ):
                await _delete_lease_row(session, org_id=org_id, lease_id=lease_id)
                await session.commit()
                continue

            committed_version = (
                await session.execute(
                    text(
                        """
                        SELECT 1
                        FROM public.document_versions
                        WHERE organization_id = :org_id
                          AND (storage_key = :storage_key OR document_id = :doc_id)
                        LIMIT 1
                        """
                    ),
                    {
                        "org_id": str(org_id),
                        "storage_key": storage_key,
                        "doc_id": str(doc_id),
                    },
                )
            ).scalar_one_or_none()
            if committed_version is not None:
                await session.execute(
                    text(
                        """
                        UPDATE public.upload_intents
                        SET status = 'committed'::public.upload_intent_status,
                            reconcile_locked_by = NULL,
                            reconcile_lease_expires_at = NULL,
                            updated_at = pg_catalog.now()
                        WHERE intent_id = :intent_id
                          AND organization_id = :org_id
                        """
                    ),
                    {"intent_id": intent_id, "org_id": str(org_id)},
                )
                await _delete_lease_row(session, org_id=org_id, lease_id=lease_id)
                await session.commit()
                logger.info(
                    "upload_intent_reconcile_preserved_committed_upload",
                    intent_id=str(intent_id),
                    organization_id=str(org_id),
                )
                continue

            await session.commit()

            # Phase 2: Perform idempotent storage deletion outside DB transaction lock
            if delete_object is not None:
                await delete_object(storage_key)

            # Phase 3: Finalize aborted status under org active/draining check and release lease
            await verify_org_active_or_draining_for_commit(
                session,
                organization_id=org_id,
                acquired_generation=lease_gen,
            )
            await set_tenant_context(session, org_id)
            still_committed = (
                await session.execute(
                    text(
                        """
                        SELECT 1
                        FROM public.document_versions
                        WHERE organization_id = :org_id
                          AND (storage_key = :storage_key OR document_id = :doc_id)
                        LIMIT 1
                        """
                    ),
                    {
                        "org_id": str(org_id),
                        "storage_key": storage_key,
                        "doc_id": str(doc_id),
                    },
                )
            ).scalar_one_or_none()
            if still_committed is None:
                res = await session.execute(
                    text(
                        """
                        UPDATE public.upload_intents
                        SET status = 'aborted',
                            reconcile_locked_by = NULL,
                            reconcile_lease_expires_at = NULL,
                            updated_at = pg_catalog.now()
                        WHERE intent_id = :intent_id
                          AND reconcile_locked_by = :worker_id
                          AND reconcile_fencing_token = :token
                          AND status = 'reconciling'
                        """
                    ),
                    {"intent_id": intent_id, "worker_id": worker_id, "token": fencing_token},
                )
                if (res.rowcount or 0) == 1:  # type: ignore[attr-defined]
                    aborted += 1
            await _delete_lease_row(session, org_id=org_id, lease_id=lease_id)
            await session.commit()
        except Exception as exc:
            await session.rollback()
            await set_tenant_context(session, org_id)
            await session.execute(
                text(
                    """
                    UPDATE public.upload_intents
                    SET reconcile_locked_by = NULL,
                        reconcile_lease_expires_at = pg_catalog.now(),
                        last_error = :err,
                        updated_at = pg_catalog.now()
                    WHERE intent_id = :intent_id
                      AND reconcile_locked_by = :worker_id
                      AND reconcile_fencing_token = :token
                    """
                ),
                {
                    "intent_id": intent_id,
                    "worker_id": worker_id,
                    "token": fencing_token,
                    "err": f"{type(exc).__name__}: {exc}"[:4000],
                },
            )
            await _delete_lease_row(session, org_id=org_id, lease_id=lease_id)
            await session.commit()
            logger.warning(
                "upload_intent_reconcile_failed",
                intent_id=str(intent_id),
                error=str(exc),
            )

    if aborted:
        logger.info("upload_intents_reconciled", aborted_count=aborted)
    return aborted


async def run_retention_cleanup(session: AsyncSession, *, batch_size: int = 500) -> int:
    """Delete bounded batches of expired sessions, tokens, tombstones, and old terminal jobs."""
    deleted = int(
        (
            await session.execute(
                text("SELECT public.cleanup_expired_auth_and_queue_data(:batch_size)"),
                {"batch_size": batch_size},
            )
        ).scalar_one()
    )
    await session.commit()
    if deleted:
        logger.info("retention_cleanup_completed", deleted_rows=deleted)
    return deleted
