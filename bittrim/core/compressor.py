"""Multi-codec, target-verified video compression engine for BitTrim.

Key guarantees and quality upgrades:
* Strict decimal MB math (1 MB = 1,000,000 bytes / 8,000,000 bits).
* Dynamic container overhead model (fixed moov/header cushion + per-second
  interleaving + percentage safety margin) instead of a single static factor.
* Adaptive audio bitrate ladder with automatic mono downmix at <= 64 kbps and
  no budget-breaking hard video floors.
* Orientation-aware (short-edge) Lanczos scaling + smart FPS capping.
* Multi-codec support: H.264 (libx264), H.265/HEVC (libx265), VP9+Opus
  (libvpx-vp9), AV1 (libsvtav1), Apple VideoToolbox hardware preview, CRF mode,
  and two-step palette Animated GIF.
* Post-encode byte verification with automatic tighten-and-retry loop so target
  outputs reliably land strictly at or below the requested size.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, List, Optional

from bittrim.core.ffmpeg import (
    Capabilities,
    FFmpegError,
    VideoInfo,
    compute_vmaf,
    detect_capabilities,
    run_with_progress,
)
from bittrim.core.formatting import BYTES_PER_MB
from bittrim.core.presets import CODEC_SPECS, CodecSpec, resolve_audio_encoder

BITS_PER_MB = 8_000_000
DEFAULT_TARGET_MB = 1.0
DEFAULT_SAFETY_FACTOR = 0.95
HW_SAFETY_FACTOR = 0.88
DEFAULT_MAX_ATTEMPTS = 4

# Effective bitrate (adjusted by codec efficiency) -> short-edge resolution cap.
RESOLUTION_LADDER = [
    (1400, 1080),
    (850, 720),
    (400, 480),
    (0, 360),
]

# Audio bitrate candidate ladders (kbps).
AAC_LADDER = (128, 96, 64, 48, 32)
AAC_MONO_LADDER = (64, 48, 32)
OPUS_LADDER = (96, 64, 48, 32, 24)
OPUS_MONO_LADDER = (48, 32, 24)

# Retry tightening multipliers applied on top of exact (target / actual) ratio.
RETRY_CUSHIONS = (0.93, 0.86, 0.78, 0.70)

# Thresholds for friendly low-quality warnings.
LOW_BITRATE_WARN_KBPS = 50
LOW_BPPF_WARN = 0.032

# Hard absolute floor for ffmpeg bitrate arguments (kbps).
ABSOLUTE_MIN_VIDEO_KBPS = 8


@dataclass
class CompressionPlan:
    """Computed encoding parameters for a single compression run."""

    mode: str                                 # "target", "crf", or "gif"
    codec_key: str
    video_encoder: str
    container: str
    extension: str
    audio_encoder: str
    video_bitrate_kbps: int
    audio_bitrate_kbps: int
    audio_channels: int                       # 0 = none, 1 = mono, 2 = stereo
    target_short_edge: Optional[int]          # None = keep original dimensions
    source_short_edge: int
    is_portrait: bool
    source_width: int
    source_height: int
    target_fps: Optional[int]                 # None = keep original frame rate
    source_fps: float
    has_audio: bool
    duration: float
    target_bytes: Optional[int] = None
    crf: Optional[int] = None
    quality_profile: str = "balanced"         # "fast", "balanced", "max"
    tune: str = "none"                        # "none", "film", "animation", "screen"
    denoise: bool = False
    preserve_10bit: bool = False
    tonemap_hdr: bool = False
    safety_factor: float = DEFAULT_SAFETY_FACTOR
    overhead_bytes: int = 0
    is_hardware: bool = False
    two_pass: bool = True
    warnings: List[str] = field(default_factory=list)

    @property
    def scaled(self) -> bool:
        return (
            self.target_short_edge is not None
            and self.target_short_edge < self.source_short_edge
        )

    @property
    def fps_capped(self) -> bool:
        return self.target_fps is not None and self.target_fps < self.source_fps - 0.5

    @property
    def estimated_output_dimensions(self) -> tuple[int, int]:
        if not self.scaled or self.target_short_edge is None:
            return (self.source_width, self.source_height)
        ratio = self.target_short_edge / self.source_short_edge
        out_w = max(2, int(round((self.source_width * ratio) / 2)) * 2)
        out_h = max(2, int(round((self.source_height * ratio) / 2)) * 2)
        return (out_w, out_h)

    @property
    def bppf(self) -> float:
        """Bits per pixel per frame — rough indicator of visual sharpness."""
        if self.mode != "target" or self.video_bitrate_kbps <= 0:
            return 0.0
        out_w, out_h = self.estimated_output_dimensions
        fps = float(self.target_fps) if self.fps_capped and self.target_fps else self.source_fps
        denom = max(1.0, out_w * out_h * max(1.0, fps))
        return (self.video_bitrate_kbps * 1000.0) / denom


@dataclass
class CompressionResult:
    """Final outcome returned after encoding and verifying the output file."""

    output_path: Path
    original_bytes: int
    compressed_bytes: int
    target_bytes: Optional[int]
    attempts: int
    plan: CompressionPlan
    within_target: bool
    vmaf_score: Optional[float] = None
    warnings: List[str] = field(default_factory=list)


def mb_to_bytes(target_mb: float) -> int:
    """Convert decimal MB to exact bytes."""
    return int(round(target_mb * BYTES_PER_MB))


def container_overhead_bytes(
    duration: float,
    has_audio: bool,
    container: str,
    target_bytes: int,
) -> int:
    """Estimate fixed container/index/header bytes for MP4 or WebM."""
    if container == "webm":
        base = 10_000
        per_sec = 150
    else:
        base = 16_000
        per_sec = 250
    audio_cushion = 4_000 if has_audio else 0
    raw = int(base + per_sec * max(duration, 0.0) + audio_cushion)
    # Never let overhead consume more than 20% of an ultra-tiny target.
    return min(raw, int(target_bytes * 0.20))


def _choose_audio(
    has_audio: bool,
    duration: float,
    budget_bits: float,
    container: str,
    audio_mode: str = "auto",
    source_channels: Optional[int] = None,
) -> tuple[int, int]:
    """Return ``(audio_bitrate_kbps, audio_channels)`` within the budget.

    In ``auto`` mode, audio is capped so it doesn't crowd out usable video, and
    stereo tracks automatically downmix to mono at <= 64 kbps for cleaner quality.
    """
    if not has_audio or audio_mode == "none":
        return (0, 0)

    is_opus = container == "webm"
    src_ch = source_channels or 2

    if audio_mode == "mono":
        ladder = OPUS_MONO_LADDER if is_opus else AAC_MONO_LADDER
        target_ch = 1
    elif audio_mode == "keep":
        ladder = OPUS_LADDER if is_opus else AAC_LADDER
        target_ch = min(src_ch, 2)
    else:
        ladder = OPUS_LADDER if is_opus else AAC_LADDER
        target_ch = min(src_ch, 2)

    gross_kbps = (budget_bits / max(duration, 0.1)) / 1000.0
    # Cap audio share at ~35% of budget in auto mode so video stays watchable.
    max_audio_kbps = gross_kbps * 0.35 if audio_mode == "auto" else gross_kbps * 0.55

    for candidate in ladder:
        remaining_video_kbps = gross_kbps - candidate
        if candidate <= max_audio_kbps and remaining_video_kbps >= max(45.0, ABSOLUTE_MIN_VIDEO_KBPS):
            channels = 1 if (audio_mode == "auto" and candidate <= 64) else target_ch
            return (candidate, channels)

    # Fall back to the lowest rung (mono) rather than blowing past the budget.
    floor_kbps = ladder[-1]
    if audio_mode == "auto" and gross_kbps <= floor_kbps + 20:
        # Budget is extremely tight — pick the minimum possible kbps and warn upstream.
        return (min(floor_kbps, max(16, int(gross_kbps * 0.3))), 1)
    return (floor_kbps, 1)


def _choose_target_short_edge(
    effective_video_kbps: float,
    source_short_edge: int,
    max_short_edge: Optional[int] = None,
) -> Optional[int]:
    """Select an output short-edge dimension from the ladder without upscaling."""
    if max_short_edge is not None:
        return max_short_edge if max_short_edge < source_short_edge else None

    for threshold, edge in RESOLUTION_LADDER:
        if effective_video_kbps >= threshold:
            chosen = edge
            break
    else:  # pragma: no cover
        chosen = RESOLUTION_LADDER[-1][1]

    return chosen if chosen < source_short_edge else None


def _choose_target_fps(
    source_fps: float,
    effective_video_kbps: float,
    fps_mode: str = "auto",
    max_fps: Optional[int] = None,
) -> Optional[int]:
    """Choose an output frame-rate cap (never upsampling FPS)."""
    if fps_mode == "original":
        return None
    if fps_mode != "auto":
        try:
            requested = int(fps_mode)
            return requested if requested < source_fps - 0.5 else None
        except ValueError:
            pass

    if max_fps is not None and max_fps < source_fps - 0.5:
        source_fps_eff = float(max_fps)
        capped = max_fps
    else:
        source_fps_eff = source_fps
        capped = None

    # Smart FPS capping in auto mode: big quality-per-frame win at tight budgets.
    if source_fps_eff > 30.5 and effective_video_kbps < 2200:
        capped = 30
    if max(source_fps_eff, 0.0) > 24.5 and effective_video_kbps < 180:
        capped = 24

    if capped is not None and capped < source_fps - 0.5:
        return capped
    return None


def _compute_video_budget(
    target_bytes: int,
    duration: float,
    audio_kbps: int,
    container: str,
    safety_factor: float,
) -> tuple[int, int]:
    """Return ``(video_bitrate_kbps, overhead_bytes)`` guaranteed within target math."""
    has_audio = audio_kbps > 0
    overhead = container_overhead_bytes(duration, has_audio, container, target_bytes)
    usable_bytes = max(1, target_bytes - overhead)
    budget_bits = usable_bytes * 8 * safety_factor
    audio_bits_total = audio_kbps * 1000.0 * duration
    video_bps = (budget_bits - audio_bits_total) / max(duration, 0.1)
    video_kbps = max(ABSOLUTE_MIN_VIDEO_KBPS, int(video_bps / 1000.0))
    return (video_kbps, overhead)


def build_plan(
    info: VideoInfo,
    target_bytes: Optional[int] = None,
    *,
    mode: str = "target",
    codec_key: str = "h264",
    audio_mode: str = "auto",
    resolution_override: Optional[int] = None,
    keep_resolution: bool = False,
    fps_mode: str = "auto",
    max_fps: Optional[int] = None,
    crf: Optional[int] = None,
    quality_profile: str = "balanced",
    tune: str = "none",
    denoise: bool = False,
    caps: Optional[Capabilities] = None,
) -> CompressionPlan:
    """Compute a complete :class:`CompressionPlan` for the given media & options."""
    caps = caps or detect_capabilities()
    spec: CodecSpec = CODEC_SPECS.get(codec_key, CODEC_SPECS["h264"])

    # Fall back gracefully to libx264 if requested encoder isn't compiled in.
    if mode != "gif" and not caps.has_encoder(spec.video_encoder):
        fallback_note = (
            f"Encoder '{spec.video_encoder}' is not available in your FFmpeg build; "
            "falling back to H.264 (libx264)."
        )
        spec = CODEC_SPECS["h264"]
    else:
        fallback_note = None

    audio_encoder = resolve_audio_encoder(spec, caps)
    warnings: List[str] = []
    if fallback_note:
        warnings.append(fallback_note)

    # HDR / 10-bit strategy.
    preserve_10bit = False
    tonemap_hdr = False
    if info.is_hdr:
        if spec.supports_10bit:
            preserve_10bit = True
        elif caps.has_hdr_tonemap:
            tonemap_hdr = True
        else:
            warnings.append(
                "Source is HDR/10-bit. Converting to 8-bit SDR without zscale may look "
                "slightly muted — consider H.265 or AV1 to preserve HDR color."
            )

    if mode == "gif":
        gif_fps = 12
        if fps_mode != "auto" and fps_mode != "original":
            try:
                gif_fps = max(5, min(24, int(fps_mode)))
            except ValueError:
                pass
        elif max_fps is not None:
            gif_fps = max(5, min(24, int(max_fps)))
        if info.duration > 15:
            warnings.append(
                f"This video is {info.duration:.1f}s long. GIFs get very large past 15s — "
                "consider Hero Loop (silent MP4) for much smaller files."
            )
        gif_edge = None if keep_resolution else (resolution_override or 480)
        if gif_edge is not None and gif_edge >= info.short_edge:
            gif_edge = None
        return CompressionPlan(
            mode="gif",
            codec_key="gif",
            video_encoder="gif",
            container="gif",
            extension=".gif",
            audio_encoder="",
            video_bitrate_kbps=0,
            audio_bitrate_kbps=0,
            audio_channels=0,
            target_short_edge=gif_edge,
            source_short_edge=info.short_edge,
            is_portrait=info.is_portrait,
            source_width=info.display_width,
            source_height=info.display_height,
            target_fps=gif_fps if gif_fps < info.fps - 0.5 else None,
            source_fps=info.fps,
            has_audio=False,
            duration=info.duration,
            target_bytes=target_bytes,
            quality_profile=quality_profile,
            denoise=denoise and caps.has_filter("hqdn3d"),
            warnings=warnings,
        )

    if mode == "crf":
        effective_crf = crf if crf is not None else 23
        if keep_resolution:
            target_short_edge = None
        elif resolution_override is not None:
            target_short_edge = (
                resolution_override if resolution_override < info.short_edge else None
            )
        else:
            target_short_edge = 1080 if info.short_edge > 1080 else None

        target_fps = _choose_target_fps(
            info.fps, effective_video_kbps=4000, fps_mode=fps_mode, max_fps=max_fps
        )
        has_audio = info.has_audio and audio_mode != "none"
        if has_audio:
            audio_ch = 1 if audio_mode == "mono" else min(info.audio_channels or 2, 2)
            audio_kbps = 64 if audio_ch == 1 else (96 if spec.container == "webm" else 128)
        else:
            audio_ch, audio_kbps = 0, 0

        return CompressionPlan(
            mode="crf",
            codec_key=spec.key,
            video_encoder=spec.video_encoder,
            container=spec.container,
            extension=spec.extension,
            audio_encoder=audio_encoder,
            video_bitrate_kbps=0,
            audio_bitrate_kbps=audio_kbps,
            audio_channels=audio_ch,
            target_short_edge=target_short_edge,
            source_short_edge=info.short_edge,
            is_portrait=info.is_portrait,
            source_width=info.display_width,
            source_height=info.display_height,
            target_fps=target_fps,
            source_fps=info.fps,
            has_audio=has_audio,
            duration=info.duration,
            target_bytes=None,
            crf=effective_crf,
            quality_profile=quality_profile,
            tune=tune,
            denoise=denoise and caps.has_filter("hqdn3d"),
            preserve_10bit=preserve_10bit,
            tonemap_hdr=tonemap_hdr,
            is_hardware=spec.is_hardware,
            two_pass=False,
            warnings=warnings,
        )

    # Target-size mode (strictly <= target_bytes).
    if target_bytes is None:
        target_bytes = mb_to_bytes(DEFAULT_TARGET_MB)

    safety = HW_SAFETY_FACTOR if spec.is_hardware else DEFAULT_SAFETY_FACTOR
    overhead = container_overhead_bytes(
        info.duration, info.has_audio and audio_mode != "none", spec.container, target_bytes
    )
    budget_bits = max(1.0, (target_bytes - overhead) * 8 * safety)

    audio_kbps, audio_ch = _choose_audio(
        has_audio=info.has_audio,
        duration=info.duration,
        budget_bits=budget_bits,
        container=spec.container,
        audio_mode=audio_mode,
        source_channels=info.audio_channels,
    )
    has_audio = audio_kbps > 0

    video_kbps, overhead = _compute_video_budget(
        target_bytes=target_bytes,
        duration=info.duration,
        audio_kbps=audio_kbps,
        container=spec.container,
        safety_factor=safety,
    )

    effective_kbps = video_kbps * spec.efficiency

    if keep_resolution:
        target_short_edge = None
    elif resolution_override is not None:
        target_short_edge = (
            resolution_override if resolution_override < info.short_edge else None
        )
    else:
        target_short_edge = _choose_target_short_edge(effective_kbps, info.short_edge)

    target_fps = _choose_target_fps(
        info.fps,
        effective_video_kbps=effective_kbps,
        fps_mode=fps_mode,
        max_fps=max_fps,
    )

    if denoise and not caps.has_filter("hqdn3d"):
        warnings.append("Denoise filter (hqdn3d) is unavailable; skipping denoise.")
        use_denoise = False
    else:
        use_denoise = denoise

    plan = CompressionPlan(
        mode="target",
        codec_key=spec.key,
        video_encoder=spec.video_encoder,
        container=spec.container,
        extension=spec.extension,
        audio_encoder=audio_encoder,
        video_bitrate_kbps=video_kbps,
        audio_bitrate_kbps=audio_kbps,
        audio_channels=audio_ch,
        target_short_edge=target_short_edge,
        source_short_edge=info.short_edge,
        is_portrait=info.is_portrait,
        source_width=info.display_width,
        source_height=info.display_height,
        target_fps=target_fps,
        source_fps=info.fps,
        has_audio=has_audio,
        duration=info.duration,
        target_bytes=target_bytes,
        quality_profile=quality_profile,
        tune=tune,
        denoise=use_denoise,
        preserve_10bit=preserve_10bit,
        tonemap_hdr=tonemap_hdr,
        safety_factor=safety,
        overhead_bytes=overhead,
        is_hardware=spec.is_hardware,
        two_pass=spec.two_pass,
        warnings=warnings,
    )

    _append_quality_warnings(plan)
    return plan


def recompute_plan_for_audio(
    plan: CompressionPlan,
    audio_mode: str,
    info: VideoInfo,
    *,
    keep_resolution: bool = False,
    resolution_override: Optional[int] = None,
    fps_mode: str = "auto",
    max_fps: Optional[int] = None,
    caps: Optional[Capabilities] = None,
) -> CompressionPlan:
    """Rebuild a target/crf plan after the user changes audio preference.

    Unlike simply adding reclaimed kbps onto ``video_bitrate_kbps``, this
    re-evaluates resolution and FPS caps so freeing audio budget visibly
    upgrades video sharpness when possible.
    """
    return build_plan(
        info,
        target_bytes=plan.target_bytes,
        mode=plan.mode,
        codec_key=plan.codec_key,
        audio_mode=audio_mode,
        resolution_override=resolution_override,
        keep_resolution=keep_resolution,
        fps_mode=fps_mode,
        max_fps=max_fps,
        crf=plan.crf,
        quality_profile=plan.quality_profile,
        tune=plan.tune,
        denoise=plan.denoise,
        caps=caps,
    )


def _append_quality_warnings(plan: CompressionPlan) -> None:
    if plan.mode != "target":
        return
    if plan.video_bitrate_kbps < LOW_BITRATE_WARN_KBPS:
        plan.warnings.append(
            f"Very tight video budget ({plan.video_bitrate_kbps} kbps). "
            "Quality may look soft — consider a larger MB target, removing audio, "
            "or trimming the clip."
        )
    elif plan.bppf and plan.bppf < LOW_BPPF_WARN:
        plan.warnings.append(
            "Budget is tight for this resolution/FPS. Lowering resolution, capping FPS, "
            "or using H.265/VP9/AV1 will look noticeably sharper."
        )


def _build_video_filter(plan: CompressionPlan) -> List[str]:
    filters: List[str] = []

    if plan.denoise:
        filters.append("hqdn3d=1.5:1.5:6:6")

    if plan.scaled and plan.target_short_edge is not None:
        if plan.is_portrait:
            # Portrait: clamp width (short edge), compute even height.
            filters.append(f"scale={plan.target_short_edge}:-2:flags=lanczos")
        else:
            # Landscape / square: clamp height (short edge), compute even width.
            filters.append(f"scale=-2:{plan.target_short_edge}:flags=lanczos")

    if plan.tonemap_hdr:
        filters.append(
            "zscale=t=linear:npl=100,format=gbrpf32le,"
            "zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
            "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
        )

    if plan.fps_capped and plan.target_fps is not None:
        filters.append(f"fps={plan.target_fps}")

    if not filters:
        return []
    return ["-vf", ",".join(filters)]


def _null_target() -> str:
    return "NUL" if os.name == "nt" else "/dev/null"


def _audio_args(plan: CompressionPlan) -> List[str]:
    if not plan.has_audio or plan.audio_bitrate_kbps <= 0:
        return ["-an"]
    args = ["-c:a", plan.audio_encoder, "-b:a", f"{plan.audio_bitrate_kbps}k"]
    if plan.audio_channels in (1, 2):
        args += ["-ac", str(plan.audio_channels)]
    return args


def _container_args(plan: CompressionPlan) -> List[str]:
    if plan.container == "mp4":
        args = ["-movflags", "+faststart"]
        if plan.codec_key in ("h265", "h265_hw"):
            # Required for Safari / QuickTime / iOS HEVC playback.
            args += ["-tag:v", "hvc1"]
        return args
    return []


def _hdr_metadata_args(plan: CompressionPlan, info: Optional[VideoInfo]) -> List[str]:
    if not plan.preserve_10bit or info is None:
        return []
    args: List[str] = []
    if info.color_primaries:
        args += ["-color_primaries", info.color_primaries]
    if info.color_transfer:
        args += ["-color_trc", info.color_transfer]
    if info.color_space:
        args += ["-colorspace", info.color_space]
    return args


def _x264_preset(profile: str) -> str:
    return {"fast": "medium", "balanced": "slow", "max": "veryslow"}.get(profile, "slow")


def _x265_preset(profile: str) -> str:
    return {"fast": "fast", "balanced": "medium", "max": "slow"}.get(profile, "medium")


def _vp9_cpu_used(profile: str) -> str:
    return {"fast": "4", "balanced": "2", "max": "1"}.get(profile, "2")


def _svtav1_preset(profile: str) -> str:
    return {"fast": "8", "balanced": "6", "max": "4"}.get(profile, "6")


def _x264_tune_args(tune: str) -> List[str]:
    if tune == "film":
        return ["-tune", "film"]
    if tune == "animation":
        return ["-tune", "animation"]
    if tune == "screen":
        return ["-tune", "stillimage"]
    return []


def _rate_guardrail_args(plan: CompressionPlan) -> List[str]:
    """Add soft maxrate/bufsize ceilings so ABR spikes don't overshoot target."""
    if plan.mode != "target":
        return []
    maxrate = max(plan.video_bitrate_kbps + 2, int(round(plan.video_bitrate_kbps * 1.45)))
    bufsize = max(maxrate * 2, int(round(plan.video_bitrate_kbps * 2.5)))
    return ["-maxrate", f"{maxrate}k", "-bufsize", f"{bufsize}k"]


def _encode_single_attempt(
    input_path: Path,
    output_path: Path,
    plan: CompressionPlan,
    info: Optional[VideoInfo],
    on_pass1_progress: Optional[Callable[[float], None]] = None,
    on_pass2_progress: Optional[Callable[[float], None]] = None,
) -> None:
    progress_flags = ["-progress", "pipe:1", "-nostats"]

    if plan.mode == "gif":
        _encode_gif(input_path, output_path, plan, on_pass1_progress, on_pass2_progress)
        return

    vf_args = _build_video_filter(plan)
    pix_fmt = "yuv420p10le" if plan.preserve_10bit else "yuv420p"
    hdr_args = _hdr_metadata_args(plan, info)
    container_args = _container_args(plan)
    audio_args = _audio_args(plan)

    if plan.mode == "crf":
        cmd = _build_crf_cmd(
            input_path, output_path, plan, vf_args, pix_fmt, hdr_args, container_args, audio_args, progress_flags
        )
        run_with_progress(cmd, plan.duration, on_pass2_progress or on_pass1_progress)
        return

    # Hardware single-pass rate control (Apple VideoToolbox).
    if plan.is_hardware or not plan.two_pass:
        cmd = [
            "ffmpeg", "-y", "-i", str(input_path),
            "-c:v", plan.video_encoder,
            "-b:v", f"{plan.video_bitrate_kbps}k",
            *_rate_guardrail_args(plan),
            "-pix_fmt", "yuv420p",
            *vf_args,
            *audio_args,
            *container_args,
            *progress_flags,
            "-f", plan.container,
            str(output_path),
        ]
        run_with_progress(cmd, plan.duration, on_pass2_progress or on_pass1_progress)
        return

    with tempfile.TemporaryDirectory(prefix="bittrim-") as tmp:
        passlog = os.path.join(tmp, "ffmpeg2pass")

        if plan.codec_key == "h264":
            preset = _x264_preset(plan.quality_profile)
            tune_args = _x264_tune_args(plan.tune)
            common = [
                "ffmpeg", "-y", "-i", str(input_path),
                "-c:v", "libx264",
                "-preset", preset,
                *tune_args,
                "-b:v", f"{plan.video_bitrate_kbps}k",
                *_rate_guardrail_args(plan),
                "-x264-params", "aq-mode=3",
                "-pix_fmt", pix_fmt,
                *vf_args,
                "-passlogfile", passlog,
            ]
            pass1 = [*common, "-pass", "1", "-an", *progress_flags, "-f", "null", _null_target()]
            pass2 = [
                *common, "-pass", "2", *audio_args, *container_args,
                *progress_flags, "-f", "mp4", str(output_path),
            ]
            run_with_progress(pass1, plan.duration, on_pass1_progress)
            run_with_progress(pass2, plan.duration, on_pass2_progress)

        elif plan.codec_key == "h265":
            preset = _x265_preset(plan.quality_profile)
            stats_path = os.path.join(tmp, "x265.log")
            # Escape colons/backslashes inside x265-params path for Windows safety.
            escaped_stats = stats_path.replace("\\", "/").replace(":", "\\:")
            common = [
                "ffmpeg", "-y", "-i", str(input_path),
                "-c:v", "libx265",
                "-preset", preset,
                "-b:v", f"{plan.video_bitrate_kbps}k",
                *_rate_guardrail_args(plan),
                "-pix_fmt", pix_fmt,
                *hdr_args,
                *vf_args,
            ]
            pass1 = [
                *common,
                "-x265-params", f"pass=1:stats={escaped_stats}:aq-mode=3:log-level=error",
                "-an", *progress_flags, "-f", "null", _null_target(),
            ]
            pass2 = [
                *common,
                "-x265-params", f"pass=2:stats={escaped_stats}:aq-mode=3:log-level=error",
                *audio_args, *container_args,
                *progress_flags, "-f", "mp4", str(output_path),
            ]
            run_with_progress(pass1, plan.duration, on_pass1_progress)
            run_with_progress(pass2, plan.duration, on_pass2_progress)

        elif plan.codec_key == "vp9":
            cpu_used = _vp9_cpu_used(plan.quality_profile)
            common = [
                "ffmpeg", "-y", "-i", str(input_path),
                "-c:v", "libvpx-vp9",
                "-b:v", f"{plan.video_bitrate_kbps}k",
                *_rate_guardrail_args(plan),
                "-deadline", "good",
                "-cpu-used", cpu_used,
                "-row-mt", "1",
                "-auto-alt-ref", "1",
                "-lag-in-frames", "25",
                "-g", "240",
                "-pix_fmt", "yuv420p",
                *vf_args,
                "-passlogfile", passlog,
            ]
            pass1 = [*common, "-pass", "1", "-an", *progress_flags, "-f", "null", _null_target()]
            pass2 = [
                *common, "-pass", "2", *audio_args,
                *progress_flags, "-f", "webm", str(output_path),
            ]
            run_with_progress(pass1, plan.duration, on_pass1_progress)
            run_with_progress(pass2, plan.duration, on_pass2_progress)

        elif plan.codec_key == "av1":
            preset = _svtav1_preset(plan.quality_profile)
            common = [
                "ffmpeg", "-y", "-i", str(input_path),
                "-c:v", "libsvtav1",
                "-preset", preset,
                "-b:v", f"{plan.video_bitrate_kbps}k",
                "-pix_fmt", pix_fmt,
                *hdr_args,
                *vf_args,
                "-passlogfile", passlog,
            ]
            pass1 = [
                *common,
                "-pass", "1",
                "-an", *progress_flags, "-f", "null", _null_target(),
            ]
            pass2 = [
                *common,
                "-pass", "2",
                *audio_args, *container_args,
                *progress_flags, "-f", "mp4", str(output_path),
            ]
            run_with_progress(pass1, plan.duration, on_pass1_progress)
            run_with_progress(pass2, plan.duration, on_pass2_progress)

        else:
            raise FFmpegError(f"Unsupported codec key: {plan.codec_key}")


