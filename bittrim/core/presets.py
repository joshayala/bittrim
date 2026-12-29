"""Size targets, codec definitions, and approved use-case presets for BitTrim."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from bittrim.core.ffmpeg import Capabilities

# Standard quick-pick size limits (decimal MB: 1 MB = 1,000,000 bytes).
SIZE_TARGETS_MB: Tuple[float, ...] = (1.0, 2.0, 3.0, 4.0, 5.0)

# Standard short-edge resolution options.
RESOLUTION_PRESETS: Dict[str, int] = {
    "1080p": 1080,
    "720p": 720,
    "480p": 480,
    "360p": 360,
}

# Quality speed/efficiency profiles.
QUALITY_PROFILES = ("fast", "balanced", "max")

# Content tune options.
TUNE_OPTIONS = ("none", "film", "animation", "screen")


@dataclass(frozen=True)
class CodecSpec:
    """Metadata and encoder mapping for a supported output codec."""

    key: str
    label: str
    description: str
    video_encoder: str
    container: str          # "mp4" or "webm"
    extension: str          # ".mp4" or ".webm"
    audio_encoder: str      # preferred audio encoder key
    efficiency: float       # relative quality-per-bit multiplier vs libx264
    supports_10bit: bool = False
    is_hardware: bool = False
    two_pass: bool = True
    requires_macos: bool = False


CODEC_SPECS: Dict[str, CodecSpec] = {
    "h264": CodecSpec(
        key="h264",
        label="H.264 (MP4)",
        description="Maximum compatibility — plays everywhere (web, mobile, Slack)",
        video_encoder="libx264",
        container="mp4",
        extension=".mp4",
        audio_encoder="aac",
        efficiency=1.0,
        supports_10bit=False,
        is_hardware=False,
        two_pass=True,
    ),
    "h265": CodecSpec(
        key="h265",
        label="H.265 / HEVC (MP4)",
        description="~30–40% sharper at the same size (Safari, Apple, modern browsers)",
        video_encoder="libx265",
        container="mp4",
        extension=".mp4",
        audio_encoder="aac",
        efficiency=1.35,
        supports_10bit=True,
        is_hardware=False,
        two_pass=True,
    ),
    "vp9": CodecSpec(
        key="vp9",
        label="VP9 + Opus (WebM)",
        description="~30–45% sharper for modern web (Chrome, Firefox, Edge, Safari)",
        video_encoder="libvpx-vp9",
        container="webm",
        extension=".webm",
        audio_encoder="libopus",
        efficiency=1.45,
        supports_10bit=False,
        is_hardware=False,
        two_pass=True,
    ),
    "av1": CodecSpec(
        key="av1",
        label="AV1 (MP4)",
        description="~40–50% sharper — best tiny-file quality (slower encode)",
        video_encoder="libsvtav1",
        container="mp4",
        extension=".mp4",
        audio_encoder="aac",
        efficiency=1.60,
        supports_10bit=True,
        is_hardware=False,
        two_pass=True,
    ),
    "h264_hw": CodecSpec(
        key="h264_hw",
        label="H.264 Fast Preview (Apple VideoToolbox)",
        description="Very fast hardware encode on macOS (slightly lower efficiency)",
        video_encoder="h264_videotoolbox",
        container="mp4",
        extension=".mp4",
        audio_encoder="aac",
        efficiency=0.82,
        supports_10bit=False,
        is_hardware=True,
        two_pass=False,
        requires_macos=True,
    ),
    "h265_hw": CodecSpec(
        key="h265_hw",
        label="H.265 Fast Preview (Apple VideoToolbox)",
        description="Fast hardware HEVC encode on macOS (slightly lower efficiency)",
        video_encoder="hevc_videotoolbox",
        container="mp4",
        extension=".mp4",
        audio_encoder="aac",
        efficiency=1.10,
        supports_10bit=False,
        is_hardware=True,
        two_pass=False,
        requires_macos=True,
    ),
}


def available_codecs(caps: Capabilities) -> List[CodecSpec]:
    """Return codecs whose video encoder is available in the local FFmpeg build."""
    result: List[CodecSpec] = []
    for spec in CODEC_SPECS.values():
        if spec.requires_macos and not caps.is_macos:
            continue
        if not caps.has_encoder(spec.video_encoder):
            continue
        if spec.container == "webm" and not caps.has_encoder("libopus"):
            continue
        result.append(spec)
    return result


def resolve_audio_encoder(spec: CodecSpec, caps: Capabilities) -> str:
    """Pick the best available audio encoder for the target container."""
    if spec.container == "webm":
        return "libopus"
    # On macOS, Apple's AudioToolbox AAC encoder generally sounds cleaner at low bitrates.
    if caps.is_macos and caps.has_encoder("aac_at"):
        return "aac_at"
    return "aac"


@dataclass(frozen=True)
class PresetSpec:
    """Approved use-case presets beyond simple target-MB sizing."""

    key: str
    label: str
    description: str
    mode: str                          # "target", "crf", or "gif"
    default_target_mb: Optional[float] = 1.0
    default_codec: str = "h264"
    default_audio_mode: str = "auto"   # "auto", "keep", "mono", "none"
    default_max_fps: Optional[int] = None
    default_max_short_edge: Optional[int] = None
    default_crf: Optional[int] = None
    suffix_label: Optional[str] = None


PRESETS: Dict[str, PresetSpec] = {
    "target": PresetSpec(
        key="target",
        label="Target File Size (Web)",
        description="Compress to strictly under a chosen MB limit (1–5 MB or custom)",
        mode="target",
        default_target_mb=1.0,
        default_codec="h264",
        default_audio_mode="auto",
        suffix_label=None,
    ),
    "email": PresetSpec(
        key="email",
        label="Email Attachment (≤ 20 MB)",
        description="Safe for Gmail & Outlook attachments with strong visual quality",
        mode="target",
        default_target_mb=20.0,
        default_codec="h264",
        default_audio_mode="auto",
        default_max_fps=30,
        suffix_label="email",
    ),
    "hero-loop": PresetSpec(
        key="hero-loop",
        label="Hero / Background Web Loop",
        description="Silent autoplay loop (≤ 2–5 MB, caps 30 fps, progressive web playback)",
        mode="target",
        default_target_mb=3.0,
        default_codec="h264",
        default_audio_mode="none",
        default_max_fps=30,
        suffix_label="loop",
    ),
    "social": PresetSpec(
        key="social",
        label="Social Media / Mobile (CRF)",
        description="Quality-targeted 1080p vertical-aware MP4 for Reels, TikTok, Shorts",
        mode="crf",
        default_target_mb=None,
        default_codec="h264",
        default_audio_mode="keep",
        default_max_fps=60,
        default_max_short_edge=1080,
        default_crf=23,
        suffix_label="social",
    ),
    "gif": PresetSpec(
        key="gif",
        label="Animated GIF",
        description="High-quality palette GIF for PRs, READMEs, and Slack (best ≤ 15s)",
        mode="gif",
        default_target_mb=None,
        default_codec="h264",
        default_audio_mode="none",
        default_max_fps=12,
        default_max_short_edge=480,
        suffix_label=None,
    ),
}
