"""Network proxy configuration and route testing APIs."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from ..auth import require_auth
from ..dialers.base import ProxyConnectionError
from ..models import NetworkProxyConfig, NetworkProxyConfigResponse, RouteTestRequest
from ..network_proxy import decide_route, probe_routed_target

router = APIRouter(prefix="/api", tags=["network"])


@router.get("/network/proxy", response_model=NetworkProxyConfigResponse)
async def get_network_proxy(
    request: Request,
    _user: str = Depends(require_auth),
) -> NetworkProxyConfigResponse:
    db = request.app.state.db
    cfg = db.get_network_proxy_config()
    return db.to_network_proxy_response(cfg)


@router.put("/network/proxy", response_model=NetworkProxyConfigResponse)
async def save_network_proxy(
    payload: NetworkProxyConfig,
    request: Request,
    _user: str = Depends(require_auth),
) -> NetworkProxyConfigResponse:
    db = request.app.state.db
    registries = request.app.state.registries
    if not registries.dialers.has(payload.protocol):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown proxy dialer scheme: {payload.protocol}",
        )
    try:
        saved = db.save_network_proxy_config(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return db.to_network_proxy_response(saved)


@router.post("/network/route-test")
async def test_route(
    req: RouteTestRequest,
    request: Request,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    db = request.app.state.db
    registries = request.app.state.registries
    proxy_cfg = db.get_network_proxy_config()
    try:
        decision = decide_route(req.target_host, proxy_cfg, req.proxy_policy)
    except ProxyConnectionError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    result: dict[str, Any] = {
        "ok": True,
        "target": f"{req.target_host}:{req.target_port}",
        "action": decision.action,
        "matched_rule": decision.matched_rule,
        "proxy_summary": decision.proxy_summary,
        "latency_ms": None,
        "message": "route resolved without connectivity probe",
    }
    if not req.probe:
        return result

    def _probe() -> dict[str, Any]:
        try:
            return probe_routed_target(
                req.target_host,
                req.target_port,
                proxy_cfg=proxy_cfg,
                registry=registries.dialers,
                conn_policy=req.proxy_policy,
                timeout=req.timeout_seconds,
            )
        except Exception as exc:
            return {
                "ok": False,
                "target": f"{req.target_host}:{req.target_port}",
                "action": decision.action,
                "matched_rule": decision.matched_rule,
                "proxy_summary": decision.proxy_summary,
                "latency_ms": None,
                "message": str(exc),
            }

    probed = await asyncio.to_thread(_probe)
    probed.setdefault("target", result["target"])
    return probed
