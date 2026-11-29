# Jellyfin MSX (Vestel / Vewd Edition)

A lightweight, self-hosted **Jellyfin** client for **Media Station X (MSX)**, tailored for legacy Smart TVs without a native Jellyfin app (including **Vestel MB211 / Vewd / Opera TV** via Vewd `Web App Tester`).

Built on top of [alexanderhetzel/jellyfin-msx](https://github.com/alexanderhetzel/jellyfin-msx) (originally derived from [SerhiyRomanov/jellyfin-msx](https://github.com/SerhiyRomanov/jellyfin-msx)).

## Features

- **Jellyfin-style TV interface:**
  - Left sidebar with **Continue Watching**, **Next Up** (sorted newest first), **Recently Added**, and all Jellyfin libraries.
  - Vertical-scrolling **6×2** poster grids (no manual pagination buttons) with release-date sorting for libraries and ascending order for seasons/episodes.
  - Dark Jellyfin color palette (`#00a4dc` / `#aa5cc3` on `#1c1f2b`).
- **Smart playback for legacy Smart TVs:**
  - Conservative **Vestel MB211 (Vewd `html5av/plugin`)** codec profile: Direct Play for `MP4 + 8-bit H.264 + AAC/MP3`; automatic H.264/AAC HLS transcoding for `MKV`, `HEVC` (including 10-bit `Main 10`), `AC3/EAC3/DTS`, and unsupported streams.
  - **Direct HLS passthrough** for local HTTP `.strm` HLS streams (zero `ffmpeg` overhead when the source is already HLS).
  - Configurable transcoding bitrate cap (`MSX_MAX_BITRATE`) and 6-segment HLS buffering for smooth playback.
- **Episode & multi-version workflow:**
  - Browse episodes first; if an episode has multiple versions/dubs (`MediaSources`), pick the dub directly and automatically advance to the next episode in the same dub (`trigger:complete`).
  - Pressing **Back** stops playback immediately (`trigger:back: player:stop`).
  - Clean single-line player header (`S01E02 • Dub • Series Title`).
- **Quality-of-life features:**
  - **Persistent local TV session** (`MSX_LOCAL_SESSION_FILE`): pair once via companion browser/QR code — no repeated 8-hour code prompts across restarts.
  - **Playback speed controls** enabled in the extended MSX player bar (when supported by the TV's media engine).
  - **Resume support** via MSX `resume:key` and Jellyfin saved playback position (`PlaybackPositionTicks`).
  - **Intro & Outro auto-skip** powered by Jellyfin `/MediaSegments/{item_id}`.

## Quick Start

Requires **Python 3.12+** and **[uv](https://docs.astral.sh/uv/)**.

```bash
git clone https://github.com/queukat/jellyfin-msx.git
cd jellyfin-msx
uv sync --frozen
```

### Run on your LAN (HTTP)

Replace `<PC_LAN_IP>` with the local IP address of the machine running Jellyfin and this portal:

**Linux / macOS:**
```bash
export MSX_PUBLIC_URL=http://<PC_LAN_IP>:8090
export JELLYFIN_URL=http://<PC_LAN_IP>:8096
export MSX_ALLOW_HTTP=true
export MSX_ALLOW_TRANSCODING=true
export MSX_MAX_BITRATE=4000000
export MSX_LOCAL_SESSION_FILE="$PWD/.local_session.json"

uv run uvicorn jellyfin_msx.app:create_app --factory --host 0.0.0.0 --port 8090 --workers 1 --no-proxy-headers
```

**Windows (PowerShell):**
```powershell
$env:MSX_PUBLIC_URL = "http://<PC_LAN_IP>:8090"
$env:JELLYFIN_URL = "http://<PC_LAN_IP>:8096"
$env:MSX_ALLOW_HTTP = "true"
$env:MSX_ALLOW_TRANSCODING = "true"
$env:MSX_MAX_BITRATE = "4000000"
$env:MSX_LOCAL_SESSION_FILE = "$PWD\.local_session.json"

uv run uvicorn jellyfin_msx.app:create_app --factory --host 0.0.0.0 --port 8090 --workers 1 --no-proxy-headers
```

Make sure your firewall allows inbound LAN traffic on ports **8090** (MSX portal) and **8096** (Jellyfin).

## TV Setup (Media Station X / Vewd)

1. Open **Media Station X** on your TV.
   - On **Vestel / Vewd** TVs where MSX is not listed in the regional store, open **Web App Tester** in Vewd App Store and launch `http://msx.benzac.de/vewd.html`.
2. Go to **Settings → Start Parameter → Setup**.
3. Enter `<PC_LAN_IP>:8090` (without `http://`, and with the HTTPS lock disabled for local HTTP).
4. Open `http://<PC_LAN_IP>:8090/pair` on your phone or PC, enter the displayed TV code, and sign in to Jellyfin.
5. Select **Continue after pairing** on the TV. With `MSX_LOCAL_SESSION_FILE` set, future launches go straight into the Jellyfin sidebar without asking for a code again.

## Configuration

| Environment Variable | Default | Description |
| :--- | :--- | :--- |
| `MSX_PUBLIC_URL` | *(required)* | Origin reachable by the TV (e.g. `http://192.168.1.10:8090`) |
| `JELLYFIN_URL` | *(required)* | Jellyfin server URL reachable by both portal and TV |
| `MSX_ALLOW_HTTP` | `false` | Allow plain `http://` for local LAN deployments |
| `MSX_ALLOW_TRANSCODING` | `false` | Enable HLS transcoding and `.strm` playback |
| `MSX_MAX_BITRATE` | *(unset)* | Optional max transcoding bitrate in bps (e.g. `4000000`) |
| `MSX_LOCAL_SESSION_FILE` | *(unset)* | Path to persist the paired TV session locally |

## License & Provenance

Based on [alexanderhetzel/jellyfin-msx](https://github.com/alexanderhetzel/jellyfin-msx) (MIT licensed) and [SerhiyRomanov/jellyfin-msx](https://github.com/SerhiyRomanov/jellyfin-msx). See [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md).
