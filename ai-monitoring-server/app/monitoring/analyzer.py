"""
analyzer.py: End-to-end streaming health & plain-English AI analysis builder.

Combines:
  - Active and recent viewer sessions (VOD + Live WebRTC + Live HLS)
  - Real-time buffering events, buffer trends, download speed vs bitrate headroom
  - ML buffering-risk predictions (or baseline / live-monitor scores)
  - Edge cache delivery observations (both header-reported and experiment logs)
  - Optional lightweight probes to Origin & Edge servers (TTL-cached, non-blocking)

Produces plain-English insights without technical jargon so anyone can answer:
  1. How many devices are connected right now?
  2. What are they watching?
  3. How is their viewing experience, and why?
  4. Is the whole pipeline (Origin -> Edge -> Viewer -> AI) healthy?
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Optional

from app.config import (
    ACTIVE_SESSION_TIMEOUT_S,
    EDGE_SERVER_URL,
    ORIGIN_SERVER_URL,
    PREDICTION_THRESHOLD,
)
from app.prediction import model as model_module

_UPSTREAM_CACHE_TTL_S = 10.0
_upstream_lock = threading.Lock()
_upstream_cache: dict[str, Any] = {
    "fetched_at": 0.0,
    "data": None,
}


def normalize_utc_iso(ts: Optional[str]) -> Optional[str]:
    """Convert SQLite 'YYYY-MM-DD HH:MM:SS' or ISO strings to UTC '...Z' ISO format."""
    if not ts:
        return None
    raw = str(ts).strip()
    if not raw:
        return None
    try:
        cleaned = raw.replace("Z", "+00:00")
        if " " in cleaned and "T" not in cleaned:
            cleaned = cleaned.replace(" ", "T", 1)
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return raw


def cleanup_stale_sessions(
    conn: sqlite3.Connection, timeout_seconds: int = ACTIVE_SESSION_TIMEOUT_S
) -> int:
    """Mark sessions inactive when their last telemetry heartbeat is older than timeout."""
    window = f"-{max(int(timeout_seconds), 10)} seconds"
    cur = conn.execute(
        """UPDATE sessions
           SET is_active = 0
           WHERE is_active = 1
             AND (last_seen IS NULL OR datetime(last_seen) < datetime('now', ?))""",
        (window,),
    )
    return cur.rowcount or 0


def _fetch_json(url: str, timeout_s: float) -> tuple[bool, Optional[Any], Optional[str]]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return True, json.loads(body), None
    except urllib.error.HTTPError as exc:
        return False, None, f"HTTP {exc.code}"
    except Exception as exc:
        return False, None, str(exc)


def _probe_upstream_context() -> dict[str, Any]:
    """Probe Origin and Edge health/metadata with a 10s cache and short timeout."""
    now = time.monotonic()
    with _upstream_lock:
        if (
            _upstream_cache["data"] is not None
            and (now - _upstream_cache["fetched_at"]) < _UPSTREAM_CACHE_TTL_S
        ):
            return _upstream_cache["data"]

    origin_target = ORIGIN_SERVER_URL or "http://127.0.0.1:8000"
    origin_timeout = 1.0 if ORIGIN_SERVER_URL else 0.35
    origin_configured = bool(ORIGIN_SERVER_URL)

    origin_ok, _, origin_err = _fetch_json(
        f"{origin_target}/health", origin_timeout
    )

    video_titles: dict[str, str] = {}
    video_count = 0
    live_state: dict[str, Any] = {"active": False, "status": "offline", "title": None}

    if origin_ok:
        v_ok, videos_json, _ = _fetch_json(f"{origin_target}/videos", origin_timeout)
        if v_ok and isinstance(videos_json, list):
            video_count = len(videos_json)
            for item in videos_json:
                vid = item.get("video_id")
                title = item.get("title")
                if vid and title:
                    video_titles[str(vid)] = str(title)

        l_ok, live_json, _ = _fetch_json(
            f"{origin_target}/live/current", origin_timeout
        )
        if l_ok and isinstance(live_json, dict):
            sess = live_json.get("session") or {}
            live_state = {
                "active": bool(live_json.get("active")),
                "status": live_json.get("status") or "offline",
                "session_id": sess.get("session_id"),
                "title": sess.get("title"),
            }
            if sess.get("session_id") and sess.get("title"):
                video_titles[str(sess["session_id"])] = str(sess["title"])

    edge_status: dict[str, Any] = {
        "configured": bool(EDGE_SERVER_URL),
        "reachable": None,
        "detail": "Passive (measured via viewer delivery)",
    }
    if EDGE_SERVER_URL:
        e_ok, _, e_err = _fetch_json(f"{EDGE_SERVER_URL}/edge-health", 1.0)
        edge_status = {
            "configured": True,
            "reachable": e_ok,
            "detail": "Online" if e_ok else f"Unreachable ({e_err or 'timeout'})",
        }

    result = {
        "origin": {
            "configured": origin_configured,
            "url": origin_target if (origin_configured or origin_ok) else None,
            "reachable": origin_ok,
            "status": "online" if origin_ok else ("offline" if origin_configured else "not_linked"),
            "video_count": video_count if origin_ok else None,
            "live": live_state,
            "error": None if origin_ok else origin_err,
        },
        "edge": edge_status,
        "video_titles": video_titles,
    }

    with _upstream_lock:
        _upstream_cache["fetched_at"] = time.monotonic()
        _upstream_cache["data"] = result

    return result


def _format_speed(kbps: Optional[float]) -> str:
    if kbps is None or kbps <= 0:
        return "0 Mbps"
    if kbps >= 1000:
        return f"{kbps / 1000:.1f} Mbps"
    return f"{round(kbps)} kbps"


def _friendly_title(
    video_id: Optional[str], stored_title: Optional[str], title_map: dict[str, str]
) -> str:
    if stored_title and str(stored_title).strip():
        return str(stored_title).strip()
    if video_id and video_id in title_map:
        return title_map[video_id]
    if video_id == "demo-video-1":
        return "Demo Sample Video"
    if video_id:
        short_id = video_id[:8]
        return f"Video {short_id}"
    return "Untitled Stream"


def _friendly_device(row: dict[str, Any]) -> tuple[str, str]:
    dtype = (row.get("device_type") or "").strip()
    dos = (row.get("device_os") or "").strip()
    browser = (row.get("browser") or "").strip()
    if dos and browser:
        label = f"{dos} ({browser})"
    elif browser:
        label = browser
    elif dos:
        label = dos
    elif str(row.get("session_id", "")).startswith("synth-"):
        label = "Simulated Viewer"
    else:
        label = "Web Browser"
    kind = dtype if dtype else ("Simulated" if str(row.get("session_id", "")).startswith("synth-") else "Device")
    return label, kind


def _friendly_delivery(row: dict[str, Any], event: Optional[dict[str, Any]]) -> str:
    mode = (row.get("stream_mode") or "vod").lower()
    if mode == "live-webrtc":
        ice = (row.get("ice_path") or "").strip()
        if ice:
            return f"Live Video ({ice})"
        return "Live Video (Direct)"
    if mode == "live-hls":
        return "Live Video (Fallback)"
    cache_stat = (
        (event or {}).get("cache_status")
        or row.get("last_cache_status")
        or ""
    ).upper()
    if cache_stat == "HIT":
        return "Edge Cache (Fast)"
    if cache_stat == "MISS":
        return "Origin (First Load)"
    return row.get("delivery_method") or "On-Demand Stream"


def _friendly_mode_label(stream_mode: Optional[str]) -> str:
    mode = (stream_mode or "vod").lower()
    if mode in ("live-webrtc", "live-hls", "live"):
        return "Live"
    return "On-Demand"


def _compute_duration_s(started_at: Optional[str], last_seen: Optional[str]) -> int:
    s_iso = normalize_utc_iso(started_at)
    e_iso = normalize_utc_iso(last_seen)
    if not s_iso or not e_iso:
        return 0
    try:
        t0 = datetime.fromisoformat(s_iso.replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(e_iso.replace("Z", "+00:00"))
        return max(0, int((t1 - t0).total_seconds()))
    except ValueError:
        return 0


def _assess_device(
    sess: dict[str, Any],
    latest_event: Optional[dict[str, Any]],
    prev_event: Optional[dict[str, Any]],
    latest_pred: Optional[dict[str, Any]],
    buf_count: int,
    title_map: dict[str, str],
) -> dict[str, Any]:
    ev = latest_event or {}
    pred = latest_pred or {}
    stream_mode = (ev.get("stream_mode") or sess.get("stream_mode") or "vod").lower()
    is_live_webrtc = stream_mode == "live-webrtc"
    is_paused = bool(ev.get("is_paused") if ev.get("is_paused") is not None else sess.get("is_paused"))
    is_buffering = bool(ev.get("is_buffering"))

    buffer_s = float(ev.get("buffer_s") or 0.0)
    prev_buf = float(prev_event["buffer_s"]) if prev_event and prev_event.get("buffer_s") is not None else buffer_s
    buffer_trend = round(buffer_s - prev_buf, 2) if prev_event else 0.0

    bitrate_kbps = float(ev.get("bitrate_kbps") or 0.0)
    dl_speed_kbps = float(ev.get("dl_speed_kbps") or 0.0)
    packet_loss = ev.get("packet_loss_pct")
    rtt_ms = ev.get("rtt_ms")
    jitter_ms = ev.get("jitter_ms")
    jb_delay_ms = ev.get("jitter_buffer_delay_ms")
    dropped_delta = ev.get("dropped_frames_delta")
    freeze_cnt_delta = ev.get("freeze_count_delta")
    freeze_ms = ev.get("freeze_duration_ms")
    latency_ms = ev.get("playback_latency_ms")
    retx_delta = ev.get("retransmissions_delta")
    diagnosis_code = ev.get("diagnosis_code") or sess.get("diagnosis_code") or "healthy"

    risk_score = float(pred.get("risk_score")) if pred.get("risk_score") is not None else 0.0
    pred_label = int(pred.get("predicted_label")) if pred.get("predicted_label") is not None else 0
    risk_pct = round(risk_score * 100)

    device_label, device_kind = _friendly_device(sess)
    title = _friendly_title(sess.get("video_id"), sess.get("video_title"), title_map)
    delivery_label = _friendly_delivery(sess, ev)
    resolution = ev.get("resolution") or sess.get("resolution") or ""
    if not resolution and ev.get("quality_level") is not None:
        qmap = {0: "360p", 1: "480p", 2: "720p"}
        resolution = qmap.get(ev.get("quality_level"), "")

    # Determine plain-English health status & explanation
    if not sess.get("is_active"):
        if buf_count > 0 or is_buffering:
            status = "trouble"
            status_label = "Had pauses"
            explanation = (
                f"Recorded {buf_count} buffering "
                f"{'pause' if buf_count == 1 else 'pauses'} during this session."
                if buf_count > 0
                else "Playback ended while buffering."
            )
        elif (
            not is_live_webrtc
            and not is_paused
            and buffer_s >= 1.5
            and (pred_label == 1 or risk_score >= PREDICTION_THRESHOLD)
        ):
            status = "watch"
            status_label = "Was at risk"
            explanation = (
                f"Session finished with low buffer ({buffer_s:.1f}s) and {risk_pct}% pause risk, "
                "though no stall occurred."
            )
        else:
            status = "smooth"
            status_label = "Finished smooth"
            explanation = "Session finished with no buffering pauses recorded."
    elif is_paused:
        status = "paused"
        status_label = "Paused"
        explanation = (
            f"Viewer paused playback with {buffer_s:.1f}s of video saved ahead."
            if not is_live_webrtc
            else "Viewer paused the live player."
        )
    elif is_buffering:
        status = "trouble"
        status_label = "Buffering"
        if is_live_webrtc:
            explanation = "Live stream is stalling while waiting for incoming frames."
        elif dl_speed_kbps > 0 and bitrate_kbps > 0 and dl_speed_kbps < bitrate_kbps:
            explanation = (
                f"Playback paused to load. Connection ({_format_speed(dl_speed_kbps)}) "
                f"is slower than stream ({_format_speed(bitrate_kbps)})."
            )
        else:
            explanation = "Playback stalled because the video buffer ran empty."
    elif is_live_webrtc:
        loss_val = float(packet_loss or 0.0)
        rtt_val = float(rtt_ms or 0.0)
        jitter_val = float(jitter_ms or 0.0)
        jb_val = float(jb_delay_ms or 0.0)
        drop_val = int(dropped_delta or 0)
        freeze_val = int(freeze_cnt_delta or 0)

        if diagnosis_code == "decoder_overload":
            status = "trouble"
            status_label = "Decoder Overload"
            explanation = (
                f"Device decoder dropped {drop_val} frames"
                + (f" ({freeze_val} freezes)" if freeze_val > 0 else "")
                + f" with low network loss ({loss_val:.1f}%)."
            )
        elif diagnosis_code == "network_packet_loss" or loss_val >= 5.0:
            status = "trouble" if (loss_val >= 5.0 or pred_label == 1) else "watch"
            status_label = "Packet Loss"
            retx_txt = f" ({int(retx_delta)} retransmits)" if retx_delta else ""
            explanation = f"Network packet loss is {loss_val:.1f}%{retx_txt}, causing stream instability."
        elif diagnosis_code == "jitter_buffer_growth":
            status = "trouble" if (jb_val >= 350.0 or pred_label == 1) else "watch"
            status_label = "High Jitter"
            explanation = (
                f"Jitter buffer grew to {round(jb_val)}ms "
                f"(jitter {jitter_val:.1f}ms, RTT {round(rtt_val)}ms), increasing live latency."
            )
        elif diagnosis_code == "insufficient_bandwidth":
            status = "trouble" if pred_label == 1 else "watch"
            status_label = "Low Bandwidth"
            explanation = f"Incoming bitrate dropped to {_format_speed(bitrate_kbps)} due to limited bandwidth."
        elif diagnosis_code == "encoder_congestion":
            status = "watch"
            status_label = "Encoder Slow"
            explanation = "Upstream broadcaster encoder is delivering fewer frames while network loss remains low."
        elif pred_label == 1:
            status = "trouble"
            status_label = "Poor Connection"
            explanation = f"Live video is experiencing instability (loss {loss_val:.1f}%, RTT {round(rtt_val)}ms)."
        elif loss_val >= 2.0 or rtt_val >= 350.0:
            status = "watch"
            status_label = "Watch Closely"
            explanation = (
                f"Live connection has noticeable delay ({round(rtt_val)}ms) "
                f"or minor loss ({loss_val:.1f}%)."
            )
        else:
            status = "smooth"
            status_label = "Smooth"
            ice_desc = sess.get("ice_path") or "direct link"
            speed_txt = f" at {_format_speed(bitrate_kbps)}" if bitrate_kbps > 0 else ""
            explanation = f"Live video is arriving smoothly via {ice_desc}{speed_txt}."
    else:
        if pred_label == 1 or risk_score >= PREDICTION_THRESHOLD:
            status = "watch" if buffer_s >= 1.5 else "trouble"
            status_label = "May Pause Soon" if status == "watch" else "High Risk"
            if dl_speed_kbps > 0 and bitrate_kbps > 0 and dl_speed_kbps < bitrate_kbps * 1.15:
                explanation = (
                    f"Download speed ({_format_speed(dl_speed_kbps)}) is below stream demand "
                    f"({_format_speed(bitrate_kbps)}); {risk_pct}% pause risk."
                )
            elif buffer_trend < -0.5:
                explanation = (
                    f"Video buffer dropped by {abs(buffer_trend):.1f}s recently ({buffer_s:.1f}s left); "
                    f"{risk_pct}% chance of pausing."
                )
            else:
                explanation = f"Only {buffer_s:.1f}s loaded ahead; {risk_pct}% chance of pausing soon."
        elif buffer_s < 4.5 or risk_score >= 0.30:
            status = "watch"
            status_label = "Watch Closely"
            explanation = f"Buffer is modest ({buffer_s:.1f}s ahead); monitoring connection steadiness."
        else:
            status = "smooth"
            status_label = "Smooth"
            if dl_speed_kbps > 0 and bitrate_kbps > 0:
                ratio = dl_speed_kbps / bitrate_kbps
                if ratio >= 2.0:
                    explanation = f"Healthy {buffer_s:.1f}s buffer ahead; connection is {ratio:.1f}x faster than needed."
                else:
                    explanation = f"Playing steadily with {buffer_s:.1f}s buffered ahead at {_format_speed(dl_speed_kbps)}."
            else:
                explanation = f"Playing smoothly with {buffer_s:.1f}s loaded ahead."

    return {
        "session_id": sess["session_id"],
        "is_active": bool(sess["is_active"]),
        "is_synthetic": str(sess["session_id"]).startswith("synth-"),
        "device_label": device_label,
        "device_type": device_kind,
        "device_os": sess.get("device_os") or "Unknown",
        "browser": sess.get("browser") or "Unknown",
        "video_id": sess.get("video_id"),
        "video_title": title,
        "stream_mode": stream_mode,
        "mode_label": _friendly_mode_label(stream_mode),
        "delivery_label": delivery_label,
        "resolution": resolution or "Auto",
        "status": status,
        "status_label": status_label,
        "explanation": explanation,
        "buffer_s": round(buffer_s, 1) if not is_live_webrtc else None,
        "buffer_trend_s": buffer_trend if not is_live_webrtc else None,
        "bitrate_kbps": round(bitrate_kbps) if bitrate_kbps > 0 else 0,
        "dl_speed_kbps": round(dl_speed_kbps) if dl_speed_kbps > 0 else 0,
        "speed_label": _format_speed(dl_speed_kbps) if dl_speed_kbps > 0 else (
            _format_speed(bitrate_kbps) if is_live_webrtc and bitrate_kbps > 0 else "Not measured"
        ),
        "playback_time_s": round(float(ev.get("playback_time_s") or 0.0), 1),
        "risk_score": round(risk_score, 3),
        "risk_pct": risk_pct,
        "buffering_count": buf_count,
        "packet_loss_pct": round(float(packet_loss), 1) if packet_loss is not None else None,
        "rtt_ms": round(float(rtt_ms)) if rtt_ms is not None else None,
        "jitter_ms": round(float(jitter_ms), 1) if jitter_ms is not None else None,
        "jitter_buffer_delay_ms": round(float(jb_delay_ms)) if jb_delay_ms is not None else None,
        "dropped_frames_delta": int(dropped_delta) if dropped_delta is not None else None,
        "freeze_count_delta": int(freeze_cnt_delta) if freeze_cnt_delta is not None else None,
        "freeze_duration_ms": round(float(freeze_ms)) if freeze_ms is not None else None,
        "playback_latency_ms": round(float(latency_ms)) if latency_ms is not None else None,
        "retransmissions_delta": int(retx_delta) if retx_delta is not None else None,
        "ice_candidate_type": ev.get("ice_candidate_type") or sess.get("ice_candidate_type"),
        "diagnosis_code": diagnosis_code,
        "watch_duration_s": _compute_duration_s(sess.get("started_at"), sess.get("last_seen")),
        "started_at": normalize_utc_iso(sess.get("started_at")),
        "last_seen": normalize_utc_iso(sess.get("last_seen")),
    }


def _build_ai_summary(
    active_devices: list[dict[str, Any]],
    recent_devices: list[dict[str, Any]],
    cache_info: dict[str, Any],
    pipeline_info: dict[str, Any],
    model_info: dict[str, Any],
    synth_total_sessions: int,
    include_synthetic: bool,
) -> dict[str, Any]:
    findings: list[dict[str, str]] = []
    recommendations: list[str] = []

    model_label = (
        "Trained AI buffering model"
        if model_info.get("model_loaded")
        else "Simple 2-second buffer rule (AI model not loaded)"
    )

    if not active_devices:
        total_shown = len(recent_devices)
        if total_shown == 0:
            headline = "No devices are watching right now"
            narrative = (
                "No active or recorded playback sessions match the current view. "
                "Open a video or live stream on the Viewer page to start live AI health monitoring."
            )
            if synth_total_sessions > 0 and not include_synthetic:
                findings.append({
                    "tone": "info",
                    "text": f"{synth_total_sessions} lab test sessions exist in history (hidden by default).",
                })
            return {
                "status_tone": "idle",
                "headline": headline,
                "health_score": None,
                "narrative": narrative,
                "findings": findings,
                "recommendations": [
                    "Start watching a video or live broadcast on the Viewer page to measure real device experience."
                ],
                "model_label": model_label,
            }

        recent_pauses = sum(d["buffering_count"] for d in recent_devices)
        recent_smooth = sum(1 for d in recent_devices if d["status"] == "smooth")
        headline = "No devices connected right now"
        narrative = (
            f"Streaming is currently idle. Across the last {total_shown} recorded "
            f"{'session' if total_shown == 1 else 'sessions'}, {recent_smooth} stayed smooth "
            f"and {recent_pauses} buffering {'pause was' if recent_pauses == 1 else 'pauses were'} detected."
        )
        if recent_pauses > 0:
            findings.append({
                "tone": "watch",
                "text": f"{recent_pauses} playback pauses occurred in recent sessions.",
            })
        else:
            findings.append({
                "tone": "good",
                "text": "Recent sessions finished without any buffering pauses.",
            })

        if cache_info["total"] > 0:
            hit_pct = round(cache_info["hit_ratio"] * 100)
            findings.append({
                "tone": "good" if hit_pct >= 70 else "info",
                "text": f"Edge cache served {hit_pct}% of recorded requests ({cache_info['hits']} of {cache_info['total']}).",
            })

        if not model_info.get("model_loaded"):
            recommendations.append(
                "Train and load the ML model (scripts/train.py) for early-warning predictions beyond the 2-second rule."
            )

        return {
            "status_tone": "idle",
            "headline": headline,
            "health_score": round((recent_smooth / total_shown) * 100) if total_shown else None,
            "narrative": narrative,
            "findings": findings,
            "recommendations": recommendations,
            "model_label": model_label,
        }

    # Active viewers exist
    n = len(active_devices)
    smooth_list = [d for d in active_devices if d["status"] == "smooth"]
    watch_list = [d for d in active_devices if d["status"] == "watch"]
    trouble_list = [d for d in active_devices if d["status"] == "trouble"]
    paused_list = [d for d in active_devices if d["status"] == "paused"]

    live_count = sum(1 for d in active_devices if d["mode_label"] == "Live")
    vod_count = n - live_count

    titles = []
    for d in active_devices:
        if d["video_title"] not in titles:
            titles.append(d["video_title"])
    title_summary = (
        f"'{titles[0]}'"
        if len(titles) == 1
        else f"{len(titles)} different streams ({', '.join(titles[:2])}{'...' if len(titles) > 2 else ''})"
    )

    if trouble_list:
        status_tone = "issue"
        headline = (
            f"{len(trouble_list)} of {n} connected "
            f"{'device is' if len(trouble_list) == 1 else 'devices are'} having playback trouble"
        )
    elif watch_list:
        status_tone = "watch"
        headline = (
            f"{n} {'device' if n == 1 else 'devices'} connected; "
            f"{len(watch_list)} {'needs' if len(watch_list) == 1 else 'need'} closer attention"
        )
    elif len(paused_list) == n:
        status_tone = "good"
        headline = f"{n} {'device' if n == 1 else 'devices'} connected (currently paused)"
    else:
        status_tone = "good"
        headline = f"All {n} connected {'device is' if n == 1 else 'devices are'} streaming smoothly"

    # Calculate overall score from active non-paused devices (or all active)
    playing = [d for d in active_devices if d["status"] != "paused"] or active_devices
    per_device_scores = []
    for d in playing:
        if d["status"] == "trouble":
            per_device_scores.append(max(15, 55 - round(d["risk_pct"] * 0.4)))
        elif d["status"] == "watch":
            per_device_scores.append(max(55, 82 - round(d["risk_pct"] * 0.25)))
        else:
            per_device_scores.append(max(85, 100 - round(d["risk_pct"] * 0.2)))
    health_score = round(sum(per_device_scores) / len(per_device_scores))

    vod_buffers = [d["buffer_s"] for d in active_devices if d["buffer_s"] is not None]
    avg_buf_txt = (
        f" Average saved buffer is {sum(vod_buffers)/len(vod_buffers):.1f}s."
        if vod_buffers
        else ""
    )

    stream_mix = []
    if live_count:
        stream_mix.append(f"{live_count} live")
    if vod_count:
        stream_mix.append(f"{vod_count} on-demand")
    mix_txt = " and ".join(stream_mix)

    narrative = (
        f"{n} {'device is' if n == 1 else 'devices are'} connected ({mix_txt}), "
        f"watching {title_summary}. "
        f"{len(smooth_list)} smooth, {len(watch_list)} at risk, "
        f"{len(trouble_list)} having trouble"
        f"{f', {len(paused_list)} paused' if paused_list else ''}.{avg_buf_txt}"
    )

    for d in trouble_list[:2]:
        findings.append({
            "tone": "issue",
            "text": f"{d['device_label']} on '{d['video_title']}': {d['explanation']}",
        })
    for d in watch_list[:2]:
        findings.append({
            "tone": "watch",
            "text": f"{d['device_label']} on '{d['video_title']}': {d['explanation']}",
        })
    if smooth_list and not trouble_list:
        findings.append({
            "tone": "good",
            "text": (
                f"{len(smooth_list)} {'viewer has' if len(smooth_list) == 1 else 'viewers have'} "
                f"steady playback with no pause warnings."
            ),
        })

    if cache_info["total"] > 0:
        hit_pct = round(cache_info["hit_ratio"] * 100)
        findings.append({
            "tone": "good" if hit_pct >= 70 else "watch",
            "text": f"Edge cache handled {hit_pct}% of segments ({cache_info['hits']} hits, {cache_info['misses']} misses).",
        })
        if hit_pct < 50 and cache_info["total"] >= 10:
            recommendations.append(
                "Many segments came straight from Origin rather than Edge cache. "
                "Once a video plays once, repeat viewers should see faster Edge cache hits."
            )

    if trouble_list or watch_list:
        slow_vod = [
            d for d in (trouble_list + watch_list)
            if d["mode_label"] == "On-Demand"
            and d["dl_speed_kbps"] > 0
            and d["bitrate_kbps"] > 0
            and d["dl_speed_kbps"] < d["bitrate_kbps"] * 1.15
        ]
        if slow_vod:
            recommendations.append(
                f"{slow_vod[0]['device_label']} has slower download speed than its current video quality needs. "
                f"Lowering quality to 480p or 360p will help avoid pauses."
            )
        live_issues = [d for d in (trouble_list + watch_list) if d["mode_label"] == "Live"]
        if live_issues:
            recommendations.append(
                "A live viewer has high latency or packet loss. Check Wi-Fi signal or switch to the Live HLS fallback."
            )

    origin_info = pipeline_info.get("origin") or {}
    if origin_info.get("configured") and not origin_info.get("reachable"):
        findings.append({
            "tone": "issue",
            "text": "Monitoring server cannot reach the Origin server right now.",
        })
        recommendations.append(
            "Verify the Origin server is running and reachable over your LAN or Tailscale link."
        )

    if not model_info.get("model_loaded"):
        recommendations.append(
            "ML model file is not loaded; predictions are using the 2-second buffer fallback rule."
        )

    return {
        "status_tone": status_tone,
        "headline": headline,
        "health_score": health_score,
        "narrative": narrative,
        "findings": findings,
        "recommendations": recommendations,
        "model_label": model_label,
    }


def build_dashboard_data(
    conn: sqlite3.Connection, include_synthetic: bool = False
) -> dict[str, Any]:
    """Build complete end-to-end monitoring data payload for /dashboard/data."""
    cleanup_stale_sessions(conn, ACTIVE_SESSION_TIMEOUT_S)
    upstream = _probe_upstream_context()
    title_map: dict[str, str] = upstream["video_titles"]
    model_info = model_module.get_model_info()

    synth_sessions_count = conn.execute(
        "SELECT COUNT(*) as cnt FROM sessions WHERE session_id LIKE 'synth-%'"
    ).fetchone()["cnt"]
    real_sessions_count = conn.execute(
        "SELECT COUNT(*) as cnt FROM sessions WHERE session_id NOT LIKE 'synth-%'"
    ).fetchone()["cnt"]

    session_filter = "" if include_synthetic else "WHERE session_id NOT LIKE 'synth-%'"

    session_rows = conn.execute(
        f"""SELECT * FROM sessions
            {session_filter}
            ORDER BY is_active DESC, datetime(last_seen) DESC
            LIMIT 40"""
    ).fetchall()

    # Pre-fetch latest 2 playback events, latest prediction, and buffering counts for selected sessions
    session_ids = [r["session_id"] for r in session_rows]
    events_by_sid: dict[str, list[dict[str, Any]]] = {}
    preds_by_sid: dict[str, dict[str, Any]] = {}
    buf_counts: dict[str, int] = {}

    if session_ids:
        placeholders = ",".join("?" for _ in session_ids)
        ev_rows = conn.execute(
            f"""SELECT * FROM playback_events
                WHERE session_id IN ({placeholders})
                ORDER BY id DESC""",
            session_ids,
        ).fetchall()
        for r in ev_rows:
            sid = r["session_id"]
            bucket = events_by_sid.setdefault(sid, [])
            if len(bucket) < 2:
                bucket.append(dict(r))

        pr_rows = conn.execute(
            f"""SELECT * FROM predictions
                WHERE session_id IN ({placeholders})
                ORDER BY id DESC""",
            session_ids,
        ).fetchall()
        for r in pr_rows:
            sid = r["session_id"]
            if sid not in preds_by_sid:
                preds_by_sid[sid] = dict(r)

        bf_rows = conn.execute(
            f"""SELECT session_id, COUNT(*) as cnt
                FROM buffering_events
                WHERE session_id IN ({placeholders})
                GROUP BY session_id""",
            session_ids,
        ).fetchall()
        for r in bf_rows:
            buf_counts[r["session_id"]] = r["cnt"]

    assessed_devices = []
    for r in session_rows:
        sdict = dict(r)
        sid = sdict["session_id"]
        evs = events_by_sid.get(sid, [])
        latest_ev = evs[0] if len(evs) > 0 else None
        prev_ev = evs[1] if len(evs) > 1 else None
        assessed_devices.append(
            _assess_device(
                sdict,
                latest_ev,
                prev_ev,
                preds_by_sid.get(sid),
                buf_counts.get(sid, 0),
                title_map,
            )
        )

    active_devices = [d for d in assessed_devices if d["is_active"]]
    recent_devices = [d for d in assessed_devices if not d["is_active"]][:20]

    # Aggregate scoped streaming metrics
    event_filter = (
        ""
        if include_synthetic
        else "WHERE session_id NOT LIKE 'synth-%'"
    )
    avg_buffer = (
        conn.execute(
            f"""SELECT AVG(buffer_s) as avg
                FROM playback_events
                {event_filter + ' AND ' if event_filter else 'WHERE '}
                buffer_s IS NOT NULL
                AND COALESCE(stream_mode, 'vod') != 'live-webrtc'"""
        ).fetchone()["avg"]
        or 0.0
    )

    total_buffering_events = conn.execute(
        f"SELECT COUNT(*) as cnt FROM buffering_events {event_filter}"
    ).fetchone()["cnt"]

    # Timeline series (last 60 VOD/HLS readings)
    series_rows = conn.execute(
        f"""SELECT recorded_at, buffer_s, dl_speed_kbps, bitrate_kbps
            FROM playback_events
            {"WHERE session_id NOT LIKE 'synth-%' AND " if not include_synthetic else "WHERE "}
            buffer_s IS NOT NULL
            AND COALESCE(stream_mode, 'vod') != 'live-webrtc'
            ORDER BY id DESC
            LIMIT 60"""
    ).fetchall()

    recent_buffer_series = [
        {
            "t": normalize_utc_iso(r["recorded_at"]) or r["recorded_at"],
            "v": round(float(r["buffer_s"]), 2),
            "speed_mbps": round(float(r["dl_speed_kbps"] or 0) / 1000, 2),
        }
        for r in reversed(series_rows)
    ]

    pred_rows = conn.execute(
        f"""SELECT p.predicted_at, p.risk_score, p.predicted_label, p.model_version,
                   p.session_id, s.video_id, s.video_title, s.device_os, s.browser
            FROM predictions p
            LEFT JOIN sessions s ON s.session_id = p.session_id
            {"WHERE p.session_id NOT LIKE 'synth-%'" if not include_synthetic else ""}
            ORDER BY p.id DESC
            LIMIT 20"""
    ).fetchall()

    predictions_list = []
    for r in pred_rows:
        d = dict(r)
        dev_label, _ = _friendly_device(d)
        predictions_list.append({
            "predicted_at": normalize_utc_iso(d["predicted_at"]) or d["predicted_at"],
            "risk_score": round(float(d["risk_score"] or 0), 4),
            "predicted_label": int(d["predicted_label"] or 0),
            "model_version": d["model_version"],
            "session_id": d["session_id"],
            "device_label": dev_label,
            "video_title": _friendly_title(d.get("video_id"), d.get("video_title"), title_map),
        })

    high_risk_count = conn.execute(
        f"""SELECT COUNT(*) as cnt FROM predictions
            {"WHERE session_id NOT LIKE 'synth-%' AND " if not include_synthetic else "WHERE "}
            predicted_label = 1"""
    ).fetchone()["cnt"]

    total_predictions = conn.execute(
        f"""SELECT COUNT(*) as cnt FROM predictions
            {"WHERE session_id NOT LIKE 'synth-%'" if not include_synthetic else ""}"""
    ).fetchone()["cnt"]

    # Cache stats (exclude 'test' synthetic entries unless include_synthetic=True)
    cache_filter = "" if include_synthetic else "WHERE COALESCE(source, '') != 'test'"
    cache_row = conn.execute(
        f"""SELECT SUM(hits) as h, SUM(misses) as m, SUM(total) as t
            FROM cache_stats {cache_filter}"""
    ).fetchone()
    cache_hits = int(cache_row["h"] or 0)
    cache_misses = int(cache_row["m"] or 0)
    cache_total = int(cache_row["t"] or (cache_hits + cache_misses))
    hit_ratio = round(cache_hits / cache_total, 4) if cache_total > 0 else 0.0
    cache_info = {
        "hits": cache_hits,
        "misses": cache_misses,
        "total": cache_total,
        "hit_ratio": hit_ratio,
    }

    # Content breakdown (grouped by video_title + mode)
    content_map: dict[tuple[str, str], dict[str, Any]] = {}
    for d in assessed_devices:
        key = (d["video_title"], d["mode_label"])
        entry = content_map.setdefault(
            key,
            {
                "title": d["video_title"],
                "mode_label": d["mode_label"],
                "active_viewers": 0,
                "total_viewers": 0,
                "smooth_count": 0,
                "trouble_count": 0,
                "buffering_count": 0,
                "buffers": [],
            },
        )
        entry["total_viewers"] += 1
        if d["is_active"]:
            entry["active_viewers"] += 1
        if d["status"] == "smooth":
            entry["smooth_count"] += 1
        if d["status"] in ("trouble", "watch"):
            entry["trouble_count"] += 1
        entry["buffering_count"] += d["buffering_count"]
        if d["buffer_s"] is not None:
            entry["buffers"].append(d["buffer_s"])

    content_breakdown = []
    for item in content_map.values():
        bufs = item.pop("buffers")
        item["avg_buffer_s"] = round(sum(bufs) / len(bufs), 1) if bufs else None
        content_breakdown.append(item)
    content_breakdown.sort(
        key=lambda x: (x["active_viewers"], x["total_viewers"]), reverse=True
    )

    # Pipeline view (Origin -> Edge -> Viewers -> AI Engine)
    live_meta = upstream["origin"]["live"]
    pipeline_info = {
        "origin": upstream["origin"],
        "edge": {
            **upstream["edge"],
            "cache_hit_pct": round(hit_ratio * 100, 1) if cache_total > 0 else None,
            "cache_total": cache_total,
        },
        "viewers": {
            "connected": len(active_devices),
            "smooth": sum(1 for d in active_devices if d["status"] == "smooth"),
            "watch": sum(1 for d in active_devices if d["status"] == "watch"),
            "trouble": sum(1 for d in active_devices if d["status"] == "trouble"),
            "paused": sum(1 for d in active_devices if d["status"] == "paused"),
        },
        "ai": {
            "model_loaded": bool(model_info.get("model_loaded")),
            "engine_name": (
                "Trained ML Model" if model_info.get("model_loaded") else "2s Buffer Rule"
            ),
            "threshold_pct": round(float(model_info.get("threshold", 0.45)) * 100),
            "high_risk_count": high_risk_count,
            "total_predictions": total_predictions,
        },
        "live_broadcast": live_meta,
    }

    ai_summary = _build_ai_summary(
        active_devices=active_devices,
        recent_devices=recent_devices,
        cache_info=cache_info,
        pipeline_info=pipeline_info,
        model_info=model_info,
        synth_total_sessions=synth_sessions_count,
        include_synthetic=include_synthetic,
    )

    scoped_total_sessions = (
        real_sessions_count + synth_sessions_count
        if include_synthetic
        else real_sessions_count
    )

    active_vod_buffers = [
        d["buffer_s"]
        for d in active_devices
        if d["buffer_s"] is not None
    ]
    scoped_avg_buffer = (
        sum(active_vod_buffers) / len(active_vod_buffers)
        if active_vod_buffers
        else float(avg_buffer)
    )

    return {
        # Legacy fields preserved for compatibility
        "streaming": {
            "active_sessions": len(active_devices),
            "total_sessions": scoped_total_sessions,
            "avg_buffer_s": round(float(avg_buffer), 2),
            "total_buffering_events": total_buffering_events,
            "recent_buffer_series": recent_buffer_series,
        },
        "cache": cache_info,
        "ai": {
            "total_predictions": total_predictions,
            "high_risk_count": high_risk_count,
            "recent_predictions": predictions_list,
        },
        # Rich end-to-end fields
        "overview": {
            "connected_now": len(active_devices),
            "live_viewers": sum(1 for d in active_devices if d["mode_label"] == "Live"),
            "vod_viewers": sum(1 for d in active_devices if d["mode_label"] == "On-Demand"),
            "smooth_now": sum(1 for d in active_devices if d["status"] == "smooth"),
            "watch_now": sum(1 for d in active_devices if d["status"] == "watch"),
            "trouble_now": sum(1 for d in active_devices if d["status"] == "trouble"),
            "paused_now": sum(1 for d in active_devices if d["status"] == "paused"),
            "total_sessions": scoped_total_sessions,
            "avg_buffer_s": round(float(scoped_avg_buffer), 1),
            "total_buffering_events": total_buffering_events,
        },
        "ai_summary": ai_summary,
        "pipeline": pipeline_info,
        "devices": active_devices,
        "recent_devices": recent_devices,
        "content_breakdown": content_breakdown,
        "series": {
            "buffer": recent_buffer_series,
            "predictions": [
                {
                    "t": p["predicted_at"],
                    "risk_pct": round(p["risk_score"] * 100, 1),
                    "label": p["predicted_label"],
                }
                for p in reversed(predictions_list)
            ],
        },
        "data_notes": {
            "include_synthetic": include_synthetic,
            "real_sessions_count": real_sessions_count,
            "synthetic_sessions_count": synth_sessions_count,
            "active_timeout_s": ACTIVE_SESSION_TIMEOUT_S,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }
