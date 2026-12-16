"""Subsystem 2: Cross-layer Root-Cause Analysis (RCA).

Strictly separates transport/network packet loss, encoder overload, isolated
viewer decoder overload, MediaMTX issues, Coturn relay/auth issues, Nginx
proxy issues, Origin availability issues, and host resource saturation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.diagnostics.anomaly import AnomalyEvent

VALID_CAUSES = frozenset(
    {
        "network",
        "encoder",
        "decoder",
        "mediamtx",
        "coturn",
        "nginx",
        "origin",
        "infrastructure",
        "unknown",
    }
)


@dataclass
class RootCauseFinding:
    cause: str
    severity: str
    component: str
    affected_sessions: list[str]
    confidence: float
    evidence: list[str]
    alternative_explanations: list[str] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "cause": self.cause if self.cause in VALID_CAUSES else "unknown",
            "severity": self.severity,
            "component": self.component,
            "affected_sessions": self.affected_sessions,
            "confidence": round(max(0.0, min(1.0, float(self.confidence))), 3),
            "evidence": self.evidence,
            "alternative_explanations": self.alternative_explanations,
            "summary": self.summary,
        }


class RootCauseAnalyzer:
    """Correlates broadcaster, viewer, network, MediaMTX, Coturn, Nginx, Origin, and host state."""

    def analyze(
        self,
        anomalies: list[AnomalyEvent],
        viewers: list[dict[str, Any]] | None = None,
        broadcaster: dict[str, Any] | None = None,
        mediamtx: dict[str, Any] | None = None,
        coturn: dict[str, Any] | None = None,
        nginx: dict[str, Any] | None = None,
        hosts: list[dict[str, Any]] | None = None,
        origin_ok: bool | None = None,
    ) -> list[RootCauseFinding]:
        if not anomalies:
            return []

        viewers = viewers or []
        viewer_map = {str(v.get("session_id")): v for v in viewers if v.get("session_id")}
        all_viewer_ids = list(viewer_map.keys())
        findings: list[RootCauseFinding] = []

        by_code = {}
        for a in anomalies:
            by_code.setdefault(a.code, []).append(a)

        # 1. Infrastructure host saturation / container failure
        host_anoms = [a for a in anomalies if a.layer == "host"]
        if host_anoms:
            sev = "critical" if any(a.severity == "critical" for a in host_anoms) else "warning"
            hosts_affected = sorted({a.host_id or "local" for a in host_anoms})
            findings.append(
                RootCauseFinding(
                    cause="infrastructure",
                    severity=sev,
                    component=f"host:{','.join(hosts_affected)}",
                    affected_sessions=all_viewer_ids,
                    confidence=0.92,
                    evidence=[a.message for a in host_anoms],
                    alternative_explanations=[
                        "Co-located Docker container workload spike",
                        "OS background task or thermal CPU throttling",
                    ],
                    summary=f"Host resource saturation or container failure on {', '.join(hosts_affected)}",
                )
            )

        # 2. Origin server outage
        if origin_ok is False or "origin_unreachable" in by_code:
            findings.append(
                RootCauseFinding(
                    cause="origin",
                    severity="critical",
                    component="origin-fastapi",
                    affected_sessions=all_viewer_ids,
                    confidence=0.95,
                    evidence=[a.message for a in by_code.get("origin_unreachable", [])]
                    or ["Origin health probe failed"],
                    alternative_explanations=[
                        "Tailscale link between AI/Edge and Origin disrupted",
                        "Origin Uvicorn process stopped or overloaded",
                    ],
                    summary="Origin server unreachable or unresponsive",
                )
            )

        # 3. MediaMTX outage / media errors
        mtx_anoms = [a for a in anomalies if a.layer == "mediamtx"]
        if mtx_anoms:
            sev = "critical" if any(a.severity == "critical" for a in mtx_anoms) else "warning"
            findings.append(
                RootCauseFinding(
                    cause="mediamtx",
                    severity=sev,
                    component="mediamtx",
                    affected_sessions=all_viewer_ids,
                    confidence=0.89 if any(a.code == "mediamtx_unreachable" for a in mtx_anoms) else 0.78,
                    evidence=[a.message for a in mtx_anoms],
                    alternative_explanations=[
                        "Broadcaster WHIP stream dropped or sent malformed keyframes",
                        "Docker bridge network congestion on Edge host",
                    ],
                    summary="MediaMTX signaling or RTP forwarding anomaly detected",
                )
            )

        # 4. Coturn relay / STUN / auth failures
        turn_anoms = [a for a in anomalies if a.layer == "coturn"]
        if turn_anoms:
            relayed_ids = [
                sid
                for sid, v in viewer_map.items()
                if "turn" in str(v.get("ice_path") or "").lower()
                or "relay" in str(v.get("ice_candidate_type") or "").lower()
            ]
            sev = "critical" if any(a.severity == "critical" for a in turn_anoms) else "warning"
            findings.append(
                RootCauseFinding(
                    cause="coturn",
                    severity=sev,
                    component="coturn",
                    affected_sessions=relayed_ids or all_viewer_ids,
                    confidence=0.88 if any(a.code == "coturn_unreachable" for a in turn_anoms) else 0.79,
                    evidence=[a.message for a in turn_anoms],
                    alternative_explanations=[
                        "UDP port 3478 or relay ports 40000-40048 blocked by upstream NAT/ISP",
                        "Expired HMAC ephemeral TURN credentials on stale browser tab",
                    ],
                    summary="Coturn STUN/TURN connectivity or authentication anomaly",
                )
            )

        # 5. Nginx reverse proxy errors/latency
        ngx_anoms = [a for a in anomalies if a.layer == "nginx"]
        if ngx_anoms:
            hls_ids = [
                sid
                for sid, v in viewer_map.items()
                if "hls" in str(v.get("transport") or "").lower()
            ]
            sev = "critical" if any(a.severity == "critical" for a in ngx_anoms) else "warning"
            # Differentiate nginx proxy problem vs origin outage when origin is healthy
            conf = 0.85 if origin_ok is True else 0.65
            alts = ["Origin or MediaMTX upstream slow to respond"]
            if origin_ok is False:
                alts.insert(0, "Downstream symptom of Origin unavailability")
            findings.append(
                RootCauseFinding(
                    cause="nginx",
                    severity=sev,
                    component="nginx-edge",
                    affected_sessions=hls_ids or all_viewer_ids,
                    confidence=conf,
                    evidence=[a.message for a in ngx_anoms],
                    alternative_explanations=alts,
                    summary="Nginx Edge proxy experiencing upstream errors or elevated latency",
                )
            )

        # 6. Broadcaster Encoder vs Uplink Network
        enc_anoms = [a for a in by_code.get("encoder_overload", [])]
        pub_br_anoms = [a for a in by_code.get("broadcaster_bitrate_drop", [])]
        pub_net_anoms = [
            a
            for a in anomalies
            if a.code in ("broadcaster_rtt_high", "broadcaster_packet_loss", "broadcaster_uplink_bw_low")
        ]
        pub_sid = str((broadcaster or {}).get("session_id") or "")

        if enc_anoms:
            starved_viewers = [
                sid
                for sid, v in viewer_map.items()
                if (v.get("bitrate_kbps") is not None and float(v["bitrate_kbps"]) < 350)
                or (v.get("fps") is not None and float(v["fps"]) < 15)
            ]
            findings.append(
                RootCauseFinding(
                    cause="encoder",
                    severity="critical" if any(a.severity == "critical" for a in enc_anoms) else "warning",
                    component="broadcaster-encoder",
                    affected_sessions=([pub_sid] if pub_sid else []) + starved_viewers,
                    confidence=0.87,
                    evidence=[a.message for a in enc_anoms + pub_br_anoms],
                    alternative_explanations=[
                        "Thermal throttling on broadcaster laptop/browser software encoder",
                        "Camera capture resolution exceeds CPU encoding budget",
                    ],
                    summary="Broadcaster browser encoder bottleneck degrading outbound video",
                )
            )
        elif pub_net_anoms or pub_br_anoms:
            sev = "critical" if any(a.severity == "critical" for a in pub_net_anoms) else "warning"
            findings.append(
                RootCauseFinding(
                    cause="network",
                    severity=sev,
                    component="broadcaster-uplink",
                    affected_sessions=([pub_sid] if pub_sid else []) + all_viewer_ids,
                    confidence=0.84,
                    evidence=[a.message for a in pub_net_anoms + pub_br_anoms],
                    alternative_explanations=[
                        "Broadcaster Wi-Fi packet loss or uplink congestion",
                        "ISP uplink bufferbloat inflating RTT",
                    ],
                    summary="Broadcaster uplink network degradation affecting ingest quality",
                )
            )

        # 7. Per-viewer Network vs Isolated Viewer Decoder Overload
        viewer_net_codes = {
            "network_packet_loss_critical",
            "network_packet_loss_high",
            "rtt_spike_critical",
            "rtt_spike",
            "jitter_spike",
            "jitter_buffer_growth_critical",
            "jitter_buffer_growth",
            "webrtc_ice_failure",
            "viewer_bitrate_drop",
            "hls_live_stall",
        }
        net_anoms = [a for a in anomalies if a.code in viewer_net_codes and a.session_id]
        if net_anoms:
            affected = sorted({a.session_id for a in net_anoms if a.session_id})
            sev = "critical" if any(a.severity == "critical" for a in net_anoms) else "warning"
            # Multi-viewer network loss when Edge/MediaMTX is healthy vs single viewer Wi-Fi issue
            alts = ["Viewer local Wi-Fi/cellular congestion or restrictive NAT"]
            if len(affected) > 1 and not host_anoms:
                alts.append("Edge server uplink saturation or Tailscale/ISP routing degradation")
            findings.append(
                RootCauseFinding(
                    cause="network",
                    severity=sev,
                    component="viewer-network",
                    affected_sessions=affected,
                    confidence=0.86 if any("loss" in a.code or "rtt" in a.code for a in net_anoms) else 0.76,
                    evidence=[a.message for a in net_anoms[:6]],
                    alternative_explanations=alts,
                    summary=f"Network transport degradation affecting {len(affected)} viewer session(s)",
                )
            )

        # Crucial requirement: distinguish decoder overload cleanly from network packet loss!
        dec_candidates = [a for a in by_code.get("viewer_frame_drop_or_freeze", []) if a.session_id]
        decoder_sessions: list[str] = []
        decoder_evidence: list[str] = []
        net_affected_set = {a.session_id for a in net_anoms if a.session_id}

        for a in dec_candidates:
            sid = str(a.session_id)
            v = viewer_map.get(sid) or {}
            loss = float(v["packet_loss_pct"]) if v.get("packet_loss_pct") is not None else 0.0
            rtt = float(v["rtt_ms"]) if v.get("rtt_ms") is not None else 0.0
            jitter = float(v["jitter_ms"]) if v.get("jitter_ms") is not None else 0.0
            # Only attribute to decoder when network path is healthy (and not starved by encoder)
            if (
                sid not in net_affected_set
                and not enc_anoms
                and loss < 1.5
                and rtt < 140.0
                and jitter < 22.0
            ):
                decoder_sessions.append(sid)
                decoder_evidence.append(
                    f"{sid}: {a.message} while network healthy (loss={loss:.2f}%, rtt={rtt:.0f}ms, jitter={jitter:.1f}ms)"
                )

        if decoder_sessions:
            sev = "critical" if any(
                a.severity == "critical" for a in dec_candidates if a.session_id in decoder_sessions
            ) else "warning"
            findings.append(
                RootCauseFinding(
                    cause="decoder",
                    severity=sev,
                    component="viewer-decoder",
                    affected_sessions=sorted(set(decoder_sessions)),
                    confidence=0.88,
                    evidence=decoder_evidence[:6],
                    alternative_explanations=[
                        "Viewer browser hardware video decoding disabled or throttled (background tab)",
                        "Viewer device CPU/GPU thermal throttling",
                    ],
                    summary=f"Client-side video decoder overload on {len(set(decoder_sessions))} viewer(s) with healthy network",
                )
            )

        # Fallback if anomalies don't map cleanly to any known layer
        if not findings:
            sev = "critical" if any(a.severity == "critical" for a in anomalies) else "warning"
            sessions = sorted({a.session_id for a in anomalies if a.session_id})
            findings.append(
                RootCauseFinding(
                    cause="unknown",
                    severity=sev,
                    component="system",
                    affected_sessions=sessions,
                    confidence=0.45,
                    evidence=[a.message for a in anomalies[:5]],
                    alternative_explanations=["Uncorrelated transient client or OS jitter"],
                    summary="Unclassified streaming anomaly observed",
                )
            )

        return findings