def _build_crf_cmd(
    input_path: Path,
    output_path: Path,
    plan: CompressionPlan,
    vf_args: List[str],
    pix_fmt: str,
    hdr_args: List[str],
    container_args: List[str],
    audio_args: List[str],
    progress_flags: List[str],
) -> List[str]:
    crf = str(plan.crf if plan.crf is not None else 23)
    if plan.codec_key == "h264":
        return [
            "ffmpeg", "-y", "-i", str(input_path),
            "-c:v", "libx264", "-preset", _x264_preset(plan.quality_profile),
            *_x264_tune_args(plan.tune),
            "-crf", crf, "-x264-params", "aq-mode=3",
            "-pix_fmt", pix_fmt, *vf_args, *audio_args, *container_args,
            *progress_flags, "-f", "mp4", str(output_path),
        ]
    if plan.codec_key == "h265":
        return [
            "ffmpeg", "-y", "-i", str(input_path),
            "-c:v", "libx265", "-preset", _x265_preset(plan.quality_profile),
            "-crf", str(max(18, (plan.crf or 23) + 2)),
            "-x265-params", "aq-mode=3:log-level=error",
            "-pix_fmt", pix_fmt, *hdr_args, *vf_args, *audio_args, *container_args,
            *progress_flags, "-f", "mp4", str(output_path),
        ]
    if plan.codec_key == "vp9":
        return [
            "ffmpeg", "-y", "-i", str(input_path),
            "-c:v", "libvpx-vp9", "-crf", str(max(22, (plan.crf or 23) + 8)), "-b:v", "0",
            "-deadline", "good", "-cpu-used", _vp9_cpu_used(plan.quality_profile),
            "-row-mt", "1", "-pix_fmt", "yuv420p", *vf_args, *audio_args,
            *progress_flags, "-f", "webm", str(output_path),
        ]
    if plan.codec_key == "av1":
        return [
            "ffmpeg", "-y", "-i", str(input_path),
            "-c:v", "libsvtav1", "-preset", _svtav1_preset(plan.quality_profile),
            "-crf", str(max(20, (plan.crf or 23) + 8)),
            "-pix_fmt", pix_fmt, *hdr_args, *vf_args, *audio_args, *container_args,
            *progress_flags, "-f", "mp4", str(output_path),
        ]
    # Hardware fallback (VideoToolbox doesn't use CRF; use -q:v quality scale).
    return [
        "ffmpeg", "-y", "-i", str(input_path),
        "-c:v", plan.video_encoder, "-q:v", "65",
        "-pix_fmt", "yuv420p", *vf_args, *audio_args, *container_args,
        *progress_flags, "-f", "mp4", str(output_path),
    ]


