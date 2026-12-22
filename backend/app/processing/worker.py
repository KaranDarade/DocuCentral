"""Standalone background worker process (docucentral_worker role)."""

import asyncio
import contextlib
import random
import signal
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, compute_worker_heartbeat_interval, get_settings
from app.core.database import (
    build_engine,
    build_session_factory,
    import_all_models,
    set_tenant_context,
)
from app.core.logging import configure_logging
from app.organizations.lifecycle import (
    OrganizationDeactivatedError,
    StaleOrgGenerationError,
    extend_job_execution_leases,
    verify_org_active_for_commit,
    verify_org_active_or_draining_for_commit,
)
from app.processing.reaper import (
    DeleteObjectFn,
    reconcile_expired_upload_intents,
    run_reaper_cycle,
    run_retention_cleanup,
)
from app.storage.backend import get_storage_backend

logger = structlog.get_logger("docucentral.worker")

DOCUMENT_PIPELINE_JOB_TYPES: frozenset[str] = frozenset(
    {
        "parse_document",
        "classify_extract",
        "index_document",
    }
)


class StaleLeaseError(RuntimeError):
    """Raised when a worker loses its fencing token / lease mid-execution."""


class NonRetryableJobError(RuntimeError):
    """Raised when a job fails permanently without backoff retries."""


@dataclass(frozen=True)
class ClaimedJob:
    id: int
    organization_id: UUID
    document_id: UUID
    document_ver: int
    job_type: str
    idempotency_key: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int
    fencing_token: int
    org_lifecycle_generation: int = 1


JobHandler = Callable[[ClaimedJob], Awaitable[None]]


async def _noop_handler(job: ClaimedJob) -> None:
    """Explicit foundation queue smoke-test handler."""
    logger.info("job_executed_noop", job_id=job.id, job_type=job.job_type)


