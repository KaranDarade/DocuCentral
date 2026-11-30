"""Standalone background worker process (docucentral_worker role)."""

import asyncio
import contextlib
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.core.database import build_engine, build_session_factory, set_tenant_context
from app.processing.reaper import run_reaper_cycle

logger = structlog.get_logger("docucentral.worker")


class StaleLeaseError(RuntimeError):
    """Raised when a worker loses its fencing token / lease mid-execution."""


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


JobHandler = Callable[[ClaimedJob], Awaitable[None]]


async def _noop_handler(job: ClaimedJob) -> None:
    """Default Phase 1 handler for foundation queue verification."""
    logger.info("job_executed_noop", job_id=job.id, job_type=job.job_type)


class JobWorker:
    """Polls public.claim_next_jobs() and executes jobs with leases and fencing tokens."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        worker_id: str,
        lease_seconds: int = 120,
        poll_interval: float = 5.0,
        handlers: dict[str, JobHandler] | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self.poll_interval = poll_interval
        self.handlers = handlers or {}

    async def claim_batch(self, batch_size: int = 1) -> list[ClaimedJob]:
        """Claim pending jobs via SECURITY DEFINER public.claim_next_jobs()."""
        async with self.session_factory() as session:
            rows = (
                (
                    await session.execute(
                        text(
                            "SELECT id, organization_id, document_id, document_ver, "
                            "job_type, idempotency_key, payload, attempts, "
                            "max_attempts, fencing_token "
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
                )
                for r in rows
            ]

    async def extend_lease(self, job: ClaimedJob) -> bool:
        """Extend lease under tenant RLS guarded by fencing_token."""
        async with self.session_factory() as session:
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
            await session.commit()
            return (res.rowcount or 0) == 1  # type: ignore[attr-defined]

    async def complete_job(self, job: ClaimedJob) -> None:
        """Atomically mark job completed and update idempotency tombstone under RLS."""
        async with self.session_factory() as session:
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
        new_status = "dead" if is_dead else "pending"
        if is_dead:
            next_run_at = datetime.now(UTC)
        else:
            cap = min(3600.0, 5.0 * (2 ** max(job.attempts - 1, 0)))
            delay = random.uniform(0.0, cap)  # noqa: S311
            next_run_at = datetime.now(UTC) + timedelta(seconds=delay)

        async with self.session_factory() as session:
            await set_tenant_context(session, job.organization_id)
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
            await session.commit()

    async def _heartbeat_loop(self, job: ClaimedJob, work_task: asyncio.Task[None]) -> None:
        interval = max(5.0, self.lease_seconds / 3.0)
        while True:
            await asyncio.sleep(interval)
            ok = await self.extend_lease(job)
            if not ok:
                logger.warning(
                    "worker_lease_lost",
                    job_id=job.id,
                    fencing_token=job.fencing_token,
                )
                work_task.cancel()
                return

    async def process_one(self, job: ClaimedJob) -> None:
        """Execute a single claimed job with heartbeat and fencing protection."""
        work_task = asyncio.current_task()
        assert work_task is not None
        hb = asyncio.create_task(self._heartbeat_loop(job, work_task))
        handler = self.handlers.get(job.job_type, _noop_handler)
        try:
            await handler(job)
            await self.complete_job(job)
        except (asyncio.CancelledError, StaleLeaseError):
            raise
        except Exception as exc:
            await self.fail_job(job, error_msg=f"{type(exc).__name__}: {exc}", retryable=True)
        finally:
            hb.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb

    async def run_once(self) -> int:
        """Claim and process up to 1 job and run a reaper sweep. Returns processed count."""
        async with self.session_factory() as session:
            await run_reaper_cycle(session)

        jobs = await self.claim_batch(batch_size=1)
        for job in jobs:
            await self.process_one(job)
        return len(jobs)


async def run_worker_forever(settings: Settings | None = None) -> None:
    cfg = settings or get_settings()
    db_url = cfg.worker_database_url or cfg.database_url
    engine = build_engine(db_url, pool_size=2, max_overflow=2)
    factory = build_session_factory(engine)
    worker = JobWorker(
        factory,
        worker_id=cfg.worker_id,
        lease_seconds=cfg.worker_lease_seconds,
        poll_interval=cfg.worker_poll_interval_seconds,
    )
    logger.info("worker_started", worker_id=cfg.worker_id)
    try:
        while True:
            processed = await worker.run_once()
            if processed == 0:
                await asyncio.sleep(cfg.worker_poll_interval_seconds)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run_worker_forever())
