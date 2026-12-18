# yt-to-rutube - Windows app for migrating videos, playlists, and series from YouTube to RUTUBE

**Language:** [Русский](README.md) | English

[![Latest Release](https://img.shields.io/github/v/release/Ozimnadius/yt-to-rutube?label=Release)](https://github.com/Ozimnadius/yt-to-rutube/releases/latest)
[![Windows Platform](https://img.shields.io/badge/Windows-10%20%2F%2011-0078D6)](https://github.com/Ozimnadius/yt-to-rutube/releases/latest)
[![MIT License](https://img.shields.io/github/license/Ozimnadius/yt-to-rutube?label=License)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB)](#running-from-source-testing-and-building)

Free, open-source (MIT) local Windows desktop application and Python CLI tool for automatically transferring videos, playlists, and multi-episode series from YouTube to a RUTUBE channel.

[Project Page](https://ozimnadius.github.io/yt-to-rutube/) | [Download for Windows (.exe)](https://github.com/Ozimnadius/yt-to-rutube/releases/latest) | [Comparison with Built-in Migration](#how-yt-to-rutube-differs-from-rutubes-built-in-migration) | [Features](#key-features) | [Installation](#windows-installation-recommended) | [FAQ](#frequently-asked-questions-faq)

The app runs 100% locally on your PC with no third-party servers: it opens in a lightweight native Windows window powered by `pywebview` (`Edge WebView2`), minimizes to the system tray, downloads videos up to 1080p with original Russian audio preference, uploads directly to RUTUBE Studio via HTTP API + TUS 1.0.0 with automatic browser fallback, configures multi-episode playlists in RUTUBE "Series" mode after moderation, syncs across PCs via Yandex Disk, and supports scheduled publishing.

## How yt-to-rutube differs from RUTUBE's built-in migration

RUTUBE provides an official server-side channel migration tool, which is great for a one-off copy of your own verified YouTube channel. For ongoing workflows and granular control, `yt-to-rutube` covers different scenarios:

| Scenario | Built-in RUTUBE Studio Migration | `yt-to-rutube` |
|---|---|---|
| Transfer individual videos, curated sets, or arbitrary playlists by URL | Designed for migrating your own verified YouTube channel | Yes, any video URLs, episode lists, or YouTube playlists |
| Automatic "Series" mode (playlist + season/episode numbering) | Manual setup after import | Fully automatic once episodes clear moderation |
| Scheduled publishing (daily slot limit + catch-up runs) | Not supported | Yes, counting an entire series as 1 daily slot |
| YouTube playlist subscriptions (auto-publishing new releases) | Not supported | Yes, with duplicate tracking |
| Prefer original Russian audio track (avoiding YouTube English auto-dub) | Depends on server-side import | Yes, prioritizes `language^=ru` and direct HTTPS MP4 (H.264) up to 1080p |
| Preview and edit titles, descriptions, and categories before upload | After import | Yes, directly in the queue before uploading |
| Multi-PC sync for queue, history, and subscriptions | Cloud service (not needed) | Yes, built-in Yandex Disk (OAuth 2.0 PKCE) or shared folder / private Git |
| Runs while your PC is turned off | Yes, processed on RUTUBE servers | No, downloads and uploads locally from your PC |

## Key features

- **Native Windows window + system tray:** lightweight UI built on system `Edge WebView2` (no Electron, no Node.js), light and dark themes, single-instance lock, minimizing to the tray on `X` without interrupting uploads, and optional Windows autostart.
- **Fast hybrid RUTUBE uploader:** streams uploads directly via `Tus-Resumable: 1.0.0` + RUTUBE Studio HTTP API with accurate `0-100%` progress and `HEAD`-based resume. Automatically falls back to an isolated Playwright browser profile (Google Chrome or built-in Microsoft Edge) for login, captcha, or API changes.
- **Automatic "Series" mode:** when uploading 2 or more episodes, the app creates a RUTUBE playlist, attaches episodes in order, tracks live processing/moderation statuses, and automatically enables "Series" mode with season and episode numbers once moderation completes.
- **Live statuses & duplicate protection:** tracks `Processing (%) -> Moderation -> Published` live in the queue, reconciles history against your RUTUBE channel, and cleans up temporary `tmp/` files automatically.
- **Playlist subscriptions & scheduler:** daily publishing at a chosen hour with a daily slot limit (an entire series counts as 1 slot) and catch-up execution if the PC was off.
- **Smart quality, audio, thumbnails & categories:** prefers direct HTTPS MP4 (H.264 `avc1`) up to 1080p and original Russian audio (`language^=ru`), converts WebP thumbnails via bundled `ffmpeg`, and auto-selects categories from RUTUBE's 42-category catalog.
- **Multi-PC cloud sync:** built-in Yandex Disk sync using OAuth 2.0 PKCE (no `client_secret` in source code), Windows DPAPI token encryption, isolated `app:/` storage, and smart two-way JSON merging with deletion tombstones (`sync_tombstones.json`), or any cloud folder / private Git repository.

## Windows installation (recommended)

No Python, Git, Node.js, or FFmpeg installation is required - official `yt-dlp.exe`, `ffmpeg.exe`, and `ffprobe.exe` binaries are bundled inside the release. All releases are built transparently in public GitHub Actions directly from this repository.

1. Open [Latest Release](https://github.com/Ozimnadius/yt-to-rutube/releases/latest) and download `yt-to-rutube-Setup-<version>.exe` (a portable `yt-to-rutube-<version>-win64-portable.zip` and `SHA256SUMS.txt` are also provided).
2. Run the installer.
   - **Windows SmartScreen note:** because this free open-source installer is not signed with a paid EV certificate, Windows SmartScreen may show a standard warning on first launch ("More info -> Run anyway"). You can verify file integrity anytime with `certutil -hashfile yt-to-rutube-Setup-<version>.exe SHA256` against `SHA256SUMS.txt`.
3. Follow the setup wizard: administrator privileges are not required (installs to `%LOCALAPPDATA%\Programs\yt-to-rutube`).
4. **First sign-in to RUTUBE Studio:** click **Войти (Sign in)** in the header. An isolated Chrome or Microsoft Edge window opens (your personal browser profile is untouched). Sign in to `studio.rutube.ru` and close the window.

## Built-in updates

- **App updates:** checks stable [GitHub Releases](https://github.com/Ozimnadius/yt-to-rutube/releases) automatically every 12 hours (or on demand in Settings), verifies `SHA256SUMS.txt`, and performs a silent in-place upgrade keeping all data and settings.
- **`yt-dlp.exe` updates:** if YouTube changes extraction and returns `HTTP 403`, click **Обновить yt-dlp** in Settings to atomically download and SHA-256 verify the latest official `yt-dlp.exe` without waiting for a new app release.

## Frequently asked questions (FAQ)

### How does yt-to-rutube avoid YouTube's automatic English dubbing?
By default, `yt-dlp` may receive an auto-dubbed English track or slow HLS stream. `yt-to-rutube` prioritizes direct HTTPS MP4 (`avc1`, up to 1080p) and original Russian audio (`language^=ru`).

### Is signing in to RUTUBE Studio safe?
Yes. The app runs strictly locally on your computer with zero telemetry and sends no passwords or cookies to third-party servers. Authentication happens directly on `studio.rutube.ru` inside an isolated local browser profile. The full source code is open under MIT, and releases are built publicly in GitHub Actions with `SHA256SUMS.txt`.

### Can I synchronize my queue and upload history between two Windows PCs?
Yes. Connect Yandex Disk in Settings (uses OAuth 2.0 PKCE + Windows DPAPI encryption + two-way JSON merge with deletion tombstones), or point `data_dir` to any cloud-synced folder or your own private Git repository.

## Running from source, testing, and building

Requirements: **Python 3.11+**, **Git**, **ffmpeg** in `PATH`, and **Google Chrome** or **Microsoft Edge**.

```powershell
git clone https://github.com/Ozimnadius/yt-to-rutube.git
cd yt-to-rutube
python -m venv .venv
.\.venv\Scripts\pip.exe install -e ".[dev]"

# Launch native window + system tray:
.\.venv\Scripts\python.exe -m yt2rutube tray

# Run frontend syntax check and test suite:
node --check src/yt2rutube/static/app.js
.\.venv\Scripts\pytest.exe -v
```

To build the standalone Windows `.exe` installer and portable `.zip`, install `.[dev,build]` and run `.\.venv\Scripts\python.exe packaging/build_release.py` (see [README.md](README.md) for full packaging flags).

## Documentation & License

- [README.md](README.md) - Full Russian documentation.
- [CHANGELOG.md](CHANGELOG.md) - Release history.
- [docs/STATUS.md](docs/STATUS.md) - Current architecture and status.
- [docs/DECISIONS.md](docs/DECISIONS.md) - Architecture decision log.
- Released under the **MIT License** - see [LICENSE](LICENSE).
