"""Thin wrappers around local ``ffmpeg`` / ``ffprobe`` binaries.

Centralizes subprocess execution, capability detection, rich metadata probing,
progress streaming, and optional VMAF quality scoring.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable, FrozenSet, List, Optional


class FFmpegError(RuntimeError):
    """Raised when ffmpeg/ffprobe is missing or a subprocess fails."""


@dataclass(frozen=True)
class Capabilities:
    """Detected encoders and filters compiled into the local FFmpeg binary."""

    encoders: FrozenSet[str] = field(default_factory=frozenset)
    filters: FrozenSet[str] = field(default_factory=frozenset)
    platform: str = sys.platform

    def has_encoder(self, name: str) -> bool:
        return name in self.encoders

    def has_filter(self, name: str) -> bool:
        return name in self.filters

    @property
    def is_macos(self) -> bool:
        return self.platform == "darwin"

    @property
    def has_vmaf(self) -> bool:
        return self.has_filter("libvmaf")

    @property
    def has_hdr_tonemap(self) -> bool:
        return self.has_filter("zscale") and self.has_filter("tonemap")


@dataclass
class VideoInfo:
    """Structured metadata about an input video."""

    duration: float          # seconds
    width: int               # raw coded width
    height: int              # raw coded height
    has_audio: bool
    size_bytes: int
    fps: float = 30.0
    video_codec: str = "unknown"
    audio_codec: Optional[str] = None
    audio_channels: Optional[int] = None
    bitrate_kbps: Optional[int] = None
    pix_fmt: str = ""
    color_transfer: Optional[str] = None
    color_primaries: Optional[str] = None
    color_space: Optional[str] = None
    rotation: int = 0        # degrees (normalized to 0/90/180/270)

    @property
    def display_width(self) -> int:
        return self.height if self.rotation in (90, 270) else self.width

    @property
    def display_height(self) -> int:
        return self.width if self.rotation in (90, 270) else self.height

    @property
    def is_portrait(self) -> bool:
        return self.display_height > self.display_width

    @property
    def short_edge(self) -> int:
        return min(self.display_width, self.display_height)

    @property
    def long_edge(self) -> int:
        return max(self.display_width, self.display_height)

    @property
    def is_10bit(self) -> bool:
        return any(tok in self.pix_fmt.lower() for tok in ("10", "12", "16"))

    @property
    def is_hdr(self) -> bool:
        transfer = (self.color_transfer or "").lower()
        return transfer in ("smpte2084", "arib-std-b67") or (
            self.is_10bit and (self.color_primaries or "").lower() == "bt2020"
        )


def _binary_path(name: str) -> Optional[str]:
    return shutil.which(name)


def ensure_dependencies() -> None:
    """Verify that both ffmpeg and ffprobe are available on PATH."""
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


@lru_cache(maxsize=1)
def detect_capabilities() -> Capabilities:
    """Inspect local FFmpeg encoders and filters once per process."""
    encoders: set[str] = set()
    filters: set[str] = set()

    if _binary_path("ffmpeg") is None:
        return Capabilities()

    try:
        enc_out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            check=False,
        )
        for line in enc_out.stdout.splitlines():
            match = re.match(r"^\s*[A-Z\.]{6}\s+([^\s]+)\s+", line)
            if match:
                encoders.add(match.group(1))
    except OSError:
        pass

    try:
        flt_out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            check=False,
        )
        for line in flt_out.stdout.splitlines():
            match = re.match(r"^\s*[A-Z\.]{2,3}\s+([^\s]+)\s+", line)
            if match:
                filters.add(match.group(1))
    except OSError:
        pass

    return Capabilities(
        encoders=frozenset(encoders),
        filters=frozenset(filters),
        platform=sys.platform,
    )


def probe_video(path: Path) -> VideoInfo:
    """Probe ``path`` with ffprobe and return structured :class:`VideoInfo`."""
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
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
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
    # Skip attached cover-art streams (e.g. MP4 thumbnails marked as video).
    video_stream = next(
        (
            s
            for s in streams
            if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    if video_stream is None:
        raise FFmpegError(f"No video stream found in '{path.name}'.")

    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    has_audio = audio_stream is not None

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

    fps = _parse_fps(video_stream.get("avg_frame_rate"), video_stream.get("r_frame_rate"))
    bitrate_kbps = _parse_bitrate_kbps(fmt.get("bit_rate"), size_bytes, duration)
    rotation = _parse_rotation(video_stream)

    audio_channels = None
    audio_codec = None
    if audio_stream is not None:
        audio_codec = audio_stream.get("codec_name")
        raw_channels = audio_stream.get("channels")
        if raw_channels is not None:
            try:
                audio_channels = int(raw_channels)
            except (TypeError, ValueError):
                audio_channels = None

    return VideoInfo(
        duration=duration,
        width=width,
        height=height,
        has_audio=has_audio,
        size_bytes=size_bytes,
        fps=fps,
        video_codec=str(video_stream.get("codec_name") or "unknown"),
        audio_codec=audio_codec,
        audio_channels=audio_channels,
        bitrate_kbps=bitrate_kbps,
        pix_fmt=str(video_stream.get("pix_fmt") or ""),
        color_transfer=video_stream.get("color_transfer"),
        color_primaries=video_stream.get("color_primaries"),
        color_space=video_stream.get("color_space"),
        rotation=rotation,
    )


def _parse_duration(*candidates: Optional[str]) -> float:
    for value in candidates:
        if value:
            try:
                parsed = float(value)
                if parsed > 0:
                    return parsed
            except (TypeError, ValueError):
                continue
    return 0.0


def _parse_fps(*candidates: Optional[str]) -> float:
    for raw in candidates:
        if not raw or raw in ("0/0", "N/A"):
            continue
        try:
            if "/" in raw:
                num_s, den_s = raw.split("/", 1)
                num, den = float(num_s), float(den_s)
                if den > 0 and num > 0:
                    fps = num / den
                    if 1.0 <= fps <= 240.0:
                        return round(fps, 3)
            else:
                fps = float(raw)
                if 1.0 <= fps <= 240.0:
                    return round(fps, 3)
        except (TypeError, ValueError, ZeroDivisionError):
            continue
    return 30.0


def _parse_bitrate_kbps(
    raw_bit_rate: Optional[str], size_bytes: int, duration: float
) -> Optional[int]:
    if raw_bit_rate:
        try:
            return max(1, int(float(raw_bit_rate) / 1000))
        except (TypeError, ValueError):
            pass
    if duration > 0 and size_bytes > 0:
        return max(1, int((size_bytes * 8) / duration / 1000))
    return None


def _parse_rotation(video_stream: dict) -> int:
    tags = video_stream.get("tags") or {}
    if "rotate" in tags:
        try:
            angle = abs(int(round(float(tags["rotate"])))) % 360
            return _snap_right_angle(angle)
        except (TypeError, ValueError):
            pass

    for side in video_stream.get("side_data_list") or []:
        if "rotation" in side:
            try:
                angle = abs(int(round(float(side["rotation"])))) % 360
                return _snap_right_angle(angle)
            except (TypeError, ValueError):
                pass
    return 0


def _snap_right_angle(angle: int) -> int:
    if angle in (90, 270):
        return angle
    if 45 <= angle < 135:
        return 90
    if 135 <= angle < 225:
        return 180
    if 225 <= angle < 315:
        return 270
    return 0


def run_with_progress(
    cmd: List[str],
    total_duration: float,
    on_progress: Optional[Callable[[float], None]] = None,
) -> str:
    """Run an ffmpeg ``cmd`` streaming progress via ``-progress pipe:1``.

    Returns stderr output on success (useful for filters like ``libvmaf``).
    Raises :class:`FFmpegError` on non-zero exit.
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
        if on_progress is None or total_duration <= 0:
            continue
        line = raw_line.strip()
        if line.startswith("out_time_ms=") or line.startswith("out_time_us="):
            value = line.split("=", 1)[1]
            if value.isdigit():
                seconds = int(value) / 1_000_000
                on_progress(min(seconds, total_duration))
        elif line.startswith("out_time="):
            seconds = _timestamp_to_seconds(line.split("=", 1)[1])
            if seconds is not None:
                on_progress(min(seconds, total_duration))

    _, stderr = process.communicate()
    if process.returncode != 0:
        tail = "\n".join((stderr or "").strip().splitlines()[-10:])
        raise FFmpegError(f"ffmpeg exited with code {process.returncode}.\n{tail}")
    return stderr or ""


