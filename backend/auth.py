"""Lightweight HMAC session & API token authentication (can be toggled off for trusted LANs)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

from fastapi import Depends, HTTPException, Query, Request, status

from .db import Database
from .logging_setup import secret_registry
from .settings import Settings, get_settings


TOKEN_TTL_SECONDS = 7 * 24 * 3600


def create_session_token(username: str, secret: str, ttl: int = TOKEN_TTL_SECONDS) -> str:
    payload = {
        "sub": username,
        "exp": int(time.time()) + ttl,
    }
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), raw.encode("ascii"), hashlib.sha256).hexdigest()
    token = f"{raw}.{sig}"
    secret_registry.register(token)
    return token


def verify_session_token(token: str, secret: str) -> dict[str, Any] | None:
    if "." not in token:
        return None
    raw, sig = token.split(".", 1)
    expected = hmac.new(secret.encode("utf-8"), raw.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    pad = "=" * (-len(raw) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(raw + pad).decode("utf-8"))
    except Exception:
        return None
    if int(payload.get("exp", 0)) < int(time.time()):
        return None
    return payload


def is_auth_enabled(settings: Settings, db: Database | None = None) -> bool:
    if db is not None:
        override = db.get_setting("auth_enabled")
        if override is not None:
            return override.lower() in ("1", "true", "yes", "on")
    return settings.auth_enabled


def get_db_from_request(request: Request) -> Database:
    return request.app.state.db


def require_auth(
    request: Request,
    token_query: str | None = Query(default=None, alias="token"),
    settings: Settings = Depends(get_settings),
    db: Database = Depends(get_db_from_request),
) -> str:
    """FastAPI dependency enforcing token/header/cookie auth when AUTH_ENABLED is true."""
    if not is_auth_enabled(settings, db):
        return "anonymous-lan"

    candidate: str | None = None
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        candidate = auth_header[7:].strip()
    elif request.headers.get("X-API-Token"):
        candidate = request.headers["X-API-Token"].strip()
    elif request.cookies.get("ff_token"):
        candidate = request.cookies["ff_token"].strip()
    elif token_query:
        candidate = token_query.strip()

    if not candidate:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )

    if settings.auth_api_token and hmac.compare_digest(candidate, settings.auth_api_token):
        return "api-token"

    verified = verify_session_token(candidate, settings.auth_secret)
    if not verified:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication token",
        )
    return str(verified.get("sub", "admin"))
