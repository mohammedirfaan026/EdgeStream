"""
config.py — All configurable settings for EdgeStream AI Monitoring 2.0.
"""
import os
import secrets
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

# ─── Directory paths ───────────────────────────────────────────────────────────
BASE_DIR    = Path(__file__).parent.parent
if load_dotenv is not None:
    load_dotenv(BASE_DIR / ".env", override=False)

DB_PATH     = Path(os.getenv("AI_DB_PATH", str(BASE_DIR / "edgestream.db")))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()  # e.g. postgresql://... for Timescale/Postgres
MODEL_PATH  = BASE_DIR / "models" / "model.joblib"
DATA_DIR    = BASE_DIR / "data"
STATIC_DIR  = BASE_DIR / "static"

# ─── Server settings ──────────────────────────────────────────────────────────
AI_HOST = os.getenv("AI_HOST", "0.0.0.0")
AI_PORT = int(os.getenv("AI_PORT", "8001"))

# Optional peer endpoints for end-to-end health, title resolution, and infra scraping
ORIGIN_SERVER_URL      = os.getenv("ORIGIN_SERVER_URL", os.getenv("ORIGIN_URL", "")).strip().rstrip("/")
ORIGIN_URL             = ORIGIN_SERVER_URL
EDGE_SERVER_URL        = os.getenv("EDGE_SERVER_URL", "").strip().rstrip("/")
MEDIAMTX_API_URL       = os.getenv("MEDIAMTX_API_URL", "").strip().rstrip("/")
MEDIAMTX_METRICS_URL   = os.getenv("MEDIAMTX_METRICS_URL", "").strip().rstrip("/")
NGINX_LOG_PATH         = os.getenv("NGINX_LOG_PATH", "").strip()
COTURN_LOG_PATH        = os.getenv("COTURN_LOG_PATH", "").strip()
COTURN_HOST            = os.getenv("COTURN_HOST", "").strip()
COTURN_PORT            = int(os.getenv("COTURN_PORT", "3478"))
HOST_ID                = os.getenv("AI_HOST_ID", "ai-monitoring").strip() or "ai-monitoring"
HOST_ROLE              = os.getenv("AI_HOST_ROLE", "ai").strip() or "ai"
ENABLE_LOCAL_HOST_COLLECTOR = os.getenv("ENABLE_LOCAL_HOST_COLLECTOR", "true").lower() in {"1", "true", "yes"}
INFRA_POLL_INTERVAL_S  = float(os.getenv("INFRA_POLL_INTERVAL_S", "3.0"))

# ─── Ingestion Queue, Timing & Retention ──────────────────────────────────────
ACTIVE_SESSION_TIMEOUT_S = int(os.getenv("ACTIVE_SESSION_TIMEOUT_S", "45"))
BROADCASTER_TIMEOUT_S    = int(os.getenv("BROADCASTER_TIMEOUT_S", "15"))
INGEST_QUEUE_MAX_SIZE    = int(os.getenv("INGEST_QUEUE_MAX_SIZE", "2048"))
INGEST_BATCH_FLUSH_MS    = int(os.getenv("INGEST_BATCH_FLUSH_MS", "250"))
INGEST_BATCH_MAX_ITEMS   = int(os.getenv("INGEST_BATCH_MAX_ITEMS", "64"))
SSE_PUSH_INTERVAL_S      = float(os.getenv("SSE_PUSH_INTERVAL_S", "1.5"))
METRICS_RETENTION_DAYS   = int(os.getenv("METRICS_RETENTION_DAYS", os.getenv("RETENTION_DAYS", "30")))
RETENTION_DAYS           = METRICS_RETENTION_DAYS

# ─── Prediction & Diagnostics settings ────────────────────────────────────────
PREDICTION_THRESHOLD         = float(os.getenv("PREDICTION_THRESHOLD", "0.45"))
LOOKAHEAD_SECONDS            = int(os.getenv("LOOKAHEAD_SECONDS", "10"))
BASELINE_BUFFER_THRESHOLD_S  = float(os.getenv("BASELINE_BUFFER_S", "2.0"))
INCIDENT_COOLDOWN_S          = int(os.getenv("INCIDENT_COOLDOWN_S", "30"))
INCIDENT_TRIGGER_STREAK      = int(os.getenv("INCIDENT_TRIGGER_STREAK", "2"))
INCIDENT_RECOVERY_STREAK     = int(os.getenv("INCIDENT_RECOVERY_STREAK", "3"))

# ─── Security, Auth & Rate Limiting ───────────────────────────────────────────
# Set REQUIRE_TELEMETRY_AUTH=true in production to enforce short-lived HMAC tokens.
REQUIRE_TELEMETRY_AUTH = os.getenv("REQUIRE_TELEMETRY_AUTH", "false").lower() in {"1", "true", "yes"}
AI_TELEMETRY_SECRET    = os.getenv("AI_TELEMETRY_SECRET", "").strip() or secrets.token_hex(32)
AI_ADMIN_TOKEN         = os.getenv("AI_ADMIN_TOKEN", "").strip()
AI_INFRA_TOKEN         = os.getenv("AI_INFRA_TOKEN", "").strip()
TELEMETRY_TOKEN_TTL_S  = int(os.getenv("TELEMETRY_TOKEN_TTL_S", "3600"))
RATE_LIMIT_PER_MIN     = int(os.getenv("RATE_LIMIT_PER_MIN", "600"))
RATE_LIMIT_BURST       = int(os.getenv("RATE_LIMIT_BURST", "60"))
METRICS_ALLOW_PUBLIC   = os.getenv("METRICS_ALLOW_PUBLIC", "false").lower() in {"1", "true", "yes"}

# ─── Tracing ──────────────────────────────────────────────────────────────────
OTEL_SERVICE_NAME          = os.getenv("OTEL_SERVICE_NAME", "edgestream-ai-monitoring")
OTEL_EXPORTER_OTLP_ENDPOINT = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()

# ─── CORS ─────────────────────────────────────────────────────────────────────
CORS_ORIGINS = ["*"]
