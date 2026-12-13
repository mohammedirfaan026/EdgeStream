"""
database.py — SQLite connection and schema initialisation.

Tables:
  videos           — video metadata (title, status, resolutions, etc.)
  processing_jobs  — FFmpeg job tracking (progress, errors)
  live_sessions    — ephemeral live broadcast sessions (one active at a time)

Call init_db() once at server startup (done in main.py).
Use get_connection() anywhere you need a DB handle; it sets row_factory
so results come back as dict-like objects.
"""
import sqlite3
from contextlib import contextmanager
from collections.abc import Iterator
from app.config import DB_PATH


@contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    """
    Yield an open SQLite connection and close it after the operation.
    row_factory = sqlite3.Row lets callers access columns by name. WAL journal
    mode allows concurrent readers alongside a writer.
    """
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """
    Create all tables if they do not already exist.
    Safe to call multiple times — uses CREATE TABLE IF NOT EXISTS.
    Called once when the FastAPI application starts.
    """
    UPLOAD_DIR = DB_PATH.parent / "uploads"
    PROCESSED_DIR = DB_PATH.parent / "processed"
    STATIC_DIR = DB_PATH.parent / "static"

    # Ensure runtime directories exist
    for d in (UPLOAD_DIR, PROCESSED_DIR, STATIC_DIR):
        d.mkdir(parents=True, exist_ok=True)

    with get_connection() as conn:
        conn.executescript("""
            -- ── Videos table ────────────────────────────────────────────────
            CREATE TABLE IF NOT EXISTS videos (
                video_id    TEXT PRIMARY KEY,
                title       TEXT NOT NULL,
                description TEXT DEFAULT '',
                duration_s  REAL,
                -- JSON array stored as text, e.g. '["360p","480p","720p"]'
                resolutions TEXT DEFAULT '[]',
                -- processing | ready | failed
                status      TEXT DEFAULT 'processing',
                hls_path    TEXT,
                created_at  TEXT DEFAULT (datetime('now'))
            );

            -- ── Processing jobs table ────────────────────────────────────────
            CREATE TABLE IF NOT EXISTS processing_jobs (
                job_id      TEXT PRIMARY KEY,
                video_id    TEXT REFERENCES videos(video_id) ON DELETE CASCADE,
                -- queued | processing | ready | failed
                status      TEXT DEFAULT 'queued',
                progress    INTEGER DEFAULT 0,   -- 0–100
                error_msg   TEXT,
                started_at  TEXT DEFAULT (datetime('now')),
                finished_at TEXT
            );

            -- ── Live broadcast sessions table ────────────────────────────────
            -- Ephemeral live broadcasts only; never archived into VOD tables.
            CREATE TABLE IF NOT EXISTS live_sessions (
                session_id    TEXT PRIMARY KEY,
                title         TEXT NOT NULL,
                description   TEXT DEFAULT '',
                stream_path   TEXT NOT NULL UNIQUE,
                -- starting | live | ended | failed
                status        TEXT NOT NULL CHECK (status IN ('starting', 'live', 'ended', 'failed')),
                publish_token TEXT NOT NULL,
                error_msg     TEXT,
                created_at    TEXT NOT NULL DEFAULT (datetime('now')),
                started_at    TEXT,
                ended_at      TEXT,
                updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
            );

            -- Enforce at most one active ('starting' or 'live') session at DB level.
            CREATE UNIQUE INDEX IF NOT EXISTS idx_live_sessions_single_active
            ON live_sessions ((1))
            WHERE status IN ('starting', 'live');
        """)