def _encode_gif(
    input_path: Path,
    output_path: Path,
    plan: CompressionPlan,
    on_pass1_progress: Optional[Callable[[float], None]] = None,
    on_pass2_progress: Optional[Callable[[float], None]] = None,
) -> None:
    """Two-step high-quality palette GIF encode."""
    base_filters: List[str] = []
    if plan.denoise:
        base_filters.append("hqdn3d=1.5:1.5:6:6")
    if plan.target_fps:
        base_filters.append(f"fps={plan.target_fps}")
    if plan.scaled and plan.target_short_edge is not None:
        if plan.is_portrait:
            base_filters.append(f"scale={plan.target_short_edge}:-2:flags=lanczos")
        else:
            base_filters.append(f"scale=-2:{plan.target_short_edge}:flags=lanczos")

    chain = ",".join(base_filters) + "," if base_filters else ""
    progress_flags = ["-progress", "pipe:1", "-nostats"]

    with tempfile.TemporaryDirectory(prefix="bittrim-gif-") as tmp:
        palette_path = os.path.join(tmp, "palette.png")

        pass1 = [
            "ffmpeg", "-y", "-i", str(input_path),
            "-vf", f"{chain}palettegen=stats_mode=diff",
            *progress_flags,
            palette_path,
        ]
        run_with_progress(pass1, plan.duration, on_pass1_progress)

        if base_filters:
            filter_complex = (
                f"{','.join(base_filters)}[x];"
                f"[x][1:v]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle"
            )
        else:
            filter_complex = "paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle"

        pass2 = [
            "ffmpeg", "-y", "-i", str(input_path), "-i", palette_path,
            "-lavfi", filter_complex,
            *progress_flags,
            "-f", "gif",
            str(output_path),
        ]
        run_with_progress(pass2, plan.duration, on_pass2_progress)


