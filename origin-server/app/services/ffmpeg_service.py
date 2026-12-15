"""
ffmpeg_service.py — Video transcoding using FFmpeg.

This module wraps FFmpeg subprocess calls.
All FFmpeg work runs in a thread-pool executor so it does not
block FastAPI's async event loop.

Workflow:
  1. Probe source file to get duration.
  2. Transcode each configured resolution to HLS format.
  3. Write a master HLS playlist linking all quality levels.
  4. Update the DB job and video records throughout.
"""
import asyncio
import json
import os
import subprocess
import shutil
import threading
from pathlib import Path

from app.config import FFMPEG_BIN, FFPROBE_BIN, SEGMENT_DURATION, RESOLUTIONS, PROCESSED_DIR, UPLOAD_DIR
from app.database import get_connection

_THUMB_LOCKS_GUARD = threading.Lock()
_THUMB_LOCKS: dict[str, threading.Lock] = {}


def _resolve_ffmpeg_bin() -> str:
    """Resolve FFmpeg binary path, checking standard Windows fallback location."""
    if FFMPEG_BIN != "ffmpeg" or shutil.which(FFMPEG_BIN):
        return FFMPEG_BIN
    win_default = Path(r"C:\ffmpeg\bin\ffmpeg.exe")
    if win_default.is_file():
        return str(win_default)
    return FFMPEG_BIN


