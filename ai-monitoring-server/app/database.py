"""
database.py — SQLite connection, WAL tuning, and versioned schema migrations.
"""
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from app import config

DB_PATH = config.DB_PATH
DATA_DIR = config.DATA_DIR

SCHEMA_VERSION = 2


@contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    """
    Yield an optimized SQLite connection and always close it afterward.
    Note: reads module-level DB_PATH dynamically so tests can swap DB_PATH safely.
    """
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-16000")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _ensure_columns(
    conn: sqlite3.Connection, table_name: str, columns: dict[str, str]
) -> None:
    """Safely add new nullable/default columns to an existing SQLite table."""
    existing = {
        row["name"]
        for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    }
    for col_name, col_def in columns.items():
        if col_name not in existing:
            conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")


def init_db() -> None:
    """Create and migrate all v1 + v2 tables idempotently."""
    for d in (DATA_DIR, DB_PATH.parent / "models"):
        d.mkdir(parents=True, exist_ok=True)

    with get_connection() as conn:
        conn.executescript("""
            -- ── Schema migration history ───────────────────────────────────────
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version     INTEGER PRIMARY KEY,
                name        TEXT NOT NULL,
                applied_at  TEXT DEFAULT (datetime('now'))
            );

            -- ── Legacy & core session tables (v1 compatible) ──────────────────
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                video_id   TEXT,
                started_at TEXT DEFAULT (datetime('now')),
                last_seen  TEXT DEFAULT (datetime('now')),
                is_active  INTEGER DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS playback_events (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id        TEXT REFERENCES sessions(session_id),
                recorded_at       TEXT DEFAULT (datetime('now')),
                playback_time_s   REAL,
                buffer_s          REAL,
                bitrate_kbps      REAL,
                dl_speed_kbps     REAL,
                dl_time_ms        REAL,
                is_buffering      INTEGER DEFAULT 0,
                quality_level     INTEGER
            );

            CREATE INDEX IF NOT EXISTS idx_events_session
                ON playback_events (session_id, recorded_at);

            CREATE TABLE IF NOT EXISTS buffering_events (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id       TEXT REFERENCES sessions(session_id),
                occurred_at      TEXT DEFAULT (datetime('now')),
                buffer_before_s  REAL
            );

            CREATE TABLE IF NOT EXISTS predictions (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id      TEXT REFERENCES sessions(session_id),
                predicted_at    TEXT DEFAULT (datetime('now')),
                risk_score      REAL,
                predicted_label INTEGER,
                actual_label    INTEGER,
                model_version   TEXT,
                features_json   TEXT
            );

            CREATE TABLE IF NOT EXISTS cache_stats (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at TEXT DEFAULT (datetime('now')),
                hits        INTEGER DEFAULT 0,
                misses      INTEGER DEFAULT 0,
                total       INTEGER DEFAULT 0,
                source      TEXT DEFAULT 'experiment'
            );

            -- ── EdgeStream Monitoring 2.0 tables ──────────────────────────────
            CREATE TABLE IF NOT EXISTS broadcaster_sessions (
                session_id          TEXT PRIMARY KEY,
                stream_path         TEXT,
                title               TEXT,
                capture_resolution  TEXT,
                capture_fps         REAL,
                quality_profile     TEXT,
                ice_path            TEXT,
                ice_candidate_type  TEXT,
                connection_state    TEXT,
                conn_estab_ms       REAL,
                ice_restarts        INTEGER DEFAULT 0,
                ice_failures        INTEGER DEFAULT 0,
                is_active           INTEGER DEFAULT 1,
                started_at          TEXT DEFAULT (datetime('now')),
                last_seen           TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS telemetry_samples_v2 (
                id                          INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id                  TEXT NOT NULL,
                role                        TEXT NOT NULL DEFAULT 'viewer', -- broadcaster | viewer
                seq_no                      INTEGER NOT NULL DEFAULT 0,
                event_id                    TEXT,
                recorded_at                 TEXT NOT NULL,
                received_at                 TEXT DEFAULT (datetime('now')),
                video_id                    TEXT,
                video_title                 TEXT,
                stream_mode                 TEXT DEFAULT 'live-webrtc',
                transport                   TEXT DEFAULT 'webrtc',
                ice_path                    TEXT,
                ice_candidate_type          TEXT,
                selected_pair_id            TEXT,
                connection_state            TEXT,
                conn_estab_ms               REAL,
                startup_time_ms             REAL,
                ice_restarts                INTEGER,
                ice_failures                INTEGER,
                resolution                  TEXT,
                fps                         REAL,
                bitrate_kbps                REAL,
                audio_bitrate_kbps          REAL,
                outgoing_bitrate_kbps       REAL,
                available_bw_kbps           REAL,
                packet_loss_pct             REAL,
                retransmissions_delta       INTEGER,
                nack_delta                  INTEGER,
                packets_discarded_delta     INTEGER,
                rtt_ms                      REAL,
                jitter_ms                   REAL,
                jitter_buffer_delay_ms      REAL,
                jitter_buffer_target_ms     REAL,
                frames_captured_delta       INTEGER,
                frames_encoded_delta        INTEGER,
                frames_sent_delta           INTEGER,
                frames_decoded_delta        INTEGER,
                frames_rendered_delta       INTEGER,
                dropped_frames_delta        INTEGER,
                freeze_count_delta          INTEGER,
                freeze_duration_ms          REAL,
                audio_concealment_pct       REAL,
                encoding_delay_ms           REAL,
                quality_limitation          TEXT,
                buffering_duration_ms       REAL,
                live_edge_latency_ms        REAL,
                is_buffering                INTEGER DEFAULT 0,
                is_paused                   INTEGER DEFAULT 0,
                diagnosis_code              TEXT,
                risk_score                  REAL,
                is_synthetic                INTEGER DEFAULT 0,
                metrics_json                TEXT
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_telv2_dedup
                ON telemetry_samples_v2 (session_id, role, seq_no)
                WHERE seq_no > 0;

            CREATE INDEX IF NOT EXISTS idx_telv2_session_time
                ON telemetry_samples_v2 (session_id, recorded_at DESC);

            CREATE INDEX IF NOT EXISTS idx_telv2_role_time
                ON telemetry_samples_v2 (role, recorded_at DESC);

            CREATE TABLE IF NOT EXISTS host_metrics (
                id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                host_id                TEXT NOT NULL,
                hostname               TEXT,
                os_name                TEXT,
                role                   TEXT,
                recorded_at            TEXT NOT NULL,
                cpu_pct                REAL,
                ram_used_mb            REAL,
                ram_total_mb           REAL,
                ram_pct                REAL,
                disk_used_pct          REAL,
                disk_read_kbps         REAL,
                disk_write_kbps        REAL,
                net_rx_kbps            REAL,
                net_tx_kbps            REAL,
                net_err_delta          INTEGER,
                net_drop_delta         INTEGER,
                uptime_s               REAL,
                docker_containers_json TEXT,
                process_stats_json     TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_host_metrics_time
                ON host_metrics (host_id, recorded_at DESC);

            CREATE TABLE IF NOT EXISTS mediamtx_metrics (
                id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at             TEXT NOT NULL,
                reachable               INTEGER DEFAULT 1,
                active_paths            INTEGER DEFAULT 0,
                publishers              INTEGER DEFAULT 0,
                readers                 INTEGER DEFAULT 0,
                webrtc_sessions         INTEGER DEFAULT 0,
                bytes_in_delta          INTEGER,
                bytes_out_delta         INTEGER,
                rtp_packets_in_delta    INTEGER,
                rtp_packets_out_delta   INTEGER,
                rtp_lost_delta          INTEGER,
                jitter_ms               REAL,
                discarded_frames_delta  INTEGER,
                media_errors_delta      INTEGER,
                raw_json                TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_mediamtx_time
                ON mediamtx_metrics (recorded_at DESC);

            CREATE TABLE IF NOT EXISTS coturn_metrics (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at          TEXT NOT NULL,
                reachable            INTEGER DEFAULT 1,
                stun_rtt_ms          REAL,
                active_allocations   INTEGER DEFAULT 0,
                active_relays        INTEGER DEFAULT 0,
                auth_failures_delta  INTEGER DEFAULT 0,
                relay_bytes_delta    INTEGER DEFAULT 0,
                error_count_delta    INTEGER DEFAULT 0,
                raw_json             TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_coturn_time
                ON coturn_metrics (recorded_at DESC);

            CREATE TABLE IF NOT EXISTS nginx_metrics (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at      TEXT NOT NULL,
                window_s         REAL DEFAULT 5.0,
                request_count    INTEGER DEFAULT 0,
                p50_ms           REAL,
                p95_ms           REAL,
                p99_ms           REAL,
                upstream_p95_ms  REAL,
                status_2xx       INTEGER DEFAULT 0,
                status_4xx       INTEGER DEFAULT 0,
                status_5xx       INTEGER DEFAULT 0,
                upstream_errors  INTEGER DEFAULT 0,
                bytes_sent       INTEGER DEFAULT 0,
                top_paths_json   TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_nginx_time
                ON nginx_metrics (recorded_at DESC);

            CREATE TABLE IF NOT EXISTS incidents (
                incident_id           TEXT PRIMARY KEY,
                dedup_key             TEXT NOT NULL,
                first_seen_at         TEXT NOT NULL,
                last_seen_at          TEXT NOT NULL,
                recovered_at          TEXT,
                status                TEXT NOT NULL CHECK (status IN ('detected', 'investigating', 'degraded', 'resolved')),
                severity              TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'high', 'critical')),
                component             TEXT NOT NULL,
                affected_sessions_json TEXT DEFAULT '[]',
                probable_root_cause   TEXT NOT NULL,
                evidence_json         TEXT DEFAULT '[]',
                alternative_causes_json TEXT DEFAULT '[]',
                confidence            REAL DEFAULT 0.5,
                recommended_action    TEXT,
                auto_remediation_safe INTEGER DEFAULT 0,
                cooldown_until        TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_incidents_status
                ON incidents (status, last_seen_at DESC);

            CREATE TABLE IF NOT EXISTS model_evaluations (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                prediction_id    TEXT,
                session_id       TEXT NOT NULL,
                task             TEXT NOT NULL, -- vod_buffering | live_webrtc_risk | root_cause
                model_version    TEXT NOT NULL,
                predicted_at     TEXT NOT NULL,
                risk_score       REAL,
                calibrated       INTEGER DEFAULT 0,
                predicted_label  INTEGER,
                actual_label     INTEGER,
                diagnosed_cause  TEXT,
                actual_cause     TEXT,
                latency_ms       REAL,
                features_json    TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_model_eval_task_time
                ON model_evaluations (task, predicted_at DESC);
        """)

        _ensure_columns(
            conn,
            "sessions",
            {
                "video_title": "TEXT",
                "stream_mode": "TEXT DEFAULT 'vod'",
                "device_type": "TEXT",
                "device_os": "TEXT",
                "browser": "TEXT",
                "delivery_method": "TEXT",
                "ice_path": "TEXT",
                "resolution": "TEXT",
                "last_cache_status": "TEXT",
                "is_paused": "INTEGER DEFAULT 0",
                "ice_candidate_type": "TEXT",
                "diagnosis_code": "TEXT",
            },
        )
        _ensure_columns(
            conn,
            "playback_events",
            {
                "stream_mode": "TEXT DEFAULT 'vod'",
                "cache_status": "TEXT",
                "resolution": "TEXT",
                "packet_loss_pct": "REAL",
                "rtt_ms": "REAL",
                "dropped_frames": "INTEGER",
                "is_paused": "INTEGER DEFAULT 0",
                "jitter_ms": "REAL",
                "retransmissions_delta": "INTEGER",
                "frames_received_delta": "INTEGER",
                "frames_decoded_delta": "INTEGER",
                "dropped_frames_delta": "INTEGER",
                "freeze_count_delta": "INTEGER",
                "freeze_duration_ms": "REAL",
                "jitter_buffer_delay_ms": "REAL",
                "available_outgoing_bitrate_kbps": "REAL",
                "outgoing_bitrate_kbps": "REAL",
                "playback_latency_ms": "REAL",
                "buffering_duration_ms": "REAL",
                "ice_candidate_type": "TEXT",
                "diagnosis_code": "TEXT",
            },
        )

        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, name) VALUES (?, ?)",
            (1, "v1_core_monitoring"),
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, name) VALUES (?, ?)",
            (2, "v2_observability_diagnostics_incidents"),
        )
