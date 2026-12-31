"""Execution history, persisted log queries, real-time SSE log stream, and log file download endpoints."""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, StreamingResponse

from ..auth import require_auth
from ..logging_setup import log_broadcaster

router = APIRouter(prefix="/api", tags=["logs"])


@router.get("/runs")
async def list_runs(
    request: Request,
    job_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=300),
    _user: str = Depends(require_auth),
) -> list[dict[str, Any]]:
    db = request.app.state.db
    return db.list_job_runs(job_id=job_id, limit=limit)


@router.get("/logs")
async def query_logs(
    request: Request,
    job_id: str | None = Query(default=None),
    rule_id: str | None = Query(default=None),
    run_id: str | None = Query(default=None),
    level: str | None = Query(default=None),
    search: str | None = Query(default=None),
    limit: int = Query(default=250, ge=1, le=2000),
    _user: str = Depends(require_auth),
) -> list[dict[str, Any]]:
    db = request.app.state.db
    return db.query_logs(
        job_id=job_id,
        rule_id=rule_id,
        run_id=run_id,
        level=level,
        search=search,
        limit=limit,
    )


def _matches_filter(
    entry: dict[str, Any],
    *,
    job_id: str | None,
    rule_id: str | None,
    run_id: str | None,
    level: str | None,
) -> bool:
    if job_id and entry.get("job_id") != job_id:
        return False
    if rule_id and entry.get("rule_id") != rule_id:
        return False
    if run_id and entry.get("run_id") != run_id:
        return False
    if level:
        target = level.strip().upper()
        if target == "WARN":
            target = "WARNING"
        if entry.get("level") != target:
            return False
    return True


@router.get("/logs/stream")
async def stream_logs_sse(
    request: Request,
    job_id: str | None = Query(default=None),
    rule_id: str | None = Query(default=None),
    run_id: str | None = Query(default=None),
    level: str | None = Query(default=None),
    _user: str = Depends(require_auth),
) -> StreamingResponse:
    queue, unsubscribe = log_broadcaster.subscribe()

    async def _event_gen() -> AsyncIterator[str]:
        try:
            yield ": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    entry = await asyncio.wait_for(queue.get(), timeout=15.0)
                    if _matches_filter(
                        entry,
                        job_id=job_id,
                        rule_id=rule_id,
                        run_id=run_id,
                        level=level,
                    ):
                        payload = json.dumps(entry, ensure_ascii=False)
                        yield f"data: {payload}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            unsubscribe()

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/logs/download")
async def download_log_file(
    request: Request,
    _user: str = Depends(require_auth),
) -> FileResponse:
    settings = request.app.state.settings
    if not settings.log_file.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Log file does not exist yet at {settings.log_file}",
        )
    return FileResponse(
        path=settings.log_file,
        filename=settings.log_file.name,
        media_type="text/plain; charset=utf-8",
    )
