"""FastAPI application entrypoint, lifespan management, and single-port Web SPA static file host."""

from __future__ import annotations

from contextlib import asynccontextmanager
import logging
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from .api.connections import router as connections_router
from .api.jobs import router as jobs_router
from .api.logs import router as logs_router
from .api.network import router as network_router
from .api.notifiers import router as notifiers_router
from .api.overview import router as overview_router
from .api.system import router as system_router
from .api.transfers import router as transfers_router
from .bootstrap import build_registries
from .crypto import CredentialCipher
from .db import Database
from .engine import SyncEngine
from .logging_setup import log_broadcaster, secret_registry, set_runtime_log_level, setup_logging
from .notifiers.dispatcher import NotificationDispatcher
from .scheduler import JobSchedulerManager
from .settings import Settings, get_settings, set_settings
from .transports.base import global_connection_limiter

logger = logging.getLogger("fileflow.main")


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    settings = custom_settings or get_settings()
    set_settings(settings)
    registries = build_registries()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        settings.ensure_directories()
        secret_registry.register(
            settings.auth_password if settings.auth_password != "admin" else None,
            settings.auth_api_token or None,
            settings.auth_secret,
        )
        setup_logging(
            log_file=settings.log_file,
            level_name=settings.log_level,
            max_bytes=settings.log_max_bytes,
            backup_count=settings.log_backup_count,
        )

        cipher = CredentialCipher(settings.master_key)
        db = Database(
            settings.db_path,
            cipher=cipher,
            notifier_secret_fields=registries.notifiers.secret_fields_map(),
            settings=settings,
        )
        recovered_runs, recovered_jobs = db.recover_interrupted_runs()
        if recovered_runs or recovered_jobs:
            logger.warning(
                "Recovered %d interrupted run(s) and %d job(s) left running by previous shutdown",
                recovered_runs,
                recovered_jobs,
            )
        saved_lvl = db.get_setting("log_level")
        if saved_lvl:
            try:
                set_runtime_log_level(saved_lvl)
            except ValueError:
                pass

        log_broadcaster.set_db_sink(db.append_log_entry)
        notifier = NotificationDispatcher(
            db=db,
            registry=registries.notifiers,
            dialers=registries.dialers,
            settings=settings,
            cooldown_default_minutes=settings.notification_cooldown_minutes,
        )
        notifier.start()
        engine = SyncEngine(
            db=db,
            settings=settings,
            transports=registries.transports,
            dialers=registries.dialers,
            limiter=global_connection_limiter,
            notifier=notifier,
        )
        try:
            removed = engine.cleanup_orphan_parts()
            if removed:
                logger.info("Cleaned %d orphan .part artifact(s) on startup", removed)
        except Exception as exc:
            logger.warning("Startup orphan .part cleanup failed: %s", exc)
        scheduler = JobSchedulerManager(db=db, engine=engine, settings=settings)
        scheduler.start()

        app.state.settings = settings
        app.state.db = db
        app.state.engine = engine
        app.state.scheduler = scheduler
        app.state.notifier = notifier
        app.state.limiter = global_connection_limiter
        app.state.registries = registries

        logger.info(
            "FileFlow Puller started (tz=%s, download_dir=%s, db=%s, credential_encryption=%s)",
            settings.tz_name,
            settings.download_dir,
            settings.db_path,
            "enabled" if cipher.enabled else "disabled",
        )
        try:
            yield
        finally:
            logger.info("Shutting down FileFlow Puller...")
            scheduler.shutdown()
            notifier.stop()
            log_broadcaster.set_db_sink(None)

    app = FastAPI(
        title="FileFlow Puller",
        description="Lightweight SFTP/FTP Multi-Directory Rule Sync Agent",
        version="2.0.0",
        lifespan=lifespan,
    )
    app.state.registries = registries

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(overview_router)
    app.include_router(connections_router)
    app.include_router(network_router)
    app.include_router(notifiers_router)
    app.include_router(jobs_router)
    app.include_router(logs_router)
    app.include_router(system_router)
    app.include_router(transfers_router)

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    frontend_dist = Path(__file__).resolve().parent.parent / "frontend" / "dist"
    if frontend_dist.exists() and (frontend_dist / "index.html").exists():
        assets_dir = frontend_dist / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str):
            if full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="Not Found")
            candidate = (frontend_dist / full_path).resolve()
            if full_path and candidate.is_file():
                try:
                    candidate.relative_to(frontend_dist.resolve())
                    return FileResponse(candidate)
                except ValueError:
                    pass
            return FileResponse(frontend_dist / "index.html")
    else:
        @app.get("/", include_in_schema=False)
        async def fallback_root() -> HTMLResponse:
            return HTMLResponse(
                "<h3>FileFlow Puller API is running.</h3>"
                "<p>Build frontend (`cd frontend && pnpm build`) to serve the Web Console.</p>"
            )

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    s = get_settings()
    # Pass the app object directly: importing "backend.main:app" would execute this
    # module a second time (duplicate app/registry construction and duplicate startup).
    uvicorn.run(app, host=s.host, port=s.port, reload=False)
