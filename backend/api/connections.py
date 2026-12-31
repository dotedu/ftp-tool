"""Connection Profile CRUD, connection testing, and host-key reset APIs."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from ..auth import require_auth
from ..contracts import MASKED_SECRET, NotificationEventType, RegistryError
from ..models import ConnectionPayload, ConnectionResponse
from ..notifiers.base import NotificationEvent
from ..transports.base import (
    HostKeyVerificationError,
    RemoteConnectionError,
    test_connection_profile,
)

router = APIRouter(prefix="/api", tags=["connections"])


class AdhocConnectionTestRequest(BaseModel):
    existing_id: str | None = None
    connection: ConnectionPayload


def _db(request: Request):
    db = request.app.state.db
    db.set_transports(request.app.state.registries.transports)
    return db


def _validate_protocol(request: Request, payload: ConnectionPayload) -> None:
    registries = request.app.state.registries
    try:
        factory = registries.transports.get(payload.protocol)
    except RegistryError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if payload.port is None:
        payload.port = int(factory.capability.default_port)


@router.get("/connections", response_model=list[ConnectionResponse])
async def list_connections(
    request: Request,
    _user: str = Depends(require_auth),
) -> list[ConnectionResponse]:
    db = _db(request)
    limiter = request.app.state.limiter
    rows = db.list_connection_rows()
    return [
        db.to_connection_response(r, active_sessions=limiter.active_count(r["id"]))
        for r in rows
    ]


@router.post("/connections", response_model=ConnectionResponse, status_code=status.HTTP_201_CREATED)
async def create_connection(
    payload: ConnectionPayload,
    request: Request,
    _user: str = Depends(require_auth),
) -> ConnectionResponse:
    _validate_protocol(request, payload)
    db = _db(request)
    try:
        row = db.create_connection(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return db.to_connection_response(row)


@router.put("/connections/{conn_id}", response_model=ConnectionResponse)
async def update_connection(
    conn_id: str,
    payload: ConnectionPayload,
    request: Request,
    _user: str = Depends(require_auth),
) -> ConnectionResponse:
    _validate_protocol(request, payload)
    db = _db(request)
    limiter = request.app.state.limiter
    try:
        row = db.update_connection(conn_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return db.to_connection_response(row, active_sessions=limiter.active_count(row["id"]))


@router.delete("/connections/{conn_id}")
async def delete_connection(
    conn_id: str,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    db = _db(request)
    try:
        db.delete_connection(conn_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"deleted": True}


async def _run_connection_test(
    request: Request,
    conn_row: dict[str, Any],
    *,
    on_pin: Any = None,
) -> dict[str, Any]:
    db = request.app.state.db
    registries = request.app.state.registries
    proxy_cfg = db.get_network_proxy_config()

    def _run() -> dict[str, Any]:
        return test_connection_profile(
            conn_row,
            transports=registries.transports,
            dialers=registries.dialers,
            proxy_cfg=proxy_cfg,
            on_pin_host_key=on_pin,
        )

    try:
        return await asyncio.to_thread(_run)
    except HostKeyVerificationError as exc:
        dispatcher = getattr(request.app.state, "notifier", None)
        if dispatcher is not None:
            try:
                dispatcher.emit(
                    NotificationEvent(
                        event_type=NotificationEventType.HOST_KEY_MISMATCH,
                        severity="critical",
                        title="SSH host key mismatch blocked",
                        message=f"Connection '{conn_row.get('name')}' host key verification failed: {exc}",
                        data={"host": conn_row.get("host"), "port": conn_row.get("port")},
                    )
                )
            except Exception:
                pass
        return {
            "ok": False,
            "error_type": "host_key_verification_failed",
            "message": str(exc),
        }
    except RemoteConnectionError as exc:
        return {
            "ok": False,
            "error_type": "connection_failed",
            "message": str(exc),
        }
    except Exception as exc:
        return {
            "ok": False,
            "error_type": "unexpected_error",
            "message": str(exc),
        }


@router.post("/connections/{conn_id}/test")
async def test_saved_connection(
    conn_id: str,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    db = _db(request)
    row = db.get_connection_row(conn_id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection not found")

    def _persist_pin(key_type: str, key_base64: str, fingerprint: str) -> None:
        db.pin_connection_host_key(
            row["id"],
            key_type=key_type,
            key_base64=key_base64,
            fingerprint=fingerprint,
        )

    return await _run_connection_test(request, row, on_pin=_persist_pin)


@router.post("/connections/test")
async def test_adhoc_connection(
    req: AdhocConnectionTestRequest,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    db = _db(request)
    p = req.connection
    _validate_protocol(request, p)
    registries = request.app.state.registries
    existing = db.get_connection_row(req.existing_id) if req.existing_id else None
    existing_options = dict(existing.get("options") or {}) if existing else {}
    secret_fields = set(registries.transports.get(p.protocol).capability.secret_fields)

    merged_options: dict[str, Any] = {}
    for key, val in p.options.items():
        if key in secret_fields:
            if val is None or val == MASKED_SECRET:
                old_val = existing_options.get(key)
                if old_val not in (None, ""):
                    merged_options[key] = old_val
            elif val == "":
                continue
            else:
                merged_options[key] = val
        else:
            merged_options[key] = val
    for key in secret_fields:
        if key not in p.options and existing_options.get(key) not in (None, ""):
            merged_options[key] = existing_options[key]

    temp_row: dict[str, Any] = {
        "id": existing["id"] if existing else "__adhoc_test__",
        "name": p.name,
        "protocol": p.protocol,
        "host": p.host,
        "port": p.port,
        "username": p.username,
        "proxy_policy": p.proxy_policy,
        "options": merged_options,
        "timeout_seconds": p.timeout_seconds,
        "max_concurrent_sessions": p.max_concurrent_sessions,
        "host_key_type": p.host_key_type
        or (existing.get("host_key_type") if existing else None),
        "host_key_base64": p.host_key_base64
        or (existing.get("host_key_base64") if existing else None),
        "host_key_fingerprint": p.host_key_fingerprint
        or (existing.get("host_key_fingerprint") if existing else None),
    }
    return await _run_connection_test(request, temp_row)


@router.post("/connections/{conn_id}/reset-host-key", response_model=ConnectionResponse)
async def reset_connection_host_key(
    conn_id: str,
    request: Request,
    _user: str = Depends(require_auth),
) -> ConnectionResponse:
    db = _db(request)
    try:
        row = db.reset_connection_host_key(conn_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return db.to_connection_response(row)
