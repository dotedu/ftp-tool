"""Cron job scheduler powered by APScheduler + croniter schedule validation and preview."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from croniter import croniter

from .db import Database
from .engine import JobAlreadyRunningError, SyncEngine
from .settings import Settings

logger = logging.getLogger("fileflow.scheduler")


def validate_and_preview_cron(
    expr: str,
    tz: ZoneInfo,
    *,
    count: int = 5,
    base_time: datetime | None = None,
) -> list[dict[str, str]]:
    """
    Validate a standard 5-field Cron expression and return the next `count` fire times
    in both configured local timezone and UTC.
    """
    clean = expr.strip()
    parts = clean.split()
    if len(parts) != 5:
        raise ValueError("Cron expression must have 5 fields: 'minute hour day month day_of_week'")
    if not croniter.is_valid(clean):
        raise ValueError(f"Invalid Cron expression: {expr!r}")

    # Also verify APScheduler CronTrigger compatibility
    CronTrigger.from_crontab(clean, timezone=tz)

    now_local = (base_time or datetime.now(timezone.utc)).astimezone(tz)
    itr = croniter(clean, now_local)
    previews: list[dict[str, str]] = []
    for _ in range(count):
        nxt_local: datetime = itr.get_next(datetime)
        if nxt_local.tzinfo is None:
            nxt_local = nxt_local.replace(tzinfo=tz)
        nxt_utc = nxt_local.astimezone(timezone.utc)
        previews.append(
            {
                "local": nxt_local.isoformat(),
                "utc": nxt_utc.isoformat(),
            }
        )
    return previews


class JobSchedulerManager:
    """Manages independent Cron triggers per Job and bridges execution onto worker threads."""

    def __init__(self, db: Database, engine: SyncEngine, settings: Settings) -> None:
        self.db = db
        self.engine = engine
        self.settings = settings
        self._scheduler = AsyncIOScheduler(
            timezone=settings.tz,
            job_defaults={
                "coalesce": True,
                "max_instances": 1,
                "misfire_grace_time": 120,
            },
        )
        self._started = False
        self._startup_jobs_triggered = False

    def start(self) -> None:
        if not self._started:
            self._scheduler.start()
            self._started = True
            self.reload_all_jobs()
            self.trigger_startup_jobs()

    def trigger_startup_jobs(self) -> None:
        """Trigger run_on_startup jobs once on the first scheduler start."""
        if not self._started or self._startup_jobs_triggered:
            return
        self._startup_jobs_triggered = True
        triggered = 0
        for job in self.db.list_jobs(self.settings.download_dir):
            if not (job.enabled and job.run_on_startup):
                continue
            try:
                self.engine.trigger_async_run(job.id, trigger_type="startup")
                triggered += 1
            except JobAlreadyRunningError:
                logger.info("Startup run skipped for job '%s': already running", job.name)
            except Exception as exc:
                logger.error("Failed to trigger startup run for job '%s': %s", job.name, exc)
        if triggered:
            logger.info("Startup runs triggered: %d job(s)", triggered)

    def shutdown(self) -> None:
        if self._started:
            self._scheduler.shutdown(wait=False)
            self._started = False

    async def _run_scheduled_job(self, job_id: str) -> None:
        await asyncio.to_thread(self.engine.cleanup_orphan_parts)
        await asyncio.to_thread(
            self.engine.execute_job,
            job_id,
            trigger_type="schedule",
        )

    def reload_all_jobs(self) -> None:
        if not self._started:
            return
        self._scheduler.remove_all_jobs()
        try:
            self.engine.cleanup_orphan_parts()
        except Exception as exc:
            logger.warning("Orphan .part cleanup failed: %s", exc)
        jobs = self.db.list_jobs(self.settings.download_dir)
        scheduled_count = 0
        for job in jobs:
            if not job.enabled:
                continue
            try:
                trigger = CronTrigger.from_crontab(job.schedule, timezone=self.settings.tz)
                self._scheduler.add_job(
                    self._run_scheduled_job,
                    trigger=trigger,
                    args=[job.id],
                    id=job.id,
                    name=job.name,
                    replace_existing=True,
                )
                scheduled_count += 1
            except Exception as exc:
                logger.error("Failed to schedule job '%s' (cron=%r): %s", job.name, job.schedule, exc)
        logger.info("Scheduler synchronized: %d active job(s) scheduled", scheduled_count)

    def sync_single_job(self, job_id: str) -> None:
        if not self._started:
            return
        existing_sched = self._scheduler.get_job(job_id)
        if existing_sched is not None:
            self._scheduler.remove_job(job_id)

        job = self.db.get_job(job_id, self.settings.download_dir)
        if job and job.enabled:
            trigger = CronTrigger.from_crontab(job.schedule, timezone=self.settings.tz)
            self._scheduler.add_job(
                self._run_scheduled_job,
                trigger=trigger,
                args=[job.id],
                id=job.id,
                name=job.name,
                replace_existing=True,
            )

    def remove_job(self, job_id: str) -> None:
        if not self._started:
            return
        if self._scheduler.get_job(job_id) is not None:
            self._scheduler.remove_job(job_id)

    def get_next_run_iso(self, job_id: str) -> str | None:
        if not self._started:
            return None
        sched_job = self._scheduler.get_job(job_id)
        if sched_job is None or sched_job.next_run_time is None:
            return None
        return sched_job.next_run_time.astimezone(timezone.utc).isoformat()
