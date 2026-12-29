# BitTrim

**Shrink any video to the exact size you need** — with a friendly guided CLI for everyday users and a fast scriptable command for power users.

```bash
bittrim                          # Launch the interactive wizard (drag & drop!)
bittrim compress input.mov -t 2  # Quick CLI: strictly <= 2 MB MP4
```

---

## What BitTrim does

- **Guaranteed under-target sizes:** Dynamic container overhead math + post-encode byte verification with an automatic tighten-and-retry loop ensure target-size outputs land strictly at or below the MB limit (decimal MB: `1 MB = 1,000,000 bytes`).
- **Quick size targets:** `1 MB`, `2 MB`, `3 MB`, `4 MB`, `5 MB`, or any custom size.
- **Built-in use-case presets:**
  - **Target File Size (Web):** strict MB cap for web embeds & strict uploaders
  - **Email Attachment (`≤ 20 MB`):** Gmail & Outlook safe
  - **Hero / Background Web Loop:** silent autoplay loop (`≤ 2–5 MB`, 30 fps cap)
  - **Social Media / Mobile (CRF):** quality-targeted 1080p vertical-aware MP4
  - **Animated GIF:** two-step palette GIF (great for PRs, READMEs & Slack)
- **Higher quality per byte:**
  - Orientation-aware (short-edge) **Lanczos** downscaling so vertical phone clips aren't over-shrunk
  - Smart FPS capping (`60 → 30 / 24 fps` when budgets are tight)
  - Adaptive audio ladder with automatic **mono downmix** at `≤ 64 kbps` and Apple `aac_at` on macOS
  - Multi-codec engine: **H.264**, **H.265/HEVC** (10-bit/HDR aware, `hvc1`), **VP9 + Opus (WebM)**, **AV1 (`libsvtav1`)**, and optional macOS **VideoToolbox** fast previews
  - Optional light denoise (`hqdn3d`), H.264 content tuning (`film`, `animation`, `screen`), and **VMAF** quality score checking

> BitTrim detects which encoders and filters are installed in your local FFmpeg build at runtime and gracefully hides or falls back when an optional codec isn't available.

---

## Prerequisites

- **Python 3.9+**
- **ffmpeg** (includes `ffprobe`):

  | Platform | Install Command |
  |----------|-----------------|
  | macOS | `brew install ffmpeg` |
  | Debian/Ubuntu | `sudo apt install ffmpeg` |
  | Windows | `winget install Gyan.FFmpeg` |

---

## Installation (Fresh Machine)

### Global install (recommended with Pyenv)

```bash
cd bittrim
pip install -e .
pyenv rehash
bittrim --version
```

### Global isolated install (with `pipx`)

```bash
brew install pipx
pipx ensurepath
cd bittrim
pipx install -e .
bittrim --version
```

### Local virtual environment

```bash
cd bittrim
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
bittrim --version
```

---

## Upgrading from `jayala` on Another Machine

Because the package was cleanly renamed from `jayala` to `bittrim`, run these steps once on any machine that had the old version installed:

```bash
cd /path/to/repo
git remote set-url origin https://github.com/joshayala/bittrim.git
git pull

# 1. Remove the old `jayala` command/package
pip uninstall -y jayala          # or: pipx uninstall jayala

# 2. Install `bittrim` (and its new `questionary` dependency)
pip install -e .                 # or: pipx install -e .

# 3. Refresh shims (Pyenv users)
pyenv rehash

# 4. Confirm the new command works
bittrim --version
```

If you used a local `.venv`, activate it first (`source .venv/bin/activate`), then run steps 1–2 and 4.

---

## Usage

### Friendly interactive mode (recommended)

Open Terminal and simply type:

```bash
bittrim
```

BitTrim walks you through each step with arrow-key menus:
1. Drag and drop your video file directly from Finder/Explorer
2. Review file details (size, duration, resolution, FPS, codec, HDR badge)
3. Pick `1–5 MB`, custom MB, Email, Hero Loop, Social Media, or Animated GIF
4. Choose format/codec, audio (Keep / Mono / Remove), and optional quality tweaks
5. Watch live progress and get a verified before/after summary card

### Scriptable CLI mode (`bittrim compress`)

```bash
# Default: strictly under 1 MB H.264 MP4
bittrim compress input.mov

# Under 3 MB using H.265 for sharper quality
bittrim compress clip.mp4 -t 3 -c h265

# Silent 2 MB Hero Web Loop in modern VP9 WebM
bittrim compress banner.mov -p hero-loop -t 2 -c vp9

# Best tiny-file quality (AV1) with light denoise + VMAF check
bittrim compress demo.mov -t 1 -c av1 --denoise --vmaf

# Quality-targeted Social / Mobile MP4
bittrim compress reel.mov -p social

# Animated GIF capped at 12 fps
bittrim compress snippet.mov -p gif --fps 12

# Non-interactive script usage (auto-accept defaults, overwrite output)
bittrim compress input.mp4 -t 5 -o out.mp4 -f -y
```

### Options for `bittrim compress`

| Option | Description |
|--------|-------------|
| `-t, --target-mb FLOAT` | Target max size in decimal MB (`1`, `2`, `3`, `4`, `5`, or custom). |
| `-p, --preset TEXT` | `target`, `email`, `hero-loop`, `social`, or `gif`. |
| `-c, --codec TEXT` | `h264`, `h265`, `vp9`, `av1`, `h264_hw`, or `h265_hw`. |
| `-r, --resolution TEXT` | Short-edge cap: `auto`, `1080p`, `720p`, `480p`, `360p`, or `original`. |
| `--keep-resolution` | Never downscale; keep source resolution. |
| `--fps TEXT` | `auto`, `original`, or target FPS (e.g. `30`, `24`, `15`, `12`). |
| `--audio TEXT` | `auto`, `keep`, `mono`, or `none`. |
| `--no-audio` | Strip audio (shortcut for `--audio none`). |
| `--quality TEXT` | `fast`, `balanced` (default), or `max`. |
| `--tune TEXT` | H.264 tune: `none`, `film`, `animation`, or `screen`. |
| `--denoise` | Apply light `hqdn3d` denoise for grainy footage. |
| `--vmaf` | Compute VMAF quality score (0–100) after encoding. |
| `--max-attempts INT` | Max retries when auto-tightening to stay under target (default `4`). |
| `-o, --output PATH` | Explicit output path. |
| `-f, --force` | Overwrite output if it exists. |
| `-y, --yes` | Skip prompts (useful for scripts). |

---

## Development & Tests

```bash
pip install -e ".[dev]"
pytest
```
