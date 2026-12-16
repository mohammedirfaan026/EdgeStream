"""
sqlite_store.py — Tuned SQLite WAL implementation of TelemetryStorage.
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.database import get_connection
from app.storage.base import TelemetryStorage


def utc_iso(dt: Optional[datetime] = None) -> str:
    d = dt or datetime.now(timezone.utc)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def normalize_ts(raw: Optional[str], fallback: Optional[str] = None) -> str:
    if not raw:
        return fallback or utc_iso()
    s = str(raw).strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return utc_iso(dt)
    except ValueError:
        return fallback or utc_iso()


def _cutoff_iso(minutes: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=max(1, minutes))).strftime("%Y-%m-%d %H:%M:%S")


def _safe_json_loads(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _compute_pr_auc(pairs: list[tuple[float, int]]) -> Optional[float]:
    """Compute step/trapezoidal Precision-Recall AUC when both classes exist."""
    total_pos = sum(1 for _, y in pairs if y == 1)
    total_neg = sum(1 for _, y in pairs if y == 0)
    if total_pos == 0 or total_neg == 0:
        return None
    ranked = sorted(pairs, key=lambda p: p[0], reverse=True)
    tp = 0
    fp = 0
    prev_recall = 0.0
    prev_prec = 1.0
    area = 0.0
    for _, y in ranked:
        if y == 1:
            tp += 1
        else:
            fp += 1
        recall = tp / total_pos
        prec = tp / max(1, tp + fp)
        area += (recall - prev_recall) * (prec + prev_prec) / 2.0
        prev_recall = recall
        prev_prec = prec
    return round(max(0.0, min(1.0, area)), 4)


def _compute_ece(pairs: list[tuple[float, int]], bins: int = 5) -> Optional[float]:
    if len(pairs) < 20:
        return None
    ece = 0.0
    n = len(pairs)
    for idx in range(bins):
        lo = idx / bins
        hi = (idx + 1) / bins
        bucket = [
            (score, y)
            for score, y in pairs
            if (lo <= score < hi) or (idx == bins - 1 and score == 1.0)
        ]
        if not bucket:
            continue
        avg_conf = sum(s for s, _ in bucket) / len(bucket)
        avg_acc = sum(y for _, y in bucket) / len(bucket)
        ece += (len(bucket) / n) * abs(avg_conf - avg_acc)
    return round(ece, 4)


class SqliteStorage(TelemetryStorage):
    """High-throughput batched SQLite WAL repository."""

    def write_telemetry_batch(self, items: list[dict[str, Any]]) -> dict[str, int]:
        if not items:
            return {"inserted": 0, "duplicates": 0}

        inserted = 0
        duplicates = 0
        now_iso = utc_iso()

        with get_connection() as conn:
            for item in items:
                sid = str(item.get("session_id") or "").strip()
                if not sid:
                    continue
                role = "broadcaster" if item.get("role") == "broadcaster" else "viewer"
                rec_at = normalize_ts(item.get("recorded_at"), now_iso)
                seq_no = int(item.get("seq_no") or 0)

                if role == "broadcaster":
                    conn.execute(
                        """
                        INSERT INTO broadcaster_sessions
                            (session_id, stream_path, title, capture_resolution, capture_fps,
                             quality_profile, ice_path, ice_candidate_type, connection_state,
                             conn_estab_ms, ice_restarts, ice_failures, is_active, started_at, last_seen)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                        ON CONFLICT(session_id) DO UPDATE SET
                            stream_path        = COALESCE(excluded.stream_path, broadcaster_sessions.stream_path),
                            title              = COALESCE(excluded.title, broadcaster_sessions.title),
                            capture_resolution = COALESCE(excluded.capture_resolution, broadcaster_sessions.capture_resolution),
                            capture_fps        = COALESCE(excluded.capture_fps, broadcaster_sessions.capture_fps),
                            quality_profile    = COALESCE(excluded.quality_profile, broadcaster_sessions.quality_profile),
                            ice_path           = COALESCE(excluded.ice_path, broadcaster_sessions.ice_path),
                            ice_candidate_type = COALESCE(excluded.ice_candidate_type, broadcaster_sessions.ice_candidate_type),
                            connection_state   = COALESCE(excluded.connection_state, broadcaster_sessions.connection_state),
                            conn_estab_ms      = COALESCE(excluded.conn_estab_ms, broadcaster_sessions.conn_estab_ms),
                            ice_restarts       = COALESCE(excluded.ice_restarts, broadcaster_sessions.ice_restarts),
                            ice_failures       = COALESCE(excluded.ice_failures, broadcaster_sessions.ice_failures),
                            is_active          = CASE WHEN excluded.connection_state = 'closed' THEN 0 ELSE 1 END,
                            last_seen          = excluded.last_seen
                        """,
                        (
                            sid,
                            item.get("video_id") or item.get("stream_path"),
                            item.get("video_title") or item.get("title"),
                            item.get("resolution"),
                            item.get("fps"),
                            item.get("quality_profile"),
                            item.get("ice_path"),
                            item.get("ice_candidate_type"),
                            item.get("connection_state"),
                            item.get("conn_estab_ms"),
                            item.get("ice_restarts") if item.get("ice_restarts") is not None else 0,
                            item.get("ice_failures") if item.get("ice_failures") is not None else 0,
                            rec_at,
                            now_iso,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO sessions
                            (session_id, video_id, video_title, stream_mode, device_type,
                             device_os, browser, delivery_method, ice_path, resolution,
                             is_paused, ice_candidate_type, diagnosis_code, started_at, last_seen, is_active)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                        ON CONFLICT(session_id) DO UPDATE SET
                            video_id           = COALESCE(excluded.video_id, sessions.video_id),
                            video_title        = COALESCE(excluded.video_title, sessions.video_title),
                            stream_mode        = COALESCE(excluded.stream_mode, sessions.stream_mode),
                            device_type        = COALESCE(excluded.device_type, sessions.device_type),
                            device_os          = COALESCE(excluded.device_os, sessions.device_os),
                            browser            = COALESCE(excluded.browser, sessions.browser),
                            delivery_method    = COALESCE(excluded.delivery_method, sessions.delivery_method),
                            ice_path           = COALESCE(excluded.ice_path, sessions.ice_path),
                            resolution         = COALESCE(excluded.resolution, sessions.resolution),
                            is_paused          = COALESCE(excluded.is_paused, sessions.is_paused),
                            ice_candidate_type = COALESCE(excluded.ice_candidate_type, sessions.ice_candidate_type),
                            diagnosis_code     = COALESCE(excluded.diagnosis_code, sessions.diagnosis_code),
                            last_seen          = excluded.last_seen,
                            is_active          = CASE WHEN ? IN ('closed', 'disconnected') THEN 0 ELSE 1 END
                        """,
                        (
                            sid,
                            item.get("video_id"),
                            item.get("video_title"),
                            item.get("stream_mode") or "live-webrtc",
                            item.get("device_type"),
                            item.get("device_os"),
                            item.get("browser"),
                            item.get("transport") or item.get("delivery_method"),
                            item.get("ice_path"),
                            item.get("resolution"),
                            1 if item.get("is_paused") else 0,
                            item.get("ice_candidate_type"),
                            item.get("diagnosis_code"),
                            now_iso,
                            now_iso,
                            item.get("connection_state") or item.get("event_type"),
                        ),
                    )

                before_changes = conn.total_changes
                conn.execute(
                    """
                    INSERT OR IGNORE INTO telemetry_samples_v2 (
                        session_id, role, seq_no, event_id, recorded_at, received_at,
                        video_id, video_title, stream_mode, transport, ice_path,
                        ice_candidate_type, selected_pair_id, connection_state, conn_estab_ms,
                        startup_time_ms, ice_restarts, ice_failures, resolution, fps,
                        bitrate_kbps, audio_bitrate_kbps, outgoing_bitrate_kbps, available_bw_kbps,
                        packet_loss_pct, retransmissions_delta, nack_delta, packets_discarded_delta,
                        rtt_ms, jitter_ms, jitter_buffer_delay_ms, jitter_buffer_target_ms,
                        frames_captured_delta, frames_encoded_delta, frames_sent_delta,
                        frames_decoded_delta, frames_rendered_delta, dropped_frames_delta,
                        freeze_count_delta, freeze_duration_ms, audio_concealment_pct,
                        encoding_delay_ms, quality_limitation, buffering_duration_ms,
                        live_edge_latency_ms, is_buffering, is_paused, diagnosis_code,
                        risk_score, is_synthetic, metrics_json
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        sid,
                        role,
                        seq_no,
                        item.get("event_id"),
                        rec_at,
                        now_iso,
                        item.get("video_id"),
                        item.get("video_title"),
                        item.get("stream_mode") or "live-webrtc",
                        item.get("transport") or "webrtc",
                        item.get("ice_path"),
                        item.get("ice_candidate_type"),
                        item.get("selected_pair_id"),
                        item.get("connection_state"),
                        item.get("conn_estab_ms"),
                        item.get("startup_time_ms"),
                        item.get("ice_restarts"),
                        item.get("ice_failures"),
                        item.get("resolution"),
                        item.get("fps"),
                        item.get("bitrate_kbps"),
                        item.get("audio_bitrate_kbps"),
                        item.get("outgoing_bitrate_kbps"),
                        item.get("available_bw_kbps"),
                        item.get("packet_loss_pct"),
                        item.get("retransmissions_delta"),
                        item.get("nack_delta"),
                        item.get("packets_discarded_delta"),
                        item.get("rtt_ms"),
                        item.get("jitter_ms"),
                        item.get("jitter_buffer_delay_ms"),
                        item.get("jitter_buffer_target_ms"),
                        item.get("frames_captured_delta"),
                        item.get("frames_encoded_delta"),
                        item.get("frames_sent_delta"),
                        item.get("frames_decoded_delta"),
                        item.get("frames_rendered_delta"),
                        item.get("dropped_frames_delta"),
                        item.get("freeze_count_delta"),
                        item.get("freeze_duration_ms"),
                        item.get("audio_concealment_pct"),
                        item.get("encoding_delay_ms"),
                        item.get("quality_limitation"),
                        item.get("buffering_duration_ms"),
                        item.get("live_edge_latency_ms"),
                        1 if item.get("is_buffering") else 0,
                        1 if item.get("is_paused") else 0,
                        item.get("diagnosis_code"),
                        item.get("risk_score"),
                        1 if item.get("is_synthetic") else 0,
                        json.dumps(item.get("extra_metrics") or {}, separators=(",", ":")),
                    ),
                )
                if conn.total_changes > before_changes:
                    inserted += 1
                else:
                    duplicates += 1

        return {"inserted": inserted, "duplicates": duplicates}

    def write_host_samples(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        now_iso = utc_iso()
        with get_connection() as conn:
            conn.executemany(
                """
                INSERT INTO host_metrics (
                    host_id, hostname, os_name, role, recorded_at, cpu_pct,
                    ram_used_mb, ram_total_mb, ram_pct, disk_used_pct,
                    disk_read_kbps, disk_write_kbps, net_rx_kbps, net_tx_kbps,
                    net_err_delta, net_drop_delta, uptime_s, docker_containers_json,
                    process_stats_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        str(x.get("host_id") or "local"),
                        x.get("hostname"),
                        x.get("os_name"),
                        x.get("role") or "unknown",
                        str(x.get("recorded_at") or now_iso),
                        x.get("cpu_pct"),
                        x.get("ram_used_mb"),
                        x.get("ram_total_mb"),
                        x.get("ram_pct"),
                        x.get("disk_used_pct"),
                        x.get("disk_read_kbps"),
                        x.get("disk_write_kbps"),
                        x.get("net_rx_kbps"),
                        x.get("net_tx_kbps"),
                        x.get("net_err_delta"),
                        x.get("net_drop_delta"),
                        x.get("uptime_s"),
                        json.dumps(x.get("docker_containers") or [], separators=(",", ":")),
                        json.dumps(x.get("process_stats") or {}, separators=(",", ":")),
                    )
                    for x in items
                ],
            )
        return len(items)

    def write_mediamtx_samples(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        now_iso = utc_iso()
        with get_connection() as conn:
            conn.executemany(
                """
                INSERT INTO mediamtx_metrics (
                    recorded_at, reachable, active_paths, publishers, readers,
                    webrtc_sessions, bytes_in_delta, bytes_out_delta,
                    rtp_packets_in_delta, rtp_packets_out_delta, rtp_lost_delta,
                    jitter_ms, discarded_frames_delta, media_errors_delta, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        str(x.get("recorded_at") or now_iso),
                        1 if x.get("reachable", True) else 0,
                        int(x.get("active_paths") or 0),
                        int(x.get("publishers") or 0),
                        int(x.get("readers") or 0),
                        int(x.get("webrtc_sessions") or 0),
                        x.get("bytes_in_delta"),
                        x.get("bytes_out_delta"),
                        x.get("rtp_packets_in_delta"),
                        x.get("rtp_packets_out_delta"),
                        x.get("rtp_lost_delta"),
                        x.get("jitter_ms"),
                        x.get("discarded_frames_delta"),
                        x.get("media_errors_delta"),
                        json.dumps(x.get("raw") or {}, separators=(",", ":")),
                    )
                    for x in items
                ],
            )
        return len(items)

    def write_coturn_samples(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        now_iso = utc_iso()
        with get_connection() as conn:
            conn.executemany(
                """
                INSERT INTO coturn_metrics (
                    recorded_at, reachable, stun_rtt_ms, active_allocations,
                    active_relays, auth_failures_delta, relay_bytes_delta,
                    error_count_delta, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        str(x.get("recorded_at") or now_iso),
                        1 if x.get("reachable", True) else 0,
                        x.get("stun_rtt_ms"),
                        int(x.get("active_allocations") or 0),
                        int(x.get("active_relays") or 0),
                        int(x.get("auth_failures_delta") or 0),
                        int(x.get("relay_bytes_delta") or 0),
                        int(x.get("error_count_delta") or 0),
                        json.dumps(x.get("raw") or {}, separators=(",", ":")),
                    )
                    for x in items
                ],
            )
        return len(items)

    def write_nginx_samples(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        now_iso = utc_iso()
        with get_connection() as conn:
            conn.executemany(
                """
                INSERT INTO nginx_metrics (
                    recorded_at, window_s, request_count, p50_ms, p95_ms, p99_ms,
                    upstream_p95_ms, status_2xx, status_4xx, status_5xx,
                    upstream_errors, bytes_sent, top_paths_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        str(x.get("recorded_at") or now_iso),
                        float(x.get("window_s") or 5.0),
                        int(x.get("request_count") or 0),
                        x.get("p50_ms"),
                        x.get("p95_ms"),
                        x.get("p99_ms"),
                        x.get("upstream_p95_ms"),
                        int(x.get("status_2xx") or 0),
                        int(x.get("status_4xx") or 0),
                        int(x.get("status_5xx") or 0),
                        int(x.get("upstream_errors") or 0),
                        int(x.get("bytes_sent") or 0),
                        json.dumps(x.get("top_paths") or [], separators=(",", ":")),
                    )
                    for x in items
                ],
            )
        return len(items)

    def write_model_evaluations(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        now_iso = utc_iso()
        with get_connection() as conn:
            conn.executemany(
                """
                INSERT INTO model_evaluations (
                    prediction_id, session_id, task, model_version, predicted_at,
                    risk_score, calibrated, predicted_label, actual_label,
                    diagnosed_cause, actual_cause, latency_ms, features_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        x.get("prediction_id"),
                        str(x.get("session_id") or "unknown"),
                        str(x.get("task") or "live_webrtc_risk"),
                        str(x.get("model_version") or "heuristic-v2"),
                        str(x.get("predicted_at") or now_iso),
                        x.get("risk_score"),
                        1 if x.get("calibrated") else 0,
                        x.get("predicted_label"),
                        x.get("actual_label"),
                        x.get("diagnosed_cause"),
                        x.get("actual_cause"),
                        x.get("latency_ms"),
                        json.dumps(x.get("features") or {}, separators=(",", ":")),
                    )
                    for x in items
                ],
            )
        return len(items)

    def get_recent_telemetry(
        self,
        minutes: int = 15,
        limit: int = 300,
        role: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses = ["recorded_at >= ?"]
        params: list[Any] = [_cutoff_iso(minutes)]
        if role:
            clauses.append("role = ?")
            params.append(role)
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        params.append(max(1, min(2000, int(limit))))

        sql = f"""
            SELECT * FROM telemetry_samples_v2
            WHERE {' AND '.join(clauses)}
            ORDER BY recorded_at DESC
            LIMIT ?
        """
        with get_connection() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        out = [dict(r) for r in reversed(rows)]
        for row in out:
            row["extra_metrics"] = _safe_json_loads(row.pop("metrics_json", None), {})
        return out

    def get_session_timeline(self, session_id: str, limit: int = 180) -> dict[str, Any]:
        with get_connection() as conn:
            sess = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            bcast = conn.execute("SELECT * FROM broadcaster_sessions WHERE session_id = ?", (session_id,)).fetchone()
            rows = conn.execute(
                """
                SELECT * FROM telemetry_samples_v2
                WHERE session_id = ?
                ORDER BY recorded_at DESC
                LIMIT ?
                """,
                (session_id, max(1, min(600, int(limit)))),
            ).fetchall()
            if not rows:
                # Fallback to v1 playback_events so legacy sessions also have a drill-down timeline
                rows_v1 = conn.execute(
                    """
                    SELECT * FROM playback_events
                    WHERE session_id = ?
                    ORDER BY recorded_at DESC
                    LIMIT ?
                    """,
                    (session_id, max(1, min(600, int(limit)))),
                ).fetchall()
                samples = [dict(r) for r in reversed(rows_v1)]
            else:
                samples = []
                for r in reversed(rows):
                    d = dict(r)
                    d["extra_metrics"] = _safe_json_loads(d.pop("metrics_json", None), {})
                    samples.append(d)

            inc_rows = conn.execute(
                "SELECT * FROM incidents ORDER BY last_seen_at DESC LIMIT 100"
            ).fetchall()

        linked_incidents = []
        for ir in inc_rows:
            affected = _safe_json_loads(ir["affected_sessions_json"], [])
            if session_id in affected:
                item = dict(ir)
                item["affected_sessions"] = affected
                item["evidence"] = _safe_json_loads(item.pop("evidence_json", None), [])
                item["alternative_causes"] = _safe_json_loads(item.pop("alternative_causes_json", None), [])
                item.pop("affected_sessions_json", None)
                linked_incidents.append(item)

        return {
            "session_id": session_id,
            "role": "broadcaster" if bcast and not sess else "viewer",
            "session": dict(bcast or sess) if (bcast or sess) else None,
            "samples": samples,
            "incidents": linked_incidents,
        }

    def list_active_broadcasters(self, timeout_s: int = 15) -> list[dict[str, Any]]:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max(5, timeout_s))).strftime("%Y-%m-%d %H:%M:%S")
        with get_connection() as conn:
            conn.execute(
                "UPDATE broadcaster_sessions SET is_active = 0 WHERE is_active = 1 AND last_seen < ?",
                (cutoff,),
            )
            rows = conn.execute(
                """
                SELECT b.*, (
                    SELECT bitrate_kbps FROM telemetry_samples_v2 t
                    WHERE t.session_id = b.session_id AND t.role = 'broadcaster'
                    ORDER BY t.recorded_at DESC LIMIT 1
                ) AS latest_bitrate_kbps,
                (
                    SELECT outgoing_bitrate_kbps FROM telemetry_samples_v2 t
                    WHERE t.session_id = b.session_id AND t.role = 'broadcaster'
                    ORDER BY t.recorded_at DESC LIMIT 1
                ) AS latest_outgoing_kbps,
                (
                    SELECT packet_loss_pct FROM telemetry_samples_v2 t
                    WHERE t.session_id = b.session_id AND t.role = 'broadcaster'
                    ORDER BY t.recorded_at DESC LIMIT 1
                ) AS latest_packet_loss_pct,
                (
                    SELECT rtt_ms FROM telemetry_samples_v2 t
                    WHERE t.session_id = b.session_id AND t.role = 'broadcaster'
                    ORDER BY t.recorded_at DESC LIMIT 1
                ) AS latest_rtt_ms,
                (
                    SELECT encoding_delay_ms FROM telemetry_samples_v2 t
                    WHERE t.session_id = b.session_id AND t.role = 'broadcaster'
                    ORDER BY t.recorded_at DESC LIMIT 1
                ) AS latest_encoding_delay_ms,
                (
                    SELECT quality_limitation FROM telemetry_samples_v2 t
                    WHERE t.session_id = b.session_id AND t.role = 'broadcaster'
                    ORDER BY t.recorded_at DESC LIMIT 1
                ) AS latest_quality_limitation
                FROM broadcaster_sessions b
                WHERE b.is_active = 1
                ORDER BY b.last_seen DESC
                LIMIT 20
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def list_recent_hosts(self, minutes: int = 15, limit_per_host: int = 60) -> dict[str, Any]:
        cutoff = _cutoff_iso(minutes)
        with get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM host_metrics
                WHERE recorded_at >= ?
                ORDER BY recorded_at DESC
                LIMIT 500
                """,
                (cutoff,),
            ).fetchall()

        by_host: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in reversed(rows):
            d = dict(r)
            d["docker_containers"] = _safe_json_loads(d.pop("docker_containers_json", None), [])
            d["process_stats"] = _safe_json_loads(d.pop("process_stats_json", None), {})
            by_host[d["host_id"]].append(d)

        latest = {}
        series = {}
        for hid, items in by_host.items():
            trimmed = items[-limit_per_host:]
            latest[hid] = trimmed[-1]
            series[hid] = trimmed
        return {"hosts": latest, "series": series}

    def get_latest_infra(self, minutes: int = 15, limit: int = 60) -> dict[str, Any]:
        cutoff = _cutoff_iso(minutes)
        with get_connection() as conn:
            mtx_rows = conn.execute(
                "SELECT * FROM mediamtx_metrics WHERE recorded_at >= ? ORDER BY recorded_at DESC LIMIT ?",
                (cutoff, limit),
            ).fetchall()
            turn_rows = conn.execute(
                "SELECT * FROM coturn_metrics WHERE recorded_at >= ? ORDER BY recorded_at DESC LIMIT ?",
                (cutoff, limit),
            ).fetchall()
            ngx_rows = conn.execute(
                "SELECT * FROM nginx_metrics WHERE recorded_at >= ? ORDER BY recorded_at DESC LIMIT ?",
                (cutoff, limit),
            ).fetchall()

        def _fmt(rows, json_col: str, target_key: str) -> list[dict[str, Any]]:
            out = []
            for r in reversed(rows):
                d = dict(r)
                d[target_key] = _safe_json_loads(d.pop(json_col, None), {} if target_key == "raw" else [])
                out.append(d)
            return out

        mtx = _fmt(mtx_rows, "raw_json", "raw")
        turn = _fmt(turn_rows, "raw_json", "raw")
        ngx = _fmt(ngx_rows, "top_paths_json", "top_paths")
        return {
            "mediamtx": {"latest": mtx[-1] if mtx else None, "series": mtx},
            "coturn": {"latest": turn[-1] if turn else None, "series": turn},
            "nginx": {"latest": ngx[-1] if ngx else None, "series": ngx},
        }

    def upsert_incident(self, incident: dict[str, Any]) -> None:
        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO incidents (
                    incident_id, dedup_key, first_seen_at, last_seen_at, recovered_at,
                    status, severity, component, affected_sessions_json,
                    probable_root_cause, evidence_json, alternative_causes_json,
                    confidence, recommended_action, auto_remediation_safe, cooldown_until
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(incident_id) DO UPDATE SET
                    last_seen_at            = excluded.last_seen_at,
                    recovered_at            = COALESCE(excluded.recovered_at, incidents.recovered_at),
                    status                  = excluded.status,
                    severity                = excluded.severity,
                    component               = excluded.component,
                    affected_sessions_json  = excluded.affected_sessions_json,
                    probable_root_cause     = excluded.probable_root_cause,
                    evidence_json           = excluded.evidence_json,
                    alternative_causes_json = excluded.alternative_causes_json,
                    confidence              = excluded.confidence,
                    recommended_action      = excluded.recommended_action,
                    auto_remediation_safe   = excluded.auto_remediation_safe,
                    cooldown_until          = excluded.cooldown_until
                """,
                (
                    incident["incident_id"],
                    incident["dedup_key"],
                    incident["first_seen_at"],
                    incident["last_seen_at"],
                    incident.get("recovered_at"),
                    incident["status"],
                    incident["severity"],
                    incident["component"],
                    json.dumps(incident.get("affected_sessions") or [], separators=(",", ":")),
                    incident["probable_root_cause"],
                    json.dumps(incident.get("evidence") or [], separators=(",", ":")),
                    json.dumps(incident.get("alternative_causes") or [], separators=(",", ":")),
                    float(incident.get("confidence") or 0.5),
                    incident.get("recommended_action"),
                    1 if incident.get("auto_remediation_safe") else 0,
                    incident.get("cooldown_until"),
                ),
            )

    def list_incidents(self, status: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
        with get_connection() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM incidents WHERE status = ? ORDER BY last_seen_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM incidents ORDER BY last_seen_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["affected_sessions"] = _safe_json_loads(d.pop("affected_sessions_json", None), [])
            d["evidence"] = _safe_json_loads(d.pop("evidence_json", None), [])
            d["alternative_causes"] = _safe_json_loads(d.pop("alternative_causes_json", None), [])
            d["auto_remediation_safe"] = bool(d.get("auto_remediation_safe"))
            out.append(d)
        return out

    def transition_incident(
        self, incident_id: str, new_status: str, action_note: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        if new_status not in {"detected", "investigating", "degraded", "resolved"}:
            raise ValueError(f"Unsupported incident status: {new_status}")
        now_iso = utc_iso()
        rec_at = now_iso if new_status == "resolved" else None
        with get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM incidents WHERE incident_id = ?", (incident_id,)
            ).fetchone()
            if not row:
                return None
            if action_note:
                ev = _safe_json_loads(row["evidence_json"], [])
                ev.append({"type": "operator_note", "note": action_note, "at": now_iso})
                conn.execute(
                    """
                    UPDATE incidents
                    SET status = ?, recovered_at = COALESCE(?, recovered_at), last_seen_at = ?, evidence_json = ?
                    WHERE incident_id = ?
                    """,
                    (new_status, rec_at, now_iso, json.dumps(ev, separators=(",", ":")), incident_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE incidents
                    SET status = ?, recovered_at = COALESCE(?, recovered_at), last_seen_at = ?
                    WHERE incident_id = ?
                    """,
                    (new_status, rec_at, now_iso, incident_id),
                )
        items = [x for x in self.list_incidents(limit=100) if x["incident_id"] == incident_id]
        return items[0] if items else None

    def reconcile_prediction_outcomes(self, lookahead_s: int = 10) -> int:
        """Populate actual_label for matured model_evaluations rows using subsequent telemetry."""
        reconcile_cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max(2, lookahead_s))).strftime("%Y-%m-%d %H:%M:%S")
        updated = 0
        with get_connection() as conn:
            pending = conn.execute(
                """
                SELECT id, session_id, task, predicted_at
                FROM model_evaluations
                WHERE actual_label IS NULL AND predicted_at <= ?
                ORDER BY id ASC
                LIMIT 200
                """,
                (reconcile_cutoff,),
            ).fetchall()

            for p in pending:
                sid = p["session_id"]
                pred_at = str(p["predicted_at"])
                try:
                    t0 = datetime.fromisoformat(pred_at.replace("Z", "+00:00"))
                    if t0.tzinfo is None:
                        t0 = t0.replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                t1_str = (t0 + timedelta(seconds=max(lookahead_s, 15))).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

                # Check v2 telemetry window first
                v2_rows = conn.execute(
                    """
                    SELECT is_buffering, freeze_count_delta, buffering_duration_ms,
                           packet_loss_pct, diagnosis_code
                    FROM telemetry_samples_v2
                    WHERE session_id = ? AND recorded_at > ? AND recorded_at <= ?
                    """,
                    (sid, pred_at, t1_str),
                ).fetchall()

                actual: Optional[int] = None
                actual_cause: Optional[str] = None
                if v2_rows:
                    had_bad = any(
                        int(r["is_buffering"] or 0) == 1
                        or int(r["freeze_count_delta"] or 0) > 0
                        or float(r["buffering_duration_ms"] or 0.0) > 250.0
                        or (p["task"] == "live_webrtc_risk" and float(r["packet_loss_pct"] or 0.0) >= 3.0)
                        for r in v2_rows
                    )
                    actual = 1 if had_bad else 0
                    causes = [r["diagnosis_code"] for r in v2_rows if r["diagnosis_code"] and r["diagnosis_code"] != "healthy"]
                    actual_cause = causes[-1] if causes else "healthy"
                else:
                    # Fallback to v1 playback_events/buffering_events
                    v1_rows = conn.execute(
                        """
                        SELECT is_buffering, buffer_s, packet_loss_pct
                        FROM playback_events
                        WHERE session_id = ? AND recorded_at > ? AND recorded_at <= ?
                        """,
                        (sid, pred_at, t1_str),
                    ).fetchall()
                    if v1_rows:
                        had_bad = any(
                            int(r["is_buffering"] or 0) == 1
                            or (r["buffer_s"] is not None and float(r["buffer_s"]) < 1.0)
                            for r in v1_rows
                        )
                        actual = 1 if had_bad else 0

                if actual is not None:
                    conn.execute(
                        "UPDATE model_evaluations SET actual_label = ?, actual_cause = ? WHERE id = ?",
                        (actual, actual_cause, p["id"]),
                    )
                    updated += 1

        return updated

    def get_governance_summary(self, minutes: int = 60) -> dict[str, Any]:
        cutoff = _cutoff_iso(minutes)
        with get_connection() as conn:
            eval_rows = conn.execute(
                """
                SELECT * FROM model_evaluations
                WHERE predicted_at >= ?
                ORDER BY id DESC
                LIMIT 1000
                """,
                (cutoff,),
            ).fetchall()
            recent_tel = conn.execute(
                """
                SELECT bitrate_kbps, packet_loss_pct, rtt_ms, jitter_ms, dropped_frames_delta
                FROM telemetry_samples_v2
                WHERE recorded_at >= ?
                ORDER BY id DESC
                LIMIT 400
                """,
                (cutoff,),
            ).fetchall()
            baseline_tel = conn.execute(
                """
                SELECT bitrate_kbps, packet_loss_pct, rtt_ms, jitter_ms, dropped_frames_delta
                FROM telemetry_samples_v2
                ORDER BY id ASC
                LIMIT 400
                """
            ).fetchall()

        tasks: dict[str, list[sqlite3.Row]] = defaultdict(list)  # type: ignore[name-defined]
        for r in eval_rows:
            tasks[r["task"]].append(r)

        task_reports: dict[str, dict[str, Any]] = {}
        for task_name in ("vod_buffering", "live_webrtc_risk", "root_cause"):
            rows = tasks.get(task_name, [])
            total = len(rows)
            evaluated = [r for r in rows if r["actual_label"] is not None and r["predicted_label"] is not None]
            tp = fp = tn = fn = 0
            score_pairs: list[tuple[float, int]] = []
            latencies: list[float] = []
            model_ver = rows[0]["model_version"] if rows else "uninitialized"
            calibrated_flag = bool(rows[0]["calibrated"]) if rows else False

            for r in rows:
                if r["latency_ms"] is not None:
                    latencies.append(float(r["latency_ms"]))
            for r in evaluated:
                pred = int(r["predicted_label"])
                act = int(r["actual_label"])
                if pred == 1 and act == 1:
                    tp += 1
                elif pred == 1 and act == 0:
                    fp += 1
                elif pred == 0 and act == 0:
                    tn += 1
                else:
                    fn += 1
                if r["risk_score"] is not None:
                    score_pairs.append((float(r["risk_score"]), act))

            ev_count = len(evaluated)
            precision = round(tp / (tp + fp), 4) if (tp + fp) > 0 else None
            recall = round(tp / (tp + fn), 4) if (tp + fn) > 0 else None
            f1 = (
                round(2 * precision * recall / (precision + recall), 4)
                if (precision is not None and recall is not None and (precision + recall) > 0)
                else None
            )
            fpr = round(fp / (fp + tn), 4) if (fp + tn) > 0 else None
            fnr = round(fn / (fn + tp), 4) if (fn + tp) > 0 else None
            pr_auc = _compute_pr_auc(score_pairs)
            ece = _compute_ece(score_pairs)
            # Strict calibration governance rule: never claim calibrated unless explicitly calibrated
            # AND validated with >= 30 ground-truth outcomes and low ECE.
            empirically_calibrated = bool(calibrated_flag and ev_count >= 30 and (ece is not None and ece <= 0.12))

            task_reports[task_name] = {
                "task": task_name,
                "model_version": model_ver,
                "total_predictions": total,
                "evaluated_outcomes": ev_count,
                "tp": tp,
                "fp": fp,
                "tn": tn,
                "fn": fn,
                "precision": precision,
                "recall": recall,
                "f1": f1,
                "pr_auc": pr_auc,
                "fpr": fpr,
                "fnr": fnr,
                "ece": ece,
                "calibrated": empirically_calibrated,
                "calibration_note": (
                    "Calibrated (validated against ground truth)"
                    if empirically_calibrated
                    else "Uncalibrated heuristic / awaiting >=30 validated outcomes"
                ),
                "avg_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else None,
            }

        # Feature drift between baseline window and recent window
        drift: dict[str, Any] = {}
        for feat in ("bitrate_kbps", "packet_loss_pct", "rtt_ms", "jitter_ms"):
            base_vals = [float(r[feat]) for r in baseline_tel if r[feat] is not None]
            rec_vals = [float(r[feat]) for r in recent_tel if r[feat] is not None]
            if len(base_vals) >= 5 and len(rec_vals) >= 5:
                b_mean = sum(base_vals) / len(base_vals)
                r_mean = sum(rec_vals) / len(rec_vals)
                b_std = math.sqrt(sum((v - b_mean) ** 2 for v in base_vals) / len(base_vals)) or max(abs(b_mean) * 0.1, 1.0)
                z_shift = round(abs(r_mean - b_mean) / b_std, 2)
                drift[feat] = {
                    "baseline_mean": round(b_mean, 2),
                    "recent_mean": round(r_mean, 2),
                    "z_shift": z_shift,
                    "drifted": z_shift >= 2.0,
                }
            else:
                drift[feat] = {"baseline_mean": None, "recent_mean": None, "z_shift": None, "drifted": False}

        audit_log = []
        for r in eval_rows[:30]:
            d = dict(r)
            d["calibrated"] = bool(d.get("calibrated"))
            d.pop("features_json", None)
            audit_log.append(d)

        return {"tasks": task_reports, "feature_drift": drift, "recent_audit": audit_log}

    def prune_retention(self, retention_days: int) -> dict[str, int]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(retention_days)))).strftime("%Y-%m-%d %H:%M:%S")
        deleted: dict[str, int] = {}
        tables = [
            ("telemetry_samples_v2", "recorded_at"),
            ("host_metrics", "recorded_at"),
            ("mediamtx_metrics", "recorded_at"),
            ("coturn_metrics", "recorded_at"),
            ("nginx_metrics", "recorded_at"),
            ("playback_events", "recorded_at"),
            ("model_evaluations", "predicted_at"),
            ("incidents", "last_seen_at"),
        ]
        with get_connection() as conn:
            for tbl, col in tables:
                if tbl == "incidents":
                    cur = conn.execute(
                        f"DELETE FROM {tbl} WHERE status = 'resolved' AND {col} < ?",
                        (cutoff,),
                    )
                else:
                    cur = conn.execute(f"DELETE FROM {tbl} WHERE {col} < ?", (cutoff,))
                deleted[tbl] = int(cur.rowcount or 0)
        return deleted
