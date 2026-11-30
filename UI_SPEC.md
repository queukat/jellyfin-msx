# Jellyfin MSX UI/UX Specification

Living contract for the Vestel MB211 / Vewd MSX Jellyfin client. Every change must preserve these rules.

## 1. Navigation & Layout
- **Entry point:** Persistent local TV session (`MSX_LOCAL_SESSION_FILE`). When paired, `/msx/start.json`, `/msx/pair.json`, and `/msx/device/{secret}/pairing.json` bypass QR pairing and open the Jellyfin left sidebar (`menu.json`).
- **Left sidebar (`menu.json`):**
  - `Продолжить` (`resume.json`)
  - `Далее` (`nextup.json`, sorted newest `DateCreated` first)
  - `Недавние` (`latest.json`, sorted newest `DateCreated` first)
  - All Jellyfin libraries (movies, series, etc.)
  - `Скорость: <N>x` (`speed.json`: `1.0x`, `1.25x`, `1.5x`)
  - `Диагностика` (`diagnostics.json`)
- **Poster grids (`browse`, `resume`, `nextup`, `latest`, episodes):**
  - Vertical scrolling (`type: "list"`), continuous scroll (no manual next/prev page buttons, `Limit: 500`).
  - Exact **6×2** cards per screen (`layout: "0,0,2,3"`, `type: "separate"`, `imageFiller: "width"`).
  - Libraries sorted by release date descending (`PremiereDate,ProductionYear,SortName`); seasons and episodes sorted ascending (`ParentIndexNumber,IndexNumber`).
  - Episodes use the same vertical `6×2` poster cards as series/seasons.

## 2. Playback & Dubs
- **Episode → Dub order:** Opening a season shows episodes first.
  - Multi-dub episode → opens `dubs.json` → selecting a dub launches native MSX `playlist:` (`playlist.json`) containing only episodes in that exact dub from the chosen episode onward.
  - Single-source episode → launches directly with `player:auto:next` (and from `resume.json` / `nextup.json` via `playlist.json?dub=&start_id=...`).
  - `playlist.json` matches `start_id` against both primary `Episode.Id` and merged `MediaSources[].Id`.
- **Back button:** `trigger:back: player:eject` immediately stops and unloads the player.
- **Player header:** Single line above progress bar (`[1.25x •] S01E02 • Dub • Truncated Title`).
- **Codec & Speed:**
  - `1.0x`: Direct Play for `MP4 + 8-bit H.264 + AAC/MP3`; Direct HLS passthrough (with master playlist unwrapping) for local `.strm` HLS proxies; Jellyfin HLS transcode (`H.264 + AAC`, `4 Mbps`, `MinSegments=6`) for `MKV`/`HEVC`/`10-bit`.
  - `1.25x` / `1.5x`: Server-side `ffmpeg` (`setpts=PTS/<speed>`, `atempo=<speed>`) with VOD HLS manifest for full duration and seeking.

## 3. Progress & Skip Intro/Outro
- **Progress sync:** Silent `execute:silent:` checkpoints (`60s..88%`) to `POST /progress.json` returning `data: null` (zero MSX warnings). Uses Jellyfin `POST /Sessions/Playing/Progress` (never `/Stopped` mid-playback) and `POST /Users/{id}/PlayedItems/{id}` at 88%.
- **Skip Intro/Outro (`skip.json`):**
  - Must NOT auto-skip blindly.
  - Must be compact vertically and translucent/unobtrusive so it never blocks the video.
  - Auto-hides after 12 seconds (`close:skip-prompt`).
  - Outro button advances directly to next episode (`player:auto:next`) when a next episode exists.
