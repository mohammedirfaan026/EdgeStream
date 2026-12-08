"""Regression tests for ML timestamps and online feature construction."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app import database
from app.monitoring import event_processor
from app.prediction import features, labeler
from app.routes import metrics
from app.routes.metrics import MetricsPayload


class PredictionPipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "telemetry.db"
        self.conn = sqlite3.connect(self.db_path)
        self.conn.execute(
            """CREATE TABLE playback_events (
                session_id TEXT, recorded_at TEXT, playback_time_s REAL,
                buffer_s REAL, bitrate_kbps REAL, dl_speed_kbps REAL,
                dl_time_ms REAL, is_buffering INTEGER, quality_level INTEGER
            )"""
        )
        self.old_labeler_path = labeler.DB_PATH
        self.old_features_path = features.DB_PATH
        labeler.DB_PATH = self.db_path
        features.DB_PATH = self.db_path

    def tearDown(self):
        labeler.DB_PATH = self.old_labeler_path
        features.DB_PATH = self.old_features_path
        self.conn.close()
        self.temp_dir.cleanup()

    def test_labeler_accepts_mixed_sqlite_and_iso_timestamps(self):
        self.conn.executemany(
            "INSERT INTO playback_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("session-1", "2026-11-03 14:11:25", 0, 5, 800, 1000, 500, 0, 0),
                ("session-1", "2026-11-03T14:11:29.215246", 4, 3, 800, 900, 600, 0, 0),
                ("session-1", "2026-11-03T14:11:34Z", 9, 0, 800, 500, 900, 1, 0),
            ],
        )
        self.conn.commit()

        labeled = labeler.label_events_from_db()

        self.assertEqual(list(labeled["label"]), [1, 1, 0])

    def test_online_buffer_trend_uses_immediately_prior_sample(self):
        self.conn.executemany(
            "INSERT INTO playback_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("session-1", "2026-11-03 14:11:20", 0, 8, 800, 1000, 500, 0, 0),
                ("session-1", "2026-11-03 14:11:25", 5, 6, 800, 1000, 500, 0, 0),
            ],
        )
        self.conn.commit()

        result = features.extract_features("session-1", {"buffer_duration_s": 4})

        self.assertEqual(result["buffer_trend"], -2.0)

    def test_metrics_payload_requires_a_timezone_aware_timestamp(self):
        with self.assertRaises(ValueError):
            MetricsPayload(
                session_id="session-1",
                video_id="video-1",
                timestamp="2026-11-03T14:11:25",
            )

        payload = MetricsPayload(
            session_id="session-1",
            video_id="video-1",
            timestamp="2026-11-03T14:11:25Z",
        )
        self.assertEqual(payload.timestamp.tzinfo.utcoffset(payload.timestamp).total_seconds(), 0)

    def test_ingestion_persists_the_browser_timestamp_in_utc(self):
        api_db_path = Path(self.temp_dir.name) / "api.db"
        old_database_path = database.DB_PATH
        old_features_path = features.DB_PATH
        database.DB_PATH = api_db_path
        features.DB_PATH = api_db_path
        event_processor._last_buffering_state.clear()
        try:
            database.init_db()
            response = metrics.ingest_metrics(MetricsPayload(
                session_id="session-api",
                video_id="video-api",
                timestamp="2026-11-03T14:11:25+05:30",
                buffer_duration_s=1.5,
                is_buffering=True,
            ))

            self.assertTrue(response["received"])
            with database.get_connection() as conn:
                event = conn.execute(
                    "SELECT recorded_at FROM playback_events"
                ).fetchone()
                buffering_event = conn.execute(
                    "SELECT occurred_at FROM buffering_events"
                ).fetchone()
            self.assertEqual(event["recorded_at"], "2026-11-03T08:41:25+00:00")
            self.assertEqual(buffering_event["occurred_at"], "2026-11-03T08:41:25+00:00")
        finally:
            database.DB_PATH = old_database_path
            features.DB_PATH = old_features_path
            event_processor._last_buffering_state.clear()


if __name__ == "__main__":
    unittest.main()
