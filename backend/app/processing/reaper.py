"""Stuck-job and stuck-upload-intent reaper executing via SECURITY DEFINER functions."""

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger("docucentral.reaper")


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
