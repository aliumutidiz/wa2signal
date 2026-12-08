# wa2signal

A local web utility that pulls WhatsApp `.webp` stickers from a USB-connected Android phone over ADB, validates and optimizes them against Signal's technical limits, and uploads sticker packs through `signal-cli`. After upload, it opens the native Signal sticker install prompt directly on the connected phone via an ADB intent.

## Key Capabilities

- **Favorites & Added Pack Matching (No Root):** Matches SHA-256 digests of unencrypted `.webp` files in `WhatsApp Stickers` against filenames in WhatsApp's local `Backups/Stickers/` directory to pull only your starred favorites and third-party added sticker packs, without decrypting `.crypt14` backups or pulling thousands of unrelated chat stickers.
- **Fast Inspection & EXIF Metadata:** Parses WebP RIFF headers (`VP8X`, `VP8 `, `VP8L`, `ANMF`, `EXIF`) directly without decompressing pixel frames, reading dimensions, exact animation duration, WhatsApp pack name/publisher, and embedded sticker emojis across thousands of stickers in under a second.
- **Non-Destructive Parallel Optimization:** Leaves `workspace/raw/` strictly read-only. Re-encodes oversized or over-length static and animated stickers into `workspace/optimized/` across multiple CPU threads (`ThreadPoolExecutor`) to fit under Signal's 300 KB / `512x512` / 3.0s limits.
- **Zero-QR Signal Linking & Pack Install:** Captures the `sgnl://linkdevice?...` URI from `signal-cli link` and launches it directly in Signal on Android via ADB (with a standard black-on-white QR fallback). Automatically splits selections larger than 200 stickers into numbered packs, uploads via `signal-cli`, persists pack history, and opens `sgnl://addstickers?...` on the phone.
- **Zero Frontend Build Step:** Vanilla HTML, CSS, and ES modules served directly by FastAPI with cached `160x160` static thumbnails, hover-to-animate previews, infinite scroll, and SSE progress streaming.

## Prerequisites

- **Python 3.11+**
- **Android Platform Tools (`adb`)** with USB debugging enabled on your Android device:
  - Linux (Debian/Ubuntu): `sudo apt install adb`
  - macOS: `brew install android-platform-tools`
  - Windows: `winget install Google.PlatformTools` (Android Studio SDK `platform-tools` is also detected automatically)
