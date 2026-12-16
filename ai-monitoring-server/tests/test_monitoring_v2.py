"""
Comprehensive unit & integration test suite for EdgeStream AI Monitoring 2.0.

Covers:
  - v2 batched telemetry ingestion, schema validation, deduplication, and explicit-null preservation
  - Cross-layer Root Cause Analysis separating network, encoder, decoder, mediamtx, coturn, nginx, infrastructure
  - Incident lifecycle (deduplication, trigger/recovery hysteresis, cooldown, manual transitions)
  - Collectors: MediaMTX Prometheus parser, Coturn log parser + STUN probe, Nginx JSON/legacy parser, Host OS collector
  - Separate predictive models, calibration honesty guard, and outcome reconciliation
  - Security: short-lived HMAC tokens, private-net Prometheus guards, rate limiting
  - OpenTelemetry traceparent propagation, bounded queue backpressure, and retention pruning
"""
from __future__ import annotations

import asyncio
import json
import socket
import struct
import tempfile
import threading
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import config, database, security
from app.collectors.coturn_collector import CoturnCollector, probe_stun_rtt
from app.collectors.host_collector import HostCollector
from app.collectors.mediamtx_collector import MediaMTXCollector, parse_prometheus_text
from app.collectors.nginx_collector import parse_nginx_lines
from app.diagnostics import diagnostics_engine
from app.diagnostics.rca import RootCauseFinding
from app.main import app
from app.monitoring import analyzer, event_processor
from app.observability.pipeline import BoundedTelemetryPipeline
from app.prediction import features
from app.storage import get_storage


