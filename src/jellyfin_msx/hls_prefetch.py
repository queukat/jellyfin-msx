"""Lightweight in-memory HLS segment prefetcher for smooth DirectHLS playback on Smart TVs."""

from __future__ import annotations

import asyncio
import re
import secrets
from collections import OrderedDict
from dataclasses import dataclass, field
from urllib.parse import urljoin

import httpx

_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')


@dataclass
class PrefetchJob:
    job_id: str
    manifest: bytes
    segments: list[str]
    resources: dict[str, str]
    prefetch_ahead: int = 3
    max_cached: int = 8
    cache: OrderedDict[int, tuple[bytes, str]] = field(default_factory=OrderedDict)
    inflight: dict[int, asyncio.Task[tuple[bytes, str] | None]] = field(default_factory=dict)
    res_cache: dict[str, tuple[bytes, str]] = field(default_factory=dict)

    def cancel_all(self) -> None:
        for task in self.inflight.values():
            if not task.done():
                task.cancel()
        self.inflight.clear()
        self.cache.clear()
        self.res_cache.clear()


class HlsPrefetcher:
    """Rewrites a VOD HLS media playlist locally and prefetches upcoming segments in RAM."""

    def __init__(self, prefetch_ahead: int = 3, max_jobs: int = 2) -> None:
        self.prefetch_ahead = prefetch_ahead
        self.max_jobs = max_jobs
        self._jobs: OrderedDict[str, PrefetchJob] = OrderedDict()
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                follow_redirects=True,
                timeout=httpx.Timeout(connect=8.0, read=20.0, write=10.0, pool=8.0),
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            )
        return self._client

    async def close(self) -> None:
        for job in list(self._jobs.values()):
            job.cancel_all()
        self._jobs.clear()
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def start(self, manifest_url: str) -> str:
        client = self._get_client()
        url = manifest_url
        text = ""
        # Unwrap master playlist if needed (max 2 hops)
        for _ in range(2):
            resp = await client.get(url)
            resp.raise_for_status()
            url = str(resp.url)
            text = resp.text
            if "#EXT-X-STREAM-INF" not in text:
                break
            variant = _pick_best_variant(text, url)
            if not variant:
                break
            url = variant

        if "#EXTINF" not in text:
            raise ValueError("Not a valid HLS media playlist.")

        segments: list[str] = []
        resources: dict[str, str] = {}
        out_lines: list[str] = []
        res_counter = 0

        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("#"):
                if 'URI="' in line:
                    def _replace_uri(match: re.Match[str]) -> str:
                        nonlocal res_counter
                        abs_uri = urljoin(url, match.group(1))
                        res_name = f"res_{res_counter}"
                        res_counter += 1
                        resources[res_name] = abs_uri
                        return f'URI="{res_name}"'

                    line = _URI_ATTR_RE.sub(_replace_uri, line)
                out_lines.append(line)
            else:
                seg_idx = len(segments)
                segments.append(urljoin(url, line))
                out_lines.append(f"seg_{seg_idx}.ts")

        if not segments:
            raise ValueError("HLS playlist contains no segments.")

        job_id = secrets.token_urlsafe(8)
        manifest_bytes = ("\n".join(out_lines) + "\n").encode("utf-8")
        job = PrefetchJob(
            job_id=job_id,
            manifest=manifest_bytes,
            segments=segments,
            resources=resources,
            prefetch_ahead=self.prefetch_ahead,
        )

        # Keep memory bounded by evicting oldest jobs beyond max_jobs
        while len(self._jobs) >= self.max_jobs:
            _, old = self._jobs.popitem(last=False)
            old.cancel_all()
        self._jobs[job_id] = job

        # Warm the first few segments immediately so playback starts fast
        self._schedule_ahead(job, 0)
        return job_id

    def get_manifest(self, job_id: str) -> bytes | None:
        job = self._jobs.get(job_id)
        return job.manifest if job else None

    async def get_resource(self, job_id: str, name: str) -> tuple[bytes, str] | None:
        job = self._jobs.get(job_id)
        if not job or name not in job.resources:
            return None
        if name in job.res_cache:
            return job.res_cache[name]
        data = await self._fetch_bytes(job.resources[name], default_ct="application/octet-stream")
        if data is not None:
            job.res_cache[name] = data
        return data

    async def get_segment(self, job_id: str, index: int) -> tuple[bytes, str] | None:
        job = self._jobs.get(job_id)
        if not job or index < 0 or index >= len(job.segments):
            return None

        # Always keep upcoming segments warming in the background
        self._schedule_ahead(job, index + 1)

        if index in job.cache:
            job.cache.move_to_end(index)
            return job.cache[index]

        task = job.inflight.get(index)
        if task is None:
            task = self._ensure_fetch(job, index)

        try:
            result = await task
        except asyncio.CancelledError:
            return None
        return result

    def _schedule_ahead(self, job: PrefetchJob, start_index: int) -> None:
        end_index = min(len(job.segments), start_index + job.prefetch_ahead)
        for idx in range(start_index, end_index):
            if idx not in job.cache and idx not in job.inflight:
                self._ensure_fetch(job, idx)

    def _ensure_fetch(self, job: PrefetchJob, index: int) -> asyncio.Task[tuple[bytes, str] | None]:
        existing = job.inflight.get(index)
        if existing is not None:
            return existing
        task = asyncio.create_task(self._download_segment(job, index))
        job.inflight[index] = task
        return task

    async def _download_segment(self, job: PrefetchJob, index: int) -> tuple[bytes, str] | None:
        try:
            data = await self._fetch_bytes(job.segments[index], default_ct="video/MP2T")
            if data is not None and job.job_id in self._jobs:
                job.cache[index] = data
                job.cache.move_to_end(index)
                while len(job.cache) > job.max_cached:
                    job.cache.popitem(last=False)
            return data
        finally:
            job.inflight.pop(index, None)

    async def _fetch_bytes(self, url: str, default_ct: str) -> tuple[bytes, str] | None:
        client = self._get_client()
        for attempt in range(2):
            try:
                resp = await client.get(url)
                if resp.status_code == 200:
                    ct = resp.headers.get("content-type", "").split(";")[0].strip() or default_ct
                    return resp.content, ct
                if resp.status_code < 500:
                    return None
            except Exception:
                if attempt == 1:
                    return None
                await asyncio.sleep(0.25)
        return None


def _pick_best_variant(master_text: str, base_url: str) -> str | None:
    lines = [ln.strip() for ln in master_text.splitlines() if ln.strip()]
    best_bw = -1
    best_url: str | None = None
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
            nxt = lines[i + 1]
            if nxt.startswith("#"):
                continue
            bw = 0
            m = re.search(r"BANDWIDTH=(\d+)", line)
            if m:
                bw = int(m.group(1))
            if bw > best_bw:
                best_bw = bw
                best_url = urljoin(base_url, nxt)
    return best_url
