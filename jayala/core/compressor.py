"""Web-optimized two-pass video compression targeting a fixed file size.

The strategy: rather than a static CRF, we compute the exact video bitrate
required to land under a target size, then run a two-pass H.264/AAC encode so
ffmpeg can distribute bits optimally across the timeline.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from jayala.core.ffmpeg import VideoInfo, run_with_progress

# 1 MB is defined here as 8,000,000 bits (1,000,000 bytes), per the spec.
DEFAULT_TARGET_BITS = 8_000_000

# Reserve headroom for container overhead so we reliably stay UNDER the target.
SAFETY_FACTOR = 0.94

# Minimum sane video bitrate (kbps) before we start shrinking audio/resolution.
MIN_VIDEO_KBPS = 90

# Resolution ladder: (max_video_kbps_threshold, target_height).
# Picked so we never assign a bitrate too low for a given resolution, which
# would otherwise produce a blocky, artifact-heavy result.
RESOLUTION_LADDER = [
    (1400, 1080),
    (900, 720),
    (450, 480),
    (0, 360),
]


@dataclass
class CompressionPlan:
    """The computed encoding parameters for a single compression run."""

    video_bitrate_kbps: int
    audio_bitrate_kbps: int
    target_height: Optional[int]   # None means keep original height
    source_height: int
    has_audio: bool
    duration: float

    @property
    def scaled(self) -> bool:
        return self.target_height is not None and self.target_height < self.source_height


def _choose_audio_bitrate(has_audio: bool, duration: float, target_bits: int) -> int:
    """Pick an audio bitrate (kbps) that leaves room for usable video.

    Defaults to 128 kbps, but steps down to 96 then 64 kbps if audio would
    otherwise consume too much of the budget (short clips / tiny targets).
    """
    if not has_audio:
        return 0

    for candidate in (128, 96, 64):
        audio_bits = candidate * 1000 * duration
        remaining_video_kbps = ((target_bits - audio_bits) / duration) / 1000
        if remaining_video_kbps >= MIN_VIDEO_KBPS:
            return candidate
    return 64  # floor; the encoder will still try its best


def _choose_target_height(video_bitrate_kbps: int, source_height: int) -> Optional[int]:
    """Select an output height from the ladder, never upscaling."""
    for threshold, height in RESOLUTION_LADDER:
        if video_bitrate_kbps >= threshold:
            chosen = height
            break
    else:  # pragma: no cover - ladder always ends with a 0 threshold
        chosen = RESOLUTION_LADDER[-1][1]

    # Never upscale: if the source is already smaller, keep it.
    if chosen >= source_height:
        return None
    return chosen


def build_plan(
    info: VideoInfo,
    target_bits: int = DEFAULT_TARGET_BITS,
    safety_factor: float = SAFETY_FACTOR,
) -> CompressionPlan:
    """Compute a :class:`CompressionPlan` from probed video metadata.

    Implements the required formula:
        target_video_bitrate = (target_bits - audio_bits_total) / duration
    with a safety factor and sensible audio/resolution defaults.
    """
    budget_bits = target_bits * safety_factor
    audio_kbps = _choose_audio_bitrate(info.has_audio, info.duration, budget_bits)
    audio_bits_total = audio_kbps * 1000 * info.duration

    video_bps = (budget_bits - audio_bits_total) / info.duration
    video_kbps = max(int(video_bps / 1000), MIN_VIDEO_KBPS)

    target_height = _choose_target_height(video_kbps, info.height)

    return CompressionPlan(
        video_bitrate_kbps=video_kbps,
        audio_bitrate_kbps=audio_kbps,
        target_height=target_height,
        source_height=info.height,
        has_audio=info.has_audio,
        duration=info.duration,
    )


def strip_audio(plan: CompressionPlan) -> CompressionPlan:
    """Return a new plan with audio removed and its budget given to video."""
    if not plan.has_audio or plan.audio_bitrate_kbps == 0:
        plan.has_audio = False
        return plan

    # Reclaim the audio bitrate for video.
    reclaimed_kbps = plan.audio_bitrate_kbps
    plan.video_bitrate_kbps += reclaimed_kbps
    plan.audio_bitrate_kbps = 0
    plan.has_audio = False
    return plan


def _scale_filter(target_height: Optional[int]) -> List[str]:
    if target_height is None:
        return []
    # -2 keeps aspect ratio while guaranteeing an even width (required by H.264).
    return ["-vf", f"scale=-2:{target_height}"]


def _null_target() -> str:
    return "NUL" if os.name == "nt" else "/dev/null"


def _pass_common(input_path: Path, plan: CompressionPlan, passlog: str) -> List[str]:
    return [
        "ffmpeg",
        "-y",
        "-i", str(input_path),
        "-c:v", "libx264",
        "-b:v", f"{plan.video_bitrate_kbps}k",
        "-preset", "slow",           # better quality-per-bit for a fixed size
        "-pix_fmt", "yuv420p",       # maximum web/browser compatibility
        "-movflags", "+faststart",   # enables progressive web playback
        *_scale_filter(plan.target_height),
        "-passlogfile", passlog,
    ]


def compress(
    input_path: Path,
    output_path: Path,
    plan: CompressionPlan,
    on_pass1_progress: Callable[[float], None],
    on_pass2_progress: Callable[[float], None],
) -> None:
    """Run the full two-pass H.264/AAC encode.

    Args:
        input_path: Source video.
        output_path: Destination ``.mp4`` file.
        plan: Encoding parameters from :func:`build_plan`.
        on_pass1_progress: Progress callback (seconds) for the analysis pass.
        on_pass2_progress: Progress callback (seconds) for the encode pass.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="jayala-") as tmp:
        passlog = os.path.join(tmp, "ffmpeg2pass")
        progress_flags = ["-progress", "pipe:1", "-nostats"]

        # Pass 1: analysis only — no audio, discard the output.
        pass1 = [
            *_pass_common(input_path, plan, passlog),
            "-pass", "1",
            "-an",
            *progress_flags,
            "-f", "mp4",
            _null_target(),
        ]
        run_with_progress(pass1, plan.duration, on_pass1_progress)

        # Pass 2: final encode with audio, written to the real output.
        audio_args = (
            ["-c:a", "aac", "-b:a", f"{plan.audio_bitrate_kbps}k"]
            if plan.has_audio
            else ["-an"]
        )
        pass2 = [
            *_pass_common(input_path, plan, passlog),
            "-pass", "2",
            *audio_args,
            *progress_flags,
            "-f", "mp4",
            str(output_path),
        ]
        run_with_progress(pass2, plan.duration, on_pass2_progress)