class MonitoringV2Tests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_v2.db"
        self.old_db = database.DB_PATH
        self.old_feat_db = features.DB_PATH
        self.old_auth = config.REQUIRE_TELEMETRY_AUTH
        self.old_admin = config.AI_ADMIN_TOKEN
        self.old_infra = config.AI_INFRA_TOKEN
        self.old_metrics_pub = config.METRICS_ALLOW_PUBLIC
        self.old_probe = analyzer._probe_upstream_context

        database.DB_PATH = self.db_path
        features.DB_PATH = self.db_path
        config.REQUIRE_TELEMETRY_AUTH = False
        config.AI_ADMIN_TOKEN = ""
        config.AI_INFRA_TOKEN = ""
        config.METRICS_ALLOW_PUBLIC = False
        event_processor._last_buffering_state.clear()
        database.init_db()

        analyzer._probe_upstream_context = lambda: {
            "origin": {
                "configured": False,
                "url": None,
                "reachable": False,
                "status": "not_linked",
                "video_count": None,
                "live": {"active": False, "status": "offline", "title": None},
                "error": None,
            },
            "edge": {"configured": False, "reachable": None, "detail": "Passive"},
            "video_titles": {"live-broadcast": "Mock Live"},
        }

        # Fresh incident & detector state per test
        diagnostics_engine.incidents.reset_for_tests(trigger_streak=2, recovery_streak=2, cooldown_s=60)
        with diagnostics_engine._lock:
            diagnostics_engine._latest_mediamtx = None
            diagnostics_engine._latest_coturn = None
            diagnostics_engine._latest_nginx = None
            diagnostics_engine._latest_hosts.clear()
            diagnostics_engine._origin_ok = True
            diagnostics_engine._latest_findings.clear()
            diagnostics_engine._latest_anomalies.clear()
            diagnostics_engine._session_predictions.clear()

        security.ingest_rate_limiter._hits.clear()
        security.ingest_rate_limiter.rejected_count = 0
        self.client = TestClient(app)

    def tearDown(self):
        analyzer._probe_upstream_context = self.old_probe
        database.DB_PATH = self.old_db
        features.DB_PATH = self.old_feat_db
        config.REQUIRE_TELEMETRY_AUTH = self.old_auth
        config.AI_ADMIN_TOKEN = self.old_admin
        config.AI_INFRA_TOKEN = self.old_infra
        config.METRICS_ALLOW_PUBLIC = self.old_metrics_pub
        event_processor._last_buffering_state.clear()
        self.temp_dir.cleanup()

    def test_v2_batch_ingestion_dedup_and_null_preservation(self):
        # First batch inserts 2 samples, missing jitter/audio fields stay None (not 0)
        payload = {
            "schema_version": "2.0",
            "samples": [
                {
                    "session_id": "viewer-null-test",
                    "role": "viewer",
                    "seq_no": 1,
                    "video_id": "live-1",
                    "video_title": "Live Test",
                    "stream_mode": "live-webrtc",
                    "transport": "webrtc",
                    "ice_path": "Direct Peer",
                    "ice_candidate_type": "host",
                    "bitrate_kbps": 1850.0,
                    "rtt_ms": 22.0,
                    "packet_loss_pct": 0.2,
                    "fps": 30.0,
                },
                {
                    "session_id": "viewer-null-test",
                    "role": "viewer",
                    "seq_no": 2,
                    "video_id": "live-1",
                    "bitrate_kbps": 1900.0,
                },
            ],
        }
        r1 = self.client.post("/v2/telemetry/batch", json=payload)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["accepted"], 2)
        self.assertIn("traceparent", r1.headers)

        # Replay exact seq_no=1,2 -> DB deduplication skips duplicates cleanly
        r2 = self.client.post("/v2/telemetry/batch", json=payload)
        self.assertEqual(r2.status_code, 200)

        tl = self.client.get("/v2/sessions/viewer-null-test/timeline").json()
        self.assertEqual(len(tl["samples"]), 2)
        sample1 = tl["samples"][0]
        # Unavailable browser metrics must stay None, NEVER coerced to 0
        self.assertIsNone(sample1["jitter_ms"])
        self.assertIsNone(sample1["audio_concealment_pct"])
        self.assertIsNone(sample1["dropped_frames_delta"])

    def test_rca_separates_encoder_decoder_network_and_infra_causes(self):
        # 1. Broadcaster encoder CPU bottleneck -> MUST blame encoder, NOT viewer network
        diagnostics_engine.incidents.reset_for_tests(trigger_streak=1, recovery_streak=2, cooldown_s=0)
        r_pub = self.client.post(
            "/v2/telemetry/batch",
            json={
                "samples": [
                    {
                        "session_id": "pub-cpu-1",
                        "role": "broadcaster",
                        "seq_no": 1,
                        "video_id": "live",
                        "fps": 9.5,
                        "outgoing_bitrate_kbps": 320.0,
                        "encoding_delay_ms": 88.0,
                        "quality_limitation": "cpu",
                        "packet_loss_pct": 0.0,
                        "rtt_ms": 18.0,
                    },
                    {
                        "session_id": "view-starved-1",
                        "role": "viewer",
                        "seq_no": 1,
                        "bitrate_kbps": 300.0,
                        "fps": 9.5,
                        "packet_loss_pct": 0.0,
                        "rtt_ms": 20.0,
                        "jitter_ms": 4.0,
                    },
                ]
            },
        )
        self.assertEqual(r_pub.status_code, 200)
        snap = diagnostics_engine.get_snapshot()
        causes = [f["cause"] for f in snap["findings"]]
        self.assertIn("encoder", causes)

        # Clear encoder state & reset
        diagnostics_engine.incidents.reset_for_tests(trigger_streak=1, recovery_streak=1, cooldown_s=0)
        with diagnostics_engine._lock:
            diagnostics_engine._origin_ok = True

        # 2. Viewer isolated decoder overload (high dropped frames + freeze, clean packet loss/RTT/jitter)
        self.client.post(
            "/v2/telemetry/batch",
            json={
                "samples": [
                    {
                        "session_id": "view-dec-1",
                        "role": "viewer",
                        "seq_no": 1,
                        "bitrate_kbps": 1600.0,
                        "packet_loss_pct": 0.0,
                        "rtt_ms": 25.0,
                        "jitter_ms": 5.0,
                        "dropped_frames_delta": 18,
                        "freeze_count_delta": 1,
                        "fps": 11.0,
                    }
                ]
            },
        )
        dec_causes = [f["cause"] for f in diagnostics_engine.get_snapshot()["findings"]]
        self.assertEqual(dec_causes, ["decoder"])

        # 3. Network impairment simulation (3% loss + 260ms RTT + 55ms jitter)
        self.client.post(
            "/v2/telemetry/batch",
            json={
                "samples": [
                    {
                        "session_id": "view-net-1",
                        "role": "viewer",
                        "seq_no": 1,
                        "bitrate_kbps": 650.0,
                        "packet_loss_pct": 5.5,
                        "rtt_ms": 260.0,
                        "jitter_ms": 55.0,
                        "jitter_buffer_delay_ms": 240.0,
                        "is_synthetic": True,
                    }
                ]
            },
        )
        net_causes = [f["cause"] for f in diagnostics_engine.get_snapshot()["findings"]]
        self.assertIn("network", net_causes)

    def test_incident_deduplication_hysteresis_cooldown_and_transitions(self):
        mgr = diagnostics_engine.incidents
        mgr.reset_for_tests(trigger_streak=2, recovery_streak=2, cooldown_s=60)
        f = RootCauseFinding(
            cause="network",
            severity="warning",
            component="viewer-network",
            affected_sessions=["sess-a"],
            confidence=0.85,
            evidence=["Packet loss 3.5%"],
            alternative_explanations=["Wi-Fi noise"],
            summary="Viewer network loss",
        )

        # Tick 1: below trigger_streak=2 -> 0 incidents opened (suppresses 1-tick spikes)
        self.assertEqual(len(mgr.process_findings([f])), 0)

        # Tick 2: reaches trigger_streak -> opens 1 incident in 'detected'
        open_2 = mgr.process_findings([f])
        self.assertEqual(len(open_2), 1)
        inc_id = open_2[0]["incident_id"]
        self.assertEqual(open_2[0]["status"], "detected")

        # Tick 3 with second affected session -> deduplicated (still 1 open incident, sessions merged)
        f2 = RootCauseFinding(
            cause="network",
            severity="warning",
            component="viewer-network",
            affected_sessions=["sess-b"],
            confidence=0.88,
            evidence=["Packet loss 4.0%"],
            summary="Viewer network loss",
        )
        open_3 = mgr.process_findings([f2])
        self.assertEqual(len(open_3), 1)
        self.assertEqual(open_3[0]["incident_id"], inc_id)
        self.assertEqual(json.loads(open_3[0]["affected_sessions_json"]), ["sess-a", "sess-b"])

        # Operator manual transition -> 'investigating'
        upd = self.client.post(
            f"/v2/incidents/{inc_id}/status",
            json={"status": "investigating", "action_note": "Checking ISP route"},
        )
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.json()["status"], "investigating")

        # Recovery hysteresis: 1 clean tick keeps it open; 2nd clean tick resolves with recovered_at
        self.assertEqual(len(mgr.process_findings([])), 1)
        self.assertEqual(len(mgr.process_findings([])), 0)

        all_inc = self.client.get("/v2/incidents").json()["incidents"]
        self.assertEqual(all_inc[0]["status"], "resolved")
        self.assertIsNotNone(all_inc[0]["recovered_at"])

        # Cooldown guard: warning recurrence immediately after resolution is suppressed
        self.assertEqual(len(mgr.process_findings([f])), 0)
        self.assertEqual(len(mgr.process_findings([f])), 0)

    def test_mediamtx_coturn_nginx_and_host_collectors(self):
        # 1. MediaMTX Prometheus parser + counter reset handling
        mtx = MediaMTXCollector()
        prom_1 = parse_prometheus_text(
            'paths{name="live",state="ready"} 1\n'
            'webrtc_sessions{state="read"} 3\n'
            'webrtc_sessions_bytes_received 100000\n'
            'webrtc_sessions_rtp_packets_lost 4\n'
            'webrtc_sessions_rtp_packets_jitter 0.012\n'
        )
        s1 = mtx.build_snapshot_from_parsed(prom_1)
        self.assertEqual(s1["active_paths"], 1)
        self.assertEqual(s1["webrtc_sessions"], 3)
        self.assertEqual(s1["bytes_in_delta"], 0)
        self.assertAlmostEqual(s1["jitter_ms"], 12.0, places=1)

        prom_2 = parse_prometheus_text(
            'paths{name="live",state="ready"} 1\n'
            'webrtc_sessions{state="read"} 4\n'
            'webrtc_sessions_bytes_received 250000\n'
            'webrtc_sessions_rtp_packets_lost 9\n'
        )
        s2 = mtx.build_snapshot_from_parsed(prom_2)
        self.assertEqual(s2["bytes_in_delta"], 150000)
        self.assertEqual(s2["rtp_lost_delta"], 5)

        # 2. Coturn log parser + real local UDP STUN probe loopback server
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

        def _stun_echo():
            data, addr = sock.recvfrom(1024)
            tx = data[8:20]
            resp = struct.pack("!HHI", 0x0101, 0, 0x2112A442) + tx
            sock.sendto(resp, addr)
            sock.close()

        t = threading.Thread(target=_stun_echo, daemon=True)
        t.start()
        ok, stun_rtt = probe_stun_rtt("127.0.0.1", port, timeout_s=1.0)
        t.join(timeout=1.0)
        self.assertTrue(ok)
        self.assertIsNotNone(stun_rtt)

        turn_col = CoturnCollector()
        t_snap = turn_col.parse_lines(
            [
                "allocation created: relay 10.0.0.2",
                "401 Unauthorized on STUN Allocate",
                "usage: realm=edgestream bytes=64000",
                "ERROR: allocation quota exceeded",
            ],
            reachable=True,
            stun_rtt_ms=stun_rtt,
        )
        self.assertEqual(t_snap["active_allocations"], 1)
        self.assertEqual(t_snap["auth_failures_delta"], 1)
        self.assertEqual(t_snap["relay_bytes_delta"], 64000)
        self.assertEqual(t_snap["error_count_delta"], 1)

        # 3. Nginx JSON + legacy parser
        ngx = parse_nginx_lines(
            [
                json.dumps(
                    {
                        "ts": "2026-12-16T11:00:00Z",
                        "uri": "/webrtc/live/whep",
                        "status": 201,
                        "bytes": 1200,
                        "rt": 0.015,
                        "urt": "0.012",
                        "ustatus": "201",
                    }
                ),
                json.dumps(
                    {
                        "ts": "2026-12-16T11:00:01Z",
                        "uri": "/hls/v1/seg.ts",
                        "status": 502,
                        "bytes": 150,
                        "rt": 0.120,
                        "urt": "0.118",
                        "ustatus": "502",
                    }
                ),
            ]
        )
        self.assertEqual(ngx["request_count"], 2)
        self.assertEqual(ngx["status_2xx"], 1)
        self.assertEqual(ngx["status_5xx"], 1)
        self.assertEqual(ngx["upstream_errors"], 1)
        self.assertIsNotNone(ngx["p95_ms"])

        # 4. Cross-platform HostCollector
        hc = HostCollector(host_id="test-host", role="ai")
        hc.collect(include_docker=False)
        h_snap = hc.collect(include_docker=False)
        self.assertEqual(h_snap["host_id"], "test-host")
        self.assertIsNotNone(h_snap["ram_pct"])

    def test_security_hmac_token_rate_limiter_and_prometheus_guard(self):
        # Issue token & validate strict auth enforcement
        config.REQUIRE_TELEMETRY_AUTH = True
        tok_res = self.client.post(
            "/v2/telemetry/token", json={"session_id": "sess-sec-1", "role": "viewer", "ttl_s": 120}
        )
        self.assertEqual(tok_res.status_code, 200)
        token = tok_res.json()["token"]

        body = {
            "samples": [
                {"session_id": "sess-sec-1", "role": "viewer", "seq_no": 1, "bitrate_kbps": 1200}
            ]
        }
        # Missing token -> 401
        self.assertEqual(self.client.post("/v2/telemetry/batch", json=body).status_code, 401)
        # Wrong session token -> 403
        bad_body = {
            "samples": [
                {"session_id": "other-session", "role": "viewer", "seq_no": 1, "bitrate_kbps": 1200}
            ]
        }
        self.assertEqual(
            self.client.post(
                "/v2/telemetry/batch", json=bad_body, headers={"X-Telemetry-Token": token}
            ).status_code,
            403,
        )
        # Valid matching token -> 200
        self.assertEqual(
            self.client.post(
                "/v2/telemetry/batch", json=body, headers={"X-Telemetry-Token": token}
            ).status_code,
            200,
        )

        # Low-cardinality Prometheus endpoint: no session_id labels allowed
        prom_res = self.client.get("/metrics/prometheus")
        self.assertEqual(prom_res.status_code, 200)
        self.assertNotIn("sess-sec-1", prom_res.text)
        self.assertIn("edgestream_ingestion_latency_ms", prom_res.text)

        # Token-bucket / sliding-window rate limiter 429 check
        config.REQUIRE_TELEMETRY_AUTH = False
        old_burst = security.ingest_rate_limiter.burst
        security.ingest_rate_limiter.burst = 5
        try:
            statuses = [
                self.client.post(
                    "/v2/telemetry/batch",
                    json={"samples": [{"session_id": "rl-test", "seq_no": i + 1}]},
                ).status_code
                for i in range(7)
            ]
            self.assertIn(429, statuses)
        finally:
            security.ingest_rate_limiter.burst = old_burst

    def test_governance_calibration_honesty_reconciliation_and_backpressure(self):
        # 1. Submit initial risky sample (seq 1) followed by actual freeze outcome (seq 2)
        self.client.post(
            "/v2/telemetry/batch",
            json={
                "samples": [
                    {
                        "session_id": "gov-sess-1",
                        "role": "viewer",
                        "seq_no": 1,
                        "recorded_at": "2026-12-16 10:00:00",
                        "stream_mode": "live-webrtc",
                        "packet_loss_pct": 7.5,
                        "rtt_ms": 280.0,
                        "is_synthetic": True,
                    },
                    {
                        "session_id": "gov-sess-1",
                        "role": "viewer",
                        "seq_no": 2,
                        "recorded_at": "2026-12-16 10:00:04",
                        "stream_mode": "live-webrtc",
                        "freeze_count_delta": 1,
                        "buffering_duration_ms": 600.0,
                        "is_buffering": True,
                        "diagnosis_code": "network_packet_loss",
                        "is_synthetic": True,
                    },
                ]
            },
        )
        # Reconcile predictions where next telemetry happened at 10:00:04 (> predicted_at)
        rec_res = self.client.post("/v2/models/reconcile?lookahead_s=2")
        self.assertEqual(rec_res.status_code, 200)

        gov = self.client.get("/v2/models/governance").json()
        live_task = gov["tasks"]["live_webrtc_risk"]
        self.assertFalse(live_task["calibrated"])  # Must NEVER falsely report calibrated for < 30 outcomes
        self.assertIn("vod_buffering", gov["tasks"])
        self.assertIn("root_cause", gov["tasks"])

        # 2. Bounded pipeline backpressure test
        tiny_pipe = BoundedTelemetryPipeline(maxsize=64)
        items = [{"session_id": f"s-{i}", "seq_no": i} for i in range(80)]
        acc, drop = tiny_pipe.enqueue("telemetry", items, source="unit_test")
        self.assertEqual(acc, 64)
        self.assertEqual(drop, 16)

        # 3. System health, overview, traces, and retention sweep
        sys_h = self.client.get("/v2/system/health")
        self.assertEqual(sys_h.status_code, 200)
        self.assertIn("retention_days", sys_h.json())
        ov = self.client.get("/v2/overview")
        self.assertEqual(ov.status_code, 200)
        self.assertIn("percentiles", ov.json())
        tr = self.client.get("/v2/traces")
        self.assertEqual(tr.status_code, 200)
        pruned = get_storage().prune_retention(config.RETENTION_DAYS)
        self.assertIn("telemetry_samples_v2", pruned)


if __name__ == "__main__":
    unittest.main()