def compute_vmaf(
    reference_path: Path,
    distorted_path: Path,
    duration: float,
    on_progress: Optional[Callable[[float], None]] = None,
) -> Optional[float]:
    """Compute a VMAF score (0–100) comparing ``distorted_path`` to ``reference_path``.

    Scales the distorted video to match the reference dimensions if needed so
    downscaled outputs can still be objectively scored. Returns ``None`` if
    ``libvmaf`` is unavailable or scoring fails.
    """
    caps = detect_capabilities()
    if not caps.has_vmaf:
        return None

    ref = probe_video(reference_path)
    # Match distorted video to reference resolution for valid VMAF comparison.
    filter_complex = (
        f"[0:v]setpts=PTS-STARTPTS,scale={ref.display_width}:{ref.display_height}:flags=bicubic[dist];"
        f"[1:v]setpts=PTS-STARTPTS[ref];"
        f"[dist][ref]libvmaf=n_threads=4"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-i", str(distorted_path),
        "-i", str(reference_path),
        "-filter_complex", filter_complex,
        "-an",
        "-progress", "pipe:1",
        "-nostats",
        "-f", "null",
        "-",
    ]
    try:
        stderr = run_with_progress(cmd, duration, on_progress)
    except FFmpegError:
        return None

    match = re.search(r"VMAF score:\s*([0-9]+(?:\.[0-9]+)?)", stderr)
    if match:
        return round(float(match.group(1)), 2)
    return None


def _timestamp_to_seconds(ts: str) -> Optional[float]:
    ts = ts.strip()
    if not ts or ts.upper() == "N/A":
        return None
    try:
        hours, minutes, seconds = ts.split(":")
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    except (ValueError, AttributeError):
        return None
