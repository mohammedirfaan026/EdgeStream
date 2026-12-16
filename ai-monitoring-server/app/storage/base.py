"""
base.py — Abstract telemetry & observability storage interface.

Allows EdgeStream AI Monitoring 2.0 to run on optimized SQLite (WAL) now
and switch to PostgreSQL / TimescaleDB via DATABASE_URL without changing routes or AI logic.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Optional


class TelemetryStorage(ABC):
    """Repository abstraction for high-throughput telemetry, infra metrics, incidents, and model evals."""

    @abstractmethod
    def write_telemetry_batch(self, items: list[dict[str, Any]]) -> dict[str, int]:
        """Persist normalized broadcaster/viewer telemetry samples. Returns {'inserted': int, 'duplicates': int}."""

    @abstractmethod
    def write_host_samples(self, items: list[dict[str, Any]]) -> int:
        """Persist host OS + Docker container snapshots."""

    @abstractmethod
    def write_mediamtx_samples(self, items: list[dict[str, Any]]) -> int:
        """Persist MediaMTX Prometheus/control API snapshots."""

    @abstractmethod
    def write_coturn_samples(self, items: list[dict[str, Any]]) -> int:
        """Persist Coturn relay/STUN snapshots."""

    @abstractmethod
    def write_nginx_samples(self, items: list[dict[str, Any]]) -> int:
        """Persist Nginx structured log aggregate snapshots."""

    @abstractmethod
    def write_model_evaluations(self, items: list[dict[str, Any]]) -> int:
        """Persist model predictions / diagnostic records for governance."""

    @abstractmethod
    def get_recent_telemetry(
        self,
        minutes: int = 15,
        limit: int = 300,
        role: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Return telemetry_samples_v2 rows ordered chronologically ascending."""

    @abstractmethod
    def get_session_timeline(self, session_id: str, limit: int = 180) -> dict[str, Any]:
        """Return session metadata + chronological metric samples + linked incidents."""

    @abstractmethod
    def list_active_broadcasters(self, timeout_s: int = 15) -> list[dict[str, Any]]:
        """Return active broadcaster sessions ordered by last_seen DESC."""

    @abstractmethod
    def list_recent_hosts(self, minutes: int = 15, limit_per_host: int = 60) -> dict[str, Any]:
        """Return latest host snapshot + per-host time series."""

    @abstractmethod
    def get_latest_infra(self, minutes: int = 15, limit: int = 60) -> dict[str, Any]:
        """Return MediaMTX, Coturn, and Nginx latest snapshots and time series."""

    @abstractmethod
    def upsert_incident(self, incident: dict[str, Any]) -> None:
        """Insert or update an incident record."""

    @abstractmethod
    def list_incidents(self, status: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
        """List incidents ordered by last_seen_at DESC."""

    @abstractmethod
    def transition_incident(self, incident_id: str, new_status: str, action_note: Optional[str] = None) -> Optional[dict[str, Any]]:
        """Transition an incident status explicitly."""

    @abstractmethod
    def reconcile_prediction_outcomes(self, lookahead_s: int = 10) -> int:
        """Match past predictions against subsequent telemetry to populate actual_label."""

    @abstractmethod
    def get_governance_summary(self, minutes: int = 60) -> dict[str, Any]:
        """Compute per-task accuracy, FPR/FNR, calibration status, PR-AUC, and feature drift."""

    @abstractmethod
    def prune_retention(self, retention_days: int) -> dict[str, int]:
        """Delete aged telemetry and infra records older than retention_days."""
