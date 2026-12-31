"""Authentication, capabilities, and runtime system settings APIs."""

from __future__ import annotations

from dataclasses import asdict
import hmac
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from ..auth import create_session_token, is_auth_enabled, require_auth
from ..contracts import (
    LOG_LEVEL_CATALOG,
    MASKED_SECRET,
    NOTIFICATION_EVENT_CATALOG,
    PROXY_POLICY_CATALOG,
    ROUTE_ACTION_CATALOG,
    TIME_FILTER_MODE_CATALOG,
    catalog_as_list,
)
from ..logging_setup import set_runtime_log_level

logger = logging.getLogger("fileflow.system")

router = APIRouter(prefix="/api", tags=["system"])


class LoginRequest(BaseModel):
    username: str = "admin"
    password: str = ""
    token: str | None = None


class SystemSettingsUpdate(BaseModel):
    log_level: str | None = None
    default_uid: int | None = None
    clear_default_uid: bool = False
    default_gid: int | None = None
    clear_default_gid: bool = False
    auth_enabled: bool | None = None
    min_free_disk_mb: int | None = Field(default=None, ge=0)
    part_retention_days: int | None = Field(default=None, ge=0)
    socket_read_timeout_seconds: float | None = Field(default=None, gt=0)
    notification_cooldown_minutes: int | None = Field(default=None, ge=0)


def _effective_int(db: Any, settings: Any, key: str, default: int) -> int:
    raw = db.get_setting(key)
    if raw is None or not str(raw).strip():
        return int(default)
    try:
        return int(float(str(raw).strip()))
    except ValueError:
        return int(default)


def _effective_float(db: Any, settings: Any, key: str, default: float) -> float:
    raw = db.get_setting(key)
    if raw is None or not str(raw).strip():
        return float(default)
    try:
        return float(str(raw).strip())
    except ValueError:
        return float(default)


