"""Tests for staged HLS processing and publication checks."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database
from app.main import app
from app.services import ffmpeg_service


class FfmpegServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.db_path = self.root / "origin.db"
        self.output_dir = self.root / "processed"
        self.output_dir.mkdir()
        self.old_db_path = database.DB_PATH
        self.old_processed_dir = ffmpeg_service.PROCESSED_DIR
        self.old_resolutions = ffmpeg_service.RESOLUTIONS
        database.DB_PATH = self.db_path
        ffmpeg_service.PROCESSED_DIR = self.output_dir
        ffmpeg_service.RESOLUTIONS = [("360p", 640, 360, 800)]
        database.init_db()
        with database.get_connection() as conn:
            conn.execute(
                "INSERT INTO videos (video_id, title) VALUES (?, ?)",
                ("video-1", "Test video"),
            )
            conn.execute(
                "INSERT INTO processing_jobs (job_id, video_id) VALUES (?, ?)",
                ("job-1", "video-1"),
            )

    def tearDown(self):
        database.DB_PATH = self.old_db_path
        ffmpeg_service.PROCESSED_DIR = self.old_processed_dir
        ffmpeg_service.RESOLUTIONS = self.old_resolutions
        self.temp_dir.cleanup()

    def _write_ffmpeg_output(self, command, missing_segment=False, **kwargs):
        segment_pattern = command[command.index("-hls_segment_filename") + 1]
        segment_path = Path(segment_pattern.replace("%05d", "00000"))
        playlist_path = Path(command[-1])
        if not missing_segment:
            segment_path.write_bytes(b"segment")
        playlist_path.write_text(
            "#EXTM3U\n#EXTINF:4.0,\nseg_00000_360p.ts\n#EXT-X-ENDLIST\n",
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stderr="", stdout="")

    def _video_and_job_status(self):
        with database.get_connection() as conn:
            video = conn.execute(
                "SELECT status, hls_path FROM videos WHERE video_id = ?", ("video-1",)
            ).fetchone()
            job = conn.execute(
                "SELECT status, progress, error_msg FROM processing_jobs WHERE job_id = ?", ("job-1",)
            ).fetchone()
        return dict(video), dict(job)

    def test_publishes_only_after_all_hls_files_validate(self):
        with patch.object(ffmpeg_service, "_probe_duration", return_value=42.0), \
                patch.object(ffmpeg_service.subprocess, "run", side_effect=self._write_ffmpeg_output):
            ffmpeg_service._run_ffmpeg_blocking("video-1", "job-1", self.root / "source.mp4")

        video, job = self._video_and_job_status()
        published = self.output_dir / "video-1"
        self.assertEqual(video["status"], "ready", job)
        self.assertEqual(job["status"], "ready")
        self.assertTrue((published / "master.m3u8").is_file())
        self.assertTrue((published / "360p.m3u8").is_file())
        self.assertTrue((published / "seg_00000_360p.ts").is_file())
        self.assertFalse(list(self.output_dir.glob("*.processing-*")))

    def test_missing_segment_marks_job_failed_without_publishing_output(self):
        with patch.object(ffmpeg_service, "_probe_duration", return_value=42.0), \
                patch.object(
                    ffmpeg_service.subprocess,
                    "run",
                    side_effect=lambda command, **kwargs: self._write_ffmpeg_output(
                        command, missing_segment=True
                    ),
                ):
            ffmpeg_service._run_ffmpeg_blocking("video-1", "job-1", self.root / "source.mp4")

        video, job = self._video_and_job_status()
        self.assertEqual(video["status"], "failed")
        self.assertEqual(job["status"], "failed")
        self.assertFalse((self.output_dir / "video-1").exists())
        self.assertEqual(list(self.output_dir.iterdir()), [])

    def test_unreadable_upload_is_rejected_before_transcoding(self):
        with patch.object(ffmpeg_service, "_probe_duration", return_value=None), \
                patch.object(ffmpeg_service.subprocess, "run") as run:
            ffmpeg_service._run_ffmpeg_blocking("video-1", "job-1", self.root / "invalid.mp4")

        video, job = self._video_and_job_status()
        self.assertEqual(video["status"], "failed")
        self.assertEqual(job["status"], "failed")
        run.assert_not_called()
        self.assertEqual(list(self.output_dir.iterdir()), [])

    def test_thumbnail_endpoints_lazy_extract_and_serve_jpeg(self):
        video_dir = self.output_dir / "video-1"
        video_dir.mkdir()
        (video_dir / "seg_00000_360p.ts").write_bytes(b"ts-data")

        def fake_ffmpeg(command, **kwargs):
            Path(command[-1]).write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")
            return SimpleNamespace(returncode=0, stderr="", stdout="")

        with patch.object(ffmpeg_service.subprocess, "run", side_effect=fake_ffmpeg):
            client = TestClient(app)
            hls_res = client.get("/hls/video-1/thumbnail.jpg")
            api_res = client.get("/videos/video-1/thumbnail")

        self.assertEqual(hls_res.status_code, 200)
        self.assertEqual(hls_res.headers["content-type"], "image/jpeg")
        self.assertEqual(hls_res.content, b"\xff\xd8\xff\xe0fake-jpeg")
        self.assertEqual(api_res.status_code, 200)
        self.assertTrue((video_dir / "thumbnail.jpg").is_file())


if __name__ == "__main__":
    unittest.main()
