"""Read-only transfer snapshot endpoint: active downloads, real queued files, paused jobs, recent completions."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from ..auth import require_auth

router = APIRouter(prefix="/api", tags=["transfers"])


@router.get("/transfers")
async def get_transfers(
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    engine = request.app.state.engine
    return engine.transfers_snapshot()
