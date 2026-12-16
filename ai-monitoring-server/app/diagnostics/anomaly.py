"""Subsystem 1: Statistical & deterministic anomaly detection across all telemetry layers."""

from __future__ import annotations

import math
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from statistics import median
from typing import Any


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_float(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


@dataclass
class AnomalyEvent:
    code: str
    layer: str  # broadcaster | viewer | network | mediamtx | coturn | nginx | origin | host
    severity: str  # info | warning | critical
    metric: str
    value: float | str | None
    baseline: float | None = None
    z_score: float | None = None
    session_id: str | None = None
    host_id: str | None = None
    message: str = ""
    recorded_at: str = field(default_factory=_utc_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "layer": self.layer,
            "severity": self.severity,
            "metric": self.metric,
            "value": self.value,
            "baseline": self.baseline,
            "z_score": self.z_score,
            "session_id": self.session_id,
            "host_id": self.host_id,
            "message": self.message,
            "recorded_at": self.recorded_at,
        }


class AnomalyDetector:
    """Maintains bounded per-metric rolling windows to detect spikes, drops, and saturation."""

    def __init__(self, window_size: int = 60) -> None:
        self.window_size = max(10, int(window_size))
        self._windows: dict[str, deque[float]] = defaultdict(
            lambda: deque(maxlen=self.window_size)
        )

    def _observe(self, key: str, value: float | None) -> tuple[float | None, float | None]:
        """Record numeric metric and return (rolling_median, robust_z_score) BEFORE pushing current."""
        if value is None:
            return None, None
        buf = self._windows[key]
        base: float | None = None
        z: float | None = None
        if len(buf) >= 6:
            vals = list(buf)
            base = round(float(median(vals)), 3)
            deviations = [abs(x - base) for x in vals]
            mad = float(median(deviations))
            # Scale MAD to std-dev equivalent; floor avoids division by zero on constant signals
            scale = max(1e-6, 1.4826 * mad) if mad > 0 else max(abs(base) * 0.05, 1.0)
            z = round((value - base) / scale, 2)
        buf.append(value)
        return base, z

    def inspect_viewer(self, sample: dict[str, Any]) -> list[AnomalyEvent]:
        sid = str(sample.get("session_id") or "")
        anomalies: list[AnomalyEvent] = []
        rec = str(sample.get("recorded_at") or _utc_iso())
        transport = str(sample.get("transport") or "webrtc").lower()
        paused = bool(sample.get("is_paused"))

        bitrate = _safe_float(sample.get("bitrate_kbps"))
        loss = _safe_float(sample.get("packet_loss_pct"))
        rtt = _safe_float(sample.get("rtt_ms"))
        jitter = _safe_float(sample.get("jitter_ms"))
        jb_delay = _safe_float(sample.get("jitter_buffer_delay_ms"))
        fps = _safe_float(sample.get("fps"))
        dropped = _safe_float(sample.get("dropped_frames_delta"))
        freezes = _safe_float(sample.get("freeze_count_delta"))
        freeze_ms = _safe_float(sample.get("freeze_duration_ms"))
        conn_state = str(sample.get("connection_state") or "").lower()
        ice_failures = _safe_float(sample.get("ice_failures"))
        live_latency = _safe_float(sample.get("live_edge_latency_ms"))
        buf_ms = _safe_float(sample.get("buffering_duration_ms"))

        base_br, z_br = self._observe(f"viewer:{sid}:bitrate", bitrate if not paused else None)
        if bitrate is not None and not paused:
            if (
                base_br is not None
                and base_br >= 600.0
                and bitrate < base_br * 0.5
                and (z_br is not None and z_br <= -2.5)
            ):
                anomalies.append(
                    AnomalyEvent(
                        code="viewer_bitrate_drop",
                        layer="network",
                        severity="warning",
                        metric="bitrate_kbps",
                        value=bitrate,
                        baseline=base_br,
                        z_score=z_br,
                        session_id=sid,
                        message=f"Viewer bitrate dropped from {base_br:.0f} to {bitrate:.0f} kbps",
                        recorded_at=rec,
                    )
                )

        if loss is not None:
            base_loss, z_loss = self._observe(f"viewer:{sid}:loss", loss)
            if loss >= 5.0:
                anomalies.append(
                    AnomalyEvent(
                        code="network_packet_loss_critical",
                        layer="network",
                        severity="critical",
                        metric="packet_loss_pct",
                        value=loss,
                        baseline=base_loss,
                        z_score=z_loss,
                        session_id=sid,
                        message=f"Critical interval packet loss {loss:.2f}%",
                        recorded_at=rec,
                    )
                )
            elif loss >= 2.0 or (loss >= 1.2 and z_loss is not None and z_loss >= 3.5):
                anomalies.append(
                    AnomalyEvent(
                        code="network_packet_loss_high",
                        layer="network",
                        severity="warning",
                        metric="packet_loss_pct",
                        value=loss,
                        baseline=base_loss,
                        z_score=z_loss,
                        session_id=sid,
                        message=f"Elevated interval packet loss {loss:.2f}%",
                        recorded_at=rec,
                    )
                )

        if rtt is not None:
            base_rtt, z_rtt = self._observe(f"viewer:{sid}:rtt", rtt)
            if rtt >= 320.0:
                anomalies.append(
                    AnomalyEvent(
                        code="rtt_spike_critical",
                        layer="network",
                        severity="critical",
                        metric="rtt_ms",
                        value=rtt,
                        baseline=base_rtt,
                        z_score=z_rtt,
                        session_id=sid,
                        message=f"Critical RTT {rtt:.0f} ms",
                        recorded_at=rec,
                    )
                )
            elif rtt >= 180.0 or (z_rtt is not None and z_rtt >= 3.5 and rtt >= 90.0):
                anomalies.append(
                    AnomalyEvent(
                        code="rtt_spike",
                        layer="network",
                        severity="warning",
                        metric="rtt_ms",
                        value=rtt,
                        baseline=base_rtt,
                        z_score=z_rtt,
                        session_id=sid,
                        message=f"Elevated RTT {rtt:.0f} ms",
                        recorded_at=rec,
                    )
                )

        if jitter is not None:
            base_j, z_j = self._observe(f"viewer:{sid}:jitter", jitter)
            if jitter >= 45.0 or (z_j is not None and z_j >= 4.0 and jitter >= 25.0):
                anomalies.append(
                    AnomalyEvent(
                        code="jitter_spike",
                        layer="network",
                        severity="warning" if jitter < 75.0 else "critical",
                        metric="jitter_ms",
                        value=jitter,
                        baseline=base_j,
                        z_score=z_j,
                        session_id=sid,
                        message=f"Packet jitter elevated at {jitter:.1f} ms",
                        recorded_at=rec,
                    )
                )

        if jb_delay is not None:
            base_jb, z_jb = self._observe(f"viewer:{sid}:jb", jb_delay)
            if jb_delay >= 350.0:
                anomalies.append(
                    AnomalyEvent(
                        code="jitter_buffer_growth_critical",
                        layer="network",
                        severity="critical",
                        metric="jitter_buffer_delay_ms",
                        value=jb_delay,
                        baseline=base_jb,
                        z_score=z_jb,
                        session_id=sid,
                        message=f"Jitter buffer delay grown to {jb_delay:.0f} ms",
                        recorded_at=rec,
                    )
                )
            elif jb_delay >= 180.0:
                anomalies.append(
                    AnomalyEvent(
                        code="jitter_buffer_growth",
                        layer="network",
                        severity="warning",
                        metric="jitter_buffer_delay_ms",
                        value=jb_delay,
                        baseline=base_jb,
                        z_score=z_jb,
                        session_id=sid,
                        message=f"Jitter buffer expanding ({jb_delay:.0f} ms)",
                        recorded_at=rec,
                    )
                )

        if not paused and (
            (dropped is not None and dropped >= 5)
            or (freezes is not None and freezes >= 1)
            or (fps is not None and 0 < fps < 15.0)
        ):
            # Classify decoder layer only when frames drop/freeze; RCA checks cross-layer network state
            anomalies.append(
                AnomalyEvent(
                    code="viewer_frame_drop_or_freeze",
                    layer="viewer",
                    severity="critical" if (freezes or 0) >= 2 or (dropped or 0) >= 15 else "warning",
                    metric="dropped_frames_delta" if dropped else "fps",
                    value=dropped if dropped is not None else fps,
                    session_id=sid,
                    message=f"Viewer playback degradation (dropped={dropped}, freezes={freezes}, fps={fps}, freeze_ms={freeze_ms})",
                    recorded_at=rec,
                )
            )

        if conn_state in ("failed", "disconnected") or (ice_failures is not None and ice_failures >= 1):
            anomalies.append(
                AnomalyEvent(
                    code="webrtc_ice_failure",
                    layer="network",
                    severity="critical",
                    metric="connection_state",
                    value=conn_state or ice_failures,
                    session_id=sid,
                    message=f"WebRTC session {conn_state or 'ICE failed'} (ice_failures={ice_failures})",
                    recorded_at=rec,
                )
            )

        if transport in ("hls", "live-hls") and (
            (live_latency is not None and live_latency > 9000.0)
            or (buf_ms is not None and buf_ms > 2000.0)
        ):
            anomalies.append(
                AnomalyEvent(
                    code="hls_live_stall",
                    layer="viewer",
                    severity="warning",
                    metric="live_edge_latency_ms",
                    value=live_latency or buf_ms,
                    session_id=sid,
                    message=f"HLS live stall/drift (live_latency_ms={live_latency}, buffering_ms={buf_ms})",
                    recorded_at=rec,
                )
            )

        return anomalies

    def inspect_broadcaster(self, sample: dict[str, Any]) -> list[AnomalyEvent]:
        sid = str(sample.get("session_id") or "")
        anomalies: list[AnomalyEvent] = []
        rec = str(sample.get("recorded_at") or _utc_iso())

        out_br = _safe_float(sample.get("outgoing_bitrate_kbps") or sample.get("bitrate_kbps"))
        avail_bw = _safe_float(sample.get("available_bw_kbps"))
        fps = _safe_float(sample.get("fps"))
        enc_delay = _safe_float(sample.get("encoding_delay_ms"))
        q_lim = str(sample.get("quality_limitation") or "").lower()
        rtt = _safe_float(sample.get("rtt_ms"))
        loss = _safe_float(sample.get("packet_loss_pct"))

        base_br, z_br = self._observe(f"pub:{sid}:out_br", out_br)
        if out_br is not None and base_br is not None and base_br >= 500.0:
            if out_br < base_br * 0.45 and (z_br is not None and z_br <= -2.5):
                anomalies.append(
                    AnomalyEvent(
                        code="broadcaster_bitrate_drop",
                        layer="broadcaster",
                        severity="warning",
                        metric="outgoing_bitrate_kbps",
                        value=out_br,
                        baseline=base_br,
                        z_score=z_br,
                        session_id=sid,
                        message=f"Broadcaster outbound bitrate fell from {base_br:.0f} to {out_br:.0f} kbps",
                        recorded_at=rec,
                    )
                )

        if q_lim in ("cpu", "both") or (enc_delay is not None and enc_delay >= 40.0) or (fps is not None and 0 < fps < 15.0):
            anomalies.append(
                AnomalyEvent(
                    code="encoder_overload",
                    layer="broadcaster",
                    severity="critical" if (enc_delay or 0) >= 80.0 or (fps is not None and fps < 10.0) else "warning",
                    metric="encoding_delay_ms" if enc_delay is not None else "fps",
                    value=enc_delay if enc_delay is not None else (fps if fps is not None else q_lim),
                    session_id=sid,
                    message=f"Broadcaster encoder pressure (reason={q_lim or 'unknown'}, delay_ms={enc_delay}, fps={fps})",
                    recorded_at=rec,
                )
            )

        if avail_bw is not None and avail_bw > 0 and avail_bw < 350.0:
            anomalies.append(
                AnomalyEvent(
                    code="broadcaster_uplink_bw_low",
                    layer="network",
                    severity="warning",
                    metric="available_bw_kbps",
                    value=avail_bw,
                    session_id=sid,
                    message=f"Broadcaster available uplink bandwidth low ({avail_bw:.0f} kbps)",
                    recorded_at=rec,
                )
            )

        if rtt is not None and rtt >= 220.0:
            anomalies.append(
                AnomalyEvent(
                    code="broadcaster_rtt_high",
                    layer="network",
                    severity="warning" if rtt < 350.0 else "critical",
                    metric="rtt_ms",
                    value=rtt,
                    session_id=sid,
                    message=f"Broadcaster-to-Edge RTT elevated ({rtt:.0f} ms)",
                    recorded_at=rec,
                )
            )
        if loss is not None and loss >= 2.0:
            anomalies.append(
                AnomalyEvent(
                    code="broadcaster_packet_loss",
                    layer="network",
                    severity="critical" if loss >= 5.0 else "warning",
                    metric="packet_loss_pct",
                    value=loss,
                    session_id=sid,
                    message=f"Broadcaster uplink packet loss {loss:.2f}%",
                    recorded_at=rec,
                )
            )
        return anomalies

    def inspect_infra(
        self,
        mediamtx: dict[str, Any] | None = None,
        coturn: dict[str, Any] | None = None,
        nginx: dict[str, Any] | None = None,
        hosts: list[dict[str, Any]] | None = None,
        origin_ok: bool | None = None,
    ) -> list[AnomalyEvent]:
        anomalies: list[AnomalyEvent] = []
        now = _utc_iso()

        if mediamtx:
            rec = str(mediamtx.get("recorded_at") or now)
            if not mediamtx.get("reachable", True):
                anomalies.append(
                    AnomalyEvent(
                        code="mediamtx_unreachable",
                        layer="mediamtx",
                        severity="critical",
                        metric="reachable",
                        value=0,
                        message="MediaMTX API/metrics endpoint unreachable",
                        recorded_at=rec,
                    )
                )
            else:
                lost = _safe_float(mediamtx.get("rtp_lost_delta"))
                disc = _safe_float(mediamtx.get("discarded_frames_delta"))
                merr = _safe_float(mediamtx.get("media_errors_delta"))
                if (disc is not None and disc >= 5) or (merr is not None and merr >= 1):
                    anomalies.append(
                        AnomalyEvent(
                            code="mediamtx_media_errors",
                            layer="mediamtx",
                            severity="warning" if (merr or 0) == 0 else "critical",
                            metric="discarded_frames_delta",
                            value=disc or merr,
                            message=f"MediaMTX frame discards/errors (discarded={disc}, errors={merr})",
                            recorded_at=rec,
                        )
                    )
                if lost is not None and lost >= 25:
                    anomalies.append(
                        AnomalyEvent(
                            code="mediamtx_rtp_loss",
                            layer="mediamtx",
                            severity="warning" if lost < 100 else "critical",
                            metric="rtp_lost_delta",
                            value=lost,
                            message=f"MediaMTX RTP packet loss delta {lost:.0f}",
                            recorded_at=rec,
                        )
                    )

        if coturn:
            rec = str(coturn.get("recorded_at") or now)
            if coturn.get("raw", {}).get("host") and not coturn.get("reachable", True):
                anomalies.append(
                    AnomalyEvent(
                        code="coturn_unreachable",
                        layer="coturn",
                        severity="critical",
                        metric="reachable",
                        value=0,
                        message="Coturn STUN/TURN server did not respond to UDP probe",
                        recorded_at=rec,
                    )
                )
            stun_rtt = _safe_float(coturn.get("stun_rtt_ms"))
            if stun_rtt is not None and stun_rtt >= 200.0:
                anomalies.append(
                    AnomalyEvent(
                        code="coturn_stun_rtt_high",
                        layer="coturn",
                        severity="warning" if stun_rtt < 350.0 else "critical",
                        metric="stun_rtt_ms",
                        value=stun_rtt,
                        message=f"Coturn STUN RTT elevated at {stun_rtt:.1f} ms",
                        recorded_at=rec,
                    )
                )
            auth_fail = _safe_float(coturn.get("auth_failures_delta"))
            if auth_fail is not None and auth_fail >= 3:
                anomalies.append(
                    AnomalyEvent(
                        code="coturn_auth_failures",
                        layer="coturn",
                        severity="warning",
                        metric="auth_failures_delta",
                        value=auth_fail,
                        message=f"Coturn detected {int(auth_fail)} TURN authentication failures",
                        recorded_at=rec,
                    )
                )
            turn_err = _safe_float(coturn.get("error_count_delta"))
            if turn_err is not None and turn_err >= 3:
                anomalies.append(
                    AnomalyEvent(
                        code="coturn_relay_errors",
                        layer="coturn",
                        severity="warning",
                        metric="error_count_delta",
                        value=turn_err,
                        message=f"Coturn reported {int(turn_err)} relay/allocation errors",
                        recorded_at=rec,
                    )
                )

        if nginx:
            rec = str(nginx.get("recorded_at") or now)
            u_err = _safe_float(nginx.get("upstream_errors")) or 0.0
            s5xx = _safe_float(nginx.get("status_5xx")) or 0.0
            p95 = _safe_float(nginx.get("p95_ms"))
            if u_err >= 1 or s5xx >= 2:
                anomalies.append(
                    AnomalyEvent(
                        code="nginx_upstream_errors",
                        layer="nginx",
                        severity="critical" if (u_err >= 3 or s5xx >= 5) else "warning",
                        metric="upstream_errors",
                        value=max(u_err, s5xx),
                        message=f"Nginx upstream/5xx errors detected (upstream_errors={int(u_err)}, 5xx={int(s5xx)})",
                        recorded_at=rec,
                    )
                )
            if p95 is not None and p95 >= 600.0:
                anomalies.append(
                    AnomalyEvent(
                        code="nginx_latency_high",
                        layer="nginx",
                        severity="warning",
                        metric="p95_ms",
                        value=p95,
                        message=f"Nginx p95 response latency high ({p95:.1f} ms)",
                        recorded_at=rec,
                    )
                )

        for host in hosts or []:
            hid = str(host.get("host_id") or "unknown")
            rec = str(host.get("recorded_at") or now)
            cpu = _safe_float(host.get("cpu_pct"))
            ram = _safe_float(host.get("ram_pct"))
            disk = _safe_float(host.get("disk_used_pct"))
            ndrop = _safe_float(host.get("net_drop_delta"))
            nerr = _safe_float(host.get("net_err_delta"))

            if cpu is not None and cpu >= 88.0:
                anomalies.append(
                    AnomalyEvent(
                        code="host_cpu_saturation",
                        layer="host",
                        severity="critical" if cpu >= 95.0 else "warning",
                        metric="cpu_pct",
                        value=cpu,
                        host_id=hid,
                        message=f"Host {hid} CPU utilization at {cpu:.1f}%",
                        recorded_at=rec,
                    )
                )
            if ram is not None and ram >= 90.0:
                anomalies.append(
                    AnomalyEvent(
                        code="host_ram_saturation",
                        layer="host",
                        severity="critical" if ram >= 96.0 else "warning",
                        metric="ram_pct",
                        value=ram,
                        host_id=hid,
                        message=f"Host {hid} RAM usage at {ram:.1f}%",
                        recorded_at=rec,
                    )
                )
            if disk is not None and disk >= 92.0:
                anomalies.append(
                    AnomalyEvent(
                        code="host_disk_pressure",
                        layer="host",
                        severity="warning",
                        metric="disk_used_pct",
                        value=disk,
                        host_id=hid,
                        message=f"Host {hid} disk usage at {disk:.1f}%",
                        recorded_at=rec,
                    )
                )
            if (ndrop is not None and ndrop >= 5) or (nerr is not None and nerr >= 5):
                anomalies.append(
                    AnomalyEvent(
                        code="host_nic_drops_errors",
                        layer="host",
                        severity="warning",
                        metric="net_drop_delta",
                        value=(ndrop or 0) + (nerr or 0),
                        host_id=hid,
                        message=f"Host {hid} NIC drops={ndrop} errors={nerr}",
                        recorded_at=rec,
                    )
                )
            for c in host.get("docker_containers") or []:
                state = str(c.get("state") or "").lower()
                if state and state not in ("running",):
                    anomalies.append(
                        AnomalyEvent(
                            code="docker_container_unhealthy",
                            layer="host",
                            severity="critical",
                            metric="container_state",
                            value=state,
                            host_id=hid,
                            message=f"Container {c.get('name')} on {hid} is {state}",
                            recorded_at=rec,
                        )
                    )

        if origin_ok is False:
            anomalies.append(
                AnomalyEvent(
                    code="origin_unreachable",
                    layer="origin",
                    severity="critical",
                    metric="reachable",
                    value=0,
                    message="Origin FastAPI server failed health probe",
                    recorded_at=now,
                )
            )

        return anomalies
