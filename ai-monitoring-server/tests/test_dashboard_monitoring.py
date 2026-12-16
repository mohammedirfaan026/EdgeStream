"""Tests for end-to-end monitoring analyzer, live/VOD device tracking, and dashboard routes."""
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import database
from app.main import app
from app.monitoring import analyzer, event_processor
from app.prediction import features


class MonitoringDashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_monitor.db"
        self.old_db = database.DB_PATH
        self.old_feat_db = features.DB_PATH
        database.DB_PATH = self.db_path
        features.DB_PATH = self.db_path
        event_processor._last_buffering_state.clear()
        database.init_db()
        # Prevent real network probes during unit tests
        self.old_probe = analyzer._probe_upstream_context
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
            "edge": {
                "configured": False,
                "reachable": None,
                "detail": "Passive (measured via viewer delivery)",
            },
            "video_titles": {"vid-1": "Campus Lecture"},
        }
        self.client = TestClient(app)

    def tearDown(self):
        analyzer._probe_upstream_context = self.old_probe
        database.DB_PATH = self.old_db
        features.DB_PATH = self.old_feat_db
        event_processor._last_buffering_state.clear()
        self.temp_dir.cleanup()

    def test_vod_and_live_devices_appear_with_plain_english_analysis(self):
        # 1. Smooth desktop VOD viewer with edge cache hits
        res_vod = self.client.post(
            "/metrics/ingest",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/125.0"},
            json={
                "session_id": "sess-vod-1",
                "video_id": "vid-1",
                "video_title": "Campus Lecture",
                "timestamp": "2026-12-15T12:00:00Z",
                "playback_time_s": 24.0,
                "buffer_duration_s": 18.5,
                "bitrate_kbps": 1400,
                "dl_speed_kbps": 9500,
                "dl_time_ms": 210,
                "is_buffering": False,
                "quality_level": 1,
                "stream_mode": "vod",
                "resolution": "480p",
                "cache_status": "HIT",
                "cache_hits_delta": 3,
                "cache_misses_delta": 1,
            },
        )
        self.assertEqual(res_vod.status_code, 200)
        self.assertTrue(res_vod.json()["received"])

        # 2. Live WebRTC mobile viewer experiencing packet loss
        res_live = self.client.post(
            "/metrics/ingest",
            headers={"User-Agent": "Mozilla/5.0 (Linux; Android 14; Mobile) Chrome/125.0"},
            json={
                "session_id": "sess-live-1",
                "video_id": "live-abc",
                "video_title": "Town Hall Live",
                "timestamp": "2026-12-15T12:00:02Z",
                "playback_time_s": 40.0,
                "buffer_duration_s": 0.0,
                "bitrate_kbps": 1800,
                "is_buffering": False,
                "stream_mode": "live-webrtc",
                "ice_path": "Direct Peer",
                "resolution": "720p",
                "packet_loss_pct": 6.2,
                "rtt_ms": 110.0,
            },
        )
        self.assertEqual(res_live.status_code, 200)
        self.assertEqual(res_live.json()["prediction_source"], "live-monitor")
        self.assertEqual(res_live.json()["prediction_label"], "HIGH")

        # 3. Inspect /dashboard/data
        dash = self.client.get("/dashboard/data").json()
        self.assertEqual(dash["overview"]["connected_now"], 2)
        self.assertEqual(dash["overview"]["live_viewers"], 1)
        self.assertEqual(dash["overview"]["vod_viewers"], 1)
        self.assertEqual(dash["cache"]["hits"], 3)
        self.assertEqual(dash["cache"]["misses"], 1)
        self.assertEqual(len(dash["devices"]), 2)
        self.assertIn("Town Hall Live", dash["ai_summary"]["narrative"])
        self.assertEqual(dash["ai_summary"]["status_tone"], "issue")

        # 4. Disconnect one viewer immediately via beacon endpoint
        disc = self.client.post(
            "/metrics/disconnect",
            data='{"session_id":"sess-live-1"}',
            headers={"Content-Type": "text/plain"},
        )
        self.assertEqual(disc.status_code, 200)
        self.assertTrue(disc.json()["disconnected"])

        dash_after = self.client.get("/dashboard/data").json()
        self.assertEqual(dash_after["overview"]["connected_now"], 1)
        self.assertEqual(dash_after["ai_summary"]["status_tone"], "good")

    def test_dashboard_html_and_static_routes_serve(self):
        html_res = self.client.get("/dashboard")
        self.assertEqual(html_res.status_code, 200)
        self.assertIn("EdgeStream", html_res.text)

        css_res = self.client.get("/dashboard/static/css/dashboard.css")
        self.assertEqual(css_res.status_code, 200)

        js_res = self.client.get("/dashboard/static/js/dashboard.js")
        self.assertEqual(js_res.status_code, 200)

    def test_root_cause_distinguishes_network_decoder_jitter_and_bandwidth(self):
        # 1. Decoder overload: dropped frames + freezes with very low packet loss and jitter
        res_dec = self.client.post(
            "/metrics/ingest",
            json={
                "session_id": "sess-decoder",
                "video_id": "live-1",
                "timestamp": "2026-12-16T12:00:00Z",
                "stream_mode": "live-webrtc",
                "bitrate_kbps": 1500,
                "packet_loss_pct": 0.1,
                "rtt_ms": 28,
                "jitter_ms": 6.0,
                "jitter_buffer_delay_ms": 95.0,
                "dropped_frames_delta": 14,
                "freeze_count_delta": 2,
                "freeze_duration_ms": 650.0,
            },
        )
        self.assertEqual(res_dec.status_code, 200)
        self.assertEqual(res_dec.json()["diagnosis_code"], "decoder_overload")

        # 2. Network packet loss: high interval loss + retransmissions
        res_net = self.client.post(
            "/metrics/ingest",
            json={
                "session_id": "sess-loss",
                "video_id": "live-1",
                "timestamp": "2026-12-16T12:00:02Z",
                "stream_mode": "live-webrtc",
                "bitrate_kbps": 1200,
                "packet_loss_pct": 3.4,
                "retransmissions_delta": 24,
                "rtt_ms": 45,
                "jitter_ms": 18.0,
                "dropped_frames_delta": 0,
            },
        )
        self.assertEqual(res_net.status_code, 200)
        self.assertEqual(res_net.json()["diagnosis_code"], "network_packet_loss")

        # 3. Jitter-buffer growth without severe packet loss
        res_jb = self.client.post(
            "/metrics/ingest",
            json={
                "session_id": "sess-jitter",
                "video_id": "live-1",
                "timestamp": "2026-12-16T12:00:04Z",
                "stream_mode": "live-webrtc",
                "bitrate_kbps": 1400,
                "packet_loss_pct": 0.4,
                "rtt_ms": 140,
                "jitter_ms": 48.0,
                "jitter_buffer_delay_ms": 290.0,
                "dropped_frames_delta": 0,
            },
        )
        self.assertEqual(res_jb.status_code, 200)
        self.assertEqual(res_jb.json()["diagnosis_code"], "jitter_buffer_growth")

        # 4. Low bandwidth WebRTC
        res_bw = self.client.post(
            "/metrics/ingest",
            json={
                "session_id": "sess-bw",
                "video_id": "live-1",
                "timestamp": "2026-12-16T12:00:06Z",
                "stream_mode": "live-webrtc",
                "bitrate_kbps": 190,
                "available_outgoing_bitrate_kbps": 220,
                "packet_loss_pct": 0.2,
                "rtt_ms": 40,
            },
        )
        self.assertEqual(res_bw.status_code, 200)
        self.assertEqual(res_bw.json()["diagnosis_code"], "insufficient_bandwidth")

        # 5. Temporary disconnection (0 bitrate + buffering despite freeze counter)
        res_disc = self.client.post(
            "/metrics/ingest",
            json={
                "session_id": "sess-disc",
                "video_id": "live-1",
                "timestamp": "2026-12-16T12:00:08Z",
                "stream_mode": "live-webrtc",
                "bitrate_kbps": 0,
                "is_buffering": True,
                "freeze_count_delta": 1,
                "freeze_duration_ms": 2500.0,
                "packet_loss_pct": 0.0,
            },
        )
        self.assertEqual(res_disc.status_code, 200)
        self.assertEqual(res_disc.json()["diagnosis_code"], "disconnection")

        dash = self.client.get("/dashboard/data").json()
        by_sid = {d["session_id"]: d for d in dash["devices"]}
        self.assertEqual(by_sid["sess-decoder"]["status_label"], "Decoder Overload")
        self.assertIn("low network loss", by_sid["sess-decoder"]["explanation"].lower())
        self.assertEqual(by_sid["sess-loss"]["status_label"], "Packet Loss")
        self.assertEqual(by_sid["sess-jitter"]["status_label"], "High Jitter")
        self.assertEqual(by_sid["sess-bw"]["status_label"], "Low Bandwidth")


if __name__ == "__main__":
    unittest.main()