class JobWorker:
    """Polls public.claim_next_jobs() and executes registered handlers with leases & fencing."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        worker_id: str,
        lease_seconds: int = 120,
        execution_lease_ttl_seconds: int = 180,
        poll_interval: float = 5.0,
        max_concurrent_jobs: int = 1,
        handlers: dict[str, JobHandler] | None = None,
        delete_object: DeleteObjectFn | None = None,
    ) -> None:
        import_all_models()
        self.session_factory = session_factory
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self.execution_lease_ttl_seconds = execution_lease_ttl_seconds
        self.poll_interval = poll_interval
        self.max_concurrent_jobs = max(1, max_concurrent_jobs)
        self.handlers: dict[str, JobHandler] = {
            "noop": _noop_handler,
            "foundation.noop": _noop_handler,
        }
        if handlers:
            self.handlers.update(handlers)
        self.delete_object = delete_object

    def register_handler(self, job_type: str, handler: JobHandler) -> None:
        """Register or replace an async handler for a given job_type."""
        self.handlers[job_type] = handler

    async def claim_batch(self, batch_size: int = 1) -> list[ClaimedJob]:
        """Claim pending jobs via SECURITY DEFINER public.claim_next_jobs()."""
        async with self.session_factory() as session:
            rows = (
                (
                    await session.execute(
                        text(
                            "SELECT id, organization_id, document_id, document_ver, "
                            "job_type, idempotency_key, payload, attempts, "
                            "max_attempts, fencing_token, org_lifecycle_generation "
                            "FROM public.claim_next_jobs(:worker_id, :batch_size, :lease_secs)"
                        ),
                        {
                            "worker_id": self.worker_id,
                            "batch_size": batch_size,
                            "lease_secs": self.lease_seconds,
                        },
                    )
                )
                .mappings()
                .all()
            )
            await session.commit()
            return [
                ClaimedJob(
                    id=int(r["id"]),
                    organization_id=r["organization_id"],
                    document_id=r["document_id"],
                    document_ver=int(r["document_ver"]),
                    job_type=str(r["job_type"]),
                    idempotency_key=str(r["idempotency_key"]),
                    payload=dict(r["payload"]),
                    attempts=int(r["attempts"]),
                    max_attempts=int(r["max_attempts"]),
                    fencing_token=int(r["fencing_token"]),
                    org_lifecycle_generation=int(r["org_lifecycle_generation"]),
                )
                for r in rows
            ]

    async def extend_lease(self, job: ClaimedJob) -> bool:
        """Extend lease under tenant RLS guarded by fencing_token and org lifecycle."""
        async with self.session_factory() as session:
            try:
                await verify_org_active_for_commit(
                    session,
                    organization_id=job.organization_id,
                    expected_generation=job.org_lifecycle_generation,
                )
            except (OrganizationDeactivatedError, StaleOrgGenerationError):
                await session.rollback()
                return False

            await set_tenant_context(session, job.organization_id)
            res = await session.execute(
                text(
                    """
                    UPDATE public.processing_jobs
                    SET lease_expires_at = (
                            pg_catalog.now() + pg_catalog.make_interval(secs => :lease_secs)
                        ),
                        updated_at = pg_catalog.now()
                    WHERE id = :job_id
                      AND locked_by = :worker_id
                      AND fencing_token = :token
                      AND status = 'running'
                    """
                ),
                {
                    "lease_secs": self.lease_seconds,
                    "job_id": job.id,
                    "worker_id": self.worker_id,
                    "token": job.fencing_token,
                },
            )
            extended = (res.rowcount or 0) == 1  # type: ignore[attr-defined]
            if extended:
                await extend_job_execution_leases(
                    session,
                    organization_id=job.organization_id,
                    job_id=job.id,
                    expected_generation=job.org_lifecycle_generation,
                    ttl_seconds=self.execution_lease_ttl_seconds,
                )
            await session.commit()
            return extended

    async def complete_job(self, job: ClaimedJob) -> None:
        """Atomically mark job completed and update idempotency tombstone under RLS."""
        async with self.session_factory() as session:
            await verify_org_active_or_draining_for_commit(
                session,
                organization_id=job.organization_id,
                acquired_generation=job.org_lifecycle_generation,
            )
            await set_tenant_context(session, job.organization_id)
            res = await session.execute(
                text(
                    """
                    UPDATE public.processing_jobs
                    SET status = 'completed',
                        locked_by = NULL,
                        lease_expires_at = NULL,
                        updated_at = pg_catalog.now()
                    WHERE id = :job_id
                      AND locked_by = :worker_id
                      AND fencing_token = :token
                      AND status = 'running'
                    """
                ),
                {
                    "job_id": job.id,
                    "worker_id": self.worker_id,
                    "token": job.fencing_token,
                },
            )
            if (res.rowcount or 0) != 1:  # type: ignore[attr-defined]
                await session.rollback()
                raise StaleLeaseError(f"Lost fencing token {job.fencing_token} for job {job.id}")

            await session.execute(
                text(
                    """
                    UPDATE public.job_idempotency_keys
                    SET status_snapshot = 'completed'
                    WHERE organization_id = :org_id
                      AND idempotency_key = :idem_key
                    """
                ),
                {"org_id": str(job.organization_id), "idem_key": job.idempotency_key},
            )
            await session.commit()

    async def fail_job(self, job: ClaimedJob, *, error_msg: str, retryable: bool = True) -> None:
        """Transition job to pending (full-jitter backoff) or dead under RLS."""
        is_dead = (not retryable) or (job.attempts >= job.max_attempts)
        updates_document = (
            is_dead and job.job_type in DOCUMENT_PIPELINE_JOB_TYPES and job.document_id is not None
        )
        new_status = "dead" if is_dead else "pending"
        if is_dead:
            next_run_at = datetime.now(UTC)
        else:
            cap = min(3600.0, 5.0 * (2 ** max(job.attempts - 1, 0)))
            delay = random.uniform(0.0, cap)  # noqa: S311
            next_run_at = datetime.now(UTC) + timedelta(seconds=delay)

        async with self.session_factory() as session:
            await set_tenant_context(session, job.organization_id)
            if updates_document:
                # Lock parent documents row before processing_jobs to match delete_document order
                await session.execute(
                    text(
                        """
                        SELECT 1
                        FROM public.documents
                        WHERE id = :doc_id
                          AND organization_id = :org_id
                        FOR UPDATE
                        """
                    ),
                    {"doc_id": str(job.document_id), "org_id": str(job.organization_id)},
                )
            res = await session.execute(
                text(
                    """
                    UPDATE public.processing_jobs
                    SET status = :new_status,
                        run_at = :run_at,
                        locked_by = NULL,
                        lease_expires_at = NULL,
                        last_error = :err,
                        updated_at = pg_catalog.now()
                    WHERE id = :job_id
                      AND locked_by = :worker_id
                      AND fencing_token = :token
                      AND status = 'running'
                    """
                ),
                {
                    "new_status": new_status,
                    "run_at": next_run_at,
                    "err": error_msg[:4000],
                    "job_id": job.id,
                    "worker_id": self.worker_id,
                    "token": job.fencing_token,
                },
            )
            if (res.rowcount or 0) == 1 and is_dead:  # type: ignore[attr-defined]
                await session.execute(
                    text(
                        """
                        UPDATE public.job_idempotency_keys
                        SET status_snapshot = 'dead'
                        WHERE organization_id = :org_id
                          AND idempotency_key = :idem_key
                        """
                    ),
                    {"org_id": str(job.organization_id), "idem_key": job.idempotency_key},
                )
                if updates_document:
                    await session.execute(
                        text(
                            """
                            UPDATE public.documents
                            SET status = 'failed'::public.document_status,
                                last_error = :err,
                                updated_at = pg_catalog.now()
                            WHERE id = :doc_id
                              AND organization_id = :org_id
                              AND deleted_at IS NULL
                              AND status NOT IN ('approved', 'validated', 'archived')
                            """
                        ),
                        {
                            "err": error_msg[:4000],
                            "doc_id": str(job.document_id),
                            "org_id": str(job.organization_id),
                        },
                    )
                logger.error(
                    "worker_job_dead",
                    job_id=job.id,
                    job_type=job.job_type,
                    document_id=str(job.document_id),
                    attempts=job.attempts,
                    error=error_msg[:500],
                )
            elif (res.rowcount or 0) == 1:  # type: ignore[attr-defined]
                logger.warning(
                    "worker_job_retry_scheduled",
                    job_id=job.id,
                    job_type=job.job_type,
                    document_id=str(job.document_id),
                    attempts=job.attempts,
                    max_attempts=job.max_attempts,
                    next_run_at=next_run_at.isoformat(),
                )
            await session.commit()

    async def park_job_for_deactivation(self, job: ClaimedJob) -> None:
        """Release a running job back to pending without burning attempts on org deactivation."""
        async with self.session_factory() as session:
            await set_tenant_context(session, job.organization_id)
            await session.execute(
                text(
                    """
                    UPDATE public.processing_jobs
                    SET status = 'pending',
                        locked_by = NULL,
                        lease_expires_at = NULL,
                        attempts = GREATEST(0, attempts - 1),
                        updated_at = pg_catalog.now()
                    WHERE id = :job_id
                      AND locked_by = :worker_id
                      AND fencing_token = :token
                      AND status = 'running'
                    """
                ),
                {
                    "job_id": job.id,
                    "worker_id": self.worker_id,
                    "token": job.fencing_token,
                },
            )
            await session.commit()

    async def _heartbeat_loop(
        self, job: ClaimedJob, work_task: asyncio.Task[None], cancel_state: dict[str, bool]
    ) -> None:
        interval = compute_worker_heartbeat_interval(self.lease_seconds)
        while True:
            await asyncio.sleep(interval)
            ok = await self.extend_lease(job)
            if not ok:
                logger.warning(
                    "worker_lease_lost",
                    job_id=job.id,
                    fencing_token=job.fencing_token,
                )
                if work_task.cancel():
                    cancel_state["lease_lost"] = True
                return

    async def _inspect_job_lease_state(self, job: ClaimedJob) -> str:
        """Classify why a job lost ownership: 'archived', 'org_deactivating', or 'stale'."""
        try:
            async with self.session_factory() as session:
                await set_tenant_context(session, job.organization_id)
                row = (
                    (
                        await session.execute(
                            text(
                                """
                                SELECT pj.status::text AS job_status,
                                       pj.last_error AS job_last_error,
                                       d.deleted_at AS doc_deleted_at,
                                       d.status::text AS doc_status,
                                       o.lifecycle_status AS org_lifecycle_status,
                                       o.lifecycle_generation AS org_lifecycle_generation,
                                       o.deactivated_at AS org_deactivated_at
                                FROM public.processing_jobs AS pj
                                LEFT JOIN public.documents AS d
                                  ON d.id = pj.document_id
                                 AND d.organization_id = pj.organization_id
                                JOIN public.organizations AS o
                                  ON o.id = pj.organization_id
                                WHERE pj.id = :job_id
                                  AND pj.organization_id = :org_id
                                """
                            ),
                            {"job_id": job.id, "org_id": str(job.organization_id)},
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                await session.rollback()
        except Exception:
            return "stale"

        if row is None:
            return "stale"
        if (
            job.job_type in DOCUMENT_PIPELINE_JOB_TYPES
            and row["job_status"] == "dead"
            and (row["doc_deleted_at"] is not None or row["doc_status"] == "archived")
            and "archived" in str(row["job_last_error"] or "").lower()
        ):
            return "archived"
        if (
            row["org_deactivated_at"] is not None
            or row["org_lifecycle_status"] != "active"
            or int(row["org_lifecycle_generation"]) != job.org_lifecycle_generation
        ):
            return "org_deactivating"
        return "stale"

    async def _log_stale_lease(self, job: ClaimedJob, exc: StaleLeaseError) -> None:
        """Inspect persisted state to distinguish archive cancellation from genuine lease loss."""
        cause = await self._inspect_job_lease_state(job)
        if cause == "archived":
            logger.info(
                "worker_job_cancelled_archived",
                job_id=job.id,
                job_type=job.job_type,
                document_id=str(job.document_id),
                fencing_token=job.fencing_token,
            )
            return

        logger.warning(
            "worker_job_stale_lease",
            job_id=job.id,
            job_type=job.job_type,
            document_id=str(job.document_id),
            fencing_token=job.fencing_token,
            error=str(exc),
        )

    async def _handle_heartbeat_lease_loss(self, job: ClaimedJob) -> None:
        """Handle expected heartbeat lease loss cleanly without crashing the worker loop."""
        cause = await self._inspect_job_lease_state(job)
        if cause == "archived":
            logger.info(
                "worker_job_cancelled_archived",
                job_id=job.id,
                job_type=job.job_type,
                document_id=str(job.document_id),
                fencing_token=job.fencing_token,
            )
            return
        if cause == "org_deactivating":
            with contextlib.suppress(Exception):
                await asyncio.shield(self.park_job_for_deactivation(job))
            logger.info(
                "worker_job_parked_org_deactivating",
                job_id=job.id,
                organization_id=str(job.organization_id),
            )
            return

        logger.warning(
            "worker_job_stale_lease",
            job_id=job.id,
            job_type=job.job_type,
            document_id=str(job.document_id),
            fencing_token=job.fencing_token,
            error="Heartbeat failed to extend job lease.",
        )

    async def _await_cancelled_handler(
        self, job: ClaimedJob, handler_task: asyncio.Task[None] | None
    ) -> None:
        """Cancel and await a child handler task, logging non-cancel cleanup exceptions."""
        if handler_task is None:
            return
        if not handler_task.done():
            handler_task.cancel()
        try:
            await handler_task
        except asyncio.CancelledError:
            return
        except Exception as exc:
            event = (
                "worker_handler_cleanup_failed"
                if handler_task.cancelling() > 0
                else "worker_job_failed_before_cancellation"
            )
            logger.warning(
                event,
                job_id=job.id,
                job_type=job.job_type,
                document_id=str(job.document_id),
                error_type=type(exc).__name__,
            )

    async def process_one(self, job: ClaimedJob) -> None:
        """Execute a single claimed job with heartbeat and fencing protection."""
        outer_task = asyncio.current_task()
        assert outer_task is not None
        cancel_state = {"lease_lost": False}
        handler = self.handlers.get(job.job_type)
        handler_task: asyncio.Task[None] | None = None
        hb: asyncio.Task[None] | None = None
        try:
            if handler is None:
                raise NonRetryableJobError(f"No handler registered for job_type={job.job_type!r}")

            async def _run_handler() -> None:
                await handler(job)

            handler_task = asyncio.create_task(_run_handler())
            hb = asyncio.create_task(self._heartbeat_loop(job, handler_task, cancel_state))
            try:
                await handler_task
            except Exception as exc:
                if handler_task.cancelling() == 0:
                    raise
                logger.warning(
                    "worker_handler_cleanup_failed",
                    job_id=job.id,
                    job_type=job.job_type,
                    document_id=str(job.document_id),
                    error_type=type(exc).__name__,
                )
                handler_task = None
                raise asyncio.CancelledError from exc
            await self.complete_job(job)
        except asyncio.CancelledError:
            await self._await_cancelled_handler(job, handler_task)
            if cancel_state["lease_lost"] and outer_task.cancelling() == 0:
                await self._handle_heartbeat_lease_loss(job)
                return
            if cancel_state["lease_lost"]:
                with contextlib.suppress(Exception):
                    await self._handle_heartbeat_lease_loss(job)
            raise
        except OrganizationDeactivatedError:
            logger.info(
                "worker_job_parked_org_deactivating",
                job_id=job.id,
                organization_id=str(job.organization_id),
            )
            await self.park_job_for_deactivation(job)
        except StaleOrgGenerationError as exc:
            logger.warning(
                "worker_job_rejected_stale_generation",
                job_id=job.id,
                organization_id=str(job.organization_id),
                job_generation=job.org_lifecycle_generation,
            )
            await self.fail_job(job, error_msg=str(exc), retryable=False)
        except StaleLeaseError as exc:
            await self._log_stale_lease(job, exc)
        except NonRetryableJobError as exc:
            logger.error(
                "worker_job_failed_nonretryable",
                job_id=job.id,
                job_type=job.job_type,
                document_id=str(job.document_id),
                attempts=job.attempts,
                error=str(exc),
            )
            await self.fail_job(job, error_msg=str(exc), retryable=False)
        except Exception as exc:
            logger.exception(
                "worker_job_failed",
                job_id=job.id,
                job_type=job.job_type,
                document_id=str(job.document_id),
                attempts=job.attempts,
                max_attempts=job.max_attempts,
                error=f"{type(exc).__name__}: {exc}",
            )
            await self.fail_job(job, error_msg=f"{type(exc).__name__}: {exc}", retryable=True)
        finally:
            if hb is not None:
                hb.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hb
            if handler_task is not None and not handler_task.done():
                await self._await_cancelled_handler(job, handler_task)

    async def run_maintenance(self) -> None:
        """Run reaper, upload-intent storage reconciler, and retention cleanup."""
        async with self.session_factory() as session:
            for stage, coro_fn in (
                ("reap_expired_leases", lambda: run_reaper_cycle(session)),
                (
                    "reconcile_upload_intents",
                    lambda: reconcile_expired_upload_intents(
                        session,
                        worker_id=self.worker_id,
                        delete_object=self.delete_object,
                    ),
                ),
                ("retention_cleanup", lambda: run_retention_cleanup(session)),
            ):
                try:
                    await coro_fn()
                except Exception:
                    await session.rollback()
                    logger.exception(
                        "worker_maintenance_failed",
                        stage=stage,
                        worker_id=self.worker_id,
                    )
                    raise

    async def run_once(self, *, include_maintenance: bool = True) -> int:
        """Claim and execute up to max_concurrent_jobs concurrently. Returns claimed count."""
        if include_maintenance:
            await self.run_maintenance()

        jobs = await self.claim_batch(batch_size=self.max_concurrent_jobs)
        if not jobs:
            return 0

        if len(jobs) == 1:
            await self.process_one(jobs[0])
        else:
            results = await asyncio.gather(
                *(self.process_one(j) for j in jobs),
                return_exceptions=True,
            )
            for job, result in zip(jobs, results, strict=True):
                if isinstance(result, Exception) and not isinstance(result, StaleLeaseError):
                    logger.warning("worker_job_exception", job_id=job.id, error=str(result))
        return len(jobs)


async def run_worker_forever(
    settings: Settings | None = None,
    *,
    handlers: dict[str, JobHandler] | None = None,
    delete_object: DeleteObjectFn | None = None,
    stop_event: asyncio.Event | None = None,
) -> None:
    cfg = settings or get_settings()
    configure_logging(debug=cfg.debug)
    import_all_models()
    db_url = cfg.worker_database_url or cfg.database_url
    engine = build_engine(
        db_url,
        pool_size=max(2, cfg.worker_max_concurrent_jobs + 1),
        max_overflow=2,
    )
    factory = build_session_factory(engine)
    storage = get_storage_backend(cfg)
    worker = JobWorker(
        factory,
        worker_id=cfg.worker_id,
        lease_seconds=cfg.worker_lease_seconds,
        execution_lease_ttl_seconds=cfg.org_execution_lease_ttl_seconds,
        poll_interval=cfg.worker_poll_interval_seconds,
        max_concurrent_jobs=cfg.worker_max_concurrent_jobs,
        handlers=handlers,
        delete_object=delete_object or storage.delete,
    )
    if handlers is None:
        from app.ai.providers import get_ai_provider
        from app.extraction.worker_handler import handle_classify_extract
        from app.parsing.worker_handler import handle_parse_document
        from app.rag.worker_handler import handle_index_document
        from app.workflows.service import WorkflowService

        ai_provider = get_ai_provider(cfg)
        worker.register_handler(
            "parse_document",
            lambda job: handle_parse_document(
                job,
                session_factory=factory,
                storage=storage,
                execution_lease_ttl_seconds=cfg.org_execution_lease_ttl_seconds,
            ),
        )
        worker.register_handler(
            "classify_extract",
            lambda job: handle_classify_extract(
                job, session_factory=factory, ai_provider=ai_provider, settings=cfg
            ),
        )
        worker.register_handler(
            "index_document",
            lambda job: handle_index_document(
                job,
                session_factory=factory,
                ai_provider=ai_provider,
                execution_lease_ttl_seconds=cfg.org_execution_lease_ttl_seconds,
            ),
        )
        worker.register_handler(
            "deliver_webhook",
            lambda job: WorkflowService.execute_webhook_delivery_job(
                job, session_factory=factory, settings=cfg
            ),
        )
        worker.register_handler(
            "dispatch_workflow_event",
            lambda job: WorkflowService.execute_workflow_dispatch_job(
                job, session_factory=factory, settings=cfg
            ),
        )
    effective_stop = stop_event or asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_loop_signals: list[signal.Signals] = []
    previous_signal_handlers: dict[signal.Signals, Any] = {}

    if threading.current_thread() is threading.main_thread():
        for sig_name in ("SIGTERM", "SIGINT"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                loop.add_signal_handler(sig, effective_stop.set)
                installed_loop_signals.append(sig)
            except (NotImplementedError, RuntimeError):
                prev = signal.getsignal(sig)
                previous_signal_handlers[sig] = prev

                def _on_signal(_signum: int, _frame: Any, *, _prev: Any = prev) -> None:
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(effective_stop.set)
                    if callable(_prev) and _signum == signal.SIGINT:
                        _prev(_signum, _frame)

                with contextlib.suppress(ValueError, OSError):
                    signal.signal(sig, _on_signal)

    logger.info(
        "worker_started",
        worker_id=cfg.worker_id,
        max_concurrent_jobs=cfg.worker_max_concurrent_jobs,
    )
    last_maintenance = 0.0
    consecutive_errors = 0
    try:
        while not effective_stop.is_set():
            now = time.monotonic()
            if (now - last_maintenance) >= cfg.worker_reaper_interval_seconds:
                try:
                    await worker.run_maintenance()
                except Exception:
                    logger.exception("worker_maintenance_cycle_failed", worker_id=cfg.worker_id)
                finally:
                    last_maintenance = time.monotonic()
            try:
                processed = await worker.run_once(include_maintenance=False)
                consecutive_errors = 0
            except Exception as exc:
                consecutive_errors += 1
                backoff = min(
                    30.0,
                    max(0.05, cfg.worker_poll_interval_seconds)
                    * (2 ** min(consecutive_errors - 1, 4)),
                )
                logger.warning(
                    "worker_loop_transient_error",
                    worker_id=cfg.worker_id,
                    error_type=type(exc).__name__,
                    error=str(exc)[:500],
                    consecutive_errors=consecutive_errors,
                    backoff_seconds=backoff,
                )
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(effective_stop.wait(), timeout=backoff)
                continue

            if processed == 0 and not effective_stop.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        effective_stop.wait(), timeout=cfg.worker_poll_interval_seconds
                    )
    finally:
        for sig in installed_loop_signals:
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(sig)
        for sig, prev in previous_signal_handlers.items():
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, prev)
        logger.info("worker_stopped", worker_id=cfg.worker_id)
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run_worker_forever())
