"""
main.py — FastAPI application entry point for the Origin Server.

Responsibilities:
  - Create the FastAPI app with CORS enabled.
  - Register all routers (admin, videos).
  - Mount static files (admin UI + viewer frontend).
  - Initialise the SQLite database on startup.
  - Provide a root redirect for convenience.

Run with:
    uvicorn app.main:app --host 0.0.0.0 --port 8000
"""
import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.config import CORS_ORIGINS, LIVE_RECONCILE_INTERVAL_S, STATIC_DIR
from app.database import init_db
from app.routes import admin as admin_router
from app.routes import live as live_router
from app.routes import videos as videos_router
from app.services import live_service

logger = logging.getLogger(__name__)


async def _live_reconcile_loop() -> None:
    """Keep live_sessions status synced with MediaMTX publisher connectivity."""
    while True:
        await asyncio.sleep(LIVE_RECONCILE_INTERVAL_S)
        try:
            await asyncio.to_thread(live_service.reconcile_active_session)
        except Exception as exc:
            logger.warning("Live session reconciliation error: %s", exc)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialise the database, directories, and live reconciliation loop."""
    init_db()
    task = asyncio.create_task(_live_reconcile_loop())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# ─── Application instance ─────────────────────────────────────────────────────
app = FastAPI(
    title="EdgeStream AI — Origin Server",
    description="Video upload, transcoding, HLS delivery, and ephemeral live streaming.",
    version="1.1.0",
    docs_url="/api/docs",      # Swagger UI at /api/docs
    redoc_url="/api/redoc",
    lifespan=lifespan,
)

# ─── CORS — allow browsers from any LAN/Tailnet machine to access this server ──
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ─── Routers ──────────────────────────────────────────────────────────────────
app.include_router(admin_router.router)
app.include_router(live_router.router)
app.include_router(videos_router.router)


# ─── Static files ─────────────────────────────────────────────────────────────
# Serves:
#   /static/admin.html          — Admin upload interface
#   /static/viewer/index.html   — Video catalogue (viewer)
#   /static/viewer/player.html  — Video player (viewer)
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ─── Root redirect ─────────────────────────────────────────────────────────────
@app.get("/", include_in_schema=False)
def root():
    """Redirect the root URL to the admin interface."""
    return RedirectResponse(url="/static/admin.html")
