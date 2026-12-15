"""
dashboard.py — Endpoints that supply data to the monitoring dashboard.

GET /dashboard       -> serves the dashboard HTML page
GET /dashboard/data  -> end-to-end streaming & AI analysis JSON (polled by browser)
POST /cache-stats    -> ingest edge cache statistics from experiment script
"""
from fastapi import APIRouter, Query
from fastapi.responses import FileResponse, RedirectResponse

from app.config import STATIC_DIR
from app.database import get_connection
from app.monitoring.analyzer import build_dashboard_data

router = APIRouter(tags=["dashboard"])


@router.get("/dashboard", include_in_schema=False)
def serve_dashboard():
    """Serve the monitoring dashboard HTML page."""
    return FileResponse(STATIC_DIR / "dashboard.html")


@router.get("/dashboard/", include_in_schema=False)
def serve_dashboard_trailing():
    """Normalize trailing slash so relative static assets resolve consistently."""
    return RedirectResponse(url="/dashboard")


@router.get("/dashboard/data")
def get_dashboard_data(include_synthetic: bool = Query(default=False)) -> dict:
    """
    Aggregate end-to-end streaming metrics, active device analysis,
    edge cache health, and plain-English AI insights.
    """
    with get_connection() as conn:
        return build_dashboard_data(conn, include_synthetic=include_synthetic)


@router.post("/cache-stats", status_code=201)
def ingest_cache_stats(data: dict) -> dict:
    """
    Receive edge cache statistics from the experiment runner script.
    Expected: { "hits": int, "misses": int, "source": str }
    """
    hits = int(data.get("hits", 0))
    misses = int(data.get("misses", 0))
    source = str(data.get("source", "experiment"))[:50]

    with get_connection() as conn:
        conn.execute(
            """INSERT INTO cache_stats (hits, misses, total, source)
               VALUES (?, ?, ?, ?)""",
            (hits, misses, hits + misses, source),
        )
    return {"stored": True, "hits": hits, "misses": misses}
