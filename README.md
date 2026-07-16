# jayala

A **modular, extensible** local CLI toolkit. The first tool is a web-optimized
video compressor that squeezes any video down to a target size (1 MB by default)
while keeping the best possible quality, using two-pass H.264 encoding.

```
jayala compress input.mov            # -> input-compressed.mp4 (≤ 1 MB)
jayala compress clip.mp4 -t 2 -o out.mp4
```

---

## 1. Directory layout

The design keeps the **entry point** separate from **tool logic** so new
subcommands can be dropped in without touching existing code.

```
jayala/
├── pyproject.toml            # packaging + the global `jayala` console script
├── README.md
└── jayala/                   # the Python package
    ├── __init__.py
    ├── cli.py                # thin root entry point — just wires subcommands
    ├── commands/             # one module per subcommand (CLI/UX only)
    │   ├── __init__.py       # COMMAND_MODULES registry (extensibility seam)
    │   └── compress.py       # `jayala compress`
    └── core/                 # reusable, UI-agnostic logic
        ├── __init__.py
        ├── ffmpeg.py         # ffmpeg/ffprobe detection, probing, progress
        ├── compressor.py     # bitrate math + two-pass encode engine
        └── formatting.py     # human-readable size / % helpers
```

### Adding a new subcommand later (e.g. `jayala format-image`)

1. Create `jayala/commands/format_image.py` exposing:
   ```python
   def register(app):            # extensibility seam
       app.command("format-image")(format_image)

   def format_image(...):        # your Typer command
       ...
   ```
2. Add it to `COMMAND_MODULES` in `jayala/commands/__init__.py`.

That's it — `cli.py` auto-registers everything in that list.

---

## 2. Setup

### Prerequisites

- **Python 3.9+**
- **ffmpeg** (bundles `ffprobe`). The CLI checks for it and prints install
  instructions if it's missing.

  | Platform | Command |
  |----------|---------|
  | macOS | `brew install ffmpeg` |
  | Debian/Ubuntu | `sudo apt install ffmpeg` |
  | Windows | `winget install Gyan.FFmpeg` |

### Install the CLI

#### Option A: Global Installation (Persistent always, recommended for general use)
If you want the command to be executable globally from any directory without needing to activate a virtual environment, you can install it into your global Python environment.

**For Pyenv users (active on macOS):**
Since Pyenv is active on your system, install the package in editable mode and rehash the Pyenv shims so the executable is registered:
```bash
# Navigate to project root
cd jayala

# Install in editable mode
pip install -e .

# Rehash Pyenv shims to register the new command
pyenv rehash

# Verify it works from any directory
jayala --version
```
This is fully persistent across terminal restarts and system reboots because your `.zshrc` automatically configures the Pyenv shim directories in your `PATH`.

**For standard Python users:**
We recommend using [`pipx`](https://pipx.pypa.io/) to install the tool in an isolated global environment:
```bash
# Install pipx via Homebrew
brew install pipx
pipx ensurepath

# Install in editable mode
pipx install -e .
```

#### Option B: Local Development (Virtual Environment)
If you prefer developing within an isolated virtual environment:
```bash
# Navigate to project root
cd jayala

# Create and activate the virtual environment
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

# Editable install
pip install -e .

# Verify
jayala --version
```
*Note: With this setup, the `jayala` command is only available when the virtual environment is active (i.e. after running `source .venv/bin/activate` in your terminal).*

---

## 3. Usage

```bash
# Compress to ≤ 1 MB (default), writing <name>-compressed.mp4
jayala compress path/to/video.mov

# Custom target size and explicit output
jayala compress input.mp4 --target-mb 2 --output out.mp4

# Explicitly request a target resolution preset (skip interactive picker)
jayala compress input.mp4 --resolution 720p

# Keep the original resolution (never downscale)
jayala compress input.mp4 --keep-resolution

# Strip audio from the output (skip interactive prompt)
jayala compress input.mp4 --no-audio

# Overwrite an existing output
jayala compress input.mp4 -o out.mp4 --force
```

> **Interactive resolution picker:** If `--resolution` is set to `auto` (default) and the computed bitrate budget is too low to maintain the source resolution without major compression artifacts, the CLI will display a menu showing recommended presets (e.g. `720p`, `480p`, `360p`) and `original`, allowing you to choose. Use `--keep-resolution` or pass a specific `--resolution` to skip this.

> **Interactive audio selector:** If the source video contains audio, the CLI will ask whether to keep it (default) or remove it. Removing the audio track strips the audio and reallocates the audio bitrate budget entirely to the video track for maximum video quality. Use `--no-audio` to automatically strip audio without prompting.

### Options

| Option | Description |
|--------|-------------|
| `-o, --output PATH` | Output file (always `.mp4`). Default `<input>-compressed.mp4`. |
| `-t, --target-mb FLOAT` | Target max size in MB. Default `1.0`. |
| `-r, --resolution TEXT` | Target output resolution (`auto`, `1080p`, `720p`, `480p`, `360p`). Default `auto`. |
| `--keep-resolution` | Never downscale, regardless of bitrate. |
| `--no-audio` | Strip all audio from the output. |
| `-f, --force` | Overwrite the output if it exists. |

---

## How the compression works

1. **Probe** the input with `ffprobe` → duration, resolution, audio presence.
2. **Compute the video bitrate** from the target size (spec formula):

   ```
   video_bitrate = (target_bits - (audio_bitrate × duration)) / duration
   ```

   - 1 MB is treated as `8,000,000` bits.
   - A safety factor reserves headroom for container overhead so results land
     **under** the target.
   - Audio defaults to 128 kbps AAC, stepping down to 96/64 kbps on tiny
     budgets; skipped entirely if the source has no audio.
3. **Pick a resolution** from a ladder (1080/720/480/360p) based on the computed
   bitrate, so a small target automatically downscales instead of turning blocky.
   The source is never upscaled.
4. **Two-pass H.264 / AAC** encode (`yuv420p`, `+faststart`) for maximum web
   compatibility and optimal bit distribution.
5. **Report** the before/after size and reduction percentage.
