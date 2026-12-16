"""
config.py — All configurable settings for the Origin Server.

Change the IP addresses below to match your actual LAN setup.
Do NOT hardcode IPs or paths anywhere else in the codebase —
always import from this file.
"""
import os
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional in bare environments
    load_dotenv = None

# ─── Directory paths ───────────────────────────────────────────────────────────
# BASE_DIR is the root of the origin-server/ folder
BASE_DIR      = Path(__file__).parent.parent
if load_dotenv is not None:
    load_dotenv(BASE_DIR / ".env", override=False)
UPLOAD_DIR    = BASE_DIR / "uploads"       # raw uploaded video files
PROCESSED_DIR = BASE_DIR / "processed"    # FFmpeg HLS output
STATIC_DIR    = BASE_DIR / "static"       # admin UI + viewer frontend
DB_PATH       = BASE_DIR / "origin.db"    # SQLite database

# ─── Network settings ──────────────────────────────────────────────────────────
ORIGIN_HOST = os.getenv("ORIGIN_HOST", "0.0.0.0")   # bind to all interfaces so LAN/Tailnet can reach it
ORIGIN_PORT = int(os.getenv("ORIGIN_PORT", "8000"))

# Optional upstream / peer addresses (prefer Tailscale IPs, MagicDNS, or same-origin HTTPS proxy)
EDGE_IP      = os.getenv("EDGE_IP", "")
EDGE_URL     = os.getenv("EDGE_URL", "").strip().rstrip("/")
AI_SERVER_IP = os.getenv("AI_SERVER_IP", "")
AI_SERVER_URL = os.getenv("AI_SERVER_URL", "")  # e.g. "/ai" or "https://ai.example.ts.net"

# ─── Live streaming (MediaMTX + WebRTC + TURN) ─────────────────────────────────
MEDIAMTX_API_URL        = os.getenv("MEDIAMTX_API_URL", "http://127.0.0.1:9997").rstrip("/")
MEDIAMTX_INTERNAL_TOKEN = os.getenv("MEDIAMTX_INTERNAL_TOKEN", "")
WEBRTC_SIGNALING_PREFIX = os.getenv("WEBRTC_SIGNALING_PREFIX", "/webrtc").rstrip("/")
LIVE_TRANSPORT          = os.getenv("LIVE_TRANSPORT", "webrtc").strip().lower()
if LIVE_TRANSPORT not in {"webrtc", "hls", "auto"}:
    LIVE_TRANSPORT = "webrtc"
LIVE_START_TIMEOUT_S    = int(os.getenv("LIVE_START_TIMEOUT_S", "30"))
LIVE_RECONCILE_INTERVAL_S = float(os.getenv("LIVE_RECONCILE_INTERVAL_S", "2.0"))

STUN_URLS = [
    u.strip() for u in os.getenv("STUN_URLS", "stun:stun.l.google.com:19302").split(",")
    if u.strip()
]
TURN_HOST            = os.getenv("TURN_HOST", "").strip()
TURN_PORT            = int(os.getenv("TURN_PORT", "3478"))
TURN_TLS_PORT        = int(os.getenv("TURN_TLS_PORT", "5349"))
TURN_ENABLE_TLS      = os.getenv("TURN_ENABLE_TLS", "false").lower() in {"1", "true", "yes"}
TURN_SHARED_SECRET   = os.getenv("TURN_SHARED_SECRET", "")
TURN_USERNAME        = os.getenv("TURN_USERNAME", "")
TURN_PASSWORD        = os.getenv("TURN_PASSWORD", "")
TURN_CREDENTIAL_TTL_S = int(os.getenv("TURN_CREDENTIAL_TTL_S", "3600"))

# ─── FFmpeg settings ───────────────────────────────────────────────────────────
# If ffmpeg is not on system PATH, set the FFMPEG_BIN environment variable
# to the full path, e.g. "C:\\ffmpeg\\bin\\ffmpeg.exe"
FFMPEG_BIN = os.getenv("FFMPEG_BIN", "ffmpeg")
FFPROBE_BIN = os.getenv("FFPROBE_BIN", "ffprobe")

# Duration of each HLS segment in seconds (4–6 seconds is standard for VOD)
SEGMENT_DURATION = 4

# Resolutions to generate: (label, width, height, video_bitrate_kbps)
# The label is used in filenames: e.g. seg_00001_360p.ts
RESOLUTIONS = [
    ("360p",  640,  360,  800),
    ("480p",  854,  480, 1400),
    ("720p", 1280,  720, 2800),
]

# ─── Upload validation ─────────────────────────────────────────────────────────
MAX_UPLOAD_SIZE_MB  = 500
ALLOWED_EXTENSIONS  = {".mp4", ".mkv", ".mov", ".avi"}

# ─── CORS ─────────────────────────────────────────────────────────────────────
# Allow all LAN origins so the browser player can fetch HLS files
CORS_ORIGINS = ["*"]
