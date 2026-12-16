"""
postgres_store.py — PostgreSQL / TimescaleDB storage adapter & migration blueprint.

Used automatically when DATABASE_URL is configured (e.g. postgresql://user:pass@host:5432/edgestream).
In offline single-host deployments without Postgres drivers, SQLite WAL storage is used by default.
"""
from __future__ import annotations

from typing import Any, Optional

from app.storage.base import TelemetryStorage

TIMESCALE_MIGRATION_SQL = """
-- EdgeStream AI Monitoring 2.0 — PostgreSQL + TimescaleDB schema
CREATE TABLE IF NOT EXISTS telemetry_samples_v2 (
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    seq_no BIGINT NOT NULL DEFAULT 0,
    event_id TEXT,
    recorded_at TIMESTAMPTZ NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    video_id TEXT,
    stream_mode TEXT,
    transport TEXT,
    ice_path TEXT,
    ice_candidate_type TEXT,
    bitrate_kbps DOUBLE PRECISION,
    outgoing_bitrate_kbps DOUBLE PRECISION,
    packet_loss_pct DOUBLE PRECISION,
    rtt_ms DOUBLE PRECISION,
    jitter_ms DOUBLE PRECISION,
    jitter_buffer_delay_ms DOUBLE PRECISION,
    fps DOUBLE PRECISION,
    dropped_frames_delta INTEGER,
    freeze_count_delta INTEGER,
    freeze_duration_ms DOUBLE PRECISION,
    encoding_delay_ms DOUBLE PRECISION,
    quality_limitation TEXT,
    diagnosis_code TEXT,
    risk_score DOUBLE PRECISION,
    is_synthetic BOOLEAN DEFAULT FALSE,
    metrics_json JSONB DEFAULT '{}'::jsonb
);
SELECT create_hypertable('telemetry_samples_v2', 'recorded_at', if_not_exists => TRUE);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pg_telv2_dedup ON telemetry_samples_v2 (session_id, role, seq_no, recorded_at) WHERE seq_no > 0;
"""


class PostgresStorage(TelemetryStorage):
    """TimescaleDB/PostgreSQL adapter sharing the exact TelemetryStorage contract."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        try:
            import psycopg  # type: ignore  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "DATABASE_URL is configured for PostgreSQL, but 'psycopg' is not installed. "
                "Install 'psycopg[binary]' or unset DATABASE_URL to use SQLite WAL."
            ) from exc

    def _not_configured(self, op: str) -> Any:
        raise NotImplementedError(f"PostgresStorage.{op} requires active psycopg pool & migrated schema.")

    def write_telemetry_batch(self, items: list[dict[str, Any]]) -> dict[str, int]:
        return self._not_configured("write_telemetry_batch")

    def write_host_samples(self, items: list[dict[str, Any]]) -> int:
        return self._not_configured("write_host_samples")

    def write_mediamtx_samples(self, items: list[dict[str, Any]]) -> int:
        return self._not_configured("write_mediamtx_samples")

    def write_coturn_samples(self, items: list[dict[str, Any]]) -> int:
        return self._not_configured("write_coturn_samples")

    def write_nginx_samples(self, items: list[dict[str, Any]]) -> int:
        return self._not_configured("write_nginx_samples")

    def write_model_evaluations(self, items: list[dict[str, Any]]) -> int:
        return self._not_configured("write_model_evaluations")

    def get_recent_telemetry(self, minutes: int = 15, limit: int = 300, role: Optional[str] = None, session_id: Optional[str] = None) -> list[dict[str, Any]]:
        return self._not_configured("get_recent_telemetry")

    def get_session_timeline(self, session_id: str, limit: int = 180) -> dict[str, Any]:
        return self._not_configured("get_session_timeline")

    def list_active_broadcasters(self, timeout_s: int = 15) -> list[dict[str, Any]]:
        return self._not_configured("list_active_broadcasters")

    def list_recent_hosts(self, minutes: int = 15, limit_per_host: int = 60) -> dict[str, Any]:
        return self._not_configured("list_recent_hosts")

    def get_latest_infra(self, minutes: int = 15, limit: int = 60) -> dict[str, Any]:
        return self._not_configured("get_latest_infra")

    def upsert_incident(self, incident: dict[str, Any]) -> None:
        self._not_configured("upsert_incident")

    def list_incidents(self, status: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
        return self._not_configured("list_incidents")

    def transition_incident(self, incident_id: str, new_status: str, action_note: Optional[str] = None) -> Optional[dict[str, Any]]:
        return self._not_configured("transition_incident")

    def reconcile_prediction_outcomes(self, lookahead_s: int = 10) -> int:
        return self._not_configured("reconcile_prediction_outcomes")

    def get_governance_summary(self, minutes: int = 60) -> dict[str, Any]:
        return self._not_configured("get_governance_summary")

    def prune_retention(self, retention_days: int) -> dict[str, int]:
        return self._not_configured("prune_retention")
