import asyncio
import math
import re
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path

import httpx

ALLOWED_SPEEDS = (1.0, 1.25, 1.5)
SEG_SECONDS = 4
SAFE_FILE = re.compile(r"^(index\.m3u8|seg_([0-9]{4,6})\.ts)$")
EXTINF_RE = re.compile(r"^#EXTINF:\s*([0-9]+(?:\.[0-9]+)?)", re.MULTILINE)


class SpeedStreamer:
    """Manages a single local ffmpeg HLS process for server-side 1.25x/1.5x playback."""

    def __init__(self):
        self.root = Path(tempfile.gettempdir()) / "jellyfin-msx-speed"
        self.root.mkdir(parents=True, exist_ok=True)
        self._speed_file = self.root / "speed.txt"
        self.speed: float = self._load_speed()
        self._proc: subprocess.Popen | None = None
        self._job_id: str | None = None
        self._job_dir: Path | None = None
        self._duration: float = 0.0
        self._seq: int = 0
        self._lock = asyncio.Lock()

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def is_stale(self, seq: int | None) -> bool:
        return seq is not None and seq < self._seq

    async def _probe_hls_duration(self, url: str) -> float:
        """Sum #EXTINF lines from an upstream HLS playlist for exact duration."""
        if not url.startswith(("http://", "https://")):
            return 0.0
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=5.0) as client:
                resp = await client.get(url)
                if resp.status_code != 200:
                    return 0.0
                vals = [float(m) for m in EXTINF_RE.findall(resp.text)]
                return sum(vals) if vals else 0.0
        except Exception:
            return 0.0

    def _load_speed(self) -> float:
        try:
            val = float(self._speed_file.read_text(encoding="utf-8").strip())
            if val in ALLOWED_SPEEDS:
                return val
        except Exception:
            pass
        return 1.0

    def set_speed(self, speed: float) -> float:
        if speed not in ALLOWED_SPEEDS:
            speed = 1.0
        self.speed = speed
        try:
            self._speed_file.write_text(f"{speed:g}", encoding="utf-8")
        except Exception:
            pass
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
        self._duration = 0.0

    async def start(
        self,
        source_url: str,
        speed: float,
        orig_duration_s: float = 0.0,
        start_sec: int = 0,
        seq: int | None = None,
    ) -> str | None:
        exact_dur = await self._probe_hls_duration(source_url)
        if self.is_stale(seq):
            return None
        async with self._lock:
            if self.is_stale(seq):
                return None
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
            ]
            if source_url.startswith(("http://", "https://")):
                cmd += [
                    "-reconnect",
                    "1",
                    "-reconnect_streamed",
                    "1",
                    "-reconnect_delay_max",
                    "5",
                    "-rw_timeout",
                    "15000000",
                ]
            if start_sec >= 15:
                cmd += ["-ss", str(start_sec)]
            cmd += [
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
                "-force_key_frames",
                f"expr:gte(t,n_forced*{SEG_SECONDS})",
                "-sc_threshold",
                "0",
                "-maxrate",
                "3200k",
                "-bufsize",
                "4800k",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ac",
                "2",
                "-f",
                "hls",
                "-hls_time",
                str(SEG_SECONDS),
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
            effective_orig = exact_dur if exact_dur > 0 else orig_duration_s
            rem_orig = max(0.0, effective_orig - start_sec) if effective_orig > 0 else 0.0
            self._duration = (rem_orig / speed) if rem_orig > 0 else 0.0

        # Wait until seg_0000.ts is fully finalized (seg_0001.ts started or ffmpeg exited)
        seg0 = job_dir / "seg_0000.ts"
        seg1 = job_dir / "seg_0001.ts"
        for _ in range(75):
            if self.is_stale(seq) or self._job_id != job_id:
                return None
            if self._proc is None or self._proc.poll() is not None:
                break
            if seg0.exists() and seg1.exists():
                return job_id
            await asyncio.sleep(0.2)
        if self.is_stale(seq) or self._job_id != job_id:
            return None
        if seg0.exists() or playlist.exists():
            return job_id
        self.stop()
        raise RuntimeError("ffmpeg failed to start speed stream")

    def build_vod_manifest(self, job_id: str) -> bytes | None:
        if job_id != self._job_id or not self._job_dir:
            return None
        playlist = self._job_dir / "index.m3u8"
        if playlist.exists():
            text = playlist.read_text(encoding="utf-8", errors="ignore")
            if "#EXT-X-ENDLIST" in text:
                return text.encode("utf-8")
        if self._duration > 0:
            # Stay slightly conservative (-0.5s) so synthetic VOD never lists a non-existent tail segment.
            safe_dur = max(float(SEG_SECONDS), self._duration - 0.5)
            full_count = int(safe_dur // SEG_SECONDS)
            rem = safe_dur - full_count * SEG_SECONDS
            lines = [
                "#EXTM3U",
                "#EXT-X-VERSION:3",
                f"#EXT-X-TARGETDURATION:{SEG_SECONDS + 1}",
                "#EXT-X-MEDIA-SEQUENCE:0",
                "#EXT-X-PLAYLIST-TYPE:VOD",
            ]
            for i in range(full_count):
                lines.append(f"#EXTINF:{SEG_SECONDS:.3f},")
                lines.append(f"seg_{i:04d}.ts")
            if rem >= 1.0:
                lines.append(f"#EXTINF:{rem:.3f},")
                lines.append(f"seg_{full_count:04d}.ts")
            lines.append("#EXT-X-ENDLIST")
            return ("\n".join(lines) + "\n").encode("utf-8")
        if playlist.exists():
            return playlist.read_bytes()
        segs = sorted(self._job_dir.glob("seg_*.ts"))
        if segs:
            lines = [
                "#EXTM3U",
                "#EXT-X-VERSION:3",
                f"#EXT-X-TARGETDURATION:{SEG_SECONDS + 1}",
                "#EXT-X-MEDIA-SEQUENCE:0",
                "#EXT-X-PLAYLIST-TYPE:EVENT",
            ]
            for seg in segs[:-1] or segs:
                lines.append(f"#EXTINF:{SEG_SECONDS:.3f},")
                lines.append(seg.name)
            return ("\n".join(lines) + "\n").encode("utf-8")
        return None

    async def wait_segment(self, job_id: str, filename: str, timeout: float = 20.0) -> bytes | None:
        if job_id != self._job_id or not self._job_dir:
            return None
        m = SAFE_FILE.fullmatch(filename)
        if not m or not m.group(2):
            return None
        idx = int(m.group(2))
        target = self._job_dir / filename
        next_seg = self._job_dir / f"seg_{idx + 1:04d}.ts"
        steps = max(1, int(timeout / 0.15))
        for _ in range(steps):
            if job_id != self._job_id:
                return None
            proc_done = self._proc is None or self._proc.poll() is not None
            if target.exists() and (next_seg.exists() or proc_done):
                return target.read_bytes()
            if proc_done:
                return target.read_bytes() if target.exists() else None
            await asyncio.sleep(0.15)
        return target.read_bytes() if target.exists() else None
