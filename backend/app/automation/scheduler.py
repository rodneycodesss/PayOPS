import asyncio
import logging
from typing import Optional
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.automation.queue_service import JobQueueService
from app.automation.registry import get_structured_logger, log_structured
from app.core.config import settings
from app.core.database import AsyncSessionLocal


_scheduler: Optional[AsyncIOScheduler] = None
_tick_lock = asyncio.Lock()


async def run_scheduler_tick() -> None:
    """
    Executes one APScheduler fallback tick under a per-process asyncio lock.
    Database leases & FOR UPDATE SKIP LOCKED prevent overlap with external cron ticks.
    """
    if _tick_lock.locked():
        return

    logger = get_structured_logger()
    async with _tick_lock:
        try:
            async with AsyncSessionLocal() as db:
                summary = await JobQueueService.tick(
                    db=db,
                    trigger_source="APSCHEDULER",
                )
                if summary["schedules_dispatched"] or summary["jobs_claimed"]:
                    log_structured(logger, logging.INFO, "apscheduler_tick_completed", **summary)
        except Exception as exc:
            log_structured(logger, logging.ERROR, "apscheduler_tick_error", error=str(exc))


def start_scheduler() -> Optional[AsyncIOScheduler]:
    """Starts the in-process APScheduler fallback if enabled outside test mode."""
    global _scheduler
    if not settings.SCHEDULER_ENABLED or settings.APP_ENV == "test":
        return None

    if _scheduler is not None and _scheduler.running:
        return _scheduler

    scheduler = AsyncIOScheduler(timezone="UTC")
    interval_sec = max(10, int(settings.SCHEDULER_TICK_SECONDS))
    scheduler.add_job(
        run_scheduler_tick,
        trigger=IntervalTrigger(seconds=interval_sec),
        id="payops_native_queue_tick",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    _scheduler = scheduler
    log_structured(
        get_structured_logger(),
        logging.INFO,
        "apscheduler_started",
        interval_seconds=interval_sec,
    )
    return _scheduler


def stop_scheduler() -> None:
    """Cleanly shuts down APScheduler on application exit."""
    global _scheduler
    if _scheduler is not None:
        try:
            if _scheduler.running:
                _scheduler.shutdown(wait=False)
        except Exception:
            pass
        _scheduler = None