def compress_to_target(
    input_path: Path,
    output_path: Path,
    plan: CompressionPlan,
    info: Optional[VideoInfo] = None,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    compute_vmaf_score: bool = False,
    on_attempt: Optional[Callable[[int, int, CompressionPlan, Optional[int]], None]] = None,
    on_pass1_progress: Optional[Callable[[float], None]] = None,
    on_pass2_progress: Optional[Callable[[float], None]] = None,
    on_vmaf_progress: Optional[Callable[[float], None]] = None,
) -> CompressionResult:
    """Encode ``input_path`` to ``output_path``, verifying and retrying until <= target.

    Always encodes to a temporary file inside the destination directory first
    and atomically moves it into place so partial/failed outputs never corrupt
    existing files.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    current_plan = replace(plan, warnings=list(plan.warnings))
    target_bytes = current_plan.target_bytes
    original_bytes = info.size_bytes if info is not None else input_path.stat().st_size

    best_tmp: Optional[Path] = None
    best_size: Optional[int] = None
    best_plan = current_plan
    attempts = 0
    within_target = True

    try:
        effective_max = max(1, max_attempts) if (target_bytes is not None and current_plan.mode in ("target", "gif")) else 1

        for attempt in range(1, effective_max + 1):
            attempts = attempt
            if on_attempt is not None:
                on_attempt(attempt, effective_max, current_plan, best_size)

            fd, tmp_name = tempfile.mkstemp(
                prefix=".bittrim-", suffix=current_plan.extension, dir=str(output_path.parent)
            )
            os.close(fd)
            tmp_path = Path(tmp_name)

            try:
                _encode_single_attempt(
                    input_path=input_path,
                    output_path=tmp_path,
                    plan=current_plan,
                    info=info,
                    on_pass1_progress=on_pass1_progress,
                    on_pass2_progress=on_pass2_progress,
                )
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise

            actual_size = tmp_path.stat().st_size
            if best_size is None or actual_size < best_size:
                if best_tmp is not None:
                    best_tmp.unlink(missing_ok=True)
                best_tmp = tmp_path
                best_size = actual_size
                best_plan = current_plan
            else:
                tmp_path.unlink(missing_ok=True)

            if target_bytes is None or actual_size <= target_bytes:
                within_target = True
                break

            within_target = False
            if attempt >= effective_max:
                break

            current_plan = _tighten_plan_for_retry(
                current_plan, target_bytes=target_bytes, actual_bytes=actual_size, retry_index=attempt - 1
            )

        assert best_tmp is not None and best_size is not None
        os.replace(best_tmp, output_path)
        best_tmp = None
    finally:
        if best_tmp is not None:
            best_tmp.unlink(missing_ok=True)

    vmaf_score: Optional[float] = None
    if compute_vmaf_score and best_plan.mode != "gif":
        vmaf_score = compute_vmaf(
            reference_path=input_path,
            distorted_path=output_path,
            duration=best_plan.duration,
            on_progress=on_vmaf_progress,
        )

    return CompressionResult(
        output_path=output_path,
        original_bytes=original_bytes,
        compressed_bytes=best_size,
        target_bytes=target_bytes,
        attempts=attempts,
        plan=best_plan,
        within_target=within_target,
        vmaf_score=vmaf_score,
        warnings=list(best_plan.warnings),
    )


def _tighten_plan_for_retry(
    plan: CompressionPlan,
    target_bytes: int,
    actual_bytes: int,
    retry_index: int,
) -> CompressionPlan:
    """Compute a strictly smaller plan after an encode exceeded ``target_bytes``."""
    updated = replace(plan, warnings=list(plan.warnings))

    if updated.mode == "gif":
        ratio = max(0.35, min(0.92, target_bytes / max(actual_bytes, 1)))
        cur_fps = updated.target_fps or int(round(updated.source_fps))
        updated.target_fps = max(6, int(cur_fps * (ratio ** 0.5)))
        cur_edge = updated.target_short_edge or updated.source_short_edge
        updated.target_short_edge = max(160, int(round((cur_edge * (ratio ** 0.4)) / 2)) * 2)
        return updated

    ratio = max(0.20, min(0.95, target_bytes / max(actual_bytes, 1)))
    cushion = RETRY_CUSHIONS[min(retry_index, len(RETRY_CUSHIONS) - 1)]

    # If still stubborn on retry >= 2 and audio is sizable, drop audio bitrate a notch.
    if retry_index >= 1 and updated.has_audio and updated.audio_bitrate_kbps > 32:
        next_audio = max(24 if updated.container == "webm" else 32, updated.audio_bitrate_kbps // 2)
        updated.audio_bitrate_kbps = next_audio
        updated.audio_channels = 1

    # Always force video_bitrate_kbps strictly lower on every retry.
    new_kbps = int(updated.video_bitrate_kbps * ratio * cushion)
    if new_kbps >= updated.video_bitrate_kbps:
        new_kbps = int(updated.video_bitrate_kbps * cushion)
    updated.video_bitrate_kbps = max(ABSOLUTE_MIN_VIDEO_KBPS, new_kbps)

    # On very tight retries, lower resolution/FPS modestly if helpful.
    if retry_index >= 1 and updated.video_bitrate_kbps < 200:
        cur_edge = updated.target_short_edge or updated.source_short_edge
        if cur_edge > 360:
            updated.target_short_edge = 360
        elif cur_edge > 240 and updated.video_bitrate_kbps < 90:
            updated.target_short_edge = 240
    if retry_index >= 1 and updated.video_bitrate_kbps < 150 and updated.source_fps > 24.5:
        updated.target_fps = 24

    return updated