- **`signal-cli`** (0.12+ recommended; requires Java 21+):
  - Linux / macOS: `brew install signal-cli` or extract a release tarball from [AsamK/signal-cli](https://github.com/AsamK/signal-cli/releases)
  - Windows: extract the `.tar.gz` release archive into `%LOCALAPPDATA%\signal-cli-<version>` or `C:\tools\signal-cli-<version>` (or add its `bin` folder to `PATH`)
- **Optional:** `ffmpeg` / `ffprobe` / `webpmux` are not required; inspection and re-encoding are handled directly with Python and Pillow.

## Quick Start

```bash
git clone https://github.com/aliumutidiz/wa2signal.git
cd wa2signal

python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows (PowerShell):
.venv\Scripts\Activate.ps1

pip install -e .
wa2signal
```

You can also invoke it as a Python module with explicit flags:

```bash
python -m wa2signal --host 127.0.0.1 --port 8742 --workspace ./workspace
```

Open `http://127.0.0.1:8742` in your browser.

### Configuration

CLI flags take precedence over environment variables:

| Flag | Environment Variable | Default | Purpose |
| --- | --- | --- | --- |
| `--host` | `WA2SIGNAL_HOST` | `127.0.0.1` | Bind address |
| `--port` | `WA2SIGNAL_PORT` | `8742` | Bind port |
| `--workspace` | `WA2SIGNAL_WORKSPACE` | `./workspace` | Runtime directory for local files and `state.json` |
| — | `WA2SIGNAL_ADB` | auto-detected | Explicit path to `adb` executable |
| — | `WA2SIGNAL_SIGNAL_CLI` | auto-detected | Explicit path to `signal-cli` executable |
| — | `WA2SIGNAL_SIGNAL_CONFIG` | `signal-cli` default | Custom `signal-cli` config directory |

The `./workspace/` directory is created lazily at runtime and ignored by Git:

- `workspace/raw/` — original `.webp` files pulled from the phone (never modified).
- `workspace/optimized/` — re-encoded `.webp` outputs.
- `workspace/thumbs/` — cached `160x160` static preview thumbnails for fast scrolling.
- `workspace/state.json` — cached analysis metadata, phone timestamps, favorite tags, and uploaded pack history (`pack_id`, `pack_key`, `signal.art` URL).

Use **Clear Local** in the top bar at any time to wipe local files in `workspace/` without touching your phone or your Signal upload history.

## Workflow

1. **Pull:** Connect your Android phone with USB debugging enabled, pick a pull scope, and click **Pull**:
   - `Favorites & Added` (default): matches SHA-256 digests against `WhatsApp/Backups/Stickers/` (starred favorites and third-party added sticker packs) and pulls only matching files. Falls back to `Recent (90d)` if local backups are disabled.
   - `Recent (90d)`: pulls stickers from `WhatsApp Stickers` modified/used on the phone within the last 90 days, ordered most-recently-used first.
   - `All Chat`: pulls all files in `WhatsApp Stickers` (excludes WhatsApp's bundled store packs).
   - `Store Packs`: pulls downloaded store packs from `WhatsApp Backup Excluded Stickers`.
   - `Everything`: pulls both chat stickers and store packs.
   Pulls are incremental: existing files in `workspace/raw/` are skipped while phone timestamps and favorite tags are refreshed.
2. **Filter & Optimize:** Filter by status (`All`, `Ready`, `Fixable`, `Failed`, `Selected`), source (`Favorites & Created`, `Created by Me`, `All Chat Stickers`, `Store Packs`, `All`), EXIF pack name, type (`Static` / `Animated`), or sort order (`Recently Used`, `Newest Date`, `Largest Size`, `Pack Name`).
   - **Static WebP:** Fitted proportionally onto a transparent `512x512` canvas with binary quality search (`85` down to `30`, then inner canvas downscaling if needed) targeting `<= 295 KB`.
   - **Animated WebP:** Trimmed to `3.0s`, then compressed through a monotonic FPS/quality/scale ladder (`15 -> 12 -> 10 -> 8` FPS, quality `72 -> 25`, inner canvas scale `1.0 -> 0.60`) with ratio-based pass skipping and multi-threaded batch execution. Files that still exceed 300 KB (or unsupported Lottie/ZIP store stickers) are marked `Failed` and excluded from selection.
3. **Link Signal:** Click **Link Device** (or the `Signal: unlinked` indicator) to start `signal-cli link -n "StickerBridge"`. Click **Open on Phone (ADB)** to open the linking prompt directly in Signal on Android, or scan the black-on-white QR code in Signal under *Settings -> Linked Devices*.
4. **Upload:** Select ready stickers and click **Upload** in the bottom bar. Enter the pack title, author, and default emoji (stickers with an embedded WhatsApp EXIF emoji use it automatically). Selections over 200 stickers are automatically split into numbered packs (`Title (1/2)`, `Title (2/2)`). Each uploaded pack is saved to **History** and opened on the phone via ADB.

## Architecture

```text
src/wa2signal/
  adb.py            ADB device status, SHA-256 favorites matching, incremental pull, safe Android intents
  analyzer.py       RIFF WebP header parser, EXIF pack/emoji extraction, Pillow fallback, workspace scan
  optimizer.py      Static/animated WebP re-encoding and 160x160 static thumbnail generation
  signal_bridge.py  signal-cli linking, QR generation, 200-sticker pack splitting, manifest upload
  state.py          Thread-safe atomic JSON state persistence
  config.py         CLI/env settings and cross-platform binary discovery
  app.py            FastAPI app, single-flight workspace index, background job manager, SSE endpoints
  cli.py            Command-line entry point
  static/           Zero-build dark-mode web interface (HTML, CSS, ES modules)
```

## Signal Limits & Caveats

- **Max sticker size:** 300 KB (`307,200` bytes). Optimization targets 295 KB for safety margin.
- **Dimensions:** `512x512` pixels.
- **Max animated duration:** `3.0` seconds.
- **Max stickers per pack:** `200`.
- **Android WhatsApp storage:** Checks standard (`com.whatsapp`), Business (`com.whatsapp.w4b`), and legacy (`/sdcard/WhatsApp`) directories. WhatsApp keeps its live favorites SQLite database inside `/data/data/com.whatsapp/` (inaccessible without root), so `Favorites & Added` relies on the local `Backups/Stickers/` SHA-256 mirror created by WhatsApp's daily backup.
- **Lottie store packs:** Some animated WhatsApp Store packs in `WhatsApp Backup Excluded Stickers` are ZIP-compressed Lottie files with a `.webp` extension (`PK\x03\x04`); these are flagged as `Lottie/ZIP sticker (unsupported)`.

## Development & Tests

```bash
pip install -e ".[dev]"
ruff format --check src tests
ruff check src tests
pytest -v
```

## License

MIT. See [LICENSE](LICENSE).
