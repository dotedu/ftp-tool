"""Notifier channel CRUD and connectivity test APIs."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from ..auth import require_auth
from ..models import MASKED_SECRET, NotifierPayload
from ..notifiers.base import (
    NotifierConfigError,
    NotifierDeliveryError,
    RegistryError,
)

router = APIRouter(prefix="/api", tags=["notifiers"])


class AdhocNotifierTestRequest(BaseModel):
    existing_id: str | None = None
    notifier: NotifierPayload


def _secret_fields(request: Request, channel_type: str) -> tuple[str, ...]:
    registry = request.app.state.registries.notifiers
    try:
        return registry.get(channel_type).capability.secret_fields
    except RegistryError:
        return ()


def _validate_channel(request: Request, channel_type: str) -> None:
    registry = request.app.state.registries.notifiers
    try:
        registry.get(channel_type)
    except RegistryError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/notifiers")
async def list_notifiers(
    request: Request,
    _user: str = Depends(require_auth),
) -> list[dict[str, Any]]:
    db = request.app.state.db
    rows = db.list_notifier_rows_raw()
    return [
        db.to_notifier_response(row, _secret_fields(request, row["channel_type"]))
        for row in rows
    ]


@router.post("/notifiers", status_code=status.HTTP_201_CREATED)
async def create_notifier(
    payload: NotifierPayload,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    _validate_channel(request, payload.channel_type)
    db = request.app.state.db
    secret_fields = _secret_fields(request, payload.channel_type)
    try:
        row = db.create_notifier(payload, secret_fields)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return db.to_notifier_response(row, secret_fields)


@router.put("/notifiers/{notifier_id}")
async def update_notifier(
    notifier_id: str,
    payload: NotifierPayload,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    _validate_channel(request, payload.channel_type)
    db = request.app.state.db
    secret_fields = _secret_fields(request, payload.channel_type)
    try:
        row = db.update_notifier(notifier_id, payload, secret_fields)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return db.to_notifier_response(row, _secret_fields(request, row["channel_type"]))


@router.delete("/notifiers/{notifier_id}")
async def delete_notifier(
    notifier_id: str,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    db = request.app.state.db
    try:
        db.delete_notifier(notifier_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return {"deleted": True}


@router.post("/notifiers/{notifier_id}/test")
async def test_saved_notifier(
    notifier_id: str,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    db = request.app.state.db
    dispatcher = request.app.state.notifier
    row = db.get_notifier_row_raw(notifier_id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notifier not found")
    channel_type = row["channel_type"]
    try:
        plugin = request.app.state.registries.notifiers.get(channel_type)
        config = db.decrypt_notifier_config(row, plugin.capability.secret_fields)
        event = dispatcher.send_test(
            channel_type=channel_type,
            config=config,
            proxy_policy=row.get("proxy_policy") or "auto",
        )
        return {
            "ok": True,
            "channel_type": channel_type,
            "event_type": event.event_type,
            "message": "test notification delivered",
        }
    except RegistryError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except (NotifierConfigError, NotifierDeliveryError, ValueError) as exc:
        return {
            "ok": False,
            "channel_type": channel_type,
            "message": str(exc),
        }
    except Exception as exc:
        return {
            "ok": False,
            "channel_type": channel_type,
            "message": str(exc),
        }


@router.post("/notifiers/test")
async def test_adhoc_notifier(
    req: AdhocNotifierTestRequest,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    db = request.app.state.db
    dispatcher = request.app.state.notifier
    payload = req.notifier
    _validate_channel(request, payload.channel_type)
    plugin = request.app.state.registries.notifiers.get(payload.channel_type)
    secret_fields = plugin.capability.secret_fields
    merged_config: dict[str, Any] = {}
    existing_cfg: dict[str, Any] = {}
    if req.existing_id:
        existing = db.get_notifier_row_raw(req.existing_id)
        if existing:
            existing_cfg = db.decrypt_notifier_config(
                existing,
                request.app.state.registries.notifiers.get(
                    existing["channel_type"]
                ).capability.secret_fields
                if request.app.state.registries.notifiers.has(existing["channel_type"])
                else (),
            )
    for key, val in payload.config.items():
        if key in secret_fields:
            if val is None or val == MASKED_SECRET:
                if existing_cfg.get(key):
                    merged_config[key] = existing_cfg[key]
            elif val == "":
                continue
            else:
                merged_config[key] = val
        else:
            merged_config[key] = val
    try:
        event = dispatcher.send_test(
            channel_type=payload.channel_type,
            config=merged_config,
            proxy_policy=payload.proxy_policy,
        )
        return {
            "ok": True,
            "channel_type": payload.channel_type,
            "event_type": event.event_type,
            "message": "test notification delivered",
        }
    except (NotifierConfigError, NotifierDeliveryError, ValueError) as exc:
        return {
            "ok": False,
            "channel_type": payload.channel_type,
            "message": str(exc),
        }
    except Exception as exc:
        return {
            "ok": False,
            "channel_type": payload.channel_type,
            "message": str(exc),
        }
