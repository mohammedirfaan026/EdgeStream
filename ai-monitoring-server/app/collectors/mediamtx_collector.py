"""
mediamtx_collector.py — Private MediaMTX Prometheus (:9998) and v3 control API (:9997) collector.
Computes safe counter deltas across scrape intervals and avoids exposing metrics publicly.
"""
from __future__ import annotations

import re
from typing import Any, Optional

import httpx

from app import config
from app.storage.sqlite_store import utc_iso

_PROM_LINE_RE = re.compile(
    r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|NaN|\+Inf|-Inf)'
)


def parse_prometheus_text(text: str) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _PROM_LINE_RE.match(line)
        if not m:
            continue
        name, raw_labels, raw_val = m.groups()
        if raw_val in {"NaN", "+Inf", "-Inf"}:
            continue
        try:
            val = float(raw_val)
        except ValueError:
            continue
        labels: dict[str, str] = {}
        if raw_labels:
            for pair in re.findall(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"])*)"', raw_labels):
                labels[pair[0]] = pair[1]
        samples.append({"name": name, "labels": labels, "value": val})
    return samples


class MediaMTXCollector:
    """Collects MediaMTX runtime & media health metrics with monotonic-reset-safe counter deltas."""

    def __init__(self) -> None:
        self._prev: dict[str, float] = {}

    def _delta(self, key: str, current: Optional[float]) -> Optional[int]:
        if current is None:
            return None
        val = float(current)
        prev = self._prev.get(key)
        self._prev[key] = val
        if prev is None:
            return 0
        if val < prev:
            return int(max(0.0, val))  # counter reset (restart)
        return int(round(val - prev))

    def build_snapshot_from_parsed(
        self,
        prom_samples: list[dict[str, Any]],
        paths_payload: Optional[dict[str, Any]] = None,
        webrtc_payload: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        active_paths = 0
        publishers = 0
        readers = 0
        webrtc_sessions = 0
        bytes_in_total = 0.0
        bytes_out_total = 0.0
        rtp_in_total = 0.0
        rtp_out_total = 0.0
        rtp_lost_total = 0.0
        discarded_total = 0.0
        media_err_total = 0.0
        jitter_vals: list[float] = []
        has_prom_bytes_in = False
        has_prom_bytes_out = False
        has_prom_rtp_lost = False
        has_prom_discarded = False

        path_states: set[str] = set()
        for s in prom_samples:
            name = s["name"]
            val = float(s["value"])
            lbls = s["labels"]

            if name == "paths" or "paths_" in name:
                state = lbls.get("state")
                if state in {"ready", "notReady"}:
                    if val > 0 and lbls.get("name"):
                        path_states.add(lbls["name"])
                    if state == "ready":
                        publishers += int(val)
                elif "active" in name:
                    active_paths = max(active_paths, int(val))

            elif "webrtc_sessions" in name:
                if "bytes_received" in name:
                    bytes_in_total += val
                    has_prom_bytes_in = True
                elif "bytes_sent" in name:
                    bytes_out_total += val
                    has_prom_bytes_out = True
                elif "rtp_packets_received" in name:
                    rtp_in_total += val
                elif "rtp_packets_sent" in name:
                    rtp_out_total += val
                elif "rtp_packets_lost" in name:
                    rtp_lost_total += val
                    has_prom_rtp_lost = True
                elif "rtp_packets_jitter" in name:
                    # MediaMTX reports jitter either in ms or seconds depending on version; treat <1 as seconds if float
                    jitter_vals.append(val * 1000.0 if 0 < val < 1.0 else val)
                elif name.endswith("webrtc_sessions"):
                    if lbls.get("state") in {None, "read", "publish"}:
                        webrtc_sessions += int(val)

            elif "bytes_received" in name:
                bytes_in_total += val
                has_prom_bytes_in = True
            elif "bytes_sent" in name:
                bytes_out_total += val
                has_prom_bytes_out = True
            elif "frames_discarded" in name or "discarded_frames" in name:
                discarded_total += val
                has_prom_discarded = True
            elif "errors" in name:
                media_err_total += val

        if path_states:
            active_paths = max(active_paths, len(path_states))

        if paths_payload and isinstance(paths_payload.get("items"), list):
            items = paths_payload["items"]
            active_paths = max(active_paths, len(items))
            p_cnt = 0
            r_cnt = 0
            for p in items:
                if p.get("ready"):
                    p_cnt += 1
                r_cnt += len(p.get("readers") or [])
                if not has_prom_bytes_in and p.get("bytesReceived") is not None:
                    bytes_in_total += float(p["bytesReceived"])
                if not has_prom_bytes_out and p.get("bytesSent") is not None:
                    bytes_out_total += float(p["bytesSent"])
            publishers = max(publishers, p_cnt)
            readers = max(readers, r_cnt)
            if p.get("bytesReceived") is not None if items else False:
                has_prom_bytes_in = True
            if p.get("bytesSent") is not None if items else False:
                has_prom_bytes_out = True

        if webrtc_payload and isinstance(webrtc_payload.get("items"), list):
            w_items = webrtc_payload["items"]
            webrtc_sessions = max(webrtc_sessions, len(w_items))
            for w in w_items:
                if w.get("rtpPacketsLost") is not None:
                    rtp_lost_total += float(w["rtpPacketsLost"])
                    has_prom_rtp_lost = True
                if w.get("rtpPacketsReceived") is not None and rtp_in_total == 0:
                    rtp_in_total += float(w["rtpPacketsReceived"])
                if w.get("rtpPacketsSent") is not None and rtp_out_total == 0:
                    rtp_out_total += float(w["rtpPacketsSent"])
                if w.get("rtpPacketsJitter") is not None:
                    jv = float(w["rtpPacketsJitter"])
                    jitter_vals.append(jv)

        return {
            "recorded_at": utc_iso(),
            "reachable": True,
            "active_paths": active_paths,
            "publishers": publishers,
            "readers": readers,
            "webrtc_sessions": webrtc_sessions,
            "bytes_in_delta": self._delta("bytes_in", bytes_in_total) if has_prom_bytes_in else None,
            "bytes_out_delta": self._delta("bytes_out", bytes_out_total) if has_prom_bytes_out else None,
            "rtp_packets_in_delta": self._delta("rtp_in", rtp_in_total) if rtp_in_total > 0 else None,
            "rtp_packets_out_delta": self._delta("rtp_out", rtp_out_total) if rtp_out_total > 0 else None,
            "rtp_lost_delta": self._delta("rtp_lost", rtp_lost_total) if has_prom_rtp_lost else None,
            "jitter_ms": round(sum(jitter_vals) / len(jitter_vals), 2) if jitter_vals else None,
            "discarded_frames_delta": self._delta("discarded", discarded_total) if has_prom_discarded else None,
            "media_errors_delta": self._delta("media_err", media_err_total) if media_err_total > 0 else 0,
            "raw": {
                "prom_metric_count": len(prom_samples),
                "has_v3_paths": bool(paths_payload),
                "has_v3_webrtc": bool(webrtc_payload),
            },
        }

    async def collect(self) -> Optional[dict[str, Any]]:
        metrics_url = config.MEDIAMTX_METRICS_URL
        api_url = config.MEDIAMTX_API_URL
        if not metrics_url and not api_url:
            return None

        prom_samples: list[dict[str, Any]] = []
        paths_payload: Optional[dict[str, Any]] = None
        webrtc_payload: Optional[dict[str, Any]] = None
        any_ok = False

        async with httpx.AsyncClient(timeout=2.0) as client:
            if metrics_url:
                try:
                    resp = await client.get(metrics_url)
                    if resp.status_code == 200:
                        prom_samples = parse_prometheus_text(resp.text)
                        any_ok = True
                except Exception:
                    pass
            if api_url:
                try:
                    r_paths = await client.get(f"{api_url}/v3/paths/list")
                    if r_paths.status_code == 200:
                        paths_payload = r_paths.json()
                        any_ok = True
                except Exception:
                    pass
                try:
                    r_rtc = await client.get(f"{api_url}/v3/webrtcsessions/list")
                    if r_rtc.status_code == 200:
                        webrtc_payload = r_rtc.json()
                        any_ok = True
                except Exception:
                    pass

        if not any_ok:
            return {
                "recorded_at": utc_iso(),
                "reachable": False,
                "active_paths": 0,
                "publishers": 0,
                "readers": 0,
                "webrtc_sessions": 0,
                "raw": {"error": "MediaMTX metrics/control endpoints unreachable"},
            }
        return self.build_snapshot_from_parsed(prom_samples, paths_payload, webrtc_payload)


mediamtx_collector = MediaMTXCollector()