@router.get("/auth/status")
async def auth_status(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    db = request.app.state.db
    enabled = is_auth_enabled(settings, db)
    if not enabled:
        return {
            "auth_enabled": False,
            "authenticated": True,
            "username": "anonymous-lan",
        }
    try:
        user = require_auth(
            request=request,
            token_query=request.query_params.get("token"),
            settings=settings,
            db=db,
        )
        return {
            "auth_enabled": True,
            "authenticated": True,
            "username": user,
        }
    except HTTPException:
        return {
            "auth_enabled": True,
            "authenticated": False,
            "username": None,
        }


@router.post("/auth/login")
async def login(req: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
    settings = request.app.state.settings

    if req.token and settings.auth_api_token:
        if hmac.compare_digest(req.token.strip(), settings.auth_api_token):
            session_tok = create_session_token("api-token", settings.auth_secret)
            response.set_cookie(
                key="ff_token",
                value=session_tok,
                httponly=True,
                samesite="lax",
                max_age=7 * 24 * 3600,
            )
            return {"ok": True, "token": session_tok, "username": "api-token"}

    user_ok = hmac.compare_digest(req.username.strip(), settings.auth_username)
    pw_ok = hmac.compare_digest(req.password, settings.auth_password)
    if not (user_ok and pw_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )

    session_tok = create_session_token(settings.auth_username, settings.auth_secret)
    response.set_cookie(
        key="ff_token",
        value=session_tok,
        httponly=True,
        samesite="lax",
        max_age=7 * 24 * 3600,
    )
    return {"ok": True, "token": session_tok, "username": settings.auth_username}


@router.post("/auth/logout")
async def logout(response: Response) -> dict[str, bool]:
    response.delete_cookie("ff_token")
    return {"ok": True}


def _capability_payload(capability: Any) -> dict[str, Any]:
    data = asdict(capability)
    data["adapter_id"] = capability.adapter_id
    data["secret_fields"] = list(capability.secret_fields)
    return data


@router.get("/capabilities")
async def get_capabilities(
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    registries = request.app.state.registries
    db = request.app.state.db
    return {
        "masked_secret": MASKED_SECRET,
        "dialers": [_capability_payload(c) for c in registries.dialers.capabilities()],
        "transports": [_capability_payload(c) for c in registries.transports.capabilities()],
        "notifiers": [_capability_payload(c) for c in registries.notifiers.capabilities()],
        "notification_events": catalog_as_list(NOTIFICATION_EVENT_CATALOG),
        "route_rule_types": registries.route_rule_types(),
        "proxy_policies": catalog_as_list(PROXY_POLICY_CATALOG),
        "route_actions": catalog_as_list(ROUTE_ACTION_CATALOG),
        "log_levels": catalog_as_list(LOG_LEVEL_CATALOG),
        "time_filter_modes": catalog_as_list(TIME_FILTER_MODE_CATALOG),
        "credential_encryption_enabled": bool(db.cipher.enabled),
    }


@router.get("/system/settings")
async def get_system_settings(
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    db = request.app.state.db
    settings = request.app.state.settings

    lvl = db.get_setting("log_level") or settings.log_level
    s_uid = db.get_setting("default_uid")
    s_gid = db.get_setting("default_gid")
    uid = int(s_uid) if s_uid and s_uid.strip() else settings.default_uid
    gid = int(s_gid) if s_gid and s_gid.strip() else settings.default_gid

    return {
        "log_level": lvl,
        "timezone": settings.tz_name,
        "default_uid": uid,
        "default_gid": gid,
        "auth_enabled": is_auth_enabled(settings, db),
        "auth_username": settings.auth_username,
        "using_default_password": settings.auth_password == "admin",
        "min_free_disk_mb": _effective_int(
            db, settings, "min_free_disk_mb", settings.min_free_disk_mb
        ),
        "part_retention_days": _effective_int(
            db, settings, "part_retention_days", settings.part_retention_days
        ),
        "socket_read_timeout_seconds": _effective_float(
            db, settings, "socket_read_timeout_seconds", settings.socket_read_timeout_seconds
        ),
        "notification_cooldown_minutes": _effective_int(
            db,
            settings,
            "notification_cooldown_minutes",
            settings.notification_cooldown_minutes,
        ),
        "credential_encryption_enabled": bool(db.cipher.enabled),
        "paths": {
            "data_dir": str(settings.data_dir),
            "db_path": str(settings.db_path),
            "download_dir": str(settings.download_dir),
            "log_file": str(settings.log_file),
        },
    }


@router.put("/system/settings")
async def update_system_settings(
    req: SystemSettingsUpdate,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    db = request.app.state.db
    if req.log_level is not None:
        try:
            normalized = set_runtime_log_level(req.log_level)
            db.set_setting("log_level", normalized)
            logger.info("Updated runtime log level to %s", normalized.upper())
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    if req.clear_default_uid:
        db.set_setting("default_uid", "")
    elif req.default_uid is not None:
        db.set_setting("default_uid", str(req.default_uid))

    if req.clear_default_gid:
        db.set_setting("default_gid", "")
    elif req.default_gid is not None:
        db.set_setting("default_gid", str(req.default_gid))

    if req.auth_enabled is not None:
        db.set_setting("auth_enabled", "true" if req.auth_enabled else "false")

    if req.min_free_disk_mb is not None:
        db.set_setting("min_free_disk_mb", str(req.min_free_disk_mb))
    if req.part_retention_days is not None:
        db.set_setting("part_retention_days", str(req.part_retention_days))
    if req.socket_read_timeout_seconds is not None:
        if req.socket_read_timeout_seconds < 0.05:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="socket_read_timeout_seconds must be >= 0.05",
            )
        db.set_setting("socket_read_timeout_seconds", str(req.socket_read_timeout_seconds))
    if req.notification_cooldown_minutes is not None:
        db.set_setting("notification_cooldown_minutes", str(req.notification_cooldown_minutes))

    return await get_system_settings(request, _user=_user)
