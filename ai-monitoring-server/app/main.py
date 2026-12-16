"""
main.py — FastAPI application entry point for EdgeStream AI Monitoring 2.0.

Startup sequence:
  1. Initialise SQLite WAL database & schema v2 migrations.
  2. Load the VOD ML prediction model (baseline fallback if missing).
  3. Start bounded async telemetry ingestion pipeline & register diagnostics hook.
  4. Register v1 and v2 API routers, OpenTelemetry middleware, and static assets.
  5. Run background loops: stale session cleanup, infra collectors, outcome reconciliation & retention pruning.

Run with:
    uvicorn app.main:app --host 0.0.0.0 --port 8001
"""
import asyncio
import logging

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app import config
from app.collectors.coturn_collector import coturn_collector
from app.collectors.host_collector import local_host_collector
from app.collectors.mediamtx_collector import mediamtx_collector
from app.collectors.nginx_collector import nginx_collector
from app.database import get_connection, init_db
from app.diagnostics import diagnostics_engine
from app.monitoring.analyzer import cleanup_stale_sessions
from app.observability.pipeline import telemetry_pipeline
from app.observability.tracing import OTelTracingMiddleware
from app.prediction import model as model_module
from app.routes import dashboard as dashboard_router
from app.routes import metrics as metrics_router
from app.routes import predict as predict_router
from app.routes import v2 as v2_router
from app.storage import get_storage

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

_bg_tasks: list[asyncio.Task] = []

# ── Application ───────────────────────────────────────────────────────────────
app = FastAPI(
    title="EdgeStream AI Monitoring 2.0",
    description="Real-time WebRTC/HLS observability, cross-layer RCA, predictive risk, and NOC dashboard.",
    version="2.0.0",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(OTelTracingMiddleware)


# ── Lifecycle ─────────────────────────────────────────────────────────────────
@app.on_event("startup")
async def on_startup():
    init_db()
    with get_connection() as conn:
        cleanup_stale_sessions(conn, config.ACTIVE_SESSION_TIMEOUT_S)

    loaded = model_module.load_model()
    if loaded:
        logger.info("Prediction model loaded — using ML model for VOD risk.")
    else:
        logger.info("No trained VOD ML model found — using 2-second buffer baseline.")

    telemetry_pipeline.set_telemetry_hook(v2_router.run_diagnostics_on_flushed_batch)
    await telemetry_pipeline.start()

    # Prime host CPU delta baseline cleanly before first interval tick
    if config.ENABLE_LOCAL_HOST_COLLECTOR:
        try:
            local_host_collector.collect(include_docker=False)
        except Exception:
            pass

    _bg_tasks.clear()
    _bg_tasks.append(asyncio.create_task(_session_cleanup_loop()))
    _bg_tasks.append(asyncio.create_task(_infra_collector_loop()))
    _bg_tasks.append(asyncio.create_task(_maintenance_loop()))


@app.on_event("shutdown")
async def on_shutdown():
    for task in list(_bg_tasks):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    _bg_tasks.clear()
    await telemetry_pipeline.stop()


async def _session_cleanup_loop():
    """Mark stale viewer sessions inactive every 15 seconds."""
    while True:
        await asyncio.sleep(15)
        try:
            with get_connection() as conn:
                cleanup_stale_sessions(conn, config.ACTIVE_SESSION_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Session cleanup error: %s", exc)


async def _infra_collector_loop():
    """Poll host OS, MediaMTX, Coturn, Nginx, and Origin health every INFRA_POLL_INTERVAL_S."""
    interval = max(2.0, float(config.INFRA_POLL_INTERVAL_S))
    async with httpx.AsyncClient(timeout=2.0) as client:
        while True:
            await asyncio.sleep(interval)
            try:
                host_snap = None
                if config.ENABLE_LOCAL_HOST_COLLECTOR:
                    host_snap = await asyncio.to_thread(local_host_collector.collect, True)
                    telemetry_pipeline.enqueue("host", [host_snap], source="local_collector")

                mtx_snap = await mediamtx_collector.collect()
                if mtx_snap is not None:
                    telemetry_pipeline.enqueue("mediamtx", [mtx_snap], source="mediamtx_collector")

                turn_snap = await asyncio.to_thread(coturn_collector.collect)
                if turn_snap is not None:
                    telemetry_pipeline.enqueue("coturn", [turn_snap], source="coturn_collector")

                ngx_snap = await asyncio.to_thread(nginx_collector.collect, interval)
                if ngx_snap is not None and ngx_snap.get("request_count", 0) > 0:
                    telemetry_pipeline.enqueue("nginx", [ngx_snap], source="nginx_collector")

                origin_ok: bool | None = None
                if config.ORIGIN_URL:
                    try:
                        r = await client.get(f"{config.ORIGIN_URL.rstrip('/')}/health")
                        origin_ok = r.status_code < 500
                    except Exception:
                        origin_ok = False

                diagnostics_engine.update_infra(
                    mediamtx=mtx_snap,
                    coturn=turn_snap,
                    nginx=ngx_snap,
                    host=host_snap,
                    origin_ok=origin_ok,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Infra collector cycle error: %s", exc)


async def _maintenance_loop():
    """Periodically reconcile matured predictions against ground truth and enforce retention."""
    tick = 0
    while True:
        await asyncio.sleep(20)
        tick += 1
        try:
            await asyncio.to_thread(diagnostics_engine.predictor.reconcile_outcomes, 12)
            if tick % 180 == 0:  # ~1h retention sweep
                await asyncio.to_thread(get_storage().prune_retention, config.RETENTION_DAYS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Maintenance loop error: %s", exc)


# ── Routers ───────────────────────────────────────────────────────────────────
app.include_router(metrics_router.router)
app.include_router(predict_router.router)
app.include_router(dashboard_router.router)
app.include_router(v2_router.router)


# ── Static files ──────────────────────────────────────────────────────────────
config.STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")
app.mount("/dashboard/static", StaticFiles(directory=str(config.STATIC_DIR)), name="dashboard-static")


# ── Health check and root ──────────────────────────────────────────────────────
@app.get("/health")
def health():
    return {
        "status": "ok",
        "server": "ai-monitoring",
        "version": "2.0.0",
        "pipeline_queue_depth": telemetry_pipeline.queue_depth(),
    }


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/dashboard")
