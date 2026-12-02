"""FastAPI application factory and entry point."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text, update
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from aion import __version__
from aion.api.v1.router import api_router
from aion.core.config import Settings, get_settings
from aion.core.db import dispose_engine, get_engine, init_engine
from aion.core.errors import AppError, ErrorCode, app_error_handler, unhandled_error_handler
from aion.core.logging import RequestContextMiddleware, configure_logging, get_logger
from aion.core.redis import close_client, init_client
from aion.core.redis import ping as redis_ping

logger = get_logger(__name__)
PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4"

_HTTP_STATUS_CODES = {
    400: "VALIDATION_ERROR",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    409: "CONFLICT",
    422: "VALIDATION_ERROR",
    429: "RATE_LIMITED",
}


def _request_id(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


async def _validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = [
        {"loc": list(item.get("loc", ())), "msg": item.get("msg", ""), "type": item.get("type", "")}
        for item in exc.errors()
    ]
    error = AppError(
        ErrorCode.VALIDATION_ERROR,
        "Request validation failed.",
        details={"errors": errors},
    )
    return JSONResponse(status_code=422, content=error.payload(_request_id(request)))


async def _http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = _HTTP_STATUS_CODES.get(exc.status_code, "HTTP_ERROR")
    message = exc.detail if isinstance(exc.detail, str) else "Request failed."
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "details": {},
                "request_id": _request_id(request),
            }
        },
        headers=getattr(exc, "headers", None),
    )


async def _database_ready() -> bool:
    try:
        async with get_engine().connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001 - readiness must report, not raise
        return False
    return True


async def _mark_orphaned_runs() -> None:
    """A run still marked RUNNING at startup was cut off by a restart."""

    from aion.core.db import get_sessionmaker
    from aion.models.agent import AgentRun

    try:
        async with get_sessionmaker()() as session:
            result = await session.execute(
                update(AgentRun)
                .where(AgentRun.status == "RUNNING")
                .values(
                    status="ERROR",
                    finished_at=dt.datetime.now(dt.UTC),
                    error="interrupted by backend restart",
                )
            )
            await session.commit()
            if result.rowcount:
                logger.warning("marked %s orphaned agent run(s) as ERROR", result.rowcount)
    except Exception:  # noqa: BLE001 - never block startup on housekeeping
        logger.exception("failed to clean up orphaned agent runs")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(
        level="DEBUG" if settings.debug else "INFO",
        json_logs=settings.is_prod,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        init_engine(settings)
        init_client(settings)
        await _mark_orphaned_runs()
        from aion.core.db import get_sessionmaker

        research_task: asyncio.Task[None] | None = None
        if os.environ.get("AION_RESEARCH_WORKER_ENABLED", "true").lower() not in ("false", "0", "off"):
            from aion.services.research_worker import recover_interrupted_tasks
            from aion.services.research_worker import run_forever as research_forever

            recovered = await recover_interrupted_tasks(get_sessionmaker())
            if recovered:
                logger.warning("requeued %s stale factor research task(s)", recovered)
            research_task = asyncio.create_task(research_forever(get_sessionmaker(), settings))
        from aion.services.market_research import research_symbols
        from aion.services.market_research import run_forever as market_research_forever

        market_research_task = asyncio.create_task(market_research_forever(get_sessionmaker(), settings))
        ingest_task: asyncio.Task[None] | None = None
        if os.environ.get("AION_INGEST_ENABLED", "true").lower() not in ("false", "0", "off"):
            from aion.services.market_ingest import run_forever

            interval = int(os.environ.get("AION_INGEST_INTERVAL_SECONDS", "60"))
            ingest_task = asyncio.create_task(
                run_forever(get_sessionmaker(), research_symbols(settings), interval)
            )
        autopilot_task: asyncio.Task[None] | None = None
        if os.environ.get("AION_AUTOPILOT_ENABLED", "true").lower() not in ("false", "0", "off"):
            from aion.services.autopilot import run_forever as autopilot_forever

            autopilot_task = asyncio.create_task(
                autopilot_forever(get_sessionmaker(), settings)
            )
        reconcile_task: asyncio.Task[None] | None = None
        if os.environ.get("AION_ACCOUNT_SYNC_ENABLED", "false").lower() not in (
            "false",
            "0",
            "off",
        ):
            from aion.services.live_trading import run_reconcile_forever

            reconcile_task = asyncio.create_task(
                run_reconcile_forever(get_sessionmaker(), settings)
            )
        user_stream_task: asyncio.Task[None] | None = None
        if os.environ.get("AION_USER_STREAM_ENABLED", "false").lower() not in (
            "false",
            "0",
            "off",
        ):
            # Real-time fills/cancels/protection triggers via Binance
            # user-data streams; REST reconcile stays the fallback
            # (follow-up audit #9).
            from aion.services.live_trading import run_streams_forever

            user_stream_task = asyncio.create_task(
                run_streams_forever(get_sessionmaker(), settings)
            )
        stream_task: asyncio.Task[None] | None = None
        if os.environ.get("AION_LIVE_STREAM_ENABLED", "false").lower() not in (
            "false",
            "0",
            "off",
        ):
            from aion.services.market_stream import run_forever as stream_forever

            stream_task = asyncio.create_task(
                stream_forever(get_sessionmaker(), list(settings.default_symbols))
            )
        autonomous_loop_task: asyncio.Task[None] | None = None
        if os.environ.get("AION_AUTONOMOUS_LOOP_ENABLED", "false").lower() not in (
            "false",
            "0",
            "off",
        ):
            from aion.services.autonomous_loop import run_forever as autonomous_loop_forever

            loop_interval = int(os.environ.get("AION_AUTONOMOUS_LOOP_INTERVAL_SECONDS", "1800"))
            autonomous_loop_task = asyncio.create_task(
                autonomous_loop_forever(
                    get_sessionmaker(),
                    settings,
                    interval_seconds=loop_interval,
                )
            )
        logger.info("AION backend started (env=%s)", settings.environment.value)
        try:
            yield
        finally:
            for task in (
                research_task,
                market_research_task,
                ingest_task,
                autopilot_task,
                reconcile_task,
                user_stream_task,
                stream_task,
                autonomous_loop_task,
            ):
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
            await dispose_engine()
            await close_client()
            logger.info("AION backend stopped")

    app = FastAPI(
        title=f"{settings.app_name} API",
        version=__version__,
        debug=settings.debug,
        docs_url="/docs" if settings.debug else None,
        redoc_url="/redoc" if settings.debug else None,
        openapi_url="/openapi.json" if settings.debug else None,
        lifespan=lifespan,
    )

    # Added first => innermost, so request IDs exist before host/CORS checks.
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.trusted_hosts)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["X-Request-ID"],
        )

    app.add_exception_handler(AppError, app_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_error_handler)
    app.add_exception_handler(Exception, unhandled_error_handler)

    app.include_router(api_router, prefix=settings.api_prefix.rstrip("/"))

    # Public download folder (APK builds). Only mounted when it exists.
    downloads_dir = Path(__file__).resolve().parents[2] / "dist"
    if downloads_dir.is_dir():
        app.mount("/downloads", StaticFiles(directory=downloads_dir), name="downloads")

    # Mobile web console (single-page, talks to the same /api/v1).
    web_dir = Path(__file__).resolve().parent / "web"
    if web_dir.is_dir():
        app.mount("/ui", StaticFiles(directory=web_dir, html=True), name="ui")

        # Official website (static). Root redirects here.
        site_dir = web_dir / "site"
        if site_dir.is_dir():
            app.mount("/site", StaticFiles(directory=site_dir, html=True), name="site")

            @app.get("/", include_in_schema=False)
            async def root() -> RedirectResponse:
                return RedirectResponse(url="/site/")

    @app.get("/metrics", include_in_schema=False)
    async def metrics(request: Request) -> PlainTextResponse:
        """Business & host Prometheus exposition (PHASE 07 — v2.20).

        Disabled by default: set ``AION_METRICS_TOKEN`` and have the scraper
        send a Bearer token or the legacy ``X-Metrics-Token`` header.
        """
        token = os.environ.get("AION_METRICS_TOKEN", "")
        scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
        supplied_token = request.headers.get("x-metrics-token")
        if supplied_token is None:
            supplied_token = bearer if scheme.lower() == "bearer" else ""
        if not token or not secrets.compare_digest(token.encode(), supplied_token.encode()):
            return PlainTextResponse("metrics disabled\n", status_code=404)
        from aion.core.db import get_sessionmaker
        from aion.services.observability import (
            collect_host_resource_metrics,
            format_prometheus_exposition,
            production_observability,
        )

        try:
            async with get_sessionmaker()() as session:
                values, alerts = await production_observability(session, settings)
                body = format_prometheus_exposition(values, alerts=alerts)
        except Exception as exc:  # noqa: BLE001 - keep scrape liveness visible during a collection outage
            logger.warning("could not collect Prometheus business metrics (%s)", type(exc).__name__)
            body = format_prometheus_exposition(collect_host_resource_metrics(), business_available=False)
        return PlainTextResponse(body, media_type=PROMETHEUS_CONTENT_TYPE)

    @app.get("/healthz", tags=["health"])
    async def healthz() -> dict[str, str]:
        """Liveness: the process is up. No dependency checks."""
        return {"status": "ok"}

    @app.get("/readyz", tags=["health"])
    async def readyz() -> JSONResponse:
        """Readiness: database and Redis are reachable."""
        database_ok = await _database_ready()
        redis_ok = await redis_ping()
        ready = database_ok and redis_ok
        payload: dict[str, Any] = {
            "status": "ok" if ready else "degraded",
            "database": database_ok,
            "redis": redis_ok,
            "checked_at": dt.datetime.now(dt.UTC).isoformat(),
        }
        return JSONResponse(status_code=200 if ready else 503, content=payload)

    return app


app = create_app()
