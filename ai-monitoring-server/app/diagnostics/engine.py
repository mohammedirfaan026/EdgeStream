"""Central Diagnostics Engine coordinator bridging telemetry pipeline -> anomaly -> RCA -> incidents."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from typing import Any

from app import config, database
from app.diagnostics.anomaly import AnomalyDetector, AnomalyEvent
from app.diagnostics.incidents import IncidentManager
from app.diagnostics.predictor import PredictiveMonitor
from app.diagnostics.rca import RootCauseAnalyzer, RootCauseFinding
from app.diagnostics.recommender import RecommendationEngine
from app.observability.metrics_registry import registry
from app.storage.sqlite_store import utc_iso


def _utc_iso() -> str:
    return utc_iso()


class DiagnosticsEngine:
    """Thread-safe coordinator evaluated on flushed telemetry & infrastructure polls."""

    def __init__(self) -> None:
        self.anomaly_detector = AnomalyDetector()
        self.rca = RootCauseAnalyzer()
        self.recommender = RecommendationEngine()
        self.incidents = IncidentManager()
        self.predictor = PredictiveMonitor()

        self._lock = threading.Lock()
        self._latest_mediamtx: dict[str, Any] | None = None
        self._latest_coturn: dict[str, Any] | None = None
        self._latest_nginx: dict[str, Any] | None = None
        self._latest_hosts: dict[str, dict[str, Any]] = {}
        self._origin_ok: bool | None = None
        self._latest_findings: list[dict[str, Any]] = []
        self._latest_anomalies: list[dict[str, Any]] = []
        self._session_predictions: dict[str, dict[str, Any]] = {}

    def update_infra(
        self,
        mediamtx: dict[str, Any] | None = None,
        coturn: dict[str, Any] | None = None,
        nginx: dict[str, Any] | None = None,
        host: dict[str, Any] | None = None,
        origin_ok: bool | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if mediamtx is not None:
                self._latest_mediamtx = mediamtx
                registry.set_gauge("edgestream_mediamtx_reachable", "MediaMTX reachability (1=up,0=down)", 1.0 if mediamtx.get("reachable") else 0.0)
                registry.set_gauge("edgestream_mediamtx_webrtc_sessions", "Active MediaMTX WebRTC sessions", float(mediamtx.get("webrtc_sessions") or 0))
            if coturn is not None:
                self._latest_coturn = coturn
                registry.set_gauge("edgestream_coturn_reachable", "Coturn STUN/TURN reachability", 1.0 if coturn.get("reachable") else 0.0)
                registry.set_gauge("edgestream_coturn_active_allocations", "Coturn active TURN allocations", float(coturn.get("active_allocations") or 0))
            if nginx is not None:
                self._latest_nginx = nginx
                if nginx.get("p95_ms") is not None:
                    registry.set_gauge("edgestream_nginx_p95_ms", "Nginx p95 request latency in ms", float(nginx["p95_ms"]))
            if host is not None:
                hid = str(host.get("host_id") or "local")
                self._latest_hosts[hid] = host
                role = str(host.get("role") or "unknown")
                if host.get("cpu_pct") is not None:
                    registry.set_gauge("edgestream_host_cpu_pct", "Host CPU utilization percent", float(host["cpu_pct"]), {"host_id": hid, "role": role})
                if host.get("ram_pct") is not None:
                    registry.set_gauge("edgestream_host_ram_pct", "Host RAM utilization percent", float(host["ram_pct"]), {"host_id": hid, "role": role})
            if origin_ok is not None:
                self._origin_ok = origin_ok

            return self._evaluate_locked([], None)

    def process_telemetry_batch(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not items:
            return []
        broadcaster_latest: dict[str, Any] | None = None
        viewers_latest: dict[str, dict[str, Any]] = {}
        for item in items:
            role = str(item.get("role") or "viewer").lower()
            sid = str(item.get("session_id") or "")
            if not sid:
                continue
            if role == "broadcaster":
                broadcaster_latest = item
            else:
                viewers_latest[sid] = item

        with self._lock:
            return self._evaluate_locked(list(viewers_latest.values()), broadcaster_latest)

    def _evaluate_locked(
        self,
        viewers: list[dict[str, Any]],
        broadcaster: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        anomalies: list[AnomalyEvent] = []

        if broadcaster is not None:
            anomalies.extend(self.anomaly_detector.inspect_broadcaster(broadcaster))

        for v in viewers:
            anomalies.extend(self.anomaly_detector.inspect_viewer(v))
            pred = self.predictor.predict_live_webrtc_risk(
                v,
                host_sample=next(iter(self._latest_hosts.values()), None),
                mediamtx_sample=self._latest_mediamtx,
                record_audit=False,
            )
            sid = str(v.get("session_id") or "")
            if sid:
                self._session_predictions[sid] = pred
                # Also increment low-cardinality fallback prediction metrics safely
                if pred["impending_freeze"]:
                    registry.inc("edgestream_predictions_high_risk_total", "Total high-risk freeze predictions", labels={"task": "live_webrtc_risk"})

        anomalies.extend(
            self.anomaly_detector.inspect_infra(
                mediamtx=self._latest_mediamtx,
                coturn=self._latest_coturn,
                nginx=self._latest_nginx,
                hosts=list(self._latest_hosts.values()),
                origin_ok=self._origin_ok,
            )
        )

        # Pull latest active broadcaster from DB if current tick only saw viewers
        if broadcaster is None:
            try:
                with database.get_connection() as conn:
                    row = conn.execute(
                        "SELECT * FROM broadcaster_sessions WHERE is_active = 1 ORDER BY last_seen DESC LIMIT 1"
                    ).fetchone()
                    if row:
                        broadcaster = dict(row)
            except Exception:
                broadcaster = None

        findings: list[RootCauseFinding] = self.rca.analyze(
            anomalies=anomalies,
            viewers=viewers,
            broadcaster=broadcaster,
            mediamtx=self._latest_mediamtx,
            coturn=self._latest_coturn,
            nginx=self._latest_nginx,
            hosts=list(self._latest_hosts.values()),
            origin_ok=self._origin_ok,
        )

        self._latest_anomalies = [a.to_dict() for a in anomalies[-30:]]
        self._latest_findings = [
            {**f.to_dict(), "recommendation": self.recommender.recommend(f)}
            for f in findings
        ]

        return self.incidents.process_findings(findings)

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "anomalies": list(self._latest_anomalies),
                "findings": list(self._latest_findings),
                "session_predictions": dict(self._session_predictions),
                "mediamtx": self._latest_mediamtx,
                "coturn": self._latest_coturn,
                "nginx": self._latest_nginx,
                "hosts": list(self._latest_hosts.values()),
                "origin_ok": self._origin_ok,
                "evaluated_at": _utc_iso(),
            }


diagnostics_engine = DiagnosticsEngine()
