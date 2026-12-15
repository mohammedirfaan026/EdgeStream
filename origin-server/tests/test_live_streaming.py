"""Unit and API integration tests for ephemeral live streaming."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import config, database
from app.main import app
from app.models.schemas import MediaMtxAuthRequest
from app.services import live_service


class FakeMediaMtxClient:
    """In-memory stand-in for MediaMTX's private v3 Control API."""

    def __init__(self) -> None:
        self.reachable = True
        self.ready_paths: set[str] = set()
        self.kicked_paths: list[str] = []

    def is_publisher_active(self, stream_path: str) -> tuple[bool, bool]:
        if not self.reachable:
            return False, False
        return True, stream_path in self.ready_paths

    def kick_path_sessions(self, stream_path: str) -> None:
        self.kicked_paths.append(stream_path)
        self.ready_paths.discard(stream_path)


class LiveServiceUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.db_path = self.root / "origin.db"
        self.old_db_path = database.DB_PATH
        self.old_turn_host = config.TURN_HOST
        self.old_turn_secret = config.TURN_SHARED_SECRET
        self.old_timeout = config.LIVE_START_TIMEOUT_S

        database.DB_PATH = self.db_path
        config.TURN_HOST = "stream.example.com"
        config.TURN_SHARED_SECRET = "test-shared-secret"
        config.LIVE_START_TIMEOUT_S = 30
        database.init_db()
        self.fake_mtx = FakeMediaMtxClient()

    def tearDown(self):
        database.DB_PATH = self.old_db_path
        config.TURN_HOST = self.old_turn_host
        config.TURN_SHARED_SECRET = self.old_turn_secret
        config.LIVE_START_TIMEOUT_S = self.old_timeout
        self.temp_dir.cleanup()

    def test_start_creates_starting_session_and_enforces_single_active(self):
        started = live_service.start_session("Town Hall", "Weekly Q&A", client=self.fake_mtx)
        self.assertEqual(started.status, "starting")
        self.assertTrue(live_service.validate_stream_path(started.stream_path))
        self.assertTrue(started.publish_token)
        self.assertEqual(started.whip_url, f"/webrtc/{started.stream_path}/whip")
        self.assertEqual(started.whep_url, f"/webrtc/{started.stream_path}/whep")
        # TURN HMAC credential generated when TURN_HOST and TURN_SHARED_SECRET are set
        self.assertEqual(len(started.ice_servers), 2)
        self.assertIsNotNone(started.ice_servers[1].username)
        self.assertIsNotNone(started.ice_servers[1].credential)

        # Service-level duplicate start blocked
        with self.assertRaises(live_service.LiveConflictError):
            live_service.start_session("Second Stream", client=self.fake_mtx)

        # DB partial unique index also blocks inserting a second active row directly
        with database.get_connection() as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """INSERT INTO live_sessions
                       (session_id, title, stream_path, status, publish_token)
                       VALUES ('dup', 'Dup', 'live-12345678', 'live', 'tok')"""
                )

    def test_transitions_to_live_ended_and_failed(self):
        started = live_service.start_session("Keynote", client=self.fake_mtx)

        # Publisher connects on MediaMTX -> starting transitions to live
        self.fake_mtx.ready_paths.add(started.stream_path)
        reconciled = live_service.reconcile_active_session(client=self.fake_mtx)
        self.assertEqual(reconciled["status"], "live")
        self.assertIsNotNone(reconciled["started_at"])

        # Unexpected publisher disconnect -> live transitions to ended
        self.fake_mtx.ready_paths.discard(started.stream_path)
        reconciled = live_service.reconcile_active_session(client=self.fake_mtx)
        self.assertEqual(reconciled["status"], "ended")
        self.assertIsNotNone(reconciled["ended_at"])

        # New session allowed after previous ended; startup timeout transitions to failed
        second = live_service.start_session("Retry Stream", client=self.fake_mtx)
        with database.get_connection() as conn:
            conn.execute(
                "UPDATE live_sessions SET created_at = datetime('now', '-120 seconds') WHERE session_id = ?",
                (second.session_id,),
            )
        reconciled_second = live_service.reconcile_active_session(client=self.fake_mtx)
        self.assertEqual(reconciled_second["status"], "failed")
        self.assertIn("timeout", reconciled_second["error_msg"].lower())

    def test_public_response_never_contains_publish_credentials(self):
        started = live_service.start_session("Public Safe", "Desc", client=self.fake_mtx)
        self.fake_mtx.ready_paths.add(started.stream_path)

        pub = live_service.get_public_current(client=self.fake_mtx)
        dumped = pub.model_dump_json()
        self.assertTrue(pub.active)
        self.assertEqual(pub.status, "live")
        self.assertNotIn(started.publish_token, dumped)
        self.assertNotIn("publish_token", dumped)
        self.assertNotIn("whip_url", dumped)

    def test_stream_path_and_auth_validation(self):
        started = live_service.start_session("Auth Check", client=self.fake_mtx)

        # Valid publish token (Basic password or Bearer token) succeeds
        self.assertTrue(
            live_service.authenticate_mediamtx(
                MediaMtxAuthRequest(
                    path=started.stream_path,
                    action="publish",
                    password=started.publish_token,
                )
            )
        )
        self.assertTrue(
            live_service.authenticate_mediamtx(
                MediaMtxAuthRequest(
                    path=started.stream_path,
                    action="publish",
                    token=started.publish_token,
                )
            )
        )
        # Wrong token or arbitrary path fails
        self.assertFalse(
            live_service.authenticate_mediamtx(
                MediaMtxAuthRequest(
                    path=started.stream_path,
                    action="publish",
                    password="wrong-token",
                )
            )
        )
        self.assertFalse(
            live_service.authenticate_mediamtx(
                MediaMtxAuthRequest(
                    path="arbitrary-path",
                    action="publish",
                    password=started.publish_token,
                )
            )
        )
        # Viewer read does not require publish token
        self.assertTrue(
            live_service.authenticate_mediamtx(
                MediaMtxAuthRequest(path=started.stream_path, action="read")
            )
        )


class LiveApiIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.db_path = self.root / "origin.db"
        self.processed_dir = self.root / "processed"
        self.processed_dir.mkdir()

        self.old_db_path = database.DB_PATH
        self.old_processed_dir = config.PROCESSED_DIR
        self.old_token = config.MEDIAMTX_INTERNAL_TOKEN

        database.DB_PATH = self.db_path
        config.PROCESSED_DIR = self.processed_dir
        config.MEDIAMTX_INTERNAL_TOKEN = ""
        database.init_db()

        self.fake_mtx = FakeMediaMtxClient()
        self.mtx_patch = patch.object(live_service, "get_mediamtx_client", return_value=self.fake_mtx)
        self.mtx_patch.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.mtx_patch.stop()
        database.DB_PATH = self.old_db_path
        config.PROCESSED_DIR = self.old_processed_dir
        config.MEDIAMTX_INTERNAL_TOKEN = self.old_token
        self.temp_dir.cleanup()

    def test_start_status_duplicate_end_and_vod_coexistence(self):
        # 1. Seed a ready VOD video to verify VOD catalogue stays intact
        with database.get_connection() as conn:
            conn.execute(
                """INSERT INTO videos (video_id, title, description, duration_s, resolutions, status, hls_path)
                   VALUES ('vod-1', 'Sample VOD', 'VOD desc', 12.5, '["360p"]', 'ready', 'processed/vod-1')"""
            )

        # 2. Initial public live status is offline and no-cache
        r_init = self.client.get("/live/current")
        self.assertEqual(r_init.status_code, 200)
        self.assertIn("no-store", r_init.headers.get("cache-control", ""))
        self.assertFalse(r_init.json()["active"])
        self.assertEqual(r_init.json()["status"], "none")

        # 3. Start broadcast
        r_start = self.client.post(
            "/admin/live/start",
            json={"title": "Live Demo", "description": "Camera feed"},
        )
        self.assertEqual(r_start.status_code, 201)
        start_body = r_start.json()
        self.assertEqual(start_body["status"], "starting")
        self.assertTrue(start_body["publish_token"])
        stream_path = start_body["stream_path"]
        session_id = start_body["session_id"]

        # 4. Duplicate start is rejected with 409 Conflict
        r_dup = self.client.post("/admin/live/start", json={"title": "Second"})
        self.assertEqual(r_dup.status_code, 409)

        # 5. MediaMTX auth endpoint checks publish token and allows viewer read
        self.assertEqual(
            self.client.post(
                "/internal/mediamtx/auth",
                json={"path": stream_path, "action": "publish", "password": start_body["publish_token"]},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                "/internal/mediamtx/auth",
                json={"path": stream_path, "action": "publish", "password": "bad"},
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/internal/mediamtx/auth",
                json={"path": stream_path, "action": "read"},
            ).status_code,
            200,
        )

        # 6. Simulate MediaMTX publisher ready -> /live/current reflects live without publish_token
        self.fake_mtx.ready_paths.add(stream_path)
        r_live = self.client.get("/live/current")
        self.assertEqual(r_live.status_code, 200)
        self.assertIn("no-store", r_live.headers.get("cache-control", ""))
        live_body = r_live.json()
        self.assertTrue(live_body["active"])
        self.assertEqual(live_body["status"], "live")
        self.assertEqual(live_body["whep_url"], f"/webrtc/{stream_path}/whep")
        self.assertNotIn("publish_token", r_live.text)
        self.assertNotIn(start_body["publish_token"], r_live.text)

        # 7. Admin ends broadcast -> MediaMTX sessions kicked and DB marked ended
        r_end = self.client.post("/admin/live/end", params={"session_id": session_id})
        self.assertEqual(r_end.status_code, 200)
        self.assertEqual(r_end.json()["status"], "ended")
        self.assertIn(stream_path, self.fake_mtx.kicked_paths)

        # 8. Ended live stream is NOT archived into VOD catalogue; existing VOD remains intact
        r_videos = self.client.get("/videos")
        self.assertEqual(r_videos.status_code, 200)
        videos = r_videos.json()
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]["video_id"], "vod-1")

    def test_unexpected_publisher_disconnect_ends_session(self):
        r_start = self.client.post("/admin/live/start", json={"title": "Disconnect Test"})
        self.assertEqual(r_start.status_code, 201)
        data = r_start.json()
        stream_path = data["stream_path"]
        session_id = data["session_id"]

        # Publisher connects
        self.fake_mtx.ready_paths.add(stream_path)
        self.assertEqual(self.client.get("/live/current").json()["status"], "live")

        # Publisher drops unexpectedly without calling /admin/live/end
        self.fake_mtx.ready_paths.discard(stream_path)
        r_after = self.client.get("/live/current", params={"session_id": session_id})
        self.assertEqual(r_after.status_code, 200)
        body = r_after.json()
        self.assertFalse(body["active"])
        self.assertEqual(body["status"], "ended")

        # New broadcast can now start cleanly
        r_next = self.client.post("/admin/live/start", json={"title": "Next Broadcast"})
        self.assertEqual(r_next.status_code, 201)


if __name__ == "__main__":
    unittest.main()
