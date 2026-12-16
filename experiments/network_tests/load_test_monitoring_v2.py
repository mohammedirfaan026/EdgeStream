"""
Concurrent Telemetry Load & Simulated Network Impairment Benchmark for EdgeStream AI Monitoring 2.0.

Measures:
- Concurrent ingestion throughput (events/sec)
- Ingestion HTTP latency (p50 / p95 / p99 ms)
- Batched SQLite WAL write latency (p50 / p95 / p99 ms)
- Bounded queue max depth & dropped events
- Process memory RSS / CPU time overhead

Usage (run against isolated temp DB via FastAPI ASGI or live URL):
  python experiments/network_tests/load_test_monitoring_v2.py --batches 120 --batch-size 10 --concurrency 12
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
AI_DIR = REPO_ROOT / "ai-monitoring-server"
if str(AI_DIR) not in sys.path:
    sys.path.insert(0, str(AI_DIR))


async def run_benchmark(batches: int, batch_size: int, concurrency: int) -> dict:
    from app import config, database, security
    from app.diagnostics import diagnostics_engine
    from app.main import app
    from app.observability.metrics_registry import compute_percentiles, registry
    from app.observability.pipeline import telemetry_pipeline
    from app.prediction import features

    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("uvicorn").setLevel(logging.WARNING)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        db_file = Path(tmp) / "load_bench.db"
        database.DB_PATH = db_file
        features.DB_PATH = db_file
        database.init_db()
        config.REQUIRE_TELEMETRY_AUTH = False
        security.ingest_rate_limiter.max_per_min = 500000
        security.ingest_rate_limiter.burst = 500000
        diagnostics_engine.incidents.reset_for_tests(trigger_streak=3, recovery_streak=3, cooldown_s=60)

        await telemetry_pipeline.start()
        try:
            transport = httpx.ASGITransport(app=app)
            latencies_ms: list[float] = []
            errors = 0
            sem = asyncio.Semaphore(concurrency)

            # Warm RSS baseline via Win32 / resource if available
            cpu_start = time.process_time()
            wall_start = time.perf_counter()

            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                async def send_one(b_idx: int):
                    nonlocal errors
                    samples = []
                    for i in range(batch_size):
                        sid = f"load-sess-{(b_idx * batch_size + i) % 40}"
                        seq = b_idx * batch_size + i + 1
                        is_impaired = (seq % 17 == 0)
                        samples.append({
                            "session_id": sid,
                            "role": "viewer",
                            "seq_no": seq,
                            "video_id": "pub-bench",
                            "stream_mode": "live-webrtc",
                            "transport": "webrtc",
                            "ice_path": "STUN Peer" if seq % 3 else "TURN Relay",
                            "ice_candidate_type": "srflx" if seq % 3 else "relay",
                            "bitrate_kbps": 750.0 if is_impaired else 2100.0,
                            "packet_loss_pct": 3.4 if is_impaired else 0.1,
                            "rtt_ms": 185.0 if is_impaired else 24.0,
                            "jitter_ms": 22.0 if is_impaired else 4.0,
                            "jitter_buffer_delay_ms": 140.0 if is_impaired else 38.0,
                            "fps": 22.0 if is_impaired else 30.0,
                            "dropped_frames_delta": 4 if is_impaired else 0,
                            "freeze_count_delta": 1 if seq % 51 == 0 else 0,
                            "is_synthetic": True,
                        })
                    async with sem:
                        t0 = time.perf_counter()
                        resp = await client.post("/v2/telemetry/batch", json={"samples": samples})
                        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                        if resp.status_code != 200:
                            errors += 1

                await asyncio.gather(*(send_one(i) for i in range(batches)))
                await telemetry_pipeline.flush_now()
                ov_resp = await client.get("/v2/system/health")
                sys_health = ov_resp.json()

            wall_s = max(1e-6, time.perf_counter() - wall_start)
            cpu_s = max(0.0, time.process_time() - cpu_start)
            total_events = batches * batch_size

            rss_mb = None
            if os.name == "nt":
                try:
                    import ctypes
                    from ctypes import wintypes

                    class _PMC(ctypes.Structure):
                        _fields_ = [
                            ("cb", wintypes.DWORD),
                            ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t),
                            ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t),
                        ]

                    pmc = _PMC()
                    pmc.cb = ctypes.sizeof(_PMC)
                    kernel32 = ctypes.windll.kernel32
                    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
                    kernel32.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PMC), wintypes.DWORD]
                    h = kernel32.GetCurrentProcess()
                    if kernel32.K32GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                        rss_mb = round(pmc.WorkingSetSize / (1024 * 1024), 2)
                except Exception:
                    pass

            pipe = sys_health.get("pipeline", {})
            lat = sys_health.get("latencies", {})
            return {
                "synthetic_load_test": True,
                "batches": batches,
                "batch_size": batch_size,
                "concurrency": concurrency,
                "total_events_sent": total_events,
                "http_errors": errors,
                "wall_duration_s": round(wall_s, 3),
                "achieved_events_per_sec": round(total_events / wall_s, 1),
                "process_cpu_time_s": round(cpu_s, 3),
                "process_cpu_ratio": round(cpu_s / wall_s, 2),
                "process_rss_mb": rss_mb,
                "client_http_latency_ms": compute_percentiles(latencies_ms),
                "server_ingestion_latency_ms": lat.get("ingestion_ms"),
                "db_write_latency_ms": lat.get("db_write_ms"),
                "live_prediction_latency_ms": (lat.get("prediction_ms") or {}).get("live_webrtc_risk"),
                "max_queue_depth": pipe.get("max_queue_depth"),
                "flushed_events": pipe.get("flushed_events"),
                "dropped_events": pipe.get("dropped_events"),
            }
        finally:
            await telemetry_pipeline.stop()


def main():
    parser = argparse.ArgumentParser(description="EdgeStream AI Monitoring 2.0 concurrent load benchmark")
    parser.add_argument("--batches", type=int, default=120)
    parser.add_argument("--batch-size", type=int, default=10)
    parser.add_argument("--concurrency", type=int, default=12)
    args = parser.parse_args()
    res = asyncio.run(run_benchmark(args.batches, args.batch_size, args.concurrency))
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
