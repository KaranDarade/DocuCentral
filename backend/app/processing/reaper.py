"""Stuck-job reaper, upload-intent storage reconciler, and retention cleanup."""

from collections.abc import Awaitable, Callable
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import set_tenant_context

logger = structlog.get_logger("docucentral.reaper")

DeleteObjectFn = Callable[[str], Awaitable[None]]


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

    if jobs_reaped or intents_reaped:
        logger.info(
            "reaper_cycle_completed",
            jobs_reaped=jobs_reaped,
            intents_reaped=intents_reaped,
        )
    return jobs_reaped, intents_reaped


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
        storage_key: str = str(r["storage_key"])
        fencing_token: int = int(r["reconcile_fencing_token"])

        try:
            if delete_object is not None:
                await delete_object(storage_key)

            await set_tenant_context(session, org_id)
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
            await session.commit()
            if (res.rowcount or 0) == 1:  # type: ignore[attr-defined]
                aborted += 1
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
