"""Overview dashboard endpoint with live progress, sessions, disk, timezone, and encryption status."""

from __future__ import annotations

from datetime import datetime, timezone
import shutil
from typing import Any

from fastapi import APIRouter, Depends, Request

from ..auth import require_auth

router = APIRouter(prefix="/api", tags=["overview"])


@router.get("/overview")
async def get_overview(
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    engine = request.app.state.engine
    scheduler = request.app.state.scheduler
    limiter = request.app.state.limiter

    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(settings.tz)

    jobs = db.list_jobs(settings.download_dir)
    for j in jobs:
        j.is_running = engine.locks.is_running(j.id)
        j.next_run_at = scheduler.get_next_run_iso(j.id)

    try:
        settings.download_dir.mkdir(parents=True, exist_ok=True)
        disk_remaining_bytes: int | None = int(shutil.disk_usage(settings.download_dir).free)
    except OSError:
        disk_remaining_bytes = None

    active_sessions = limiter.all_active_counts()
    return {
        "stats": db.get_overview_stats(),
        "active_runs": engine.locks.list_active(),
        "active_sessions": active_sessions,
        "active_sessions_total": sum(active_sessions.values()),
        "server_time": {
            "utc": now_utc.isoformat(),
            "local": now_local.isoformat(),
            "timezone": settings.tz_name,
        },
        "disk_remaining_bytes": disk_remaining_bytes,
        "credential_encryption_enabled": bool(db.cipher.enabled),
        "download_dir": str(settings.download_dir),
        "allowed_download_roots": [str(p) for p in settings.allowed_download_roots],
        "is_container": settings.is_container,
        "jobs": [j.model_dump() for j in jobs],
        "recent_runs": db.list_job_runs(limit=15),
    }
