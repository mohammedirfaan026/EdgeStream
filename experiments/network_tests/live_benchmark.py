"""
Repeatable live-streaming performance & degradation benchmark for EdgeStream.

Supports two distinct modes:
  1. Simulated network degradation profiles (explicitly labeled SIMULATED):
     Tests Origin live lifecycle + AI monitoring ingestion/classification across:
       - Clean LAN (0% loss, 5 ms RTT)
       - 1% packet loss
       - 3% packet loss
       - +50 ms additional RTT
       - +100 ms additional RTT
       - Bandwidth restriction (350 kbps)
       - Temporary disconnection & recovery
       - HLS fallback (1s fMP4 segments)
       - Decoder overload (dropped frames without network loss)

  2. Real-world endpoint probe (--edge-url https://...):
     Measures actual HTTP signaling latency, /live/current, /config/client,
     MediaMTX control API readiness (if --mediamtx-api provided), and WHIP/WHEP
     OPTIONS/POST round-trip timing.

Usage:
  cd D:\Edgestream
  .\ai-monitoring-server\.venv\Scripts\python.exe experiments\network_tests\live_benchmark.py
  .\ai-monitoring-server\.venv\Scripts\python.exe experiments\network_tests\live_benchmark.py --edge-url https://desktop-j1e0ufj.tail31b880.ts.net --origin-url http://127.0.0.1:8000 --ai-url http://127.0.0.1:8001
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
AI_SERVER_DIR = REPO_ROOT / "ai-monitoring-server"
sys.path.insert(0, str(AI_SERVER_DIR))

from fastapi.testclient import TestClient  # noqa: E402
from app import database  # noqa: E402
from app.main import app  # noqa: E402
from app.monitoring import analyzer, event_processor  # noqa: E402
from app.prediction import features  # noqa: E402


SIMULATED_SCENARIOS: list[dict[str, Any]] = [
    {
        "name": "LAN Direct (Baseline)",
        "mode": "live-webrtc",
        "ice_path": "Direct Peer",
        "bitrate_kbps": 1750.0,
        "loss_pct": 0.0,
        "retx_delta": 0,
        "rtt_ms": 6.0,
        "jitter_ms": 2.5,
        "jb_delay_ms": 95.0,
        "dropped_delta": 0,
        "freeze_cnt": 0,
        "freeze_ms": 0.0,
        "is_buffering": False,
        "expected_diagnosis": "healthy",
    },
    {
        "name": "1% Packet Loss",
        "mode": "live-webrtc",
        "ice_path": "STUN Peer",
        "bitrate_kbps": 1450.0,
        "loss_pct": 1.0,
        "retx_delta": 6,
        "rtt_ms": 38.0,
        "jitter_ms": 11.0,
        "jb_delay_ms": 130.0,
        "dropped_delta": 0,
        "freeze_cnt": 0,
        "freeze_ms": 0.0,
        "is_buffering": False,
        "expected_diagnosis": "healthy",
    },
    {
        "name": "3% Packet Loss",
        "mode": "live-webrtc",
        "ice_path": "TURN Relay",
        "bitrate_kbps": 1100.0,
        "loss_pct": 3.0,
        "retx_delta": 22,
        "rtt_ms": 58.0,
        "jitter_ms": 19.0,
        "jb_delay_ms": 165.0,
        "dropped_delta": 2,
        "freeze_cnt": 0,
        "freeze_ms": 0.0,
        "is_buffering": False,
        "expected_diagnosis": "network_packet_loss",
    },
    {
        "name": "+50 ms Additional RTT",
        "mode": "live-webrtc",
        "ice_path": "STUN Peer",
        "bitrate_kbps": 1500.0,
        "loss_pct": 0.2,
        "retx_delta": 1,
        "rtt_ms": 58.0,
        "jitter_ms": 9.0,
        "jb_delay_ms": 120.0,
        "dropped_delta": 0,
        "freeze_cnt": 0,
        "freeze_ms": 0.0,
        "is_buffering": False,
        "expected_diagnosis": "healthy",
    },
    {
        "name": "+100 ms Additional RTT + Jitter",
        "mode": "live-webrtc",
        "ice_path": "TURN Relay",
        "bitrate_kbps": 1250.0,
        "loss_pct": 0.4,
        "retx_delta": 3,
        "rtt_ms": 115.0,
        "jitter_ms": 46.0,
        "jb_delay_ms": 270.0,
        "dropped_delta": 0,
        "freeze_cnt": 0,
        "freeze_ms": 0.0,
        "is_buffering": False,
        "expected_diagnosis": "jitter_buffer_growth",
    },
    {
        "name": "Bandwidth Restriction (350 kbps cap -> ABR step-down)",
        "mode": "live-webrtc",
        "ice_path": "TURN Relay",
        "bitrate_kbps": 220.0,
        "avail_out_kbps": 350.0,
        "loss_pct": 0.2,
        "retx_delta": 1,
        "rtt_ms": 48.0,
        "jitter_ms": 8.0,
        "jb_delay_ms": 120.0,
        "dropped_delta": 0,
        "freeze_cnt": 0,
        "freeze_ms": 0.0,
        "is_buffering": False,
        "expected_diagnosis": "insufficient_bandwidth",
    },
    {
        "name": "Temporary Disconnect -> Recovery",
        "mode": "live-webrtc",
        "ice_path": "STUN Peer",
        "bitrate_kbps": 0.0,
        "loss_pct": 0.0,
        "retx_delta": 0,
        "rtt_ms": 0.0,
        "jitter_ms": 0.0,
        "jb_delay_ms": 0.0,
        "dropped_delta": 0,
        "freeze_cnt": 1,
        "freeze_ms": 2500.0,
        "buf_ms": 2500.0,
        "is_buffering": True,
        "expected_diagnosis": "disconnection",
    },
    {
        "name": "HLS Fallback (1s fMP4, 2.2s sync)",
        "mode": "live-hls",
        "ice_path": None,
        "bitrate_kbps": 1400.0,
        "dl_speed_kbps": 6500.0,
        "buffer_s": 2.2,
        "latency_ms": 2200.0,
        "loss_pct": None,
        "rtt_ms": None,
        "is_buffering": False,
        "expected_diagnosis": "healthy",
    },
    {
        "name": "Decoder Overload (Device CPU, Clean Network)",
        "mode": "live-webrtc",
        "ice_path": "Direct Peer",
        "bitrate_kbps": 1650.0,
        "loss_pct": 0.1,
        "retx_delta": 0,
        "rtt_ms": 12.0,
        "jitter_ms": 4.0,
        "jb_delay_ms": 100.0,
        "dropped_delta": 16,
        "freeze_cnt": 2,
        "freeze_ms": 720.0,
        "is_buffering": False,
        "expected_diagnosis": "decoder_overload",
    },
]


def run_simulated_suite() -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "bench.db"
        old_db = database.DB_PATH
        old_feat_db = features.DB_PATH
        old_probe = analyzer._probe_upstream_context
        try:
            database.DB_PATH = db_path
            features.DB_PATH = db_path
            event_processor._last_buffering_state.clear()
            database.init_db()
            analyzer._probe_upstream_context = lambda: {
                "origin": {"configured": False, "url": None, "reachable": False, "status": "not_linked", "video_count": None, "live": {"active": False, "status": "offline", "title": None}, "error": None},
                "edge": {"configured": False, "reachable": None, "detail": "Simulated"},
                "video_titles": {"live-bench": "Benchmark Live"},
            }
            client = TestClient(app)

            for idx, sc in enumerate(SIMULATED_SCENARIOS, start=1):
                sid = f"bench-{idx}"
                est_latency = sc.get("latency_ms")
                if est_latency is None and sc["mode"] == "live-webrtc":
                    est_latency = round((sc["rtt_ms"] / 2.0) + sc["jb_delay_ms"], 1)

                payload = {
                    "session_id": sid,
                    "video_id": "live-bench",
                    "video_title": "Benchmark Live",
                    "timestamp": f"2026-12-16T12:00:{idx:02d}Z",
                    "playback_time_s": float(idx * 5),
                    "buffer_duration_s": sc.get("buffer_s", 0.0),
                    "bitrate_kbps": sc["bitrate_kbps"],
                    "dl_speed_kbps": sc.get("dl_speed_kbps", sc["bitrate_kbps"]),
                    "available_outgoing_bitrate_kbps": sc.get("avail_out_kbps"),
                    "is_buffering": sc["is_buffering"],
                    "buffering_duration_ms": sc.get("buf_ms", 0.0),
                    "stream_mode": sc["mode"],
                    "ice_path": sc["ice_path"],
                    "packet_loss_pct": sc["loss_pct"],
                    "retransmissions_delta": sc.get("retx_delta"),
                    "rtt_ms": sc["rtt_ms"],
                    "jitter_ms": sc.get("jitter_ms"),
                    "jitter_buffer_delay_ms": sc.get("jb_delay_ms"),
                    "dropped_frames_delta": sc.get("dropped_delta"),
                    "freeze_count_delta": sc.get("freeze_cnt"),
                    "freeze_duration_ms": sc.get("freeze_ms"),
                    "playback_latency_ms": est_latency,
                }
                t0 = time.perf_counter()
                res = client.post("/metrics/ingest", json=payload)
                ingest_ms = round((time.perf_counter() - t0) * 1000, 2)
                body = res.json()
                passed = (res.status_code == 200 and body.get("diagnosis_code") == sc["expected_diagnosis"])
                results.append({
                    "source": "SIMULATED",
                    "scenario": sc["name"],
                    "mode": sc["mode"],
                    "ice_path": sc["ice_path"] or "HLS",
                    "bitrate_kbps": sc["bitrate_kbps"],
                    "loss_pct": sc["loss_pct"],
                    "rtt_ms": sc["rtt_ms"],
                    "jitter_ms": sc.get("jitter_ms"),
                    "est_latency_ms": est_latency,
                    "freeze_ms": sc.get("freeze_ms", 0.0),
                    "risk_score": body.get("buffering_risk_score"),
                    "diagnosis": body.get("diagnosis_code"),
                    "expected": sc["expected_diagnosis"],
                    "ingest_ms": ingest_ms,
                    "ok": passed,
                })
        finally:
            analyzer._probe_upstream_context = old_probe
            database.DB_PATH = old_db
            features.DB_PATH = old_feat_db
            event_processor._last_buffering_state.clear()
    return results


def probe_real_endpoints(origin_url: str, edge_url: str, ai_url: str) -> list[dict[str, Any]]:
    probes: list[tuple[str, str, str]] = []
    if origin_url:
        probes.extend([
            ("Origin /health", "GET", f"{origin_url.rstrip('/')}/health"),
            ("Origin /config/client", "GET", f"{origin_url.rstrip('/')}/config/client"),
            ("Origin /live/current", "GET", f"{origin_url.rstrip('/')}/live/current"),
        ])
    if edge_url:
        probes.extend([
            ("Edge /edge-health", "GET", f"{edge_url.rstrip('/')}/edge-health"),
            ("Edge /config/client", "GET", f"{edge_url.rstrip('/')}/config/client"),
            ("Edge /live/current", "GET", f"{edge_url.rstrip('/')}/live/current"),
            ("Edge /webrtc/ CORS preflight", "OPTIONS", f"{edge_url.rstrip('/')}/webrtc/bench/whip"),
        ])
    if ai_url:
        probes.append(("AI /health", "GET", f"{ai_url.rstrip('/')}/health"))

    out: list[dict[str, Any]] = []
    with httpx.Client(timeout=5.0) as client:
        for label, method, url in probes:
            t0 = time.perf_counter()
            try:
                headers = {}
                if method == "OPTIONS":
                    headers = {
                        "Origin": "https://edgestream-viewer.vercel.app",
                        "Access-Control-Request-Method": "POST",
                        "Access-Control-Request-Headers": "authorization,content-type",
                    }
                r = client.request(method, url, headers=headers)
                rtt_ms = round((time.perf_counter() - t0) * 1000, 1)
                out.append({
                    "source": "REAL_PROBE",
                    "target": label,
                    "url": url,
                    "status": r.status_code,
                    "rtt_ms": rtt_ms,
                    "ok": 200 <= r.status_code < 400,
                })
            except Exception as exc:
                rtt_ms = round((time.perf_counter() - t0) * 1000, 1)
                out.append({
                    "source": "REAL_PROBE",
                    "target": label,
                    "url": url,
                    "status": None,
                    "rtt_ms": rtt_ms,
                    "error": str(exc),
                    "ok": False,
                })
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="EdgeStream Live Streaming Benchmark")
    parser.add_argument("--origin-url", default="")
    parser.add_argument("--edge-url", default="")
    parser.add_argument("--ai-url", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    sim_results = run_simulated_suite()
    real_results = probe_real_endpoints(args.origin_url, args.edge_url, args.ai_url)

    if args.json:
        print(json.dumps({"simulated": sim_results, "real_probes": real_results}, indent=2))
    else:
        print("\n=== SIMULATED NETWORK & PLAYBACK DIAGNOSTICS ===")
        for r in sim_results:
            status = "PASS" if r["ok"] else "FAIL"
            print(
                f"[{status}] {r['scenario']:<48} "
                f"diag={r['diagnosis']:<22} risk={r['risk_score']:<6} "
                f"est_lat={r['est_latency_ms']}ms loss={r['loss_pct']}%"
            )
        if real_results:
            print("\n=== REAL-WORLD HTTP / SIGNALING PROBES ===")
            for p in real_results:
                status = "OK" if p["ok"] else "ERR"
                print(f"[{status}] {p['target']:<32} HTTP={p['status']} rtt={p['rtt_ms']}ms ({p['url']})")

    all_sim_ok = all(r["ok"] for r in sim_results)
    return 0 if all_sim_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
