"""Thin wrappers around the local ``ffmpeg`` / ``ffprobe`` binaries.

This module keeps every subprocess interaction in one place so that individual
commands never have to know how ffmpeg is invoked. It handles:

* Detecting whether ffmpeg/ffprobe are installed.
* Probing a media file for duration, resolution and audio presence.
* Running an ffmpeg command while streaming progress back to the caller.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional


class FFmpegError(RuntimeError):
    """Raised when ffmpeg/ffprobe is missing or a subprocess fails."""


@dataclass
class VideoInfo:
    """Structured metadata about an input video."""

    duration: float          # seconds
    width: int
    height: int
    has_audio: bool
    size_bytes: int


def _binary_path(name: str) -> Optional[str]:
    return shutil.which(name)


def ensure_dependencies() -> None:
    """Verify that both ffmpeg and ffprobe are available on the PATH.

    Raises:
        FFmpegError: if either binary is missing, with install guidance.
    """
    missing = [b for b in ("ffmpeg", "ffprobe") if _binary_path(b) is None]
    if missing:
        raise FFmpegError(
            f"Required dependency not found on PATH: {', '.join(missing)}.\n"
            "Install ffmpeg (which bundles ffprobe):\n"
            "  • macOS:         brew install ffmpeg\n"
            "  • Debian/Ubuntu: sudo apt install ffmpeg\n"
            "  • Windows:       winget install Gyan.FFmpeg\n"
            "  • Or download:   https://ffmpeg.org/download.html"
        )


def probe_video(path: Path) -> VideoInfo:
    """Probe ``path`` with ffprobe and return structured :class:`VideoInfo`.

    Raises:
        FFmpegError: if the file cannot be parsed or contains no video stream.
    """
    if not path.exists():
        raise FFmpegError(f"Input file does not exist: {path}")
    if not path.is_file():
        raise FFmpegError(f"Input path is not a file: {path}")

    cmd = [
        "ffprobe",
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, check=True
        )
    except subprocess.CalledProcessError as exc:
        raise FFmpegError(
            f"ffprobe failed to read '{path.name}'. "
            f"Is it a valid video file?\n{exc.stderr.strip()}"
        ) from exc

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise FFmpegError(f"Could not parse ffprobe output for '{path.name}'.") from exc

    streams = data.get("streams", [])
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video_stream is None:
        raise FFmpegError(f"No video stream found in '{path.name}'.")

    has_audio = any(s.get("codec_type") == "audio" for s in streams)

    fmt = data.get("format", {})
    duration = _parse_duration(fmt.get("duration"), video_stream.get("duration"))
    if duration <= 0:
        raise FFmpegError(
            f"Could not determine a valid duration for '{path.name}'."
        )

    width = int(video_stream.get("width") or 0)
    height = int(video_stream.get("height") or 0)
    if width <= 0 or height <= 0:
        raise FFmpegError(f"Could not determine video resolution for '{path.name}'.")

    try:
        size_bytes = int(fmt.get("size") or path.stat().st_size)
    except (TypeError, ValueError):
        size_bytes = path.stat().st_size

    return VideoInfo(
        duration=duration,
        width=width,
        height=height,
        has_audio=has_audio,
        size_bytes=size_bytes,
    )


def _parse_duration(*candidates: Optional[str]) -> float:
    for value in candidates:
        if value:
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
    return 0.0


def run_with_progress(
    cmd: List[str],
    total_duration: float,
    on_progress: Callable[[float], None],
) -> None:
    """Run an ffmpeg ``cmd`` and report progress in seconds via ``on_progress``.

    The command must include ``-progress pipe:1 -nostats`` so ffmpeg emits
    machine-readable progress on stdout. stderr is captured for error reporting.

    Args:
        cmd: The full ffmpeg argument list.
        total_duration: Total media duration, used to clamp progress.
        on_progress: Callback receiving the current processed time (seconds).

    Raises:
        FFmpegError: if ffmpeg exits with a non-zero status.
    """
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )

    assert process.stdout is not None
    for raw_line in process.stdout:
        line = raw_line.strip()
        if line.startswith("out_time_ms=") or line.startswith("out_time_us="):
            value = line.split("=", 1)[1]
            if value.isdigit():
                # ffmpeg reports microseconds for both keys historically.
                seconds = int(value) / 1_000_000
                on_progress(min(seconds, total_duration))
        elif line.startswith("out_time="):
            seconds = _timestamp_to_seconds(line.split("=", 1)[1])
            if seconds is not None:
                on_progress(min(seconds, total_duration))

    _, stderr = process.communicate()
    if process.returncode != 0:
        tail = "\n".join((stderr or "").strip().splitlines()[-8:])
        raise FFmpegError(f"ffmpeg exited with code {process.returncode}.\n{tail}")


def _timestamp_to_seconds(ts: str) -> Optional[float]:
    """Convert an ``HH:MM:SS.micro`` timestamp to seconds."""
    ts = ts.strip()
    if not ts or ts.upper() == "N/A":
        return None
    try:
        hours, minutes, seconds = ts.split(":")
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    except (ValueError, AttributeError):
        return None