def generate_thumbnail(source_path: Path, dest_path: Path) -> bool:
    """
    Extract the first video frame as a 640px-wide JPEG thumbnail.
    Returns True if a non-empty image file was written, False otherwise.
    """
    if not source_path.is_file():
        return False

    tmp_path = dest_path.with_name(f".{dest_path.stem}.tmp{dest_path.suffix}")
    cmd = [
        _resolve_ffmpeg_bin(),
        "-y",
        "-i", str(source_path),
        "-frames:v", "1",
        "-vf", "scale=640:-2",
        "-q:v", "3",
        str(tmp_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
            os.replace(tmp_path, dest_path)
            return True
    except Exception:
        pass
    tmp_path.unlink(missing_ok=True)
    return False


def ensure_video_thumbnail(video_id: str) -> Path | None:
    """
    Return the path to processed/{video_id}/thumbnail.jpg, lazily extracting the
    first frame from the upload or initial HLS segment for older videos.
    """
    if not video_id or ".." in video_id or "/" in video_id or "\\" in video_id:
        return None
    hls_dir = (PROCESSED_DIR / video_id).resolve()
    if hls_dir.parent != PROCESSED_DIR.resolve() or not hls_dir.is_dir():
        return None

    thumb_path = hls_dir / "thumbnail.jpg"
    if thumb_path.is_file() and thumb_path.stat().st_size > 0:
        return thumb_path

    with _THUMB_LOCKS_GUARD:
        lock = _THUMB_LOCKS.setdefault(video_id, threading.Lock())

    with lock:
        if thumb_path.is_file() and thumb_path.stat().st_size > 0:
            return thumb_path

        candidates: list[Path] = []
        if UPLOAD_DIR.is_dir():
            candidates.extend(sorted(UPLOAD_DIR.glob(f"{video_id}.*")))
        for res in ("480p", "360p", "720p"):
            candidates.append(hls_dir / f"seg_00000_{res}.ts")
        candidates.extend(sorted(hls_dir.glob("seg_00000_*.ts")))

        for src in candidates:
            if src.is_file() and generate_thumbnail(src, thumb_path):
                return thumb_path

    return None


# ─── Public API ────────────────────────────────────────────────────────────────

async def transcode_video(video_id: str, job_id: str, source_path: Path) -> None:
    """
    Async entry point — offloads blocking FFmpeg work to a thread.
    Called by the FastAPI BackgroundTasks mechanism.
    """
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, _run_ffmpeg_blocking, video_id, job_id, source_path)


# ─── Internal helpers ──────────────────────────────────────────────────────────

def _run_ffmpeg_blocking(video_id: str, job_id: str, source_path: Path) -> None:
    """Transcode to a private staging directory and publish only validated output."""
    out_dir = PROCESSED_DIR / video_id
    work_dir = PROCESSED_DIR / f".{video_id}.processing-{job_id}"
    _update_job(job_id, "processing", 5)

    try:
        if out_dir.exists():
            raise FileExistsError(f"Published output already exists for video {video_id}.")
        if work_dir.exists():
            shutil.rmtree(work_dir)
        work_dir.mkdir(parents=True)

        duration_s = _probe_duration(source_path)
        if duration_s is None:
            raise ValueError("Upload is not a readable video with a valid duration.")
        completed_variants = []
        for i, (label, width, height, bitrate_kbps) in enumerate(RESOLUTIONS):
            seg_pattern = str(work_dir / f"seg_%05d_{label}.ts")
            playlist_out = str(work_dir / f"{label}.m3u8")
            cmd = [
                FFMPEG_BIN, "-y", "-i", str(source_path),
                "-vf", f"scale={width}:{height}",
                "-c:v", "libx264", "-preset", "fast", "-crf", "23",
                "-b:v", f"{bitrate_kbps}k", "-c:a", "aac", "-b:a", "128k",
                "-hls_time", str(SEGMENT_DURATION), "-hls_playlist_type", "vod",
                "-hls_segment_filename", seg_pattern, playlist_out,
            ]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
            if result.returncode != 0:
                raise RuntimeError(result.stderr[-2000:] or f"FFmpeg failed for {label}.")

            _validate_media_playlist(work_dir, f"{label}.m3u8")
            completed_variants.append((label, width, height, bitrate_kbps))
            progress = 5 + int(((i + 1) / len(RESOLUTIONS)) * 85)
            _update_job(job_id, "processing", progress)

        _write_master_playlist(work_dir / "master.m3u8", completed_variants)
        _validate_master_playlist(work_dir)
        try:
            generate_thumbnail(source_path, work_dir / "thumbnail.jpg")
        except Exception:
            pass
        os.replace(work_dir, out_dir)

        _update_video_status(
            video_id,
            status="ready",
            hls_path=str(out_dir),
            resolutions=[variant[0] for variant in completed_variants],
            duration_s=duration_s,
        )
        _update_job(job_id, "ready", 100)
    except Exception as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        _update_job(job_id, "failed", 0, str(exc)[-2000:])
        _update_video_status(video_id, "failed", None, [])


def _validate_media_playlist(directory: Path, playlist_name: str) -> None:
    """Reject partial or malformed FFmpeg output before it can be published."""
    playlist = directory / playlist_name
    if not playlist.is_file() or playlist.stat().st_size == 0:
        raise ValueError(f"Missing or empty HLS playlist: {playlist_name}")

    lines = [line.strip() for line in playlist.read_text(encoding="utf-8").splitlines()]
    if not lines or lines[0] != "#EXTM3U" or "#EXT-X-ENDLIST" not in lines:
        raise ValueError(f"Incomplete HLS VOD playlist: {playlist_name}")

    segments = [line for line in lines if line and not line.startswith("#")]
    if not segments:
        raise ValueError(f"HLS playlist has no segments: {playlist_name}")
    for segment in segments:
        segment_path = (directory / segment).resolve()
        if (segment_path.parent != directory.resolve() or not segment_path.is_file()
                or segment_path.stat().st_size == 0):
            raise ValueError(f"Missing or invalid HLS segment in {playlist_name}: {segment}")


def _validate_master_playlist(directory: Path) -> None:
    """Ensure the master playlist points to existing rendition playlists."""
    master = directory / "master.m3u8"
    if not master.is_file() or master.stat().st_size == 0:
        raise ValueError("Missing or empty master HLS playlist.")
    lines = [line.strip() for line in master.read_text(encoding="utf-8").splitlines()]
    if not lines or lines[0] != "#EXTM3U":
        raise ValueError("Invalid master HLS playlist header.")

    variants = [line for line in lines if line.endswith(".m3u8")]
    if not variants:
        raise ValueError("Master HLS playlist contains no variants.")
    for variant in variants:
        variant_path = (directory / variant).resolve()
        if variant_path.parent != directory.resolve() or not variant_path.is_file():
            raise ValueError(f"Missing or invalid HLS variant playlist: {variant}")

def _probe_duration(source_path: Path) -> float | None:
    """
    Use ffprobe to extract video duration in seconds.
    Returns None if probing fails (non-fatal; duration stored as NULL).
    """
    probe_cmd = [
        FFPROBE_BIN,
        "-v", "quiet",
        "-print_format", "json",
        "-show_format", "-show_streams",
        str(source_path),
    ]
    try:
        result = subprocess.run(probe_cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0:
            info = json.loads(result.stdout)
            if not any(stream.get("codec_type") == "video" for stream in info.get("streams", [])):
                return None
            return float(info.get("format", {}).get("duration", 0)) or None
    except Exception:
        pass
    return None


def _write_master_playlist(master_path: Path, variants: list) -> None:
    """
    Write an HLS master playlist referencing all quality-level playlists.
    Format follows HLS spec (RFC 8216).
    """
    with open(master_path, "w") as f:
        f.write("#EXTM3U\n")
        f.write("#EXT-X-VERSION:3\n\n")

        # Write lowest to highest bitrate for standard player compatibility
        for label, width, height, bitrate_kbps in sorted(variants, key=lambda v: v[3]):
            bandwidth = bitrate_kbps * 1000   # BANDWIDTH is in bits/s
            f.write(f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},"
                    f"RESOLUTION={width}x{height},"
                    f"NAME=\"{label}\"\n")
            f.write(f"{label}.m3u8\n")


# ─── DB helpers (internal) ─────────────────────────────────────────────────────

def _update_job(job_id: str, status: str, progress: int, error: str = None) -> None:
    """Update a processing job's status and progress in the DB."""
    with get_connection() as conn:
        conn.execute(
            """UPDATE processing_jobs
               SET status=?, progress=?, error_msg=?,
                   finished_at = CASE WHEN ? IN ('ready','failed')
                                 THEN datetime('now') ELSE finished_at END
               WHERE job_id=?""",
            (status, progress, error, status, job_id),
        )


def _update_video_status(
    video_id: str,
    status: str,
    hls_path: str | None,
    resolutions: list,
    duration_s: float | None = None,
) -> None:
    """Update a video's status, resolutions, and duration after transcoding."""
    with get_connection() as conn:
        conn.execute(
            """UPDATE videos
               SET status=?, hls_path=?, resolutions=?, duration_s=?
               WHERE video_id=?""",
            (status, hls_path, json.dumps(resolutions), duration_s, video_id),
        )
