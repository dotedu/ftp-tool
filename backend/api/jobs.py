"""Job and DirectoryRule CRUD, cron preview, dry-run preview, run/cancel, and dedup reset APIs."""

from __future__ import annotations

import asyncio
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from ..auth import require_auth
from ..dialers.base import RegistryError
from ..engine import JobAlreadyRunningError, JobPausedError
from ..filters import check_time_window
from ..models import DirectoryRulePayload, JobPayload, JobResponse, RulePreviewResult
from ..scheduler import validate_and_preview_cron
from ..transports.base import HostKeyVerificationError, RemoteConnectionError

router = APIRouter(prefix="/api", tags=["jobs"])


class JobToggleRequest(BaseModel):
    enabled: bool


class CronPreviewRequest(BaseModel):
    schedule: str
    count: int = 5


class AdhocRulePreviewRequest(BaseModel):
    connection_ref: str
    job_id: str | None = None
    job_name: str = "rule-preview"
    target_root: str | None = None
    rule: DirectoryRulePayload


def _validate_job_semantics(payload: JobPayload, tz: ZoneInfo, settings: Any = None) -> None:
    validate_and_preview_cron(payload.schedule, tz, count=1)
    for r in payload.directory_rules:
        check_time_window(0, r.time_filter, default_tz=tz)
    if settings is not None:
        settings.download_path_policy().validate_job(
            payload.target_root, payload.directory_rules
        )


def _enrich_job(job: JobResponse, request: Request) -> JobResponse:
    engine = request.app.state.engine
    scheduler = request.app.state.scheduler
    job.is_running = engine.locks.is_running(job.id)
    job.next_run_at = scheduler.get_next_run_iso(job.id)
    return job


@router.get("/jobs", response_model=list[JobResponse])
async def list_jobs(
    request: Request,
    _user: str = Depends(require_auth),
) -> list[JobResponse]:
    db = request.app.state.db
    settings = request.app.state.settings
    jobs = db.list_jobs(settings.download_dir)
    return [_enrich_job(j, request) for j in jobs]


@router.get("/jobs/{job_id}", response_model=JobResponse)
async def get_job(
    job_id: str,
    request: Request,
    _user: str = Depends(require_auth),
) -> JobResponse:
    db = request.app.state.db
    settings = request.app.state.settings
    job = db.get_job(job_id, settings.download_dir)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    return _enrich_job(job, request)


@router.post("/jobs", response_model=JobResponse, status_code=status.HTTP_201_CREATED)
async def create_job(
    payload: JobPayload,
    request: Request,
    _user: str = Depends(require_auth),
) -> JobResponse:
    db = request.app.state.db
    settings = request.app.state.settings
    scheduler = request.app.state.scheduler
    try:
        _validate_job_semantics(payload, settings.tz, settings)
        job = db.create_job(payload, settings.download_dir)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    scheduler.sync_single_job(job.id)
    return _enrich_job(job, request)


@router.put("/jobs/{job_id}", response_model=JobResponse)
async def update_job(
    job_id: str,
    payload: JobPayload,
    request: Request,
    _user: str = Depends(require_auth),
) -> JobResponse:
    db = request.app.state.db
    settings = request.app.state.settings
    scheduler = request.app.state.scheduler
    try:
        _validate_job_semantics(payload, settings.tz, settings)
        job = db.update_job(job_id, payload, settings.download_dir)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    scheduler.sync_single_job(job.id)
    return _enrich_job(job, request)


