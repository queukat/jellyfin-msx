import asyncio
import re
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path

ALLOWED_SPEEDS = (1.0, 1.25, 1.5)
SAFE_FILE = re.compile(r"^(index\.m3u8|seg_[0-9]{4,6}\.ts)$")


class SpeedStreamer:
    """Manages a single local ffmpeg HLS process for server-side 1.25x/1.5x playback."""

    def __init__(self):
        self.speed: float = 1.0
        self.root = Path(tempfile.gettempdir()) / "jellyfin-msx-speed"
        self.root.mkdir(parents=True, exist_ok=True)
        self._proc: subprocess.Popen | None = None
        self._job_id: str | None = None
        self._job_dir: Path | None = None

    def set_speed(self, speed: float) -> float:
        if speed not in ALLOWED_SPEEDS:
            speed = 1.0
        self.speed = speed
        if speed == 1.0:
            self.stop()
        return self.speed

    def stop(self):
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        if self._job_dir and self._job_dir.exists():
            shutil.rmtree(self._job_dir, ignore_errors=True)
        self._job_id = None
        self._job_dir = None

    async def start(self, source_url: str, speed: float) -> str:
        self.stop()
        job_id = secrets.token_hex(8)
        job_dir = self.root / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        playlist = job_dir / "index.m3u8"
        seg_pattern = str(job_dir / "seg_%04d.ts")

        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            source_url,
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-filter:v",
            f"setpts=PTS/{speed:.2f}",
            "-filter:a",
            f"atempo={speed:.2f}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "48",
            "-maxrate",
            "4000k",
            "-bufsize",
            "8000k",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ac",
            "2",
            "-f",
            "hls",
            "-hls_time",
            "4",
            "-hls_list_size",
            "0",
            "-hls_playlist_type",
            "event",
            "-hls_segment_filename",
            seg_pattern,
            str(playlist),
        ]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        self._job_id = job_id
        self._job_dir = job_dir

        for _ in range(60):
            if self._proc.poll() is not None:
                break
            if playlist.exists() and ".ts" in playlist.read_text(encoding="utf-8", errors="ignore"):
                return job_id
            await asyncio.sleep(0.2)
        if playlist.exists():
            return job_id
        self.stop()
        raise RuntimeError("ffmpeg failed to start speed stream")

    def resolve_file(self, job_id: str, filename: str) -> Path | None:
        if job_id != self._job_id or not self._job_dir or not SAFE_FILE.fullmatch(filename):
            return None
        target = self._job_dir / filename
        return target if target.exists() else None
