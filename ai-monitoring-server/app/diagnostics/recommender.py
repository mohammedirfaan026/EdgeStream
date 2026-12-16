"""Subsystem 4: Severity-ranked diagnostic & remediation recommendation engine."""

from __future__ import annotations

from typing import Any

from app.diagnostics.rca import RootCauseFinding

_ACTION_CATALOG: dict[tuple[str, str], dict[str, Any]] = {
    ("network", "broadcaster-uplink"): {
        "action": "Reduce broadcaster target video bitrate/resolution (720p->540p) via ABR and verify broadcaster Wi-Fi/ethernet uplink.",
        "auto_remediation_safe": True,
    },
    ("network", "viewer-network"): {
        "action": "Allow WebRTC congestion control/simulcast step-down; trigger ICE restart or offer low-latency HLS fallback if packet loss > 5% persists.",
        "auto_remediation_safe": True,
    },
    ("encoder", "broadcaster-encoder"): {
        "action": "Cap publisher maxBitrate & scaleResolutionDownBy=1.5 via RTCRtpSender.setParameters() or drop capture FPS from 30 to 24.",
        "auto_remediation_safe": True,
    },
    ("decoder", "viewer-decoder"): {
        "action": "Switch affected viewer(s) to lower simulcast/ABR layer or close competing tabs; keep audio prioritized and check hardware acceleration.",
        "auto_remediation_safe": False,
    },
    ("mediamtx", "mediamtx"): {
        "action": "Inspect MediaMTX container logs & port 8189/8889 reachability; check UDP socket receive buffers and active path count before restarting.",
        "auto_remediation_safe": False,
    },
    ("coturn", "coturn"): {
        "action": "Verify Coturn UDP 3478 & relay range 40000-40048 firewall reachability, TURN_EXTERNAL_IP, and TURN_SHARED_SECRET synchronization with Origin.",
        "auto_remediation_safe": False,
    },
    ("nginx", "nginx-edge"): {
        "action": "Check Nginx error.log, upstream keepalive saturation, and verify proxy_buffering=off on /webrtc/ and /live-hls/ routes.",
        "auto_remediation_safe": False,
    },
    ("origin", "origin-fastapi"): {
        "action": "Verify Origin FastAPI process health on port 8000 and Tailscale connectivity from Edge and AI Monitoring hosts.",
        "auto_remediation_safe": False,
    },
}


class RecommendationEngine:
    """Produces actionable recommendations without auto-modifying unsafe infrastructure state."""

    def recommend(self, finding: RootCauseFinding) -> dict[str, Any]:
        key = (finding.cause, finding.component)
        if key in _ACTION_CATALOG:
            entry = _ACTION_CATALOG[key]
        elif finding.cause == "infrastructure":
            entry = {
                "action": f"Inspect CPU/RAM/NIC counters and `docker ps` on {finding.component}; reduce concurrent transcoding or telemetry/log pressure.",
                "auto_remediation_safe": False,
            }
        elif finding.cause == "network":
            entry = _ACTION_CATALOG[("network", "viewer-network")]
        else:
            entry = {
                "action": "Inspect correlated broadcaster, viewer getStats(), MediaMTX metrics (:9998), and Nginx access logs around incident timestamp.",
                "auto_remediation_safe": False,
            }

        return {
            "probable_cause": finding.cause,
            "explanation": finding.summary,
            "recommended_action": entry["action"],
            "severity": finding.severity,
            "confidence": round(finding.confidence, 3),
            "supporting_observations": finding.evidence,
            "alternative_explanations": finding.alternative_explanations,
            "auto_remediation_safe": bool(entry["auto_remediation_safe"]),
        }