@router.delete("/jobs/{job_id}")
async def delete_job(
    job_id: str,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    engine = request.app.state.engine
    scheduler = request.app.state.scheduler

    job = db.get_job(job_id, settings.download_dir)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    if engine.locks.is_running(job.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete a job while it is currently running",
        )

    scheduler.remove_job(job.id)
    db.delete_job(job.id, settings.download_dir)
    return {"deleted": True}


@router.post("/jobs/{job_id}/toggle", response_model=JobResponse)
async def toggle_job(
    job_id: str,
    req: JobToggleRequest,
    request: Request,
    _user: str = Depends(require_auth),
) -> JobResponse:
    db = request.app.state.db
    settings = request.app.state.settings
    scheduler = request.app.state.scheduler
    try:
        job = db.set_job_enabled(job_id, req.enabled, settings.download_dir)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    scheduler.sync_single_job(job.id)
    return _enrich_job(job, request)


@router.post("/jobs/{job_id}/run")
async def run_job_now(
    job_id: str,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    engine = request.app.state.engine
    try:
        return engine.trigger_async_run(job_id, trigger_type="manual_job")
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except (JobAlreadyRunningError, JobPausedError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(
    job_id: str,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    engine = request.app.state.engine
    try:
        result = engine.cancel_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Job is not running")
    return result


@router.post("/jobs/{job_id}/pause")
async def pause_job(
    job_id: str,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    engine = request.app.state.engine
    try:
        result = engine.pause_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Job is not running")
    return result


@router.post("/jobs/{job_id}/resume")
async def resume_job(
    job_id: str,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    engine = request.app.state.engine
    try:
        return engine.resume_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except (JobAlreadyRunningError, JobPausedError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/jobs/{job_id}/rules/{rule_id}/run")
async def run_single_rule_now(
    job_id: str,
    rule_id: str,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    engine = request.app.state.engine
    try:
        return engine.trigger_async_run(
            job_id,
            trigger_type="manual_rule",
            only_rule_id=rule_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except (JobAlreadyRunningError, JobPausedError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/jobs/{job_id}/rules/{rule_id}/preview", response_model=RulePreviewResult)
async def preview_saved_rule(
    job_id: str,
    rule_id: str,
    request: Request,
    _user: str = Depends(require_auth),
) -> RulePreviewResult:
    db = request.app.state.db
    settings = request.app.state.settings
    engine = request.app.state.engine

    job = db.get_job(job_id, settings.download_dir)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    conn_row = db.get_connection_row(job.connection_id)
    if not conn_row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found")
    matched = [r for r in job.directory_rules if r.id == rule_id or r.name == rule_id]
    if not matched:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule not found")

    try:
        return await asyncio.to_thread(
            engine.preview_rule,
            conn_row=conn_row,
            job_id=job.id,
            job_name=job.name,
            target_root=engine._effective_target_root(job),
            rule=matched[0],
        )
    except (HostKeyVerificationError, RemoteConnectionError, ValueError, RegistryError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/jobs/preview-rule", response_model=RulePreviewResult)
async def preview_draft_rule(
    req: AdhocRulePreviewRequest,
    request: Request,
    _user: str = Depends(require_auth),
) -> RulePreviewResult:
    engine = request.app.state.engine
    settings = request.app.state.settings
    try:
        check_time_window(0, req.rule.time_filter, default_tz=settings.tz)
        return await asyncio.to_thread(
            engine.preview_adhoc_rule,
            connection_ref=req.connection_ref,
            rule_payload=req.rule,
            job_id=req.job_id,
            job_name=req.job_name,
            target_root_override=req.target_root,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (HostKeyVerificationError, RemoteConnectionError, ValueError, RegistryError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/jobs/{job_id}/rules/{rule_id}/dedup")
async def reset_rule_deduplication(
    job_id: str,
    rule_id: str,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings
    job = db.get_job(job_id, settings.download_dir)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    matched = [r for r in job.directory_rules if r.id == rule_id or r.name == rule_id]
    if not matched:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule not found")

    cleared = db.reset_rule_dedup(job.id, matched[0].id)
    return {
        "job_id": job.id,
        "rule_id": matched[0].id,
        "rule_name": matched[0].name,
        "cleared_records": cleared,
    }


@router.post("/jobs/preview-cron")
async def preview_cron(
    req: CronPreviewRequest,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    settings = request.app.state.settings
    try:
        runs = validate_and_preview_cron(
            req.schedule,
            settings.tz,
            count=min(max(req.count, 1), 10),
        )
        return {
            "valid": True,
            "timezone": settings.tz_name,
            "next_runs": runs,
        }
    except Exception as exc:
        return {
            "valid": False,
            "timezone": settings.tz_name,
            "error": str(exc),
            "next_runs": [],
        }
